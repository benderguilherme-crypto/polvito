import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit
import hashlib
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import potato
from admission import CommandAdmission
from models import ArtifactKind, AttemptState, RunState, TaskState, VerificationKind, VerificationVerdict
from runner import RunnerResult
from program import (
    IntegrationConflictError,
    ProgramCoordinator,
    ProgramDefinitionError,
    ProgramTaskOutcome,
    compute_frontier,
    integrate_artifacts,
    verification_is_applicable,
    verification_ledger,
)
from store import RelationshipIntegrityError, SQLiteStore
from verify import OfficialVerifier, recipe_digest
from workspace import create_writer_clone, freeze_candidate, inspect_changes


def git(repo, *args):
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def task(task_id, dependencies=(), kind="agent_readonly", **extra):
    return {
        "id": task_id,
        "kind": kind,
        "objective": f"Execute {task_id}",
        "depends_on": list(dependencies),
        "required": True,
        **extra,
    }


def program_spec(tasks, **extra):
    return {
        "workflow": "program.v2c",
        "request": "bounded program",
        "tasks": tasks,
        **extra,
    }


class RecordingExecutor:
    def __init__(self, delay=0.0, failures=()):
        self.delay = delay
        self.failures = set(failures)
        self.active = 0
        self.max_active = 0
        self.calls = []
        self.lock = threading.Lock()

    def execute(self, run, task_record, attempt):
        with self.lock:
            self.calls.append(str(task_record.step))
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        time.sleep(self.delay)
        with self.lock:
            self.active -= 1
        if str(task_record.step) in self.failures:
            return ProgramTaskOutcome("failed", reason="planned failure")
        return ProgramTaskOutcome("completed", output=f"done:{task_record.step}")


class ProgramTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.database = self.root / "runtime.db"
        self.store = SQLiteStore(self.database)

    def tearDown(self):
        self.store.close()
        self.temporary.cleanup()

    def test_simple_dag_and_fanout_frontier_are_calculated(self):
        run = self.store.create_program_run(
            program_spec(
                [
                    task("A"),
                    task("B", ["A"]),
                    task("C", ["A"]),
                    task("D", ["B", "C"]),
                ]
            ),
            {},
        )

        before = compute_frontier(self.store, run.id)
        self.assertEqual(before.runnable, ("A",))
        self.assertEqual(set(before.blocked), {"B", "C", "D"})

        task_a = self.store.get_task_by_step(run.id, "A")
        self.store.set_task_state(task_a.id, TaskState.RUNNING)
        self.store.set_task_state(task_a.id, TaskState.COMPLETED)
        after_a = compute_frontier(self.store, run.id)
        self.assertEqual(set(after_a.runnable), {"B", "C"})

        for logical_id in ("B", "C"):
            current = self.store.get_task_by_step(run.id, logical_id)
            self.store.set_task_state(current.id, TaskState.RUNNING)
            self.store.set_task_state(current.id, TaskState.COMPLETED)
        self.assertEqual(compute_frontier(self.store, run.id).runnable, ("D",))

    def test_cycle_and_missing_dependency_are_refused(self):
        invalid_specs = (
            program_spec([task("A", ["B"]), task("B", ["A"])]),
            program_spec([task("A", ["missing"])]),
        )
        for spec in invalid_specs:
            with self.subTest(spec=spec), self.assertRaises(ProgramDefinitionError):
                self.store.create_program_run(spec, {})

    def test_program_is_limited_to_twenty_tasks(self):
        with self.assertRaises(ProgramDefinitionError):
            self.store.create_program_run(
                program_spec([task(f"T{index}") for index in range(21)]),
                {},
            )

    def test_unbound_program_tasks_are_rejected_before_any_runtime_starts(self):
        class FakeRunner:
            def __init__(self):
                self.permissions = []

            def start(self, invocation, context):
                self.permissions.append(context.permissions)
                return object()

            def poll(self, handle):
                return RunnerResult("completed", '{"findings": [{"issue": "test"}]}', 0, None, None, {})

        fake_runner = FakeRunner()
        with mock.patch("runtime.WriterRuntime.run_writer", side_effect=AssertionError("writer launched")) as writer:
            for kind in ("agent_readonly", "review", "verify"):
                with self.subTest(kind=kind):
                    coordinator = ProgramCoordinator(
                        self.store, runtime_root=self.root / f"runtime-{kind}",
                        profiles=potato.CONFIG["profiles"], runner_backend=fake_runner,
                    )
                    with self.assertRaisesRegex(
                        ProgramDefinitionError, "methodology_binding_required"
                    ):
                        coordinator.start(program_spec([
                            task("A", kind=kind, objective="Répare ce bug")
                        ]))
            writer.assert_not_called()
        self.assertTrue(all("write_isolated_workspace" not in permissions for permissions in fake_runner.permissions))

    def test_program_rejects_unbound_readonly_task_before_launch(self):
        from routing import IntelligenceRouter

        writer_plan = IntelligenceRouter(potato.CONFIG["profiles"]).plan("Répare ce bug", workspace=".")
        class NoRunner:
            def start(self, invocation, context):
                raise AssertionError("agent launched")

        coordinator = ProgramCoordinator(
            self.store, runtime_root=self.root / "readonly-guard",
            profiles=potato.CONFIG["profiles"], runner_backend=NoRunner(),
        )
        with mock.patch("routing.IntelligenceRouter.plan", return_value=writer_plan):
            with self.assertRaisesRegex(
                ProgramDefinitionError, "methodology_binding_required"
            ):
                coordinator.start(program_spec([task("A", kind="agent_readonly")]))
        self.assertEqual(
            self.store.connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0],
            0,
        )

    def test_failed_task_blocks_its_dependants(self):
        run = self.store.create_program_run(
            program_spec([task("A"), task("B", ["A"])]),
            {},
        )
        task_a = self.store.get_task_by_step(run.id, "A")
        attempt = self.store.create_attempt(task_a.id)
        self.store.set_task_state(task_a.id, TaskState.RUNNING)
        self.store.set_attempt_state(attempt.id, AttemptState.RUNNING)
        self.store.set_attempt_state(attempt.id, AttemptState.FAILED)
        self.store.set_task_state(task_a.id, TaskState.BLOCKED)

        frontier = compute_frontier(self.store, run.id)
        self.assertEqual(frontier.failed_incomplete, ("A",))
        self.assertEqual(frontier.blocked, ("B",))
        self.assertEqual(frontier.runnable, ())

    def test_events_are_consumable_from_cursor_after_restart(self):
        run = self.store.create_program_run(program_spec([task("A")]), {})
        first = self.store.append_event(run.id, "task.completed", {"task": "A"})
        self.store.close()
        self.store = SQLiteStore(self.database)
        second = self.store.append_event(run.id, "task.blocked", {"task": "A"})

        events = self.store.list_events_since(run.id, first.id)
        self.assertEqual([event.id for event in events], [second.id])
        self.assertEqual(events[0].event_type, "task.blocked")

    def test_restart_reconciles_attempt_and_resume_uses_new_attempt(self):
        run = self.store.create_program_run(
            program_spec([task("A"), task("B", ["A"])]),
            {},
        )
        task_a = self.store.get_task_by_step(run.id, "A")
        old_attempt = self.store.create_attempt(task_a.id)
        self.store.close()
        self.store = SQLiteStore(self.database)
        coordinator = ProgramCoordinator(
            self.store,
            runtime_root=self.root / "runtime",
            executor=RecordingExecutor(),
        )

        outcome = coordinator.resume(run.id)

        self.assertEqual(outcome.frontier.completed, ("A", "B"))
        self.assertEqual(self.store.get_attempt(old_attempt.id).state, AttemptState.INTERRUPTED)
        self.assertEqual(len(self.store.list_attempts(task_a.id)), 2)

    def test_running_without_process_started_is_interrupted_and_late_result_stays_stale(self):
        run = self.store.create_program_run(program_spec([task("A")]), {})
        task_a = self.store.get_task_by_step(run.id, "A")
        old = self.store.create_attempt(task_a.id)
        self.store.set_run_state(run.id, RunState.RUNNING)
        self.store.set_task_state(task_a.id, TaskState.RUNNING)
        self.store.set_attempt_state(old.id, AttemptState.RUNNING)
        coordinator = ProgramCoordinator(self.store, runtime_root=self.root / "runtime",
                                         executor=RecordingExecutor())

        coordinator.reconcile(run.id)
        self.assertEqual(self.store.get_attempt(old.id).state, AttemptState.INTERRUPTED)
        self.assertFalse(self.store.list_active_attempts(run.id))
        self.assertEqual(self.store.list_artifacts(run.id), [])
        interrupted = [event for event in self.store.list_events(run.id)
                       if event.event_type == "attempt.interrupted"]
        self.assertEqual(interrupted[-1].payload["reason"], "process_started_missing")

        status = coordinator.resume(run.id)
        self.assertEqual(status.frontier.completed, ("A",))
        latest = self.store.get_latest_attempt(task_a.id)
        self.assertNotEqual(latest.id, old.id)
        self.assertEqual(self.store.get_attempt(old.id).state, AttemptState.INTERRUPTED)
        before_frontier = compute_frontier(self.store, run.id)
        before_artifacts = self.store.list_artifacts(run.id)
        self.assertFalse(coordinator.accept_outcome(
            run.id, task_a.id, old.id, ProgramTaskOutcome("completed", output="late")))
        self.assertEqual(compute_frontier(self.store, run.id), before_frontier)
        self.assertEqual(self.store.list_artifacts(run.id), before_artifacts)

    def test_dead_started_process_keeps_existing_reconciliation(self):
        run = self.store.create_program_run(program_spec([task("A")]), {})
        task_a = self.store.get_task_by_step(run.id, "A")
        attempt = self.store.create_attempt(task_a.id)
        self.store.set_task_state(task_a.id, TaskState.RUNNING)
        self.store.set_attempt_state(attempt.id, AttemptState.RUNNING)
        self.store.append_event(run.id, "writer.process_started", {"pid": 999999},
                                task_id=task_a.id, attempt_id=attempt.id)
        coordinator = ProgramCoordinator(self.store, runtime_root=self.root / "runtime")
        with mock.patch.object(coordinator, "_pid_is_alive", return_value=False):
            coordinator.reconcile(run.id)
        self.assertEqual(self.store.get_attempt(attempt.id).state, AttemptState.INTERRUPTED)
        interrupted = [event for event in self.store.list_events(run.id)
                       if event.event_type == "attempt.interrupted"]
        self.assertEqual(interrupted[-1].payload["reason"], "process_exited")

    def test_program_cancel_uses_shared_persisted_identity_guard(self):
        run = self.store.create_program_run(program_spec([task("A")]), {})
        task_a = self.store.get_task_by_step(run.id, "A")
        attempt = self.store.create_attempt(task_a.id)
        self.store.set_run_state(run.id, RunState.RUNNING)
        self.store.set_task_state(task_a.id, TaskState.RUNNING)
        self.store.set_attempt_state(attempt.id, AttemptState.RUNNING)
        payload = {
            "pid": 4321, "boot_id": "boot-a", "process_start_id": "start-a",
        }
        self.store.append_event(
            run.id, "program.process_started", payload,
            task_id=task_a.id, attempt_id=attempt.id,
        )
        coordinator = ProgramCoordinator(self.store, runtime_root=self.root / "runtime")

        with mock.patch(
            "program.stop_persisted_process_group",
            return_value=(False, "process_identity_mismatch"),
        ) as stop:
            status = coordinator.cancel(run.id)

        stop.assert_called_once_with(payload, termination_signals=(signal.SIGTERM,))
        self.assertEqual(status.run.state, RunState.BLOCKED)
        self.assertEqual(self.store.get_attempt(attempt.id).state, AttemptState.RUNNING)
        blocked = [
            event for event in self.store.list_events(run.id)
            if event.event_type == "attempt.cancel_blocked"
        ]
        self.assertEqual(blocked[-1].payload, {
            "reason": "process_identity_mismatch", "pid": 4321,
        })

    def test_process_started_without_pid_does_not_block_resume(self):
        run = self.store.create_program_run(program_spec([task("A")]), {})
        task_a = self.store.get_task_by_step(run.id, "A")
        attempt = self.store.create_attempt(task_a.id)
        self.store.set_task_state(task_a.id, TaskState.RUNNING)
        self.store.set_attempt_state(attempt.id, AttemptState.RUNNING)
        self.store.append_event(run.id, "writer.process_started", {"pid": None},
                                task_id=task_a.id, attempt_id=attempt.id)
        coordinator = ProgramCoordinator(self.store, runtime_root=self.root / "runtime",
                                         executor=RecordingExecutor())
        coordinator.reconcile(run.id)
        self.assertEqual(self.store.get_attempt(attempt.id).state, AttemptState.INTERRUPTED)
        self.assertFalse(self.store.list_active_attempts(run.id))
        self.assertEqual(coordinator.resume(run.id).frontier.completed, ("A",))

    def test_late_result_from_old_attempt_is_ignored(self):
        run = self.store.create_program_run(program_spec([task("A")]), {})
        task_a = self.store.get_task_by_step(run.id, "A")
        old_attempt = self.store.create_attempt(task_a.id)
        self.store.set_attempt_state(old_attempt.id, AttemptState.INTERRUPTED)
        current = self.store.create_attempt(task_a.id)
        self.store.set_task_state(task_a.id, TaskState.RUNNING)
        self.store.set_attempt_state(current.id, AttemptState.RUNNING)
        coordinator = ProgramCoordinator(
            self.store,
            runtime_root=self.root / "runtime",
            executor=RecordingExecutor(),
        )
        before_events = self.store.list_events(run.id)
        before_frontier = compute_frontier(self.store, run.id)

        for _ in range(2):
            accepted = coordinator.accept_outcome(
                run.id, task_a.id, old_attempt.id,
                ProgramTaskOutcome("completed", output="late"),
            )
            self.assertFalse(accepted)
        self.assertEqual(self.store.get_attempt(current.id).state, AttemptState.RUNNING)
        self.assertEqual(self.store.get_task(task_a.id).state, TaskState.RUNNING)
        self.assertEqual(self.store.list_artifacts(run.id), [])
        self.assertEqual(compute_frontier(self.store, run.id), before_frontier)
        added = self.store.list_events(run.id)[len(before_events):]
        self.assertEqual([event.event_type for event in added], ["task.late_result_ignored"] * 2)
        self.assertEqual([event.payload["reason"] for event in added], ["not_latest_attempt"] * 2)

    def test_negative_outcomes_are_idempotent_and_preserve_first_diagnostic(self):
        run = self.store.create_program_run(
            program_spec([task("A"), task("B", ["A"])]), {}
        )
        task_a = self.store.get_task_by_step(run.id, "A")
        attempt = self.store.create_attempt(task_a.id)
        self.store.set_task_state(task_a.id, TaskState.RUNNING)
        self.store.set_attempt_state(attempt.id, AttemptState.RUNNING)
        coordinator = ProgramCoordinator(self.store, runtime_root=self.root / "runtime")
        first = ProgramTaskOutcome("failed", reason="original failure")
        second = ProgramTaskOutcome("failed", reason="additional evidence")

        self.assertTrue(coordinator.accept_outcome(run.id, task_a.id, attempt.id, first))
        initial_events = self.store.list_events(run.id)
        self.assertEqual(self.store.get_task(task_a.id).state, TaskState.BLOCKED)
        self.assertTrue(coordinator.accept_outcome(run.id, task_a.id, attempt.id, first))
        self.assertEqual(self.store.list_events(run.id), initial_events)
        self.assertTrue(coordinator.accept_outcome(run.id, task_a.id, attempt.id, second))
        self.assertTrue(coordinator.accept_outcome(run.id, task_a.id, attempt.id, second))
        events = self.store.list_events(run.id)
        failures = [event for event in events if event.event_type == "task.failed"]
        diagnostics = [event for event in events if event.event_type == "task.failure_diagnostic"]
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0].payload["reason"], "original failure")
        self.assertEqual(len(diagnostics), 1)
        self.assertEqual(diagnostics[0].payload["reason"], "additional evidence")
        self.assertEqual(compute_frontier(self.store, run.id).failed_incomplete, ("A",))
        self.assertEqual(compute_frontier(self.store, run.id).blocked, ("B",))

        current = self.store.create_attempt(task_a.id)
        self.store.set_task_state(task_a.id, TaskState.RUNNING)
        self.store.set_attempt_state(current.id, AttemptState.RUNNING)
        self.assertFalse(coordinator.accept_outcome(run.id, task_a.id, attempt.id, first))
        self.assertEqual(self.store.get_attempt(current.id).state, AttemptState.RUNNING)
        self.assertNotIn("A", compute_frontier(self.store, run.id).completed)

    def test_blocked_task_rejects_stale_success_without_any_mutation(self):
        run = self.store.create_program_run(program_spec([task("A")]), {})
        task_a = self.store.get_task_by_step(run.id, "A")
        attempt = self.store.create_attempt(task_a.id)
        self.store.set_task_state(task_a.id, TaskState.BLOCKED)
        self.store.set_attempt_state(attempt.id, AttemptState.RUNNING)
        coordinator = ProgramCoordinator(self.store, runtime_root=self.root / "runtime")
        outcome = ProgramTaskOutcome("completed", output="late success")
        before_events = self.store.list_events(run.id)
        before_frontier = compute_frontier(self.store, run.id)

        self.assertFalse(coordinator.accept_outcome(run.id, task_a.id, attempt.id, outcome))
        self.assertFalse(coordinator.accept_outcome(run.id, task_a.id, attempt.id, outcome))
        self.assertEqual(self.store.get_attempt(attempt.id).state, AttemptState.RUNNING)
        self.assertEqual(self.store.get_task(task_a.id).state, TaskState.BLOCKED)
        self.assertEqual(self.store.list_artifacts(run.id), [])
        added = self.store.list_events(run.id)[len(before_events):]
        self.assertEqual([event.event_type for event in added], ["task.late_result_ignored"] * 2)
        self.assertEqual([event.payload["reason"] for event in added], ["task_not_runnable"] * 2)
        self.assertEqual(compute_frontier(self.store, run.id), before_frontier)

    def test_terminal_digest_rejection_only_adds_non_authoritative_event(self):
        run = self.store.create_program_run(program_spec([task("A")]), {})
        current = self.store.get_task_by_step(run.id, "A")
        attempt = self.store.create_attempt(current.id)
        self.store.set_task_state(current.id, TaskState.RUNNING)
        self.store.set_attempt_state(attempt.id, AttemptState.RUNNING)
        coordinator = ProgramCoordinator(self.store, runtime_root=self.root / "runtime")
        self.assertTrue(coordinator.accept_outcome(
            run.id, current.id, attempt.id, ProgramTaskOutcome("failed", reason="original cause")
        ))
        events_before = self.store.list_events(run.id)
        frontier_before = compute_frontier(self.store, run.id)
        self.assertFalse(coordinator.accept_outcome(
            run.id, current.id, attempt.id, ProgramTaskOutcome("completed", output="late")
        ))
        added = self.store.list_events(run.id)[len(events_before):]
        self.assertEqual([(event.event_type, event.payload["reason"]) for event in added],
                         [("task.late_result_ignored", "terminal_digest")])
        self.assertEqual(self.store.get_task(current.id).state, TaskState.BLOCKED)
        self.assertEqual(self.store.get_attempt(attempt.id).state, AttemptState.FAILED)
        self.assertEqual(self.store.list_artifacts(run.id), [])
        self.assertEqual(compute_frontier(self.store, run.id), frontier_before)
        self.assertEqual(next(event for event in self.store.list_events(run.id)
                              if event.event_type == "task.failed").payload["reason"], "original cause")

    def test_acceptance_error_blocks_run_and_records_exact_cause(self):
        run = self.store.create_program_run(program_spec([task("A")]), {})

        class RejectingCoordinator(ProgramCoordinator):
            def accept_outcome(self, run_id, task_id, attempt_id, outcome):
                raise RelationshipIntegrityError("foreign evidence")

        coordinator = RejectingCoordinator(
            self.store, runtime_root=self.root / "runtime", executor=RecordingExecutor()
        )
        status = coordinator.resume(run.id)
        task_a = self.store.get_task_by_step(run.id, "A")
        attempt = self.store.get_latest_attempt(task_a.id)
        self.assertEqual(status.run.state.value, "blocked")
        self.assertEqual(task_a.state, TaskState.BLOCKED)
        self.assertEqual(attempt.state, AttemptState.FAILED)
        errors = [event for event in self.store.list_events(run.id)
                  if event.event_type == "task.acceptance_error"]
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0].payload["reason"], "foreign evidence")
        self.assertEqual(errors[0].payload["error_type"], "RelationshipIntegrityError")
        blocked = [event for event in self.store.list_events(run.id)
                   if event.event_type == "run.blocked"]
        self.assertEqual(len(blocked), 1)
        self.assertEqual(blocked[0].payload["reason"], "acceptance_error")
        self.assertEqual(self.store.list_active_attempts(run.id), [])

    def test_outcome_from_another_task_is_rejected_before_deduplication(self):
        run = self.store.create_program_run(program_spec([task("A"), task("B")]), {})
        task_a = self.store.get_task_by_step(run.id, "A")
        task_b = self.store.get_task_by_step(run.id, "B")
        attempt_b = self.store.create_attempt(task_b.id)
        coordinator = ProgramCoordinator(self.store, runtime_root=self.root / "runtime")
        with self.assertRaises(RelationshipIntegrityError):
            coordinator.accept_outcome(
                run.id, task_a.id, attempt_b.id,
                ProgramTaskOutcome("failed", reason="foreign"),
            )

    def test_scheduler_runs_at_most_four_tasks_in_parallel(self):
        run = self.store.create_program_run(
            program_spec([task(f"T{index}") for index in range(6)]),
            {},
        )
        executor = RecordingExecutor(delay=0.03)
        coordinator = ProgramCoordinator(
            self.store,
            runtime_root=self.root / "runtime",
            executor=executor,
        )

        outcome = coordinator.resume(run.id)

        self.assertEqual(executor.max_active, 4)
        self.assertEqual(len(outcome.frontier.completed), 6)

    def test_verification_expires_when_artifact_or_recipe_changes(self):
        run = self.store.create_program_run(
            program_spec(
                [
                    task("A", kind="writer"),
                    task("I", ["A"], kind="integration"),
                ],
                base_commit="base-1",
            ),
            {},
        )
        task_a = self.store.get_task_by_step(run.id, "A")
        attempt = self.store.create_attempt(task_a.id)
        self.store.set_task_state(task_a.id, TaskState.RUNNING)
        self.store.set_attempt_state(attempt.id, AttemptState.RUNNING)
        artifact_path = self.root / "artifact.bin"
        artifact_path.write_bytes(b"candidate")
        digest = hashlib.sha256(artifact_path.read_bytes()).hexdigest()
        artifact = self.store.record_artifact(
            run.id,
            ArtifactKind.SOURCE_SNAPSHOT,
            str(artifact_path),
            task_id=task_a.id,
            attempt_id=attempt.id,
            metadata={"sha256": digest, "base_commit": "base-1"},
        )
        self.store.set_attempt_state(attempt.id, AttemptState.COMPLETED)
        self.store.set_task_state(task_a.id, TaskState.COMPLETED)
        recipe = {"id": "check", "command": ["true"], "expect": "success"}
        self.assertEqual(compute_frontier(self.store, run.id).ready_to_integrate, ())
        self.assertEqual(compute_frontier(self.store, run.id).blocked, ("I",))
        verification = self.store.record_verification(
            run.id,
            VerificationKind.COMMAND,
            VerificationVerdict.PASSED,
            task_id=task_a.id,
            attempt_id=attempt.id,
            details={
                "artifact_id": artifact.id,
                "artifact_sha256": digest,
                "base_commit": "base-1",
                "recipe_digest": recipe_digest([recipe]),
                "recipe": recipe,
                "required": True,
            },
        )
        evidence_path = self.root / "evidence.json"
        evidence_path.write_text("{}\n")
        self.store.record_artifact(
            run.id,
            ArtifactKind.EVIDENCE,
            str(evidence_path),
            task_id=task_a.id,
            attempt_id=attempt.id,
            metadata={
                "sha256": hashlib.sha256(evidence_path.read_bytes()).hexdigest(),
                "verification_id": verification.id,
            },
        )

        self.assertTrue(
            verification_is_applicable(
                self.store, verification, artifact, recipe, "base-1"
            )
        )
        self.assertEqual(compute_frontier(self.store, run.id).ready_to_integrate, ("A",))
        self.assertEqual(compute_frontier(self.store, run.id).runnable, ("I",))
        artifact_path.write_bytes(b"tampered")
        self.assertFalse(
            verification_is_applicable(
                self.store, verification, artifact, recipe, "base-1"
            )
        )
        self.assertEqual(compute_frontier(self.store, run.id).ready_to_integrate, ())
        self.assertEqual(compute_frontier(self.store, run.id).blocked, ("I",))
        artifact_path.write_bytes(b"candidate")
        changed_recipe = {**recipe, "command": ["false"]}
        self.assertFalse(
            verification_is_applicable(
                self.store, verification, artifact, changed_recipe, "base-1"
            )
        )

    def _source_repo(self):
        source = self.root / "source"
        source.mkdir()
        git(source, "init", "-q")
        git(source, "config", "user.name", "Test User")
        git(source, "config", "user.email", "user@example.test")
        (source / "one.txt").write_text("base one\n")
        (source / "two.txt").write_text("base two\n")
        git(source, "add", ".")
        git(source, "commit", "-q", "-m", "base")
        return source, git(source, "rev-parse", "HEAD")

    def _candidate(self, run, task_record, source, base, filename, content, label):
        attempt = self.store.create_attempt(task_record.id)
        workspace = create_writer_clone(
            source,
            base,
            self.root / "candidate-workspaces",
            run_id=run.id,
            attempt_id=label,
        )
        (workspace.path / filename).write_text(content)
        frozen = freeze_candidate(
            workspace,
            inspect_changes(workspace),
            self.root / "candidate-artifacts",
        )
        return self.store.record_artifact(
            run.id,
            ArtifactKind.SOURCE_SNAPSHOT,
            str(frozen.package_path),
            task_id=task_record.id,
            attempt_id=attempt.id,
            metadata={
                "sha256": frozen.sha256,
                "manifest": frozen.manifest,
                "role": "candidate",
                "base_commit": base,
            },
        )

    def test_two_artifacts_are_integrated_and_revalidated_off_checkout(self):
        source, base = self._source_repo()
        spec = program_spec(
            [task("A", kind="writer"), task("B", kind="writer"), task("I", ["A", "B"], kind="integration")],
            repository_path=str(source),
            base_commit=base,
        )
        run = self.store.create_program_run(spec, {})
        task_a, task_b, integration_task = self.store.list_tasks(run.id)
        artifact_a = self._candidate(run, task_a, source, base, "one.txt", "changed one\n", "writer-a")
        artifact_b = self._candidate(run, task_b, source, base, "two.txt", "changed two\n", "writer-b")
        integration_attempt = self.store.create_attempt(integration_task.id)
        recipe = {
            "id": "integrated-check",
            "command": [
                sys.executable,
                "-c",
                "from pathlib import Path; assert Path('one.txt').read_text() == 'changed one\\n'; assert Path('two.txt').read_text() == 'changed two\\n'; print('1 passed')",
            ],
            "expect": "success",
        }

        outcome = integrate_artifacts(
            store=self.store,
            run_id=run.id,
            task_id=integration_task.id,
            attempt_id=integration_attempt.id,
            source_repo=source,
            base_commit=base,
            artifacts=[artifact_a, artifact_b],
            recipes=[recipe],
            runtime_root=self.root / "integration",
            command_admission=CommandAdmission(self.root / "integration"),
        )

        self.assertEqual(outcome.status, "completed")
        self.assertIsNotNone(outcome.artifact)
        self.assertEqual(outcome.artifact.metadata["component_artifact_ids"], [artifact_a.id, artifact_b.id])
        self.assertTrue(outcome.verifications)
        self.assertTrue(
            verification_is_applicable(
                self.store,
                outcome.verifications[0],
                outcome.artifact,
                recipe,
                base,
            )
        )
        ledger = verification_ledger(self.store, run.id)
        integrated_entry = next(
            entry
            for entry in ledger
            if entry.artifact_id == outcome.artifact.id
        )
        self.assertTrue(integrated_entry.applicable)
        self.assertEqual(integrated_entry.attempt_id, integration_attempt.id)
        self.assertTrue(integrated_entry.evidence_ids)
        self.assertEqual(git(source, "status", "--porcelain"), "")
        self.assertEqual((source / "one.txt").read_text(), "base one\n")

    def test_separately_green_artifacts_are_not_ready_when_combination_regresses(self):
        source, base = self._source_repo()
        run = self.store.create_program_run(
            program_spec(
                [
                    task("A", kind="writer"),
                    task("B", kind="writer"),
                    task("I", ["A", "B"], kind="integration"),
                ],
                repository_path=str(source),
                base_commit=base,
            ),
            {},
        )
        task_a, task_b, integration_task = self.store.list_tasks(run.id)
        artifact_a = self._candidate(
            run, task_a, source, base, "one.txt", "changed one\n", "green-a"
        )
        artifact_b = self._candidate(
            run, task_b, source, base, "two.txt", "changed two\n", "green-b"
        )
        verifier = OfficialVerifier(
            self.store, self.root / "separate-checks",
            command_admission=CommandAdmission(self.root / "separate-checks"),
        )
        recipes = (
            {
                "id": "a-alone",
                "command": [
                    sys.executable,
                    "-c",
                    "from pathlib import Path; assert Path('one.txt').read_text() == 'changed one\\n'; assert Path('two.txt').read_text() == 'base two\\n'; print('1 passed')",
                ],
                "expect": "success",
            },
            {
                "id": "b-alone",
                "command": [
                    sys.executable,
                    "-c",
                    "from pathlib import Path; assert Path('one.txt').read_text() == 'base one\\n'; assert Path('two.txt').read_text() == 'changed two\\n'; print('1 passed')",
                ],
                "expect": "success",
            },
        )
        separate_a = verifier.run_candidate_checks(
            run_id=run.id,
            task_id=task_a.id,
            attempt_id=artifact_a.attempt_id,
            source_repo=source,
            base_commit=base,
            artifact=artifact_a,
            recipes=[recipes[0]],
        )
        separate_b = verifier.run_candidate_checks(
            run_id=run.id,
            task_id=task_b.id,
            attempt_id=artifact_b.attempt_id,
            source_repo=source,
            base_commit=base,
            artifact=artifact_b,
            recipes=[recipes[1]],
        )
        self.assertEqual((separate_a.status, separate_b.status), ("passed", "passed"))

        integration_attempt = self.store.create_attempt(integration_task.id)
        combined_recipe = {
            "id": "combined-regression",
            "command": [
                sys.executable,
                "-c",
                "from pathlib import Path; assert not (Path('one.txt').read_text() == 'changed one\\n' and Path('two.txt').read_text() == 'changed two\\n'), 'combined regression'; print('1 passed')",
            ],
            "expect": "success",
        }
        integrated = integrate_artifacts(
            store=self.store,
            run_id=run.id,
            task_id=integration_task.id,
            attempt_id=integration_attempt.id,
            source_repo=source,
            base_commit=base,
            artifacts=[artifact_a, artifact_b],
            recipes=[combined_recipe],
            runtime_root=self.root / "combined-regression",
            command_admission=CommandAdmission(self.root / "combined-regression"),
        )

        self.assertEqual(integrated.status, "failed")
        self.assertEqual(integrated.verifications[0].verdict, VerificationVerdict.FAILED)
        self.assertNotIn("I", compute_frontier(self.store, run.id).ready_to_integrate)
        self.assertEqual(git(source, "status", "--porcelain"), "")

    def test_integration_conflict_is_explicit_and_checkout_stays_intact(self):
        source, base = self._source_repo()
        run = self.store.create_program_run(
            program_spec(
                [task("A", kind="writer"), task("B", kind="writer"), task("I", ["A", "B"], kind="integration")],
                repository_path=str(source),
                base_commit=base,
            ),
            {},
        )
        task_a, task_b, integration_task = self.store.list_tasks(run.id)
        artifact_a = self._candidate(run, task_a, source, base, "one.txt", "first change\n", "conflict-a")
        artifact_b = self._candidate(run, task_b, source, base, "one.txt", "second change\n", "conflict-b")
        integration_attempt = self.store.create_attempt(integration_task.id)

        with self.assertRaises(IntegrationConflictError):
            integrate_artifacts(
                store=self.store,
                run_id=run.id,
                task_id=integration_task.id,
                attempt_id=integration_attempt.id,
                source_repo=source,
                base_commit=base,
                artifacts=[artifact_a, artifact_b],
                recipes=[],
                runtime_root=self.root / "integration-conflict",
                command_admission=CommandAdmission(self.root / "integration-conflict"),
            )

        self.assertEqual(self.store.get_task(integration_task.id).state, TaskState.BLOCKED)
        self.assertEqual(self.store.get_attempt(integration_attempt.id).state, AttemptState.FAILED)
        self.assertEqual(git(source, "status", "--porcelain"), "")
        self.assertEqual((source / "one.txt").read_text(), "base one\n")


if __name__ == "__main__":
    unittest.main()
