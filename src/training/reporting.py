"""Résumé d'un entraînement envoyé à la supervision (ADR-0016, ADR-0017).

MLflow reste la référence des scores (sans limite de durée, reliés au modèle et aux
données). Ce module en envoie une **copie** à Traceway par OpenTelemetry : un log
structuré « entraînement terminé » et des jauges, pour les tableaux de bord et les alertes
(par exemple un `challenger` qui attend une décision humaine, ADR-0010).
"""

import logging
from typing import Any

from mlflow import MlflowClient
from opentelemetry import metrics

from src.config import REGISTERED_MODEL_NAME

logger = logging.getLogger(__name__)
_meter = metrics.get_meter("express-delivery.training")

# Scores du dernier modèle entraîné, copiés depuis MLflow (attribut `model_version`).
REPORTED_METRICS = ("roc_auc", "precision", "recall")
_gauges = {
    name: _meter.create_gauge(f"ml.training.{name}", description=f"{name} du dernier entraînement")
    for name in REPORTED_METRICS
}


def training_summary(run_id: str, client: MlflowClient | None = None) -> dict[str, Any]:
    """Lit dans MLflow les scores, la version enregistrée et la décision de promotion d'un run."""
    client = client or MlflowClient()
    run = client.get_run(run_id)
    versions = client.search_model_versions(
        f"name = '{REGISTERED_MODEL_NAME}' and run_id = '{run_id}'"
    )
    return {
        "run_id": run_id,
        "model_version": versions[0].version if versions else None,
        "promotion_decision": run.data.tags.get("promotion_decision"),
        "training_rows": run.data.params.get("training_rows"),
        **{name: run.data.metrics.get(name) for name in REPORTED_METRICS},
    }


def report_training(summary: dict[str, Any]) -> None:
    """Envoie le résumé à la supervision : log structuré et jauges des scores."""
    attributes = {"model_version": str(summary.get("model_version"))}
    for name, gauge in _gauges.items():
        if summary.get(name) is not None:
            gauge.set(float(summary[name]), attributes)
    # Les attributs `extra` deviennent des attributs du log OpenTelemetry (recherche, alertes).
    extra = {key: value for key, value in summary.items() if value is not None}
    logger.info(
        "Entraînement terminé : version %s, décision %s.",
        summary.get("model_version"),
        summary.get("promotion_decision"),
        extra=extra,
    )
