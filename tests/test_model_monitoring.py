"""Monitoring du modèle en production (ADR-0017) : dérive et performance réelle."""

from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest
from sklearn.compose import ColumnTransformer
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler

from src.domain.classifier import decide
from src.domain.evaluation import MIN_PRECISION
from src.domain.features import (
    CATEGORICAL_FEATURES,
    FEATURE_COLUMNS,
    NUMERIC_FEATURES,
    TARGET_COLUMN,
)
from src.infrastructure.dev.collect import CollectDev
from src.infrastructure.order_store import SqlAlchemyOrderStore
from src.training.monitoring import (
    DECISION_COLUMN,
    MIN_MONITORING_ROWS,
    PROBABILITY_COLUMN,
    alerts,
    monitor,
    reference_frame,
)


@pytest.fixture(scope="module")
def orders():
    return CollectDev().collect_data(n_rows=3000)


@pytest.fixture(scope="module")
def model(orders):
    preprocessing = ColumnTransformer([
        ("numeric", StandardScaler(), NUMERIC_FEATURES),
        ("categorical", OneHotEncoder(handle_unknown="ignore"), CATEGORICAL_FEATURES),
    ])
    pipeline = Pipeline([("preprocessing", preprocessing), ("model", LogisticRegression(max_iter=1000))])
    return pipeline.fit(orders[FEATURE_COLUMNS], orders[TARGET_COLUMN])


def current_period(orders, model, version="1", labeled=True):
    """Commandes prédites par `model`, comme les rend `predicted_orders_since`."""
    current = orders[[*FEATURE_COLUMNS, TARGET_COLUMN]].copy()
    current[PROBABILITY_COLUMN] = model.predict_proba(current[FEATURE_COLUMNS])[:, 1]
    current[DECISION_COLUMN] = decide(model, current[PROBABILITY_COLUMN])
    current["model_version"] = version
    if not labeled:
        current[TARGET_COLUMN] = None
    return current


def test_real_quality_uses_the_threshold_of_each_version(orders, model):
    """Précision et rappel réels mesurés au seuil de la version, pas à 0,5."""
    reference = reference_frame(orders.iloc[:2000], model)
    current = current_period(orders.iloc[2000:], model)

    at_default = monitor(reference, current).quality["1"]
    at_strict = monitor(reference, current, {"1": 0.9}).quality["1"]

    assert at_strict["precision"] > at_default["precision"]
    assert at_strict["recall"] < at_default["recall"]
    assert at_strict["roc_auc"] == pytest.approx(at_default["roc_auc"])


def test_positive_rate_comes_from_the_decisions_taken(orders, model):
    reference = reference_frame(orders.iloc[:2000], model)
    current = current_period(orders.iloc[2000:], model)
    current[DECISION_COLUMN] = False  # une version qui a tout refusé

    result = monitor(reference, current)

    assert result.positive_rate_current == 0.0
    assert any("part d'éligibles" in message for message in alerts(result, {}))


def test_prediction_side_only_reads_the_champion_predictions(orders, model):
    """La part d'éligibles d'une ancienne version, à un autre seuil, n'alerte pas sur le
    champion (faux positif du 2026-12-10 : 42,9 % de la version 3 contre 19 % de la 433)."""
    reference = reference_frame(orders.iloc[:2000], model)
    old = current_period(orders.iloc[2000:], model, version="3")
    old[DECISION_COLUMN] = True  # l'ancienne version disait oui à tout
    champion = current_period(orders.iloc[2000:], model, version="433")

    result = monitor(reference, pd.concat([old, champion]), champion_version="433")

    assert result.champion_rows == 1000
    assert result.positive_rate_current == pytest.approx(result.positive_rate_reference, abs=0.05)
    assert not any("part d'éligibles" in message for message in alerts(result, {}))
    assert result.current_rows == 2000  # la dérive des données porte sur toute la période


def test_too_few_champion_predictions_measure_no_positive_rate(orders, model):
    reference = reference_frame(orders.iloc[:2000], model)
    old = current_period(orders.iloc[2000:], model, version="3")
    old[DECISION_COLUMN] = True
    champion = current_period(orders.iloc[2000:2000 + MIN_MONITORING_ROWS - 1], model, version="433")

    result = monitor(reference, pd.concat([old, champion]), champion_version="433")

    assert result.positive_rate_current is None
    assert result.positive_rate_shift is None
    assert not result.prediction_drift
    assert "prediction-drift" not in result.reports
    assert not any("part d'éligibles" in message for message in alerts(result, {}))


def test_no_alert_when_production_looks_like_training(orders, model):
    reference = reference_frame(orders.iloc[:2000], model)
    current = current_period(orders.iloc[2000:], model)

    result = monitor(reference, current)

    assert result.drift_share < 0.5
    assert result.labeled_rows == 1000
    assert result.quality["1"]["precision"] >= MIN_PRECISION
    assert alerts(result, {"1": result.quality["1"]["roc_auc"]}) == []
    assert {"drift", "prediction-drift", "quality-1"} <= set(result.reports)
    assert "<html" in result.reports["drift"].lower()


def test_provoked_drift_raises_an_alert(orders, model):
    """Toutes les commandes en zone rurale et sous la neige (mesure d'atténuation de l'ADR)."""
    reference = reference_frame(orders.iloc[:2000], model)
    shifted = orders.iloc[2000:].assign(delivery_zone="rural", weather="snow")
    shifted = shifted.astype({"delivery_zone": orders["delivery_zone"].dtype, "weather": orders["weather"].dtype})
    current = current_period(shifted, model)

    result = monitor(reference, current)
    found = alerts(result, {})

    assert {"delivery_zone", "weather"} <= set(result.drifted_columns)
    assert result.prediction_drift
    assert any("part d'éligibles" in message for message in found)


def test_quality_is_skipped_below_the_minimum_of_known_outcomes(orders, model):
    reference = reference_frame(orders.iloc[:2000], model)
    current = pd.concat([
        current_period(orders.iloc[2000:2000 + MIN_MONITORING_ROWS - 1], model),
        current_period(orders.iloc[2500:], model, labeled=False),
    ])

    result = monitor(reference, current)

    assert result.labeled_rows == MIN_MONITORING_ROWS - 1
    assert result.quality == {}
    assert result.drift_share < 0.5  # la dérive est calculée dans tous les cas


class InvertedModel:
    """Modèle qui se trompe à chaque fois : il inverse les probabilités du bon modèle."""

    def __init__(self, model):
        self.model = model

    def predict_proba(self, data):
        return self.model.predict_proba(data)[:, ::-1]


def test_bad_production_scores_raise_alerts(orders, model):
    """Le modèle servi se trompe : précision trop basse, ROC AUC effondré."""
    reference = reference_frame(orders.iloc[:2000], model)
    current = current_period(orders.iloc[2000:], InvertedModel(model), version="2")

    result = monitor(reference, current)
    found = alerts(result, {"2": 0.85})

    assert result.quality["2"]["roc_auc"] < 0.5
    assert any("précision réelle" in message for message in found)
    assert any("ROC AUC en baisse" in message for message in found)


def test_store_returns_predicted_orders_with_their_outcome(database_url, orders):
    store = SqlAlchemyOrderStore(database_url)
    now = datetime.now(UTC)
    rows = orders.iloc[:3]
    for index, (_, row) in enumerate(rows.iterrows()):
        order = {"order_id": row["order_id"], **{column: row[column] for column in FEATURE_COLUMNS}}
        store.save(order)
        if index < 2:
            store.record_outcome(row["order_id"], bool(row[TARGET_COLUMN]))
        store.save_prediction({
            "order_id": row["order_id"], "express_eligible": True, "decision": "eligible",
            "probability": 0.7, "model_version": "3",
            "predicted_at": now - timedelta(days=10 if index == 0 else 1),
        })

    recent = store.predicted_orders_since(now - timedelta(days=7))

    assert recent["order_id"].tolist() == rows["order_id"].tolist()[1:]
    assert recent[TARGET_COLUMN].notna().tolist() == [True, False]
    assert set(recent.columns) >= {
        *FEATURE_COLUMNS, PROBABILITY_COLUMN, DECISION_COLUMN, "model_version", "predicted_at"
    }
