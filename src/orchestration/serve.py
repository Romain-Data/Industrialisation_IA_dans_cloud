"""Processus d'exécution des flows : déclare les déploiements et exécute leurs runs (ADR-0009).

`serve()` : ce processus contient le code et exécute lui-même les runs planifiés par le
serveur Prefect (pas de work pool ni de worker séparé). Lancé par le mode `orchestrator`
de l'image Docker, avec PREFECT_API_URL pointant vers le serveur Prefect.
"""

from prefect import serve

from src.config import ERP_PIPELINE_CRON, LOG_LEVEL, MODEL_MONITORING_CRON
from src.infrastructure.telemetry import setup_telemetry
from src.orchestration.flows import erp_pipeline, model_monitoring


def main() -> None:
    """Déploie les flows (ERP, monitoring du modèle) et exécute leurs runs."""
    # Traces, logs et métriques des runs vers Traceway si OTEL_EXPORTER_OTLP_ENDPOINT est
    # défini (ADR-0014 à 0016) ; sinon rien n'est exporté.
    setup_telemetry("express-delivery-orchestrator", log_level=LOG_LEVEL)
    serve(
        erp_pipeline.to_deployment(
            name="horaire",
            cron=ERP_PIPELINE_CRON,
            description="Import ERP, puis réentraînement s'il y a assez de nouvelles données.",
        ),
        erp_pipeline.to_deployment(
            name="reentrainement-force",
            parameters={"force_retrain": True},
            description="À lancer à la main : import ERP puis réentraînement systématique.",
        ),
        model_monitoring.to_deployment(
            name="quotidien",
            cron=MODEL_MONITORING_CRON,
            description="Dérive et performance réelle du modèle en service (ADR-0017).",
        ),
    )


if __name__ == "__main__":
    main()
