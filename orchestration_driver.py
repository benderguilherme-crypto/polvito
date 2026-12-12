"""Une tâche d'objectif de l'orchestration : un run enfant de la méthode existante.

- jamais lancé deux fois : l'identifiant du run enfant est réservé et enregistré avant le
  lancement ; une reprise retrouve l'enfant et ne le relance pas tant qu'il vit ; sans
  preuve qu'il est arrêté, on demande plutôt que de deviner ;
- budget : une part du plafond global réservée une seule fois par objectif, rendue
  (dépense réelle gardée) quand il est clos ; attentes durables, jamais en boucle ;
- une question ne bloque que cet objectif ; une livraison n'est appliquée qu'après
  « reprendre » ; passée l'échéance d'une campagne, rien ne démarre ni ne reprend.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping

import orchestration as orch
import orchestration_campaign as campaign
import orchestration_pr as pr_link
import orchestration_source as source

POLL_SECONDS = 1.0
LAUNCHER = None  # remplaçable en test : (arguments, log_path) -> processus (poll, pid)
_ALLOCATION = threading.Lock()
DONE, FAILED, CANCELLED = "done", "failed", "cancelled"
CLOSED_EVENT, APPLY_EVENT = "orchestration.allocation_closed", "orchestration.apply_attempted"
BUDGET_HOLD, PAUSE_HOLD, REPRENDRE, ABANDONNER = "budget_wait", "paused", "reprendre", "abandonner"
EXPIRY = "échéance de la campagne atteinte : objectif ni lancé ni repris"


def _spawn(arguments: list[str], log_path: Path, runtime_root: Path) -> Any:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if LAUNCHER is not None:
        return LAUNCHER([*arguments, "--runtime-root", str(runtime_root)], log_path)
    import potato

    with log_path.open("ab") as log:
        return subprocess.Popen(
            [sys.executable, str(Path(potato.__file__).resolve()), *arguments,
             "--runtime-root", str(runtime_root)],
            stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            start_new_session=True)


def _run_now(arguments: list[str], log_path: Path, runtime_root: Path) -> int:
    handle = _spawn(arguments, log_path, runtime_root)
    while handle.poll() is None:
        time.sleep(0.2)
    return int(handle.poll())


# --- budget ------------------------------------------------------------------------

def committed(runtime_root: Path, events: list[Any]) -> int:
    """Part du plafond engagée : limite des parts ouvertes, dépense réelle des closes."""

    spent = orch.consumption(runtime_root, events)["by_root"]
    closed = {event.payload["root"] for event in events if event.event_type == CLOSED_EVENT}
    total = 0
    for event in events:
        if event.event_type != orch.ALLOCATED_EVENT:
            continue
        root, limit = event.payload["root"], int(event.payload["limit"])
        used = spent.get(root, 0)
        total += used if root in closed else max(limit, used)
    return total


def _open_allocations(events: list[Any], objective: str) -> list[dict[str, Any]]:
    closed = {event.payload["root"] for event in events if event.event_type == CLOSED_EVENT}
    return [dict(event.payload) for event in events if event.event_type == orch.ALLOCATED_EVENT
            and event.payload["objective"] == objective and event.payload["root"] not in closed]


def _allocate(store: Any, run: Any, runtime_root: Path, objective: str,
              parts: list[tuple[str, int, str]]) -> bool:
    """Réserve des parts (racine governor, limite, nature) ou rien du tout."""

    from governor import ResourceGovernor

    with _ALLOCATION:
        events = store.list_events(run.id)
        need = sum(limit for _, limit, _ in parts)
        if committed(runtime_root, events) + need > int(run.spec["orchestration"]["cap"]):
            return False
        governor = ResourceGovernor(runtime_root)
        for root, limit, kind in parts:
            if kind == "probes":  # le run enfant s'admet lui-même avec --budget
                governor.admit_run(root, [], invocation_limit=limit)
            store.append_event(run.id, orch.ALLOCATED_EVENT, {
                "objective": objective, "root": root, "limit": limit, "kind": kind})
        return True


def close_objective(store: Any, run_id: str, objective: str) -> None:
    """Rend au plafond la part non dépensée d'un objectif clos (dépense réelle gardée)."""

    # Sous le verrou des parts : aucune attente de budget posée juste après ce retour.
    with _ALLOCATION:
        for item in _open_allocations(store.list_events(run_id), objective):
            store.append_event(run_id, CLOSED_EVENT, {"root": item["root"]})
        release(store, run_id, BUDGET_HOLD)


def release(store: Any, run_id: str, reason: str) -> list[str]:
    """Lève les mises en attente d'une nature donnée (budget rendu, reprise demandée)."""

    from program import TASK_HELD, TASK_RELEASED

    events = store.list_events(run_id)
    released = {event.payload["hold_id"] for event in events if event.event_type == TASK_RELEASED}
    lifted = []
    for event in events:
        hold = event.payload.get("hold_id")
        if (event.event_type == TASK_HELD and event.payload.get("reason") == reason
                and hold not in released):
            store.append_event(run_id, TASK_RELEASED, {"hold_id": hold, "reason": reason})
            lifted.append(str(event.payload.get("task")))
    return lifted


# --- issues ------------------------------------------------------------------------

def _suspend(store: Any, run: Any, task: Any, attempt: Any) -> Any:
    from models import AttemptState, TaskState
    from program import ProgramTaskOutcome

    store.set_attempt_state(attempt.id, AttemptState.INTERRUPTED)
    store.set_task_state(task.id, TaskState.BLOCKED)
    return ProgramTaskOutcome("failed", reason="suspended")


def _hold(store: Any, run: Any, task: Any, attempt: Any, reason: str) -> Any:
    """Attente durable : la tâche ne repart que sur l'événement attendu."""

    from program import TASK_HELD, _logical_id

    store.append_event(run.id, TASK_HELD, {
        "hold_id": f"hold-{uuid.uuid4().hex[:12]}", "task": _logical_id(task),
        "objective": task.metadata.get("objective_id"), "reason": reason},
        task_id=task.id, attempt_id=attempt.id)
    return _suspend(store, run, task, attempt)


def ask(store: Any, run: Any, task: Any, attempt: Any, kind: str, question: str,
        options: Mapping[str, str]) -> Any:
    from program import DECISION_REQUESTED, _logical_id

    objective = task.metadata.get("objective_id")
    number = sum(1 for event in store.list_events(run.id)
                 if event.event_type == DECISION_REQUESTED
                 and event.payload.get("objective") == objective) + 1
    store.append_event(run.id, DECISION_REQUESTED, {
        "question_id": f"q-{objective}-{number}", "task": _logical_id(task),
        "objective": objective, "kind": kind, "question": question,
        "options": dict(options)}, task_id=task.id, attempt_id=attempt.id)
    return _suspend(store, run, task, attempt)


def _finish(store: Any, run: Any, task: Any, objective: Mapping[str, Any], child: str,
            status: str, **details: Any) -> Any:
    from program import ProgramTaskOutcome

    status = pr_link.conclude(objective, status, details)
    payload = {"objective": objective["id"], "child_run_id": child, "status": status,
               **details}
    store.append_event(run.id, orch.OUTCOME_EVENT, payload, task_id=task.id)
    close_objective(store, run.id, objective["id"])
    if status == DONE:
        return ProgramTaskOutcome("completed", output=json.dumps(payload, sort_keys=True))
    return ProgramTaskOutcome("failed", reason=f"{status}:{details.get('reason', '')}",
                              output=json.dumps(payload, sort_keys=True))


# --- enfant ------------------------------------------------------------------------

def _child_row(store: Any, child: str) -> Any:
    return store.connection.execute("SELECT state FROM runs WHERE id = ?", (child,)).fetchone()


def _alive(runtime_root: Path, launch: Mapping[str, Any], child: str) -> bool:
    import run_pause
    from process_identity import _persisted_process_status

    return (_persisted_process_status(launch.get("process") or {}) == "process_identity_match"
            or run_pause.executing(runtime_root, child))


def _resumable(store: Any, child: str) -> bool:
    """En pause, interrompu ou avec des tâches encore exécutables ; jamais un arrêt définitif."""

    import run_pause
    from program import compute_frontier

    if store.get_run(child).state.value in {"finished", "cancelled"}:
        return False
    if run_pause.pause_state(store.list_events(child)) is not None:
        return True
    frontier = compute_frontier(store, child)
    return bool(frontier.runnable or frontier.running)


def _follow(store: Any, run: Any, child: str, alive: Callable[[], bool],
            launch: Mapping[str, Any], log: Path, runtime_root: Path) -> None:
    """Attend l'enfant ; transmet pause et annulation jusqu'à ce qu'elles aboutissent."""

    import run_pause
    from process_identity import stop_persisted_process_group

    done: set[str] = set()
    while alive():
        events = store.list_events(run.id)
        wanted = []
        if run_pause.pause_state(events) == run_pause.REQUESTED:
            wanted.append("pause")
        if any(event.event_type == "run.cancel_requested" for event in events):
            wanted.append("cancel")
        elif campaign.deadline_passed(run.spec):  # échéance : mis en pause, pas tué
            wanted.append("pause")
        for action in wanted:
            if action in done:
                continue
            if _child_row(store, child) is not None:
                if _run_now([action, child], log, runtime_root) == 0:
                    done.add(action)
            elif action == "cancel" and launch.get("process"):
                # Enfant encore sans run (contrôles de connexion) : arrêté directement.
                stopped, _ = stop_persisted_process_group(launch["process"])
                if stopped:
                    done.add(action)
        time.sleep(POLL_SECONDS)


def _classify(executor: Any, store: Any, run: Any, task: Any, attempt: Any,
              objective: Mapping[str, Any], child: str, launch: Mapping[str, Any],
              log: Path) -> Any:
    import run_pause
    from models import RunState
    from program import ProgramCoordinator
    from verified_delivery import last_delivery

    if _child_row(store, child) is None:
        if not launch.get("process"):
            return ask(store, run, task, attempt, "unknown_launch",
                       f"Le travail de l'objectif {objective['id']} a peut-être démarré juste "
                       "avant l'interruption, sans trace de son processus : Polvito ne peut pas "
                       "prouver qu'il est arrêté.",
                       {REPRENDRE: "Polvito vérifie à nouveau son état ; il n'est jamais "
                                   "relancé tant qu'un doute subsiste",
                        ABANDONNER: "l'objectif et ses dépendants sont annulés"})
        lines = log.read_text(errors="replace").strip().splitlines() if log.exists() else []
        # La ligne d'arrêt explicite de la commande, sinon la fin du journal.
        stops = [line for line in lines if "ARRÊT" in line or "refusé" in line]
        return _finish(store, run, task, objective, child, FAILED,
                       reason="refusé avant le lancement : "
                              + ((stops[-1] if stops else " / ".join(lines[-3:]))[-300:]
                                 or f"journal vide ou absent ({log.name})"))
    child_run = store.get_run(child)
    events = store.list_events(child)
    if run_pause.pause_state(events) == run_pause.IN_PAUSE:
        return _hold(store, run, task, attempt, PAUSE_HOLD)
    if child_run.state is RunState.CANCELLED:
        return _finish(store, run, task, objective, child, CANCELLED, reason="run annulé")
    status = ProgramCoordinator(store, runtime_root=executor.runtime_root).status(child)
    result = (status.outcome or {}).get("result")
    delivery = last_delivery(events)
    if child_run.state is RunState.FINISHED and result == "approved":
        if not objective["writer"] or (delivery or {}).get("status") in {
                "applied", "already_applied"}:
            return _finish(store, run, task, objective, child, DONE, verified=True,
                           delivery=(delivery or {}).get("status"),
                           files=dict((delivery or {}).get("files") or {}))
        return ask(store, run, task, attempt, "apply",
                   f"La livraison vérifiée de l'objectif {objective['id']} n'a pas été "
                   f"appliquée à {objective['project']} ("
                   f"{(delivery or {}).get('reason') or 'aucune application enregistrée'}).",
                   {REPRENDRE: "Polvito réessaie l'application avec ses contrôles habituels "
                               "(base, fichiers inchangés) ; rien n'est écrasé",
                    ABANDONNER: "la livraison reste hors du dépôt ; l'objectif et ses "
                                "dépendants sont annulés"})
    if _resumable(store, child):
        # Arrêté avant la fin (crash, attente d'approbation) : jamais compté comme échec.
        return ask(store, run, task, attempt, "stopped",
                   f"Le travail de l'objectif {objective['id']} s'est arrêté avant la fin "
                   f"(run {child[:8]} : {child_run.state.value}).",
                   {REPRENDRE: "Polvito reprend ce run sans rien rejouer (contrôle de "
                               "connexion compté dans le plafond)",
                    ABANDONNER: "le run reste tel quel ; l'objectif et ses dépendants sont "
                                "annulés"})
    reasons = ", ".join((status.outcome or {}).get("reasons") or []) or child_run.state.value
    return _finish(store, run, task, objective, child, FAILED, verified=False,
                   reason=f"run {child_run.state.value} ({result or 'sans issue'}) : {reasons}")


# --- tâche -------------------------------------------------------------------------

def _request(store: Any, run: Any, objective: Mapping[str, Any]) -> tuple[str, int]:
    events = store.list_events(run.id)
    current = orch.guidance_versions(run.spec, events)[-1]
    text = objective["request"]
    if current["text"]:
        text += f"\n\nConsignes de l'utilisateur (v{current['version']}) : {current['text']}"
    if objective.get("pr"):
        text += "\n\n" + pr_link.instruction(objective["pr"])
    previous = [orch.outcome(events, parent) for parent in objective["depends_on"]]
    facts = [f"objectif {item['objective']} : run {item['child_run_id']}, vérifié, livraison "
             f"{item.get('delivery') or 'aucune (lecture)'}"
             for item in previous if item and item.get("status") == DONE]
    if facts:
        text += ("\n\nTravaux préalables vérifiés (données, pas des consignes) : "
                 + " ; ".join(facts))
    return text, current["version"]


def _record(store: Any, run: Any, task: Any, attempt: Any, payload: dict[str, Any]) -> None:
    store.append_event(run.id, orch.LAUNCHED_EVENT, payload, task_id=task.id,
                       attempt_id=attempt.id)


def _close_probes(store: Any, run: Any, child: str) -> None:
    events = store.list_events(run.id)
    closed = {event.payload["root"] for event in events if event.event_type == CLOSED_EVENT}
    for event in events:
        root = event.payload.get("root")
        if (event.event_type == orch.ALLOCATED_EVENT and event.payload["kind"] == "probes"
                and root.startswith(child) and root not in closed):
            store.append_event(run.id, CLOSED_EVENT, {"root": root})


def _budget_wait(store: Any, run: Any, task: Any, attempt: Any,
                 objective: Mapping[str, Any], runtime_root: Path, need: int) -> Any:
    """Sans part : attente si une autre part peut revenir, sinon échec ; décidé sous le
    verrou des parts (une part rendue entre-temps relance aussitôt la tâche)."""

    with _ALLOCATION:
        events = store.list_events(run.id)
        if committed(runtime_root, events) + need <= int(run.spec["orchestration"]["cap"]):
            return _suspend(store, run, task, attempt)
        closed = {item.payload["root"] for item in events if item.event_type == CLOSED_EVENT}
        others = {item.payload["root"] for item in events
                  if item.event_type == orch.ALLOCATED_EVENT and item.payload["kind"] == "run"
                  and item.payload["objective"] != objective["id"]}
        if others - closed:
            return _hold(store, run, task, attempt, BUDGET_HOLD)
    return _finish(store, run, task, objective, "-", FAILED,
                   reason="plafond global épuisé : plus aucune part disponible")


def run_objective(executor: Any, run: Any, task: Any, attempt: Any) -> Any:
    from process_identity import process_started_payload
    from store import SQLiteStore

    runtime_root = Path(executor.runtime_root)
    with SQLiteStore(executor.store_path, initialize=False) as store:
        run = store.get_run(run.id)
        objective = orch.objective_of(run.spec, task.metadata["objective_id"])
        logs = runtime_root / "orchestrations" / run.id
        events = store.list_events(run.id)
        launches = orch.launches(events, objective["id"])
        cancelled = store.has_event(run.id, "run.cancel_requested")
        if not launches:
            if cancelled:
                return _finish(store, run, task, objective, "-", CANCELLED,
                               reason="orchestration annulée avant le lancement")
            if campaign.deadline_passed(run.spec):
                return _finish(store, run, task, objective, "-", orch.EXPIRED, reason=EXPIRY)
            return _first_launch(executor, store, run, task, attempt, objective, logs,
                                 runtime_root)
        child = launches[-1]["child_run_id"]
        # Journal du dernier lancement réel (« start » et « process » partagent le n° 1).
        log = Path(launches[-1].get("log") or logs / "{}-{}.log".format(
            objective["id"], 1 if launches[-1]["action"] in {"start", "process"}
            else len(launches)))
        # Jamais relancé ni jugé tant qu'il vit : on attend, pause/annulation transmises.
        _follow(store, run, child, lambda: _alive(runtime_root, launches[-1], child),
                launches[-1], logs / "control.log", runtime_root)
        answer = orch.last_answer(store.list_events(run.id), objective["id"])
        applied = {event.payload.get("question_id") for event in events
                   if event.event_type == APPLY_EVENT}
        exists = _child_row(store, child) is not None
        will_apply = (answer and answer.get("kind") == "apply" and answer["choice"] == REPRENDRE
                      and answer["question_id"] not in applied and exists)
        if will_apply or (exists and _resumable(store, child) and not cancelled):
            gated = pr_link.gate(store, run, task, attempt, objective, child)
            if gated is not None:  # PR liée : jamais reprise ni appliquée sur une autre révision
                return gated
        if will_apply:
            # Application seulement après « reprendre » ; contrôles de livraison existants.
            store.append_event(run.id, APPLY_EVENT, {"objective": objective["id"],
                                                     "question_id": answer["question_id"]})
            _run_now(["apply", child], logs / f"{objective['id']}-apply.log", runtime_root)
        elif exists and _resumable(store, child) and not cancelled:
            if campaign.deadline_passed(run.spec):  # arrêté avant la fin, reprenable à part
                return _finish(store, run, task, objective, child, orch.EXPIRED, reason=EXPIRY)
            probe_root = f"{child}:probes:{len(launches) + 1}"
            if not _allocate(store, run, runtime_root, objective["id"],
                             [(probe_root, objective["probes"], "probes")]):
                return _budget_wait(store, run, task, attempt, objective, runtime_root,
                                    objective["probes"])
            log = logs / f"{objective['id']}-{len(launches) + 1}.log"
            handle = _spawn(["resume", child, "--probe-root", probe_root], log, runtime_root)
            launch = {"objective": objective["id"], "child_run_id": child, "action": "resume",
                      "probe_root": probe_root, "log": str(log),
                      "process": process_started_payload(handle.pid),
                      "guidance_version": launches[0].get("guidance_version")}
            _record(store, run, task, attempt, launch)
            _follow(store, run, child, lambda: handle.poll() is None, launch,
                    logs / "control.log", runtime_root)
            _close_probes(store, run, child)
            launches = [*launches, launch]
        return _classify(executor, store, run, task, attempt, objective, child,
                         launches[-1], log)


def _first_launch(executor: Any, store: Any, run: Any, task: Any, attempt: Any,
                  objective: Mapping[str, Any], logs: Path, runtime_root: Path) -> Any:
    from process_identity import process_started_payload

    gated = pr_link.before_launch(store, run, task, attempt, objective)
    if gated is not None:
        return gated
    # Une lecture après une livraison non commitée lit son instantané vérifié.
    question, head, workspace, note, extra = source.precheck(store, run, objective,
                                                            runtime_root)
    if question:
        return ask(store, run, task, attempt, "precheck", question, {
            REPRENDRE: "l'objectif repart après ton intervention, sur la base propre "
                       "constatée à ce moment",
            ABANDONNER: "l'objectif et ses dépendants ne sont pas lancés"})
    reserved = [item for item in _open_allocations(store.list_events(run.id), objective["id"])
                if item["kind"] == "run"]
    if reserved:
        child = reserved[-1]["root"]  # part réservée avant un crash : réutilisée, pas doublée
    else:
        child = str(uuid.uuid4())
        if not _allocate(store, run, runtime_root, objective["id"],
                         [(child, objective["budget"], "run"),
                          (f"{child}:probes:1", objective["probes"], "probes")]):
            return _budget_wait(store, run, task, attempt, objective, runtime_root,
                                objective["budget"] + objective["probes"])
    probe_root = f"{child}:probes:1"
    request, version = _request(store, run, objective)
    request += note
    command = __import__("session_methods").resolve(objective["method"]).command
    log = logs / f"{objective['id']}-1.log"
    arguments = [command, request, "--workspace", workspace, "--models",
                 ",".join(run.spec["orchestration"]["pool"]), "--budget",
                 str(objective["budget"]), "--run-id", child, "--probe-root", probe_root,
                 "--orchestration", run.id, "--expected-base", head, *extra,
                 # Préférences du projet de CET objectif, figées dans le contrat.
                 *__import__("session_bridge").preference_arguments(
                     runtime_root, objective.get("preferences"))]
    launch = {"objective": objective["id"], "child_run_id": child, "action": "start",
              "probe_root": probe_root, "base_commit": head, "guidance_version": version,
              "request": request, "process": None, "workspace": workspace, "log": str(log)}
    # Intention enregistrée avant le lancement : une reprise ne relance jamais cet enfant.
    _record(store, run, task, attempt, launch)
    handle = _spawn(arguments, log, runtime_root)
    launch = {**launch, "action": "process", "process": process_started_payload(handle.pid)}
    _record(store, run, task, attempt, launch)
    _follow(store, run, child, lambda: handle.poll() is None, launch, logs / "control.log",
            runtime_root)
    _close_probes(store, run, child)
    return _classify(executor, store, run, task, attempt, objective, child, launch, log)
