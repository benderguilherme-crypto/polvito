"""Potato Control Center V1 — le cockpit lit, il ne décide pas.

Aucun test ici n'appelle un fournisseur. Chaque écran est confronté à l'état
réellement persisté par le plan de contrôle, et l'on vérifie surtout ce qu'une
interface de supervision n'a pas le droit de faire : inventer un KPI, montrer
un swarm qui n'a pas tourné, présenter une mémoire périmée comme un fait,
laisser fuir une référence de compte, ou lancer quoi que ce soit depuis une
page de lecture.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import control
import control_html
import control_server
import control_views
import potato
import render
import views
from catalogs import build_model_catalog
from memory import MemoryEntry, MemoryScope
from memory_store import MemoryStore
from mission import MissionBudget, compile_mission
from mission_runner import MissionRunner, StageExecution
from store import SQLiteStore

WORKSPACE = str(ROOT)


def _repo_scope():
    """Portée et commit réels du dépôt : une mémoire se juge sur lui."""
    from memory import WorkspaceProbe

    probe = WorkspaceProbe(WORKSPACE)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=WORKSPACE,
                          capture_output=True, text=True).stdout.strip()
    return MemoryScope(probe.repo_id(), WORKSPACE), head


def conclusion(execution="finished", result="verified",
               why=("all_required_business_verifications_passed",),
               *, delivery_applicable=True, delivery_status="READY"):
    status = "READY" if result == "verified" and delivery_status == "READY" \
        else "NOT_READY"
    return {
        "status": status, "execution": execution,
        "result": {"status": result, "why": list(why)},
        "delivery": {"applicable": delivery_applicable,
                     "status": delivery_status if delivery_applicable else status,
                     "why": []},
    }


ANALYTIC = conclusion(result="not_verified",
                      why=("no_required_business_verification",),
                      delivery_applicable=False)
VERIFIED = conclusion()
VERIFIED_UNDELIVERED = conclusion(delivery_status="NOT_READY")
FAILED_CHECK = conclusion(execution="blocked", result="not_verified",
                          why=("required_verification_failed_or_inapplicable",),
                          delivery_status="BLOCKED")

PROFILES = ({"role": "implement", "execution_role": "writer",
             "profile_id": "codex-default", "model": "gpt-5.6-sol",
             "family": "openai", "provider": "codex"},)


def _plan(objective="corrige le jeton de cache", *, task_type="bug_fix",
          methodology="bug-fix", write_intent=True, approval=False, units=()):
    return compile_mission(
        mission_id=str(uuid4()), objective=objective, workspace=WORKSPACE,
        base_commit="0" * 40, task_type=task_type, methodology=methodology,
        write_intent=write_intent,
        permissions=(["read_workspace"] if not write_intent
                     else ["read_workspace", "write_isolated_workspace"]),
        budget=MissionBudget(total_invocations=10, verification_reserve=1),
        approval_required=approval, specialist_units=units,
    )


class _Script:
    """Plan de contrôle simulé : des conclusions déjà écrites, zéro provider."""

    def __init__(self, outcomes, *, invocations=1):
        self.outcomes = dict(outcomes)
        self.invocations = invocations
        self.calls = []

    def run(self, plan, stage, context):
        self.calls.append(stage.id)
        return StageExecution(
            f"run-{stage.id}-{plan.id[:8]}", self.outcomes[stage.id],
            invocations=self.invocations, profiles=PROFILES,
        )


class Runtime:
    """Une racine de runtime réelle, peuplée sans aucun appel fournisseur."""

    def __init__(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)

    def close(self):
        self.directory.cleanup()

    def store(self):
        return SQLiteStore(self.root / "runtime.db")

    def drive(self, plan, script, *, approvals=()):
        with self.store() as store:
            MissionRunner(store, stage_runner=script.run,
                          approvals=approvals).start(plan)
        return plan.id

    def running(self, plan):
        with self.store() as store:
            store.create_mission(plan.id, plan.objective, plan.as_dict(),
                                 plan.digest, [s.id for s in plan.stages])
            store.set_mission_state(plan.id, "running")
        return plan.id

    def reader(self):
        return control.ControlReader(self.root, WORKSPACE)


class ControlCenterTest(unittest.TestCase):
    def setUp(self):
        self.runtime = Runtime()
        self.addCleanup(self.runtime.close)

    @property
    def reader(self):
        return self.runtime.reader()


# ── 1 à 7. Dashboard ────────────────────────────────────────────────────────


class DashboardTests(ControlCenterTest):
    def test_1_empty_dashboard_states_an_empty_window_without_inventing_kpis(self):
        view = control_views.build_dashboard(self.reader)
        self.assertEqual(view["window"]["missions"], 0)
        self.assertEqual(view["kpis"]["active_missions"], 0)
        self.assertIsNone(view["kpis"]["verified_success"]["percent"])
        self.assertIsNone(view["kpis"]["avg_duration"]["seconds"])
        self.assertEqual(view["active"], [])
        page = control_html.dashboard(view)
        self.assertIn("No mission is running.", page)
        self.assertIn(control.NOT_AVAILABLE, page)

    def test_2_running_missions_are_listed_with_stage_elapsed_and_budget(self):
        plan = _plan("explique le cache")
        self.runtime.running(plan)
        view = control_views.build_dashboard(self.reader)
        self.assertEqual(view["kpis"]["active_missions"], 1)
        row = view["active"][0]
        self.assertEqual(row["mission_id"], plan.id)
        self.assertEqual(row["current_stage"], "Understanding")
        self.assertEqual(row["invocations"], {"used": 0, "budget": 10})
        self.assertIsNotNone(row["elapsed_seconds"])
        self.assertIn("explique le cache", control_html.dashboard(view))

    def test_3_needs_approval_is_visible_on_the_dashboard_with_its_question(self):
        self.runtime.drive(_plan(approval=True),
                           _Script({"understand": ANALYTIC, "main": VERIFIED}))
        view = control_views.build_dashboard(self.reader)
        self.assertEqual(view["kpis"]["needs_approval"], 1)
        row = next(item for item in view["attention"] if item["kind"] == "approval")
        self.assertNotEqual(row["detail"], control.UNKNOWN)
        self.assertIn("approval", control_html.dashboard(view))

    def test_4_blocked_is_visible_and_carries_the_recorded_cause(self):
        self.runtime.drive(_plan(), _Script({"understand": ANALYTIC,
                                             "main": FAILED_CHECK,
                                             "repair": FAILED_CHECK}))
        view = control_views.build_dashboard(self.reader)
        self.assertEqual(view["kpis"]["blocked"], 1)
        row = next(item for item in view["attention"] if item["kind"] == "blocked")
        self.assertEqual(row["detail"], "verification_failed")

    def test_5_done_is_visible_and_counted_as_a_verified_success(self):
        self.runtime.drive(_plan(), _Script({"understand": ANALYTIC,
                                             "main": VERIFIED}))
        view = control_views.build_dashboard(self.reader)
        success = view["kpis"]["verified_success"]
        self.assertEqual((success["numerator"], success["denominator"]), (1, 1))
        self.assertEqual(success["percent"], 100)

    def test_6_kpis_are_computed_from_the_persisted_state_only(self):
        self.runtime.drive(_plan(), _Script({"understand": ANALYTIC,
                                             "main": VERIFIED}))
        self.runtime.drive(_plan(), _Script({"understand": ANALYTIC,
                                             "main": FAILED_CHECK,
                                             "repair": FAILED_CHECK}))
        self.runtime.running(_plan())
        view = control_views.build_dashboard(self.reader)
        spent = sum(item["budget"]["spent"] for item in self.reader.mission_views())
        self.assertEqual(view["kpis"]["invocations"]["used"], spent)
        self.assertEqual(view["kpis"]["verified_success"]["denominator"], 2)
        self.assertEqual(view["window"]["missions"], 3)
        self.assertEqual(view["kpis"]["avg_duration"]["sample"], 2)

    def test_7_absent_cost_is_reported_as_absent_and_never_estimated(self):
        self.runtime.drive(_plan(), _Script({"understand": ANALYTIC,
                                             "main": VERIFIED}))
        view = control_views.build_dashboard(self.reader)
        self.assertFalse(view["kpis"]["cost"]["available"])
        self.assertEqual(view["kpis"]["cost"]["note"], control.NOT_REPORTED)
        page = control_html.dashboard(view)
        self.assertIn(control.NOT_REPORTED, page)
        for symbol in ("$", "€", "USD"):
            self.assertNotIn(symbol, page)


# ── 8 à 12. Mission Detail ──────────────────────────────────────────────────


class MissionDetailTests(ControlCenterTest):
    def _detail(self, plan, script, **kwargs):
        self.runtime.drive(plan, script, **kwargs)
        return control_views.build_mission(self.reader, plan.id)

    def test_8_the_timeline_follows_the_frozen_plan_stage_by_stage(self):
        plan = _plan()
        view = self._detail(plan, _Script({"understand": ANALYTIC,
                                           "main": VERIFIED}))
        self.assertEqual([row["stage_id"] for row in view["timeline"]],
                         [stage.id for stage in plan.stages])
        states = {row["stage_id"]: row["state"] for row in view["timeline"]}
        self.assertEqual(states["understand"], "succeeded")
        self.assertEqual(states["main"], "succeeded")
        self.assertEqual(states["repair"], "skipped")
        page = control_html.mission(view)
        self.assertIn("Understanding", page)
        self.assertIn("Timeline", page)

    def test_9_models_used_join_each_invocation_to_its_recorded_reason(self):
        plan = _plan()
        view = self._detail(plan, _Script({"understand": ANALYTIC,
                                           "main": VERIFIED}))
        self.assertTrue(view["models_used"])
        for row in view["models_used"]:
            self.assertIn("role", row)
            self.assertIn("profile_id", row)
            self.assertIn("family", row)
            self.assertTrue(row["reason"])
        self.assertIn("codex-default",
                      {row["profile_id"] for row in view["models_used"]})

    def test_10_a_planned_but_unexecuted_swarm_is_never_shown_as_a_swarm(self):
        units = ({"id": "concurrency", "objective": "look at the queue",
                  "required_capabilities": ["read_workspace"], "wave": 1},)
        plan = _plan("pourquoi deux notifications", task_type="investigation",
                     methodology="figure-it-out", write_intent=False, units=units)
        view = self._detail(plan, _Script({"explore": ANALYTIC}))
        self.assertIsNone(view["swarm"])
        page = control_html.mission(view)
        self.assertIn("not proven", page)
        self.assertNotIn("<th>Specialist</th>", page)

    def test_10b_a_swarm_whose_units_really_produced_is_shown(self):
        units = ({"id": "concurrency", "objective": "inspect the queue fan-out",
                  "required_capabilities": ["read_workspace"], "wave": 1},
                 {"id": "external_api", "objective": "inspect the webhook retries",
                  "required_capabilities": ["read_workspace"], "wave": 1})
        plan = _plan("pourquoi deux notifications", task_type="investigation",
                     methodology="figure-it-out", write_intent=False, units=units)
        run_id = f"run-swarm-{plan.id[:8]}"
        with self.runtime.store() as store:
            store.create_run({"workflow": "swarm.v1"},
                             {"profile_id": "codex-default"}, run_id=run_id)
            task = next(item for item in store.list_tasks(run_id)
                        if item.step.value == "implement")
            store.append_event(run_id, "task.started", {"kind": "swarm"},
                               task_id=task.id)
            store.append_event(
                run_id, "task.completed",
                {"output": json.dumps({"concurrency": "queue fans out twice",
                                       "external_api": "the webhook retries"})},
                task_id=task.id)
        script = _Script({"explore": ANALYTIC})
        script.run_ids = {"explore": run_id}
        original = script.run

        def run(plan_, stage, context):
            execution = original(plan_, stage, context)
            return StageExecution(run_id, execution.conclusion,
                                  invocations=execution.invocations,
                                  profiles=execution.profiles)

        script.run = run
        self.runtime.drive(plan, script)
        view = control_views.build_mission(self.reader, plan.id)
        self.assertIsNotNone(view["swarm"])
        self.assertEqual({row["unit_id"] for row in view["swarm"]},
                         {"concurrency", "external_api"})
        self.assertEqual({row["scope"] for row in view["swarm"]},
                         {"inspect the queue fan-out", "inspect the webhook retries"})
        page = control_html.mission(view)
        self.assertIn("<th>Specialist</th>", page)
        self.assertIn("inspect the queue fan-out", page)

    def test_11_verification_separates_applicable_executed_and_unsatisfied(self):
        plan = _plan()
        view = self._detail(plan, _Script({"understand": ANALYTIC,
                                           "main": VERIFIED}))
        for stage in view["verification"]:
            for name in ("applicable", "not_executed",
                         "executed_but_not_applicable", "declared_but_unsatisfied",
                         "independent_review"):
                self.assertIsInstance(stage[name], list)
        # Sans aucune vérification enregistrée, la page le dit au lieu
        # d'aligner des compteurs à zéro.
        self.assertIn("no verification is recorded on this stage",
                      control_html.mission(view))
        # Avec des vérifications, les cinq catégories restent distinctes.
        loaded = json.loads(json.dumps(view, default=str))
        loaded["verification"][0].update({
            "applicable": [{"check": "pytest", "kind": "command",
                            "verdict": "passed", "applicable": True,
                            "verifier": "potato-local-verifier", "reason": "unknown"}],
            "not_executed": [{"check": "ruff", "kind": "command",
                              "verdict": "inconclusive", "applicable": True,
                              "verifier": "potato-local-verifier",
                              "reason": "unknown"}],
            "executed_but_not_applicable": ["stale-check"],
            "declared_but_unsatisfied": [{"requirement_id": "r1",
                                          "method": "command",
                                          "status": "failed",
                                          "hold_state": "held"}],
            "independent_review": [{"check": "review", "verdict": "passed",
                                    "verifier": "claude-default"}],
        })
        page = control_html.mission(loaded)
        for label in ("applicable 1", "applicable but not executed 1",
                      "executed yet not applicable 1",
                      "declared but unsatisfied 1", "independent review 1"):
            self.assertIn(label, page)

    def test_12_the_three_axes_are_reported_exactly_as_the_stage_concluded(self):
        plan = _plan()
        view = self._detail(plan, _Script({"understand": ANALYTIC,
                                           "main": VERIFIED}))
        main = next(row for row in view["timeline"] if row["stage_id"] == "main")
        self.assertEqual(main["conclusion"]["execution"], "finished")
        self.assertEqual(main["conclusion"]["result"]["status"], "verified")
        self.assertEqual(main["conclusion"]["delivery"]["status"], "READY")
        self.assertEqual(view["status"]["state"], "DONE")
        page = control_html.mission(view)
        for axis in ("Execution", "Result", "Delivery", "DONE"):
            self.assertIn(axis, page)

    def test_12b_needs_approval_detail_keeps_the_four_validated_questions(self):
        plan = _plan()
        view = self._detail(plan, _Script({"understand": ANALYTIC,
                                           "main": VERIFIED_UNDELIVERED}))
        self.assertEqual(view["status"]["state"], "NEEDS_APPROVAL")
        page = control_html.mission(view)
        for label in ("Ready", "Approval required", "Why", "Effect", "Resume"):
            self.assertIn(label, page)


# ── 13. Models ──────────────────────────────────────────────────────────────


class _CatalogReader:
    def __init__(self, catalog):
        self._catalog = catalog

    def model_catalog(self):
        return self._catalog


INVENTORY = {
    "codex-default": {"id": "codex-default", "adapter": "codex", "family": "openai",
                      "model": "gpt-5.6-sol", "auth_ref": "codex-potato-home",
                      "options": {"available": True,
                                  "qualifications": {"writer": 1.0, "reviewer": 0.6}}},
    "claude-default": {"id": "claude-default", "adapter": "claude",
                       "family": "anthropic", "model": "cli-default",
                       "auth_ref": "claude-cli",
                       "options": {"available": False,
                                   "qualifications": {"reviewer": 0.95}}},
}

QUALIFICATIONS = {
    "min_samples": 5,
    "qualifications": [
        {"profile_id": "codex-default", "dimension": "role", "key": "writer",
         "status": "measured", "sample_count": 18, "success_rate": 0.94,
         "mean_duration_seconds": 42.0, "task_failure_count": 1,
         "infra_failure_count": 0},
        {"profile_id": "codex-default", "dimension": "role", "key": "reviewer",
         "status": "insufficient_data", "sample_count": 2, "success_rate": None,
         "mean_duration_seconds": None, "task_failure_count": 0,
         "infra_failure_count": 0},
    ],
}


class ModelsTests(unittest.TestCase):
    def _view(self):
        catalog = build_model_catalog(
            INVENTORY, qualifications=QUALIFICATIONS,
            health={"codex-default": True, "claude-default": False},
        )
        return control_views.build_models(_CatalogReader(catalog))

    def test_13_declared_measured_and_insufficient_data_never_merge(self):
        view = self._view()
        rows = {(profile["profile_id"], role["role"]): role
                for profile in view["catalog"]["profiles"]
                for role in profile["roles"]}
        self.assertEqual(rows[("codex-default", "writer")]["status"], "measured")
        self.assertEqual(rows[("codex-default", "writer")]["sample_count"], 18)
        self.assertEqual(rows[("codex-default", "reviewer")]["status"],
                         "insufficient_data")
        self.assertIsNone(rows[("codex-default", "reviewer")]["success_rate"])
        self.assertEqual(rows[("claude-default", "reviewer")]["status"],
                         "unavailable")
        self.assertEqual(view["summary"]["roles_measured"], ["writer"])
        self.assertIn("reviewer", view["summary"]["roles_needing_calibration"])
        self.assertEqual(view["summary"]["unavailable_providers"],
                         ["claude-default"])
        page = control_html.models(view)
        self.assertIn("insufficient_data", page)
        self.assertIn("Roles needing calibration", page)


# ── 14 et 15. Memory ────────────────────────────────────────────────────────


def _entry(kind, statement, *, path="views.py", commit=None, scope=None):
    """Une mémoire réelle : une preuve, une portée, et ce qui la tue."""
    return MemoryEntry(
        kind=kind, statement=statement, scope=scope,
        evidence_refs=("artifact-1",), source_run_id="run-1",
        source_commit=commit, tags={"paths": [path]},
        invalidation_conditions=({"type": "path_absent", "path": path},),
    )


class MemoryTests(ControlCenterTest):
    def _seed(self):
        scope, head = _repo_scope()
        store = MemoryStore(self.runtime.root / "memory.db")
        try:
            store.promote([
                _entry("verified_finding",
                       "the token cache never refreshes an expired token",
                       commit=head, scope=scope),
                _entry("known_regression", "the notifier retries twice",
                       path="tests/does-not-exist.py", commit=head, scope=scope),
                _entry("architectural_constraint",
                       "the governor owns the invocation ledger",
                       commit="f" * 40, scope=scope),
            ])
        finally:
            store.close()

    def test_14_active_stale_and_invalidated_are_computed_against_the_repository(self):
        self._seed()
        view = control_views.build_memory(self.reader)
        by_kind = {row["kind"]: row["validity"] for row in view["rows"]}
        self.assertEqual(by_kind["verified_finding"], "active")
        self.assertEqual(by_kind["known_regression"], "invalidated")
        self.assertEqual(by_kind["architectural_constraint"], "stale")
        self.assertEqual(view["kpis"]["active"], 1)
        self.assertEqual(view["kpis"]["invalidated"], 1)
        self.assertEqual(view["kpis"]["stale"], 1)

    def test_15_a_stale_memory_is_never_presented_as_a_current_fact(self):
        self._seed()
        view = control_views.build_memory(self.reader)
        stale = next(row for row in view["rows"] if row["validity"] == "stale")
        page = control_html.memory(view)
        self.assertIn("STALE", page)
        self.assertIn("never a current fact", page)
        detail = self.reader.memory_entry(stale["memory_id"])
        self.assertEqual(detail["validity"], "stale")
        self.assertFalse(detail["authoritative"])
        self.assertIn("lead", detail["validity_detail"])
        self.assertIn("Authoritative today", control_html.memory(view, detail))

    def test_15b_memory_search_reuses_the_existing_lookup(self):
        self._seed()
        view = control_views.build_memory(self.reader, query="token cache refreshes")
        self.assertTrue(view["rows"])
        self.assertTrue(any("token" in row["statement"] for row in view["rows"]))
        filtered = control_views.build_memory(self.reader, kind="known_regression")
        self.assertEqual({row["kind"] for row in filtered["rows"]},
                         {"known_regression"})
        with self.assertRaises(control.ControlError):
            control_views.build_memory(self.reader, kind="not-a-kind")


# ── 16 à 19. Actions ────────────────────────────────────────────────────────


class _Recorder:
    def __init__(self):
        self.calls = []

    def resume(self, mission_id):
        self.calls.append(("resume", mission_id))

    def cancel(self, mission_id):
        self.calls.append(("cancel", mission_id))


class ActionTests(ControlCenterTest):
    def _spy(self):
        recorder = _Recorder()
        built = {}
        original = potato.mission_controller

        def factory(store, runtime_root, mission_id, *, approvals=()):
            built["approvals"] = tuple(approvals)
            built["mission_id"] = mission_id
            built["runtime_root"] = runtime_root
            return recorder

        potato.mission_controller = factory
        self.addCleanup(setattr, potato, "mission_controller", original)
        return recorder, built

    def test_16_resume_goes_through_the_existing_mission_controller(self):
        plan = _plan()
        self.runtime.drive(plan, _Script({"understand": ANALYTIC,
                                          "main": FAILED_CHECK,
                                          "repair": FAILED_CHECK}))
        with self.runtime.store() as store:
            store.set_mission_stage_state(plan.id, "repair", "pending", None)
        recorder, built = self._spy()
        control.act(self.reader, plan.id, "resume")
        self.assertEqual(recorder.calls, [("resume", plan.id)])
        self.assertEqual(built["approvals"], ())
        self.assertEqual(built["runtime_root"].resolve(),
                         self.runtime.root.resolve())

    def test_17_approve_resumes_with_the_stage_the_approval_point_names(self):
        plan = _plan()
        self.runtime.drive(plan, _Script({"understand": ANALYTIC,
                                          "main": VERIFIED_UNDELIVERED}))
        view = self.reader.mission_view(plan.id)
        self.assertEqual(view["state"], "NEEDS_APPROVAL")
        recorder, built = self._spy()
        control.act(self.reader, plan.id, "approve")
        self.assertEqual(recorder.calls, [("resume", plan.id)])
        self.assertEqual(built["approvals"], (view["approval"]["stage_id"],))

    def test_18_cancel_uses_the_existing_safe_cancel_and_settles_the_mission(self):
        plan = _plan()
        self.runtime.running(plan)
        result = control.act(self.reader, plan.id, "cancel")
        self.assertEqual(result["status"]["state"], "CANCELLED")
        self.assertEqual(result["status"]["blocked"]["reason"], "cancelled")
        self.assertFalse(
            result["status"]["blocked"]["can_resume"]["possible"])

    def test_19_an_action_the_state_forbids_is_refused_and_says_why(self):
        plan = _plan()
        self.runtime.drive(plan, _Script({"understand": ANALYTIC,
                                          "main": VERIFIED}))
        view = control_views.build_mission(self.reader, plan.id)
        self.assertEqual({row["action"] for row in view["actions"]
                          if row["available"]}, set())
        for action in ("resume", "approve", "cancel"):
            with self.assertRaises(control.ControlError) as error:
                control.act(self.reader, plan.id, action)
            self.assertEqual(error.exception.status, 409)
        with self.assertRaises(control.ControlError) as error:
            control.act(self.reader, plan.id, "deploy")
        self.assertEqual(error.exception.status, 400)
        self.assertIn("disabled", control_html.mission(view))


# ── 20 à 24. Local et secrets ───────────────────────────────────────────────


class _Server:
    def __init__(self, reader):
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), control_server.make_handler(reader))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def get(self, path):
        with urllib.request.urlopen(self.base + path) as response:
            return response.status, response.read().decode("utf-8")

    def post(self, path):
        request = urllib.request.Request(self.base + path, data=b"", method="POST")
        with urllib.request.urlopen(request) as response:
            return response.status, response.read().decode("utf-8")

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class LocalSecurityTests(ControlCenterTest):
    def test_20_the_control_center_binds_the_loopback_by_default(self):
        self.assertEqual(control_server.DEFAULT_HOST, "127.0.0.1")
        for host in ("127.0.0.1", "localhost", "::1"):
            self.assertTrue(control_server.is_loopback(host))
            control_server.require_local(host)

    def test_21_a_non_local_host_is_refused_rather_than_silently_exposed(self):
        for host in ("0.0.0.0", "192.168.1.20", "example.com", "::"):
            self.assertFalse(control_server.is_loopback(host))
            with self.assertRaises(SystemExit) as error:
                control_server.require_local(host)
            self.assertIn("locale", str(error.exception))

    def _populated(self):
        plan = _plan()
        self.runtime.drive(plan, _Script({"understand": ANALYTIC,
                                          "main": VERIFIED}))
        return plan

    def test_22_no_account_reference_reaches_the_html(self):
        plan = self._populated()
        server = _Server(self.reader)
        self.addCleanup(server.close)
        for path in ("/", "/missions", f"/missions/{plan.id}", "/models", "/memory"):
            _, body = server.get(path)
            for secret in ("auth_ref", "codex-potato-home", "claude-cli",
                           "provider_model_ref"):
                self.assertNotIn(secret, body, path)

    def test_23_no_account_reference_reaches_the_json(self):
        plan = self._populated()
        server = _Server(self.reader)
        self.addCleanup(server.close)
        for path in ("/api/dashboard", "/api/missions", f"/api/missions/{plan.id}",
                     "/api/models", "/api/memory"):
            _, body = server.get(path)
            json.loads(body)
            for secret in ("auth_ref", "codex-potato-home", "claude-cli",
                           "provider_model_ref", "endpoint"):
                self.assertNotIn(secret, body, path)

    def test_24_an_error_names_the_route_and_carries_no_secret(self):
        plan = self._populated()
        server = _Server(self.reader)
        self.addCleanup(server.close)
        for path in ("/nope", "/api/nope", "/api/missions/unknown-id"):
            with self.assertRaises(urllib.error.HTTPError) as error:
                server.get(path)
            body = error.exception.read().decode("utf-8")
            self.assertEqual(error.exception.code, 404)
            for secret in ("auth_ref", "codex-potato-home", "claude-cli", "Traceback"):
                self.assertNotIn(secret, body, path)
        with self.assertRaises(urllib.error.HTTPError) as error:
            server.post(f"/api/missions/{plan.id}/resume")
        self.assertEqual(error.exception.code, 409)
        self.assertNotIn("auth_ref", error.exception.read().decode("utf-8"))


# ── 25 à 30. Une seule autorité, quatre écrans ──────────────────────────────


class AuthorityTests(ControlCenterTest):
    def _populated(self):
        plan = _plan()
        self.runtime.drive(plan, _Script({"understand": ANALYTIC,
                                          "main": VERIFIED}))
        return plan

    def test_25_text_json_and_control_center_read_the_very_same_models(self):
        plan = self._populated()
        with self.runtime.store() as store:
            reference = views.build_mission_view(store, plan.id)
            listing = views.build_mission_list(store)
        detail = control_views.build_mission(self.reader, plan.id)
        self.assertEqual(detail["status"], reference)
        self.assertEqual(detail["inspection"]["view"], views.INSPECTION_VIEW)
        self.assertIn("DONE", render.render_mission(detail["status"]))
        screen = control_views.build_missions(self.reader)
        self.assertEqual({row["mission_id"] for row in screen["missions"]},
                         {row["mission_id"] for row in listing["missions"]})
        for row in screen["missions"]:
            self.assertEqual(
                row["state"],
                next(item["state"] for item in listing["missions"]
                     if item["mission_id"] == row["mission_id"]))

    def test_26_polling_reads_and_never_spends_a_provider_invocation(self):
        plan = self._populated()
        server = _Server(self.reader)
        self.addCleanup(server.close)
        before = self.reader.mission_view(plan.id)
        with self.runtime.store() as store:
            runs_before = len(store.list_mission_stages(plan.id))
        for _ in range(4):
            server.get("/")
            server.get(f"/missions/{plan.id}")
            server.get("/api/dashboard")
        after = self.reader.mission_view(plan.id)
        with self.runtime.store() as store:
            runs_after = len(store.list_mission_stages(plan.id))
        self.assertEqual(before["budget"]["spent"], after["budget"]["spent"])
        self.assertEqual(before["state"], after["state"])
        self.assertEqual(runs_before, runs_after)

    def test_27_a_read_only_page_can_never_launch_anything(self):
        plan = self._populated()
        original = control.act

        def forbidden(*args, **kwargs):
            raise AssertionError("a GET reached an action path")

        control.act = forbidden
        self.addCleanup(setattr, control, "act", original)
        server = _Server(self.reader)
        self.addCleanup(server.close)
        for path in ("/", "/missions", f"/missions/{plan.id}", "/models", "/memory",
                     "/api/dashboard", f"/api/missions/{plan.id}"):
            status, _ = server.get(path)
            self.assertEqual(status, 200)
        control.act = original
        for action in ("shell", "deploy", "push"):
            with self.assertRaises(urllib.error.HTTPError) as error:
                server.post(f"/api/missions/{plan.id}/{action}")
            self.assertEqual(error.exception.code, 400)

    def test_28_the_engine_keeps_a_single_factory_for_mission_control(self):
        source = (ROOT / "potato.py").read_text()
        self.assertEqual(source.count("def mission_controller("), 1)
        self.assertIn("mission_controller(\n", source)
        self.assertEqual(
            (ROOT / "control.py").read_text().count("MissionRunner("), 0)
        controller = potato.mission_controller
        self.assertTrue(callable(controller))

    def test_29_the_existing_cli_still_answers_on_the_same_views(self):
        plan = self._populated()
        import io
        from contextlib import redirect_stdout

        buffer = io.StringIO()
        with redirect_stdout(buffer):
            status = potato.run_runtime_command(
                "status", [plan.id, "--runtime-root", str(self.runtime.root),
                           "--json"])
            listing = potato.run_missions_command(
                ["--runtime-root", str(self.runtime.root), "--json"])
        with self.runtime.store() as store:
            self.assertEqual(status, views.build_mission_view(store, plan.id))
        self.assertEqual(listing["view"], views.MISSION_LIST_VIEW)
        self.assertIn(plan.id, buffer.getvalue())

    def test_30_the_main_navigation_carries_exactly_six_screens(self):
        # U1 : runs et sessions de toutes les interfaces s'ajoutent aux quatre écrans.
        self.assertEqual(len(control_html.NAV), 6)
        self.assertEqual([label for _, label in control_html.NAV],
                         ["Dashboard", "Runs", "Sessions", "Missions", "Models", "Memory"])
        page = control_html.dashboard(control_views.build_dashboard(self.reader))
        navigation = page.split("<nav>")[1].split("</nav>")[0]
        self.assertEqual(navigation.count("<a href="), 6)


if __name__ == "__main__":
    unittest.main()
