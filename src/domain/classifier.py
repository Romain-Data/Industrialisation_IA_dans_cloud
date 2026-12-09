"""Contrat minimal d'un modèle de classification, indépendant de la bibliothèque de ML.

Le domaine (évaluation, garde-fous) et le service n'utilisent qu'une méthode du modèle :
`predict_proba`. Ce protocole la décrit sans importer scikit-learn ; un pipeline
scikit-learn le respecte sans en hériter (typage structurel).
"""

from typing import Protocol

import numpy as np
import pandas as pd


class Classifier(Protocol):
    """Modèle qui donne, pour chaque ligne, la probabilité de chaque classe."""

    def predict_proba(self, X: pd.DataFrame) -> np.ndarray:  # pylint: disable=invalid-name  (convention scikit-learn)
        """Probabilités des classes, une ligne par commande (colonne 1 : éligible)."""
        ...


# Seuil des versions entraînées avant le seuil par version (ADR-0010, mise à jour du
# 2026-12-08) : leur modèle ne porte pas de seuil.
DEFAULT_THRESHOLD = 0.5


def decision_threshold(model: Classifier) -> float:
    """Seuil de décision du modèle : celui qu'il porte (`threshold`), sinon 0,5.

    Un modèle entraîné depuis le 2026-12-08 est un `FixedThresholdClassifier` de
    scikit-learn, qui garde le seuil choisi à son entraînement.
    """
    return float(getattr(model, "threshold", DEFAULT_THRESHOLD))


def decide(model: Classifier, probabilities: np.ndarray) -> np.ndarray:
    """Décision « éligible » (booléens) pour des probabilités données par `model`."""
    return np.asarray(probabilities) >= decision_threshold(model)
