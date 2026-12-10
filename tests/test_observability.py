"""Observabilité (ADR-0014 à 0016) : /metrics, /health/system, traces et logs."""

import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from src.abstraction.order_queue import TRACE_CONTEXT_KEY
from src.domain.entities import ImportReport
from src.infrastructure import telemetry
from src.infrastructure.dev.order_queue import InMemoryOrderQueue
from src.infrastructure.import_journal import SqlAlchemyImportJournal
from src.infrastructure.order_store import SqlAlchemyOrderStore
from src.infrastructure.telemetry import (
    DropOrphanClientSpans,
    ExcludeLoggers,
    extract_trace_context,
    inject_trace_context,
)
from src.serving.api import create_app
from src.serving.events import order_created_event
from src.serving.system_health import erp_import_state, system_health
from src.serving.worker import OrderWorker
from src.training.reporting import report_training, training_summary
from tests.conftest import NO_RELOAD, VALID_ORDER, FakeModel


@pytest.fixture(scope="module")
def spans():
    """Fournisseur de traces en mémoire (le fournisseur global ne se définit qu'une fois)."""
    exporter = InMemorySpanExporter()
    provider = trace.get_tracer_provider()
    if not isinstance(provider, TracerProvider):
        provider = TracerProvider()
        trace.set_tracer_provider(provider)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return exporter


# --- /metrics (contrat, séance 7)


def test_metrics_endpoint_exposes_prometheus_text(client, valid_order):
    client.post("/v1/predictions", json=valid_order)

    response = client.get("/metrics")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert "predictions_total" in response.text
    assert "orders_queue_depth" in response.text


# --- /health/system


def test_system_health_is_ok_without_orchestrator(client):
    response = client.get("/health/system")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["checks"]["orchestrator"] == "not_monitored"
    assert body["checks"]["model_registry"] == "reachable"
    assert body["checks"]["queue"] == "reachable"


def test_system_health_is_degraded_but_200_when_orchestrator_is_down(database_url):
    # Port 9 (discard) : rien n'y écoute, la connexion est refusée tout de suite.
    app = create_app(
        database_url, model_loader=FakeModel, prefect_api_url="http://127.0.0.1:9/api", **NO_RELOAD
    )
    with TestClient(app) as client:
        response = client.get("/health/system")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "degraded"
    assert body["checks"]["orchestrator"] == "unreachable"
    assert body["checks"]["erp_import"] == "never"
    # /health/ready ne dépend pas de l'orchestrateur.
    assert body["checks"]["model"] == "loaded"


def test_erp_import_state_depends_on_age():
    now = datetime.now(UTC)
    assert erp_import_state(None, timedelta(hours=2)) == "never"
    assert erp_import_state(now - timedelta(minutes=30), timedelta(hours=2)) == "recent"
    assert erp_import_state(now - timedelta(hours=3), timedelta(hours=2)) == "stale"


def test_failing_check_gives_a_state_not_an_error():
    def broken():
        raise ConnectionError

    status, states = system_health({"model": lambda: "loaded", "erp": broken})

    assert status == "degraded"
    assert states == {"model": "loaded", "erp": "unreachable"}


def test_import_journal_returns_last_import_time(database_url):
    journal = SqlAlchemyImportJournal(database_url)
    assert journal.last_import_at("erp-mongodb") is None

    finished = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
    report = ImportReport(started_at=finished - timedelta(minutes=1))
    report.finished_at = finished
    journal.record("erp-mongodb", report)

    assert journal.last_import_at("erp-mongodb") == finished


# --- Traces (ADR-0015)


def test_worker_continues_the_trace_of_the_publisher(spans, database_url):
    store = SqlAlchemyOrderStore(database_url)
    queue = InMemoryOrderQueue()
    worker = OrderWorker(queue, store, lambda: FakeModel(0.8))
    order = {**VALID_ORDER, "order_id": "CMD-TRACE-1"}
    store.save(order)
    spans.clear()

    with trace.get_tracer("test").start_as_current_span("POST /v1/orders") as parent:
        queue.publish(order_created_event(order), inject_trace_context())
    assert worker.process_one() is True

    handled = [span for span in spans.get_finished_spans() if span.name == "worker.handle_order"]
    assert len(handled) == 1
    assert handled[0].context.trace_id == parent.get_span_context().trace_id
    assert handled[0].attributes["order_id"] == "CMD-TRACE-1"
    assert handled[0].attributes["decision"]


def test_in_memory_queue_keeps_events_unchanged_without_trace():
    queue = InMemoryOrderQueue()
    queue.publish({"n": 1}, {})

    assert queue.consume(timeout=0) == {"n": 1}


def test_in_memory_queue_carries_trace_context():
    queue = InMemoryOrderQueue()
    queue.publish({"n": 1}, {"traceparent": "00-" + "1" * 32 + "-" + "2" * 16 + "-01"})

    event = queue.consume(timeout=0)

    context = extract_trace_context(event[TRACE_CONTEXT_KEY])
    assert trace.get_current_span(context).get_span_context().trace_id == int("1" * 32, 16)


def test_orphan_database_spans_are_dropped_but_server_spans_kept():
    sampler = DropOrphanClientSpans()

    client = sampler.should_sample(None, 1, "SELECT", kind=trace.SpanKind.CLIENT)
    server = sampler.should_sample(None, 1, "GET /v1/orders", kind=trace.SpanKind.SERVER)

    assert not client.decision.is_sampled()
    assert server.decision.is_sampled()


# --- Logs (ADR-0016)


@pytest.mark.parametrize(
    ("logger_name", "exported"),
    [("uvicorn.access", False), ("pika.connection", False), ("src.serving.worker", True),
     ("prefect.task_runs", True)],
)
def test_access_logs_with_ip_addresses_are_not_exported(logger_name, exported):
    record = logging.LogRecord(logger_name, logging.INFO, __file__, 1, "message", None, None)

    assert ExcludeLoggers().filter(record) is exported


def test_training_summary_reads_mlflow_and_report_logs_it(caplog):
    run = SimpleNamespace(
        data=SimpleNamespace(
            tags={
                "promotion_decision": "challenger",
                "guardrail_failures": "part d'éligibles décalée de -21.0%",
            },
            params={"training_rows": "1200"},
            metrics={"roc_auc": 0.91, "precision": 0.87, "recall": 0.8},
        )
    )
    client = SimpleNamespace(
        get_run=lambda run_id: run,
        search_model_versions=lambda query: [SimpleNamespace(version="7")],
    )

    summary = training_summary("abc123", client=client)
    with caplog.at_level(logging.INFO, logger="src.training.reporting"):
        report_training(summary)

    assert summary["model_version"] == "7"
    assert summary["promotion_decision"] == "challenger"
    record = caplog.records[-1]
    assert record.promotion_decision == "challenger"
    assert record.roc_auc == 0.91
    assert "version 7" in record.getMessage()
    # Le motif du challenger se lit dans le log, sans accès à MLflow (ADR-0010).
    assert record.levelno == logging.WARNING
    assert record.guardrail_failures == "part d'éligibles décalée de -21.0%"
    assert "part d'éligibles décalée de -21.0%" in record.getMessage()


def test_training_report_without_guardrail_failure_stays_informative(caplog):
    summary = {"model_version": "8", "promotion_decision": "champion", "roc_auc": 0.9}

    with caplog.at_level(logging.INFO, logger="src.training.reporting"):
        report_training(summary)

    record = caplog.records[-1]
    assert record.levelno == logging.INFO
    assert not hasattr(record, "guardrail_failures")
    assert record.getMessage() == "Entraînement terminé : version 8, décision champion."


def test_requests_are_traced_but_health_probes_are_not(spans, client, valid_order):
    spans.clear()

    client.get("/health/ready")
    client.post("/v1/predictions", json=valid_order)

    server_spans = [s for s in spans.get_finished_spans() if s.kind == trace.SpanKind.SERVER]
    routes = {s.attributes.get("http.route") for s in server_spans}
    assert "/v1/predictions" in routes
    assert not any(str(route).startswith("/health") for route in routes)


def test_unhandled_error_is_recorded_on_the_request_span(spans, database_url, valid_order):
    class BrokenModel:
        def predict_proba(self, data):
            raise RuntimeError("panne du modèle")

    app = create_app(database_url, model_loader=BrokenModel, **NO_RELOAD)
    spans.clear()
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post("/v1/predictions", json=valid_order)

    assert response.status_code == 500
    assert "panne" not in response.text  # aucun détail interne dans la réponse (ADR-0005)
    request_span = next(
        s for s in spans.get_finished_spans()
        if s.kind == trace.SpanKind.SERVER and s.attributes.get("http.route") == "/v1/predictions"
    )
    assert any(event.name == "exception" for event in request_span.events)


def test_log_handler_is_not_attached_twice_on_the_same_path(monkeypatch):
    """Un journal qui remonte à la racine n'a pas son propre handler : un seul export par message."""
    handler = logging.Handler()
    monkeypatch.setattr(telemetry._Registry, "log_handler", handler)
    root, prefect_logger = logging.getLogger(), logging.getLogger("prefect")
    monkeypatch.setattr(prefect_logger, "propagate", True)
    try:
        telemetry.attach_log_handler()
        assert handler in root.handlers
        assert handler not in prefect_logger.handlers
    finally:
        for name in telemetry.EXPORTED_LOGGERS:
            logging.getLogger(name).removeHandler(handler)


def test_prediction_metrics_carry_the_served_registry_version():
    """Les prédictions sont comptées sous la version MLflow servie, comme `model.served`."""
    from src.serving import metrics

    previous = metrics._sources.get("model_version")
    metrics.observe_served_model(lambda: "7")
    try:
        before = _metric_value("predictions_total", 'model_version="7"')
        metrics.record_prediction({"decision": "oui", "model_version": "2.0.0", "latency_ms": 1.0})
        assert _metric_value("predictions_total", 'model_version="7"') == before + 1
    finally:
        if previous is None:
            metrics._sources.pop("model_version", None)
        else:
            metrics._sources["model_version"] = previous


def _metric_value(name: str, label: str) -> float:
    from src.infrastructure.telemetry import prometheus_text

    body, _ = prometheus_text()
    for line in body.decode().splitlines():
        if line.startswith(name + "{") and label in line:
            return float(line.rsplit(" ", 1)[1])
    return 0.0
