"""Affichage de l'écriture parallèle : plan avant le « oui », puis état du run.

Tout est lu dans les preuves enregistrées (plan du runtime, tâches, événements,
artefacts, réservations du governor) ; rien n'est déduit d'un message.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

import parallel_write as pw


# Fin d'écriture d'une tentative : contribution figée, ou échec enregistré.
WRITER_ENDS = frozenset({"writer.artifact_frozen", "writer.failed",
                         "writer.change_scope_rejected", "writer.artifact_freeze_failed",
                         "writer.artifact_commit_failed", "task.failed"})


def _profile_text(profile: str | None, model: str | None) -> str:
    return f"{profile} ({model})" if model else str(profile)


def consumption(runtime_root: Path, root_run_id: str) -> dict[str, int]:
    """Invocations facturées par le governor sur ce budget, par nature."""

    path = Path(runtime_root) / "governor.db"
    counts = {"preparation": 0, "models": 0, "commands": 0, "unknown_outcome": 0,
              "limit": 0}
    if not path.is_file():
        return counts
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    try:
        rows = connection.execute(
            "SELECT class, profile_id, state FROM reservations "
            "WHERE root_run_id = ? AND state IN ('proposed','committed','settled_unknown')",
            (root_run_id,)).fetchall()
        limit = connection.execute("SELECT invocations_limit FROM budgets WHERE "
                                   "root_run_id = ?", (root_run_id,)).fetchone()
    except sqlite3.Error:
        return counts
    finally:
        connection.close()
    for execution_class, profile_id, state in rows:
        if execution_class == "planning":
            counts["preparation"] += 1
        elif profile_id == "local-command":
            counts["commands"] += 1
        else:
            counts["models"] += 1
        if state == "settled_unknown":
            counts["unknown_outcome"] += 1
    counts["limit"] = int(limit[0]) if limit else 0
    return counts


def plan_lines(plan: pw.Plan, runtime_root: Path) -> list[str]:
    spent = consumption(runtime_root, plan.plan_id)
    lines = [f"ÉCRITURE PARALLÈLE — plan {plan.plan_id[:8]}",
             f"Objectif : {plan.objective}",
             f"Base Git commune : {plan.base_commit}",
             f"Préparation : {_profile_text(plan.planner.get('profile'), plan.planner.get('model'))}"
             f" — {spent['preparation']} appel(s) de modèle déjà compté(s)"]
    if plan.probes:
        lines.append("Contrôles de connexion : " + ", ".join(
            f"{item['profile']} {'OK' if item['ok'] else 'ÉCHEC'}" for item in plan.probes)
            + f" ({len(plan.probes)} appel(s), déduits du plafond demandé)")
    if plan.state in {pw.PREPARED, pw.LAUNCHED, pw.REFUSED} and plan.units:
        lines.append(f"Découpage ({len(plan.units)} rédacteurs, chacun dans son clone) :")
        for index, unit in enumerate(plan.units, 1):
            lines.append(f"  {index}. {unit['id']} → {_profile_text(unit['writer'], unit.get('model'))}")
            lines.append(f"     fichiers : {', '.join(unit['paths'])}")
            lines.append(f"     objectif : {unit['objective']}")
        writers = [unit["writer"] for unit in plan.units]
        if len(set(writers)) < len(writers):
            lines.append("  Plusieurs rédacteurs partagent un profil : ce sont des agents "
                         "distincts, pas des fournisseurs distincts.")
        lines.append(f"Écritures simultanées prévues : {plan.capacity.get('simultaneous')} "
                     "— limites lues : " + "; ".join(plan.capacity.get("limits", [])))
        recipes = ", ".join(f"{item['id']}{'' if item['required'] else ' (facultative)'}"
                            for item in plan.recipes)
        lines.append("Intégration : clone distinct, contrôle des périmètres puis recettes "
                     f"officielles sur le résultat assemblé ({recipes}).")
        needs = plan.needs
        lines.append(
            f"Plafond global : {plan.budget} invocations (governor : préparation, rédaction, "
            f"commandes de vérification, réparations) ; minimum pour aller au bout : "
            f"{needs.get('minimum')} ; chaque réparation éventuelle : au moins "
            f"{needs.get('per_repair')}.")
    if plan.state != pw.PREPARED or plan.reasons:
        label = {pw.NOT_PARALLEL: "Travail non décomposable en écritures indépendantes",
                 pw.INVALID: "Découpage refusé par Polvito", pw.REFUSED: "Lancement impossible",
                 pw.LAUNCHED: "Déjà lancé"}.get(plan.state, "Remarque")
        for reason in plan.reasons or ["aucune raison donnée"]:
            lines.append(f"{label} : {reason}")
        if plan.state in {pw.NOT_PARALLEL, pw.INVALID, pw.REFUSED}:
            lines.append("Rien n'a été écrit. Pour un travail d'un seul tenant : /feature.")
    return lines


def _time(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None


def writer_intervals(store: Any, run_id: str, task_ids: dict[str, str]) -> dict[str, tuple]:
    """Intervalle de la dernière tentative de chaque rédacteur : processus démarré → issue."""

    starts: dict[str, datetime] = {}
    ends: dict[str, datetime] = {}
    latest = {task_id: store.get_latest_attempt(task_id) for task_id in task_ids}
    for event in store.list_events(run_id):
        attempt = latest.get(event.task_id)
        if attempt is None or event.attempt_id != attempt.id:
            continue
        moment = _time(event.created_at)
        if event.event_type == "writer.process_started" and moment:
            starts[event.task_id] = moment
        elif event.event_type in WRITER_ENDS and moment:
            ends.setdefault(event.task_id, moment)
    return {task_ids[task_id]: (starts[task_id], ends.get(task_id))
            for task_id in starts}


def overlap_seconds(intervals: dict[str, tuple]) -> float | None:
    """Durée pendant laquelle tous les rédacteurs écrivaient en même temps."""

    if len(intervals) < 2 or any(end is None for _, end in intervals.values()):
        return None
    start = max(begin for begin, _ in intervals.values())
    end = min(finish for _, finish in intervals.values())
    return (end - start).total_seconds()


def run_lines(store: Any, run: Any, runtime_root: Path) -> list[str]:
    from verified_delivery import last_delivery

    record = run.spec.get("parallel_write")
    if not isinstance(record, dict):
        return []
    tasks = {task.step: task for task in store.list_tasks(run.id)}
    events = store.list_events(run.id)
    lines = ["", "ÉCRITURE PARALLÈLE",
             f"base commune : {record.get('base_commit')}",
             f"préparation : {_profile_text(record['planner'].get('profile'), record['planner'].get('model'))}"]
    ids = {}
    for unit in record.get("units", []):
        task = tasks.get(unit["task"])
        if task is None:
            continue
        ids[task.id] = unit["id"]
        attempts = store.connection.execute(
            "SELECT COUNT(*) FROM attempts WHERE task_id = ?", (task.id,)).fetchone()[0]
        used = [event.payload.get("profile_id") for event in events
                if event.task_id == task.id and event.event_type == "writer.attempt_created"]
        lines.append(f"  {unit['id']} → {used[-1] if used else unit['writer']} : "
                     f"{task.state.value} ({attempts} tentative(s)) — périmètre "
                     f"{', '.join(unit['paths'])}")
        latest = store.get_latest_attempt(task.id)
        for artifact in store.list_artifacts(run.id):
            if (artifact.task_id == task.id and latest is not None
                    and artifact.attempt_id == latest.id
                    and artifact.metadata.get("role") == "candidate"):
                manifest = artifact.metadata.get("manifest") or {}
                files = [*manifest.get("created", []), *manifest.get("modified", []),
                         *manifest.get("deleted", [])]
                lines.append(f"     contribution {artifact.id[:8]} sha256 "
                             f"{str(artifact.metadata.get('sha256'))[:12]} (base "
                             f"{str(artifact.metadata.get('base_commit'))[:12]}) : "
                             f"{', '.join(files) or 'aucun fichier'}")
        for event in events:
            if event.task_id == task.id and event.event_type in {
                    "writer.failed", "writer.change_scope_rejected",
                    "writer.artifact_freeze_failed"}:
                detail = event.payload.get("error") or event.payload.get("error_code") or ""
                lines.append(f"     {event.event_type} {detail}".rstrip())
    overlap = overlap_seconds(writer_intervals(store, run.id, ids))
    if overlap is None:
        lines.append("écritures simultanées : non mesurables (rédacteur non terminé ou absent)")
    elif overlap > 0:
        lines.append(f"écritures simultanées : oui, chevauchement mesuré {overlap:.1f} s "
                     "(processus démarrés avant la fin de chacun)")
    else:
        lines.append("écritures simultanées : NON (aucun chevauchement mesuré)")
    integration = tasks.get(pw.INTEGRATION_TASK)
    verify = tasks.get(pw.VERIFY_TASK)
    issues = [event for event in events if event.event_type.startswith("integration.")]
    state = integration.state.value if integration else "absente"
    lines.append(f"intégration : {state}")
    missing = [unit["id"] for unit in record.get("units", [])
               if unit["task"] in tasks and tasks[unit["task"]].state.value != "completed"]
    if missing and state != "completed" and run.state.value != "running":
        lines.append(f"  intégration non lancée : contribution(s) manquante(s) : "
                     f"{', '.join(missing)} — rien n'est assemblé ni appliqué")
    for event in issues:
        detail = event.payload.get("detail") or event.payload.get("error") or ""
        lines.append(f"  {event.event_type} {detail}".rstrip())
    repairs = [task for step, task in tasks.items()
               if step.startswith("verify-repair-") and task.state.value == "completed"]
    lines.append(f"vérification du résultat assemblé : "
                 f"{verify.state.value if verify else 'absente'}"
                 + (f" ; réparée ({len(repairs)} tour(s))" if repairs else ""))
    delivery = last_delivery(events)
    lines.append(f"livraison : {delivery['status'] if delivery else 'aucune'}")
    spent = consumption(runtime_root, run.id)
    lines.append(f"invocations : {spent['preparation'] + spent['models'] + spent['commands']}"
                 f"/{spent['limit']} (préparation {spent['preparation']}, modèles "
                 f"{spent['models']}, commandes {spent['commands']}"
                 + (f", issue inconnue {spent['unknown_outcome']}" if spent['unknown_outcome']
                    else "") + ")")
    return lines


def summary_line(runtime_root: Path, run_id: str) -> str | None:
    """Une ligne pour /runs : rédacteurs, leur état, intégration et vérification."""

    from store import SQLiteStore

    database = Path(runtime_root) / "runtime.db"
    if not database.is_file():
        return None
    try:
        with SQLiteStore(database, initialize=False) as store:
            run = store.get_run(run_id)
            record = run.spec.get("parallel_write")
            if not isinstance(record, dict):
                return None
            tasks = {task.step: task for task in store.list_tasks(run_id)}
            writers = ", ".join(
                f"{unit['id']}→{unit['writer']} {tasks[unit['task']].state.value}"
                for unit in record.get("units", []) if unit["task"] in tasks)
            integration = tasks.get(pw.INTEGRATION_TASK)
            verify = tasks.get(pw.VERIFY_TASK)
            return (f"rédacteurs : {writers} ; intégration "
                    f"{integration.state.value if integration else '?'} ; vérification "
                    f"{verify.state.value if verify else '?'}")
    except Exception:  # noqa: BLE001 — l'affichage ne bloque jamais la session
        return None
