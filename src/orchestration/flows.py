"""Flows Prefect : import ERP horaire, puis réentraînement s'il y a assez de nouvelles données.

L'entraînement est un processus d'exécution, pas une étape de construction de
l'application : il est orchestré ici, jamais par la CI/CD (cours #4, ADR-0009).

Chaque étape est une tâche Prefect : reprises automatiques en cas d'échec, durée et
résultat visibles dans l'interface, et l'enchaînement s'arrête proprement si une étape
échoue (pas d'entraînement sur un import raté).

Supervision (ADR-0015, ADR-0016) : chaque tâche ouvre un span OpenTelemetry, enfant de
celui du flow, et les logs partent vers Traceway quand la télémétrie est active.

Le flow `model-monitoring` surveille chaque jour le modèle en service : dérive des données
et des prédictions, performance réelle (ADR-0017).
"""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pandas as pd
from opentelemetry import trace
from prefect import flow, get_run_logger, task

from src.config import (
    DATABASE_URL,
    DUCKLAKE_CATALOG_URL,
    DUCKLAKE_DATA_PATH,
    ERP_IMPORT_BATCH_SIZE,
    ERP_MONGO_COLLECTION,
    ERP_MONGO_DATABASE,
    ERP_MONGO_URI,
    LOG_LEVEL,
    MODEL_MONITORING_WINDOW_DAYS,
    RETRAIN_MIN_NEW_ORDERS,
)
from src.etl.erp_import import import_erp_orders
from src.infrastructure.collect_ducklake import CollectDuckLake
from src.infrastructure.dev.collect import CollectDev
from src.infrastructure.ducklake_store import DuckLakeSnapshotStore
from src.infrastructure.import_journal import SqlAlchemyImportJournal
from src.infrastructure.mongo_order_repository import MongoOrderRepository
from src.infrastructure.order_store import SqlAlchemyOrderStore
from src.infrastructure.telemetry import (
    attach_log_handler,
    flush_telemetry,
    setup_telemetry,
)
from src.training.monitoring import alerts, monitor, reference_frame
from src.training.pipeline import run_training
from src.training.registry import (
    Champion,
    configure_mlflow,
    decision_thresholds,
    load_champion,
    training_scores,
)
from src.training.reporting import (
    log_monitoring_run,
    report_monitoring,
    report_training,
    training_summary,
)
from src.training.retraining import orders_seen_by_last_training, should_retrain

tracer = trace.get_tracer("express-delivery.orchestration")


@task(name="import-erp", retries=3, retry_delay_seconds=60)
def import_erp_task(batch_size: int = ERP_IMPORT_BATCH_SIZE) -> dict:
    """Importe les nouvelles commandes de l'ERP (MongoDB) dans notre base."""
    source = MongoOrderRepository(
        ERP_MONGO_URI, database=ERP_MONGO_DATABASE, collection=ERP_MONGO_COLLECTION
    )
    with tracer.start_as_current_span("import-erp") as span:
        try:
            report = import_erp_orders(
                source,
                SqlAlchemyOrderStore(DATABASE_URL),
                SqlAlchemyImportJournal(DATABASE_URL),
                batch_size=batch_size,
            )
        finally:
            source.close()
        span.set_attributes(
            {"orders.read": report.read, "orders.imported": report.imported,
             "orders.rejected": report.rejected}
        )
    return {
        "read": report.read,
        "imported": report.imported,
        "rejected": report.rejected,
        "unlabeled": report.unlabeled,
        "last_order_id": report.last_order_id,
        "rejection_reasons": dict(report.rejection_reasons),
    }


@task(name="decide-retraining")
def decide_retraining_task(min_new_orders: int, force: bool) -> bool:
    """Réentraîner ? Oui si forcé, ou s'il y a assez de nouvelles commandes étiquetées."""
    logger = get_run_logger()
    with tracer.start_as_current_span("decide-retraining") as span:
        labeled = SqlAlchemyOrderStore(DATABASE_URL).count_labeled_orders()
        seen = orders_seen_by_last_training()
        decision = force or should_retrain(labeled, seen, min_new_orders)
        span.set_attributes({"orders.labeled": labeled, "retrain": decision})
    logger.info(
        "Commandes étiquetées : %d, vues au dernier entraînement : %s, seuil : %d -> %s.",
        labeled, seen, min_new_orders, "réentraînement" if decision else "pas de réentraînement",
    )
    return decision


@task(name="train", retries=1, retry_delay_seconds=120)
def train_task() -> dict:
    """Entraîne sur un snapshot DuckLake des commandes importées ; promotion selon ADR-0002."""
    collector = CollectDuckLake(
        SqlAlchemyOrderStore(DATABASE_URL),
        DuckLakeSnapshotStore(DUCKLAKE_CATALOG_URL, DUCKLAKE_DATA_PATH),
    )
    with tracer.start_as_current_span("train") as span:
        _, metrics, run_id = run_training(collector)
        # MLflow garde la référence ; la supervision en reçoit une copie (ADR-0016).
        summary = training_summary(run_id)
        span.set_attributes(
            {"mlflow.run_id": run_id, "model_version": str(summary["model_version"]),
             "promotion_decision": str(summary["promotion_decision"]),
             "guardrail_failures": str(summary["guardrail_failures"] or "")}
        )
    if summary["guardrail_failures"]:
        get_run_logger().warning(
            "Version %s en challenger, décision humaine attendue (ADR-0010) : %s.",
            summary["model_version"], summary["guardrail_failures"],
        )
    report_training(summary)
    return {"run_id": run_id, **collector.tracking_params, **metrics}


@task(name="monitor-model", retries=1, retry_delay_seconds=300)
def monitor_model_task(window_days: int = MODEL_MONITORING_WINDOW_DAYS) -> dict:
    """Dérive et performance réelle du champion sur les derniers jours (ADR-0017)."""
    logger = get_run_logger()
    with tracer.start_as_current_span("monitor-model") as span:
        configure_mlflow()
        champion = load_champion()
        if champion is None:
            logger.warning("Pas de champion : rien à surveiller.")
            return {"status": "no_champion"}

        end = datetime.now(UTC)
        start = end - timedelta(days=window_days)
        store = SqlAlchemyOrderStore(DATABASE_URL)
        current = store.predicted_orders_since(start)
        if current.empty:
            logger.warning("Aucune prédiction depuis %s : rien à surveiller.", start.isoformat())
            return {"status": "no_predictions", "champion_version": champion.version}

        training_orders = _training_orders(champion, store, start)
        if training_orders.empty:
            logger.warning("Données d'entraînement du champion introuvables : pas de référence.")
            return {"status": "no_reference", "champion_version": champion.version}

        versions = current["model_version"].unique()
        result = monitor(
            reference_frame(training_orders, champion.model), current,
            decision_thresholds(versions), champion.version,
        )
        training_roc_auc = training_scores(result.quality)
        found = alerts(result, training_roc_auc)
        run_id = log_monitoring_run(result, champion.version, (start, end), found)
        span.set_attributes(
            {"model_version": champion.version, "mlflow.run_id": run_id,
             "orders.current": result.current_rows, "orders.labeled": result.labeled_rows,
             "orders.champion": result.champion_rows,
             "drift_share": result.drift_share, "alerts": len(found)}
        )
    report_monitoring(result, champion.version, training_roc_auc, found)
    return {
        "status": "alert" if found else "ok",
        "champion_version": champion.version,
        "mlflow_run_id": run_id,
        "current_rows": result.current_rows,
        "labeled_rows": result.labeled_rows,
        "drift_share": result.drift_share,
        "positive_rate_shift": result.positive_rate_shift,
        "quality": result.quality,
        "alerts": found,
    }


def _training_orders(
    champion: Champion, store: SqlAlchemyOrderStore, before: datetime
) -> pd.DataFrame:
    """Données d'entraînement du champion, pour lui comparer la production.

    Son snapshot DuckLake s'il en a un ; les données synthétiques s'il a été entraîné
    dessus (générateur déterministe : les mêmes lignes) ; sinon l'historique étiqueté
    antérieur à la période surveillée.
    """
    if champion.ducklake_snapshot is not None:
        snapshots = DuckLakeSnapshotStore(DUCKLAKE_CATALOG_URL, DUCKLAKE_DATA_PATH)
        return snapshots.read(champion.ducklake_snapshot)
    if champion.data_source == "synthetic":
        return CollectDev().collect_data()
    labeled = store.export_labeled_orders()
    return labeled[labeled["order_date"] < before.replace(tzinfo=None)]


@contextmanager
def _run_telemetry(name: str, attributes: dict) -> Iterator[None]:
    """Télémétrie d'un run : initialisée dans son processus, envoyée avant qu'il se termine.

    `serve()` exécute chaque run dans un nouveau processus, où la télémétrie de serve.py
    n'existe pas (l'initialiser est sans effet si elle l'est déjà). Le span racine est
    CONSUMER : Traceway en fait une tâche de fond (onglet Tasks) ; INTERNAL serait ignoré.
    """
    setup_telemetry("express-delivery-orchestrator", log_level=LOG_LEVEL)
    attach_log_handler()  # Prefect a pu reconfigurer `logging` depuis le démarrage
    try:
        kind = trace.SpanKind.CONSUMER
        with tracer.start_as_current_span(name, kind=kind, attributes=attributes):
            yield
    finally:
        flush_telemetry()


@flow(name="erp-pipeline", log_prints=True)
def erp_pipeline(min_new_orders: int = RETRAIN_MIN_NEW_ORDERS, force_retrain: bool = False) -> dict:
    """Import ERP, puis réentraînement si utile. L'API recharge seule un nouveau champion."""
    with _run_telemetry("erp-pipeline", {"force_retrain": force_retrain}):
        imported = import_erp_task()
        result = {"import": imported, "training": None}
        if decide_retraining_task(min_new_orders, force_retrain):
            result["training"] = train_task()
    return result


@flow(name="model-monitoring", log_prints=True)
def model_monitoring(window_days: int = MODEL_MONITORING_WINDOW_DAYS) -> dict:
    """Surveille le modèle en service : dérive et performance réelle (ADR-0017).

    Une alerte prévient un humain ; elle ne déclenche aucun réentraînement.
    """
    with _run_telemetry("model-monitoring", {"window_days": window_days}):
        return monitor_model_task(window_days)
