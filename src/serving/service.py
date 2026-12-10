"""Calcul d'une prédiction au format du contrat Prediction (avec la latence)."""

import time
from datetime import UTC, datetime
from typing import Any

import pandas as pd

from src.config import MODEL_VERSION
from src.domain.classifier import Classifier
from src.serving.batch import batch_predict_orders
from src.serving.predict import predict_order_eligibility


def compute_prediction(
    order_id: str, order_data: dict[str, Any], model: Classifier
) -> dict[str, Any]:
    """Calcule la prédiction d'une commande, au format du contrat Prediction."""
    started = time.perf_counter()
    result = predict_order_eligibility(order_data, model)

    return {
        "order_id": order_id,
        "express_eligible": result["express_eligible"],
        "decision": result["decision"],
        "probability": result["probability"],
        "model_version": result["model_version"],
        "predicted_at": datetime.fromisoformat(result["prediction_timestamp"]),
        "latency_ms": round((time.perf_counter() - started) * 1000, 2),
    }


def compute_batch_predictions(
    order_ids: list[str], orders_data: list[dict[str, Any]], model: Classifier
) -> list[dict[str, Any]]:
    """Prédit un lot en un seul appel au modèle, dans l'ordre des commandes.

    `latency_ms` est la part de chaque commande dans le temps de calcul du lot.
    """
    started = time.perf_counter()
    result = batch_predict_orders(pd.DataFrame(orders_data), model)
    latency_ms = round((time.perf_counter() - started) * 1000 / len(orders_data), 2)
    predicted_at = datetime.now(UTC)
    model_version = str(getattr(model, "registry_version", MODEL_VERSION))

    return [
        {
            "order_id": order_id,
            "express_eligible": bool(row.express_eligible),
            "decision": str(row.decision),
            "probability": round(float(row.eligibility_probability), 4),
            "model_version": model_version,
            "predicted_at": predicted_at,
            "latency_ms": latency_ms,
        }
        for order_id, row in zip(order_ids, result.itertuples(), strict=True)
    ]
