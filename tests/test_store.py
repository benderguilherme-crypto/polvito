import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from models import (
    ArtifactKind,
    AttemptState,
    RunState,
    TaskState,
    TaskStep,
    VerificationKind,
    VerificationVerdict,
)
from store import (
    InvalidTransitionError,
    RelationshipIntegrityError,
    SQLiteStore,
    TerminalTaskError,
)


class SQLiteStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "potato.db"
        self.store = SQLiteStore(self.db_path)

    def tearDown(self):
        self.store.close()
        self.temp_dir.cleanup()

    def create_run(self):
        return self.store.create_run(
            spec={"request": "Implement the requested change"},
            config={"max_attempts": 2},
        )

    def test_create_run_also_creates_the_four_ordered_tasks(self):
        run = self.create_run()

        tasks = self.store.list_tasks(run.id)

        self.assertEqual(run.state, RunState.PENDING)
        self.assertEqual([task.number for task in tasks], [1, 2, 3, 4])
        self.assertEqual(
            [task.step for task in tasks],
            [
                TaskStep.REPRODUCE,
                TaskStep.IMPLEMENT,
                TaskStep.CHECK,
                TaskStep.REVIEW,
            ],
        )

    def test_evidence_fsync_failure_prevents_reference_and_retry_does_not_duplicate(self):
        run = self.create_run()
        task = self.store.get_task_by_step(run.id, TaskStep.CHECK)
        attempt = self.store.create_attempt(task.id)
        evidence = self.db_path.parent / "evidence.json"
        evidence.write_text('{"proof": true}\n')
        with mock.patch("durability.os.fsync", side_effect=OSError("fsync denied")):
            with self.assertRaisesRegex(OSError, "fsync denied"):
                self.store.record_artifact(run.id, ArtifactKind.EVIDENCE, str(evidence),
                                           task_id=task.id, attempt_id=attempt.id)
        self.assertEqual(self.store.list_artifacts(run.id), [])
        recorded = self.store.record_artifact(run.id, ArtifactKind.EVIDENCE, str(evidence),
                                              task_id=task.id, attempt_id=attempt.id)
        self.assertEqual([artifact.id for artifact in self.store.list_artifacts(run.id)], [recorded.id])

    def test_foreign_keys_are_enabled_and_enforced(self):
        enabled = self.store.connection.execute("PRAGMA foreign_keys").fetchone()[0]

        self.assertEqual(enabled, 1)
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.create_task("missing-run", TaskStep.REPRODUCE, 1)

    def test_legal_transitions_are_persisted(self):
        run = self.create_run()
        task = self.store.list_tasks(run.id)[0]
        attempt = self.store.create_attempt(task.id)

        run = self.store.set_run_state(run.id, RunState.RUNNING)
        task = self.store.set_task_state(task.id, TaskState.RUNNING)
        attempt = self.store.set_attempt_state(attempt.id, AttemptState.RUNNING)

        self.assertEqual(run.state, RunState.RUNNING)
        self.assertEqual(task.state, TaskState.RUNNING)
        self.assertEqual(attempt.state, AttemptState.RUNNING)

    def test_illegal_transition_is_rejected_explicitly(self):
        run = self.create_run()

        with self.assertRaises(InvalidTransitionError):
            self.store.set_run_state(run.id, RunState.FINISHED)

        self.assertEqual(self.store.get_run(run.id).state, RunState.PENDING)

    def test_two_active_attempts_for_one_task_are_rejected(self):
        task = self.store.list_tasks(self.create_run().id)[0]
        self.store.create_attempt(task.id)

        with self.assertRaises(sqlite3.IntegrityError):
            self.store.create_attempt(task.id)

    def test_attempt_is_rejected_for_every_terminal_task_state(self):
        for terminal_state in (
            TaskState.COMPLETED,
            TaskState.SKIPPED,
            TaskState.CANCELLED,
        ):
            with self.subTest(state=terminal_state):
                task = self.store.list_tasks(self.create_run().id)[0]
                if terminal_state is TaskState.COMPLETED:
                    self.store.set_task_state(task.id, TaskState.RUNNING)
                self.store.set_task_state(task.id, terminal_state)

                with self.assertRaises(TerminalTaskError):
                    self.store.create_attempt(task.id)

    def test_task_step_is_unique_within_a_run(self):
        run = self.create_run()

        with self.assertRaises(sqlite3.IntegrityError):
            self.store.create_task(run.id, TaskStep.REPRODUCE, 5)

    def test_attempt_number_is_unique_within_a_task(self):
        task = self.store.list_tasks(self.create_run().id)[0]
        attempt = self.store.create_attempt(task.id, number=1)
        self.store.set_attempt_state(attempt.id, AttemptState.CANCELLED)

        with self.assertRaises(sqlite3.IntegrityError):
            self.store.create_attempt(task.id, number=1)

    def test_events_have_increasing_ids_and_cannot_be_changed(self):
        run = self.create_run()
        first = self.store.append_event(run.id, "run.created", {"source": "test"})
        second = self.store.append_event(run.id, "run.started", {"source": "test"})

        self.assertIsInstance(first.id, int)
        self.assertGreater(second.id, first.id)

        with self.assertRaises(sqlite3.IntegrityError):
            self.store.connection.execute(
                "UPDATE events SET event_type = ? WHERE id = ?",
                ("changed", first.id),
            )
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.connection.execute("DELETE FROM events WHERE id = ?", (first.id,))

        self.assertEqual(self.store.list_events(run.id), [first, second])

    def test_cross_entity_relationships_must_be_coherent(self):
        first_run = self.create_run()
        first_task, second_task = self.store.list_tasks(first_run.id)[:2]
        first_attempt = self.store.create_attempt(first_task.id)
        other_run = self.create_run()

        with self.assertRaises(RelationshipIntegrityError):
            self.store.record_artifact(
                other_run.id,
                ArtifactKind.REPORT,
                "report.md",
                task_id=first_task.id,
            )

        with self.assertRaises(RelationshipIntegrityError):
            self.store.record_verification(
                first_run.id,
                VerificationKind.COMMAND,
                VerificationVerdict.PASSED,
                task_id=second_task.id,
                attempt_id=first_attempt.id,
            )

        with self.assertRaises(RelationshipIntegrityError):
            self.store.record_artifact(
                other_run.id,
                ArtifactKind.EVIDENCE,
                "evidence.txt",
                attempt_id=first_attempt.id,
            )

        with self.assertRaises(RelationshipIntegrityError):
            self.store.append_event(
                other_run.id,
                "task.started",
                {},
                task_id=first_task.id,
            )

    def test_data_persists_after_database_is_reopened(self):
        run = self.create_run()
        self.store.set_run_state(run.id, RunState.RUNNING)
        self.store.close()

        self.store = SQLiteStore(self.db_path)
        snapshot = self.store.get_run_snapshot(run.id)

        self.assertEqual(snapshot["run"].state, RunState.RUNNING)
        self.assertEqual(len(snapshot["tasks"]), 4)


if __name__ == "__main__":
    unittest.main()
