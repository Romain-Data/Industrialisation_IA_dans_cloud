"""Observabilité OpenTelemetry : métriques, traces et logs vers Traceway (ADR-0014 à 0016).

- Métriques : exposées au format Prometheus si demandé (`GET /metrics` du contrat), et
  envoyées en OTLP quand `OTEL_EXPORTER_OTLP_ENDPOINT` est défini.
- Traces et logs : envoyés en OTLP seulement si `OTEL_EXPORTER_OTLP_ENDPOINT` est défini.
  Sans cette variable (développement, tests, CI), rien ne sort du processus.

La configuration suit les variables standard d'OpenTelemetry (`OTEL_EXPORTER_OTLP_HEADERS`,
`OTEL_RESOURCE_ATTRIBUTES`, `OTEL_SERVICE_NAME`…). Traceway n'accepte que l'OTLP en HTTP :
les exportateurs utilisés ici sont ceux du paquet `otlp-proto-http`, jamais gRPC.
"""

import logging
import os
import threading
import tomllib
from collections.abc import Mapping, MutableMapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from opentelemetry import metrics, propagate, trace
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.exporter.prometheus import PrometheusMetricReader
from opentelemetry.instrumentation.logging.handler import LoggingHandler
from opentelemetry.instrumentation.pymongo import PymongoInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.logs import get_logger_provider, set_logger_provider
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.metrics import (
    Counter,
    Histogram,
    MeterProvider,
    ObservableCounter,
    ObservableGauge,
    ObservableUpDownCounter,
    UpDownCounter,
)
from opentelemetry.sdk.metrics.export import (
    AggregationTemporality,
    MetricReader,
    PeriodicExportingMetricReader,
)
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.sampling import (
    Decision,
    ParentBased,
    Sampler,
    SamplingResult,
)
from opentelemetry.trace import Link, SpanKind
from opentelemetry.util.types import Attributes
from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, generate_latest

logger = logging.getLogger(__name__)

# Journaux jamais exportés : accès HTTP (adresses IP, ADR-0016) et bruit des bibliothèques.
EXCLUDED_LOGGERS = ("uvicorn.access", "opentelemetry", "pika", "urllib3", "httpx", "httpcore")
# Routes jamais tracées : sondes appelées en boucle, scrape Prometheus, connexion SSE longue.
EXCLUDED_PATH_PREFIXES = ("/health", "/metrics", "/v1/events/predictions")
# Traceway enregistre chaque point reçu : en temporalité cumulative, un compteur afficherait
# son total depuis le démarrage. Delta : chaque export ne porte que la dernière minute.
DELTA = {
    kind: AggregationTemporality.DELTA
    for kind in (Counter, UpDownCounter, Histogram, ObservableCounter, ObservableUpDownCounter)
}
# Journaux qui reçoivent l'export : la racine, et ceux de Prefect qui n'y remontent pas
# (`prefect.extra` a `propagate: false` dans la configuration de Prefect).
EXPORTED_LOGGERS = ("", "prefect", "prefect.extra")


@dataclass(frozen=True)
class TelemetryState:
    """Ce qui a été activé dans ce processus."""

    otlp: bool
    prometheus: bool


class _Registry:  # pylint: disable=too-few-public-methods
    """État de la télémétrie du processus : initialisée une seule fois."""

    lock = threading.Lock()
    state: TelemetryState | None = None
    log_handler: logging.Handler | None = None


class DropOrphanClientSpans(Sampler):
    """Écarte les requêtes SQL ou MongoDB qui ne font partie d'aucune trace.

    Les sondes de santé, le rechargement du modèle et le flux ERP interrogent les bases
    en boucle, hors de toute requête tracée : sans ce filtre, chacune deviendrait une trace
    isolée. Les mêmes requêtes faites pendant une trace sont gardées (`ParentBased`).
    """

    def should_sample(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        parent_context: Context | None,
        trace_id: int,
        name: str,
        kind: SpanKind | None = None,
        attributes: Attributes = None,
        links: Sequence[Link] | None = None,
        trace_state: object = None,
    ) -> SamplingResult:
        if kind == SpanKind.CLIENT:
            return SamplingResult(Decision.DROP)
        return SamplingResult(Decision.RECORD_AND_SAMPLE, attributes)

    def get_description(self) -> str:
        return "DropOrphanClientSpans"


class ExcludeLoggers(logging.Filter):  # pylint: disable=too-few-public-methods
    """Filtre les journaux à ne pas exporter (voir EXCLUDED_LOGGERS)."""

    def filter(self, record: logging.LogRecord) -> bool:
        return not record.name.startswith(EXCLUDED_LOGGERS)


def otlp_enabled() -> bool:
    """Vrai si une destination OTLP est configurée (Traceway)."""
    return bool(os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"))


def setup_telemetry(
    service_name: str, prometheus: bool = False, log_level: str = "INFO"
) -> TelemetryState:
    """Initialise OpenTelemetry pour ce processus.

    Un seul appel est pris en compte ; les suivants renvoient l'état déjà en place.
    `prometheus=True` : les métriques sont aussi lisibles par `prometheus_text()` (API).
    """
    with _Registry.lock:
        if _Registry.state is not None:
            return _Registry.state

        resource = Resource.create(_resource_attributes(service_name))
        otlp = otlp_enabled()

        readers: list[MetricReader] = []
        if prometheus:
            readers.append(PrometheusMetricReader())
        if otlp:
            exporter = OTLPMetricExporter(preferred_temporality={**DELTA, ObservableGauge: AggregationTemporality.CUMULATIVE})
            readers.append(PeriodicExportingMetricReader(exporter))
        if readers:
            metrics.set_meter_provider(MeterProvider(resource=resource, metric_readers=readers))

        if otlp:
            _setup_traces(resource)
            _setup_logs(resource, log_level)
            SQLAlchemyInstrumentor().instrument()
            PymongoInstrumentor().instrument()
            logger.info("Télémétrie OTLP active pour %s.", service_name)

        _Registry.state = TelemetryState(otlp=otlp, prometheus=prometheus)
        return _Registry.state


def flush_telemetry(timeout_millis: int = 10_000) -> None:
    """Envoie tout de suite les traces, logs et métriques en attente.

    À appeler à la fin d'un processus de courte durée : un run Prefect s'exécute dans un
    processus à part, qui peut se terminer avant l'export périodique.
    """
    for provider in (trace.get_tracer_provider(), get_logger_provider(), metrics.get_meter_provider()):
        force_flush = getattr(provider, "force_flush", None)
        if callable(force_flush):
            force_flush(timeout_millis)


def _resource_attributes(service_name: str) -> dict[str, str]:
    """Nom et version du service ; `OTEL_SERVICE_NAME` et `OTEL_RESOURCE_ATTRIBUTES` gardent la main.

    La version permet à Traceway de comparer les versions déployées entre elles.
    """
    attributes = {"service.name": os.getenv("OTEL_SERVICE_NAME", service_name)}
    if "service.version" not in os.getenv("OTEL_RESOURCE_ATTRIBUTES", ""):
        version = _project_version()
        if version:
            attributes["service.version"] = version
    return attributes


def _project_version() -> str | None:
    """Version de `pyproject.toml` (copié dans l'image), seule source de vérité de la version."""
    try:
        with (Path(__file__).resolve().parents[2] / "pyproject.toml").open("rb") as file:
            return tomllib.load(file)["project"]["version"]
    except (OSError, KeyError, tomllib.TOMLDecodeError):
        return None


def _setup_traces(resource: Resource) -> None:
    provider = TracerProvider(resource=resource, sampler=ParentBased(DropOrphanClientSpans()))
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)


def _setup_logs(resource: Resource, level: str) -> None:
    provider = LoggerProvider(resource=resource)
    provider.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter()))
    set_logger_provider(provider)

    handler = LoggingHandler(level=logging.getLevelName(level.upper()), logger_provider=provider)
    handler.addFilter(ExcludeLoggers())
    _Registry.log_handler = handler
    attach_log_handler()


def attach_log_handler() -> None:
    """Branche l'export des logs (s'il est actif) sur les journaux de EXPORTED_LOGGERS.

    Sans effet si l'export n'est pas actif ou déjà branché. À rappeler si une bibliothèque
    reconfigure `logging` après le démarrage, comme Prefect.
    """
    handler = _Registry.log_handler
    if handler is None:
        return
    for name in EXPORTED_LOGGERS:
        target = logging.getLogger(name)
        # Un journal qui remonte déjà à la racine y est exporté : le brancher aussi
        # enverrait chaque message deux fois (c'est le cas de "prefect" par défaut).
        reaches_root = name != "" and target.propagate and handler in logging.getLogger().handlers
        if handler not in target.handlers and not reaches_root:
            target.addHandler(handler)
    # Nos journaux applicatifs (src.*) au niveau demandé, ceux des bibliothèques inchangés.
    logging.getLogger("src").setLevel(handler.level or logging.INFO)


def _excluded_request(scope: MutableMapping[str, Any]) -> bool:
    return str(scope.get("path", "")).startswith(EXCLUDED_PATH_PREFIXES)


def fastapi_telemetry() -> dict[str, Any]:
    """Réglages de la télémétrie intégrée à FastAPI (`FastAPI(telemetry=...)`).

    FastAPI trace chaque requête et mesure débit et latence avec les fournisseurs globaux
    configurés par `setup_telemetry`. `auto_configure=False` : FastAPI n'ajoute pas ses
    propres exportateurs, sinon chaque span partirait deux fois. Sondes, scrape et flux
    SSE sont exclus (ADR-0014, ADR-0015).
    """
    return {"auto_configure": False, "exclude": _excluded_request}


def prometheus_text() -> tuple[bytes, str]:
    """Métriques au format d'exposition Prometheus (corps, type de contenu)."""
    return generate_latest(REGISTRY), CONTENT_TYPE_LATEST


def inject_trace_context() -> dict[str, str]:
    """En-têtes W3C (`traceparent`) de la trace en cours, à joindre à un message."""
    carrier: dict[str, str] = {}
    propagate.inject(carrier)
    return carrier


def extract_trace_context(carrier: Mapping[str, object] | None) -> Context:
    """Contexte de trace transmis par un message (contexte vide sinon)."""
    headers = {key: str(value) for key, value in (carrier or {}).items()}
    return propagate.extract(headers)
