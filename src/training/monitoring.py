"""Monitoring du modèle en production (ADR-0017) : dérive et performance réelle.

Chaque jour, le flow `model-monitoring` compare les commandes prédites ces derniers jours
aux données d'entraînement du champion :

1. **dérive des données** : les 12 variables du modèle ont-elles changé ?
2. **dérive des prédictions** : la probabilité prédite et la part de commandes déclarées
   éligibles ont-elles changé ? Mesurée sur les seules prédictions du champion : celles
   d'une autre version, à un autre seuil, ne se comparent pas à sa référence.
3. **performance réelle** : sur les commandes dont on connaît maintenant le résultat, le
   modèle a-t-il eu raison ? Calculée par version du modèle, à partir de
   `MIN_MONITORING_ROWS` réponses connues.

Les tests statistiques sont ceux d'Evidently, appelé dans une seule fonction
(`run_evidently`) : son API change beaucoup d'une version à l'autre. Les seuils d'alerte
sont ceux de l'ADR-0010, qui décident aussi de la promotion d'un modèle.
"""

import os
import re
from dataclasses import dataclass, field
from typing import Any

import pandas as pd

from src.domain.classifier import DEFAULT_THRESHOLD, Classifier, decide
from src.domain.evaluation import MAX_POSITIVE_RATE_SHIFT, MIN_PRECISION
from src.domain.features import (
    CATEGORICAL_FEATURES,
    FEATURE_COLUMNS,
    NUMERIC_FEATURES,
    TARGET_COLUMN,
)

# Evidently envoie par défaut des statistiques d'usage à son éditeur : désactivé, rien ne
# sort du VPS (ADR-0012). Lu à l'import d'Evidently, donc avant lui.
os.environ.setdefault("DO_NOT_TRACK", "1")

PROBABILITY_COLUMN = "probability"
# Décision prise (au seuil de la version qui a prédit) : la part d'éligibles en découle.
DECISION_COLUMN = "decision_eligible"
# En dessous, la performance réelle est trop bruitée pour être interprétée.
MIN_MONITORING_ROWS = 200
# Part des variables en dérive à partir de laquelle le jeu entier est en dérive (Evidently).
MAX_DRIFT_SHARE = 0.5
# Baisse de ROC AUC tolérée entre l'entraînement et la production.
MAX_ROC_AUC_DROP = 0.05

# Nom d'un résultat de dérive par variable, par exemple :
# "ValueDrift(column=hour,method=K-S p_value,threshold=0.05)".
_VALUE_DRIFT = re.compile(
    r"ValueDrift\(column=(?P<column>[^,]+),method=(?P<method>[^,]+),"
    r"threshold=(?P<threshold>[^)]+)\)"
)


# Un rapport d'indicateurs, pas un objet métier : un attribut par indicateur.
@dataclass
class MonitoringResult:  # pylint: disable=too-many-instance-attributes
    """Indicateurs d'une exécution du monitoring, et les rapports HTML d'Evidently."""

    current_rows: int
    labeled_rows: int
    reference_rows: int
    drift_share: float
    drifted_columns: list[str]
    prediction_drift: bool
    positive_rate_reference: float
    # None sous MIN_MONITORING_ROWS prédictions du champion : trop peu pour conclure.
    positive_rate_current: float | None
    champion_rows: int = 0
    # Qualité réelle par version du modèle : precision, recall, roc_auc, rows.
    quality: dict[str, dict[str, float]] = field(default_factory=dict)
    reports: dict[str, str] = field(default_factory=dict)

    @property
    def positive_rate_shift(self) -> float | None:
        """Écart de la part de commandes déclarées éligibles avec l'entraînement."""
        if self.positive_rate_current is None:
            return None
        return self.positive_rate_current - self.positive_rate_reference


def reference_frame(training_orders: pd.DataFrame, champion: Classifier) -> pd.DataFrame:
    """Données d'entraînement du champion, avec la probabilité qu'il leur donne et sa
    décision (à son propre seuil)."""
    reference = training_orders[[*FEATURE_COLUMNS, TARGET_COLUMN]].copy()
    reference[PROBABILITY_COLUMN] = champion.predict_proba(reference[FEATURE_COLUMNS])[:, 1]
    reference[DECISION_COLUMN] = decide(champion, reference[PROBABILITY_COLUMN])
    return reference


def monitor(
    reference: pd.DataFrame,
    current: pd.DataFrame,
    thresholds: dict[str, float] | None = None,
    champion_version: str | None = None,
) -> MonitoringResult:
    """Compare la période courante (`predicted_orders_since`) à la référence.

    `thresholds` : seuil de décision de chaque version (0,5 pour une version absente),
    pour mesurer sa précision et son rappel réels avec les décisions qu'elle a prises.
    `champion_version` : seules ses prédictions servent à la dérive des prédictions et à
    la part d'éligibles (toutes si None). La dérive des données, elle, ne dépend d'aucun
    modèle : elle porte sur toute la période.
    """
    labeled = current[current[TARGET_COLUMN].notna()]
    predicted = (
        current if champion_version is None
        else current[current["model_version"].astype(str) == str(champion_version)]
    )
    enough = len(predicted) >= MIN_MONITORING_ROWS
    evidently = run_evidently(
        reference, current, labeled, thresholds or {}, predicted if enough else None
    )
    return MonitoringResult(
        current_rows=len(current),
        labeled_rows=len(labeled),
        reference_rows=len(reference),
        drift_share=evidently.drift_share,
        drifted_columns=evidently.drifted_columns,
        prediction_drift=evidently.prediction_drift,
        positive_rate_reference=_positive_rate(reference),
        positive_rate_current=_positive_rate(predicted) if enough else None,
        champion_rows=len(predicted),
        quality=evidently.quality,
        reports=evidently.reports,
    )


def alerts(result: MonitoringResult, training_roc_auc: dict[str, float]) -> list[str]:
    """Seuils dépassés, en clair. Une alerte prévient un humain, sans réentraîner (ADR-0017)."""
    messages = []
    if result.drift_share >= MAX_DRIFT_SHARE:
        messages.append(
            f"dérive des données : {result.drift_share:.0%} des variables "
            f"({', '.join(result.drifted_columns)})"
        )
    shift = result.positive_rate_shift
    if shift is not None and abs(shift) > MAX_POSITIVE_RATE_SHIFT:
        messages.append(
            f"part d'éligibles : {result.positive_rate_current:.1%} contre "
            f"{result.positive_rate_reference:.1%} à l'entraînement"
        )
    for version, scores in result.quality.items():
        if scores["precision"] < MIN_PRECISION:
            messages.append(
                f"version {version} : précision réelle {scores['precision']:.3f} < {MIN_PRECISION}"
            )
        drop = roc_auc_drop(scores, training_roc_auc.get(version))
        if drop is not None and drop > MAX_ROC_AUC_DROP:
            messages.append(
                f"version {version} : ROC AUC en baisse de {drop:.3f} depuis l'entraînement"
            )
    return messages


def roc_auc_drop(scores: dict[str, float], training_roc_auc: float | None) -> float | None:
    """Baisse de ROC AUC entre l'entraînement et la production (positive = moins bon)."""
    if training_roc_auc is None or scores.get("roc_auc") is None:
        return None
    return training_roc_auc - scores["roc_auc"]


@dataclass
class EvidentlyOutput:
    """Ce que les rapports Evidently donnent au monitoring."""

    drift_share: float
    drifted_columns: list[str]
    prediction_drift: bool
    quality: dict[str, dict[str, float]]
    # Rapports HTML : `drift`, `prediction-drift` (assez de prédictions du champion),
    # puis `quality-<version>` par version assez représentée.
    reports: dict[str, str]


def run_evidently(
    reference: pd.DataFrame,
    current: pd.DataFrame,
    labeled: pd.DataFrame,
    thresholds: dict[str, float],
    predicted: pd.DataFrame | None = None,
) -> EvidentlyOutput:
    """Seul appel à Evidently : dérive des données et des prédictions, qualité réelle.

    `predicted` : prédictions du champion pour la dérive des prédictions (None : trop peu,
    elle n'est pas mesurée). Evidently est importé dans les fonctions qui suivent : après
    DO_NOT_TRACK, et seulement par l'orchestrateur (il n'est pas dans l'image de l'API).
    """
    drift_share, drifted, drift_html = _drift_report(reference, current)
    output = EvidentlyOutput(drift_share, drifted, prediction_drift=False, quality={},
                             reports={"drift": drift_html})
    if predicted is not None:
        output.prediction_drift, output.reports["prediction-drift"] = (
            _prediction_drift_report(reference, predicted)
        )
    for version, rows in labeled.groupby("model_version"):
        if len(rows) >= MIN_MONITORING_ROWS and rows[TARGET_COLUMN].nunique() == 2:
            threshold = thresholds.get(str(version), DEFAULT_THRESHOLD)
            scores, html = _quality_report(rows, threshold)
            output.quality[str(version)] = {**scores, "rows": float(len(rows))}
            output.reports[f"quality-{version}"] = html
    return output


def _drift_report(
    reference: pd.DataFrame, current: pd.DataFrame
) -> tuple[float, list[str], str]:
    # pylint: disable=import-outside-toplevel
    from evidently import DataDefinition, Dataset, Report
    from evidently.presets import DataDriftPreset

    definition = DataDefinition(numerical_columns=NUMERIC_FEATURES,
                                categorical_columns=CATEGORICAL_FEATURES)
    snapshot = Report([DataDriftPreset(columns=FEATURE_COLUMNS)]).run(
        Dataset.from_pandas(current[FEATURE_COLUMNS], data_definition=definition),
        Dataset.from_pandas(reference[FEATURE_COLUMNS], data_definition=definition),
    )
    share, drifted, _ = _read_drift(snapshot.dict()["metrics"])
    return share, drifted, snapshot.get_html_str(as_iframe=False)


def _prediction_drift_report(reference: pd.DataFrame, predicted: pd.DataFrame) -> tuple[bool, str]:
    # pylint: disable=import-outside-toplevel
    from evidently import DataDefinition, Dataset, Report
    from evidently.metrics import ValueDrift

    definition = DataDefinition(numerical_columns=[PROBABILITY_COLUMN])
    snapshot = Report([ValueDrift(column=PROBABILITY_COLUMN)]).run(
        Dataset.from_pandas(predicted[[PROBABILITY_COLUMN]], data_definition=definition),
        Dataset.from_pandas(reference[[PROBABILITY_COLUMN]], data_definition=definition),
    )
    _, _, drift = _read_drift(snapshot.dict()["metrics"])
    return drift, snapshot.get_html_str(as_iframe=False)


def _quality_report(rows: pd.DataFrame, threshold: float) -> tuple[dict[str, float], str]:
    # pylint: disable=import-outside-toplevel
    from evidently import BinaryClassification, DataDefinition, Dataset, Report
    from evidently.presets import ClassificationPreset

    definition = DataDefinition(
        numerical_columns=[PROBABILITY_COLUMN],
        categorical_columns=[TARGET_COLUMN],
        classification=[
            BinaryClassification(target=TARGET_COLUMN, prediction_probas=PROBABILITY_COLUMN)
        ],
    )
    data = rows[[TARGET_COLUMN, PROBABILITY_COLUMN]].astype({TARGET_COLUMN: int})
    snapshot = Report([ClassificationPreset(probas_threshold=threshold)]).run(
        Dataset.from_pandas(data, data_definition=definition), None
    )
    return _read_quality(snapshot.dict()["metrics"]), snapshot.get_html_str(as_iframe=False)


def _read_drift(metrics: list[dict[str, Any]]) -> tuple[float, list[str], bool]:
    share, drifted, prediction_drift = 0.0, [], False
    for metric in metrics:
        name = metric["metric_name"]
        if name.startswith("DriftedColumnsCount("):
            share = float(metric["value"]["share"])
        elif match := _VALUE_DRIFT.match(name):
            value, threshold = float(metric["value"]), float(match["threshold"])
            # p-value : dérive en dessous du seuil ; distance : au-dessus.
            is_drift = value < threshold if "p_value" in match["method"] else value >= threshold
            if match["column"] == PROBABILITY_COLUMN:
                prediction_drift = is_drift
            elif is_drift:
                drifted.append(match["column"])
    return share, drifted, prediction_drift


def _read_quality(metrics: list[dict[str, Any]]) -> dict[str, float]:
    wanted = {"Precision(": "precision", "Recall(": "recall", "RocAuc(": "roc_auc"}
    scores = {}
    for metric in metrics:
        for prefix, key in wanted.items():
            if metric["metric_name"].startswith(prefix):
                scores[key] = float(metric["value"])
    return scores


def _positive_rate(orders: pd.DataFrame) -> float:
    if orders.empty:
        return 0.0
    return float(orders[DECISION_COLUMN].astype(bool).mean())
