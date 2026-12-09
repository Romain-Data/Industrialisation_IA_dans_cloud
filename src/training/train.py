"""Entraînement du modèle (régression logistique scikit-learn) et journalisation dans MLflow."""

from typing import Any

import mlflow
import mlflow.sklearn
import pandas as pd
from sklearn.compose import ColumnTransformer
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import (
    FixedThresholdClassifier,
    StratifiedKFold,
    cross_val_predict,
)
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler

from src.config import RANDOM_STATE, REGISTERED_MODEL_NAME
from src.domain.evaluation import EVALUATION_PROTOCOL, evaluate, precision_threshold
from src.domain.features import (
    CATEGORICAL_FEATURES,
    DATA_SCHEMA_VERSION,
    FEATURE_COLUMNS,
    NUMERIC_FEATURES,
    TARGET_COLUMN,
)
from src.training.registry import configure_mlflow

# Plis de la validation croisée qui choisit le seuil de décision.
THRESHOLD_CV_FOLDS = 3


def train_model(
    train: pd.DataFrame, holdout: pd.DataFrame, params: dict[str, Any] | None = None
) -> tuple[FixedThresholdClassifier, dict[str, float], str]:
    """Entraîne le pipeline, l'évalue sur le jeu d'évaluation commun et l'enregistre dans MLflow.

    `train` et `holdout` viennent de `split_holdout` (src/domain/evaluation.py) : le
    champion sera réévalué sur ce même `holdout` avant toute promotion.
    Le seuil de décision est choisi sur les commandes d'entraînement, par validation
    croisée : le plus bas qui garde une précision d'au moins 0,85 (ADR-0010). Le modèle
    enregistré le porte (`FixedThresholdClassifier`), et le jeu d'évaluation reste
    intact pour mesurer honnêtement ce choix.
    Retourne (modèle, métriques, run_id). `params` complète les paramètres du run
    (provenance des données, numéro de snapshot DuckLake...).
    """
    numeric_transformer = Pipeline(
        steps=[
            (
                "imputer",
                SimpleImputer(strategy="median")
            ),
            (
                "scaler",
                StandardScaler()
            ),
        ]
    )

    categorical_transformer = Pipeline(
        steps=[
            (
                "imputer",
                SimpleImputer(strategy="most_frequent")
            ),
            (
                "onehot",
                OneHotEncoder(
                    handle_unknown="ignore",
                    sparse_output=False
                )
            ),
        ]
    )

    preprocessor = ColumnTransformer(
        transformers=[
            (
                "numeric",
                numeric_transformer,
                NUMERIC_FEATURES
            ),
            (
                "categorical",
                categorical_transformer,
                CATEGORICAL_FEATURES
            ),
        ]
    )

    classifier = LogisticRegression(
        max_iter=1000,
        class_weight="balanced",
        random_state=RANDOM_STATE
    )

    model_pipeline = Pipeline(
        steps=[
            ("preprocessor", preprocessor),
            ("classifier", classifier),
        ]
    )

    configure_mlflow()

    with mlflow.start_run(run_name="logistic-regression-baseline") as run:
        model = _fit_with_decision_threshold(
            model_pipeline, train[FEATURE_COLUMNS], train[TARGET_COLUMN]
        )

        metrics = evaluate(model, holdout)

        mlflow.log_param("model_type", "LogisticRegression")
        mlflow.log_param("random_state", RANDOM_STATE)
        mlflow.log_param("feature_count", len(FEATURE_COLUMNS))
        mlflow.log_param("decision_threshold", round(model.threshold, 4))
        # training_rows : toutes les commandes lues (le réentraînement compte les nouvelles).
        mlflow.log_param("training_rows", len(train) + len(holdout))
        mlflow.log_param("holdout_rows", len(holdout))
        mlflow.log_param("evaluation_protocol", EVALUATION_PROTOCOL)
        # Schéma des données (vocabulaire) : la promotion ne compare que des modèles du même schéma.
        mlflow.log_param("data_schema", DATA_SCHEMA_VERSION)
        # Provenance des données (ex. numéro de snapshot DuckLake).
        mlflow.log_params({"data_source": "synthetic", **(params or {})})

        for metric_name, metric_value in metrics.items():
            mlflow.log_metric(metric_name, metric_value)

        mlflow.sklearn.log_model(
            model,
            artifact_path="model",
            registered_model_name=REGISTERED_MODEL_NAME,
            skops_trusted_types=["numpy.dtype"]
        )

        mlflow.log_dict(
            {
                "target": TARGET_COLUMN,
                "features": FEATURE_COLUMNS,
                "numeric_features": NUMERIC_FEATURES,
                "categorical_features": CATEGORICAL_FEATURES,
            },
            "features.json",
        )

        run_id = run.info.run_id

    return model, metrics, run_id


def _fit_with_decision_threshold(
    pipeline: Pipeline, X: pd.DataFrame, y: pd.Series  # pylint: disable=invalid-name
) -> FixedThresholdClassifier:
    """Choisit le seuil sur des probabilités de commandes non vues (validation croisée),
    puis entraîne le pipeline sur toutes les commandes d'entraînement avec ce seuil."""
    folds = StratifiedKFold(THRESHOLD_CV_FOLDS, shuffle=True, random_state=RANDOM_STATE)
    unseen_proba = cross_val_predict(pipeline, X, y, cv=folds, method="predict_proba")[:, 1]
    threshold = precision_threshold(y, unseen_proba)
    return FixedThresholdClassifier(
        pipeline, threshold=threshold, response_method="predict_proba"
    ).fit(X, y)
