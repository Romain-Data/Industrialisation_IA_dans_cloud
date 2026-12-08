"""Métriques applicatives de l'API et du worker (ADR-0014).

Les instruments passent par l'API OpenTelemetry : sans fournisseur configuré (tests),
ils ne font rien. `setup_telemetry` décide où partent les mesures (Prometheus, OTLP).
"""

from collections.abc import Callable, Iterable

from opentelemetry import metrics
from opentelemetry.metrics import CallbackOptions, Observation

_meter = metrics.get_meter("express-delivery.serving")

predictions = _meter.create_counter(
    "predictions", unit="{prediction}", description="Prédictions calculées, par décision et version"
)
prediction_duration = _meter.create_histogram(
    "prediction.duration", unit="ms", description="Durée du calcul d'une prédiction"
)
worker_errors = _meter.create_counter(
    "worker.errors", unit="{error}", description="Commandes non prédites par le worker, par motif"
)
erp_stream_orders = _meter.create_counter(
    "erp_stream.orders", unit="{order}", description="Commandes reçues par le flux ERP temps réel"
)
sse_events_dropped = _meter.create_counter(
    "sse.events.dropped", unit="{event}", description="Événements abandonnés (navigateur trop lent)"
)
model_reload_errors = _meter.create_counter(
    "model.reload.errors", unit="{error}", description="Lectures du registre MLflow en échec"
)


def record_prediction(prediction: dict) -> None:
    """Compte une prédiction et sa durée (`latency_ms`, mesurée par compute_prediction).

    `model_version` est la version du registre MLflow servie (celle de `model.served` et des
    métriques d'entraînement), pas le champ `model_version` du contrat, qui est fixe.
    """
    version = str(_read("model_version") or prediction.get("model_version"))
    predictions.add(1, {"decision": str(prediction.get("decision")), "model_version": version})
    if prediction.get("latency_ms") is not None:
        prediction_duration.record(prediction["latency_ms"], {"model_version": version})


# Sources des jauges, branchées par l'application au démarrage (une seule à la fois).
_sources: dict[str, Callable[[], object]] = {}


def observe_queue_depth(read_depth: Callable[[], int | None]) -> None:
    """Branche la jauge `orders.queue.depth` sur la file en service."""
    _sources["queue_depth"] = read_depth


def observe_served_model(read_version: Callable[[], str | None]) -> None:
    """Branche la jauge `model.served` (valeur 1, attribut `model_version`)."""
    _sources["model_version"] = read_version


def _read(name: str) -> object:
    source = _sources.get(name)
    if source is None:
        return None
    try:
        return source()
    except Exception:  # noqa: BLE001 - une source injoignable ne casse pas la collecte
        return None


def _queue_depth(_options: CallbackOptions) -> Iterable[Observation]:
    depth = _read("queue_depth")
    return [] if depth is None else [Observation(depth)]


def _served_model(_options: CallbackOptions) -> Iterable[Observation]:
    version = _read("model_version")
    return [] if version is None else [Observation(1, {"model_version": str(version)})]


_meter.create_observable_gauge(
    "orders.queue.depth",
    callbacks=[_queue_depth],
    unit="{order}",
    description="Commandes en attente de prédiction",
)
_meter.create_observable_gauge(
    "model.served", callbacks=[_served_model], description="Version du modèle servi (valeur 1)"
)
