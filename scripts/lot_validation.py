#!/usr/bin/env python3
"""Validation opérationnelle du lot Why / Architecture / Prototype, sous budget.

Quatre étapes séparées pour que chaque dépense soit décidée et vérifiable :

    preflight        aucune invocation fournisseur, fige le plan et les réserves
    run CASE         un parcours complet pour un cas admissible
    grade CASE       note la sortie contre l'oracle scellé, sans invocation
    report           récapitule les exécutions du lot

Le plafond du lot est appliqué avant chaque lancement par deux mécanismes déjà
présents : le registre de lot (écart au total observé par le governor) et le
fichier `governor.json` du runtime, qui borne la dépense du run lui-même. Un
compteur constaté après exécution ne suffirait pas.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

CONFIG_PATH = ROOT / "config" / "how-validation-profiles.json"
RUNTIME_ROOT = Path.home() / ".potato-runtime" / "lot-validation"
DEFAULT_RUNTIME_ROOT = RUNTIME_ROOT
SEALED = Path("/private/tmp/potato-pstack-final-8afcab2/prepared-v5")
LOT_LEDGER = "lot-budget.json"
LOT_PLAN = "lot-plan.json"
ACTIVE_LOT = "unblock-why-architecture-prototype"
LOT_BUDGET = 12

MODEL_KINDS = {"agent_readonly", "review", "arena", "swarm", "writer"}

# Cas du protocole scellé, avec la tâche dont la sortie porte le livrable.
CASES = {
    "why-batch-size": {"terminal": "causal-synthesis", "runtime_options": None},
    "architecture-event-delivery": {
        "terminal": "architecture-synthesis", "runtime_options": None,
    },
    "prototype-cache-strategy": {
        "terminal": "decide",
        # Le parcours prototype crée un workspace jetable sous le runtime root
        # et exige une autorisation explicite pour le supprimer. Le contrôle
        # reste en place : l'opérateur l'accorde ici, il n'est pas retiré.
        "runtime_options": {"cleanup_authorized": True},
    },
}


def _config() -> dict:
    return json.loads(CONFIG_PATH.read_text())


def _task_set() -> dict:
    tasks = json.loads((SEALED / "task-set.json").read_text())["tasks"]
    return {item["id"]: item for item in tasks}


def _oracle(case_id: str) -> dict:
    return json.loads((SEALED / "oracles" / f"{case_id}.json").read_text())


def _brief(case: dict) -> str:
    lines = [case["request"], "", "Acceptance criteria:"]
    lines += [f"- {item}" for item in case["acceptance_criteria"]]
    return "\n".join(lines)


def _observation_count() -> int:
    """Invocations fournisseur réellement observées par le governor du lot."""

    database = RUNTIME_ROOT / "governor.db"
    if not database.is_file():
        return 0
    with sqlite3.connect(database) as connection:
        try:
            return connection.execute(
                "SELECT count(*) FROM provider_observations"
            ).fetchone()[0]
        except sqlite3.Error:
            return 0


def _lot_state() -> tuple[int, int, int]:
    """(dépensé dans le lot, budget du lot, total observé) sans rien effacer."""

    observed = _observation_count()
    ledger_path = RUNTIME_ROOT / LOT_LEDGER
    ledger = json.loads(ledger_path.read_text()) if ledger_path.is_file() else {}
    if ledger.get("lot") != ACTIVE_LOT:
        RUNTIME_ROOT.mkdir(parents=True, exist_ok=True)
        ledger = {"lot": ACTIVE_LOT, "baseline": observed, "budget": LOT_BUDGET}
        ledger_path.write_text(json.dumps(ledger, indent=2) + "\n")
    return observed - int(ledger["baseline"]), LOT_BUDGET, observed


def _plan() -> dict:
    path = RUNTIME_ROOT / LOT_PLAN
    if not path.is_file():
        raise SystemExit("plan absent: lancer d'abord `lot_validation.py preflight`")
    return json.loads(path.read_text())


def _runs() -> dict:
    """Exécutions déjà enregistrées, par cas. Aucun résultat n'est écrasé."""

    runs: dict[str, list[dict]] = {}
    for path in sorted(RUNTIME_ROOT.glob("run-*.json")):
        record = json.loads(path.read_text())
        runs.setdefault(record["case"], []).append(record)
    return runs


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _materialize(case_id: str, files: list[str]) -> Path:
    """Dépôt jetable dans le runtime root, copié depuis la fixture scellée."""

    workspace = RUNTIME_ROOT / "fixtures" / case_id
    if workspace.exists():
        shutil.rmtree(workspace)
    workspace.mkdir(parents=True)
    for name in files:
        shutil.copyfile(SEALED / "fixtures" / case_id / name, workspace / name)
    _git(workspace, "init", "-q", "-b", "main")
    _git(workspace, "config", "user.email", "validation@potato.local")
    _git(workspace, "config", "user.name", "Potato Validation")
    _git(workspace, "add", ".")
    _git(workspace, "commit", "-q", "-m", "fixture")
    return workspace


def _compiled(case_id: str, workspace: Path, profiles: dict) -> tuple[dict, list[dict]]:
    """Compile le parcours exact du run, sans rien exécuter."""

    from catalog import Catalog
    from methodology import MethodologyCatalog
    from playbooks import compile as compile_methodology
    from routing import IntelligenceRouter
    from supermode import SuperMode

    brief = _brief(_task_set()[case_id])
    catalog = MethodologyCatalog(ROOT)
    decision = SuperMode(catalog).plan(brief)
    router = IntelligenceRouter(profiles, planner=None)
    plan = router.apply_frozen_authority(
        router.plan(brief, workspace=str(workspace)),
        task_type=decision.task_type,
        needs_write=decision.write_intent,
        methodology=decision.selected_methodology,
    )
    decision = SuperMode(catalog).plan(
        brief, selection_source=decision.selection_source, topology_hint=plan.topology
    )
    entry = catalog.resolve(decision.selected_methodology)
    recipes = [{
        "id": "diff-check", "command": ["git", "diff", "--check"],
        "expect": "success", "required": True,
    }] if entry.execution_role == "writer" else []
    compiled = compile_methodology(
        decision.selected_methodology,
        catalog=Catalog(ROOT),
        methodology_catalog=catalog,
        decision_plan=decision.as_dict(),
        request=brief,
        repository_path=str(workspace),
        base_commit=_git(workspace, "rev-parse", "HEAD"),
        recipes=recipes,
        profile_id=plan.team.writer,
        routing_plan=plan.as_dict(),
        selection_source=decision.selection_source,
        runtime_options=CASES[case_id]["runtime_options"],
    )
    context = {
        "methodology": decision.selected_methodology,
        "topology": plan.topology,
        "reviewer": plan.as_dict()["team"].get("reviewer"),
        "brief": brief,
    }
    return context, list(compiled.program_spec["tasks"])


def _inspect(case_id: str, profiles: dict) -> dict:
    """Admissibilité d'un cas, établie localement avant toute dépense."""

    from multi_agent import requested_output_fields
    from policy import authorize

    definition = _task_set()[case_id]
    workspace = _materialize(case_id, definition["fixture_files"])
    failures: list[str] = []
    context, tasks = _compiled(case_id, workspace, profiles)
    by_id = {task["id"]: task for task in tasks}
    planned = sum(task.get("kind") in MODEL_KINDS for task in tasks)

    if context["methodology"] != definition["expected_methodology"]:
        failures.append(
            f"méthodologie {context['methodology']} au lieu de "
            f"{definition['expected_methodology']}"
        )

    terminal_id = CASES[case_id]["terminal"]
    if terminal_id not in by_id:
        failures.append(f"la tâche terminale {terminal_id} n'est pas compilée")

    # Capacités : chaque tâche modèle doit être exécutable par son profil.
    for task in tasks:
        profile_id = task.get("profile")
        if profile_id is None:
            continue
        if profile_id not in profiles:
            failures.append(f"{task['id']}: profil inconnu {profile_id}")
            continue
        try:
            authorize(profiles[profile_id], set(task.get("required_capabilities", ())))
        except Exception as error:
            failures.append(f"{task['id']}: {error}")

    # Indépendance de la vérification finale, quand le parcours en compile une.
    verifier = by_id.get("final-verification")
    if verifier is not None:
        for dependency in verifier.get("depends_on", ()):
            if by_id[dependency].get("profile") == verifier.get("profile"):
                failures.append(
                    f"la vérification finale relirait sa propre source ({dependency})"
                )
        if verifier.get("kind") not in MODEL_KINDS:
            failures.append("la vérification finale ne serait pas financée")

    # Transmission du contrat accepté jusqu'à la tâche terminale.
    expected = sorted(requested_output_fields(context["brief"]))
    terminal = by_id.get(terminal_id, {})
    multi_agent = terminal.get("multi_agent")
    if isinstance(multi_agent, dict):
        carried = sorted(multi_agent.get("output_contract", {}))
        if carried != expected:
            failures.append(f"la synthèse reçoit {carried} au lieu de {expected}")
    elif not expected:
        failures.append("aucun contrat de livrable détecté dans la demande")

    rubric = _oracle(case_id)["rubric"]
    missing = sorted(set(rubric.get("required_fields", ())) - set(expected))
    if missing:
        failures.append(f"champs exigés par l'oracle hors contrat accepté: {missing}")

    return {
        "case": case_id,
        "methodology": context["methodology"],
        "topology": context["topology"],
        "planned_invocations": planned,
        "tasks": [
            {"id": task["id"], "kind": task.get("kind"), "profile": task.get("profile")}
            for task in tasks
        ],
        "deliverable_contract": expected,
        "oracle_required_fields": list(rubric.get("required_fields", ())),
        "admissible": not failures,
        "failures": failures,
        "workspace": str(workspace),
        "fixture_head": _git(workspace, "rev-parse", "HEAD"),
        "sealed_base_commit": definition["fixture_base_commit"],
    }


def preflight(_: argparse.Namespace) -> int:
    profiles = _config()["profiles"]
    spent, budget, observed = _lot_state()
    rows = [_inspect(case_id, profiles) for case_id in CASES]
    admissible = [row for row in rows if row["admissible"]]
    reserved = sum(row["planned_invocations"] for row in admissible)

    for row in rows:
        print(f"=== {row['case']} ===")
        print(f"  méthodologie   : {row['methodology']} / {row['topology']}")
        for task in row["tasks"]:
            marker = "$" if task["kind"] in MODEL_KINDS else " "
            print(f"   {marker} {task['id']:24s} {str(task['kind']):14s} "
                  f"{task['profile'] or '-'}")
        print(f"  invocations    : {row['planned_invocations']}")
        print(f"  contrat        : {row['deliverable_contract']}")
        print(f"  oracle exige   : {row['oracle_required_fields']}")
        print(f"  fixture        : {row['fixture_head'][:12]} "
              f"(scellée {row['sealed_base_commit'][:12]})")
        if row["admissible"]:
            print("  ADMISSIBLE")
        else:
            print("  INADMISSIBLE")
            for item in row["failures"]:
                print(f"    - {item}")
        print()

    print(f"lot            : {ACTIVE_LOT}")
    print(f"budget         : {spent}/{budget} dépensées (total observé {observed})")
    print(f"réserve        : {reserved} pour {len(admissible)} cas admissible(s), "
          f"{budget - spent - reserved} hors réserve")
    plan = {
        "lot": ACTIVE_LOT,
        "budget": budget,
        "reserved": reserved,
        "cases": {row["case"]: row for row in rows},
    }
    RUNTIME_ROOT.mkdir(parents=True, exist_ok=True)
    (RUNTIME_ROOT / LOT_PLAN).write_text(
        json.dumps(plan, ensure_ascii=False, indent=2) + "\n"
    )
    if reserved > budget - spent:
        print("PREFLIGHT BLOQUÉ — enveloppe insuffisante pour les cas admissibles")
        return 1
    print("PREFLIGHT OK" if admissible else "PREFLIGHT BLOQUÉ — aucun cas admissible")
    return 0 if admissible else 1


def _apply_run_ceiling(planned: int) -> None:
    """Plafonne le run lui-même par le mécanisme du governor, avant lancement."""

    RUNTIME_ROOT.mkdir(parents=True, exist_ok=True)
    (RUNTIME_ROOT / "governor.json").write_text(
        json.dumps(
            {
                "run": {"invocations": planned, "concurrency": 4, "retries": 0},
                "adhoc": {"invocations": 0},
                "planning": {"invocations": 0},
            },
            indent=2,
        )
        + "\n"
    )


def _budget_guard(case_id: str, planned: int) -> int:
    """Réserve d'abord les parcours admissibles ; une relance n'y touche pas."""

    plan = _plan()
    spent, budget, observed = _lot_state()
    executed = _runs()
    reserved_elsewhere = sum(
        row["planned_invocations"]
        for name, row in plan["cases"].items()
        if name != case_id and row["admissible"] and not executed.get(name)
    )
    available = budget - spent - reserved_elsewhere
    if planned > available:
        raise SystemExit(
            f"budget épuisé: lot {ACTIVE_LOT} {spent}/{budget} dépensées, "
            f"{reserved_elsewhere} réservées pour d'autres cas, {planned} "
            f"demandées, {available} disponibles (total observé {observed})"
        )
    return available


def run(arguments: argparse.Namespace) -> int:
    import potato
    from models import RunState
    from routing import IntelligenceRouter
    from store import SQLiteStore

    case_id = arguments.case
    profiles = _config()["profiles"]
    row = _plan()["cases"][case_id]
    if not row["admissible"]:
        raise SystemExit(f"{case_id} est inadmissible: {row['failures']}")
    attempts = len(_runs().get(case_id, ()))
    if attempts >= 2:
        raise SystemExit(f"{case_id}: une seule relance autorisée par cas")

    planned = row["planned_invocations"]
    available = _budget_guard(case_id, planned)
    print(f"budget: {available} disponible(s) pour ce cas, {planned} planifiée(s)")
    _apply_run_ceiling(planned)

    definition = _task_set()[case_id]
    workspace = _materialize(case_id, definition["fixture_files"])
    base = _git(workspace, "rev-parse", "HEAD")
    print(f"fixture: {workspace} base={base[:12]}")

    original_profiles = potato.CONFIG["profiles"]
    original_active = potato._active_profiles
    potato.CONFIG["profiles"] = profiles
    potato._active_profiles = lambda: profiles
    try:
        status = potato.run_natural_request(
            _brief(definition),
            workspace=workspace,
            runtime_root=RUNTIME_ROOT,
            router_engine=IntelligenceRouter(profiles, planner=None),
            runtime_options=CASES[case_id]["runtime_options"],
        )
    finally:
        potato.CONFIG["profiles"] = original_profiles
        potato._active_profiles = original_active

    spent, budget, observed = _lot_state()
    state = status.run.state.value
    print(f"\nrun state: {state}")
    print(f"lot {ACTIVE_LOT}: {spent}/{budget} dépensées (total observé {observed})")
    task_states = {}
    with SQLiteStore(RUNTIME_ROOT / "runtime.db") as store:
        for task in store.list_tasks(status.run.id):
            task_states[task.step] = task.state.value
            print(f"  {task.step:24s} {task.kind:16s} {task.state.value}")
    record = {
        "case": case_id,
        "run_id": status.run.id,
        "attempt": attempts + 1,
        "commit": _git(ROOT, "rev-parse", "HEAD"),
        "state": state,
        "fixture_head": base,
        "planned_invocations": planned,
        "lot_spent_after": spent,
        "task_states": task_states,
    }
    (RUNTIME_ROOT / f"run-{case_id}-{status.run.id[:8]}.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=2) + "\n"
    )
    return 0 if status.run.state is RunState.FINISHED else 1


def _cli_record(case_id: str, prefix: str) -> dict | None:
    """Lit un run exécuté hors harness directement dans le store du runtime."""

    from store import SQLiteStore

    database = RUNTIME_ROOT / "runtime.db"
    if not database.is_file():
        return None
    candidates = [
        path.name for path in (RUNTIME_ROOT / "reports").glob(f"{prefix}*")
    ]
    if len(candidates) != 1:
        return None
    run_id = candidates[0]
    with SQLiteStore(database, initialize=False) as store:
        run = store.get_run(run_id)
        states = {task.step: task.state.value for task in store.list_tasks(run_id)}
    return {
        "case": case_id,
        "run_id": run_id,
        "attempt": 1,
        "commit": _git(ROOT, "rev-parse", "HEAD"),
        "state": run.state.value,
        "fixture_head": run.spec.get("base_commit"),
        "planned_invocations": None,
        "task_states": states,
        "source": "potato.py natural request",
    }


def _terminal_output(run_id: str, terminal: str) -> str | None:
    """Sortie de la tâche qui porte le livrable, telle qu'elle a été persistée."""

    directory = RUNTIME_ROOT / "reports" / run_id / terminal
    if not directory.is_dir():
        return None
    reports = sorted(directory.glob("*.json"), key=lambda item: item.stat().st_mtime)
    if not reports:
        return None
    payload = json.loads(reports[-1].read_text())
    if isinstance(payload.get("result"), dict):
        return json.dumps(payload["result"], ensure_ascii=False)
    outputs = payload.get("outputs")
    if isinstance(outputs, dict) and outputs:
        return next(iter(outputs.values()))
    return None


def grade(arguments: argparse.Namespace) -> int:
    """Applique l'oracle scellé, inchangé, sans aucune invocation."""

    from benchmark import BenchmarkCase, SystemOutput, _grade_rubric

    case_id = arguments.case
    records = _runs().get(case_id, [])
    record = None
    if arguments.run_id is not None:
        record = next(
            (item for item in records
             if item["run_id"].startswith(arguments.run_id)), None
        )
        if record is None:
            # Run lancé par l'entrée naturelle de potato.py : son état interne
            # est lu dans le store du runtime, jamais déclaré par le harness.
            record = _cli_record(case_id, arguments.run_id)
    elif records:
        record = records[-1]
    if record is None:
        raise SystemExit(f"{case_id}: aucune exécution enregistrée")
    oracle = _oracle(case_id)
    definition = _task_set()[case_id]
    answer = _terminal_output(record["run_id"], CASES[case_id]["terminal"])
    raw = answer
    if raw is not None:
        stripped = raw.strip()
        if stripped.startswith("```"):
            stripped = stripped.split("\n", 1)[-1].rsplit("```", 1)[0]
        start, end = stripped.find("{"), stripped.rfind("}")
        raw = stripped[start:end + 1] if start >= 0 and end > start else stripped
    case = BenchmarkCase(
        id=case_id,
        category=definition["task_type"],
        repository_fixture=case_id,
        base_commit=oracle["base_commit"],
        request=definition["request"],
        acceptance_criteria=tuple(definition["acceptance_criteria"]),
        verification_commands=(),
        forbidden_changes=(),
        timeout=definition["timeout_seconds"],
        repetitions=definition["repetitions"],
        files={},
        rubric=oracle["rubric"],
    )
    verdict = _grade_rubric(
        case,
        SystemOutput(status="completed" if raw else "failed", final_output=raw),
    )
    result = {
        "case": case_id,
        "run_id": record["run_id"],
        "commit": record["commit"],
        "internal_state": record["state"],
        "oracle_verified_success": verdict.verified_success,
        "verification_results": list(verdict.verification_results),
        "answer_sha256": verdict.artifact_hash,
        "error_category": verdict.error_category,
    }
    (RUNTIME_ROOT / f"oracle-{case_id}-{record['run_id'][:8]}.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if verdict.verified_success else 1


def report(_: argparse.Namespace) -> int:
    observed = _observation_count()
    if RUNTIME_ROOT == DEFAULT_RUNTIME_ROOT:
        spent, budget, observed = _lot_state()
        print(f"lot {ACTIVE_LOT}: {spent}/{budget} dépensées "
              f"(total observé {observed})\n")
    else:
        print(f"runtime {RUNTIME_ROOT}: {observed} invocation(s) observée(s)\n")
    records = _runs()
    for path in sorted(RUNTIME_ROOT.glob("oracle-*.json")):
        result = json.loads(path.read_text())
        known = {item["run_id"] for item in records.get(result["case"], ())}
        if result["run_id"] not in known:
            records.setdefault(result["case"], []).append({
                "case": result["case"], "run_id": result["run_id"], "attempt": 1,
                "commit": result["commit"], "state": result["internal_state"],
            })
    print(f"{'cas':32s} {'exéc':10s} {'interne':10s} {'oracle':8s} run")
    for case_id in CASES:
        for record in records.get(case_id, []):
            oracle_path = (
                RUNTIME_ROOT / f"oracle-{case_id}-{record['run_id'][:8]}.json"
            )
            oracle = (
                json.loads(oracle_path.read_text()) if oracle_path.is_file() else {}
            )
            verdict = oracle.get("oracle_verified_success")
            print(f"{case_id:32s} #{record['attempt']:<9d} {record['state']:10s} "
                  f"{('-' if verdict is None else 'PASS' if verdict else 'FAIL'):8s} "
                  f"{record['run_id'][:8]} @{record['commit'][:8]}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="lot_validation")
    sub = parser.add_subparsers(dest="step", required=True)
    sub.add_parser("preflight").set_defaults(handler=preflight)
    run_parser = sub.add_parser("run")
    run_parser.add_argument("case", choices=sorted(CASES))
    run_parser.set_defaults(handler=run)
    grade_parser = sub.add_parser("grade")
    grade_parser.add_argument("case", choices=sorted(CASES))
    grade_parser.add_argument("--run-id")
    grade_parser.add_argument("--runtime-root")
    grade_parser.set_defaults(handler=grade)
    report_parser = sub.add_parser("report")
    report_parser.add_argument("--runtime-root")
    report_parser.set_defaults(handler=report)
    arguments = parser.parse_args()
    if getattr(arguments, "runtime_root", None):
        global RUNTIME_ROOT
        RUNTIME_ROOT = Path(arguments.runtime_root).expanduser().resolve()
    return arguments.handler(arguments)


if __name__ == "__main__":
    raise SystemExit(main())
