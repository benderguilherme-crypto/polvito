"""Exécution confirmée des scénarios d'usage, dans une copie confinée du commit.

Ordre fixe, sur UNE copie jetable du commit HEAD (l'état créé par une étape est
vu par la suivante, comme pour un utilisateur) : préparation, doctor, pilotage de
chaque fonctionnalité choisie, contrôle de l'état final, nettoyage.

- Chaque commande passe par `verify.run_confined_measure` (Seatbelt, réseau coupé,
  environnement minimal) et par une réservation du governor (commandes locales).
- Le doctor doit être en lecture : s'il modifie un fichier de la copie, il échoue.
- Le nettoyage ne termine que ce que Potato a lancé (groupes de processus des
  commandes de ce scénario, jamais un processus choisi par son nom), puis détruit
  la copie. La preuve est écrite AVANT, hors de la copie, dans le runtime ; elle
  est relue après le nettoyage : une preuve disparue fait échouer l'exécution.
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import project_usage as usage_mod

RECORD_DIR = "setup"
KEEP = 20
OUTPUT_TAIL = 1500
FILE_LIMIT = 64_000


class UsageRefused(Exception):
    def __init__(self, lines: list[str]):
        self.lines = lines
        super().__init__(lines[0] if lines else "refus")


def _key(root: str) -> str:
    return hashlib.sha256(str(root).encode()).hexdigest()[:16]


def record_path(runtime_root: Path, root: str) -> Path:
    return Path(runtime_root) / RECORD_DIR / f"usage-{_key(root)}.json"


def load_records(runtime_root: Path, root: str) -> list[dict[str, Any]] | None:
    path = record_path(runtime_root, root)
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("workspace") != str(root) or not isinstance(data["runs"], list):
            return None
        return data["runs"]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=1, sort_keys=True),
                         encoding="utf-8")
    os.replace(temporary, path)


def _save_record(runtime_root: Path, root: str, record: dict[str, Any]) -> None:
    previous = load_records(runtime_root, root) or []
    _write_json(record_path(runtime_root, root),
                {"workspace": str(root), "runs": [*previous, record][-KEEP:]})


def tree_digest(folder: Path) -> str:
    """Empreinte du contenu de la copie (noms et octets), pour juger le doctor."""

    digest = hashlib.sha256()
    for path in sorted(folder.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        digest.update(str(path.relative_to(folder)).encode() + b"\0")
        try:
            digest.update(hashlib.sha256(path.read_bytes()).digest())
        except OSError:
            digest.update(b"?")
    return digest.hexdigest()


def _terminate_own(pids: list[int]) -> list[int]:
    """Termine les groupes encore vivants parmi ceux que CE scénario a lancés."""

    killed = []
    for pid in pids:
        try:
            os.killpg(pid, 0)
        except (ProcessLookupError, PermissionError, OSError):
            continue
        try:
            os.killpg(pid, signal.SIGTERM)
            killed.append(pid)
        except OSError:
            pass
    return killed


def execute(runtime_root: Path, root: str, head: str, read: dict[str, Any],
            features: list[str], *, runner: Callable[..., dict[str, Any]] | None = None,
            terminate: Callable[[list[int]], list[int]] = _terminate_own) -> dict[str, Any]:
    """Exécute le scénario montré ; ``runner`` remplace l'exécution confinée en test."""

    from governor import BudgetRefused, ResourceGovernor
    from redaction import redact_sensitive
    from verify import run_confined_measure
    from workspace import create_readonly_snapshot, destroy_readonly_snapshot

    import potato

    usage = read["usage"]
    if not usage["driven"]:
        raise UsageRefused([f"Surface « {usage['surface']} » non pilotée par Polvito : rien "
                            "n'est exécuté et rien ne sera déclaré vérifié."])
    chosen = [item for item in usage["features"] if item["id"] in features]
    steps: list[tuple[str, str | None, dict[str, Any]]] = (
        [("prepare", None, step) for step in usage["prepare"]]
        + [("doctor", None, usage["doctor"])]
        + [("drive", item["id"], step) for item in chosen for step in item["drive"]]
        + [("cleanup", None, step) for step in usage["cleanup"]])
    runtime_root = Path(runtime_root)
    run_id = uuid.uuid4().hex[:12]
    evidence_dir = runtime_root / RECORD_DIR / "usage-evidence" / _key(root) / run_id
    root_id = f"setup-usage:{run_id}"
    potato._admitted_runner(runtime_root).admit_run(root_id, [], invocation_limit=len(steps))
    governor = ResourceGovernor(runtime_root)
    run = runner or run_confined_measure
    snapshots = runtime_root / "setup-snapshots"
    copy = create_readonly_snapshot(root, snapshots, execution_id=f"usage-{run_id}",
                                    source_commit=head)
    started: list[int] = []
    results: list[dict[str, Any]] = []
    feature_status: dict[str, str] = {item["id"]: "passed" for item in chosen}
    captured: dict[str, dict[str, Any]] = {}
    blocked = False
    try:
        for phase, feature, step in steps:
            if blocked and phase != "cleanup":
                results.append({"phase": phase, "feature": feature,
                                "command": step["command"], "status": "skipped"})
                if feature:
                    feature_status[feature] = "not_run"
                continue
            before = tree_digest(copy) if phase == "doctor" else None
            candidate = {"profile_id": "local-command", "access_binding_id": "local-process"}
            try:
                if not governor.can_fund(candidate, root_run_id=root_id):
                    raise BudgetRefused("usage step cannot be funded")
                reservation = governor.reserve(
                    candidate, root_run_id=root_id, run_id=root_id, store_path="",
                    anchor_kind="adhoc", anchor_id=f"usage:{phase}:{uuid.uuid4()}",
                    phase="setup", role="verifier", execution_class="command",
                    expected_contribution=f"usage:{phase}")
            except BudgetRefused as error:
                outcome = {"exit_code": None, "problem": f"budget: {error}", "output": ""}
            else:
                def started_hook(pid: int, reservation_id: str = reservation.id) -> None:
                    started.append(pid)
                    governor.process_started(reservation_id, pid)
                try:
                    outcome = run(list(step["command"]), copy, protected=[runtime_root],
                                  timeout_seconds=step["timeout_seconds"],
                                  on_started=started_hook)
                finally:
                    governor.settle(reservation.id)
            output = str(redact_sensitive(outcome.get("output") or ""))
            entry = {"phase": phase, "feature": feature, "command": step["command"],
                     "exit_code": outcome.get("exit_code"), "output_tail": output[-OUTPUT_TAIL:]}
            if outcome.get("problem"):
                entry.update(status="environment", reason=str(outcome["problem"])[:300])
            elif outcome.get("exit_code") != step["expect_exit"]:
                entry.update(status="failed", reason=f"code {outcome.get('exit_code')} au "
                             f"lieu de {step['expect_exit']}")
            elif step["output_contains"] and step["output_contains"] not in output:
                entry.update(status="failed",
                             reason=f"sortie sans « {step['output_contains']} »")
            else:
                entry["status"] = "passed"
            if phase == "doctor" and entry["status"] == "passed" and tree_digest(copy) != before:
                entry.update(status="failed", reason="le doctor a modifié des fichiers : il "
                             "doit rester en lecture")
            results.append(entry)
            if entry["status"] != "passed":
                if feature:
                    feature_status[feature] = entry["status"]
                elif phase in {"prepare", "doctor"}:
                    blocked = True
            if phase == "drive" and feature and entry is _last_step(results, feature, chosen):
                captured[feature] = _check_end_state(copy, chosen, feature, output)
                if feature_status[feature] == "passed" and not captured[feature]["passed"]:
                    feature_status[feature] = "failed"
        # La preuve sort de la copie AVANT le nettoyage.
        _write_json(evidence_dir / "evidence.json",
                    {"run_id": run_id, "head": head, "usage_sha256": read["sha256"],
                     "steps": results, "end_states": captured})
    finally:
        killed = terminate(list(started))
        destroy_readonly_snapshot(copy, snapshots)
    kept = (evidence_dir / "evidence.json").is_file()
    statuses = set(feature_status.values()) | {item["status"] for item in results
                                               if not item["feature"]}
    status = ("environment" if "environment" in statuses else
              "failed" if statuses - {"passed", "skipped"} else "passed")
    if not kept:
        status = "failed"
    record = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "run_id": run_id,
              "head": head, "usage_sha256": read["sha256"], "status": status,
              "features": feature_status, "steps": results, "end_states": captured,
              "evidence_dir": str(evidence_dir), "evidence_kept": kept,
              "terminated_own_processes": killed, "governor_root": root_id}
    _save_record(runtime_root, root, record)
    return record


def _last_step(results: list[dict[str, Any]], feature: str,
               chosen: list[dict[str, Any]]) -> dict[str, Any] | None:
    count = len(next(item for item in chosen if item["id"] == feature)["drive"])
    mine = [entry for entry in results if entry["feature"] == feature]
    return mine[-1] if len(mine) == count else None


def _check_end_state(copy: Path, chosen: list[dict[str, Any]], feature: str,
                     output: str) -> dict[str, Any]:
    """État final observable : sortie et effets de bord (fichiers), copiés comme preuve."""

    end = next(item for item in chosen if item["id"] == feature)["end_state"]
    checks = []
    if end["output_contains"]:
        checks.append({"what": "output", "expected": end["output_contains"],
                       "passed": end["output_contains"] in output})
    for relative, expected in end["files"].items():
        target = (copy / relative)
        content = None
        if target.is_file() and not target.is_symlink() and target.resolve().is_relative_to(
                copy.resolve()):
            content = target.read_bytes()[:FILE_LIMIT].decode("utf-8", "replace")
        checks.append({"what": f"file:{relative}", "expected": expected,
                       "observed": content, "passed": content is not None and expected in content})
    return {"checks": checks, "passed": bool(checks) and all(item["passed"] for item in checks)}


def result_lines(record: dict[str, Any]) -> list[str]:
    head = str(record["head"])[:12]
    lines = [f"Scénario d'usage exécuté sur une copie confinée du commit {head} :"]
    for entry in record["steps"]:
        label = entry["phase"] + (f" {entry['feature']}" if entry["feature"] else "")
        mark = {"passed": "✓", "failed": "✗", "environment": "!", "skipped": "–"}[entry["status"]]
        reason = f" — {entry['reason']}" if entry.get("reason") else ""
        lines.append(f"  {mark} {label} : {' '.join(entry['command'])}{reason}")
    for feature, outcome in record["end_states"].items():
        for check in outcome["checks"]:
            lines.append(f"  {'✓' if check['passed'] else '✗'} état final {feature} : "
                         f"{check['what']} contient « {check['expected']} »")
    if record["terminated_own_processes"]:
        lines.append(f"  Nettoyage : {len(record['terminated_own_processes'])} groupe(s) de "
                     "processus lancés par ce scénario terminés (aucun autre).")
    lines.append(f"  Preuve : {record['evidence_dir']} "
                 + ("(conservée après nettoyage)" if record["evidence_kept"]
                    else "(DISPARUE : exécution en échec)"))
    verdict = {"passed": "réussi : les fonctionnalités pilotées sont VÉRIFIÉES sur ce commit",
               "failed": "en échec : rien n'est déclaré vérifié",
               "environment": "non concluant (environnement) : rien n'est déclaré vérifié"}
    lines.append(f"Résultat : {verdict[record['status']]}.")
    return lines
