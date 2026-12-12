"""Répartition explicite par tâche des programmes sans forme de rôles déclarée.

Playbooks à plusieurs étapes, `playbook run`, `program-v2c` : chaque tâche de
modèle reçoit un profil, dans le respect des
capacités validées et de l'indépendance de relecture, dans le pool autorisé
par l'opérateur (un profil autorisé peut rester sans tâche).
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from execution_roles import task_execution_role
from model_selection import (
    WRITE_CAPABILITIES, SelectionError, _role_rankings, model_identity,
)

MODEL_TASK_KINDS = frozenset({"agent_readonly", "review", "writer", "arena", "swarm"})
TASK_PLAN_LIMIT = 9  # au-delà, la recherche exhaustive n'est plus raisonnable


def model_tasks(tasks: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [task for task in tasks if task.get("kind") in MODEL_TASK_KINDS]


def _task_capabilities(task: Mapping[str, Any]) -> tuple[str, ...]:
    declared = set(task.get("required_capabilities") or task.get("capabilities") or ())
    kind = task.get("kind")
    role = (task.get("multi_agent") or {}).get("role")
    if kind == "writer":
        declared |= {"read_workspace", *WRITE_CAPABILITIES}
    else:
        declared |= {"read_workspace"}
    if kind == "review" or role in {"final_verifier", "reviewer", "review_reconciler"}:
        declared.add("review")
    if role == "arena_judge":
        declared.add("judge")
    return tuple(sorted(declared))


def _able(profile: Mapping[str, Any], task: Mapping[str, Any]) -> bool:
    capabilities = profile.get("capabilities") or {}
    return all(capabilities.get(name) == "validated" for name in _task_capabilities(task))


def capable_profiles(tasks: Sequence[Mapping[str, Any]],
                     profiles: Mapping[str, Mapping[str, Any]]) -> set[str]:
    """Profils capables de tenir au moins une tâche de modèle du programme.

    Moins de deux : le programme est de fait à un seul modèle (par exemple
    un parcours fait uniquement de tâches d'écriture quand un seul profil
    sait écrire) ; aucun choix de plusieurs modèles n'a de sens.
    """

    work = model_tasks(tasks)
    return {item for item, profile in profiles.items()
            if any(_able(profile, task) for task in work)}


def _checks_its_inputs(task: Mapping[str, Any]) -> bool:
    role = (task.get("multi_agent") or {}).get("role")
    # Le diagnostic de réparation conseille comme le juge : il lit des échecs, n'écrit
    # aucun code ; le rédacteur reste l'auteur que la relecture de conformité contrôle.
    return task.get("kind") == "review" or role in {"final_verifier", "arena_judge",
                                                    "repair_diagnostician"}


def reviewed_authors(task: Mapping[str, Any], tasks: Mapping[str, Mapping[str, Any]]) -> set[str]:
    """Toute contribution amont contrôlée, même transportée par une synthèse."""
    pending, visited, authors = list(task.get("depends_on", ())), set(), set()
    while pending:
        dependency = pending.pop()
        if dependency in visited or dependency not in tasks:
            continue
        visited.add(dependency)
        source = tasks[dependency]
        if not _checks_its_inputs(source):
            authors.add(dependency)
        pending.extend(source.get("depends_on", ()))
    return authors


UNNAMED_MODEL = "cli-default"  # le CLI choisit : aucun modèle nommé


def _named(values: Any) -> set[str]:
    return {str(item).strip().casefold() for item in values
            if isinstance(item, str) and item.strip() and item.strip() != UNNAMED_MODEL}


def author_identities(tasks: Sequence[Any], artifacts: Sequence[Any],
                      profiles: Mapping[str, Mapping[str, Any]]) -> tuple[set[str], set[str], bool]:
    """(profils, modèles, identité inconnue) des auteurs relus.

    Fermé par défaut : chaque tâche de modèle auteur est identifiée par son profil
    déclaré ET par ce que ses artefacts enregistrent (profil, modèle demandé, servi) ;
    un profil se lit aussi par son modèle. Une tâche qui a produit quelque chose
    sans qu'aucun modèle nommé ne puisse lui être rattaché rend l'identité inconnue.
    """
    by_task: dict[str, list[Any]] = {}
    for artifact in artifacts:
        by_task.setdefault(artifact.task_id, []).append(artifact)
    profile_ids: set[str] = set()
    models: set[str] = set()
    unknown = False
    for task in tasks:
        if task.kind not in MODEL_TASK_KINDS:
            continue
        produced = by_task.get(task.id, [])
        declared = task.metadata.get("profile")
        task_profiles = {item for item in (declared, *(a.metadata.get("profile_id")
                                                       for a in produced))
                         if isinstance(item, str) and item}
        task_models = _named([profiles.get(item, {}).get("model") for item in task_profiles])
        for artifact in produced:
            task_models |= _named([artifact.metadata.get("model"),
                                   *(artifact.metadata.get("observed_models") or ())])
        profile_ids |= task_profiles
        models |= task_models
        if (produced or task_profiles) and not task_models:
            unknown = True
    return profile_ids, models, unknown


def served_identity_models(requested: Any, observed: Sequence[Any]) -> set[str]:
    """Modèles nommés d'un appel : demandé par le profil et déclaré servi."""
    return _named([requested, *(observed or ())])


def plan_task_profiles(
    tasks: Sequence[Mapping[str, Any]],
    selection: Sequence[str],
    profiles: Mapping[str, Mapping[str, Any]],
    *,
    task_type: str,
    snapshot: Any = None,
    policy: Any = None,
    constraints: Mapping[str, Any] | None = None,
) -> tuple[dict[str, str], tuple[str, ...]]:
    """Affecte à chaque tâche de modèle un profil du pool autorisé.

    Le classement de chaque tâche vient du moteur de sélection, borné au
    pool. Contraintes : capacités validées de chaque tâche ; une tâche qui juge
    ou vérifie n'est jamais confiée au profil d'une tâche dont elle relit le
    travail ; une tâche épinglée doit l'être sur un profil autorisé. À rang
    égal de contrainte, le travail est étalé : le profil le moins chargé passe
    d'abord, puis le mieux classé. Un profil autorisé peut ne recevoir aucune
    tâche ; il n'est alors ni vérifié ni appelé.
    """

    selection = list(selection)
    work = model_tasks(tasks)
    if len(work) > TASK_PLAN_LIMIT:
        raise SelectionError(
            f"ce parcours compte {len(work)} tâches de modèle ; la répartition "
            f"explicite est limitée à {TASK_PLAN_LIMIT}"
        )
    ranked = _role_rankings(selection, profiles, snapshot=snapshot, policy=policy,
                            constraints=constraints, base=(), task_type=task_type)
    by_id = {task["id"]: task for task in work}
    # Toute la chaîne, étapes sans modèle comprises : un auteur placé derrière une
    # étape mécanique (le brouillon d'un prototype) reste un auteur relu, comme au
    # contrôle du lancement (ProgramCoordinator._validate_task_permissions).
    graph = {task["id"]: task for task in tasks if isinstance(task, Mapping) and "id" in task}
    options: list[list[str]] = []
    for task in work:
        pinned = task.get("profile")
        if pinned is not None and pinned not in selection:
            raise SelectionError(
                f"la tâche {task['id']} est épinglée sur {pinned}, qui n'est pas autorisé"
            )
        needed = _task_capabilities(task)
        key = "judge" if "judge" in needed else "review" if "review" in needed else task_type
        able = ranked(key, needed, role=task_execution_role(task))
        # Une tâche épinglée conserve aussi les contrôles de capacités et de
        # politique : épingler n'est jamais une autorisation supplémentaire.
        if pinned:
            able = [item for item in able if item == pinned]
        if _checks_its_inputs(task) or {"judge", "review"} & set(needed):
            # Juger ou relire : jamais un profil auto-qualifié (`exploration`).
            from exploration import is_explorer

            able = [item for item in able if not is_explorer(profiles[item])]
        if not able:
            raise SelectionError(
                f"aucun profil autorisé ne peut tenir la tâche {task['id']} "
                f"(capacités : {', '.join(needed)})"
            )
        options.append(able)

    assignment: dict[str, str] = {}
    load = {item: 0 for item in selection}

    def place(index: int) -> bool:
        # Recherche en profondeur déterministe : complète dès qu'une
        # répartition valide existe, sans énumérer toutes les combinaisons.
        if index == len(work):
            return True
        task = work[index]
        # Indépendance dans les deux sens : un relecteur déjà placé interdit
        # son profil à l'auteur qu'il relit, et inversement.
        authors = {
            assignment[dependency] for dependency in reviewed_authors(task, graph)
            if dependency in by_id and dependency in assignment
        } if _checks_its_inputs(task) else set()
        authors |= {
            assignment[other["id"]] for other in work
            if other["id"] in assignment and _checks_its_inputs(other)
            and task["id"] in reviewed_authors(other, graph)
        }
        able = options[index]
        for item in sorted(able, key=lambda name: (load[name], able.index(name))):
            if any(model_identity(profiles[item]) == model_identity(profiles[author])
                   for author in authors):
                continue
            assignment[task["id"]] = item
            load[item] += 1
            if place(index + 1):
                return True
            load[item] -= 1
            del assignment[task["id"]]
        return False

    if not place(0):
        raise SelectionError(
            "aucune répartition valide : une tâche qui relit ou juge ne peut pas l'être "
            "par l'auteur du travail relu, et chaque tâche exige ses capacités validées"
        )
    lines = tuple(
        f"{task['id']} [{(task.get('multi_agent') or {}).get('role') or task.get('kind')}] "
        f"→ {assignment[task['id']]}"
        + (" (relit sans être l'auteur)" if _checks_its_inputs(task) else "")
        for task in work
    )
    return assignment, lines
