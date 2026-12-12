"""Adaptive Engineering : changer la stratégie, jamais l'autorité."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import ast
import json
import os
import subprocess
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from uuid import uuid4

import adaptive
from adaptive import (
    CONCLUDE, CONTINUE, LAUNCH_SPECIALIST, REPAIR as REPAIR_ACTION,
    RUN_SMALL_EXPERIMENT, STOP, VERIFY, Observation, decide, detect_triggers,
)
from adaptive_reading import (
    compose_adaptive_brief, hypotheses_from, open_questions_from,
)
from adaptive_runtime import AdaptiveController, workspace_index
from mission import (
    ADAPT, EXPLORE, MAIN, REPAIR, AdaptiveEnvelope, MissionBudget, StageResult,
    compile_mission,
)
from mission_runner import MissionOutcome, MissionRunner, StageExecution
from store import SQLiteStore

ROOT = Path(__file__).resolve().parent.parent
GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "potato", "GIT_AUTHOR_EMAIL": "potato@example.invalid",
    "GIT_COMMITTER_NAME": "potato", "GIT_COMMITTER_EMAIL": "potato@example.invalid",
}

ANALYTIC = {
    "status": "NOT_READY", "execution": "finished",
    "result": {"status": "not_verified", "why": ["no_required_business_verification"]},
    "delivery": {"applicable": False, "status": "NOT_READY", "why": []},
}
VERIFIED = {
    "status": "READY", "execution": "finished",
    "result": {"status": "verified",
               "why": ["all_required_business_verifications_passed"]},
    "delivery": {"applicable": True, "status": "READY", "why": []},
}


def brief(specialist_id, scope):
    return json.dumps({"specialist_id": specialist_id, "focus": f"what about {specialist_id}?",
                       "scope": list(scope)}, sort_keys=True)


def units(*pairs):
    return [{"id": name, "objective": brief(name, scope),
             "required_capabilities": ["read_workspace", "structured_output"],
             "preferred_profile": None, "write": False, "wave": 1, "required": False}
            for name, scope in pairs]


def assessment(specialist_id, verdict, *, for_=(), against=(), rationale="because",
               missing=()):
    return {"specialist_id": specialist_id,
            "hypothesis": f"the {specialist_id} axis explains the symptom",
            "verdict": verdict, "causal_rationale": rationale,
            "evidence_for": list(for_), "evidence_against": list(against),
            "missing_evidence": list(missing)}


def question(specialist_id, text, *, required=True, concept="",
             exhausted=True, why="the set arrives already decided"):
    return {"specialist_id": specialist_id, "question": text,
            "required_for_conclusion": required, "target_concept": concept,
            "evidence_needed": ["what settles it"],
            "current_scope_exhausted": exhausted,
            "why_current_axis_insufficient": why}


def swarm_findings(established=(), ruled_out=(), gaps=(), contradictions=(),
                   failed_required=(), assessments=(), open_questions=()):
    return {
        "established": [
            {"finding": text, "evidence": list(evidence),
             "specialists": list(owners), "status": "established"}
            for text, evidence, owners in established
        ],
        "unsupported": [],
        "ruled_out": [
            {"specialist_id": owner, "hypothesis": text, "evidence": list(evidence)}
            for owner, text, evidence in ruled_out
        ],
        "gaps": [
            {"specialist_id": owner, "gap": text, "required": required}
            for owner, text, required in gaps
        ],
        "contradictions": [
            {"specialist_id": owner, "contradiction": text, "evidence": []}
            for owner, text in contradictions
        ],
        "coverage": {"specialists": 3, "completed": 3, "failed": [],
                     "failed_required": list(failed_required)},
        "evidence_lineage": [],
        "causal_assessments": [dict(item) for item in assessments],
        "open_questions": [dict(item) for item in open_questions],
    }


def result(stage_id="explore", verdict="succeeded", cause=None,
           conclusion=None, findings=None, invocations=4):
    return StageResult(stage_id, f"run-{stage_id}", verdict, cause,
                       conclusion or ANALYTIC, invocations, (), findings or {})


class Harness(unittest.TestCase):
    """Un vrai store, un vrai plan figé, un dépôt réel : aucun fournisseur."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.repo = self.root / "repo"
        (self.repo / "orders").mkdir(parents=True)
        (self.repo / "api").mkdir(parents=True)
        (self.repo / "orders" / "window.py").write_text(
            "def window():\n    return None\n", encoding="utf-8")
        (self.repo / "orders" / "store.py").write_text(
            "import sqlite3\n", encoding="utf-8")
        (self.repo / "api" / "client.py").write_text(
            "import http.client\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        subprocess.run(["git", "add", "-A"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=self.repo,
                       check=True, env=GIT_ENV)
        self.store = SQLiteStore(self.root / "runtime.db")
        self.addCleanup(self.store.close)
        self.index = workspace_index(self.repo)

    def plan(self, *, write_intent=False, envelope=None, budget=12, reserve=2,
             specialists=(("persistence", ("orders/store.py",)),
                          ("external_api", ("api/client.py",)))):
        return compile_mission(
            mission_id=str(uuid4()), objective="why does the import fail",
            workspace=str(self.repo), base_commit="0" * 40,
            task_type="investigation" if not write_intent else "bug_fix",
            methodology="why" if not write_intent else "bug-fix",
            write_intent=write_intent,
            permissions=(["read_workspace"] if not write_intent else
                         ["read_workspace", "write_isolated_workspace",
                          "execute_commands", "write_code"]),
            budget=MissionBudget(budget, reserve),
            specialist_units=list(units(*specialists)) if specialists else (),
            adaptive=envelope or AdaptiveEnvelope(enabled=True),
        )

    def controller(self, plan, **overrides):
        self.store.create_mission(plan.id, plan.objective, plan.as_dict(),
                                  plan.digest, [s.id for s in plan.stages])
        return AdaptiveController(plan=plan, index=self.index, **overrides)


class TriggerRules(Harness):
    def test_a_clean_stage_with_no_open_question_triggers_nothing(self):
        plan = self.plan()
        controller = self.controller(plan)
        item = result(findings=swarm_findings(
            established=[("the import uses one connection", ["orders/store.py:1"],
                          ["persistence"])],
        ))
        decision = controller.after_stage(self.store, plan.stage(EXPLORE), item,
                                          [item], 4)
        # Une seule décision est possible ici : éviter le créneau réservé.
        self.assertEqual(decision.selected_action, CONCLUDE)
        self.assertEqual(decision.trigger, adaptive.SUFFICIENT_EVIDENCE)

    def test_without_a_reserved_slot_a_clean_stage_adapts_nothing(self):
        plan = self.plan(envelope=AdaptiveEnvelope(enabled=False))
        controller = self.controller(plan)
        item = result(findings=swarm_findings(
            established=[("a fact", ["orders/store.py:1"], ["persistence"])]))
        self.assertIsNone(
            controller.after_stage(self.store, plan.stage(EXPLORE), item, [item], 4)
        )
        self.assertEqual(self.store.list_adaptive_decisions(plan.id), [])

    def test_an_optional_gap_does_not_force_a_new_expense(self):
        plan = self.plan()
        controller = self.controller(plan)
        item = result(findings=swarm_findings(
            established=[("a fact", ["orders/store.py:1"], ["persistence"])],
            gaps=[("persistence", "some detail was not measured", False)],
        ))
        decision = controller.after_stage(self.store, plan.stage(EXPLORE), item,
                                          [item], 4)
        self.assertNotEqual(decision.selected_action, LAUNCH_SPECIALIST)
        self.assertEqual(decision.selected_action, CONCLUDE)


class StrategyChange(Harness):
    def refuted_observation(self):
        return result(findings=swarm_findings(
            ruled_out=[
                ("persistence", "the database drops the record",
                 ["orders/store.py:1"]),
                ("external_api", "the remote service returns an error",
                 ["api/client.py:1"]),
            ],
            gaps=[("external_api",
                   "the window computation in orders/window.py is outside my scope",
                   False)],
        ))

    def test_a_refuted_hypothesis_changes_the_next_action(self):
        plan = self.plan()
        controller = self.controller(plan)
        item = self.refuted_observation()
        decision = controller.after_stage(self.store, plan.stage(EXPLORE), item,
                                          [item], 4)
        self.assertEqual(decision.selected_action, LAUNCH_SPECIALIST)
        self.assertEqual(decision.trigger, adaptive.REQUIRED_RISK_UNCOVERED)
        self.assertEqual(decision.action_payload["scope"], ["orders/window.py"])

    def test_the_new_specialist_reads_material_the_plan_never_assigned(self):
        plan = self.plan()
        controller = self.controller(plan)
        item = self.refuted_observation()
        decision = controller.after_stage(self.store, plan.stage(EXPLORE), item,
                                          [item], 4)
        planned = {path for unit in controller.planned_units()
                   for path in unit["scope"]}
        self.assertTrue(set(decision.action_payload["scope"]).isdisjoint(planned))

    def test_the_same_scope_is_never_launched_twice(self):
        plan = self.plan()
        controller = self.controller(plan)
        item = self.refuted_observation()
        controller.after_stage(self.store, plan.stage(EXPLORE), item, [item], 4)
        second = controller.after_stage(
            self.store, plan.stage(ADAPT),
            result(stage_id=ADAPT, findings=item.findings), [item], 7,
        )
        self.assertNotEqual(second.selected_action, LAUNCH_SPECIALIST)
        self.assertIn(
            "already spent its adaptive specialist",
            " ".join(entry["why"] for entry in second.excluded_actions),
        )

    def test_material_already_covered_never_justifies_a_second_specialist(self):
        plan = self.plan(envelope=AdaptiveEnvelope(
            enabled=True, max_adaptive_specialists=2))
        controller = self.controller(plan)
        item = self.refuted_observation()
        controller.after_stage(self.store, plan.stage(EXPLORE), item, [item], 4)
        second = controller.after_stage(
            self.store, plan.stage(ADAPT),
            result(stage_id=ADAPT, findings=item.findings), [item], 7,
        )
        self.assertNotEqual(second.selected_action, LAUNCH_SPECIALIST)
        self.assertIn(
            "already in scope of a launched specialist",
            " ".join(entry["why"] for entry in second.excluded_actions),
        )

    def test_a_required_missing_evidence_without_new_material_acquires_context(self):
        plan = self.plan()
        controller = self.controller(plan)
        item = result(findings=swarm_findings(
            gaps=[("persistence", "the retry budget was never measured", True)],
        ))
        decision = controller.after_stage(self.store, plan.stage(EXPLORE), item,
                                          [item], 4)
        self.assertEqual(decision.trigger, adaptive.EVIDENCE_MISSING)
        self.assertEqual(decision.selected_action, adaptive.ACQUIRE_CONTEXT)

    def test_a_failed_verification_with_a_repair_open_repairs(self):
        plan = self.plan(write_intent=True, specialists=())
        controller = self.controller(plan)
        item = result(stage_id=MAIN, verdict="failed", cause="verification_failed",
                      conclusion=VERIFIED)
        observation = controller.observe(self.store, plan.stage(MAIN), item,
                                         [item], 5)
        decision = decide(observation, plan.adaptive, sequence=0)
        self.assertEqual(decision.trigger, adaptive.VERIFICATION_FAILED)
        self.assertEqual(decision.selected_action, REPAIR_ACTION)

    def test_a_repeated_failure_without_new_evidence_stops_the_loop(self):
        observation = Observation(
            mission_id="m", stage_id=ADAPT, verdict="failed",
            attempted_actions=(LAUNCH_SPECIALIST, LAUNCH_SPECIALIST),
            established_count=0, established_before=0,
            pending_stages=("main",), permissions=("read_workspace",),
        )
        self.assertEqual(detect_triggers(observation)[0], adaptive.REPEATED_FAILURE)
        decision = decide(observation, AdaptiveEnvelope(enabled=True), sequence=2)
        self.assertEqual(decision.selected_action, STOP)


class AuthorityAndBudget(Harness):
    def test_a_low_budget_protects_the_mandatory_verification(self):
        plan = self.plan(write_intent=True, specialists=())
        controller = self.controller(plan)
        item = result(stage_id="understand", invocations=9)
        observation = controller.observe(self.store, plan.stage("understand"),
                                         item, [item], 9)
        decision = decide(observation, plan.adaptive, sequence=0)
        self.assertEqual(decision.trigger, adaptive.BUDGET_LOW)
        self.assertEqual(decision.selected_action, VERIFY)

    def test_an_exhausted_budget_stops_before_any_optional_work(self):
        plan = self.plan(write_intent=True, specialists=())
        controller = self.controller(plan)
        item = result(stage_id="understand", invocations=12)
        observation = controller.observe(self.store, plan.stage("understand"),
                                         item, [item], 12)
        decision = decide(observation, plan.adaptive, sequence=0)
        self.assertEqual(decision.selected_action, STOP)
        self.assertIn("can no longer fund the mandatory verification",
                      " ".join(entry["why"] for entry in decision.excluded_actions))

    def test_an_adaptive_specialist_never_grows_the_permissions(self):
        plan = self.plan()
        controller = self.controller(plan)
        item = result(findings=swarm_findings(
            ruled_out=[("persistence", "the database drops it",
                        ["orders/store.py:1"])],
            gaps=[("persistence", "orders/window.py is outside my scope", False)],
        ))
        decision = controller.after_stage(self.store, plan.stage(EXPLORE), item,
                                          [item], 4)
        for unit in decision.action_payload["units"]:
            self.assertFalse(unit["write"])
            self.assertLessEqual(set(unit["required_capabilities"]),
                                 {"read_workspace", "structured_output"})
            self.assertLessEqual(set(unit["required_capabilities"]),
                                 set(plan.permissions) | {"structured_output"})
        self.assertEqual(decision.authority_snapshot["permissions"],
                         list(plan.permissions))

    def test_the_controller_never_names_the_model_of_a_new_invocation(self):
        plan = self.plan()
        controller = self.controller(plan)
        item = result(findings=swarm_findings(
            ruled_out=[("persistence", "no", ["orders/store.py:1"])],
            gaps=[("persistence", "orders/window.py is outside my scope", False)],
        ))
        decision = controller.after_stage(self.store, plan.stage(EXPLORE), item,
                                          [item], 4)
        for unit in decision.action_payload["units"]:
            self.assertIsNone(unit["preferred_profile"])

    def test_model_intelligence_selects_the_adaptive_specialist(self):
        from performance import PerformanceSnapshot
        from routing import IntelligenceRouter

        plan = self.plan()
        controller = self.controller(plan)
        item = result(findings=swarm_findings(
            ruled_out=[("persistence", "no", ["orders/store.py:1"])],
            gaps=[("persistence", "orders/window.py is outside my scope", False)],
        ))
        decision = controller.after_stage(self.store, plan.stage(EXPLORE), item,
                                          [item], 4)
        profiles = {
            "p-a": {"id": "p-a", "family": "alpha", "adapter": "adapter-alpha",
                    "model": "model-alpha",
                    "capabilities": {"read_workspace": "validated",
                                     "structured_output": "validated",
                                     "review": "validated"},
                    "options": {"available": True, "qualifications": {}}},
        }
        router = IntelligenceRouter(
            profiles=profiles, snapshot=PerformanceSnapshot.empty(),
        )
        compiled = router.plan_specialists(
            plan.objective, workspace=self.repo,
            units=decision.action_payload["units"], methodology="why",
        )
        self.assertEqual([unit.preferred_profile for unit in compiled.units], ["p-a"])

    def test_the_repair_ceiling_of_the_frozen_plan_is_unchanged(self):
        plan = self.plan(write_intent=True, specialists=())
        self.assertEqual([stage.id for stage in plan.stages].count(REPAIR), 1)
        adapt = plan.stage(ADAPT)
        self.assertFalse(adapt.write_intent)
        self.assertFalse(adapt.required)
        self.assertFalse(adapt.mandatory_verification)


class ExperimentRules(Harness):
    ENVELOPE = AdaptiveEnvelope(
        enabled=True,
        allowed_actions=("CONTINUE", "QUERY_MEMORY", "LAUNCH_SPECIALIST",
                         "RUN_SMALL_EXPERIMENT", "VERIFY", "CONCLUDE", "STOP"),
        experiments=({"id": "timing", "question": "does the window skip records?",
                      "outcomes": ["skipped", "kept"],
                      "changes": "refutes or supports the window hypothesis",
                      "command": ["python3", "-m", "unittest", "t"]},),
    )

    def observation(self, envelope_experiments=True, permissions=("read_workspace",
                                                                  "execute_commands")):
        return Observation(
            mission_id="m", stage_id=EXPLORE, verdict="succeeded",
            hypotheses=(adaptive.HypothesisState("persistence", "x", adaptive.REFUTED,
                                                 evidence_against=("a",)),),
            open_questions=(), findings={"ruled_out": [{"specialist_id": "a"}]},
            pending_stages=("adapt",), budget_remaining=6, verification_reserve=2,
            permissions=tuple(permissions),
        )

    def test_an_experiment_runs_only_when_it_discriminates_and_is_authorized(self):
        decision = decide(self.observation(), self.ENVELOPE, sequence=0)
        self.assertEqual(decision.selected_action, RUN_SMALL_EXPERIMENT)

    def test_an_experiment_without_a_declared_outcome_is_refused(self):
        envelope = AdaptiveEnvelope(
            enabled=True, allowed_actions=self.ENVELOPE.allowed_actions,
            experiments=({"id": "vague", "question": "is it slow?"},),
        )
        decision = decide(self.observation(), envelope, sequence=0)
        self.assertNotEqual(decision.selected_action, RUN_SMALL_EXPERIMENT)
        self.assertIn("declares its question", " ".join(
            entry["why"] for entry in decision.excluded_actions))

    def test_an_experiment_is_refused_without_the_right_to_execute_commands(self):
        decision = decide(self.observation(permissions=("read_workspace",)),
                          self.ENVELOPE, sequence=0)
        self.assertNotEqual(decision.selected_action, RUN_SMALL_EXPERIMENT)
        self.assertIn("never held the right to execute commands", " ".join(
            entry["why"] for entry in decision.excluded_actions))


class DurabilityRules(Harness):
    def observation_result(self):
        return result(findings=swarm_findings(
            ruled_out=[("persistence", "the database drops it",
                        ["orders/store.py:1"])],
            gaps=[("persistence", "orders/window.py is outside my scope", False)],
        ))

    def test_a_decision_is_persisted_with_its_excluded_alternatives(self):
        plan = self.plan()
        controller = self.controller(plan)
        item = self.observation_result()
        controller.after_stage(self.store, plan.stage(EXPLORE), item, [item], 4)
        rows = self.store.list_adaptive_decisions(plan.id)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["selected_action"], LAUNCH_SPECIALIST)
        self.assertTrue(rows[0]["rationale"])
        self.assertTrue(rows[0]["candidate_actions"])
        self.assertEqual(rows[0]["budget_before"], 8)
        self.assertIn("permissions", rows[0]["authority_snapshot"])

    def test_a_decision_is_immutable(self):
        plan = self.plan()
        controller = self.controller(plan)
        item = self.observation_result()
        controller.after_stage(self.store, plan.stage(EXPLORE), item, [item], 4)
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.connection.execute(
                "UPDATE adaptive_decisions SET selected_action = 'STOP'")

    def test_recovery_replays_the_same_decision(self):
        plan = self.plan()
        controller = self.controller(plan)
        item = self.observation_result()
        first = controller.after_stage(self.store, plan.stage(EXPLORE), item,
                                       [item], 4)
        revived = AdaptiveController(plan=plan, index=self.index)
        again = revived.after_stage(self.store, plan.stage(EXPLORE), item, [item], 4)
        self.assertEqual(again.decision_id, first.decision_id)
        self.assertEqual(again.selected_action, first.selected_action)
        self.assertEqual(again.action_payload, first.action_payload)

    def test_a_changed_observation_never_rewrites_a_decision_already_taken(self):
        plan = self.plan()
        controller = self.controller(plan)
        item = self.observation_result()
        first = controller.after_stage(self.store, plan.stage(EXPLORE), item,
                                       [item], 4)
        contradicting = result(findings=swarm_findings(
            established=[("everything is fine", ["orders/store.py:1"],
                          ["persistence"])]))
        again = AdaptiveController(plan=plan, index=self.index).after_stage(
            self.store, plan.stage(EXPLORE), contradicting, [contradicting], 4)
        self.assertEqual(again.selected_action, first.selected_action)
        self.assertEqual(len(self.store.list_adaptive_decisions(plan.id)), 1)

    def test_the_reserved_slot_only_opens_on_a_persisted_decision(self):
        plan = self.plan()
        controller = self.controller(plan)
        self.assertEqual(controller.adaptive_units(self.store), [])
        item = self.observation_result()
        controller.after_stage(self.store, plan.stage(EXPLORE), item, [item], 4)
        bound = controller.adaptive_units(self.store)
        self.assertEqual(len(bound), 1)
        self.assertTrue(bound[0]["id"].startswith("adaptive-"))


class MissionIntegration(Harness):
    def run_mission(self, plan, outcomes, controller=None):
        def stage_runner(plan_, stage, context):
            entry = outcomes[stage.id]
            return StageExecution(
                f"run-{stage.id}", entry[0], invocations=entry[1],
                profiles=({"role": stage.id, "profile_id": "p"},),
                findings=entry[2],
            )
        return MissionRunner(self.store, stage_runner=stage_runner,
                             adaptive=controller).start(plan)

    def test_the_conclusion_of_a_clean_mission_is_unchanged(self):
        plan = self.plan(envelope=AdaptiveEnvelope(enabled=False))
        findings = swarm_findings(
            established=[("a fact", ["orders/store.py:1"], ["persistence"])])
        outcome = self.run_mission(plan, {EXPLORE: (ANALYTIC, 4, findings)})
        self.assertEqual(outcome.status, "done")

        adaptive_plan = self.plan()
        controller = AdaptiveController(plan=adaptive_plan, index=self.index)
        self.store.create_mission(
            adaptive_plan.id, adaptive_plan.objective, adaptive_plan.as_dict(),
            adaptive_plan.digest, [s.id for s in adaptive_plan.stages])
        adapted = MissionRunner(
            self.store,
            stage_runner=lambda p, s, c: StageExecution(
                f"run-{s.id}", ANALYTIC, invocations=4, findings=findings),
            adaptive=controller,
        )._drive(adaptive_plan)
        self.assertEqual(adapted.status, outcome.status)

    def test_an_adaptive_specialist_really_runs_on_the_new_material(self):
        plan = self.plan()
        controller = AdaptiveController(plan=plan, index=self.index)
        self.store.create_mission(plan.id, plan.objective, plan.as_dict(),
                                  plan.digest, [s.id for s in plan.stages])
        seen = []

        def stage_runner(plan_, stage, context):
            seen.append((stage.id, tuple(
                unit["id"] for unit in (context.get("units") or ()))))
            if stage.id == EXPLORE:
                return StageExecution(
                    "run-explore", ANALYTIC, invocations=4,
                    findings=swarm_findings(
                        ruled_out=[("persistence", "not the database",
                                    ["orders/store.py:1"])],
                        gaps=[("persistence",
                               "orders/window.py is outside my scope", False)],
                    ))
            return StageExecution(
                "run-adapt", ANALYTIC, invocations=2,
                findings=swarm_findings(established=[
                    ("the window drops boundary records",
                     ["orders/window.py:2"], ["adaptive-orders-window-py-is-outside"]),
                ]))

        outcome = MissionRunner(self.store, stage_runner=stage_runner,
                                adaptive=controller)._drive(plan)
        self.assertEqual([item[0] for item in seen], [EXPLORE, ADAPT])
        self.assertTrue(seen[1][1])
        self.assertEqual(outcome.status, "done")

    def test_a_stop_decision_blocks_the_mission_honestly(self):
        plan = self.plan(budget=12, reserve=2)
        controller = AdaptiveController(plan=plan, index=self.index)
        self.store.create_mission(plan.id, plan.objective, plan.as_dict(),
                                  plan.digest, [s.id for s in plan.stages])
        findings = swarm_findings(
            gaps=[("persistence", "nothing measurable remains", True)])
        runner = MissionRunner(
            self.store,
            stage_runner=lambda p, s, c: StageExecution(
                f"run-{s.id}", ANALYTIC, invocations=12, findings=findings),
            adaptive=controller,
        )
        with mock.patch.object(
            adaptive, "LADDERS", {**adaptive.LADDERS, adaptive.BUDGET_LOW: (STOP,)}
        ):
            outcome = runner._drive(plan)
        self.assertEqual(outcome.status, "blocked")
        self.assertEqual(outcome.cause, "adaptive_stop")
        self.assertIn("trigger", outcome.detail)


class DisabledByDefault(Harness):
    """Une capacité qui n'a rien changé en réel ne s'exécute pas par défaut."""

    def test_a_default_mission_reserves_no_adaptive_stage(self):
        plan = compile_mission(
            mission_id=str(uuid4()), objective="why does the import fail",
            workspace=str(self.repo), base_commit="0" * 40,
            task_type="investigation", methodology="why", write_intent=False,
            permissions=["read_workspace"], budget=MissionBudget(12, 2),
            specialist_units=list(units(("persistence", ("orders/store.py",)),
                                        ("external_api", ("api/client.py",)))),
        )
        self.assertEqual([stage.id for stage in plan.stages], [EXPLORE])
        self.assertFalse(plan.adaptive.enabled)

    def test_a_default_mission_takes_no_adaptive_decision(self):
        plan = self.plan(envelope=AdaptiveEnvelope())
        controller = self.controller(plan)
        item = result(findings=swarm_findings(
            assessments=[assessment("persistence", "refuted",
                                    against=["orders/store.py:1"])],
            open_questions=[question("persistence", "which step decides?",
                                     concept="boundaries of the batch range")],
        ))
        self.assertIsNone(
            controller.after_stage(self.store, plan.stage(EXPLORE), item, [item], 4)
        )
        self.assertEqual(self.store.list_adaptive_decisions(plan.id), [])

    def test_memory_still_promotes_when_adaptation_is_disabled(self):
        from memory import MemoryScope, WorkspaceProbe
        from memory_store import MemoryStore

        probe = WorkspaceProbe(self.repo)
        store = MemoryStore(self.root / "memory.db")
        self.addCleanup(store.close)
        plan = self.plan(envelope=AdaptiveEnvelope())
        controller = AdaptiveController(
            plan=plan, memory=store, probe=probe,
            scope=MemoryScope(probe.repo_id(), str(self.repo)),
            index=self.index, known_paths=self.index,
        )
        item = result(findings=swarm_findings(
            established=[("the window drops boundary records",
                          ["orders/window.py:2"], ["persistence"])]))
        promotion = controller.promote(MissionOutcome("done"), (item,))
        self.assertTrue(promotion["promoted"])
        self.assertEqual(promotion["provider_calls"], 0)


class NoProviderInvolved(Harness):
    FORBIDDEN = {"runner", "admission", "program", "phase4"}

    def test_adaptive_modules_cannot_reach_a_provider(self):
        for name in ("adaptive.py", "adaptive_reading.py", "adaptive_runtime.py"):
            tree = ast.parse((ROOT / name).read_text(encoding="utf-8"))
            imported = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imported.update(alias.name.split(".")[0] for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imported.add(node.module.split(".")[0])
            self.assertEqual(imported & self.FORBIDDEN, set(), name)

    def test_taking_a_decision_invokes_no_provider(self):
        import runner

        plan = self.plan()
        controller = self.controller(plan)
        item = result(findings=swarm_findings(
            ruled_out=[("persistence", "no", ["orders/store.py:1"])],
            gaps=[("persistence", "orders/window.py is outside my scope", False)],
        ))
        with mock.patch.object(runner, "start") as launch:
            decision = controller.after_stage(self.store, plan.stage(EXPLORE),
                                              item, [item], 4)
        launch.assert_not_called()
        self.assertEqual(decision.provider_calls, 0)
        self.assertEqual(
            self.store.list_adaptive_decisions(plan.id)[0]["provider_calls"], 0)


class MemoryInsideAMission(Harness):
    def test_an_active_memory_is_labelled_as_verified_evidence(self):
        from memory import MemoryEntry, MemoryQuery, MemoryScope, WorkspaceProbe
        from memory_store import MemoryStore

        probe = WorkspaceProbe(self.repo)
        scope = MemoryScope(probe.repo_id(), str(self.repo))
        store = MemoryStore(self.root / "memory.db")
        self.addCleanup(store.close)
        head = probe.head()
        store.promote([MemoryEntry(
            kind="verified_finding", statement="the window drops boundary records",
            scope=scope, evidence_refs=("orders/window.py:2",), source_commit=head,
            tags={"paths": ["orders/window.py"], "components": ["persistence"]},
        )])
        lookup = store.search(MemoryQuery(scope=scope, components=("persistence",)),
                              probe=probe)
        self.assertEqual([item.as_dict()["label"] for item in lookup.used],
                         ["VERIFIED HISTORICAL EVIDENCE"])

    def test_a_stale_memory_is_never_used_as_an_established_fact(self):
        from memory import MemoryEntry, MemoryQuery, MemoryScope, WorkspaceProbe
        from memory_store import MemoryStore

        probe = WorkspaceProbe(self.repo)
        scope = MemoryScope(probe.repo_id(), str(self.repo))
        store = MemoryStore(self.root / "memory.db")
        self.addCleanup(store.close)
        store.promote([MemoryEntry(
            kind="verified_finding", statement="an old incident on the remote API",
            scope=scope, evidence_refs=("api/client.py:1",), source_commit="0" * 40,
            tags={"paths": ["api/client.py"], "components": ["external_api"]},
        )])
        lookup = store.search(MemoryQuery(scope=scope, components=("external_api",)),
                              probe=probe)
        self.assertEqual(lookup.used, ())
        self.assertEqual([item.validity for item in lookup.considered], ["stale"])
        brief = compose_adaptive_brief(
            Observation(
                mission_id="m", stage_id=EXPLORE,
                open_questions=(adaptive.OpenQuestion(
                    "q", "orders/window.py is outside my scope",
                    required_for_conclusion=True,
                    implicated_paths=("orders/window.py",)),),
            ),
            parent_objective="why", covered=("orders/store.py",),
        )
        self.assertEqual(brief["scope"], ["orders/window.py"])

    def test_a_mission_promotes_what_it_proved_without_any_new_call(self):
        import runner
        from memory import MemoryScope, WorkspaceProbe
        from memory_store import MemoryStore

        probe = WorkspaceProbe(self.repo)
        store = MemoryStore(self.root / "memory.db")
        self.addCleanup(store.close)
        plan = self.plan()
        controller = AdaptiveController(
            plan=plan, memory=store, probe=probe,
            scope=MemoryScope(probe.repo_id(), str(self.repo)),
            index=self.index, known_paths=self.index,
        )
        item = result(findings=swarm_findings(
            established=[("the window drops boundary records",
                          ["orders/window.py:2"], ["persistence"])]))
        with mock.patch.object(runner, "start") as launch:
            promotion = controller.promote(MissionOutcome("done"), (item,))
        launch.assert_not_called()
        self.assertEqual(promotion["provider_calls"], 0)
        self.assertIn("verified_finding",
                      {entry["kind"] for entry in promotion["promoted"]})


if __name__ == "__main__":
    unittest.main()


# ── Cause A : une constatation n'est pas une causalité ──────────────────────


class CausalAssessment(Harness):
    """Trouver des faits vrais dans un domaine ne rend pas ce domaine coupable."""

    def hypotheses(self, findings):
        return {item.hypothesis_id: item
                for item in hypotheses_from(findings, [
                    {"id": "persistence", "focus": "storage"},
                    {"id": "external_api", "focus": "remote"},
                ])}

    def test_findings_plus_refuted_causality_is_refuted(self):
        states = self.hypotheses(swarm_findings(
            established=[("the upsert is idempotent", ["orders/store.py:1"],
                          ["persistence"])],
            assessments=[assessment("persistence", "refuted",
                                    against=["orders/store.py:40"])],
        ))
        self.assertEqual(states["persistence"].status, adaptive.REFUTED)
        self.assertEqual(states["persistence"].domain_findings,
                         ("the upsert is idempotent",))
        self.assertEqual(states["persistence"].source, "causal_assessment")

    def test_positive_causal_evidence_is_supported(self):
        states = self.hypotheses(swarm_findings(
            assessments=[assessment("persistence", "supported",
                                    for_=["orders/store.py:41"])],
        ))
        self.assertEqual(states["persistence"].status, adaptive.SUPPORTED)

    def test_no_discriminating_evidence_is_unresolved(self):
        states = self.hypotheses(swarm_findings(
            established=[("the store opens a relative path",
                          ["orders/store.py:2"], ["persistence"])],
            assessments=[assessment("persistence", "unresolved",
                                    missing=["the production working directory"])],
        ))
        self.assertEqual(states["persistence"].status, adaptive.UNRESOLVED)
        self.assertEqual(states["persistence"].missing_evidence,
                         ("the production working directory",))

    def test_a_descriptive_finding_alone_never_supports_a_cause(self):
        states = self.hypotheses(swarm_findings(
            established=[("the lock exists and works", ["orders/store.py:3"],
                          ["persistence"]),
                         ("the client follows the cursor",
                          ["api/client.py:1"], ["external_api"])],
        ))
        self.assertEqual(states["persistence"].status, adaptive.OPEN)
        self.assertEqual(states["external_api"].status, adaptive.OPEN)
        self.assertEqual(states["persistence"].evidence_for, ())

    def test_a_claimed_support_without_evidence_is_downgraded(self):
        """Une sortie gelée d'avant le contrat épistémique se relit localement.

        Le verdict causal qu'elle portait était en réalité une lecture locale ;
        sans une seule preuve, elle reste une question ouverte.
        """
        from swarm_report import INSUFFICIENT, SpecialistOutput, reduce_outputs

        report = reduce_outputs([SpecialistOutput.from_payload(
            "persistence", "completed", False,
            {"findings": ["x"], "evidence": ["a.py:1"],
             "causal_assessment": {"hypothesis": "h", "verdict": "supported",
                                   "evidence_for": []}},
        )])
        assessment = report.local_assessments[0]
        self.assertEqual(assessment["relation_to_symptom"], INSUFFICIENT)
        # Et cette lecture reste locale : elle ne porte aucun statut global.
        self.assertEqual(assessment["scope"], "local")


# ── Cause B : une question peut viser un concept ────────────────────────────


class ConceptualOpenQuestions(Harness):
    def test_a_required_question_without_a_filename_is_recognised(self):
        # Le concept ne porte aucun nom de fichier du dépôt : c'est
        # exactement le cas qui n'était pas reconnu auparavant.
        concept = "boundaries of the batch time range"
        questions = open_questions_from(swarm_findings(open_questions=[
            question("persistence", "which step decides the set of rows?",
                     concept=concept),
        ]), self.index, ("orders/store.py",))
        self.assertEqual(len(questions), 1)
        self.assertTrue(questions[0].required_for_conclusion)
        self.assertEqual(questions[0].implicated_paths, ())
        self.assertEqual(questions[0].target_concept, concept)
        self.assertTrue(questions[0].conceptually_uncovered)

    def test_a_concept_with_an_exhausted_scope_can_trigger_an_adaptation(self):
        plan = self.plan()
        controller = self.controller(plan)
        item = result(findings=swarm_findings(
            assessments=[assessment("persistence", "refuted",
                                    against=["orders/store.py:1"]),
                         assessment("external_api", "refuted",
                                    against=["api/client.py:1"])],
            open_questions=[question(
                "external_api", "which step decides the set of rows?",
                concept="boundaries of the batch time range")],
        ))
        decision = controller.after_stage(self.store, plan.stage(EXPLORE), item,
                                          [item], 4)
        self.assertEqual(decision.trigger, adaptive.REQUIRED_RISK_UNCOVERED)
        self.assertEqual(decision.selected_action, LAUNCH_SPECIALIST)
        self.assertTrue(decision.strategy_changed)
        scope = decision.action_payload["scope"]
        self.assertTrue(scope)
        planned = {path for unit in controller.planned_units()
                   for path in unit["scope"]}
        self.assertTrue(set(scope).isdisjoint(planned))

    def test_an_optional_question_forces_no_new_expense(self):
        plan = self.plan()
        controller = self.controller(plan)
        item = result(findings=swarm_findings(
            established=[("a fact", ["orders/store.py:1"], ["persistence"])],
            open_questions=[question("persistence", "is the order stable?",
                                     required=False, concept="ordering")],
        ))
        decision = controller.after_stage(self.store, plan.stage(EXPLORE), item,
                                          [item], 4)
        self.assertNotEqual(decision.selected_action, LAUNCH_SPECIALIST)

    def test_the_same_concept_is_never_explored_twice(self):
        plan = self.plan(envelope=AdaptiveEnvelope(
            enabled=True, max_adaptive_specialists=2))
        controller = self.controller(plan)
        findings = swarm_findings(
            assessments=[assessment("persistence", "refuted",
                                    against=["orders/store.py:1"])],
            open_questions=[question("persistence", "which step decides?",
                                     concept="boundaries of the batch range")],
        )
        item = result(findings=findings)
        first = controller.after_stage(self.store, plan.stage(EXPLORE), item,
                                       [item], 4)
        self.assertEqual(first.selected_action, LAUNCH_SPECIALIST)
        second = controller.after_stage(
            self.store, plan.stage(ADAPT), result(stage_id=ADAPT, findings=findings),
            [item], 7,
        )
        self.assertNotEqual(second.selected_action, LAUNCH_SPECIALIST)
        self.assertIn(
            "no material of this repository remains outside the scope",
            " ".join(entry["why"] for entry in second.excluded_actions),
        )


# ── Le changement de stratégie est mesuré, pas supposé ──────────────────────


class StrategyChangeIsMeasured(Harness):
    def test_a_refuted_cause_makes_the_next_action_differ_from_the_baseline(self):
        plan = self.plan()
        controller = self.controller(plan)
        item = result(findings=swarm_findings(
            assessments=[assessment("persistence", "refuted",
                                    against=["orders/store.py:1"])],
            open_questions=[question("persistence", "which step decides?",
                                     concept="boundaries of the batch range")],
        ))
        decision = controller.after_stage(self.store, plan.stage(EXPLORE), item,
                                          [item], 4)
        self.assertEqual(decision.baseline_next_action, "conclude")
        self.assertNotEqual(decision.selected_action, decision.baseline_next_action)
        self.assertTrue(decision.strategy_changed)
        self.assertIn("never assigned", decision.change_reason)
        self.assertTrue(decision.expected_information_gain)

    def test_concluding_what_would_have_concluded_anyway_changes_nothing(self):
        plan = self.plan()
        controller = self.controller(plan)
        item = result(findings=swarm_findings(
            established=[("a fact", ["orders/store.py:1"], ["persistence"])]))
        decision = controller.after_stage(self.store, plan.stage(EXPLORE), item,
                                          [item], 4)
        self.assertEqual(decision.selected_action, CONCLUDE)
        self.assertEqual(decision.baseline_next_action, "conclude")
        self.assertFalse(decision.strategy_changed)
        self.assertIn("would have ended the same way", decision.change_reason)

    def test_the_baseline_ignores_the_reserved_adaptive_slot(self):
        plan = self.plan(write_intent=True, specialists=())
        controller = self.controller(plan)
        item = result(stage_id="understand")
        self.assertEqual(
            controller.baseline_next_action(plan.stage("understand"), [item]),
            MAIN,
        )

    def test_the_strategy_fields_survive_recovery(self):
        plan = self.plan()
        controller = self.controller(plan)
        item = result(findings=swarm_findings(
            assessments=[assessment("persistence", "refuted",
                                    against=["orders/store.py:1"])],
            open_questions=[question("persistence", "which step decides?",
                                     concept="boundaries of the batch range")],
        ))
        first = controller.after_stage(self.store, plan.stage(EXPLORE), item,
                                       [item], 4)
        again = AdaptiveController(plan=plan, index=self.index).after_stage(
            self.store, plan.stage(EXPLORE), item, [item], 4)
        self.assertEqual(again.strategy_changed, first.strategy_changed)
        self.assertEqual(again.baseline_next_action, first.baseline_next_action)
        self.assertEqual(again.change_reason, first.change_reason)
        self.assertEqual(
            self.store.list_adaptive_decisions(plan.id)[0]["strategy_changed"],
            first.strategy_changed,
        )
