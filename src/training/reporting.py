"""Résumé d'un entraînement envoyé à la supervision (ADR-0016, ADR-0017).

MLflow reste la référence des scores (sans limite de durée, reliés au modèle et aux
données). Ce module en envoie une **copie** à Traceway par OpenTelemetry : un log
structuré « entraînement terminé » et des jauges, pour les tableaux de bord et les alertes
(par exemple un `challenger` qui attend une décision humaine, ADR-0010).
"""

import logging
from datetime import datetime
from typing import Any

import mlflow
from mlflow import MlflowClient
from opentelemetry import metrics

from src.config import MLFLOW_MONITORING_EXPERIMENT, REGISTERED_MODEL_NAME
from src.training.monitoring import MonitoringResult, roc_auc_drop
from src.training.registry import configure_mlflow

logger = logging.getLogger(__name__)
_meter = metrics.get_meter("express-delivery.training")

# Scores du dernier modèle entraîné, copiés depuis MLflow (attribut `model_version`).
REPORTED_METRICS = ("roc_auc", "precision", "recall")
_gauges = {
    name: _meter.create_gauge(f"ml.training.{name}", description=f"{name} du dernier entraînement")
    for name in REPORTED_METRICS
}


# 1 quand le dernier entraînement attend une décision humaine (challenger, ADR-0010) :
# Traceway n'alerte pas sur un log, mais sur une métrique.
_awaiting_decision = _meter.create_gauge(
    "ml.training.awaiting_decision",
    description="1 si le dernier candidat attend une décision humaine (challenger)",
)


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
        # Garde-fous métier violés par un challenger (ADR-0010), sinon absent.
        "guardrail_failures": run.data.tags.get("guardrail_failures"),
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
    failures = summary.get("guardrail_failures")
    _awaiting_decision.set(1 if failures else 0, attributes)
    # Un challenger attend une décision humaine (ADR-0010) : le motif doit se lire sans
    # ouvrir MLflow, et le niveau WARNING le distingue d'un entraînement sans suite.
    logger.log(
        logging.WARNING if failures else logging.INFO,
        "Entraînement terminé : version %s, décision %s%s.",
        summary.get("model_version"),
        summary.get("promotion_decision"),
        f" (garde-fous violés : {failures})" if failures else "",
        extra=extra,
    )


# --- Monitoring du modèle en production (ADR-0017) -----------------------------------------

_production = {
    name: _meter.create_gauge(
        f"ml.production.{name}", description=f"{name} réel sur la fenêtre de monitoring"
    )
    for name in ("precision", "recall", "roc_auc", "roc_auc_drop")
}
_drift_share = _meter.create_gauge(
    "ml.drift.share", description="Part des variables du modèle en dérive"
)
_positive_rate_shift = _meter.create_gauge(
    "ml.positive_rate.shift", description="Écart absolu de la part d'éligibles avec l'entraînement"
)


def report_monitoring(
    result: MonitoringResult,
    champion_version: str,
    training_roc_auc: dict[str, float],
    alerts: list[str],
) -> None:
    """Envoie les indicateurs du monitoring à Traceway : jauges et log structuré."""
    champion = {"model_version": champion_version}
    _drift_share.set(result.drift_share, champion)
    if result.positive_rate_shift is not None:
        _positive_rate_shift.set(abs(result.positive_rate_shift), champion)
    for version, scores in result.quality.items():
        attributes = {"model_version": version}
        for name in ("precision", "recall", "roc_auc"):
            if scores.get(name) is not None:
                _production[name].set(scores[name], attributes)
        drop = roc_auc_drop(scores, training_roc_auc.get(version))
        if drop is not None:
            _production["roc_auc_drop"].set(drop, attributes)

    extra = {
        "model_version": champion_version,
        "drift_share": result.drift_share,
        "drifted_columns": ", ".join(result.drifted_columns),
        "positive_rate_shift": result.positive_rate_shift,
        "champion_rows": result.champion_rows,
        "current_rows": result.current_rows,
        "labeled_rows": result.labeled_rows,
        "alerts": " ; ".join(alerts),
    }
    extra = {key: value for key, value in extra.items() if value is not None}
    level = logging.WARNING if alerts else logging.INFO
    logger.log(
        level,
        "Monitoring du modèle : version %s, %d commandes dont %d avec résultat, %s.",
        champion_version,
        result.current_rows,
        result.labeled_rows,
        "alertes : " + " ; ".join(alerts) if alerts else "aucune alerte",
        extra=extra,
    )


def log_monitoring_run(
    result: MonitoringResult,
    champion_version: str,
    window: tuple[datetime, datetime],
    alerts: list[str],
) -> str:
    """Archive l'exécution dans MLflow (expérience dédiée) : indicateurs, rapports, alertes.

    Retourne l'identifiant du run.
    """
    configure_mlflow(MLFLOW_MONITORING_EXPERIMENT)
    with mlflow.start_run(run_name=f"monitoring-v{champion_version}") as run:
        mlflow.set_tags({
            "champion_version": champion_version,
            "window_start": window[0].isoformat(),
            "window_end": window[1].isoformat(),
            "alerts": " ; ".join(alerts) or "aucune",
            "drifted_columns": ", ".join(result.drifted_columns) or "aucune",
        })
        mlflow.log_metrics({
            "current_rows": result.current_rows,
            "labeled_rows": result.labeled_rows,
            "champion_rows": result.champion_rows,
            "reference_rows": result.reference_rows,
            "drift_share": result.drift_share,
            "prediction_drift": float(result.prediction_drift),
            "positive_rate_reference": result.positive_rate_reference,
        })
        # Absentes sous le minimum de prédictions du champion (src/training/monitoring.py).
        if result.positive_rate_shift is not None:
            mlflow.log_metrics({
                "positive_rate_current": result.positive_rate_current,
                "positive_rate_shift": result.positive_rate_shift,
            })
        for version, scores in result.quality.items():
            mlflow.log_metrics({f"{name}_v{version}": value for name, value in scores.items()})
        for name, html in result.reports.items():
            mlflow.log_text(html, f"evidently/{name}.html")
        return run.info.run_id
