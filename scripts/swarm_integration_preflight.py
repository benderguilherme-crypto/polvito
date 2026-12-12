#!/usr/bin/env python3
"""Préflight d'intégration : la fixture réelle, rejouée sans fournisseur.

Le seul élément remplacé est le binaire du fournisseur. Tout le reste est le vrai
chemin : classification naturelle, décomposition, MissionPlan figé, compilation
de la méthodologie, governor, admission, synthèse, vérification, reprise.

Exigences vérifiées avant tout appel réel :
routing = why, swarm_needed, spécialistes compilés à la place du fan-out natif,
sélection par Model Intelligence, synthèse et review conservées, budget ≤ 10.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock
from uuid import uuid4

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import potato  # noqa: E402
import runner  # noqa: E402
from mission import MissionBudget, compile_mission  # noqa: E402
from mission_runner import MissionRunner  # noqa: E402
from performance import PerformanceSnapshot  # noqa: E402
from store import SQLiteStore  # noqa: E402

FIXTURE = Path("/tmp/swarm-validation-ws")
OBJECTIVE = (
    "pourquoi certains jobs sont-ils notifiés deux fois alors que la base de "
    "données, les verrous de concurrence et l'api externe semblent corrects ?"
)

SPECIALIST_ANSWERS = {
    "concurrency": {
        "facts": ["claim() ferme sa connexion sans commit, donc l'UPDATE est annulé",
                  "CLAIM_LOCK et _SEEN ne coordonnent qu'un seul processus"],
        "hypotheses": ["un second processus peut réclamer le même job"],
        "historical_reasons": [], "plausible_reasons": [],
        "unknowns": ["combien de processus tournent réellement"],
        "evidence": ["queue_store.py:22", "worker.py:8"],
        "ruled_out": ["le rejeu de la notification duplique l'appel"],
        "remaining_gap": "aucune reproduction sous charge réelle",
    },
    "external_api": {
        # Contradiction volontaire : ce que le spécialiste concurrency a écarté.
        "facts": ["le rejeu de la notification duplique l'appel",
                  "notify() rejoue jusqu'à trois fois avec la même clé d'idempotence"],
        "hypotheses": [], "historical_reasons": [], "plausible_reasons": [],
        "unknowns": ["la fenêtre de déduplication côté service externe"],
        "evidence": ["notifier.py:17"],
        "remaining_gap": "le contrat d'idempotence n'est pas documenté",
    },
}


def _profile(profile_id, family):
    return {
        "id": profile_id, "adapter": f"adapter-{family}", "model": f"model-{family}",
        "family": family, "auth_ref": f"auth-{profile_id}",
        "options": {
            "available": True,
            "quota": {"max_concurrency": 4, "account_max_concurrency": 4,
                      "max_retries": 0, "backoff_seconds": 0},
            "qualifications": {key: 0.5 for key in (
                "general", "investigation", "review", "judge", "synthesis",
                "architecture", "planning", "bug_fix",
            )},
        },
        "capabilities": {
            "read_workspace": "validated", "structured_output": "validated",
            "review": "validated", "judge": "validated",
            "write_isolated_workspace": "rejected", "execute_commands": "rejected",
            "write_code": "rejected",
        },
    }


INVENTORY = {
    "profile-north": _profile("profile-north", "family-north"),
    "profile-south": _profile("profile-south", "family-south"),
    "profile-east": _profile("profile-east", "family-east"),
}


def _measurement(profile_id, key, ok, task_fail):
    samples = ok + task_fail
    return {
        "profile_id": profile_id, "provider_id": f"provider-{profile_id}",
        "dimension": "role", "key": key, "sample_count": samples,
        "success_count": ok, "task_failure_count": task_fail,
        "infra_failure_count": 0, "success_rate": round(ok / samples, 6),
        "mean_duration_seconds": 1.0, "status": "measured",
        "provenance": {"record_count": samples, "digest": "0" * 64},
    }


def _snapshot():
    """Mesures fictives : chaque rôle a un gagnant admissible différent."""
    return PerformanceSnapshot({"min_samples": 3, "qualifications": [
        _measurement("profile-north", "concurrency", 38, 2),
        _measurement("profile-south", "concurrency", 18, 22),
        _measurement("profile-east", "concurrency", 17, 23),
        _measurement("profile-south", "external_api", 37, 3),
        _measurement("profile-north", "external_api", 16, 24),
        _measurement("profile-east", "external_api", 17, 23),
        _measurement("profile-east", "review", 37, 3),
        _measurement("profile-north", "review", 16, 24),
        _measurement("profile-south", "review", 17, 23),
    ]})


def _canned_output(prompt: str) -> str:
    plain = prompt.replace("\\", "")
    if '"role": "final_verifier"' in plain:
        return json.dumps({"verdict": "passed", "findings": [],
                           "evidence": ["queue_store.py"]})
    if '"role": "causal_synthesizer"' in plain:
        return json.dumps({
            "established_facts": ["claim() ne valide jamais sa transaction"],
            "hypotheses": ["un second processus réclame le même job"],
            "proven_historical_reasons": [], "plausible_reasons": [],
            "unknowns": ["la fenêtre de déduplication externe"],
            "evidence": ["queue_store.py:22"],
            "conclusion": "l'absence de commit dans claim() laisse le job pending",
            "sources_consulted": ["code : queue_store.py", "historique Git : non consulté"],
        })
    for specialist_id, payload in SPECIALIST_ANSWERS.items():
        if f'"specialist_id": "{specialist_id}"' in plain:
            return json.dumps(payload)
    return json.dumps({"facts": [], "hypotheses": [], "historical_reasons": [],
                       "plausible_reasons": [], "unknowns": [], "evidence": []})


def _fake_command(invocation, execution_context):
    temporary = Path(execution_context.log_dir) / "tmp"
    temporary.mkdir(parents=True, exist_ok=True)
    output = _canned_output(invocation.prompt)
    script = f"import sys\nsys.stdout.write({output!r})"
    environment = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(Path.home()), "TMPDIR": str(temporary),
    }
    return [sys.executable, "-c", script], environment, False


def _fixture(root: Path) -> tuple[Path, str]:
    """Copie scellée de la fixture réelle, sans la modifier."""
    workspace = root / "fixture"
    subprocess.run(["git", "clone", "-q", str(FIXTURE), str(workspace)], check=True)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=workspace, check=True,
                          capture_output=True, text=True).stdout.strip()
    return workspace, head


def main() -> int:
    if not (FIXTURE / ".git").is_dir():
        print(f"PREFLIGHT BLOQUÉ — fixture absente : {FIXTURE}")
        return 1
    failures: list[str] = []
    lines: list[str] = []
    potato._PROFILE_OVERRIDE = dict(INVENTORY)

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        runtime_root = root / "runtime"
        runtime_root.mkdir()
        (runtime_root / "governor.json").write_text(json.dumps({
            "run": {"invocations": 6, "concurrency": 4, "retries": 0},
            "adhoc": {"invocations": 1}, "planning": {"invocations": 1},
        }))
        workspace, head = _fixture(root)

        with mock.patch.object(runner, "_build_command", _fake_command), \
             mock.patch.object(runner, "_cli_version", return_value="preflight"), \
             mock.patch.object(potato, "_active_registry", return_value=None), \
             mock.patch.object(potato, "_performance_snapshot", _snapshot):

            from methodology import MethodologyCatalog
            from supermode import SuperMode

            decision = SuperMode(MethodologyCatalog(ROOT)).plan(OBJECTIVE)
            lines.append(f"routing            : {decision.selected_methodology} "
                         f"(task_type={decision.task_type})")
            if decision.selected_methodology != "why":
                failures.append(
                    f"routing {decision.selected_methodology}, attendu why"
                )

            swarm_decision, units, _ = potato._decompose(OBJECTIVE, str(workspace), False)
            lines.append(f"décomposition      : {swarm_decision.as_dict()['swarm']}")
            lines.append(f"raison             : {swarm_decision.reason}")
            planned = [unit["id"] for unit in units]
            lines.append(f"spécialistes prévus: {planned}")
            if not swarm_decision.needed:
                failures.append("swarm_needed attendu, obtenu swarm_not_needed")
            if len(planned) < 2:
                failures.append(f"{len(planned)} spécialiste(s), au moins 2 attendus")

            plan = compile_mission(
                mission_id=str(uuid4()), objective=OBJECTIVE,
                workspace=str(workspace), base_commit=head,
                task_type=decision.task_type,
                methodology=decision.selected_methodology, write_intent=False,
                permissions=["read_workspace"],
                budget=MissionBudget(total_invocations=10, verification_reserve=1),
                specialist_units=units, swarm_decision=swarm_decision.as_dict(),
            )
            lines.append(f"plan figé          : {plan.digest}")

            with SQLiteStore(runtime_root / "runtime.db") as store:
                runner_ = MissionRunner(
                    store,
                    stage_runner=potato._mission_stage_runner(
                        runtime_root, str(workspace), None
                    ),
                    stage_resumer=potato._mission_stage_resumer(runtime_root),
                )
                outcome = runner_.start(plan)
                status = runner_.status(plan.id)

        lines.append(f"issue              : {outcome.status} "
                     f"cause={outcome.cause or '-'}")
        lines.append(f"invocations        : {outcome.invocations}")
        if outcome.invocations > 10:
            failures.append(f"budget dépassé : {outcome.invocations} invocations")

        executed, provenance = _executed_tasks(runtime_root, outcome)
        lines.append(f"tâches exécutées   : {executed}")
        lines.append(f"provenance         : {provenance}")
        specialists = [item for item in executed if item.startswith("specialist-")]
        generic = [item for item in executed
                   if item.startswith("investigate-") or item.startswith("explore-")]
        if len(specialists) < 2:
            failures.append(f"{len(specialists)} tâche(s) spécialiste compilée(s)")
        if generic:
            failures.append(f"fan-out générique encore présent : {generic}")
        if "causal-synthesis" not in executed:
            failures.append("la synthèse de la méthodologie a disparu")
        if "final-verification" not in executed:
            failures.append("la vérification de la méthodologie a disparu")
        if provenance and not provenance.get("swarm_executed"):
            failures.append("swarm_executed faux alors que des spécialistes ont tourné")

        bindings = _bindings(runtime_root)
        lines.append("sélection par rôle :")
        for role, profile_id, family in bindings:
            lines.append(f"   - {role:22s} → {profile_id} ({family})")
        specialist_profiles = {
            profile_id for role, profile_id, _ in bindings
            if role.startswith("specialist-")
        }
        if len(specialist_profiles) < 2:
            failures.append("un seul profil pour tous les spécialistes")

        report = _mechanical_report(runtime_root)
        if report is None:
            failures.append("aucun rapport mécanique attaché à la synthèse")
        else:
            lines.append(f"établis            : "
                         f"{[item['finding'][:48] for item in report['established']]}")
            lines.append(f"contradictions     : {len(report['contradictions'])}")
            lines.append(f"apports uniques    : "
                         f"{[item['specialist_id'] for item in report['unique_contributions']]}")
            lines.append(f"couverture         : {report['coverage']}")
            if report["coverage"]["completed"] < 2:
                failures.append("moins de deux spécialistes ont produit une sortie")
            if not report["contradictions"]:
                failures.append("la contradiction déclarée est masquée")

        with SQLiteStore(runtime_root / "runtime.db") as store:
            resumed = MissionRunner(
                store,
                stage_runner=potato._mission_stage_runner(
                    runtime_root, str(workspace), None
                ),
                stage_resumer=potato._mission_stage_resumer(runtime_root),
            ).resume(plan.id)
        after = _reservations(runtime_root)
        lines.append(f"reprise            : {resumed.status} "
                     f"(invocations {after}, avant {outcome.invocations})")
        if after != outcome.invocations:
            failures.append("la reprise a relancé des tâches déjà autoritatives")
        if resumed.status != outcome.status:
            failures.append("la reprise change l'issue de la mission")

    print("\n".join(lines))
    if failures:
        print("PREFLIGHT BLOQUÉ")
        for item in failures:
            print(f"  - {item}")
        return 1
    print("PREFLIGHT OK — aucune invocation fournisseur")
    return 0


def _executed_tasks(runtime_root: Path, outcome) -> tuple[list[str], dict]:
    run_ids = [item.run_id for item in outcome.stages if item.run_id]
    if not run_ids:
        return [], {}
    connection = sqlite3.connect(f"file:{runtime_root / 'runtime.db'}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        rows = connection.execute(
            "SELECT step, metadata_json FROM tasks WHERE run_id IN "
            f"({','.join('?' * len(run_ids))}) ORDER BY number", run_ids,
        ).fetchall()
        spec = connection.execute(
            "SELECT spec_json FROM runs WHERE id = ?", (run_ids[0],)
        ).fetchone()
    finally:
        connection.close()
    topology = json.loads(spec["spec_json"]).get("multi_agent_topology") or {}
    return [str(row["step"]) for row in rows], {
        key: topology[key] for key in (
            "swarm_planned", "swarm_executed", "specialists_planned",
            "specialists_executed", "fallback_generic_fanout",
        ) if key in topology
    }


def _bindings(runtime_root: Path) -> list[tuple[str, str, str]]:
    connection = sqlite3.connect(f"file:{runtime_root / 'runtime.db'}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        rows = connection.execute(
            "SELECT t.step AS step, a.metadata_json AS metadata FROM artifacts a"
            " JOIN tasks t ON t.id = a.task_id ORDER BY t.number"
        ).fetchall()
    finally:
        connection.close()
    bindings = []
    for row in rows:
        metadata = json.loads(row["metadata"] or "{}")
        if metadata.get("profile_id"):
            bindings.append((str(row["step"]), metadata["profile_id"],
                             str(metadata.get("family"))))
    return bindings


def _mechanical_report(runtime_root: Path) -> dict | None:
    for path in sorted((runtime_root / "reports").rglob("*.json")):
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and isinstance(data.get("specialist_report"), dict):
            return data["specialist_report"]
    return None


def _reservations(runtime_root: Path) -> int:
    database = runtime_root / "governor.db"
    if not database.exists():
        return 0
    connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    try:
        return int(connection.execute("SELECT COUNT(*) FROM reservations").fetchone()[0])
    finally:
        connection.close()


if __name__ == "__main__":
    raise SystemExit(main())
