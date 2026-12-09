"""Orchestration Prefect : décision de réentraînement et flow ERP complet (ADR-0009)."""

from datetime import UTC, datetime

import pytest
from mlflow import MlflowClient
from prefect.testing.utilities import prefect_test_harness

from src.domain.classifier import decide
from src.domain.features import FEATURE_COLUMNS
from src.infrastructure.dev.in_memory_order_repository import InMemoryOrderRepository
from src.infrastructure.order_store import SqlAlchemyOrderStore
from src.orchestration import flows
from src.training.registry import load_champion, promote_version
from src.training.retraining import should_retrain
from tests.erp_simulator import erp_orders
from tests.test_erp_import import to_labeled_entity

# --- Décision de réentraînement -------------------------------------------------------------


@pytest.mark.parametrize(
    ("labeled", "seen", "minimum", "expected"),
    [
        (30, None, 500, False),  # trop peu de données pour un premier entraînement
        (300, None, 500, True),  # jamais entraîné sur ces données : on entraîne
        (1200, 1000, 500, False),  # 200 nouvelles commandes seulement
        (1500, 1000, 500, True),  # 500 nouvelles commandes : on réentraîne
    ],
)
def test_should_retrain(labeled, seen, minimum, expected):
    assert should_retrain(labeled, seen, minimum) is expected


# --- Flow complet, avec le moteur Prefect ---------------------------------------------------


class ClosableInMemoryRepository(InMemoryOrderRepository):
    """ERP en mémoire, avec la même interface de fermeture que MongoOrderRepository."""

    def close(self):
        """Rien à fermer en mémoire."""


@pytest.fixture(scope="module")
def prefect_server():
    with prefect_test_harness():
        yield


@pytest.fixture
def erp(monkeypatch, tmp_path, database_url):
    """Flows branchés sur une base temporaire, un DuckLake temporaire et un ERP en mémoire."""
    monkeypatch.chdir(tmp_path)
    repository = ClosableInMemoryRepository([to_labeled_entity(o) for o in erp_orders(300)])
    monkeypatch.setattr(flows, "MongoOrderRepository", lambda *args, **kwargs: repository)
    monkeypatch.setattr(flows, "DATABASE_URL", database_url)
    monkeypatch.setattr(flows, "DUCKLAKE_CATALOG_URL", f"sqlite:///{tmp_path / 'lake.sqlite'}")
    monkeypatch.setattr(flows, "DUCKLAKE_DATA_PATH", tmp_path / "lake")
    return repository


def test_pipeline_imports_then_trains_when_enough_new_data(prefect_server, erp):
    result = flows.erp_pipeline(min_new_orders=100)

    assert result["import"]["imported"] == 300
    assert result["training"]["data_source"] == "ducklake"
    assert result["training"]["roc_auc"] > 0.5


def test_pipeline_does_not_retrain_without_enough_new_data(prefect_server, erp):
    flows.erp_pipeline(min_new_orders=100)
    for order in erp_orders(20, first_sequence=301):
        entity, label = to_labeled_entity(order)
        erp._orders[entity.order_id], erp._labels[entity.order_id] = entity, label

    result = flows.erp_pipeline(min_new_orders=100)

    assert result["import"]["imported"] == 20
    assert result["training"] is None


def test_forced_retraining_ignores_the_threshold(prefect_server, erp):
    flows.erp_pipeline(min_new_orders=100)

    result = flows.erp_pipeline(min_new_orders=100, force_retrain=True)

    assert result["import"]["imported"] == 0
    assert result["training"] is not None


def test_pipeline_sets_up_and_flushes_telemetry_in_its_own_process(prefect_server, erp, monkeypatch):
    """`serve()` lance chaque run dans un nouveau processus : le flow initialise la
    télémétrie lui-même et l'envoie avant de rendre la main."""
    calls = []
    monkeypatch.setattr(flows, "setup_telemetry", lambda name, **kwargs: calls.append(("setup", name)))
    monkeypatch.setattr(flows, "flush_telemetry", lambda: calls.append(("flush", None)))

    flows.erp_pipeline(min_new_orders=100)

    assert calls == [("setup", "express-delivery-orchestrator"), ("flush", None)]


# --- Monitoring du modèle (ADR-0017) --------------------------------------------------------


def test_model_monitoring_without_champion_does_nothing(prefect_server, erp):
    assert flows.model_monitoring()["status"] == "no_champion"


def test_model_monitoring_archives_its_report_in_mlflow(prefect_server, erp, database_url):
    """Modèle entraîné par le pipeline et promu, puis ses prédictions sur les commandes."""
    flows.erp_pipeline(min_new_orders=100)
    if load_champion() is None:  # sur 300 commandes, le garde-fou peut en faire un challenger
        promote_version()
    champion = load_champion()
    store = SqlAlchemyOrderStore(database_url)
    orders = store.export_labeled_orders()
    probabilities = champion.model.predict_proba(orders[FEATURE_COLUMNS])[:, 1]
    decisions = decide(champion.model, probabilities)
    for order_id, probability, eligible in zip(
        orders["order_id"], probabilities, decisions, strict=True
    ):
        store.save_prediction({
            "order_id": order_id, "express_eligible": bool(eligible),
            "decision": "oui" if eligible else "non",
            "probability": float(probability), "model_version": champion.version,
            "predicted_at": datetime.now(UTC),
        })

    result = flows.model_monitoring()

    assert result["champion_version"] == champion.version
    assert result["current_rows"] == result["labeled_rows"] == 300
    assert champion.version in result["quality"]
    run = MlflowClient().get_run(result["mlflow_run_id"])
    assert run.data.tags["champion_version"] == champion.version
    assert "drift_share" in run.data.metrics
    artifacts = {artifact.path for artifact in MlflowClient().list_artifacts(run.info.run_id, "evidently")}
    assert {"evidently/drift.html", f"evidently/quality-{champion.version}.html"} <= artifacts
