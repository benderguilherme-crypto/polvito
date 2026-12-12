"""Vocabulaire canonique des rôles d'exécution, porté par le programme compilé.

Deux rôles cohabitent dans Potato et ne doivent pas être confondus :

* le RÔLE D'EXÉCUTION canonique décrit ce que le modèle fait dans la mission.
  Il vient du contrat de tâche compilé, jamais d'une heuristique sur le nom
  d'un modèle ou d'un fournisseur, et c'est lui qui segmente les mesures ;
* le RÔLE DE QUOTA classe l'invocation pour la capacité réservée aux contrôles.
  Il reste volontairement grossier : c'est une règle de capacité, pas une
  description du travail.

Avant cette séparation, toutes les invocations réelles étaient enregistrées
sous `worker` : les mesures ne pouvaient pas apprendre qu'un profil relit bien
et écrit moyennement.
"""

from __future__ import annotations

from typing import Any, Mapping


# Les huit rôles mesurés. Ce n'est pas une liste ouverte : un rôle de plus doit
# être un vrai rôle d'exécution, pas une nuance de formulation.
EXPLORER = "explorer"
ARCHITECT_CANDIDATE = "architect_candidate"
INVESTIGATOR = "investigator"
WRITER = "writer"
REVIEWER = "reviewer"
SYNTHESIZER = "synthesizer"
REPAIR_PRODUCER = "repair_producer"
JUDGE = "judge"

MEASURED_ROLES = frozenset({
    EXPLORER, ARCHITECT_CANDIDATE, INVESTIGATOR, WRITER, REVIEWER,
    SYNTHESIZER, REPAIR_PRODUCER, JUDGE,
})

# `worker` reste le rôle historique des observations déjà écrites ; il n'est
# jamais attribué à une nouvelle tâche compilée. `external_adapter` décrit un
# effet externe, qui n'est pas un travail de modèle.
UNCLASSIFIED = "worker"
EXTERNAL_ADAPTER = "external_adapter"
KNOWN_ROLES = MEASURED_ROLES | {UNCLASSIFIED, EXTERNAL_ADAPTER}

# Traduction des rôles écrits par le compilateur de programmes vers le
# vocabulaire mesuré. La clé est un fait du contrat, pas une devinette.
CONTRACT_ROLES: dict[str, str] = {
    "explorer": EXPLORER,
    "investigator": INVESTIGATOR,
    "architecture_analyst": INVESTIGATOR,
    "arena_candidate": ARCHITECT_CANDIDATE,
    "arena_writer": WRITER,
    "writer": WRITER,
    "reviewer": REVIEWER,
    "final_verifier": REVIEWER,
    "review_reconciler": SYNTHESIZER,
    "how_synthesizer": SYNTHESIZER,
    "swarm_synthesizer": SYNTHESIZER,
    "causal_synthesizer": SYNTHESIZER,
    "architecture_synthesizer": SYNTHESIZER,
    "arena_synthesizer": SYNTHESIZER,
    "arena_judge": JUDGE,
    "judge": JUDGE,
    "repair_producer": REPAIR_PRODUCER,
}

# Phases d'exécution du chemin solo/arena, quand aucun contrat compilé n'est
# disponible. Ce sont des faits de parcours, pas des noms de modèles.
EXECUTION_PHASES: dict[str, str] = {
    "solo": INVESTIGATOR,
    "candidate": ARCHITECT_CANDIDATE,
    "judge": JUDGE,
    "review": REVIEWER,
    "synthesis": SYNTHESIZER,
    "writer": WRITER,
    "repair": REPAIR_PRODUCER,
}

# Genre de tâche compilée, pour les méthodologies qui n'écrivent pas de
# contrat multi-agents. Le genre est lui aussi un fait du programme compilé.
TASK_KINDS: dict[str, str] = {
    "agent_readonly": INVESTIGATOR,
    "review": REVIEWER,
    "arena": ARCHITECT_CANDIDATE,
    "swarm": EXPLORER,
    "writer": WRITER,
    "repair": REPAIR_PRODUCER,
}


def from_task_kind(kind: Any) -> str | None:
    if not isinstance(kind, str):
        return None
    return TASK_KINDS.get(kind)


# Rôles qui consomment la capacité réservée aux contrôles. Le vocabulaire est
# celui qu'`ExecutionQuotaManager` connaît déjà ; l'élargir changerait la
# capacité réservée, pas la mesure.
_QUOTA_CONTROL = {REVIEWER: "reviewer", JUDGE: "judge", SYNTHESIZER: "synthesizer"}


class ExecutionRoleError(ValueError):
    """Un rôle d'exécution sort du vocabulaire fermé."""


def validate_role(role: Any) -> str:
    if not isinstance(role, str) or role not in KNOWN_ROLES:
        raise ExecutionRoleError(f"unknown execution role: {role!r}")
    return role


def from_contract_role(role: Any) -> str | None:
    """Traduit le rôle écrit par le compilateur ; None si ce n'en est pas un."""
    if not isinstance(role, str):
        return None
    return CONTRACT_ROLES.get(role)


def from_phase(phase: Any) -> str:
    """Rôle d'un parcours sans contrat compilé, d'après sa phase d'exécution."""
    if not isinstance(phase, str):
        return UNCLASSIFIED
    return EXECUTION_PHASES.get(phase, UNCLASSIFIED)


def task_execution_role(task_metadata: Mapping[str, Any] | None) -> str | None:
    """Lit le rôle canonique d'une tâche compilée, sans le recalculer."""
    if not isinstance(task_metadata, Mapping):
        return None
    contract = task_metadata.get("multi_agent")
    if not isinstance(contract, Mapping):
        return None
    declared = contract.get("execution_role")
    if isinstance(declared, str) and declared in KNOWN_ROLES:
        return declared
    # Contrat compilé avant que le champ existe : sa traduction reste possible.
    return from_contract_role(contract.get("role"))


def resolve_role(task_metadata: Mapping[str, Any] | None, kind: Any,
                 phase: Any = None) -> str:
    """Rôle canonique d'une tâche : contrat, puis genre, puis phase.

    Les trois sources sont des faits du programme compilé ou du parcours ; à
    aucun moment le nom d'un modèle ou d'un fournisseur n'intervient.
    """
    return (
        task_execution_role(task_metadata)
        or from_task_kind(kind)
        or (from_phase(phase) if phase is not None else None)
        or UNCLASSIFIED
    )


def quota_role(execution_role: Any) -> str:
    """Classe l'invocation pour la capacité de contrôle, sans décrire le travail."""
    return _QUOTA_CONTROL.get(execution_role, UNCLASSIFIED)


# Clé demandée par la sélection (qualification ou type de tâche) → clés sous
# lesquelles la compilation enregistre réellement des mesures. Table unique :
# la planification des rôles et le routeur la lisent tous deux par
# `evidence_keys`, jamais par une copie.
MEASURED_EVIDENCE: dict[str, tuple[tuple[str, str], ...]] = {
    "architecture": (("role", ARCHITECT_CANDIDATE),),
    "synthesis": (("role", SYNTHESIZER),),
    "review": (("role", REVIEWER),),
    "investigation": (("role", INVESTIGATOR), ("role", EXPLORER)),
    "bug_fix": (("benchmark_category", "bug"), ("role", WRITER)),
}


def evidence_keys(key: str, *, task_type: str | None = None,
                  role: str | None = None) -> tuple[tuple[str, str], ...]:
    """Clés de preuve d'une clé demandée, par ordre de pertinence.

    Les outcomes objectifs d'abord (``outcome/<rôle>`` : recettes officielles
    du même artefact), puis la clé elle-même (rôle, puis catégorie de
    benchmark), puis ses correspondances mesurées. Le moteur retient la
    première mesure suffisante : la simple complétion technique (``role/…``)
    ne sert plus que de repli quand les outcomes manquent.

    Quand la tâche courante fournit son ``task_type``, chaque rôle mesuré est
    d'abord cherché sur ce type (``outcome/<rôle>/<task_type>``), puis en
    général (``outcome/<rôle>``), puis les replis existants. ``role`` nomme
    le rôle d'exécution réellement tenu quand la clé demandée ne le dit pas
    (le rédacteur d'une tâche ``feature``, par exemple). Sans ``task_type``
    ni ``role``, le résultat est exactement celui d'avant.
    """
    from methodology import canonical_task_type

    keys = [("role", key), ("benchmark_category", key), *MEASURED_EVIDENCE.get(key, ())]
    roles = [name for dimension, name in keys if dimension == "role"]
    if role is not None:
        roles.insert(0, validate_role(role))
    measured_type = canonical_task_type(task_type)
    # Rôle par rôle : son type de tâche, puis lui-même en général. Le type
    # d'un rôle secondaire ne passe jamais devant le rôle principal.
    outcomes: list[tuple[str, str]] = []
    for name in roles:
        if measured_type is not None and name in MEASURED_ROLES:
            outcomes.append(("outcome", f"{name}/{measured_type}"))
        outcomes.append(("outcome", name))
    return tuple(dict.fromkeys([*outcomes, *keys]))
