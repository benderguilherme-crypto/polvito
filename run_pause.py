"""Pause reprenable d'un run : demande durable, frontière sûre, note de reprise.

Une pause n'est ni une annulation ni un échec. Elle passe par trois événements
du journal du run (append-only) :
- `run.pause_requested` : écrit par `potato pause <id>` (second terminal) ou
  par la session (Ctrl+C pendant un run) ; l'exécution en cours le lit à sa
  prochaine frontière sûre, entre deux lots de tâches ;
- `run.paused` : la frontière est atteinte, aucune nouvelle tâche n'est lancée ;
  le run passe à l'état `blocked` (reprenable, comme après une interruption) et
  l'événement porte la note de reprise ;
- `run.resumed` : `potato resume <id>` lève la pause avant de continuer.

Les tâches terminées, les clones d'écriture, le plan figé, la base Git, le pool
et les dépenses du governor ne sont pas touchés : la reprise repart du même
plan sans rejouer ce qui est terminé. Aucune livraison n'a lieu en pause.

Un seul processus exécute un run à la fois : `executor_lock` le garantit
(verrou de fichier, libéré par le système si le processus meurt). Il sert aussi
à savoir si une exécution est vivante quand une pause est demandée.
"""

from __future__ import annotations

import fcntl
import os
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping

PAUSE_REQUESTED = "run.pause_requested"
PAUSED = "run.paused"
RESUMED = "run.resumed"
REQUESTED, IN_PAUSE = "requested", "paused"
DONE_TASKS = {"completed", "skipped"}
LOCK_ATTEMPTS, LOCK_RETRY_SECONDS = 40, 0.05  # deux secondes au plus


def pause_state(events: Iterable[Any]) -> str | None:
    """None, « requested » (frontière pas encore atteinte) ou « paused »."""

    state = None
    for event in events:
        kind = event.event_type
        if kind == PAUSE_REQUESTED and state is None:
            state = REQUESTED
        elif kind == PAUSED:
            state = IN_PAUSE
        elif kind in {RESUMED, "run.cancel_requested", "run.cancelled"}:
            state = None
    return state


def last_note(events: Iterable[Any]) -> dict[str, Any] | None:
    notes = [event.payload for event in events if event.event_type == PAUSED]
    return dict(notes[-1]) if notes else None


def resume_note(run_id: str, tasks: Iterable[Any], *, blocker: str | None = None
                ) -> dict[str, Any]:
    """Note déterministe : fait, reste, blocage éventuel, prochaine action."""

    ordered = sorted(tasks, key=lambda task: task.number)
    completed = [task.step for task in ordered if task.state.value in DONE_TASKS]
    remaining = [task.step for task in ordered
                 if task.state.value not in DONE_TASKS | {"cancelled"}]
    failed = [task.step for task in ordered if task.state.value == "blocked"]
    if blocker is None and failed:
        blocker = "tâches bloquées : " + ", ".join(failed)
    return {
        "completed": completed,
        "remaining": remaining,
        "blocker": blocker,
        "next_action": (f"potato resume {run_id}" if remaining
                        else f"potato resume {run_id} (conclusion du run, aucune tâche à lancer)"),
    }


def note_lines(note: Mapping[str, Any]) -> list[str]:
    """Rendu texte de la note, identique partout (CLI, session)."""

    lines = [f"terminé : {', '.join(note.get('completed') or []) or 'rien'}",
             f"reste : {', '.join(note.get('remaining') or []) or 'rien'}"]
    if note.get("blocker"):
        lines.append(f"blocage : {note['blocker']}")
    lines.append(f"prochaine action : {note.get('next_action')}")
    return lines


def _lock_path(runtime_root: Path, run_id: str) -> Path:
    directory = Path(runtime_root) / "locks"
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"run-{run_id}.lock"


@contextmanager
def executor_lock(runtime_root: Path, run_id: str) -> Iterator[bool]:
    """Vrai si ce processus devient le seul exécutant du run ; faux s'il est déjà pris.

    Une lecture d'état (`executing`) tient le verrou quelques microsecondes : on
    réessaie brièvement, un vrai exécutant le garde, lui, pendant tout le run.
    """

    handle = _lock_path(runtime_root, run_id).open("a+b")
    try:
        for attempt in range(LOCK_ATTEMPTS):
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if attempt == LOCK_ATTEMPTS - 1:
                    yield False
                    return
                time.sleep(LOCK_RETRY_SECONDS)
        try:
            yield True
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


def executing(runtime_root: Path, run_id: str) -> bool:
    """Un processus vivant exécute-t-il ce run en ce moment ? (lecture seule)"""

    path = Path(runtime_root) / "locks" / f"run-{run_id}.lock"
    try:
        descriptor = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return False  # jamais exécuté par un processus de cette version
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        return False
    finally:
        os.close(descriptor)


# Une mission exécute ses étapes dans le même processus : pendant qu'elle tourne,
# l'ordonnanceur de l'étape consulte aussi la demande de pause de la mission.
_SCOPE: ContextVar[Callable[[], bool] | None] = ContextVar("potato_pause_scope", default=None)


@contextmanager
def scope(probe: Callable[[], bool]) -> Iterator[None]:
    token = _SCOPE.set(probe)
    try:
        yield
    finally:
        _SCOPE.reset(token)


def scope_requested() -> bool:
    probe = _SCOPE.get()
    return bool(probe and probe())


def display_state(events: Iterable[Any], runtime_root: Path, run_id: str,
                  raw_state: str) -> str:
    """État affiché : « paused », « pause_requested » (exécutant vivant) ou l'état brut."""

    if raw_state in {"finished", "cancelled"}:
        return raw_state
    state = pause_state(events)
    if state == IN_PAUSE and raw_state == "blocked":
        return "paused"
    if state == REQUESTED and executing(runtime_root, run_id):
        return "pause_requested"
    return raw_state
