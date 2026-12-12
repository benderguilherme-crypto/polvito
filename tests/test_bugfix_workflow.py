import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from models import ArtifactKind, AttemptState, RunState, TaskState, VerificationKind, VerificationVerdict
from admission import AdmittedRunner, CommandAdmission
from governor import BudgetRefused
from runner import RunnerResult
from runtime import BugfixWorkflow
from prompt_builder import WriterPrompt
from store import RelationshipIntegrityError, SQLiteStore


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


class WorkflowRunner:
    def __init__(self, review_output=None, review_crash=False):
        self.review_output = review_output
        self.review_crash = review_crash
        self.starts = []
        self.writer_workspace = None

    def describe(self, profile):
        return {"adapter": profile["adapter"]}

    def start(self, invocation, execution_context):
        self.starts.append(invocation.profile["id"])
        if "write_isolated_workspace" in execution_context.permissions:
            self.writer_workspace = execution_context.workspace
            target = execution_context.workspace / "bug.py"
            target.write_text(target.read_text().replace("BUG", "FIXED").replace("exit(1)", "exit(0)"))
            return "writer"
        if self.review_output is None:
            review_input = json.loads(invocation.prompt)
            self.review_output = json.dumps(
                {
                    "verdict": "passed",
                    "blocking_issues": [],
                    "criteria_checked": ["command succeeds"],
                    "evidence_refs": review_input["official_evidence_refs"],
                }
            )
        return "reviewer"

    def poll(self, handle):
        if handle == "reviewer" and self.review_crash:
            return RunnerResult("failed", None, 9, "process_exit_9", None, {})
        output = "writer done" if handle == "writer" else self.review_output
        return RunnerResult("completed", output, 0, None, None, {})

    def stop(self, handle, force=False):
        return RunnerResult("failed", None, -15, "stopped", None, {})


class BugfixWorkflowTests(unittest.TestCase):
    def test_required_core_policy_verification_reaches_ready_without_hold(self):
        spec = self.spec()
        spec["evidence_contracts"] = [{
            "requirement_id": "scope-policy", "claim": "Scope is allowed",
            "method": "policy", "method_ref": "scope-check",
            "required_kind": "policy", "required": True,
            "independence": [], "limitations": [],
        }]

        class CorePolicyWorkflow(BugfixWorkflow):
            def _execute(self, run_id):
                self.store.record_verification(
                    run_id, VerificationKind.POLICY, VerificationVerdict.PASSED,
                    details={"policy_id": "scope-check",
                             "requirement_id": "scope-policy"},
                )
                return super()._execute(run_id)

        backend = AdmittedRunner(self.root / "runtime", backend=WorkflowRunner())
        workflow = CorePolicyWorkflow(
            store=self.store, profiles=self.profiles,
            runtime_root=self.root / "runtime", runner_backend=backend,
            poll_interval=0,
        )
        outcome = workflow.start(spec)
        self.assertEqual(outcome.decision.status, "READY", outcome.decision.reasons)
        with backend.governor._connection() as connection:
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM budget_holds WHERE root_run_id=?",
                (outcome.run_id,),
            ).fetchone()[0], 0)

    def test_insufficient_mandatory_budget_refuses_before_tasks(self):
        # La réservation obligatoire échoue avant toute insertion de run ou tâche.
        spec = self.spec()
        spec["evidence_contracts"] = [
            {"requirement_id": f"proof-{index}", "claim": "local command passes",
             "method": "command", "method_ref": f"recipe-{index}",
             "required_kind": "executed", "required": True,
             "independence": [], "limitations": []}
            for index in range(9)
        ]
        workflow = BugfixWorkflow(
            store=self.store, profiles=self.profiles,
            runtime_root=self.root / "runtime",
            runner_backend=AdmittedRunner(self.root / "runtime", backend=WorkflowRunner()),
        )
        with self.assertRaises(BudgetRefused):
            workflow.start(spec)
        self.assertEqual(self.store.connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 0)
        self.assertEqual(self.store.connection.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)

    def test_ready_is_impossible_with_unsatisfied_mandatory_hold(self):
        spec = self.spec()
        spec["evidence_contracts"] = [{
            "requirement_id": "policy-claim", "claim": "Operator policy passed",
            "method": "policy", "method_ref": "operator-policy",
            "required_kind": "policy", "required": True,
            "independence": [], "limitations": [],
        }]
        workflow = BugfixWorkflow(
            store=self.store, profiles=self.profiles,
            runtime_root=self.root / "runtime",
            runner_backend=AdmittedRunner(self.root / "runtime", backend=WorkflowRunner()),
            poll_interval=0,
        )
        outcome = workflow.start(spec)
        self.assertEqual(outcome.decision.status, "NOT_READY")
        self.assertIn("evidence_unsatisfied:policy-claim", outcome.decision.reasons)
        self.assertNotIn("mandatory_hold_unsatisfied:policy-claim", outcome.decision.reasons)
        self.assertTrue(all(
            task.state is TaskState.COMPLETED for task in self.store.list_tasks(outcome.run_id)
        ))

    def test_executed_contract_is_ready_after_real_command_discharges_hold(self):
        spec = self.spec()
        spec["verification_plan"]["check"][0]["requirement_id"] = "functional"
        spec["evidence_contracts"] = [{
            "requirement_id": "functional", "claim": "Bug is fixed",
            "method": "command", "method_ref": "functional-check",
            "required_kind": "executed", "required": True,
            "independence": [], "limitations": [],
        }]
        workflow = BugfixWorkflow(
            store=self.store, profiles=self.profiles,
            runtime_root=self.root / "runtime",
            runner_backend=AdmittedRunner(self.root / "runtime", backend=WorkflowRunner()),
            poll_interval=0,
        )
        outcome = workflow.start(spec)
        self.assertEqual(outcome.decision.status, "READY", outcome.decision.reasons)

    def test_reproduced_contract_is_ready_after_official_reproduction(self):
        spec = self.spec()
        spec["verification_plan"]["reproduce"][0]["requirement_id"] = "baseline-bug"
        spec["evidence_contracts"] = [{
            "requirement_id": "baseline-bug", "claim": "The baseline bug is reproducible",
            "method": "command", "method_ref": "reproduce-bug",
            "required_kind": "reproduced", "required": True,
            "independence": [], "limitations": [],
        }]
        admitted = AdmittedRunner(self.root / "runtime", backend=WorkflowRunner())
        workflow = BugfixWorkflow(
            store=self.store, profiles=self.profiles,
            runtime_root=self.root / "runtime", runner_backend=admitted,
            poll_interval=0,
        )
        outcome = workflow.start(spec)
        self.assertEqual(outcome.decision.status, "READY", outcome.decision.reasons)
        official = [
            item for item in self.store.list_verifications(outcome.run_id)
            if item.kind is VerificationKind.COMMAND
            and item.details.get("phase") == "reproduce"
            and item.details.get("recipe_id") == "reproduce-bug"
        ]
        self.assertEqual(len(official), 1)
        self.assertEqual(official[0].verdict, VerificationVerdict.PASSED)
        with admitted.governor._connection() as connection:
            hold = connection.execute(
                "SELECT method,invocations,state FROM budget_holds WHERE root_run_id=?",
                (outcome.run_id,),
            ).fetchone()
        self.assertEqual(tuple(hold), ("command", 1, "discharged"))

    def test_reproduced_contract_without_official_reproduction_is_not_ready(self):
        spec = self.spec()
        spec["verification_plan"]["reproduce"] = []
        spec["evidence_contracts"] = [{
            "requirement_id": "baseline-bug", "claim": "The baseline bug is reproducible",
            "method": "command", "method_ref": "reproduce-bug",
            "required_kind": "reproduced", "required": True,
            "independence": [], "limitations": [],
        }]
        admitted = AdmittedRunner(self.root / "runtime", backend=WorkflowRunner())
        workflow = BugfixWorkflow(
            store=self.store, profiles=self.profiles,
            runtime_root=self.root / "runtime", runner_backend=admitted,
            poll_interval=0,
        )
        outcome = workflow.start(spec)
        self.assertEqual(outcome.decision.status, "NOT_READY")
        self.assertIn("evidence_unsatisfied:baseline-bug", outcome.decision.reasons)

    def test_v1_independence_remains_different_profile_without_contracts(self):
        self.profiles["reviewer"]["family"] = self.profiles["writer"]["family"]
        outcome = self.workflow().start(self.spec())
        self.assertEqual(outcome.decision.status, "READY", outcome.decision.reasons)

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.source = self.root / "source"
        self.source.mkdir()
        git(self.source, "init", "-q")
        git(self.source, "config", "user.name", "Test User")
        git(self.source, "config", "user.email", "user@example.test")
        (self.source / "bug.py").write_text(
            "import sys\nprint('BUG REPRODUCED')\nsys.exit(1)\n"
        )
        git(self.source, "add", "bug.py")
        git(self.source, "commit", "-q", "-m", "base")
        self.base_commit = git(self.source, "rev-parse", "HEAD")
        self.store = SQLiteStore(self.root / "potato.db")
        self.profiles = {
            "writer": {
                "id": "writer",
                "adapter": "codex",
                "model": "fake",
                "family": "openai",
                "auth_ref": "test",
                "options": {},
                "capabilities": {
                    "read_workspace": "validated",
                    "write_isolated_workspace": "validated",
                    "execute_commands": "validated",
                    "structured_output": "untested",
                    "write_code": "validated",
                    "review": "untested",
                    "judge": "untested",
                },
            },
            "reviewer": {
                "id": "reviewer",
                "adapter": "claude",
                "model": "fake",
                "family": "anthropic",
                "auth_ref": "test",
                "options": {},
                "capabilities": {
                    "read_workspace": "validated",
                    "write_isolated_workspace": "rejected",
                    "execute_commands": "rejected",
                    "structured_output": "validated",
                    "write_code": "rejected",
                    "review": "validated",
                    "judge": "untested",
                },
            },
        }

    def tearDown(self):
        self.store.close()
        self.temp_dir.cleanup()

    def spec(self):
        return {
            "workflow": "bugfix.v1",
            "request": "Make bug.py succeed",
            "repository_path": str(self.source),
            "base_commit": self.base_commit,
            "acceptance_criteria": ["command succeeds"],
            "change_scope": ["bug.py"],
            "verification_plan": {
                "reproduce": [
                    {
                        "id": "reproduce-bug",
                        "command": [sys.executable, "bug.py"],
                        "expect": "failure",
                        "required_output": "BUG REPRODUCED",
                    }
                ],
                "check": [
                    {
                        "id": "functional-check",
                        "command": [sys.executable, "bug.py"],
                        "expect": "success",
                        "required_output": "FIXED REPRODUCED",
                    }
                ],
                "non_regression": [
                    {
                        "id": "tests",
                        "command": [sys.executable, "-c", "print('1 passed')"],
                        "expect": "success",
                    }
                ],
            },
            "writer_profile": "writer",
            "reviewer_profile": "reviewer",
        }

    def workflow(self, adapter=None):
        return BugfixWorkflow(
            store=self.store,
            profiles=self.profiles,
            runtime_root=self.root / "runtime",
            runner_backend=adapter or WorkflowRunner(),
            command_admission=CommandAdmission(self.root / "runtime"),
            poll_interval=0,
        )

    def test_realistic_local_nominal_flow_is_ready_and_preserves_checkout(self):
        outcome = self.workflow().start(self.spec())

        self.assertEqual(outcome.decision.status, "READY")
        self.assertEqual(self.store.get_run(outcome.run_id).state, RunState.FINISHED)
        self.assertTrue(all(task.state is TaskState.COMPLETED for task in self.store.list_tasks(outcome.run_id)))
        self.assertIn("BUG", (self.source / "bug.py").read_text())
        self.assertEqual(git(self.source, "status", "--porcelain"), "")

    def test_official_evidence_is_synced_before_sqlite_reference(self):
        from durability import sync_canonical_file

        with mock.patch("store.sync_canonical_file", wraps=sync_canonical_file) as synced:
            outcome = self.workflow().start(self.spec())
        self.assertEqual(outcome.decision.status, "READY")
        synced_paths = {Path(call.args[0]) for call in synced.call_args_list}
        evidence = [artifact for artifact in self.store.list_artifacts(outcome.run_id)
                    if artifact.kind is ArtifactKind.EVIDENCE]
        self.assertTrue(evidence)
        self.assertTrue(all(Path(artifact.location) in synced_paths for artifact in evidence))

    def test_implement_prompt_keeps_json_text_and_declares_writer_clone(self):
        captured = []

        class CapturedWriterPrompt(WriterPrompt):
            def __post_init__(self):
                super().__post_init__()
                captured.append(self)

        runner = WorkflowRunner()
        with mock.patch("runtime.WriterPrompt", CapturedWriterPrompt):
            outcome = self.workflow(runner).start(self.spec())
        self.assertEqual(outcome.decision.status, "READY")
        self.assertEqual(len(captured), 1)
        prompt = captured[0]
        self.assertEqual(json.loads(prompt.text)["request"], self.spec()["request"])
        self.assertEqual(json.loads(prompt.text)["change_scope"], self.spec()["change_scope"])
        self.assertNotIn("WORKSPACE", prompt.text)
        self.assertNotEqual(prompt.declared_workspace.resolve(), self.source.resolve())
        self.assertEqual(prompt.declared_workspace, runner.writer_workspace)
        self.assertFalse(prompt.declared_workspace.exists())  # clone nettoyé après freeze
        self.assertEqual(git(self.source, "status", "--porcelain"), "")

    def test_bug_not_reproduced_finishes_not_ready_without_writer(self):
        (self.source / "bug.py").write_text("print('already fixed')\n")
        git(self.source, "add", "bug.py")
        git(self.source, "commit", "-q", "-m", "already fixed")
        spec = self.spec()
        spec["base_commit"] = git(self.source, "rev-parse", "HEAD")
        adapter = WorkflowRunner()

        outcome = self.workflow(adapter).start(spec)

        self.assertEqual(outcome.decision.status, "NOT_READY")
        self.assertEqual(adapter.starts, [])

    def test_verifier_crash_blocks_and_keeps_writer_artifact(self):
        spec = self.spec()
        spec["verification_plan"]["check"][0]["command"] = ["missing-potato-command"]

        outcome = self.workflow().start(spec)

        self.assertEqual(outcome.decision.status, "BLOCKED")
        artifacts = self.store.list_artifacts(outcome.run_id)
        self.assertTrue(any(item.kind is ArtifactKind.SOURCE_SNAPSHOT and item.attempt_id for item in artifacts))

    def test_failed_explicitly_skipped_or_absent_official_check_is_never_ready(self):
        variants = {
            "failed": [{"id": "failed", "command": [sys.executable, "-c", "print('bad'); raise SystemExit(2)"], "expect": "success"}],
            "skipped": [{"id": "skipped", "command": [sys.executable, "-c", "print('1 skipped')"], "expect": "success"}],
            "absent": [],
        }
        for name, recipes in variants.items():
            with self.subTest(name=name):
                spec = self.spec()
                spec["verification_plan"]["check"] = recipes
                outcome = self.workflow().start(spec)
                self.assertNotEqual(outcome.decision.status, "READY")

    def test_invalid_or_inconclusive_review_is_not_ready_and_crash_blocks(self):
        cases = (
            ("not-json", False, "NOT_READY"),
            (json.dumps({"verdict": "inconclusive", "blocking_issues": [], "criteria_checked": [], "evidence_refs": []}), False, "NOT_READY"),
            (None, True, "BLOCKED"),
        )
        for output, crash, expected in cases:
            with self.subTest(expected=expected, crash=crash):
                outcome = self.workflow(WorkflowRunner(output, crash)).start(self.spec())
                self.assertEqual(outcome.decision.status, expected)

    def test_cancel_and_reconcile_never_create_false_ready(self):
        spec = self.spec()
        run = self.store.create_run(spec, {})
        task = self.store.list_tasks(run.id)[1]
        self.store.create_attempt(task.id)

        adapter = WorkflowRunner()
        workflow = self.workflow(adapter)
        workflow.cancel(run.id)
        status = workflow.status(run.id)

        self.assertEqual(status.decision.status, "CANCELLED")
        self.assertNotEqual(workflow.reconcile(run.id).decision.status, "READY")
        self.assertEqual(workflow.resume(run.id).decision.status, "CANCELLED")
        self.assertEqual(adapter.starts, [])

    def test_cancel_blocks_when_persisted_process_identity_cannot_be_verified(self):
        run = self.store.create_run(self.spec(), {})
        task = self.store.get_task_by_step(run.id, "implement")
        attempt = self.store.create_attempt(task.id)
        self.store.set_run_state(run.id, RunState.RUNNING)
        self.store.set_task_state(task.id, TaskState.RUNNING)
        self.store.set_attempt_state(attempt.id, AttemptState.RUNNING)
        payload = {
            "pid": 4321, "boot_id": "boot-a", "process_start_id": "start-a",
        }
        self.store.append_event(
            run.id, "writer.process_started", payload,
            task_id=task.id, attempt_id=attempt.id,
        )

        with mock.patch(
            "runtime.stop_persisted_process_group",
            return_value=(False, "process_identity_mismatch"),
        ) as stop:
            status = self.workflow().cancel(run.id)

        stop.assert_called_once_with(payload)
        self.assertEqual(self.store.get_run(status.run_id).state, RunState.BLOCKED)
        self.assertEqual(self.store.get_attempt(attempt.id).state, AttemptState.RUNNING)
        blocked = [
            event for event in self.store.list_events(run.id)
            if event.event_type == "attempt.cancel_blocked"
        ]
        self.assertEqual(blocked[-1].payload, {
            "reason": "process_identity_mismatch", "pid": 4321,
        })

    def test_restart_reconciles_created_attempt_and_resumes_persisted_step(self):
        run = self.store.create_run(self.spec(), {})
        reproduce_task = self.store.get_task_by_step(run.id, "reproduce")
        interrupted = self.store.create_attempt(reproduce_task.id)

        workflow = self.workflow()
        reconciled = workflow.reconcile(run.id)

        self.assertNotEqual(reconciled.decision.status, "READY")
        self.assertEqual(self.store.get_attempt(interrupted.id).state.value, "interrupted")
        self.assertEqual(workflow.resume(run.id).decision.status, "READY")

    def test_running_without_process_started_can_resume_with_new_attempt(self):
        run = self.store.create_run(self.spec(), {})
        implement = self.store.get_task_by_step(run.id, "implement")
        orphan = self.store.create_attempt(implement.id)
        self.store.set_run_state(run.id, RunState.RUNNING)
        self.store.set_task_state(implement.id, TaskState.RUNNING)
        self.store.set_attempt_state(orphan.id, AttemptState.RUNNING)
        workflow = self.workflow()

        workflow.reconcile(run.id)
        self.assertEqual(self.store.get_attempt(orphan.id).state, AttemptState.INTERRUPTED)
        self.assertFalse(self.store.list_active_attempts(run.id))
        self.assertEqual(self.store.list_artifacts(run.id), [])
        event = next(event for event in self.store.list_events(run.id)
                     if event.event_type == "attempt.reconciled_interrupted")
        self.assertEqual(event.payload["reason"], "process_started_missing")

        workflow.resume(run.id)
        self.assertNotEqual(self.store.get_latest_attempt(implement.id).id, orphan.id)
        self.assertEqual(self.store.get_attempt(orphan.id).state, AttemptState.INTERRUPTED)
        self.assertFalse(any(artifact.attempt_id == orphan.id
                             for artifact in self.store.list_artifacts(run.id)))

    def test_process_started_without_pid_is_interrupted(self):
        run = self.store.create_run(self.spec(), {})
        implement = self.store.get_task_by_step(run.id, "implement")
        attempt = self.store.create_attempt(implement.id)
        self.store.set_run_state(run.id, RunState.RUNNING)
        self.store.set_task_state(implement.id, TaskState.RUNNING)
        self.store.set_attempt_state(attempt.id, AttemptState.RUNNING)
        self.store.append_event(run.id, "writer.process_started", {"pid": None},
                                task_id=implement.id, attempt_id=attempt.id)
        self.workflow().reconcile(run.id)
        self.assertEqual(self.store.get_attempt(attempt.id).state, AttemptState.INTERRUPTED)
        self.assertFalse(self.store.list_active_attempts(run.id))
        self.assertEqual(self.store.list_artifacts(run.id), [])
        event = [event for event in self.store.list_events(run.id)
                 if event.event_type == "attempt.reconciled_interrupted"][-1]
        self.assertEqual(event.payload["reason"], "process_pid_missing")

    def test_permission_refusal_launches_no_writer(self):
        profiles = json.loads(json.dumps(self.profiles))
        profiles["writer"]["capabilities"]["write_code"] = "untested"
        adapter = WorkflowRunner()
        workflow = BugfixWorkflow(
            store=self.store,
            profiles=profiles,
            runtime_root=self.root / "runtime",
            runner_backend=adapter,
            poll_interval=0,
        )

        outcome = workflow.start(self.spec())

        self.assertEqual(outcome.decision.status, "BLOCKED")
        self.assertEqual(adapter.starts, [])

    def test_duplicate_late_candidate_cannot_replace_authoritative_artifact(self):
        outcome = self.workflow().start(self.spec())
        candidate = next(
            artifact
            for artifact in self.store.list_artifacts(outcome.run_id)
            if artifact.metadata.get("role") == "candidate"
        )
        with self.assertRaises(RelationshipIntegrityError):
            self.store.record_artifact(
                outcome.run_id,
                ArtifactKind.SOURCE_SNAPSHOT,
                candidate.location,
                task_id=candidate.task_id,
                attempt_id=candidate.attempt_id,
                metadata=candidate.metadata,
            )

        self.assertEqual(self.workflow().status(outcome.run_id).decision.status, "READY")

    def test_tampered_candidate_or_persisted_recipe_is_never_ready(self):
        outcome = self.workflow().start(self.spec())
        artifact = next(
            item
            for item in self.store.list_artifacts(outcome.run_id)
            if item.kind is ArtifactKind.SOURCE_SNAPSHOT and item.attempt_id
        )
        Path(artifact.location).write_bytes(b"tampered")

        status = self.workflow().status(outcome.run_id)

        self.assertNotEqual(status.decision.status, "READY")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.connection.execute(
                "UPDATE runs SET spec_json = ? WHERE id = ?",
                (json.dumps({"request": "altered"}), outcome.run_id),
            )


if __name__ == "__main__":
    unittest.main()
