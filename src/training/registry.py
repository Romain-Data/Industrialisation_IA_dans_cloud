"""Registre MLflow : configuration de l'expérience et promotion du champion (ADR-0002)."""

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import mlflow
import mlflow.sklearn
import pandas as pd
from mlflow import MlflowClient
from mlflow.entities import Run
from mlflow.entities.model_registry import ModelVersion

from src.config import (
    CHALLENGER_ALIAS,
    CHAMPION_ALIAS,
    MLFLOW_ARTIFACT_ROOT,
    MLFLOW_EXPERIMENT,
    MLFLOW_TRACKING_URI,
    PROMOTION_METRIC,
    REGISTERED_MODEL_NAME,
)
from src.domain.classifier import DEFAULT_THRESHOLD, Classifier
from src.domain.evaluation import evaluate, guardrail_failures
from src.domain.features import DATA_SCHEMA_VERSION

# Issue d'un entraînement : nouveau champion, challenger soumis à l'humain, ou écarté.
PromotionDecision = Literal["champion", "challenger", "rejected"]


def configure_mlflow(experiment: str = MLFLOW_EXPERIMENT) -> None:
    """Pointe MLflow sur le registre et crée l'expérience avec sa racine d'artefacts."""
    mlflow.set_tracking_uri(MLFLOW_TRACKING_URI)

    if mlflow.get_experiment_by_name(experiment) is None:
        artifact_root = MLFLOW_ARTIFACT_ROOT or Path("mlartifacts").resolve().as_uri()
        mlflow.create_experiment(experiment, artifact_location=artifact_root)

    mlflow.set_experiment(experiment)


def promote_if_better(run_id: str, holdout: pd.DataFrame) -> PromotionDecision:
    """Décide du sort de la version du run ; retourne "champion", "challenger" ou "rejected".

    1. Le champion est noté sur le même jeu d'évaluation que le candidat (`holdout`,
       commandes qu'aucun modèle n'a vues à l'entraînement) : comparer son score
       enregistré, mesuré jadis sur d'autres commandes, ne serait pas équitable.
       Un candidat qui ne fait pas strictement mieux est écarté ("rejected").
    2. Un candidat meilleur doit encore respecter les garde-fous métier (ADR-0010) :
       sinon il reçoit l'alias challenger et un humain décide (src/training/promote.py).
    3. Sinon il devient champion, et l'API le charge d'elle-même.

    Sans champion, ou avec un champion d'un autre schéma de données (vocabulaire
    différent, scores non comparables), seul le seuil absolu de précision s'applique.
    """
    client = MlflowClient()

    candidate = client.search_model_versions(
        f"name='{REGISTERED_MODEL_NAME}' and run_id='{run_id}'"
    )[0]
    candidate_score = client.get_run(run_id).data.metrics[PROMOTION_METRIC]
    candidate_model = _load_version(candidate.version)

    champion_model = None
    champion = _version_by_alias(client, CHAMPION_ALIAS)
    if champion is not None:
        champion_run = client.get_run(champion.run_id)
        if champion_run.data.params.get("data_schema") == DATA_SCHEMA_VERSION:
            champion_model = _load_version(champion.version)
            champion_score = evaluate(champion_model, holdout)[PROMOTION_METRIC]
            # Trace de la décision dans le run du candidat.
            client.log_metric(run_id, f"champion_{PROMOTION_METRIC}", champion_score)
            if candidate_score <= champion_score:
                return _record(client, run_id, "rejected")

    failures = guardrail_failures(candidate_model, champion_model, holdout)
    if failures:
        client.set_registered_model_alias(
            REGISTERED_MODEL_NAME, CHALLENGER_ALIAS, candidate.version
        )
        return _record(client, run_id, "challenger", failures)

    client.set_registered_model_alias(
        REGISTERED_MODEL_NAME, CHAMPION_ALIAS, candidate.version
    )
    # Un challenger plus ancien est dépassé par ce nouveau champion.
    if _version_by_alias(client, CHALLENGER_ALIAS) is not None:
        client.delete_registered_model_alias(REGISTERED_MODEL_NAME, CHALLENGER_ALIAS)
    return _record(client, run_id, "champion")


def promote_version(version: int | str | None = None) -> int:
    """Décision humaine : place l'alias champion sur `version` (par défaut, le challenger).

    Sert à valider un challenger après examen, ou à revenir à une version antérieure
    (rollback). L'API charge le nouveau champion d'elle-même. Retourne la version promue.
    """
    configure_mlflow()
    client = MlflowClient()

    if version is None:
        challenger = _version_by_alias(client, CHALLENGER_ALIAS)
        if challenger is None:
            raise ValueError("Aucun challenger en attente de décision.")
        version = challenger.version

    model_version = client.get_model_version(REGISTERED_MODEL_NAME, str(version))
    client.set_registered_model_alias(REGISTERED_MODEL_NAME, CHAMPION_ALIAS, model_version.version)
    challenger = _version_by_alias(client, CHALLENGER_ALIAS)
    if challenger is not None and challenger.version == model_version.version:
        client.delete_registered_model_alias(REGISTERED_MODEL_NAME, CHALLENGER_ALIAS)
    client.set_tag(model_version.run_id, "promotion_decision", "champion (décision humaine)")
    return int(model_version.version)


@dataclass(frozen=True)
class Champion:
    """Modèle en service et ce qu'il faut pour le surveiller (ADR-0017)."""

    version: str
    model: Classifier
    # Provenance de ses données d'entraînement : "ducklake" (avec le numéro du snapshot)
    # ou "synthetic" (générateur déterministe).
    data_source: str | None
    ducklake_snapshot: int | None
    data_schema: str | None


def load_champion() -> Champion | None:
    """Le champion actuel, ou None s'il n'y en a pas encore."""
    client = MlflowClient()
    champion = _version_by_alias(client, CHAMPION_ALIAS)
    if champion is None:
        return None
    params = client.get_run(champion.run_id).data.params
    snapshot = params.get("ducklake_snapshot")
    return Champion(
        version=str(champion.version),
        model=_load_version(champion.version),
        data_source=params.get("data_source"),
        ducklake_snapshot=int(snapshot) if snapshot is not None else None,
        data_schema=params.get("data_schema"),
    )


def training_scores(versions: Iterable[str], metric: str = PROMOTION_METRIC) -> dict[str, float]:
    """Score d'entraînement de chaque version (pour le comparer à son score en production)."""
    return {
        version: run.data.metrics[metric]
        for version, run in _version_runs(versions)
        if metric in run.data.metrics
    }


def decision_thresholds(versions: Iterable[str]) -> dict[str, float]:
    """Seuil de décision de chaque version ; 0,5 pour celles d'avant le seuil par version."""
    return {
        version: float(run.data.params.get("decision_threshold", DEFAULT_THRESHOLD))
        for version, run in _version_runs(versions)
    }


def _version_runs(versions: Iterable[str]) -> Iterator[tuple[str, Run]]:
    """Run MLflow de chaque version connue du registre (les autres sont ignorées)."""
    client = MlflowClient()
    for version in versions:
        try:
            run_id = client.get_model_version(REGISTERED_MODEL_NAME, str(version)).run_id
        except mlflow.MlflowException:
            continue  # version inconnue du registre (ex. modèle de démonstration)
        yield str(version), client.get_run(run_id)


def _load_version(version: int | str) -> Classifier:
    return mlflow.sklearn.load_model(f"models:/{REGISTERED_MODEL_NAME}/{version}")


def _version_by_alias(client: MlflowClient, alias: str) -> ModelVersion | None:
    try:
        return client.get_model_version_by_alias(REGISTERED_MODEL_NAME, alias)
    except mlflow.MlflowException:
        return None


def _record(
    client: MlflowClient,
    run_id: str,
    decision: PromotionDecision,
    failures: Iterable[str] = (),
) -> PromotionDecision:
    """Enregistre la décision (et les garde-fous violés) dans le run du candidat."""
    client.set_tag(run_id, "promotion_decision", decision)
    if failures:
        client.set_tag(run_id, "guardrail_failures", " ; ".join(failures))
    return decision
