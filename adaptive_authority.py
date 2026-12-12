"""L'autorité qu'une adaptation peut exercer, figée avant tout lancement.

Ce vocabulaire ne compose aucune étape et n'exécute rien. Il déclare ce qu'une
mission accepte, une fois pour toutes, de laisser choisir à une adaptation :
quelles actions, combien de spécialistes supplémentaires, quelle enveloppe
d'invocations, quelles expériences pré-autorisées.

Le séparer de la composition des missions rend la règle évidente : l'autorité
est déclarée d'un côté, exercée de l'autre, et jamais élargie en chemin.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping


class AdaptiveAuthorityError(ValueError):
    """Une enveloppe adaptative sort de ce que le runtime sait autoriser."""


# Actions pré-autorisées qu'une adaptation peut choisir. L'enveloppe les fige
# avant tout lancement : l'adaptation choisit dedans, elle ne s'en ajoute pas.
ADAPTIVE_ACTIONS = (
    "CONTINUE", "ACQUIRE_CONTEXT", "QUERY_MEMORY", "LAUNCH_SPECIALIST",
    "RUN_SMALL_EXPERIMENT", "COMPARE_ALTERNATIVES", "REPAIR", "VERIFY",
    "CONCLUDE", "STOP",
)
# Ce qu'une adaptation peut décider par défaut : observer, chercher localement,
# ouvrir une inspection en lecture seule, conclure ou s'arrêter. Comparer deux
# approches et lancer une expérience restent hors enveloppe tant que personne
# ne les a pré-autorisées.
DEFAULT_ADAPTIVE_ACTIONS = (
    "CONTINUE", "ACQUIRE_CONTEXT", "QUERY_MEMORY", "LAUNCH_SPECIALIST",
    "REPAIR", "VERIFY", "CONCLUDE", "STOP",
)


@dataclass(frozen=True)
class AdaptiveEnvelope:
    """Ce qu'une adaptation a le droit de choisir, figé avant tout lancement.

    L'adaptation ne peut jamais élargir l'objectif, les permissions, le budget,
    les approbations ni la vérification obligatoire. Elle choisit une action
    parmi celles que cette enveloppe autorise, et rien d'autre.
    """

    enabled: bool = False
    allowed_actions: tuple[str, ...] = DEFAULT_ADAPTIVE_ACTIONS
    max_adaptive_specialists: int = 1
    specialist_envelope: int = 3
    memory_enabled: bool = True
    experiments: tuple[Mapping[str, Any], ...] = ()

    def __post_init__(self) -> None:
        unknown = set(self.allowed_actions) - set(ADAPTIVE_ACTIONS)
        if unknown:
            raise AdaptiveAuthorityError(f"unknown adaptive actions: {sorted(unknown)}")
        if self.max_adaptive_specialists < 0:
            raise AdaptiveAuthorityError("adaptive specialists cannot be negative")
        if self.specialist_envelope < 1:
            raise AdaptiveAuthorityError(
                "an adaptive specialist needs at least one invocation")

    def allows(self, action: str) -> bool:
        return self.enabled and action in self.allowed_actions


def envelope_from_dict(raw: Mapping[str, Any] | None) -> AdaptiveEnvelope:
    """Relit une enveloppe figée. Son absence vaut adaptation désactivée."""
    if not isinstance(raw, Mapping):
        return AdaptiveEnvelope()
    return AdaptiveEnvelope(
        enabled=bool(raw.get("enabled", False)),
        allowed_actions=tuple(raw.get("allowed_actions", DEFAULT_ADAPTIVE_ACTIONS)),
        max_adaptive_specialists=int(raw.get("max_adaptive_specialists", 1)),
        specialist_envelope=int(raw.get("specialist_envelope", 3)),
        memory_enabled=bool(raw.get("memory_enabled", True)),
        experiments=tuple(dict(item) for item in raw.get("experiments", ()) or ()),
    )
