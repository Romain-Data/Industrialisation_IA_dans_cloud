"""Contrat de la file d'attente des commandes à prédire (ADR-0006, ADR-0013)."""

from abc import ABC, abstractmethod
from typing import Any

# Clé réservée de l'événement consommé : contexte de trace W3C (`traceparent`) de la requête
# qui a publié l'événement (ADR-0015). Ajoutée par `consume`, ne fait pas partie d'OrderEvent.
TRACE_CONTEXT_KEY = "_trace_context"


class OrderQueue(ABC):
    """File d'événements `order.created` entre l'API (producteur) et le worker (consommateur)."""

    @abstractmethod
    def publish(self, event: dict[str, Any], trace_context: dict[str, str] | None = None) -> None:
        """Publie un événement de commande, avec le contexte de trace de l'appelant."""

    @abstractmethod
    def consume(self, timeout: float = 1.0) -> dict[str, Any] | None:
        """Retourne le prochain événement, ou None si la file reste vide pendant `timeout` s.

        Le contexte de trace transmis à `publish`, s'il y en a un, est rendu sous
        `TRACE_CONTEXT_KEY`.
        """

    def depth(self) -> int | None:
        """Nombre d'événements en attente (métrique `orders.queue.depth`), None si inconnu."""
        return None

    def ping(self) -> bool:
        """Vrai si la file est joignable (sonde /health/ready). Toujours vrai en mémoire."""
        return True

    def close(self) -> None:  # rien à libérer par défaut
        """Libère les connexions (arrêt de l'API)."""
