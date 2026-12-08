"""Flows Prefect : import ERP horaire, puis réentraînement s'il y a assez de nouvelles données.

L'entraînement est un processus d'exécution, pas une étape de construction de
l'application : il est orchestré ici, jamais par la CI/CD (cours #4, ADR-0009).

Chaque étape est une tâche Prefect : reprises automatiques en cas d'échec, durée et
résultat visibles dans l'interface, et l'enchaînement s'arrête proprement si une étape
échoue (pas d'entraînement sur un import raté).

Supervision (ADR-0015, ADR-0016) : chaque tâche ouvre un span OpenTelemetry, enfant de
celui du flow, et les logs partent vers Traceway quand la télémétrie est active.
"""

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
    RETRAIN_MIN_NEW_ORDERS,
)
from src.etl.erp_import import import_erp_orders
from src.infrastructure.collect_ducklake import CollectDuckLake
from src.infrastructure.ducklake_store import DuckLakeSnapshotStore
from src.infrastructure.import_journal import SqlAlchemyImportJournal
from src.infrastructure.mongo_order_repository import MongoOrderRepository
from src.infrastructure.order_store import SqlAlchemyOrderStore
from src.infrastructure.telemetry import (
    attach_log_handler,
    flush_telemetry,
    setup_telemetry,
)
from src.training.pipeline import run_training
from src.training.reporting import report_training, training_summary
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
             "promotion_decision": str(summary["promotion_decision"])}
        )
    report_training(summary)
    return {"run_id": run_id, **collector.tracking_params, **metrics}


@flow(name="erp-pipeline", log_prints=True)
def erp_pipeline(min_new_orders: int = RETRAIN_MIN_NEW_ORDERS, force_retrain: bool = False) -> dict:
    """Import ERP, puis réentraînement si utile. L'API recharge seule un nouveau champion."""
    # `serve()` exécute chaque run dans un nouveau processus : la télémétrie de serve.py n'y
    # est pas, il faut l'initialiser ici (sans effet si elle l'est déjà), puis tout envoyer
    # avant la fin du processus.
    setup_telemetry("express-delivery-orchestrator", log_level=LOG_LEVEL)
    attach_log_handler()  # Prefect a pu reconfigurer `logging` depuis le démarrage
    try:
        # CONSUMER : Traceway fait d'un span racine CONSUMER une tâche de fond (onglet
        # Tasks) ; un span racine INTERNAL serait ignoré.
        with tracer.start_as_current_span(
            "erp-pipeline",
            kind=trace.SpanKind.CONSUMER,
            attributes={"force_retrain": force_retrain},
        ):
            imported = import_erp_task()
            result = {"import": imported, "training": None}
            if decide_retraining_task(min_new_orders, force_retrain):
                result["training"] = train_task()
        return result
    finally:
        flush_telemetry()
