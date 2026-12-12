import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from admission import CommandAdmission
from admission import AdmittedRunner
from evidence import EvidenceContractError, EvidenceEvaluator, validate_contracts
from governor import ResourceGovernor
from methodology import MethodologyCatalog
from models import AttemptState, TaskState, VerificationKind, VerificationVerdict
from models import RunState
from program import ProgramCoordinator, ProgramTaskOutcome
from runtime import BugfixWorkflow
from store import RelationshipIntegrityError, SQLiteStore
from supermode import SuperMode
from verify import OfficialVerifier


ROOT = Path(__file__).resolve().parent.parent


def command_contract():
    return {
        "requirement_id": "functional", "claim": "The local check passes",
        "method": "command", "method_ref": "check", "required_kind": "executed",
        "required": True, "independence": [], "limitations": [],
    }


def reproduced_contract():
    return {
        **command_contract(), "required_kind": "reproduced",
    }


def bound_program_spec(request, tasks, evidence_contracts):
    catalog = MethodologyCatalog(ROOT)
    decision = SuperMode(catalog).plan(
        request,
        explicit_methodology="investigation",
        selection_source="explicit",
    )
    methodology_ids = (
        *(f"skill.{item}" for item in decision.applicable_skills),
        *(f"principle.{item}" for item in decision.applicable_principles),
    )
    return {
        "workflow": "program.v2c",
        "request": request,
        "playbook": "investigation",
        "selection_source": "explicit",
        "decision_plan": decision.as_dict(),
        "methodology_binding": catalog.bind(
            "investigation", methodology_ids=methodology_ids
        ).as_dict(),
        "evidence_contracts": evidence_contracts,
        "tasks": tasks,
    }


class EvidenceTests(unittest.TestCase):
    def test_cancel_stops_real_official_verification_with_matching_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database = root / "store.db"
            with SQLiteStore(database) as store:
                run = store.create_run({"request": "long verification"}, {})
                task = store.get_task_by_step(run.id, "implement")
                attempt = store.create_attempt(task.id)
                store.set_run_state(run.id, RunState.RUNNING)
                store.set_task_state(task.id, TaskState.RUNNING)
                store.set_attempt_state(attempt.id, AttemptState.RUNNING)

            recipe = {
                "id": "long-check",
                "command": [sys.executable, "-c", "import time; time.sleep(30)"],
                "expect": "success",
            }

            def execute_verification():
                with SQLiteStore(database) as worker_store:
                    verifier = OfficialVerifier(
                        worker_store, root, command_admission=CommandAdmission(root)
                    )
                    return verifier._run_command(
                        run.id, task.id, attempt.id, root, "check", recipe
                    )

            with mock.patch(
                "process_identity._boot_identity", return_value="test-boot"
            ), ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(execute_verification)
                event = None
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline and event is None:
                    with SQLiteStore(database) as reader:
                        event = next((
                            item for item in reader.list_events(run.id)
                            if item.event_type == "check.process_started"
                        ), None)
                    if event is None:
                        time.sleep(0.02)
                try:
                    self.assertIsNotNone(event)
                    self.assertEqual(event.payload["recipe_id"], "long-check")
                    self.assertIsInstance(event.payload["boot_id"], str)
                    self.assertIsInstance(event.payload["process_start_id"], str)
                    with SQLiteStore(database) as cancel_store:
                        outcome = BugfixWorkflow(
                            store=cancel_store, profiles={}, runtime_root=root,
                            runner_backend=object(),
                        ).cancel(run.id)
                        self.assertEqual(outcome.decision.status, "CANCELLED")
                    verdict, details, _ = future.result(timeout=5)
                    self.assertEqual(verdict, VerificationVerdict.FAILED)
                    self.assertEqual(details["exit_code"], -15)
                finally:
                    if not future.done():
                        with SQLiteStore(database) as cleanup_store:
                            if not cleanup_store.has_event(run.id, "run.cancel_requested"):
                                cleanup_store.append_event(run.id, "run.cancel_requested", {})
                        future.result(timeout=5)

    def test_required_core_policy_contract_finishes_without_invocation_hold(self):
        contract = {
            "requirement_id": "scope-policy", "claim": "Scope is allowed",
            "method": "policy", "method_ref": "scope-check",
            "required_kind": "policy", "required": True,
            "independence": [], "limitations": [],
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database = root / "store.db"

            class CorePolicyExecutor:
                def execute(self, run, task, attempt):
                    with SQLiteStore(database) as core_store:
                        verification = core_store.record_verification(
                            run.id, VerificationKind.POLICY, VerificationVerdict.PASSED,
                            task_id=task.id, attempt_id=attempt.id,
                            details={"policy_id": "scope-check",
                                     "requirement_id": "scope-policy"},
                        )
                    return ProgramTaskOutcome(
                        "completed", output="allowed",
                        verification_ids=(verification.id,),
                    )

            admitted = AdmittedRunner(root)
            with SQLiteStore(database) as store:
                result = ProgramCoordinator(
                    store, runtime_root=root, executor=CorePolicyExecutor(),
                    runner_backend=admitted,
                ).start(bound_program_spec(
                    "Check scope",
                    [{"id": "policy", "kind": "integration",
                      "objective": "Check scope", "depends_on": [],
                      "required": True}],
                    [contract],
                ))
                self.assertEqual(result.run.state, RunState.FINISHED)
                self.assertEqual(EvidenceEvaluator(admitted.governor).reasons(
                    store.get_run(result.run.id), store.list_artifacts(result.run.id),
                    store.list_verifications(result.run.id),
                ), ())
                with admitted.governor._connection() as connection:
                    self.assertEqual(connection.execute(
                        "SELECT COUNT(*) FROM budget_holds WHERE root_run_id=?",
                        (result.run.id,),
                    ).fetchone()[0], 0)

    def test_review_defaults_to_attempt_and_profile_independence(self):
        contract = {
            "requirement_id": "review", "claim": "Independent review passes",
            "method": "independent_review", "method_ref": "review",
            "required_kind": "independent_review", "required": True,
            "independence": [], "limitations": [],
        }
        normalized = validate_contracts([contract])[0]
        self.assertEqual(set(normalized.independence), {
            "different_attempt", "different_profile",
        })
        stronger = validate_contracts([{
            **contract, "independence": ["different_provider"],
        }])[0]
        self.assertIn("different_provider", stronger.independence)

    def test_contract_validation_rejects_claims_and_reserved_independence(self):
        contract = command_contract()
        for change in (
            {"required_kind": "claimed_sourced"},
            {"required_kind": "claimed_real_surface"},
            {"independence": ["independent_initial_reasoning"]},
        ):
            with self.subTest(change=change), self.assertRaises(EvidenceContractError):
                validate_contracts([{**contract, **change}])

    def test_reproduced_requires_command_method(self):
        self.assertEqual(validate_contracts([reproduced_contract()])[0].required_kind,
                         "reproduced")
        for method in ("policy", "independent_review", "reproduced"):
            for required in (True, False):
                with self.subTest(method=method, required=required), \
                     self.assertRaises(EvidenceContractError):
                    validate_contracts([{
                        **reproduced_contract(), "method": method, "required": required,
                    }])

    def test_official_reproduction_satisfies_contract_and_discharges_command_hold(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            governor = ResourceGovernor(root)
            contract = reproduced_contract()
            with SQLiteStore(root / "store.db") as store:
                run = store.create_run({"evidence_contracts": [contract]}, {})
                task = store.list_tasks(run.id)[0]
                attempt = store.create_attempt(task.id)
                governor.admit_run(run.id, [contract])
                verifier = OfficialVerifier(
                    store, root, command_admission=CommandAdmission(root)
                )
                recipe = {"id": "check", "requirement_id": "functional",
                          "command": [sys.executable, "-c", "print('reproduced')"],
                          "expect": "success"}
                self.assertEqual(verifier._run_recipes(
                    run.id, task.id, attempt.id, root, "reproduce", [recipe]
                ).status, "passed")
                verification = store.list_verifications(run.id)[0]
                self.assertEqual(verification.kind, VerificationKind.COMMAND)
                self.assertEqual(verification.details["phase"], "reproduce")
                self.assertEqual(verification.details["recipe_id"], contract["method_ref"])
                self.assertEqual(EvidenceEvaluator(governor).reasons(
                    run, store.list_artifacts(run.id), store.list_verifications(run.id)
                ), ())
                with governor._connection() as connection:
                    hold = connection.execute(
                        "SELECT method,invocations,state FROM budget_holds WHERE root_run_id=?",
                        (run.id,),
                    ).fetchone()
                self.assertEqual(tuple(hold), ("command", 1, "discharged"))

    def test_reproduced_rejects_check_phase_wrong_recipe_and_agent_claim(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            governor = ResourceGovernor(root)
            contract = reproduced_contract()
            with SQLiteStore(root / "store.db") as store:
                run = store.create_run({"evidence_contracts": [contract]}, {})
                task = store.list_tasks(run.id)[0]
                attempt = store.create_attempt(task.id)
                governor.admit_run(run.id, [contract])
                verifier = OfficialVerifier(
                    store, root, command_admission=CommandAdmission(root)
                )
                recipe = {"id": "check", "requirement_id": "functional",
                          "command": [sys.executable, "-c", "print('checked')"],
                          "expect": "success"}
                self.assertEqual(verifier._run_recipes(
                    run.id, task.id, attempt.id, root, "check", [recipe]
                ).status, "passed")
                self.assertEqual(verifier._run_recipes(
                    run.id, task.id, attempt.id, root, "reproduce", [{
                        **recipe, "id": "other",
                    }]
                ).status, "passed")
                store.record_verification(
                    run.id, VerificationKind.REVIEW, VerificationVerdict.PASSED,
                    task_id=task.id, attempt_id=attempt.id,
                    details={"phase": "reproduce", "recipe_id": "check",
                             "requirement_id": "functional", "evidence_kind": "reproduced"},
                )
                reasons = EvidenceEvaluator(governor).reasons(
                    run, store.list_artifacts(run.id), store.list_verifications(run.id)
                )
                self.assertIn("evidence_unsatisfied:functional", reasons)
                self.assertNotIn("mandatory_hold_unsatisfied:functional", reasons)

    def test_executed_still_accepts_reproduction_phase(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            governor = ResourceGovernor(root)
            contract = command_contract()
            with SQLiteStore(root / "store.db") as store:
                run = store.create_run({"evidence_contracts": [contract]}, {})
                task = store.list_tasks(run.id)[0]
                attempt = store.create_attempt(task.id)
                governor.admit_run(run.id, [contract])
                verifier = OfficialVerifier(
                    store, root, command_admission=CommandAdmission(root)
                )
                recipe = {"id": "check", "requirement_id": "functional",
                          "command": [sys.executable, "-c", "print('reproduced')"],
                          "expect": "success"}
                verifier._run_recipes(run.id, task.id, attempt.id, root, "reproduce", [recipe])
                self.assertEqual(EvidenceEvaluator(governor).reasons(
                    run, store.list_artifacts(run.id), store.list_verifications(run.id)
                ), ())

    def test_reproduced_opposing_official_verdicts_are_contradictory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            governor = ResourceGovernor(root)
            contract = reproduced_contract()
            with SQLiteStore(root / "store.db") as store:
                run = store.create_run({"evidence_contracts": [contract]}, {})
                task = store.list_tasks(run.id)[0]
                attempt = store.create_attempt(task.id)
                governor.admit_run(run.id, [contract])
                verifier = OfficialVerifier(
                    store, root, command_admission=CommandAdmission(root)
                )
                recipe = {"id": "check", "requirement_id": "functional",
                          "command": [sys.executable, "-c", "print('passed')"],
                          "expect": "success"}
                verifier._run_recipes(run.id, task.id, attempt.id, root, "reproduce", [recipe])
                verifier._run_recipes(run.id, task.id, attempt.id, root, "reproduce", [{
                    **recipe, "command": [sys.executable, "-c", "raise SystemExit(1)"],
                }])
                reasons = EvidenceEvaluator(governor).reasons(
                    run, store.list_artifacts(run.id), store.list_verifications(run.id)
                )
                self.assertIn("contradictory_evidence:functional", reasons)

    def test_reproduced_passed_verification_without_discharge_stays_not_ready(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            governor = ResourceGovernor(root)
            contract = reproduced_contract()
            with SQLiteStore(root / "store.db") as store:
                run = store.create_run({"evidence_contracts": [contract]}, {})
                task = store.list_tasks(run.id)[0]
                attempt = store.create_attempt(task.id)
                governor.admit_run(run.id, [contract])
                store.record_verification(
                    run.id, VerificationKind.COMMAND, VerificationVerdict.PASSED,
                    task_id=task.id, attempt_id=attempt.id,
                    details={"phase": "reproduce", "recipe_id": "check",
                             "requirement_id": "functional"},
                    require_authoritative_attempt=True,
                )
                reasons = EvidenceEvaluator(governor).reasons(
                    run, [], store.list_verifications(run.id)
                )
                self.assertIn("mandatory_hold_unsatisfied:functional", reasons)

    def test_program_accepts_reproduced_contract_without_inventing_a_phase(self):
        class LocalExecutor:
            def execute(self, run, task, attempt):
                return ProgramTaskOutcome("completed", output="analysed")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            admitted = AdmittedRunner(root)
            with SQLiteStore(root / "store.db") as store:
                status = ProgramCoordinator(
                    store, runtime_root=root, executor=LocalExecutor(),
                    runner_backend=admitted,
                ).start(bound_program_spec(
                    "Analyse locally",
                    [{"id": "analyse", "kind": "integration",
                      "objective": "Analyse locally", "depends_on": [],
                      "required": True}],
                    [reproduced_contract()],
                ))
                self.assertEqual(status.run.state, RunState.BLOCKED)
                reasons = EvidenceEvaluator(admitted.governor).reasons(
                    store.get_run(status.run.id), [], store.list_verifications(status.run.id)
                )
                self.assertIn("evidence_unsatisfied:functional", reasons)

    def test_late_or_cancelled_reproduction_cannot_record_authoritative_result(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with SQLiteStore(root / "store.db") as store:
                run = store.create_run({"evidence_contracts": [reproduced_contract()]}, {})
                task = store.list_tasks(run.id)[0]
                old = store.create_attempt(task.id)
                store.set_attempt_state(old.id, AttemptState.INTERRUPTED)
                store.create_attempt(task.id)
                details = {"phase": "reproduce", "recipe_id": "check",
                           "requirement_id": "functional"}
                with self.assertRaises(RelationshipIntegrityError):
                    store.record_verification(
                        run.id, VerificationKind.COMMAND, VerificationVerdict.PASSED,
                        task_id=task.id, attempt_id=old.id, details=details,
                        require_authoritative_attempt=True,
                    )
                store.append_event(run.id, "run.cancel_requested", {})
                latest = store.get_latest_attempt(task.id)
                with self.assertRaises(RelationshipIntegrityError):
                    store.record_verification(
                        run.id, VerificationKind.COMMAND, VerificationVerdict.PASSED,
                        task_id=task.id, attempt_id=latest.id, details=details,
                        require_authoritative_attempt=True,
                    )
                self.assertEqual(store.list_verifications(run.id), [])

    def test_core_kind_ignores_malicious_reviewer_upgrade(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            governor = ResourceGovernor(root)
            with SQLiteStore(root / "store.db") as store:
                run = store.create_run({"evidence_contracts": [command_contract()]}, {})
                governor.admit_run(run.id, [command_contract()])
                task = store.list_tasks(run.id)[0]
                attempt = store.create_attempt(task.id)
                store.record_verification(
                    run.id, VerificationKind.REVIEW, VerificationVerdict.PASSED,
                    task_id=task.id, attempt_id=attempt.id,
                    details={"evidence_kind": "executed", "requirement_id": "functional"},
                )
                reasons = EvidenceEvaluator(governor).reasons(
                    run, [], store.list_verifications(run.id)
                )
                self.assertIn("evidence_unsatisfied:functional", reasons)

    def test_applicable_opposing_verdicts_are_contradictory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            governor = ResourceGovernor(root)
            with SQLiteStore(root / "store.db") as store:
                run = store.create_run({"evidence_contracts": [command_contract()]}, {})
                task = store.list_tasks(run.id)[0]
                attempt = store.create_attempt(task.id)
                governor.admit_run(run.id, [command_contract()])
                verifier = OfficialVerifier(
                    store, root, command_admission=CommandAdmission(root)
                )
                good = {"id": "check", "requirement_id": "functional",
                        "command": [sys.executable, "-c", "print('1 passed')"],
                        "expect": "success"}
                bad = {**good, "command": [sys.executable, "-c", "raise SystemExit(1)" ]}
                self.assertEqual(verifier._run_recipes(
                    run.id, task.id, attempt.id, root, "check", [good]
                ).status, "passed")
                self.assertEqual(verifier._run_recipes(
                    run.id, task.id, attempt.id, root, "check", [bad]
                ).status, "failed")
                reasons = EvidenceEvaluator(governor).reasons(
                    run, store.list_artifacts(run.id), store.list_verifications(run.id)
                )
                self.assertIn("contradictory_evidence:functional", reasons)
                self.assertNotIn("mandatory_hold_unsatisfied:functional", reasons)

    def test_legacy_run_has_no_contract_reasons(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with SQLiteStore(root / "store.db") as store:
                run = store.create_run({"request": "legacy"}, {})
                self.assertEqual(
                    EvidenceEvaluator(ResourceGovernor(root)).reasons(run, [], []), ()
                )
