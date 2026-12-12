"""Potato V2 — Product UX : une mission se lance, se lit, s'audite.

Aucun test ici n'appelle un fournisseur. Chaque vue est confrontée à l'état
persisté que le plan de contrôle écrit réellement, et l'on vérifie surtout ce
qu'une vue n'a pas le droit de faire : inventer une donnée absente, livrer une
conclusion qu'elle n'a pas lue, ou laisser fuir une référence de compte.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from uuid import uuid4

import catalogs
import inspection
import render
import views
from mission import MissionBudget, compile_mission
from mission_runner import MissionRunner, StageExecution
from store import SQLiteStore

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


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
PROVIDER_DOWN = conclusion(execution="blocked", result="undetermined",
                           why=("run_is_not_terminal",),
                           delivery_status="NOT_READY")

PROFILES = ({"role": "implement", "execution_role": "writer",
             "profile_id": "codex-default", "model": "gpt-5.6-sol",
             "family": "openai", "provider": "codex"},)


def _plan(task_type="bug_fix", methodology="bug-fix", write_intent=True,
          budget=10, reserve=1, approval=False, units=()):
    return compile_mission(
        mission_id=str(uuid4()), objective="corrige le jeton de cache",
        workspace="/tmp/fixture", base_commit="0" * 40, task_type=task_type,
        methodology=methodology, write_intent=write_intent,
        permissions=(["read_workspace"] if not write_intent
                     else ["read_workspace", "write_isolated_workspace"]),
        budget=MissionBudget(total_invocations=budget, verification_reserve=reserve),
        approval_required=approval, specialist_units=units,
    )


class _Script:
    """Plan de contrôle simulé : des conclusions déjà écrites, zéro provider."""

    def __init__(self, outcomes, *, invocations=1, errors=()):
        self.outcomes = dict(outcomes)
        self.invocations = invocations
        self.errors = tuple(errors)

    def run(self, plan, stage, context):
        return StageExecution(
            f"run-{stage.id}", self.outcomes[stage.id], errors=self.errors,
            invocations=self.invocations, profiles=PROFILES,
        )


def _drive(plan, script, *, approvals=()):
    """Exécute une mission simulée dans un store réel et rend (store, dossier)."""
    directory = tempfile.TemporaryDirectory()
    store = SQLiteStore(Path(directory.name) / "runtime.db")
    MissionRunner(store, stage_runner=script.run, approvals=approvals).start(plan)
    return store, directory


def _report(**overrides):
    """Rapport de run minimal, de la même forme que `build_run_report`."""
    base = {
        "run": {"id": "run-main", "state": "finished", "topology": "solo",
                "base_commit": "0" * 40, "spec_digest": "sha256:aaa"},
        "routing": {"topology": "solo", "task_type": "bug_fix",
                    "chosen_profiles": ["codex-default"]},
        "execution": [{
            "attempt_id": "attempt-1", "task": "implement", "launched": True,
            "profile": "codex-default", "provider": "codex", "family": "openai",
            "model": "gpt-5.6-sol", "status": "succeeded", "error_category": None,
            "outcome_verified": True, "retries": 0,
        }],
        "artifacts": [{
            "id": "artifact-1", "kind": "candidate_patch", "hash": "sha256:beef",
            "base_commit": "0" * 40, "applicable": True, "stale": False,
            "authoritative": True, "role": "writer",
        }],
        "verifications": [{
            "id": "v1", "attempt_id": "attempt-1", "kind": "command",
            "check": "pytest", "target_artifact": "artifact-1",
            "verifier": "potato-local-verifier", "verdict": "passed",
            "required": True, "reason": "unknown", "evidence": [],
            "applicable": True,
        }],
        "resource_quota": [{"provider": "codex", "profile": "codex-default",
                            "account": "codex-potato-home", "executions": 1,
                            "retries": 0, "usage": "unknown"}],
        "budget": {"status": "recorded", "invocations_limit": 10, "consumed": 1},
        "evidence_contracts": [{"requirement_id": "r1", "method": "command",
                                "required_kind": "executed", "required": True,
                                "verdicts": ["passed"], "hold_state": "discharged",
                                "status": "passed"}],
        "decision_journal": [], "qualifications": [],
        "human": {"interventions": [], "manual_corrections": []},
        "conclusion": VERIFIED,
    }
    base.update(overrides)
    return base


SELECTION = [{
    "role": "bug_fix", "selected": "codex-default",
    "selected_profiles": ["codex-default"],
    "ranked": ["codex-default", "claude-default"],
    "excluded": [{"profile_id": "grok-default", "reason": "capability_not_validated"}],
    "rationale": ["role=bug_fix policy=balanced capabilities=['write_code']",
                  "insufficient_data: deterministic fallback on declared qualifications"],
    "snapshot_id": "snapshot-1", "policy": "balanced",
    "confidence": "insufficient_data",
    "merits": [{"profile_id": "codex-default", "data_sufficiency": "insufficient_data",
                "quality": None, "quality_interval": None,
                "provider_reliability": None, "declared_qualification": 1.0}],
}]


def _loader(reports):
    return lambda run_id: reports.get(run_id)


# ── 1. Compilation réelle d'une mission par la commande produit ─────────────


class MissionCompilationTests(unittest.TestCase):
    def test_run_command_compiles_a_real_mission_without_any_provider(self):
        with tempfile.TemporaryDirectory() as workspace, \
                tempfile.TemporaryDirectory() as runtime:
            for command in (["git", "init", "-q"],
                            ["git", "config", "user.email", "t@example.com"],
                            ["git", "config", "user.name", "t"],
                            ["git", "commit", "-q", "--allow-empty", "-m", "base"]):
                subprocess.run(command, cwd=workspace, check=True,
                               capture_output=True)
            import potato

            buffer = io.StringIO()
            with redirect_stdout(buffer):
                plan = potato.run_mission_command([
                    "explique comment le cache invalide un jeton",
                    "--workspace", workspace, "--runtime-root", runtime,
                    "--plan-only",
                ])
            self.assertTrue(plan.stages)
            self.assertEqual(plan.version, "mission.v1")
            self.assertTrue(plan.digest.startswith("sha256:"))
            self.assertIn("mission", buffer.getvalue())


# ── 2 à 10. `potato status` sur chaque issue terminale ──────────────────────


class MissionStatusTests(unittest.TestCase):
    def _view(self, plan, script, **kwargs):
        store, directory = _drive(plan, script, **kwargs)
        try:
            return views.build_mission_view(store, plan.id)
        finally:
            store.close()
            directory.cleanup()

    def test_running_mission_is_readable_and_names_the_current_stage(self):
        plan = _plan()
        directory = tempfile.TemporaryDirectory()
        store = SQLiteStore(Path(directory.name) / "runtime.db")
        store.create_mission(plan.id, plan.objective, plan.as_dict(), plan.digest,
                             [stage.id for stage in plan.stages])
        store.set_mission_state(plan.id, "running")
        view = views.build_mission_view(store, plan.id)
        store.close()
        directory.cleanup()
        self.assertEqual(view["state"], "RUNNING")
        self.assertEqual(view["progress"]["current_stage"], "understand")
        self.assertEqual(view["next"]["actor"], "potato")
        self.assertIn("Understanding", render.render_mission(view))

    def test_done_mission_reports_done_and_no_pending_human_action(self):
        plan = _plan()
        view = self._view(plan, _Script({"understand": ANALYTIC, "main": VERIFIED}))
        self.assertEqual(view["state"], "DONE")
        self.assertEqual(view["next"]["actor"], "none")
        self.assertIsNone(view["blocked"])
        self.assertIsNone(view["approval"])

    def test_readonly_done_never_claims_a_delivery(self):
        plan = _plan("investigation", "figure-it-out", write_intent=False)
        view = self._view(plan, _Script({"main": ANALYTIC}))
        self.assertEqual(view["state"], "DONE")
        self.assertIsNone(view["delivery"])
        rendered = render.render_mission(view)
        self.assertNotIn("DELIVERY", rendered)

    def test_verified_but_undelivered_patch_asks_for_approval(self):
        plan = _plan()
        view = self._view(plan, _Script({"understand": ANALYTIC,
                                         "main": VERIFIED_UNDELIVERED}))
        self.assertEqual(view["state"], "NEEDS_APPROVAL")
        approval = view["approval"]
        self.assertIn("isolated workspace", approval["ready"])
        self.assertIn("human", approval["approval_required"])
        # Intégrer = appliquer le run de l'étape, puis reprendre (réel, a3f375a8).
        self.assertTrue(approval["resume"].startswith("potato apply "))
        self.assertIn(f"potato resume {plan.id}", approval["resume"])
        rendered = render.render_mission(view)
        for section in ("READY", "APPROVAL REQUIRED", "WHY", "EFFECT", "RESUME"):
            self.assertIn(section, rendered)

    def test_approval_point_names_the_effects_it_will_exercise(self):
        plan = _plan(approval=True)
        view = self._view(plan, _Script({"understand": ANALYTIC, "main": VERIFIED}))
        self.assertEqual(view["state"], "NEEDS_APPROVAL")
        self.assertIn("write_isolated_workspace", view["approval"]["effect"])

    def test_blocked_verification_failure_names_the_exact_cause(self):
        plan = _plan()
        view = self._view(plan, _Script({"understand": ANALYTIC,
                                         "main": FAILED_CHECK,
                                         "repair": FAILED_CHECK}))
        self.assertEqual(view["state"], "BLOCKED")
        blocked = view["blocked"]
        self.assertEqual(blocked["reason"], "verification_failed")
        self.assertNotIn("internal_error", blocked["detail"])
        self.assertIn("required verification", blocked["detail"])
        self.assertTrue(blocked["evidence"])
        self.assertIn("required_verification_failed_or_inapplicable",
                      blocked["what_failed"]["criterion"])

    def test_provider_unavailable_never_becomes_an_incapable_model(self):
        plan = _plan()
        script = _Script({"understand": ANALYTIC, "main": PROVIDER_DOWN,
                          "repair": PROVIDER_DOWN},
                         errors=("provider unavailable: connection refused",))
        view = self._view(plan, script)
        self.assertEqual(view["state"], "BLOCKED")
        self.assertEqual(view["blocked"]["reason"], "provider_unavailable")
        self.assertIn("provider was unreachable", view["blocked"]["detail"])
        for word in ("incapable", "unable", "bad model", "model failed"):
            self.assertNotIn(word, view["blocked"]["detail"])

    def test_budget_exhausted_is_blocked_and_cannot_be_resumed(self):
        plan = _plan(budget=4, reserve=1)
        view = self._view(plan, _Script({"understand": ANALYTIC}, invocations=3))
        self.assertEqual(view["state"], "BLOCKED")
        self.assertEqual(view["blocked"]["reason"], "budget_exhausted")
        self.assertFalse(view["blocked"]["can_resume"]["possible"])

    def test_cancelled_mission_reads_as_cancelled_and_stops_there(self):
        plan = _plan()
        directory = tempfile.TemporaryDirectory()
        store = SQLiteStore(Path(directory.name) / "runtime.db")
        runner = MissionRunner(store, stage_runner=_Script(
            {"understand": ANALYTIC, "main": VERIFIED}).run)
        runner.start(plan)
        runner.cancel(plan.id)
        view = views.build_mission_view(store, plan.id)
        store.close()
        directory.cleanup()
        self.assertEqual(view["state"], "CANCELLED")
        self.assertEqual(view["blocked"]["reason"], "cancelled")
        self.assertFalse(view["blocked"]["can_resume"]["possible"])
        self.assertEqual(view["next"]["actor"], "none")

    def test_status_names_the_execution_role_of_each_model(self):
        plan = _plan()
        view = self._view(plan, _Script({"understand": ANALYTIC, "main": VERIFIED}))
        self.assertEqual(view["models_used"][0]["role"], "writer")
        self.assertIn("writer", render.render_mission(view))

    def test_status_never_invents_cost_or_latency(self):
        plan = _plan()
        view = self._view(plan, _Script({"understand": ANALYTIC, "main": VERIFIED}))
        self.assertEqual(view["budget"]["cost"], "unknown")
        self.assertEqual(view["budget"]["latency_seconds"], "unknown")

    def test_status_stays_coherent_after_a_crash_before_the_settle(self):
        """Le processus meurt au milieu : l'état lu reste RUNNING et reprenable."""
        plan = _plan()
        directory = tempfile.TemporaryDirectory()
        store = SQLiteStore(Path(directory.name) / "runtime.db")
        store.create_mission(plan.id, plan.objective, plan.as_dict(), plan.digest,
                             [stage.id for stage in plan.stages])
        store.set_mission_state(plan.id, "running")
        store.bind_mission_stage_run(plan.id, "understand", "run-understand")
        store.set_mission_stage_state(plan.id, "understand", "running")
        view = views.build_mission_view(store, plan.id)
        store.close()
        directory.cleanup()
        self.assertEqual(view["state"], "RUNNING")
        self.assertEqual(view["progress"]["current_stage"], "understand")
        self.assertIn("resume", view["next"]["note"])


# ── 11 à 15, 26. `potato inspect` ───────────────────────────────────────────


class InspectionTests(unittest.TestCase):
    def _inspection(self, plan, script, reports):
        store, directory = _drive(plan, script)
        try:
            return inspection.build_run_inspection(
                store, plan.id, report_loader=_loader(reports)
            )
        finally:
            store.close()
            directory.cleanup()

    def test_inspect_exposes_the_model_intelligence_rationale(self):
        plan = _plan()
        report = inspection.sanitize_report(
            _report(), roles={"attempt-1": "writer"}, selection_evidence=SELECTION,
        )
        view = self._inspection(
            plan, _Script({"understand": ANALYTIC, "main": VERIFIED}),
            {"run-main": report},
        )
        entry = next(item for item in view["model_intelligence"]
                     if item["stage_id"] == "main")
        invocation = entry["invocations"][0]
        self.assertEqual(invocation["execution_role"], "writer")
        self.assertEqual(invocation["selected"]["profile_id"], "codex-default")
        selection = invocation["selection"]
        self.assertTrue(selection["recorded"])
        self.assertEqual(selection["candidates"],
                         ["codex-default", "claude-default"])
        self.assertEqual(selection["excluded"][0]["reason"],
                         "capability_not_validated")
        self.assertEqual(selection["confidence"], "insufficient_data")
        self.assertEqual(selection["performance"][0]["data_sufficiency"],
                         "insufficient_data")
        self.assertIn("insufficient_data", render.render_inspection(view))

    def test_inspect_reports_an_invocation_without_recorded_selection(self):
        plan = _plan()
        report = inspection.sanitize_report(_report(), roles={"attempt-1": "writer"})
        view = self._inspection(
            plan, _Script({"understand": ANALYTIC, "main": VERIFIED}),
            {"run-main": report},
        )
        entry = next(item for item in view["model_intelligence"]
                     if item["stage_id"] == "main")
        self.assertFalse(entry["invocations"][0]["selection"]["recorded"])

    def test_inspect_exposes_swarm_units_planned_and_executed(self):
        units = [
            {"id": "cache", "objective": "regarde le cache", "write": False,
             "required": True, "required_capabilities": ["read_workspace"],
             "preferred_profile": None, "wave": 1},
            {"id": "token", "objective": "regarde le jeton", "write": False,
             "required": False, "required_capabilities": ["read_workspace"],
             "preferred_profile": None, "wave": 1},
        ]
        plan = _plan("investigation", "how", write_intent=False, units=units)
        report = inspection.sanitize_report(
            _report(), roles={"attempt-1": "explorer"},
            swarm_events=[
                {"event": "swarm.unit_started", "at": "now",
                 "details": {"unit_id": "cache", "profile_id": "codex-default",
                             "wave": 1}},
                {"event": "swarm.unit_finished", "at": "now",
                 "details": {"unit_id": "cache", "status": "succeeded",
                             "error_code": None}},
                {"event": "swarm.synthesis_started", "at": "now",
                 "details": {"profile_id": "claude-default"}},
            ],
        )
        view = self._inspection(plan, _Script({"explore": VERIFIED}),
                                {"run-explore": report})
        stage = view["orchestration"]["stages"][0]
        self.assertEqual(len(stage["specialists_planned"]), 2)
        self.assertEqual([item["unit_id"] for item in stage["specialists_started"]],
                         ["cache"])
        self.assertEqual(len(stage["synthesis"]), 1)
        planned = {item["id"]: item for item in stage["specialists_planned"]}
        self.assertIs(planned["cache"]["executed"], True)
        # Sans aucune trace pour `token`, l'unité reste inconnue : ne pas
        # savoir n'est pas la même chose que savoir qu'elle n'a pas tourné.
        self.assertEqual(planned["token"]["executed"], "unknown")
        rendered = render.render_inspection(view)
        self.assertIn("planned cache: executed=yes", rendered)
        self.assertIn("planned token: executed=unknown", rendered)

    def test_an_unobserved_specialist_is_unknown_not_absent(self):
        units = [{"id": "cache", "objective": "regarde le cache", "write": False,
                  "required": True, "required_capabilities": ["read_workspace"],
                  "preferred_profile": None, "wave": 1},
                 {"id": "token", "objective": "regarde le jeton", "write": False,
                  "required": False, "required_capabilities": ["read_workspace"],
                  "preferred_profile": None, "wave": 1}]
        plan = _plan("investigation", "how", write_intent=False, units=units)
        report = inspection.sanitize_report(
            _report(), roles={"attempt-1": "explorer"},
            swarm_observations={"cache": "produced", "token": "empty"},
        )
        view = self._inspection(plan, _Script({"explore": VERIFIED}),
                                {"run-explore": report})
        planned = {item["id"]: item
                   for item in view["orchestration"]["stages"][0]["specialists_planned"]}
        self.assertIs(planned["cache"]["executed"], True)
        self.assertIs(planned["token"]["executed"], True)
        self.assertEqual(planned["token"]["observed_output"], "empty")

    def test_inspect_exposes_reserved_and_consumed_budget(self):
        plan = _plan(budget=10, reserve=2)
        view = self._inspection(
            plan, _Script({"understand": ANALYTIC, "main": VERIFIED}), {},
        )
        budget = view["budget"]
        self.assertEqual(budget["ceiling_invocations"], 10)
        self.assertEqual(budget["consumed_invocations"], 2)
        self.assertEqual(budget["mandatory_verification_reserve"], 2)
        self.assertEqual(budget["remaining_invocations"], 8)
        self.assertTrue(any(item["envelope"] for item in budget["per_stage"]))

    def test_inspect_separates_executed_checks_from_declared_unsatisfied_ones(self):
        plan = _plan()
        report = inspection.sanitize_report(_report(
            verifications=[
                {"id": "v1", "attempt_id": "attempt-1", "kind": "command",
                 "check": "pytest", "target_artifact": "artifact-1",
                 "verifier": "potato-local-verifier", "verdict": "passed",
                 "required": True, "reason": "unknown", "evidence": [],
                 "applicable": False},
            ],
            evidence_contracts=[
                {"requirement_id": "r-review", "method": "independent_review",
                 "required_kind": "independent_review", "required": True,
                 "verdicts": [], "hold_state": "held", "status": "unsatisfied"},
            ],
        ), roles={"attempt-1": "writer"})
        view = self._inspection(
            plan, _Script({"understand": ANALYTIC, "main": VERIFIED}),
            {"run-main": report},
        )
        entry = next(item for item in view["verification"]
                     if item["stage_id"] == "main")
        self.assertEqual(entry["executed_but_not_applicable"], ["pytest"])
        self.assertEqual(entry["declared_but_unsatisfied"][0]["requirement_id"],
                         "r-review")

    def test_inspect_carries_the_three_conclusion_axes_and_the_outcome(self):
        plan = _plan()
        view = self._inspection(
            plan, _Script({"understand": ANALYTIC, "main": VERIFIED_UNDELIVERED}),
            {},
        )
        stage = next(item for item in view["conclusion"]["stages"]
                     if item["stage_id"] == "main")
        self.assertEqual(stage["execution"], "finished")
        self.assertEqual(stage["result"]["status"], "verified")
        self.assertEqual(stage["delivery"]["status"], "NOT_READY")
        self.assertEqual(view["conclusion"]["mission_outcome"], "NEEDS_APPROVAL")
        self.assertEqual(view["conclusion"]["cause"], "delivery_not_ready")

    def test_digests_live_in_inspect_and_never_pollute_status(self):
        plan = _plan()
        report = inspection.sanitize_report(_report(), roles={"attempt-1": "writer"})
        store, directory = _drive(plan, _Script({"understand": ANALYTIC,
                                                 "main": VERIFIED}))
        try:
            deep = inspection.build_run_inspection(
                store, plan.id, report_loader=_loader({"run-main": report}))
            shallow = views.build_mission_view(store, plan.id)
        finally:
            store.close()
            directory.cleanup()
        self.assertTrue(deep["mission"]["plan_digest"].startswith("sha256:"))
        self.assertIn("sha256:beef", json.dumps(deep))
        self.assertNotIn("plan_digest", json.dumps(shallow))
        self.assertNotIn("sha256:beef", json.dumps(shallow))

    def test_inspect_marks_unknowns_instead_of_inventing_them(self):
        plan = _plan()
        report = inspection.sanitize_report(_report(), roles={})
        view = self._inspection(
            plan, _Script({"understand": ANALYTIC, "main": VERIFIED}),
            {"run-main": report},
        )
        entry = next(item for item in view["model_intelligence"]
                     if item["stage_id"] == "main")
        self.assertEqual(entry["invocations"][0]["execution_role"], "unknown")
        evidence = next(item for item in view["evidence"]
                        if item["stage_id"] == "main")
        self.assertIn("codex/codex-default: usage", evidence["unknowns"])
        stage_without_run = next(item for item in view["execution"]["stages"]
                                 if item["run_id"] is None)
        self.assertEqual(stage_without_run["run_state"], "unknown")


# ── 16 à 19. Catalogues ─────────────────────────────────────────────────────


QUALIFICATIONS = {
    "min_samples": 3,
    "qualifications": [
        {"profile_id": "codex-default", "dimension": "role", "key": "writer",
         "status": "measured", "sample_count": 7, "success_rate": 0.857,
         "mean_duration_seconds": 12.0},
        {"profile_id": "codex-default", "dimension": "role", "key": "reviewer",
         "status": "insufficient_data", "sample_count": 2, "success_rate": 0.5,
         "mean_duration_seconds": 3.0},
        {"profile_id": "codex-default", "dimension": "technical", "key": "launch",
         "status": "measured", "sample_count": 9, "success_rate": 1.0,
         "mean_duration_seconds": 1.0},
    ],
}

INVENTORY = {
    "codex-default": {
        "id": "codex-default", "adapter": "codex", "model": "gpt-5.6-sol",
        "family": "openai", "auth_ref": "codex-potato-home",
        "options": {"available": True,
                    "qualifications": {"writer": 1.0, "investigator": 0.95}},
        "capabilities": {"read_workspace": "validated", "write_code": "validated",
                         "write_isolated_workspace": "validated",
                         "execute_commands": "validated",
                         "structured_output": "validated",
                         "review": "validated", "judge": "validated"},
    },
    "paused-default": {
        "id": "paused-default", "adapter": "paused", "model": "m", "family": "f",
        "auth_ref": "paused-secret-account",
        "options": {"available": False, "qualifications": {"writer": 0.4}},
        "capabilities": {"read_workspace": "validated"},
    },
}


class ModelCatalogTests(unittest.TestCase):
    def test_models_shows_qualifications_role_by_role(self):
        view = catalogs.build_model_catalog(INVENTORY, qualifications=QUALIFICATIONS)
        profile = next(item for item in view["profiles"]
                       if item["profile_id"] == "codex-default")
        by_role = {item["role"]: item for item in profile["roles"]}
        self.assertEqual(by_role["writer"]["status"], "measured")
        self.assertEqual(by_role["reviewer"]["status"], "insufficient_data")
        self.assertEqual(by_role["investigator"]["status"], "declared")
        self.assertEqual(by_role["investigator"]["declared"], 0.95)

    def test_models_never_collapses_roles_into_one_global_grade(self):
        view = catalogs.build_model_catalog(INVENTORY, qualifications=QUALIFICATIONS)
        payload = json.dumps(view)
        for forbidden in ("\"score\"", "\"grade\"", "\"overall\"", "\"rating\""):
            self.assertNotIn(forbidden, payload)

    def test_models_marks_an_unavailable_profile_on_every_role(self):
        view = catalogs.build_model_catalog(INVENTORY, qualifications=QUALIFICATIONS)
        profile = next(item for item in view["profiles"]
                       if item["profile_id"] == "paused-default")
        self.assertEqual(profile["availability"], "unavailable")
        self.assertTrue(all(item["status"] == "unavailable"
                            for item in profile["roles"]))

    def test_a_new_profile_appears_without_touching_the_cli(self):
        inventory = dict(INVENTORY)
        inventory["fresh-default"] = {
            "id": "fresh-default", "adapter": "fresh", "model": "x", "family": "y",
            "options": {"available": True, "qualifications": {"writer": 0.5}},
            "capabilities": {"read_workspace": "validated"},
        }
        view = catalogs.build_model_catalog(inventory, qualifications=QUALIFICATIONS)
        identifiers = [item["profile_id"] for item in view["profiles"]]
        self.assertIn("fresh-default", identifiers)
        profile = next(item for item in view["profiles"]
                       if item["profile_id"] == "fresh-default")
        self.assertEqual(profile["measured_data_status"], "no_observation")
        self.assertIn("fresh-default", render.render_models(view))

    def test_models_never_exposes_an_account_or_a_secret(self):
        view = catalogs.build_model_catalog(INVENTORY, qualifications=QUALIFICATIONS)
        payload = json.dumps(view) + render.render_models(view)
        self.assertNotIn("codex-potato-home", payload)
        self.assertNotIn("paused-secret-account", payload)
        self.assertNotIn("auth_ref", payload)


class CapabilityCatalogTests(unittest.TestCase):
    def test_capabilities_reflects_real_availability(self):
        from methodology import MethodologyCatalog
        from selection import select_profile_for_role

        def selector(role, capabilities):
            return select_profile_for_role(
                INVENTORY, role=role, required_capabilities=capabilities,
                declared_key=role,
            )

        view = catalogs.build_capability_catalog(
            catalog=MethodologyCatalog(ROOT), selector=selector)
        rows = {item["capability"]: item
                for group in view["groups"] for item in group["capabilities"]}
        self.assertEqual(rows["Governor"]["status"], "AVAILABLE")
        self.assertIn(rows["Bug fix"]["status"], {"AVAILABLE", "LIMITED"})
        self.assertTrue(rows["Bug fix"]["why"])

    def test_a_capability_without_any_admissible_profile_is_unavailable(self):
        from methodology import MethodologyCatalog
        from selection import select_profile_for_role

        def selector(role, capabilities):
            return select_profile_for_role(
                {}, role=role, required_capabilities=capabilities,
                declared_key=role)

        view = catalogs.build_capability_catalog(
            catalog=MethodologyCatalog(ROOT), selector=selector)
        rows = {item["capability"]: item
                for group in view["groups"] for item in group["capabilities"]}
        self.assertEqual(rows["Bug fix"]["status"], "UNAVAILABLE")
        self.assertIn("no admissible profile", rows["Bug fix"]["why"])
        # Les mécanismes de contrôle ne dépendent d'aucun modèle.
        self.assertEqual(rows["Admission"]["status"], "AVAILABLE")

    def test_every_capability_is_backed_by_a_real_mechanism(self):
        from methodology import MethodologyCatalog
        from selection import select_profile_for_role

        catalog = MethodologyCatalog(ROOT)
        view = catalogs.build_capability_catalog(
            catalog=catalog,
            selector=lambda role, capabilities: select_profile_for_role(
                INVENTORY, role=role, required_capabilities=capabilities,
                declared_key=role),
        )
        for group in view["groups"]:
            for item in group["capabilities"]:
                backing = item["backed_by"]
                self.assertIn(backing["kind"], {"methodology", "runtime", "mission"})
                if backing["kind"] == "methodology":
                    self.assertIsNotNone(catalog.resolve(backing["reference"]))


# ── 20 à 27. Contrats transverses ───────────────────────────────────────────


class ReadModelContractTests(unittest.TestCase):
    def test_text_and_json_render_the_same_read_model(self):
        plan = _plan()
        report = inspection.sanitize_report(
            _report(), roles={"attempt-1": "writer"}, selection_evidence=SELECTION)
        store, directory = _drive(plan, _Script({"understand": ANALYTIC,
                                                 "main": VERIFIED}))
        try:
            mission = views.build_mission_view(store, plan.id)
            deep = inspection.build_run_inspection(
                store, plan.id, report_loader=_loader({"run-main": report}))
        finally:
            store.close()
            directory.cleanup()
        catalog = catalogs.build_model_catalog(INVENTORY,
                                               qualifications=QUALIFICATIONS)
        for view, renderer in ((mission, render.render_mission),
                               (deep, render.render_inspection),
                               (catalog, render.render_models)):
            round_tripped = json.loads(json.dumps(view, sort_keys=True))
            self.assertEqual(renderer(view), renderer(round_tripped))

    def test_sanitize_strips_accounts_and_environment_secrets(self):
        secret = "super-secret-token-value"
        os.environ["POTATO_TEST_API_KEY"] = secret
        try:
            report = _report()
            report["run"]["request"] = f"call with {secret}"
            safe = inspection.sanitize_report(report, roles={"attempt-1": "writer"})
        finally:
            del os.environ["POTATO_TEST_API_KEY"]
        payload = json.dumps(safe)
        self.assertNotIn(secret, payload)
        self.assertNotIn("codex-potato-home", payload)
        self.assertNotIn("account", payload)

    def test_resume_reads_the_real_store_and_does_not_relaunch_a_bound_run(self):
        plan = _plan()
        directory = tempfile.TemporaryDirectory()
        store = SQLiteStore(Path(directory.name) / "runtime.db")
        script = _Script({"understand": ANALYTIC, "main": VERIFIED_UNDELIVERED})
        MissionRunner(store, stage_runner=script.run).start(plan)
        before = views.build_mission_view(store, plan.id)
        resumed = []

        def resumer(plan_, stage, run_id):
            resumed.append((stage.id, run_id))
            # La reprise relit le run déjà lié : elle n'en relance aucun.
            return StageExecution(run_id, VERIFIED_UNDELIVERED, invocations=0)

        MissionRunner(store, stage_runner=script.run,
                      stage_resumer=resumer).resume(plan.id)
        after = views.build_mission_view(store, plan.id)
        store.close()
        directory.cleanup()
        self.assertEqual(before["state"], "NEEDS_APPROVAL")
        self.assertEqual(after["state"], "NEEDS_APPROVAL")
        self.assertEqual(resumed, [("main", "run-main")])
        self.assertEqual(after["mission_id"], plan.id)

    def test_cancel_goes_through_the_safe_cancel_path_only(self):
        plan = _plan()
        directory = tempfile.TemporaryDirectory()
        store = SQLiteStore(Path(directory.name) / "runtime.db")
        store.create_mission(plan.id, plan.objective, plan.as_dict(), plan.digest,
                             [stage.id for stage in plan.stages])
        store.bind_mission_stage_run(plan.id, "understand", "run-understand")
        store.set_mission_stage_state(plan.id, "understand", "running")
        cancelled = []
        MissionRunner(store, stage_canceller=cancelled.append).cancel(plan.id)
        view = views.build_mission_view(store, plan.id)
        store.close()
        directory.cleanup()
        self.assertEqual(cancelled, ["run-understand"])
        self.assertEqual(view["state"], "CANCELLED")

    def test_a_read_model_can_never_launch_a_stage(self):
        from mission_runner import MissionRunnerError

        plan = _plan()
        directory = tempfile.TemporaryDirectory()
        store = SQLiteStore(Path(directory.name) / "runtime.db")
        with self.assertRaises(MissionRunnerError):
            MissionRunner(store).start(plan)
        store.close()
        directory.cleanup()

    def test_views_never_import_a_control_module(self):
        import ast

        for name in ("views", "render", "catalogs", "inspection"):
            tree = ast.parse((ROOT / f"{name}.py").read_text())
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    function = node.func
                    attribute = getattr(function, "attr", "")
                    self.assertNotIn(
                        attribute,
                        {"start", "admit_run", "reserve", "set_mission_state",
                         "create_mission", "record_decision"},
                        f"{name} must stay read-only",
                    )

    def test_the_cli_never_assumes_cursor(self):
        for name in ("potato.py", "views.py", "render.py", "catalogs.py",
                     "inspection.py"):
            source = (ROOT / name).read_text().casefold()
            self.assertNotIn("cursor", source, name)

    def test_a_dirty_workspace_is_refused_before_anything_is_spent(self):
        """Le refus arrive avant la compilation de la mission, pas en plein vol."""
        with tempfile.TemporaryDirectory() as workspace, \
                tempfile.TemporaryDirectory() as runtime:
            for command in (["git", "init", "-q"],
                            ["git", "config", "user.email", "t@example.com"],
                            ["git", "config", "user.name", "t"],
                            ["git", "commit", "-q", "--allow-empty", "-m", "base"]):
                subprocess.run(command, cwd=workspace, check=True,
                               capture_output=True)
            # Un fichier untracked est toléré : seule une modification suivie bloque.
            Path(workspace, "tracked.txt").write_text("base")
            subprocess.run(["git", "add", "tracked.txt"], cwd=workspace, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "tracked"], cwd=workspace,
                           check=True, capture_output=True)
            Path(workspace, "tracked.txt").write_text("dirty")
            import potato

            buffer = io.StringIO()
            with redirect_stdout(buffer):
                refusal = potato.run_mission_command([
                    "corrige ce defaut de cache et verifie la correction",
                    "--workspace", workspace, "--runtime-root", runtime,
                ])
            self.assertEqual(refusal["code"], "workspace_not_ready")
            self.assertIn("REFUSED workspace_not_ready", buffer.getvalue())
            self.assertFalse(Path(runtime, "governor.db").exists())

    def test_a_refused_stage_is_not_described_as_a_finished_one(self):
        plan = _plan()
        script = _Script({"understand": ANALYTIC,
                          "main": conclusion(execution="blocked",
                                             result="undetermined",
                                             why=("stage_not_started",),
                                             delivery_status="NOT_READY"),
                          "repair": conclusion(execution="blocked",
                                               result="undetermined",
                                               why=("stage_not_started",),
                                               delivery_status="NOT_READY")})
        store, directory = _drive(plan, script)
        try:
            view = views.build_mission_view(store, plan.id)
        finally:
            store.close()
            directory.cleanup()
        self.assertEqual(view["state"], "BLOCKED")
        self.assertIn("refused before it started", view["blocked"]["detail"])
        self.assertIn("stage_not_started", view["blocked"]["what_failed"]["criterion"])

    def test_run_reading_only_reads(self):
        """Le module de lecture n'appelle aucune écriture du plan de contrôle."""
        import ast

        tree = ast.parse((ROOT / "run_reading.py").read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                upper = node.value.upper()
                for verb in ("INSERT ", "UPDATE ", "DELETE ", "DROP ", "CREATE "):
                    self.assertNotIn(verb, upper, "run_reading must stay read-only")
            if isinstance(node, ast.Call):
                self.assertNotIn(getattr(node.func, "attr", ""),
                                 {"set_run_state", "append_event", "record_decision",
                                  "create_mission", "set_mission_state"})

    def test_a_pending_approval_stage_is_never_shown_as_running(self):
        plan = _plan()
        store, directory = _drive(plan, _Script({"understand": ANALYTIC,
                                                 "main": VERIFIED_UNDELIVERED}))
        try:
            view = views.build_mission_view(store, plan.id)
            deep = inspection.build_run_inspection(
                store, plan.id, report_loader=_loader({}))
        finally:
            store.close()
            directory.cleanup()
        states = {item["id"]: item["state"] for item in view["progress"]["stages"]}
        self.assertEqual(states["main"], "awaiting approval")
        deep_states = {item["id"]: item["state"]
                       for item in deep["execution"]["stages"]}
        self.assertEqual(deep_states["main"], "awaiting approval")
        # Ce qui a été dépensé et qui l'a produit restent visibles.
        self.assertEqual(view["budget"]["spent"], 2)
        self.assertEqual(view["models_used"][0]["profile_id"], "codex-default")

    def test_mission_mode_semantics_are_untouched(self):
        """Les verdicts restent ceux de `evaluate_stage`, pas ceux d'une vue."""
        from mission import evaluate_stage

        plan = _plan()
        stage = plan.stage("main")
        self.assertEqual(evaluate_stage(stage, VERIFIED), ("succeeded", None))
        self.assertEqual(evaluate_stage(stage, VERIFIED_UNDELIVERED),
                         ("pending_approval", "delivery_not_ready"))
        self.assertEqual(evaluate_stage(stage, ANALYTIC),
                         ("failed", "evidence_insufficient"))


if __name__ == "__main__":
    unittest.main()
