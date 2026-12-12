"""Essai de sélection par run : bras A (lecture actuelle) ou B (lecture calibrée).

Un essai ne crée ni routeur ni moteur : il fixe, pour UN run, la lecture du
moteur de sélection existant et l'instantané de mesures qu'il lit. Garanties :

* l'instantané est fourni explicitement, épinglé par son empreinte sha256 et
  relu en mémoire une seule fois ; une empreinte différente refuse le run ;
* le runtime de l'essai est distinct du runtime actif : aucune observation ni
  outcome de l'essai n'entre dans les mesures qui départagent les modèles ;
* l'identité de l'essai est inscrite dans la spec du run (preuve) ;
* après exécution, le plan exécuté (profils réels par rôle, modèles servis) est
  confronté au plan des rôles enregistré avant les appels ; tout écart est un
  échec explicite.

Sans essai, rien de ce module n'est appelé : le fonctionnement reste celui d'avant.
"""

from __future__ import annotations

import contextlib
import copy
import fcntl
import hashlib
import json
import os
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from performance import PerformanceSnapshot
from selection import SelectionPolicy, calibrated_policy, resolve_policy

SCHEMA = "potato.selection_trial.v1"
SPEC_FIELD = "selection_trial"
READINGS = ("current", "calibrated")
_SHA256 = re.compile(r"[0-9a-f]{64}")

# Rôle écrit par le compilateur → rôle de la répartition qui doit le tenir.
_ASSIGNED_ROLE = {
    "arena_candidate": "producers", "explorer": "producers", "investigator": "producers",
    "reviewer": "producers",
    "arena_judge": "judge", "judge": "judge",
    "review_reconciler": "synthesizer", "how_synthesizer": "synthesizer",
    "causal_synthesizer": "synthesizer", "architecture_synthesizer": "synthesizer",
    "arena_synthesizer": "synthesizer", "swarm_synthesizer": "synthesizer",
    # La correction unique d'une synthèse revient à son synthétiseur.
    "repair_producer": "synthesizer",
    "final_verifier": "verifier",
    "arena_writer": "writer", "writer": "writer",
}


class TrialError(ValueError):
    """Un essai de sélection est refusé avant tout appel de modèle."""


def file_sha256(path: str | Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     default=str).encode()).hexdigest()


def _contains(parent: Path, child: Path) -> bool:
    return child == parent or parent in child.parents


@dataclass(frozen=True)
class SelectionTrial:
    reading: str
    snapshot_path: Path
    snapshot_sha256: str
    snapshot: PerformanceSnapshot
    runtime_root: Path
    # Plan commun validé (rejoué sans appel) et campagne qui gouverne l'essai.
    common_plan: Mapping[str, Any] | None = None
    campaign: Path | None = None
    campaign_key: str | None = None

    def policy(self, configured: str | SelectionPolicy | None) -> SelectionPolicy:
        """La politique configurée, dans la lecture demandée pour ce run."""
        base = resolve_policy(configured)
        return calibrated_policy(base, scope="run") if self.reading == "calibrated" \
            else base

    def evidence(self, *, profiles: Mapping[str, Any], governor: Mapping[str, Any],
                 pool: Iterable[str] = ()) -> dict[str, Any]:
        chosen = sorted(pool) or sorted(profiles)
        return {
            "schema": SCHEMA, "reading": self.reading,
            "snapshot_path": str(self.snapshot_path),
            "snapshot_file_sha256": self.snapshot_sha256,
            "snapshot_id": self.snapshot.id,
            "runtime_root": str(self.runtime_root),
            # Mêmes profils, capacités et permissions dans les deux bras : comparés
            # par empreinte, jamais supposés.
            "profiles_digest": _digest({item: profiles.get(item) for item in chosen}),
            "governor_digest": _digest(governor),
            **({"common_plan_sha256": self.common_plan["sha256"],
                "common_plan_source": self.common_plan["source"]}
               if self.common_plan else {}),
            **({"campaign": str(self.campaign), "campaign_key": self.campaign_key}
               if self.campaign else {}),
        }

    def still_pinned(self) -> bool:
        try:
            return file_sha256(self.snapshot_path) == self.snapshot_sha256
        except OSError:
            return False


def isolated_runtime(runtime_root: str | Path | None, active_runtime: str | Path) -> Path:
    if runtime_root is None:
        raise TrialError("un essai exige un --runtime-root d'essai explicite")
    root = Path(runtime_root).expanduser().resolve()
    active = Path(active_runtime).expanduser().resolve()
    if _contains(active, root) or _contains(root, active):
        raise TrialError(f"le runtime d'essai {root} recouvre le runtime actif {active}")
    return root


def load_trial(reading: str, snapshot_path: str | Path | None, expected_sha256: str | None,
               *, runtime_root: str | Path | None, active_runtime: str | Path,
               active_snapshot: str | Path) -> SelectionTrial:
    """Valide un essai ; tout défaut le refuse avant le moindre appel."""
    if reading not in READINGS:
        raise TrialError(f"lecture inconnue : {reading!r} (attendu : {', '.join(READINGS)})")
    if snapshot_path is None or expected_sha256 is None:
        raise TrialError("un essai exige --selection-snapshot et --selection-snapshot-sha256")
    if not _SHA256.fullmatch(str(expected_sha256)):
        raise TrialError("--selection-snapshot-sha256 attend 64 caractères hexadécimaux")
    path = Path(snapshot_path).expanduser().resolve()
    root = isolated_runtime(runtime_root, active_runtime)
    if path == Path(active_snapshot).resolve():
        raise TrialError("l'instantané actif n'est pas figé : fournis une copie épinglée")
    try:
        actual = file_sha256(path)
    except OSError as error:
        raise TrialError(f"instantané absent ou illisible : {path} ({error})") from error
    if actual != expected_sha256:
        raise TrialError(f"instantané modifié : sha256 {actual} ≠ {expected_sha256} attendu")
    try:
        snapshot = PerformanceSnapshot.load(path)
    except ValueError as error:
        raise TrialError(f"instantané invalide : {error}") from error
    return SelectionTrial(reading, path, actual, snapshot, root)


def _assignments(spec: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    found = []
    for task in spec.get("tasks") or ():
        plan = task.get("routing_plan") if isinstance(task, Mapping) else None
        assignment = plan.get("role_assignment") if isinstance(plan, Mapping) else None
        if isinstance(assignment, Mapping) and assignment not in found:
            found.append(assignment)
    return found


def recorded_plan_problems(spec: Mapping[str, Any]) -> list[str]:
    """Avant tout appel : la répartition figée dans la spec est celle du sélecteur."""
    trial = spec.get(SPEC_FIELD)
    planned = [item["assignment"] for item in ((trial or {}).get("role_plans") or {}).values()]
    found = _assignments(spec)
    if len(planned) != 1:
        return [f"{len(planned)} plan(s) des rôles calculé(s) pour l'essai, 1 attendu"]
    if found != planned:
        return ["la répartition inscrite dans le run diffère du plan calculé par le sélecteur"]
    return []


def _expected(assignment: Mapping[str, Any]) -> dict[str, set[str]]:
    writer = assignment.get("writer")
    return {
        "producers": set(assignment.get("producers") or ()),
        "judge": {assignment["judge"]} if assignment.get("judge") else set(),
        "synthesizer": {assignment["synthesizer"]} if assignment.get("synthesizer") else set(),
        "verifier": {assignment["verifier"]} if assignment.get("verifier") else set(),
        "writer": {writer} if writer else set(),
    }


def served_confirmation(source: Any, served: Sequence[str]) -> str:
    """Degré de confirmation du modèle servi : jamais plus que sa source ne prouve."""
    if not served:
        return "none"
    if not isinstance(source, str) or not source:
        return "unrecorded"
    return "provider_confirmed" if source.startswith("provider_") else "client_declared"


def executed_plan(store: Any, run_id: str) -> dict[str, Any]:
    """Plan enregistré, ce qui a réellement tourné, et les écarts. Lecture seule."""
    from model_probe import served_matches

    run = store.get_run(run_id)
    trial = run.spec.get(SPEC_FIELD)
    assignments = _assignments(run.spec)
    problems: list[str] = []
    if not isinstance(trial, Mapping) or trial.get("schema") != SCHEMA:
        problems.append("run sans preuve d'essai de sélection")
    if len(assignments) != 1:
        problems.append(f"{len(assignments)} répartition(s) des rôles enregistrée(s), 1 attendue")
    expected = _expected(assignments[0]) if len(assignments) == 1 else {}
    planned = set().union(*expected.values()) if expected else set()
    executed = []
    for artifact in sorted(store.list_artifacts(run_id), key=lambda item: item.id):
        metadata = artifact.metadata
        profile = metadata.get("profile_id")
        if not isinstance(profile, str) or not profile:
            continue
        role = metadata.get("multi_agent_role")
        requested = metadata.get("model")
        served = [str(item) for item in metadata.get("observed_models") or ()]
        source = metadata.get("served_identity_source")
        executed.append({"artifact_id": artifact.id, "role": role, "profile_id": profile,
                         "model_requested": requested, "models_served": served,
                         "served_identity_source": source,
                         "served_confirmation": served_confirmation(source, served)})
        slot = _ASSIGNED_ROLE.get(role) if isinstance(role, str) else None
        allowed = expected.get(slot) if slot else planned
        if expected and profile not in (allowed or planned):
            problems.append(f"{role or 'tâche'} exécuté par {profile}, hors du plan "
                            f"({', '.join(sorted(allowed or planned))})")
        if requested and requested != "cli-default" and served and not any(
                served_matches(str(requested), item) for item in served):
            problems.append(f"{profile} : modèle servi {served} ≠ demandé {requested}")
    return {"run_id": run_id, "trial": dict(trial) if isinstance(trial, Mapping) else None,
            "role_assignment": dict(assignments[0]) if len(assignments) == 1 else None,
            "selection": [dict(item) for item in _selection_decisions(run.spec)],
            "executed": executed, "problems": problems}


def _selection_decisions(spec: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """Décisions de sélection figées dans le plan (instantané, classement, raisons)."""
    decisions = []
    for task in spec.get("tasks") or ():
        plan = task.get("routing_plan") if isinstance(task, Mapping) else None
        if isinstance(plan, Mapping):
            decisions.extend(item for item in plan.get("selection_evidence") or ()
                             if isinstance(item, Mapping) and item not in decisions)
    return decisions


def compare_arms(first: Mapping[str, Any], second: Mapping[str, Any]) -> list[str]:
    """Deux preuves d'essai sont-elles comparables ? Liste des écarts invalidants."""
    problems = []
    for name in ("snapshot_file_sha256", "snapshot_id", "profiles_digest", "governor_digest",
                 "common_plan_sha256"):
        if first.get(name) != second.get(name):
            problems.append(f"{name} diffère entre les bras")
    if first.get("runtime_root") == second.get("runtime_root"):
        problems.append("les deux bras partagent le même runtime")
    if {first.get("reading"), second.get("reading")} != set(READINGS):
        problems.append("les bras doivent être « current » et « calibrated »")
    return problems


# --- Plan commun : le planner analyse UNE fois, les deux bras rejouent ----------------

COMMON_PLAN_SCHEMA = "potato.common_plan.v1"
# Dimensions du routage figées pour les deux bras : la méthode de travail. Les
# affectations de modèles n'y figurent pas, chaque bras garde son sélecteur.
FROZEN_DIMENSIONS = ("task_type", "topology", "needs_write", "playbooks", "capabilities",
                     "complexity", "risk")


class RecordingPlanner:
    """Planner réel, inchangé, dont chaque proposition est conservée telle quelle."""

    def __init__(self, inner: Any):
        self.inner, self.proposals = inner, []

    def propose(self, request: str, context: Mapping[str, Any]) -> Any:
        value = self.inner.propose(request, context)
        self.proposals.append(value)
        return value


class FrozenPlanner:
    """Rejoue la proposition validée du plan commun : aucun appel de modèle.

    Le routeur la revalide avec exactement le même code qu'au premier passage.
    """

    def __init__(self, proposal: Any):
        self.proposal, self.calls = proposal, 0

    def propose(self, request: str, context: Mapping[str, Any]) -> Any:
        self.calls += 1
        return copy.deepcopy(self.proposal)


class LivePlannerRefused:
    """Un essai sans plan commun n'appelle jamais le planner en direct."""

    def propose(self, request: str, context: Mapping[str, Any]) -> Any:
        raise TrialError("le routeur demande le planner : un essai exige un plan commun "
                         "figé (--selection-common-plan)")


def plan_dimensions(plan: Any) -> dict[str, Any]:
    payload = plan.as_dict() if hasattr(plan, "as_dict") else dict(plan)
    return {name: (list(payload[name]) if isinstance(payload.get(name), (list, tuple))
                   else payload.get(name)) for name in FROZEN_DIMENSIONS}


def common_plan_payload(*, command: str, request: str, pool: Iterable[str],
                        proposals: list[Any], raw: Any, frozen: Any, methodology: str,
                        envelope: Mapping[str, Any], planner_calls: int) -> dict[str, Any]:
    # La proposition retenue est la dernière, celle que le routeur a validée ; un
    # essai précédent illisible reste compté dans planner_calls.
    return {
        "schema": COMMON_PLAN_SCHEMA, "command": command, "request": request,
        "pool": sorted(pool), "source": "planner" if proposals else "rules",
        "proposal": proposals[-1] if proposals else None,
        "planner_attempts": len(proposals),
        "routing": plan_dimensions(raw), "frozen": plan_dimensions(frozen),
        "methodology": methodology, "envelope": dict(envelope),
        "planner_calls": planner_calls,
    }


def load_common_plan(path: str | Path, expected_sha256: str | None) -> dict[str, Any]:
    if expected_sha256 is None or not _SHA256.fullmatch(str(expected_sha256)):
        raise TrialError("--selection-common-plan exige --selection-common-plan-sha256 valide")
    try:
        actual = file_sha256(path)
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise TrialError(f"plan commun absent ou illisible : {path} ({error})") from error
    if actual != expected_sha256:
        raise TrialError(f"plan commun modifié : sha256 {actual} ≠ {expected_sha256} attendu")
    if not isinstance(payload, dict) or payload.get("schema") != COMMON_PLAN_SCHEMA:
        raise TrialError("plan commun invalide : schéma inconnu")
    return {**payload, "sha256": actual, "path": str(Path(path).resolve())}


def drift(common: Mapping[str, Any], stage: str, observed: Mapping[str, Any]) -> list[str]:
    """Écarts entre le plan commun validé et ce que ce bras produit à ``stage``."""
    expected = common.get(stage) or {}
    return [f"{stage}.{name} : {observed.get(name)!r} ≠ {expected.get(name)!r} (plan commun)"
            for name in sorted(set(expected) | set(observed))
            if observed.get(name) != expected.get(name)]


# --- Campagne : plafond réservé d'avance, arrêt global, réconciliation ----------------

CAMPAIGN_SCHEMA = "potato.selection_campaign.v1"


@contextlib.contextmanager
def _campaign_lock(directory: Path):
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "campaign.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _append(directory: Path, event: Mapping[str, Any]) -> None:
    with (directory / "ledger.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def campaign_open(directory: str | Path, cap: int) -> dict[str, Any]:
    root = Path(directory)
    with _campaign_lock(root):
        config = root / "campaign.json"
        if config.exists():
            current = json.loads(config.read_text())
            if current.get("cap") != cap:
                raise TrialError(f"campagne existante au plafond {current.get('cap')}")
            return current
        payload = {"schema": CAMPAIGN_SCHEMA, "cap": int(cap)}
        config.write_text(json.dumps(payload, sort_keys=True))
        _append(root, {"event": "open", "cap": int(cap)})
        return payload


def campaign_state(directory: str | Path) -> dict[str, Any]:
    root = Path(directory)
    config = root / "campaign.json"
    if not config.exists():
        raise TrialError(f"campagne inconnue : {root}")
    cap = json.loads(config.read_text())["cap"]
    entries: dict[str, dict[str, Any]] = {}
    ledger = root / "ledger.jsonl"
    for line in (ledger.read_text(encoding="utf-8").splitlines() if ledger.exists() else ()):
        event = json.loads(line)
        if event["event"] in ("reserve", "settle", "reconcile", "carried"):
            entry = entries.setdefault(event["key"], {"status": "reserved"})
            entry.update({name: value for name, value in event.items()
                          if name not in ("event", "key")})
    # Un appel non réconcilié est compté à son maximum réservé : jamais moins.
    charged = sum(entry["actual"] if entry.get("actual") is not None else entry["maximum"]
                  for entry in entries.values())
    stop = root / "STOP"
    return {"cap": cap, "charged": charged, "remaining": cap - charged,
            "stopped": stop.exists(),
            "stop_reason": stop.read_text(encoding="utf-8").strip() if stop.exists() else None,
            "entries": entries}


def campaign_stop(directory: str | Path, reason: str) -> None:
    """Arrêt global : persistant, et vérifié par Potato lui-même avant tout appel."""
    root = Path(directory)
    with _campaign_lock(root):
        stop = root / "STOP"
        if not stop.exists():
            stop.write_text(reason + "\n", encoding="utf-8")
            _append(root, {"event": "stop", "reason": reason})


def campaign_gate(directory: str | Path | None, where: str) -> None:
    if directory is not None and (Path(directory) / "STOP").exists():
        raise TrialError(f"campagne arrêtée ({where}) : "
                         + (Path(directory) / "STOP").read_text(encoding="utf-8").strip())


def campaign_reserve(directory: str | Path, key: str, maximum: int, **detail: Any) -> None:
    """Réserve le maximum d'appels d'une étape avant tout lancement ; une seule fois."""
    root = Path(directory)
    with _campaign_lock(root):
        campaign_gate(root, f"réservation de {key}")
        state = campaign_state(root)
        if key in state["entries"]:
            raise TrialError(f"{key} a déjà été lancé dans cette campagne : aucune relance")
        if state["charged"] + maximum > state["cap"]:
            raise TrialError(f"plafond de campagne : {state['charged']} + {maximum} > "
                             f"{state['cap']} appels")
        _append(root, {"event": "reserve", "key": key, "maximum": int(maximum), **detail})


def campaign_settle(directory: str | Path, key: str, *, actual: int | None, status: str,
                    detail: Mapping[str, Any] | None = None) -> None:
    root = Path(directory)
    with _campaign_lock(root):
        _append(root, {"event": "settle", "key": key, "actual": actual, "status": status,
                       "detail": dict(detail or {})})


def runtime_calls(runtime_root: str | Path) -> int:
    """Lancements de modèle gouvernés dans un runtime d'essai (réessais compris).

    Chaque appel de modèle passe par une réservation du governor ; une
    réservation annulée avant lancement (`voided`) ne compte pas. Les contrôles de
    connexion, gouvernés eux aussi depuis le 2 nov. (nuit), sont comptés à part
    (`_TRIAL_PROBES`) : jamais deux fois.
    """
    database = Path(runtime_root) / "governor.db"
    if not database.exists():
        return 0
    with contextlib.closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        table = db.execute("SELECT 1 FROM sqlite_master WHERE name='reservations'").fetchone()
        if table is None:
            return 0
        return int(db.execute(
            "SELECT count(*) FROM reservations WHERE state != 'voided'"
            " AND phase != 'connection_check'").fetchone()[0])
