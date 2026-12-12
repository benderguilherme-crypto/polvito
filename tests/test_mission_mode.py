"""Mission Mode : composer l'existant, sans relais humain et sans faux DONE."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

import mission
from mission import (
    MAIN, REPAIR, UNDERSTAND, MissionBudget, MissionError, MissionPlan,
    MissionStage, compile_mission, plan_from_dict,
)
from mission_runner import MissionOutcome, MissionRunner, StageExecution
from store import SQLiteStore

ROOT = Path(__file__).resolve().parent.parent


def conclusion(execution="finished", result="verified",
               why=("all_required_business_verifications_passed",),
               *, delivery_applicable=True, delivery_status="READY"):
    """Reproduit les trois axes de la conclusion existante, sans les simplifier."""
    status = "READY" if result == "verified" and delivery_status == "READY" \
        else "NOT_READY"
    return {
        "status": status,
        "execution": execution,
        "result": {"status": result, "why": list(why)},
        "delivery": {
            "applicable": delivery_applicable,
            "status": delivery_status if delivery_applicable else status,
            "why": [],
        },
    }


# Une analyse en lecture seule : rien à livrer.
ANALYTIC = conclusion(
    result="not_verified", why=("no_required_business_verification",),
    delivery_applicable=False,
)
# Un changement vérifié ET réellement livrable.
VERIFIED = conclusion()
# Le cas exact du run précédent : vérifié, mais non intégré au dépôt source.
VERIFIED_UNDELIVERED = conclusion(delivery_status="NOT_READY")
FAILED_CHECK = conclusion(
    execution="blocked", result="not_verified",
    why=("required_verification_failed_or_inapplicable",),
    delivery_status="BLOCKED",
)


def _plan(task_type="bug_fix", methodology="bug-fix", write_intent=True,
          budget=10, reserve=1, approval=False, repair=True):
    return compile_mission(
        mission_id=str(uuid4()), objective="corrige ce défaut",
        workspace="/tmp/fixture", base_commit="0" * 40, task_type=task_type,
        methodology=methodology, write_intent=write_intent,
        permissions=["read_workspace"] if not write_intent else
        ["read_workspace", "write_isolated_workspace"],
        budget=MissionBudget(total_invocations=budget, verification_reserve=reserve),
        approval_required=approval, repair_enabled=repair,
    )


class Script:
    """Plan de contrôle simulé : aucune invocation fournisseur."""

    def __init__(self, outcomes, *, invocations=1):
        self.outcomes = dict(outcomes)
        self.invocations = invocations
        self.calls = []
        self.resumed = []

    def run(self, plan, stage, context):
        self.calls.append((stage.id, tuple(context.get("facts", ()))))
        entry = self.outcomes[stage.id]
        if callable(entry):
            entry = entry(plan, stage, context)
        if isinstance(entry, StageExecution):
            return entry
        return StageExecution(
            f"run-{stage.id}", entry, invocations=self.invocations,
            profiles=({"role": stage.id, "profile_id": f"profile-{stage.id}"},),
        )

    def resume(self, plan, stage, run_id):
        self.resumed.append((stage.id, run_id))
        entry = self.outcomes[stage.id]
        return StageExecution(run_id, entry, invocations=0)


class MissionPlanTests(unittest.TestCase):
    """Le plan est figé, versionné et se relit après un crash."""

    def test_an_analysis_is_one_stage_and_claims_no_delivery(self):
        plan = _plan("investigation", "figure-it-out", write_intent=False)
        self.assertEqual([stage.id for stage in plan.stages], [MAIN])
        self.assertFalse(plan.stages[0].mandatory_verification)
        self.assertFalse(plan.stages[0].write_intent)

    def test_a_writing_mission_composes_understand_implement_repair(self):
        plan = _plan()
        self.assertEqual([stage.id for stage in plan.stages],
                         [UNDERSTAND, MAIN, REPAIR])
        self.assertTrue(plan.stage(MAIN).mandatory_verification)
        self.assertFalse(plan.stage(REPAIR).required)

    def test_the_plan_is_digested_and_round_trips(self):
        plan = _plan()
        restored = plan_from_dict(plan.as_dict())
        self.assertEqual(restored, plan)
        self.assertEqual(restored.digest, plan.digest)
        self.assertTrue(plan.digest.startswith("sha256:"))

    def test_a_budget_that_cannot_fund_its_stages_is_refused_at_plan_time(self):
        with self.assertRaises(MissionError):
            _plan(budget=3, reserve=2)

    def test_an_unknown_runtime_fact_is_refused(self):
        with self.assertRaises(MissionError):
            MissionStage(id="x", methodology="m", task_type="t", write_intent=False,
                         objective="o", entry_facts=("the_model_felt_confident",))


class MissionCompositionTests(unittest.TestCase):
    """Les méthodologies existantes s'enchaînent sans relais humain."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.store = SQLiteStore(Path(self.directory.name) / "runtime.db")

    def tearDown(self):
        self.store.close()
        self.directory.cleanup()

    def _run(self, plan, script, **kwargs):
        return MissionRunner(self.store, stage_runner=script.run,
                             stage_resumer=script.resume, **kwargs).start(plan)

    def test_analysis_mission_reaches_done_without_delivery(self):
        plan = _plan("investigation", "figure-it-out", write_intent=False)
        script = Script({MAIN: ANALYTIC})
        outcome = self._run(plan, script)
        self.assertEqual(outcome.status, mission.DONE)
        self.assertFalse(outcome.detail["delivery_applicable"])
        self.assertEqual([call[0] for call in script.calls], [MAIN])

    def test_bugfix_mission_chains_investigation_then_implementation(self):
        plan = _plan()
        script = Script({UNDERSTAND: ANALYTIC, MAIN: VERIFIED})
        outcome = self._run(plan, script)
        self.assertEqual(outcome.status, mission.DONE)
        self.assertEqual([call[0] for call in script.calls], [UNDERSTAND, MAIN])
        # L'étape d'implémentation a reçu le fait établi en amont.
        self.assertIn(mission.CAUSE_ESTABLISHED, dict(script.calls)[MAIN])

    def test_a_failed_verification_triggers_exactly_one_repair(self):
        plan = _plan()
        script = Script({UNDERSTAND: ANALYTIC, MAIN: FAILED_CHECK, REPAIR: VERIFIED})
        outcome = self._run(plan, script)
        self.assertEqual(outcome.status, mission.DONE)
        self.assertEqual([call[0] for call in script.calls],
                         [UNDERSTAND, MAIN, REPAIR])

    def test_a_failed_repair_blocks_instead_of_looping(self):
        plan = _plan()
        script = Script({UNDERSTAND: ANALYTIC, MAIN: FAILED_CHECK, REPAIR: FAILED_CHECK})
        outcome = self._run(plan, script)
        self.assertEqual(outcome.status, mission.BLOCKED)
        self.assertEqual(outcome.cause, mission.VERIFICATION_FAILED)
        self.assertEqual([call[0] for call in script.calls].count(REPAIR), 1)

    def test_repair_is_skipped_when_the_verification_passed(self):
        plan = _plan()
        script = Script({UNDERSTAND: ANALYTIC, MAIN: VERIFIED, REPAIR: VERIFIED})
        self._run(plan, script)
        self.assertNotIn(REPAIR, [call[0] for call in script.calls])

    def test_a_methodology_without_repair_blocks_on_its_failure(self):
        plan = _plan("feature", "feature", repair=True)
        self.assertEqual([stage.id for stage in plan.stages],
                         [UNDERSTAND, MAIN, REPAIR])
        design = _plan("architecture", "architect", write_intent=False)
        script = Script({MAIN: FAILED_CHECK})
        outcome = self._run(design, script)
        self.assertEqual(outcome.status, mission.BLOCKED)
        self.assertEqual(outcome.cause, mission.VERIFICATION_FAILED)


class TerminalOutcomeTests(unittest.TestCase):
    """Trois issues seulement, et jamais un faux DONE."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.store = SQLiteStore(Path(self.directory.name) / "runtime.db")

    def tearDown(self):
        self.store.close()
        self.directory.cleanup()

    def _run(self, plan, script, **kwargs):
        return MissionRunner(self.store, stage_runner=script.run,
                             stage_resumer=script.resume, **kwargs).start(plan)

    def test_done_is_impossible_when_a_mandatory_verification_fails(self):
        plan = _plan(repair=False)
        script = Script({UNDERSTAND: ANALYTIC, MAIN: FAILED_CHECK})
        outcome = self._run(plan, script)
        self.assertEqual(outcome.status, mission.BLOCKED)
        self.assertNotEqual(outcome.status, mission.DONE)

    def test_an_unverified_write_is_evidence_insufficient_not_done(self):
        plan = _plan(repair=False)
        unverified = conclusion(
            result="not_verified", why=("no_required_business_verification",),
            delivery_status="NOT_READY",
        )
        script = Script({UNDERSTAND: ANALYTIC, MAIN: unverified})
        outcome = self._run(plan, script)
        self.assertEqual(outcome.status, mission.BLOCKED)
        self.assertEqual(outcome.cause, mission.EVIDENCE_INSUFFICIENT)

    def test_a_provider_outage_is_not_a_task_quality_failure(self):
        plan = _plan("investigation", "figure-it-out", write_intent=False)
        script = Script({MAIN: StageExecution(
            "run-main", conclusion(execution="blocked", result="undetermined",
                                   why=("run_is_not_terminal",)),
            errors=("provider_unavailable",),
        )})
        outcome = self._run(plan, script)
        self.assertEqual(outcome.cause, mission.PROVIDER_UNAVAILABLE)
        self.assertNotEqual(outcome.cause, mission.IMPLEMENTATION_FAILED)

    def test_a_policy_refusal_is_reported_as_such(self):
        plan = _plan("investigation", "figure-it-out", write_intent=False)
        script = Script({MAIN: StageExecution(
            "run-main", conclusion(execution="blocked", result="undetermined",
                                   why=("run_is_not_terminal",)),
            errors=("permission_denied: capabilities are not validated",),
        )})
        self.assertEqual(self._run(plan, script).cause, mission.POLICY_DENIED)

    def test_every_block_cause_is_part_of_the_closed_vocabulary(self):
        plan = _plan(repair=False)
        script = Script({UNDERSTAND: ANALYTIC, MAIN: FAILED_CHECK})
        outcome = self._run(plan, script)
        self.assertIn(outcome.cause, mission.BLOCK_CAUSES)
        self.assertIn(outcome.status, mission.TERMINAL_OUTCOMES)


class ApprovalTests(unittest.TestCase):
    """Mission Mode ne veut pas dire « tout automatique quoi qu'il arrive »."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.store = SQLiteStore(Path(self.directory.name) / "runtime.db")

    def tearDown(self):
        self.store.close()
        self.directory.cleanup()

    def test_a_write_stage_under_approval_stops_before_launching(self):
        plan = _plan(approval=True)
        script = Script({UNDERSTAND: ANALYTIC, MAIN: VERIFIED})
        outcome = MissionRunner(
            self.store, stage_runner=script.run, stage_resumer=script.resume
        ).start(plan)
        self.assertEqual(outcome.status, mission.NEEDS_APPROVAL)
        self.assertEqual(outcome.cause, mission.APPROVAL_REQUIRED)
        self.assertNotIn(MAIN, [call[0] for call in script.calls])
        for key in ("action", "why", "expected_effects", "resume_with"):
            self.assertIn(key, outcome.detail)

    def test_resume_after_approval_continues_the_same_mission(self):
        plan = _plan(approval=True)
        script = Script({UNDERSTAND: ANALYTIC, MAIN: VERIFIED})
        MissionRunner(self.store, stage_runner=script.run,
                      stage_resumer=script.resume).start(plan)
        outcome = MissionRunner(
            self.store, stage_runner=script.run, stage_resumer=script.resume,
            approvals=[MAIN],
        ).resume(plan.id)
        self.assertEqual(outcome.status, mission.DONE)
        # L'analyse déjà faite n'est pas refaite.
        self.assertEqual([call[0] for call in script.calls], [UNDERSTAND, MAIN])


class BudgetTests(unittest.TestCase):
    """Le budget est alloué avant l'exécution, la vérification reste finançable."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.store = SQLiteStore(Path(self.directory.name) / "runtime.db")

    def tearDown(self):
        self.store.close()
        self.directory.cleanup()

    def test_exploration_cannot_eat_the_verification_reserve(self):
        plan = _plan(budget=6, reserve=1, repair=False)
        script = Script({UNDERSTAND: ANALYTIC, MAIN: VERIFIED}, invocations=5)
        outcome = MissionRunner(
            self.store, stage_runner=script.run, stage_resumer=script.resume
        ).start(plan)
        self.assertEqual(outcome.status, mission.BLOCKED)
        self.assertEqual(outcome.cause, mission.BUDGET_EXHAUSTED)
        # Le refus tombe avant le lancement de l'étape coûteuse.
        self.assertEqual([call[0] for call in script.calls], [UNDERSTAND])
        self.assertEqual(outcome.detail["stage_id"], MAIN)

    def test_a_mission_that_fits_its_envelope_runs_to_the_end(self):
        plan = _plan(budget=10, reserve=1, repair=False)
        script = Script({UNDERSTAND: ANALYTIC, MAIN: VERIFIED}, invocations=2)
        outcome = MissionRunner(
            self.store, stage_runner=script.run, stage_resumer=script.resume
        ).start(plan)
        self.assertEqual(outcome.status, mission.DONE)
        self.assertEqual(outcome.invocations, 4)


class RecoveryTests(unittest.TestCase):
    """Une reprise ne rejoue jamais une action déjà autoritative."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.store = SQLiteStore(Path(self.directory.name) / "runtime.db")

    def tearDown(self):
        self.store.close()
        self.directory.cleanup()

    def test_a_crash_between_writer_and_verification_resumes_the_same_run(self):
        plan = _plan(repair=False)
        crashing = Script({UNDERSTAND: ANALYTIC, MAIN: VERIFIED})

        def explode(plan_, stage, context):
            crashing.calls.append((stage.id, ()))
            self.store.bind_mission_stage_run(plan_.id, stage.id, "run-main")
            raise RuntimeError("process died after the writer")

        crashing.outcomes[MAIN] = None
        runner = MissionRunner(
            self.store,
            stage_runner=lambda p, s, c: explode(p, s, c) if s.id == MAIN
            else crashing.run(p, s, c),
            stage_resumer=crashing.resume,
        )
        with self.assertRaises(RuntimeError):
            runner.start(plan)

        resumed = Script({UNDERSTAND: ANALYTIC, MAIN: VERIFIED})
        outcome = MissionRunner(
            self.store, stage_runner=resumed.run, stage_resumer=resumed.resume
        ).resume(plan.id)
        self.assertEqual(outcome.status, mission.DONE)
        # L'écriture n'est pas relancée : le run existant est repris.
        self.assertNotIn(MAIN, [call[0] for call in resumed.calls])
        self.assertEqual(resumed.resumed, [(MAIN, "run-main")])

    def test_a_bound_run_cannot_be_replaced_by_a_second_one(self):
        plan = _plan()
        self.store.create_mission(plan.id, plan.objective, plan.as_dict(),
                                  plan.digest, [s.id for s in plan.stages])
        self.store.bind_mission_stage_run(plan.id, MAIN, "run-one")
        with self.assertRaises(Exception):
            self.store.bind_mission_stage_run(plan.id, MAIN, "run-two")

    def test_a_crash_after_review_leaves_exactly_one_repair(self):
        plan = _plan()
        first = Script({UNDERSTAND: ANALYTIC, MAIN: FAILED_CHECK, REPAIR: VERIFIED})

        def stop_before_repair(plan_, stage, context):
            if stage.id == REPAIR:
                raise RuntimeError("process died before the repair")
            return first.run(plan_, stage, context)

        runner = MissionRunner(self.store, stage_runner=stop_before_repair,
                               stage_resumer=first.resume)
        with self.assertRaises(RuntimeError):
            runner.start(plan)
        second = Script({UNDERSTAND: ANALYTIC, MAIN: FAILED_CHECK, REPAIR: VERIFIED})
        outcome = MissionRunner(
            self.store, stage_runner=second.run, stage_resumer=second.resume
        ).resume(plan.id)
        self.assertEqual(outcome.status, mission.DONE)
        self.assertEqual([call[0] for call in second.calls], [REPAIR])

    def test_the_frozen_plan_cannot_be_rewritten(self):
        plan = _plan()
        self.store.create_mission(plan.id, plan.objective, plan.as_dict(),
                                  plan.digest, [s.id for s in plan.stages])
        with self.assertRaises(Exception):
            self.store.connection.execute(
                "UPDATE missions SET plan_json = '{}' WHERE id = ?", (plan.id,)
            )

    def test_cancel_keeps_the_mission_terminal_and_readable(self):
        plan = _plan()
        script = Script({UNDERSTAND: ANALYTIC})
        runner = MissionRunner(self.store, stage_runner=script.run,
                               stage_resumer=script.resume)
        self.store.create_mission(plan.id, plan.objective, plan.as_dict(),
                                  plan.digest, [s.id for s in plan.stages])
        outcome = runner.cancel(plan.id)
        self.assertEqual(outcome.cause, "cancelled")
        self.assertEqual(runner.status(plan.id)["state"], "cancelled")
        self.assertEqual(runner.resume(plan.id).cause, "cancelled")


class StatusTests(unittest.TestCase):
    """`status` reflète le store réel, pas une vue calculée à côté."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.store = SQLiteStore(Path(self.directory.name) / "runtime.db")

    def tearDown(self):
        self.store.close()
        self.directory.cleanup()

    def test_status_shows_objective_stages_budget_profiles_and_verdict(self):
        plan = _plan(repair=False)
        script = Script({UNDERSTAND: ANALYTIC, MAIN: VERIFIED}, invocations=2)
        runner = MissionRunner(self.store, stage_runner=script.run,
                               stage_resumer=script.resume)
        runner.start(plan)
        status = runner.status(plan.id)
        self.assertEqual(status["objective"], plan.objective)
        self.assertEqual(status["state"], "done")
        self.assertEqual(status["completed_stages"], [UNDERSTAND, MAIN])
        self.assertEqual(status["budget"], {
            "total": 10, "verification_reserve": 1, "spent": 4, "remaining": 6,
        })
        self.assertEqual(
            [item["profile_id"] for item in status["profiles"]],
            ["profile-understand", "profile-main"],
        )
        self.assertEqual(status["last_verdict"]["stage_id"], MAIN)
        self.assertTrue(status["last_verdict"]["succeeded"])
        self.assertEqual(status["outcome"]["status"], mission.DONE)
        self.assertIsNone(status["current_stage"])

    def test_status_reads_a_mission_written_by_another_process(self):
        plan = _plan()
        self.store.create_mission(plan.id, plan.objective, plan.as_dict(),
                                  plan.digest, [s.id for s in plan.stages])
        with SQLiteStore(Path(self.directory.name) / "runtime.db") as other:
            status = MissionRunner(other, stage_runner=lambda *a: None).status(plan.id)
        self.assertEqual(status["current_stage"], UNDERSTAND)
        self.assertEqual(status["budget"]["spent"], 0)


class MissionPurityTests(unittest.TestCase):
    FORBIDDEN = ("claude", "codex", "grok", "openai", "anthropic", "xai", "cursor",
                 "gpt", "gemini", "deepseek", "llama", "mistral")

    def test_mission_mode_names_no_provider(self):
        for name in ("mission.py", "mission_runner.py"):
            text = (ROOT / name).read_text(encoding="utf-8").lower()
            for marker in self.FORBIDDEN:
                self.assertNotIn(marker, text, f"{name} mentions {marker}")


class PermissionAndSelectionTests(unittest.TestCase):
    """L'autorité reste au-dessus de la mission, et les rôles se différencient."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.store = SQLiteStore(Path(self.directory.name) / "runtime.db")

    def tearDown(self):
        self.store.close()
        self.directory.cleanup()

    def test_an_insufficient_permission_blocks_without_launching_anything_else(self):
        plan = _plan(repair=False)
        launched = []

        def refuse(plan_, stage, context):
            launched.append(stage.id)
            if stage.id == UNDERSTAND:
                return StageExecution("run-understand", ANALYTIC, invocations=1)
            return StageExecution(
                "run-main",
                conclusion(execution="blocked", result="undetermined",
                           why=("run_is_not_terminal",), delivery_status="BLOCKED"),
                errors=("permission_denied: capabilities are not validated",),
                invocations=0,
            )

        outcome = MissionRunner(self.store, stage_runner=refuse).start(plan)
        self.assertEqual(outcome.status, mission.BLOCKED)
        self.assertEqual(outcome.cause, mission.POLICY_DENIED)
        self.assertEqual(launched, [UNDERSTAND, MAIN])

    def test_a_mission_never_widens_the_permissions_it_declared(self):
        readonly = _plan("investigation", "figure-it-out", write_intent=False)
        self.assertEqual(readonly.permissions, ("read_workspace",))
        self.assertFalse(any(stage.write_intent for stage in readonly.stages))
        writing = _plan()
        self.assertNotIn("write_isolated_workspace", readonly.permissions)
        self.assertIn("write_isolated_workspace", writing.permissions)
        # L'étape de compréhension d'une mission écrivante reste en lecture.
        self.assertFalse(writing.stage(UNDERSTAND).write_intent)

    def test_different_execution_roles_can_select_different_profiles(self):
        from performance import PerformanceSnapshot
        from selection import select_profile_for_role

        inventory = {
            item["id"]: item for item in (
                {"id": "profile-one", "adapter": "a", "model": "m", "family": "f-one",
                 "auth_ref": "r", "options": {"available": True,
                                              "qualifications": {"reviewer": 0.5,
                                                                 "writer": 0.5}},
                 "capabilities": {"read_workspace": "validated"}},
                {"id": "profile-two", "adapter": "a", "model": "m", "family": "f-two",
                 "auth_ref": "r", "options": {"available": True,
                                              "qualifications": {"reviewer": 0.5,
                                                                 "writer": 0.5}},
                 "capabilities": {"read_workspace": "validated"}},
            )
        }
        entries = []
        for profile_id, role, ok in (("profile-one", "reviewer", 38),
                                     ("profile-two", "reviewer", 18),
                                     ("profile-one", "writer", 18),
                                     ("profile-two", "writer", 38)):
            entries.append({
                "profile_id": profile_id, "provider_id": "p", "dimension": "role",
                "key": role, "sample_count": 40, "success_count": ok,
                "task_failure_count": 40 - ok, "infra_failure_count": 0,
                "success_rate": ok / 40, "mean_duration_seconds": 1.0,
                "status": "measured", "provenance": {"record_count": 40},
            })
        snapshot = PerformanceSnapshot({"min_samples": 3, "qualifications": entries})
        picked = {
            role: select_profile_for_role(
                inventory, role=role, required_capabilities={"read_workspace"},
                evidence_keys=(("role", role),), declared_key=role,
                snapshot=snapshot,
            ).selected
            for role in ("reviewer", "writer")
        }
        self.assertEqual(picked, {"reviewer": "profile-one", "writer": "profile-two"})


class CancelTests(unittest.TestCase):
    """Annuler une mission passe par l'annulation sûre déjà en place."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.store = SQLiteStore(Path(self.directory.name) / "runtime.db")

    def tearDown(self):
        self.store.close()
        self.directory.cleanup()

    def test_cancel_delegates_to_the_existing_run_cancellation(self):
        plan = _plan()
        self.store.create_mission(plan.id, plan.objective, plan.as_dict(),
                                  plan.digest, [s.id for s in plan.stages])
        self.store.bind_mission_stage_run(plan.id, UNDERSTAND, "run-understand")
        cancelled = []
        runner = MissionRunner(
            self.store, stage_runner=lambda *a: None,
            stage_canceller=cancelled.append,
        )
        outcome = runner.cancel(plan.id)
        self.assertEqual(cancelled, ["run-understand"])
        self.assertEqual(outcome.detail["cancelled_runs"], ["run-understand"])
        self.assertEqual(runner.status(plan.id)["state"], "cancelled")

    def test_cancel_without_a_launched_run_cancels_nothing(self):
        plan = _plan()
        self.store.create_mission(plan.id, plan.objective, plan.as_dict(),
                                  plan.digest, [s.id for s in plan.stages])
        cancelled = []
        runner = MissionRunner(
            self.store, stage_runner=lambda *a: None,
            stage_canceller=cancelled.append,
        )
        runner.cancel(plan.id)
        self.assertEqual(cancelled, [])


class DeliverySemanticsTests(unittest.TestCase):
    """La conclusion existante reste l'autorité, sur ses trois axes."""

    # Conclusion exacte du run réel qui avait produit un faux DONE.
    REAL_RUN = {
        "delivery": {
            "applicable": True,
            "status": "NOT_READY",
            "why": ["frozen_methodology_produces_a_change_to_deliver",
                    "run_has_no_applicable_ready_decision"],
        },
        "execution": "finished",
        "result": {"status": "verified",
                   "why": ["all_required_business_verifications_passed"]},
        "status": "NOT_READY",
        "why": ["run_has_no_applicable_ready_decision"],
    }

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.store = SQLiteStore(Path(self.directory.name) / "runtime.db")

    def tearDown(self):
        self.store.close()
        self.directory.cleanup()

    def _run(self, plan, script, **kwargs):
        return MissionRunner(self.store, stage_runner=script.run,
                             stage_resumer=script.resume, **kwargs).start(plan)

    def test_the_previous_run_conclusion_no_longer_produces_done(self):
        stage = MissionStage(id=MAIN, methodology="bug-fix", task_type="bug_fix",
                             write_intent=True, objective="o",
                             mandatory_verification=True)
        verdict, cause = mission.evaluate_stage(stage, self.REAL_RUN)
        self.assertEqual(verdict, mission.PENDING_APPROVAL)
        self.assertEqual(cause, mission.DELIVERY_NOT_READY)
        self.assertNotEqual(verdict, mission.SUCCEEDED)

    def test_a_verified_but_undelivered_change_needs_approval(self):
        plan = _plan(repair=False)
        script = Script({UNDERSTAND: ANALYTIC, MAIN: self.REAL_RUN})
        outcome = self._run(plan, script)
        self.assertEqual(outcome.status, mission.NEEDS_APPROVAL)
        self.assertEqual(outcome.cause, mission.DELIVERY_NOT_READY)
        for key in ("ready", "missing_action", "why_potato_stops", "resume_with",
                    "delivery_status", "delivery_why"):
            self.assertIn(key, outcome.detail)
        self.assertEqual(outcome.detail["delivery_status"], "NOT_READY")

    def test_a_verified_readonly_analysis_is_done(self):
        plan = _plan("investigation", "figure-it-out", write_intent=False)
        outcome = self._run(plan, Script({MAIN: ANALYTIC}))
        self.assertEqual(outcome.status, mission.DONE)
        self.assertFalse(outcome.detail["delivery_applicable"])

    def test_a_change_that_is_really_deliverable_is_done(self):
        plan = _plan(repair=False)
        outcome = self._run(plan, Script({UNDERSTAND: ANALYTIC, MAIN: VERIFIED}))
        self.assertEqual(outcome.status, mission.DONE)

    def test_an_unknown_delivery_applicability_never_claims_done(self):
        stage = MissionStage(id=MAIN, methodology="m", task_type="t",
                             write_intent=True, objective="o",
                             mandatory_verification=True)
        verdict, cause = mission.evaluate_stage(stage, conclusion(
            delivery_applicable="unknown", delivery_status="NOT_READY"
        ))
        self.assertEqual(verdict, mission.FAILED)
        self.assertEqual(cause, mission.DELIVERY_UNKNOWN)

    def test_resume_after_the_human_delivers_completes_the_mission(self):
        plan = _plan(repair=False)
        script = Script({UNDERSTAND: ANALYTIC, MAIN: self.REAL_RUN})
        held = self._run(plan, script)
        self.assertEqual(held.status, mission.NEEDS_APPROVAL)
        # Le run est relu : l'humain a intégré, la livraison devient prête.
        delivered = Script({UNDERSTAND: ANALYTIC, MAIN: VERIFIED})
        outcome = MissionRunner(
            self.store, stage_runner=delivered.run, stage_resumer=delivered.resume
        ).resume(plan.id)
        self.assertEqual(outcome.status, mission.DONE)
        # L'écriture n'est pas refaite : le run existant est relu.
        self.assertEqual([call[0] for call in delivered.calls], [])
        self.assertEqual(delivered.resumed, [(MAIN, "run-main")])

    def test_resume_after_potato_apply_completes_the_mission(self):
        # Réel, mission a3f375a8 : la conclusion du run reste NOT_READY après
        # `potato apply` ; seule la livraison enregistrée dit que c'est intégré.
        from types import SimpleNamespace
        from unittest import mock

        plan = _plan(repair=False)
        held = self._run(plan, Script({UNDERSTAND: ANALYTIC, MAIN: self.REAL_RUN}))
        self.assertEqual(held.status, mission.NEEDS_APPROVAL)
        self.assertIn("potato apply run-main --check", held.detail["resume_with"])
        self.assertIn(f"potato resume {plan.id}", held.detail["resume_with"])
        again = Script({UNDERSTAND: ANALYTIC, MAIN: self.REAL_RUN})
        # Sans livraison enregistrée, la reprise attend toujours l'humain.
        still = MissionRunner(self.store, stage_runner=again.run,
                              stage_resumer=again.resume).resume(plan.id)
        self.assertEqual(still.status, mission.NEEDS_APPROVAL)
        applied = [SimpleNamespace(event_type="delivery.applied", payload={"files": {}})]
        with mock.patch.object(self.store, "list_events", return_value=applied):
            outcome = MissionRunner(self.store, stage_runner=again.run,
                                    stage_resumer=again.resume).resume(plan.id)
        self.assertEqual(outcome.status, mission.DONE)
        self.assertEqual(again.calls, [])  # l'écriture n'est jamais refaite

    def test_a_pending_delivery_never_opens_a_repair(self):
        plan = _plan()
        script = Script({UNDERSTAND: ANALYTIC, MAIN: self.REAL_RUN, REPAIR: VERIFIED})
        outcome = self._run(plan, script)
        self.assertEqual(outcome.status, mission.NEEDS_APPROVAL)
        self.assertNotIn(REPAIR, [call[0] for call in script.calls])

    def test_a_failed_verification_is_blocked_not_pending_approval(self):
        plan = _plan(repair=False)
        outcome = self._run(plan, Script({UNDERSTAND: ANALYTIC, MAIN: FAILED_CHECK}))
        self.assertEqual(outcome.status, mission.BLOCKED)
        self.assertEqual(outcome.cause, mission.VERIFICATION_FAILED)

    def test_no_conclusion_axis_combination_yields_a_false_done(self):
        stage = MissionStage(id=MAIN, methodology="m", task_type="t",
                             write_intent=True, objective="o",
                             mandatory_verification=True)
        for result, applicable, delivery, expected in (
            ("verified", True, "READY", mission.SUCCEEDED),
            ("verified", True, "NOT_READY", mission.PENDING_APPROVAL),
            ("verified", True, "BLOCKED", mission.FAILED),
            ("verified", False, "READY", mission.SUCCEEDED),
            ("verified", "unknown", "NOT_READY", mission.FAILED),
            ("not_verified", True, "READY", mission.FAILED),
            ("not_verified", False, "READY", mission.FAILED),
        ):
            verdict, _ = mission.evaluate_stage(stage, conclusion(
                result=result,
                why=("all_required_business_verifications_passed",)
                if result == "verified" else ("no_required_business_verification",),
                delivery_applicable=applicable, delivery_status=delivery,
            ))
            self.assertEqual(verdict, expected,
                             f"{result}/{applicable}/{delivery}")


if __name__ == "__main__":
    unittest.main()
