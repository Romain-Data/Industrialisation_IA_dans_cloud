import numpy as np
import pandas as pd
import pytest

from src.domain.classifier import DEFAULT_THRESHOLD, decision_threshold
from src.domain.evaluation import (
    HOLDOUT_PERCENT,
    MIN_PRECISION,
    evaluate,
    guardrail_failures,
    is_holdout,
    precision_threshold,
    split_holdout,
)
from src.domain.features import FEATURE_COLUMNS, TARGET_COLUMN
from src.infrastructure.dev.collect import CollectDev


def test_holdout_membership_is_stable():
    ids = [f"CMD-{i:06d}" for i in range(200)]
    assert [is_holdout(i) for i in ids] == [is_holdout(i) for i in ids]


def test_holdout_keeps_its_orders_when_new_orders_arrive():
    """Un réentraînement sur plus de données ne fait jamais sortir une commande du holdout."""
    small = CollectDev().collect_data(n_rows=1000)
    large = CollectDev().collect_data(n_rows=3000)

    _, holdout_small = split_holdout(small)
    train_large, holdout_large = split_holdout(large)

    assert set(holdout_small["order_id"]) <= set(holdout_large["order_id"])
    assert not set(holdout_small["order_id"]) & set(train_large["order_id"])


def test_holdout_size_is_close_to_target():
    df = CollectDev().collect_data(n_rows=3000)
    _, holdout = split_holdout(df)
    assert abs(len(holdout) / len(df) * 100 - HOLDOUT_PERCENT) < 3


def test_split_requires_order_id():
    df = CollectDev().collect_data(n_rows=100).drop(columns="order_id")
    with pytest.raises(ValueError, match="order_id"):
        split_holdout(df)


def test_split_rejects_a_single_class():
    df = CollectDev().collect_data(n_rows=100)
    df["express_eligible"] = 1
    with pytest.raises(ValueError, match="deux classes"):
        split_holdout(pd.DataFrame(df))


class RuleModel:
    """Modèle factice : probabilité calculée par une fonction des commandes."""

    def __init__(self, rule):
        self.rule = rule

    def predict_proba(self, data):
        proba = np.asarray(self.rule(data), dtype=float)
        return np.column_stack([1 - proba, proba])


@pytest.fixture
def holdout():
    """Commandes d'évaluation dont l'étiquette est connue du « bon » modèle."""
    df = CollectDev().collect_data(n_rows=3000)
    return split_holdout(df)[1]


def perfect(data, holdout):
    return holdout.loc[data.index, "express_eligible"] * 0.8 + 0.1


def test_good_candidate_passes_all_guardrails(holdout):
    model = RuleModel(lambda data: perfect(data, holdout))
    assert guardrail_failures(model, model, holdout) == []


def test_precision_floor(holdout):
    always_yes = RuleModel(lambda data: np.full(len(data), 0.9))
    failures = guardrail_failures(always_yes, None, holdout)
    assert any("précision" in failure for failure in failures)


def test_degraded_segment_is_caught(holdout):
    champion = RuleModel(lambda data: perfect(data, holdout))
    # Parfait partout, sauf en zone rurale où il répond au hasard.
    candidate = RuleModel(lambda data: np.where(
        data["delivery_zone"] == "rural",
        np.random.default_rng(0).uniform(size=len(data)),
        perfect(data, holdout),
    ))
    failures = guardrail_failures(candidate, champion, holdout)
    assert any("delivery_zone=rural" in failure for failure in failures)


def test_positive_rate_shift_is_caught(holdout):
    champion = RuleModel(lambda data: perfect(data, holdout))
    # Même classement, mais seuil décalé : bien plus de commandes déclarées éligibles.
    candidate = RuleModel(lambda data: np.clip(perfect(data, holdout) + 0.45, 0, 1))
    failures = guardrail_failures(candidate, champion, holdout)
    assert any("part d'éligibles" in failure for failure in failures)


# --- Seuil de décision par version (ADR-0010, mise à jour du 2026-12-08) -------------


def calibrated_sample(rows, seed=0):
    """Probabilités bien calibrées : la cible est tirée avec la probabilité annoncée."""
    rng = np.random.default_rng(seed)
    proba = rng.uniform(0, 1, rows)
    return pd.Series(rng.binomial(1, proba)), proba


def test_threshold_is_the_lowest_meeting_the_precision_floor():
    y, proba = calibrated_sample(200_000)

    threshold = precision_threshold(y, proba)
    chosen = proba >= threshold

    # Calibrées et uniformes : précision au seuil t = (1 + t) / 2, soit 0,85 à t = 0,7.
    assert 0.70 < threshold < 0.76
    assert y[chosen].mean() >= MIN_PRECISION
    assert y[(proba >= threshold - 0.1)].mean() < MIN_PRECISION + 0.01


def test_threshold_is_more_cautious_with_few_orders():
    y_large, proba_large = calibrated_sample(200_000)
    y_small, proba_small = calibrated_sample(400)

    assert precision_threshold(y_small, proba_small) > precision_threshold(y_large, proba_large)


def test_threshold_is_the_most_precise_one_when_the_floor_is_out_of_reach():
    y = pd.Series([0, 1] * 500)
    proba = np.full(1000, 0.5)  # aucun seuil ne sépare les classes

    assert precision_threshold(y, proba) == 0.5


def test_model_without_its_own_threshold_decides_at_one_half():
    class Bare:
        def predict_proba(self, X):
            return np.column_stack([np.zeros(len(X)), np.ones(len(X))])

    assert decision_threshold(Bare()) == DEFAULT_THRESHOLD == 0.5


def test_evaluation_uses_the_threshold_carried_by_the_model():
    probabilities = np.array([0.6, 0.95])

    class Strict:
        threshold = 0.9

        def predict_proba(self, X):
            return np.column_stack([1 - probabilities, probabilities])

    holdout = pd.DataFrame({column: [0, 0] for column in FEATURE_COLUMNS})
    holdout[TARGET_COLUMN] = [0, 1]

    # Au seuil de 0,5, la commande à 0,6 serait un faux « oui » (précision 0,5).
    assert evaluate(Strict(), holdout)["precision"] == 1.0
