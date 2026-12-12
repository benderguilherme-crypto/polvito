"""Lectures de run : rassembler le déjà-persisté, sans rien recalculer.

Un rapport de run dit ce qu'un run a fait. Une étape de mission, elle, finance
parfois des invocations exécutées dans une base voisine : le registre du
governor est le seul endroit qui les rattache à l'étape. Ce module fait ces
jointures de lecture, puis rend un rapport sûr — sans référence de compte —
que les read models projettent ensuite.

Rien ici n'écrit, ne décide ni n'arbitre.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path


def execution_roles_by_attempt(store, run_id):
    """Rôle canonique déjà porté par chaque tâche compilée, jamais deviné."""
    import execution_roles

    roles = {}
    for task in store.list_tasks(run_id):
        role = execution_roles.resolve_role(task.metadata, task.kind, task.step)
        for attempt in store.list_attempts(task.id):
            roles[attempt.id] = role
    return roles


def ledger_invocations(runtime_root, root_run_id):
    """Registre du governor : qui a été invoqué, dans quel rôle, sous quel run.

    C'est le seul endroit où une invocation exécutée dans une base voisine
    reste rattachée à l'étape qui l'a financée. Les identifiants d'accès n'en
    sortent jamais.
    """
    database = runtime_root / "governor.db"
    if not database.is_file():
        return []
    try:
        connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
        try:
            rows = connection.execute(
                "SELECT id, run_id, attempt_id, phase, role, class, profile_id,"
                " state FROM reservations WHERE root_run_id = ?"
                " ORDER BY launch_sequence", (root_run_id,),
            ).fetchall()
        finally:
            connection.close()
    except sqlite3.Error:
        return []
    return [
        {"reservation_id": row[0], "run_id": row[1], "attempt_id": row[2],
         "phase": row[3], "role": row[4], "quota_class": row[5],
         "profile_id": row[6], "state": row[7]}
        for row in rows
    ]


def attribute_ledger(report, ledger, inventory):
    """Complète un profil inconnu par celui que le registre a réservé."""
    by_attempt = {}
    for entry in ledger:
        by_attempt.setdefault(entry["attempt_id"], set()).add(entry["profile_id"])
    for execution in report.get("execution", []):
        candidates = by_attempt.get(execution.get("attempt_id"), set())
        # Plusieurs profils pour une même tentative : rien n'est attribué.
        if len(candidates) != 1:
            continue
        profile_id = next(iter(candidates))
        described = inventory.get(profile_id, {})
        for key, value in (
            ("profile", profile_id), ("provider", described.get("adapter")),
            ("family", described.get("family")), ("model", described.get("model")),
        ):
            if execution.get(key) in (None, "unknown") and value:
                execution[key] = value


def swarm_observations(store, run_id):
    """Unités de swarm observées sur l'étape elle-même, via ses événements.

    Le fan-out s'exécute dans une base voisine, mais son résultat revient dans
    l'événement `task.completed` de l'étape : ses clés sont les identifiants
    des spécialistes qui ont réellement produit quelque chose.
    """
    swarm_tasks = set()
    completions = []
    for event in store.list_events(run_id):
        if event.event_type == "task.started" and event.payload.get("kind") == "swarm":
            swarm_tasks.add(event.task_id)
        elif event.event_type == "task.completed":
            completions.append(event)
    observed = {}
    for event in completions:
        if event.task_id not in swarm_tasks:
            continue
        output = event.payload.get("output")
        try:
            parsed = json.loads(output) if isinstance(output, str) else None
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            for key, value in parsed.items():
                observed[str(key)] = "produced" if value else "empty"
    return observed


def run_databases(runtime_root):
    candidates = [runtime_root / "runtime.db", runtime_root / "intelligence.db"]
    runs_root = runtime_root / "runs"
    if runs_root.is_dir():
        candidates.extend(sorted(runs_root.glob("*.db")))
    writers_root = runtime_root / "swarm-writers"
    if writers_root.is_dir():
        candidates.extend(sorted(writers_root.glob("*/*.db")))
    return [candidate for candidate in candidates if candidate.is_file()]


def run_family(runtime_root, root_run_id):
    """Tous les runs descendants d'une racine, dans les bases déjà connues."""
    family = []
    for path in run_databases(runtime_root):
        try:
            connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            try:
                rows = connection.execute(
                    "SELECT id, parent_attempt_id, config_json FROM runs"
                    " WHERE root_run_id = ? OR id = ?", (root_run_id, root_run_id),
                ).fetchall()
            finally:
                connection.close()
        except sqlite3.Error:
            continue
        family.extend((path, *row) for row in rows)
    return family


def family_details(runtime_root, root_run_id):
    """Événements de swarm et profils d'enfants, lus dans l'arbre du run.

    Un parcours multi-agents exécute chaque rôle dans un run enfant : le
    profil réellement invoqué et les événements de swarm y vivent. Les
    rattacher à la tentative parente est une jointure sur la filiation déjà
    persistée, jamais une attribution devinée.
    """
    from store import SQLiteStore

    events = []
    profiles = {}
    for path, child_id, parent_attempt_id, config_json in run_family(
        runtime_root, root_run_id
    ):
        if parent_attempt_id:
            config = json.loads(config_json)
            profile_id = config.get("profile_id")
            if isinstance(profile_id, str):
                described = config.get("profiles", {}).get(profile_id, {})
                profiles[parent_attempt_id] = {
                    "profile_id": profile_id,
                    "provider": described.get("adapter"),
                    "family": described.get("family"),
                    "model": described.get("model"),
                }
        if child_id == root_run_id:
            continue
        with SQLiteStore(path) as store:
            events.extend(
                {"event": event.event_type, "at": event.created_at,
                 "details": event.payload}
                for event in store.list_events(child_id)
                if event.event_type.startswith("swarm.")
            )
    return events, profiles


def safe_run_report(runtime_root, run_id, *, inventory, locate):
    """Rapport de run rendu sûr pour une vue produit, enrichi du déjà-persisté.

    Rien n'est recalculé : le rapport autoritatif est lu tel quel, on y joint
    le rôle canonique de chaque tentative, la trace de sélection figée dans le
    plan et les événements de swarm, puis on retire toute référence de compte.
    """
    from inspection import sanitize_report
    from observability import build_run_report
    from store import SQLiteStore

    database = locate(run_id)
    if database is None:
        return None
    with SQLiteStore(database) as store:
        report = build_run_report(store, run_id)
        roles = execution_roles_by_attempt(store, run_id)
        run = store.get_run(run_id)
        evidence = selection_evidence(run, store.list_tasks(run_id))
        events = [
            {"event": event.event_type, "at": event.created_at,
             "details": event.payload}
            for event in store.list_events(run_id)
            if event.event_type.startswith("swarm.")
        ]
        observed = swarm_observations(store, run_id)
    child_events, child_profiles = family_details(runtime_root, run_id)
    attribute_children(report, child_profiles)
    ledger = ledger_invocations(runtime_root, run_id)
    attribute_ledger(report, ledger, inventory)
    return sanitize_report(
        report, roles=roles, selection_evidence=evidence,
        swarm_events=events + child_events, ledger=ledger,
        swarm_observations=observed,
    )


def attribute_children(report, child_profiles):
    """Complète un profil resté inconnu par celui du run enfant qui l'a porté."""
    for execution in report.get("execution", []):
        child = child_profiles.get(execution.get("attempt_id"))
        if child is None:
            continue
        for key in ("profile", "provider", "family", "model"):
            source = "profile_id" if key == "profile" else key
            if execution.get(key) in (None, "unknown") and child.get(source):
                execution[key] = child[source]


def selection_evidence(run, tasks):
    """Décisions de sélection figées dans le plan, dédupliquées et ordonnées."""
    sources = [run.config.get("plan"), run.spec.get("routing_plan")]
    sources.extend(task.metadata.get("routing_plan") for task in tasks)
    seen = set()
    evidence = []
    for source in sources:
        if not isinstance(source, dict):
            continue
        for entry in source.get("selection_evidence", ()) or ():
            if not isinstance(entry, dict):
                continue
            key = json.dumps(entry, ensure_ascii=False, sort_keys=True)
            if key in seen:
                continue
            seen.add(key)
            evidence.append(entry)
    return evidence
