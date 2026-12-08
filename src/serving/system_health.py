"""État de santé du système entier, pour `GET /health/system` (ADR-0014).

Contrairement à `/health/ready`, ce bilan n'empêche jamais un déploiement : il dit quels
composants vont mal, y compris ceux dont les prédictions ne dépendent pas (ERP,
orchestrateur). Chaque contrôle est protégé : un composant en panne donne un état,
jamais une erreur 500.
"""

import logging
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

logger = logging.getLogger(__name__)

NOT_MONITORED = "not_monitored"
# États considérés comme sains ; tout autre état rend le système « degraded ».
HEALTHY_STATES = {"ok", "loaded", "reachable", "up_to_date", "running", "recent", NOT_MONITORED}


def _safe(check: Callable[[], str]) -> str:
    try:
        return check()
    except Exception:
        logger.warning("Contrôle de santé en échec.", exc_info=True)
        return "unreachable"


def registry_state(reachable: bool | None) -> str:
    """Registre MLflow : état de la dernière lecture du champion par l'API."""
    if reachable is None:
        return "unknown"
    return "reachable" if reachable else "unreachable"


def erp_import_state(last_import_at: datetime | None, max_age: timedelta) -> str:
    """Import ERP : `recent` si le dernier import réussi date de moins de `max_age`."""
    if last_import_at is None:
        return "never"
    return "recent" if datetime.now(UTC) - last_import_at <= max_age else "stale"


def prefect_state(api_url: str, timeout: float = 2.0) -> str:
    """Serveur Prefect : réponse de `<PREFECT_API_URL>/health`."""
    with urllib.request.urlopen(f"{api_url.rstrip('/')}/health", timeout=timeout) as response:
        return "reachable" if response.status == 200 else "unreachable"


def system_health(checks: dict[str, Callable[[], str]]) -> tuple[str, dict[str, str]]:
    """Exécute les contrôles ; `ok` si tous sont sains, `degraded` sinon."""
    states = {name: _safe(check) for name, check in checks.items()}
    status = "ok" if all(state in HEALTHY_STATES for state in states.values()) else "degraded"
    return status, states
