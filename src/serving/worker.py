"""Worker qui consomme la file des commandes et enregistre leurs prédictions (ADR-0006)."""

import logging
import threading
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from opentelemetry import trace
from opentelemetry.trace import SpanKind

from src.abstraction.order_queue import TRACE_CONTEXT_KEY, OrderQueue
from src.abstraction.order_store import OrderStore
from src.abstraction.prediction_events import PredictionEvents
from src.domain.classifier import Classifier
from src.infrastructure.telemetry import extract_trace_context
from src.serving import metrics
from src.serving.schemas import Prediction, PredictionEvent
from src.serving.service import compute_prediction

logger = logging.getLogger(__name__)
tracer = trace.get_tracer("express-delivery.worker")


class OrderWorker:
    """Consomme les événements de commande et enregistre leur prédiction."""

    def __init__(
        self,
        order_queue: OrderQueue,
        order_store: OrderStore,
        get_model: Callable[[], Classifier | None],
        prediction_events: PredictionEvents | None = None,
    ) -> None:
        self._queue = order_queue
        self._events = prediction_events
        self._store = order_store
        self._get_model = get_model
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def process_one(self, timeout: float = 0.0) -> bool:
        """Traite au plus un événement. Retourne False si la file est vide."""
        event = self._queue.consume(timeout)

        if event is None:
            return False

        self._handle(event)
        return True

    def _handle(self, event: dict[str, Any]) -> None:
        """Prédit une commande, dans la trace de la requête qui l'a publiée (ADR-0015)."""
        parent = extract_trace_context(event.get(TRACE_CONTEXT_KEY))
        order = dict(event["order"])
        order_id = order.pop("order_id")
        with tracer.start_as_current_span(
            "worker.handle_order",
            context=parent,
            kind=SpanKind.CONSUMER,
            attributes={"order_id": order_id},
        ) as span:
            model = self._get_model()

            if model is None:
                metrics.worker_errors.add(1, {"reason": "model_unavailable"})
                logger.warning("Modèle indisponible, commande %s non prédite.", order_id)
                return

            try:
                prediction = compute_prediction(order_id, order, model)
            except ValueError:
                metrics.worker_errors.add(1, {"reason": "invalid_order"})
                logger.exception("Commande %s invalide, prédiction ignorée.", order_id)
                return

            span.set_attribute("model_version", str(prediction["model_version"]))
            span.set_attribute("decision", str(prediction["decision"]))
            self._store.save_prediction(prediction)
            metrics.record_prediction(prediction)
            self._announce(prediction)

    def _announce(self, prediction: dict[str, Any]) -> None:
        """Diffuse la prédiction enregistrée (page du logisticien, ADR-0013)."""
        if self._events is None:
            return
        event = PredictionEvent(
            event_id=str(uuid.uuid4()),
            event_type="prediction.created",
            occurred_at=datetime.now(UTC),
            prediction=Prediction(**prediction),
        )
        try:
            self._events.publish(event.model_dump(mode="json"))
        except Exception:  # la prédiction est en base : seule la notification est perdue
            metrics.worker_errors.add(1, {"reason": "broadcast_failed"})
            logger.exception("Prédiction %s non diffusée.", prediction["order_id"])

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.process_one(timeout=0.2)
            except Exception:
                metrics.worker_errors.add(1, {"reason": "unexpected"})
                logger.exception("Erreur inattendue dans le worker.")

    def start(self) -> None:
        """Démarre le thread du worker (thread démon, arrêté avec l'API)."""
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="order-worker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Demande l'arrêt du worker et attend la fin du traitement en cours (2 s au plus)."""
        self._stop.set()

        if self._thread is not None:
            self._thread.join(timeout=2)

    def is_alive(self) -> bool:
        """Indique si le thread du worker tourne (utilisé par /health/ready)."""
        return self._thread is not None and self._thread.is_alive()
