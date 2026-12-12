"""Campagne d'objectifs : l'orchestration existante, bornée dans le temps et tenue en
arrière-plan.

- échéance : une durée maximale est confirmée avec le contrat ; l'échéance absolue est
  fixée au lancement dans le programme enregistré, jamais repoussée par une reprise.
  Passée l'échéance, aucun objectif ne démarre ni ne reprend, et un travail en cours
  reçoit une demande de pause (il reste reprenable hors campagne) ;
- plafond : celui de l'orchestration, tenu par le ledger du governor : une reprise
  relit la dépense, elle ne la remet jamais à zéro ;
- arrière-plan : `potato orchestrate run|resume <id> --background` détache un
  processus ordinaire de la même commande ; le verrou d'exécutant du run empêche
  toute double exécution, l'état se relit avec `status` après réouverture ;
- arrêt : `stop_reason` dit pourquoi la campagne ne progresse plus (terminée, échéance,
  plafond, décision humaine, échec d'un parent, pause), d'après les seules preuves.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

from orchestration import OrchestrationRefused

# Horloge des échéances (remplaçable en test) : secondes depuis l'époque Unix.
CLOCK = time.time
LAUNCHER = None  # remplaçable en test : (arguments, log_path) -> processus (pid, poll)
FINAL = {"done", "failed", "cancelled", "expired", "stale"}


# --- échéance ----------------------------------------------------------------------

def parse_duration(text: str) -> int:
    """« 90m », « 6h », « 2h30m », « 45s » -> secondes ; refus sinon."""

    match = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m(?:in)?)?(?:(\d+)s)?", str(text).strip().lower())
    if not match or not any(match.groups()):
        raise OrchestrationRefused("duration_invalid", "durée attendue sous la forme 90m, 6h "
                                   "ou 2h30m")
    hours, minutes, seconds = (int(part or 0) for part in match.groups())
    return hours * 3600 + minutes * 60 + seconds


def describe_duration(seconds: int) -> str:
    hours, rest = divmod(int(seconds), 3600)
    minutes = rest // 60
    return (f"{hours} h " if hours else "") + (f"{minutes} min" if minutes or not hours
                                               else "").strip()


def fix_deadline(spec: dict[str, Any]) -> None:
    """Échéance absolue fixée une seule fois, au lancement, dans le programme enregistré :
    une reprise la relit et ne la repousse jamais."""

    duration = spec["orchestration"].get("max_duration_seconds")
    if duration and "deadline" not in spec["orchestration"]:
        spec["orchestration"]["deadline"] = CLOCK() + int(duration)


def deadline_of(spec: Mapping[str, Any]) -> float | None:
    value = (spec.get("orchestration") or {}).get("deadline")
    return float(value) if value is not None else None


def deadline_passed(spec: Mapping[str, Any]) -> bool:
    deadline = deadline_of(spec)
    return deadline is not None and CLOCK() >= deadline


def format_instant(epoch: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(epoch))


# --- arrière-plan ------------------------------------------------------------------

def _record_path(runtime_root: Path, plan_id: str) -> Path:
    import orchestration as orch

    return orch.plan_path(runtime_root, plan_id).with_suffix(".background.json")


def background_record(runtime_root: Path, plan_id: str) -> dict[str, Any] | None:
    path = _record_path(Path(runtime_root), plan_id)
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def background_alive(record: Mapping[str, Any] | None) -> bool:
    from process_identity import _persisted_process_status

    return bool(record) and _persisted_process_status(
        record.get("process") or {}) == "process_identity_match"


def launch_background(plan_id: str, runtime_root: Path, action: str) -> dict[str, Any]:
    """Détache `potato orchestrate <action> <id>` ; refusé si un exécutant vit déjà."""

    import run_pause
    from process_identity import process_started_payload

    runtime_root = Path(runtime_root)
    if action not in {"run", "resume"}:
        raise OrchestrationRefused("background_action", f"action inconnue : {action}")
    previous = background_record(runtime_root, plan_id)
    if run_pause.executing(runtime_root, plan_id) or background_alive(previous):
        raise OrchestrationRefused(
            "already_running", f"orchestration {plan_id[:8]} déjà exécutée par un autre "
            "processus ; suis-la avec `potato orchestrate status`")
    number = int((previous or {}).get("number", 0)) + 1
    log = Path(runtime_root) / "orchestrations" / plan_id / f"background-{number}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    arguments = ["orchestrate", action, plan_id, "--runtime-root", str(runtime_root)]
    if LAUNCHER is not None:
        handle = LAUNCHER(arguments, log)
    else:
        import potato

        with log.open("ab") as stream:
            handle = subprocess.Popen(
                [sys.executable, str(Path(potato.__file__).resolve()), *arguments],
                stdout=stream, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                start_new_session=True)
    record = {"plan_id": plan_id, "action": action, "number": number, "log": str(log),
              "pid": handle.pid, "process": process_started_payload(handle.pid),
              "started_at": format_instant(CLOCK())}
    path = _record_path(runtime_root, plan_id)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".background-")
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump(record, stream, ensure_ascii=False, indent=1)
    os.replace(temporary, path)
    return record


def background_line(runtime_root: Path, plan_id: str) -> str | None:
    record = background_record(runtime_root, plan_id)
    if record is None:
        return None
    alive = "en cours" if background_alive(record) else "terminé"
    return (f"Arrière-plan : `{record['action']}` n°{record['number']} lancé le "
            f"{record['started_at']} (processus {record['pid']}, {alive}) ; journal "
            f"{record['log']}")


# --- arrêt -------------------------------------------------------------------------

def stop_reason(rows: Sequence[Mapping[str, Any]], spec: Mapping[str, Any],
                run_state: str, engaged: int, cap: int) -> str:
    """Pourquoi la campagne ne progresse plus, ou qu'elle progresse ; jamais deviné."""

    states = {row["id"]: row["state"] for row in rows}
    open_ = [key for key, state in states.items() if state not in FINAL]
    if "running" in states.values():
        return "en cours"
    deadline = deadline_of(spec)
    expired = [key for key, state in states.items() if state == "expired"]
    if deadline is not None and (expired or open_) and CLOCK() >= deadline:
        return (f"arrêtée : échéance atteinte ({format_instant(deadline)}) ; non terminés : "
                f"objectif(s) {', '.join(expired + open_)}")
    starved = [row["id"] for row in rows if "plafond global épuisé"
               in str((row.get("outcome") or {}).get("reason") or "")]
    if starved:
        return (f"arrêtée : plafond global épuisé ({engaged}/{cap} engagés) ; objectif(s) "
                f"{', '.join(starved)} non lancés faute de budget")
    if not open_:
        return "terminée : chaque objectif est dans un état final"
    if run_state == "cancelled":
        return "annulée"
    paused = [key for key, state in states.items() if state == "paused"]
    if paused:
        return f"en pause : objectif(s) {', '.join(paused)} (reprendre avec resume)"
    ready = [key for key, state in states.items() if state == "ready"]
    if ready:
        return f"prête à reprendre : objectif(s) {', '.join(ready)} exécutable(s)"
    waiting = [key for key, state in states.items() if state == "awaiting_decision"]
    failed = {key for key, state in states.items() if state in {"failed", "stale", "expired"}}
    blocked = [row["id"] for row in rows if row["state"] == "pending"
               and set(row.get("depends_on") or ()) & failed]
    parts = []
    if waiting:
        parts.append(f"décision humaine requise pour l'objectif(s) {', '.join(waiting)}")
    if blocked:
        parts.append(f"objectif(s) {', '.join(blocked)} dépendent d'un objectif non abouti")
    if parts:
        return "en attente : " + " ; ".join(parts) + " ; rien d'autre n'est exécutable"
    return "prête à reprendre"
