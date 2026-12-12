#!/usr/bin/env python3
"""Préflight du Control Center V1 : les quatre écrans face à l'état persisté.

Zéro fournisseur. Une racine de runtime réelle est peuplée de runs couvrant
RUNNING, DONE, NEEDS_APPROVAL, BLOCKED, CANCELLED, SWARM exécuté, MEMORY STALE
et PROVIDER UNAVAILABLE, puis chaque écran est rendu et servi en HTTP local.

Les actions sont exercées sur les chemins de contrôle réels : `cancel` de bout
en bout, `approve` et `resume` avec les deux passerelles de run doublées — ce
sont elles, et elles seules, qui appelleraient un fournisseur.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import control  # noqa: E402
import control_html  # noqa: E402
import control_server  # noqa: E402
import control_views  # noqa: E402
import potato  # noqa: E402
from memory import MemoryEntry, MemoryScope, WorkspaceProbe  # noqa: E402
from memory_store import MemoryStore  # noqa: E402
from mission import MissionBudget, compile_mission  # noqa: E402
from mission_runner import MissionRunner, StageExecution  # noqa: E402
from store import SQLiteStore  # noqa: E402

WORKSPACE = str(ROOT)
FAILURES: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    print(f"  {'OK  ' if condition else 'FAIL'}  {name}" + (f" — {detail}" if detail else ""))
    if not condition:
        FAILURES.append(name)


def conclusion(execution="finished", result="verified",
               why=("all_required_business_verifications_passed",),
               *, delivery_applicable=True, delivery_status="READY"):
    status = "READY" if result == "verified" and delivery_status == "READY" else "NOT_READY"
    return {"status": status, "execution": execution,
            "result": {"status": result, "why": list(why)},
            "delivery": {"applicable": delivery_applicable,
                         "status": delivery_status if delivery_applicable else status,
                         "why": []}}


ANALYTIC = conclusion(result="not_verified", why=("no_required_business_verification",),
                      delivery_applicable=False)
VERIFIED = conclusion()
UNDELIVERED = conclusion(delivery_status="NOT_READY")
FAILED = conclusion(execution="blocked", result="not_verified",
                    why=("required_verification_failed_or_inapplicable",),
                    delivery_status="BLOCKED")
PROFILES = ({"role": "implement", "execution_role": "writer",
             "profile_id": "codex-default", "model": "gpt-5.6-sol",
             "family": "openai", "provider": "codex"},)


def plan_for(objective, *, task_type="bug_fix", methodology="bug-fix",
             write_intent=True, units=()):
    return compile_mission(
        mission_id=str(uuid4()), objective=objective, workspace=WORKSPACE,
        base_commit="0" * 40, task_type=task_type, methodology=methodology,
        write_intent=write_intent,
        permissions=["read_workspace"] + (["write_isolated_workspace"] if write_intent else []),
        budget=MissionBudget(total_invocations=10, verification_reserve=1),
        approval_required=False, specialist_units=units,
    )


def script(outcomes, run_ids=None):
    def run(plan, stage, context):
        run_id = (run_ids or {}).get(stage.id) or f"run-{stage.id}-{plan.id[:8]}"
        return StageExecution(run_id, outcomes[stage.id], invocations=2,
                              profiles=PROFILES)
    return run


def seed_swarm_run(root: Path, run_id: str, units) -> None:
    """Un run réel dont les événements prouvent que les spécialistes ont produit."""
    with SQLiteStore(root / "runtime.db") as store:
        store.create_run({"workflow": "swarm.v1"}, {"profile_id": "codex-default"},
                         run_id=run_id)
        # `create_run` compose déjà la séquence de tâches : on réutilise la
        # tâche d'implémentation plutôt que d'en insérer une seconde.
        task = next(item for item in store.list_tasks(run_id)
                    if item.step.value == "implement")
        store.append_event(run_id, "task.started", {"kind": "swarm"}, task_id=task.id)
        store.append_event(
            run_id, "task.completed",
            {"output": json.dumps({unit: f"finding for {unit}" for unit in units})},
            task_id=task.id,
        )


def seed_memory(root: Path) -> None:
    probe = WorkspaceProbe(WORKSPACE)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=WORKSPACE,
                          capture_output=True, text=True).stdout.strip()
    scope = MemoryScope(probe.repo_id(), WORKSPACE)

    def entry(kind, statement, path, commit):
        return MemoryEntry(kind=kind, statement=statement, scope=scope,
                           evidence_refs=("artifact-1",), source_run_id="run-1",
                           source_commit=commit, tags={"paths": [path]},
                           invalidation_conditions=({"type": "path_absent",
                                                     "path": path},))

    store = MemoryStore(root / "memory.db")
    try:
        store.promote([
            entry("verified_finding", "the governor is the only invocation ledger",
                  "governor.py", head),
            entry("architectural_constraint", "a view never decides an outcome",
                  "views.py", "f" * 40),
            entry("known_regression", "the notifier retried twice",
                  "tests/gone.py", head),
        ])
    finally:
        store.close()


def build_corpus(root: Path) -> dict[str, str]:
    """Une racine de runtime peuplée des huit situations à vérifier."""
    missions: dict[str, str] = {}

    done = plan_for("corrige le cache de jetons expiré")
    with SQLiteStore(root / "runtime.db") as store:
        MissionRunner(store, stage_runner=script(
            {"understand": ANALYTIC, "main": VERIFIED})).start(done)
    missions["DONE"] = done.id

    approval = plan_for("corrige la double notification des jobs")
    with SQLiteStore(root / "runtime.db") as store:
        MissionRunner(store, stage_runner=script(
            {"understand": ANALYTIC, "main": UNDELIVERED})).start(approval)
    missions["NEEDS_APPROVAL"] = approval.id

    blocked = plan_for("corrige la file de retry")
    with SQLiteStore(root / "runtime.db") as store:
        MissionRunner(store, stage_runner=script(
            {"understand": ANALYTIC, "main": FAILED, "repair": FAILED})).start(blocked)
    missions["BLOCKED"] = blocked.id

    running = plan_for("explique la stratégie d'invalidation")
    with SQLiteStore(root / "runtime.db") as store:
        store.create_mission(running.id, running.objective, running.as_dict(),
                             running.digest, [s.id for s in running.stages])
        store.set_mission_state(running.id, "running")
    missions["RUNNING"] = running.id

    cancelled = plan_for("refactor le planificateur")
    with SQLiteStore(root / "runtime.db") as store:
        store.create_mission(cancelled.id, cancelled.objective, cancelled.as_dict(),
                             cancelled.digest, [s.id for s in cancelled.stages])
        store.set_mission_state(cancelled.id, "running")
    missions["CANCELLED"] = cancelled.id

    units = ({"id": "concurrency", "objective": "inspect the queue fan-out",
              "required_capabilities": ["read_workspace"], "wave": 1},
             {"id": "external_api", "objective": "inspect the webhook retries",
              "required_capabilities": ["read_workspace"], "wave": 1})
    swarm = plan_for("pourquoi certains jobs sont-ils notifiés deux fois",
                     task_type="investigation", methodology="figure-it-out",
                     write_intent=False, units=units)
    run_id = f"run-swarm-{swarm.id[:8]}"
    seed_swarm_run(root, run_id, [unit["id"] for unit in units])
    with SQLiteStore(root / "runtime.db") as store:
        MissionRunner(store, stage_runner=script(
            {"explore": ANALYTIC}, {"explore": run_id})).start(swarm)
    missions["SWARM"] = swarm.id

    seed_memory(root)
    return missions


def double_run_bridges() -> None:
    """Seules les deux passerelles de run sont doublées : elles seules dépensent."""
    potato._mission_stage_runner = lambda runtime_root, workspace, recipes: (
        lambda plan, stage, context: StageExecution(
            f"run-{stage.id}-resumed", VERIFIED, invocations=1, profiles=PROFILES))
    potato._mission_stage_resumer = lambda runtime_root: (
        lambda plan, stage, run_id: StageExecution(
            run_id, VERIFIED, invocations=1, profiles=PROFILES))
    potato._stage_report = lambda runtime_root, run_id: (VERIFIED, (), 1, PROFILES)
    potato._stage_findings = lambda runtime_root, run_id: {}


def main() -> int:
    directory = tempfile.TemporaryDirectory()
    root = Path(directory.name)
    missions = build_corpus(root)
    reader = control.ControlReader(root, WORKSPACE)

    print("\n1. DASHBOARD")
    dashboard = control_views.build_dashboard(reader)
    kpis = dashboard["kpis"]
    check("window is stated", dashboard["window"]["missions"] == 6,
          f'{dashboard["window"]["missions"]} missions — {dashboard["window"]["label"]}')
    check("active missions counted", kpis["active_missions"] == 2)
    check("needs approval counted", kpis["needs_approval"] == 1)
    check("blocked counted", kpis["blocked"] == 1)
    check("verified success honest",
          kpis["verified_success"]["denominator"] == 3,
          f'{kpis["verified_success"]["numerator"]}/{kpis["verified_success"]["denominator"]}')
    check("cost never invented", kpis["cost"]["note"] == control.NOT_REPORTED)
    check("attention lists approval and blocked",
          {row["kind"] for row in dashboard["attention"]} >= {"approval", "blocked"})
    signals = dashboard["intelligence"]["signals"]
    check("at most three learning signals", len(signals) <= 3,
          "; ".join(item["detail"][:48] for item in signals))
    memory_snapshot = dashboard["intelligence"]["memory"]
    check("memory snapshot separates validities",
          (memory_snapshot["active"], memory_snapshot["stale"],
           memory_snapshot["invalidated"]) == (1, 1, 1),
          f'active={memory_snapshot["active"]} stale={memory_snapshot["stale"]} '
          f'invalidated={memory_snapshot["invalidated"]}')
    page = control_html.dashboard(dashboard)
    check("dashboard renders without a secret",
          all(item not in page for item in ("auth_ref", "codex-potato-home")))

    print("\n2. MISSIONS")
    for name in ("all", "running", "needs_approval", "blocked", "done"):
        screen = control_views.build_missions(reader, name)
        check(f"filter {name}", isinstance(screen["missions"], list),
              f'{len(screen["missions"])} row(s)')

    print("\n3. MISSION DETAIL")
    for state, mission_id in missions.items():
        if state == "CANCELLED":
            continue
        view = control_views.build_mission(reader, mission_id)
        rendered = control_html.mission(view)
        check(f"{state}: timeline follows the frozen plan",
              bool(view["timeline"]),
              " → ".join(f'{row["stage_id"]}:{row["state"]}' for row in view["timeline"]))
        check(f"{state}: models joined to a reason",
              all(row["reason"] for row in view["models_used"]) if view["models_used"]
              else True)
        check(f"{state}: page carries no secret",
              all(item not in rendered for item in ("auth_ref", "codex-potato-home")))
        if state == "SWARM":
            check("SWARM: executed specialists are shown",
                  view["swarm"] is not None and len(view["swarm"]) == 2,
                  json.dumps(view["swarm"], default=str)[:120] if view["swarm"] else "none")
            check("SWARM: the table is rendered", "<th>Specialist</th>" in rendered)
        if state == "NEEDS_APPROVAL":
            check("NEEDS_APPROVAL: the four questions are rendered",
                  all(label in rendered for label in
                      ("Ready", "Approval required", "Why", "Effect", "Resume")))
        if state == "BLOCKED":
            check("BLOCKED: the recorded cause is named",
                  view["status"]["blocked"]["reason"] == "verification_failed")

    print("\n4. MODELS")
    models = control_views.build_models(reader)
    check("catalog lists profiles", bool(models["catalog"]["profiles"]),
          ", ".join(item["profile_id"] for item in models["catalog"]["profiles"]))
    check("calibration gap is visible",
          isinstance(models["summary"]["roles_needing_calibration"], list),
          f'{len(models["summary"]["roles_needing_calibration"])} role(s)')
    models_page = control_html.models(models)
    check("models page hides every account reference",
          all(item not in models_page for item in
              ("auth_ref", "codex-potato-home", "claude-cli")))

    print("\n5. MEMORY")
    memory = control_views.build_memory(reader)
    check("validities are exact",
          (memory["kpis"]["active"], memory["kpis"]["stale"],
           memory["kpis"]["invalidated"]) == (1, 1, 1), json.dumps(memory["kpis"]))
    stale = next(row for row in memory["rows"] if row["validity"] == "stale")
    detail = reader.memory_entry(stale["memory_id"])
    check("a stale memory is never authoritative", detail["authoritative"] is False,
          detail["validity_detail"])
    check("search reuses the existing lookup",
          bool(control_views.build_memory(reader, query="governor ledger")["rows"]))

    print("\n6. ACTIONS ON REAL CONTROL PATHS")
    result = control.act(reader, missions["CANCELLED"], "cancel")
    check("cancel settles the mission through the existing safe cancel",
          result["status"]["state"] == "CANCELLED",
          result["status"]["blocked"]["reason"])
    for state, action in (("DONE", "resume"), ("DONE", "approve"),
                          ("BLOCKED", "approve")):
        try:
            control.act(reader, missions[state], action)
            check(f"{action} refused on {state}", False, "it was accepted")
        except control.ControlError as error:
            check(f"{action} refused on {state}", error.status == 409, str(error)[:70])
    double_run_bridges()
    approved = control.act(reader, missions["NEEDS_APPROVAL"], "approve")
    check("approve resumes through the existing mission controller",
          approved["status"]["state"] == "DONE", approved["status"]["state"])

    print("\n7. LOCAL SERVER")
    check("default host is the loopback", control_server.DEFAULT_HOST == "127.0.0.1")
    for host in ("0.0.0.0", "192.168.1.10"):
        try:
            control_server.require_local(host)
            check(f"{host} refused", False, "it was accepted")
        except SystemExit:
            check(f"{host} refused", True)
    server = ThreadingHTTPServer(("127.0.0.1", 0), control_server.make_handler(reader))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    routes = ["/", "/missions", "/models", "/memory",
              f'/missions/{missions["SWARM"]}', "/api/dashboard", "/api/missions",
              f'/api/missions/{missions["DONE"]}', "/api/models", "/api/memory"]
    for path in routes:
        with urllib.request.urlopen(base + path) as response:
            body = response.read().decode("utf-8")
        check(f"GET {path}", response.status == 200
              and "auth_ref" not in body and "codex-potato-home" not in body,
              f"{len(body)} bytes")
    before = reader.mission_view(missions["DONE"])["budget"]["spent"]
    for _ in range(5):
        urllib.request.urlopen(base + "/").read()
    after = reader.mission_view(missions["DONE"])["budget"]["spent"]
    check("polling spends nothing", before == after, f"{before} == {after}")
    server.shutdown()
    server.server_close()

    print("\n" + ("PREFLIGHT OK" if not FAILURES
                  else f"PREFLIGHT FAILED: {', '.join(FAILURES)}"))
    directory.cleanup()
    return 0 if not FAILURES else 1


if __name__ == "__main__":
    raise SystemExit(main())
