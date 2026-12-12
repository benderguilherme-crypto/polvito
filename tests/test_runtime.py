import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit
import sqlite3
import hashlib
import signal
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import process_identity
from models import ArtifactKind, AttemptState, RunState, TaskState
from runner import RunnerResult
from runtime import (
    WriterExecutionError,
    WriterCancelledError,
    WriterRuntime,
    WriterStopUnconfirmedError,
    WriterTimeoutError,
)
from store import SQLiteStore
from verify import verify_candidate_artifact


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


class PersistedProcessIdentityTests(unittest.TestCase):
    def setUp(self):
        self.identity = {
            "pid": 4321,
            "boot_id": "boot-a",
            "process_start_id": "start-a",
        }

    def test_linux_stat_parser_handles_spaces_and_parentheses(self):
        tail = " ".join(["S", *(str(value) for value in range(4, 23))])
        self.assertEqual(
            process_identity._parse_linux_process_start(
                f"4321 (worker (local) name) {tail}"
            ),
            "22",
        )

    def test_matching_identity_allows_signal(self):
        with mock.patch(
            "process_identity.process_identity",
            side_effect=[self.identity, self.identity, None],
        ), mock.patch("process_identity._pid_is_alive", return_value=False), \
             mock.patch("process_identity.os.killpg") as killpg:
            stopped, reason = process_identity.stop_persisted_process_group(self.identity)

        self.assertTrue(stopped)
        self.assertEqual(reason, "process_exited")
        killpg.assert_called_once_with(4321, signal.SIGTERM)

    def test_post_signal_unavailable_identity_waits_for_delayed_zombie_reap(self):
        with mock.patch(
            "process_identity.process_identity",
            side_effect=[self.identity, self.identity, None, None, None],
        ), mock.patch(
            "process_identity._pid_is_alive", side_effect=[True, True, False]
        ), mock.patch("process_identity.os.killpg") as killpg:
            stopped, reason = process_identity.stop_persisted_process_group(
                self.identity,
                confirmation_timeout=1,
                poll_interval=0,
            )

        self.assertTrue(stopped)
        self.assertEqual(reason, "process_exited")
        killpg.assert_called_once_with(4321, signal.SIGTERM)

    def test_post_signal_unavailable_identity_never_allows_escalation(self):
        with mock.patch(
            "process_identity.process_identity",
            side_effect=[self.identity, self.identity, None, None],
        ), mock.patch(
            "process_identity._pid_is_alive", side_effect=[True, True]
        ), mock.patch(
            "process_identity.time.monotonic", side_effect=[0, 0.5, 1.0]
        ), mock.patch("process_identity.time.sleep"), \
             mock.patch("process_identity.os.killpg") as killpg:
            stopped, reason = process_identity.stop_persisted_process_group(
                self.identity,
                confirmation_timeout=1,
                poll_interval=0.1,
            )

        self.assertFalse(stopped)
        self.assertEqual(reason, "process_identity_unavailable")
        killpg.assert_called_once_with(4321, signal.SIGTERM)

    def test_process_started_payload_persists_complete_identity(self):
        with mock.patch("process_identity.process_identity", return_value=self.identity):
            self.assertEqual(process_identity.process_started_payload(4321), self.identity)

    def test_recycled_pid_never_receives_a_signal(self):
        current = {**self.identity, "process_start_id": "start-b"}
        with mock.patch("process_identity.process_identity", return_value=current), \
             mock.patch("process_identity.os.killpg") as killpg:
            stopped, reason = process_identity.stop_persisted_process_group(self.identity)

        self.assertFalse(stopped)
        self.assertEqual(reason, "process_identity_mismatch")
        killpg.assert_not_called()

    def test_reboot_identity_never_receives_a_signal(self):
        current = {**self.identity, "boot_id": "boot-b"}
        with mock.patch("process_identity.process_identity", return_value=current), \
             mock.patch("process_identity.os.killpg") as killpg:
            stopped, reason = process_identity.stop_persisted_process_group(self.identity)

        self.assertFalse(stopped)
        self.assertEqual(reason, "process_identity_mismatch")
        killpg.assert_not_called()

    def test_unreadable_current_identity_fails_closed(self):
        with mock.patch("process_identity.process_identity", return_value=None), \
             mock.patch("process_identity._pid_is_alive", return_value=True), \
             mock.patch("process_identity.os.killpg") as killpg:
            stopped, reason = process_identity.stop_persisted_process_group(self.identity)

        self.assertFalse(stopped)
        self.assertEqual(reason, "process_identity_unavailable")
        killpg.assert_not_called()

    def test_legacy_pid_without_identity_fails_closed(self):
        with mock.patch("process_identity._pid_is_alive", return_value=True), \
             mock.patch("process_identity.os.killpg") as killpg:
            stopped, reason = process_identity.stop_persisted_process_group({"pid": 4321})

        self.assertFalse(stopped)
        self.assertEqual(reason, "process_identity_missing")
        killpg.assert_not_called()

    def test_process_already_gone_keeps_successful_cancel_semantics(self):
        with mock.patch("process_identity.process_identity", return_value=None), \
             mock.patch("process_identity._pid_is_alive", return_value=False), \
             mock.patch("process_identity.os.killpg") as killpg:
            stopped, reason = process_identity.stop_persisted_process_group(self.identity)

        self.assertTrue(stopped)
        self.assertEqual(reason, "process_exited")
        killpg.assert_not_called()


class FakeRunner:
    def __init__(self, mode: str):
        self.mode = mode
        self.started = False
        self.stopped = False

    def describe(self, profile):
        return {"adapter": profile["adapter"]}

    def start(self, invocation, execution_context):
        self.started = True
        if self.mode == "success_write":
            (execution_context.workspace / "app.py").write_text("print('writer')\n")
        return object()

    def poll(self, handle):
        if self.mode == "unstoppable":
            return RunnerResult("running", None, None, None, None, {})
        if self.mode == "timeout" and not self.stopped:
            return RunnerResult("running", None, None, None, None, {})
        if self.mode == "crash":
            return RunnerResult("failed", None, 7, "process_exit_7", None, {})
        if self.mode == "timeout":
            return RunnerResult("failed", None, -15, "stopped", None, {})
        return RunnerResult("completed", "done", 0, None, None, {})

    def stop(self, handle, force=False):
        self.stopped = True
        return self.poll(handle)


class WriterRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.source = self.root / "source"
        self.source.mkdir()
        git(self.source, "init", "-q")
        git(self.source, "config", "user.name", "Test User")
        git(self.source, "config", "user.email", "user@example.test")
        (self.source / "app.py").write_text("print('base')\n")
        git(self.source, "add", "app.py")
        git(self.source, "commit", "-q", "-m", "initial")
        self.base_commit = git(self.source, "rev-parse", "HEAD")
        self.store = SQLiteStore(self.root / "runtime.db")
        self.run = self.store.create_run({"request": "write"}, {})
        self.task = self.store.list_tasks(self.run.id)[1]
        self.profile = {
            "id": "codex-writer",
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
        }

    def tearDown(self):
        self.store.close()
        self.temp_dir.cleanup()

    def make_runtime(self, fake_runner):
        return WriterRuntime(
            store=self.store,
            profiles={self.profile["id"]: self.profile},
            runtime_root=self.root / "potato",
            runner_backend=fake_runner,
            poll_interval=0,
            stop_confirmation_timeout=0.1,
        )

    def test_second_active_writer_for_same_task_is_rejected(self):
        self.store.create_attempt(self.task.id)
        fake_runner = FakeRunner("success")

        with self.assertRaises(sqlite3.IntegrityError):
            self.make_runtime(fake_runner).run_writer(
                run_id=self.run.id,
                task_id=self.task.id,
                profile_id=self.profile["id"],
                prompt="write",
                source_repo=self.source,
                base_commit=self.base_commit,
                change_scope=["app.py"],
                timeout_seconds=1,
            )

        self.assertFalse(fake_runner.started)

    def test_successful_writer_freezes_changes_without_touching_human_checkout(self):
        outcome = self.make_runtime(FakeRunner("success_write")).run_writer(
            run_id=self.run.id,
            task_id=self.task.id,
            profile_id=self.profile["id"],
            prompt="write",
            source_repo=self.source,
            base_commit=self.base_commit,
            change_scope=["app.py"],
            timeout_seconds=1,
        )

        self.assertEqual(outcome.artifact.kind, ArtifactKind.SOURCE_SNAPSHOT)
        self.assertTrue(Path(outcome.artifact.location).is_file())
        self.assertEqual((self.source / "app.py").read_text(), "print('base')\n")
        self.assertEqual(self.store.get_attempt(outcome.artifact.attempt_id).state, AttemptState.COMPLETED)
        self.assertEqual(self.store.get_task(self.task.id).state, TaskState.COMPLETED)

    def test_cleanup_failure_quarantines_clone_without_invalidating_writer_success(self):
        with mock.patch("runtime.destroy_writer_clone", side_effect=PermissionError("cleanup denied")):
            outcome = self.make_runtime(FakeRunner("success_write")).run_writer(
                run_id=self.run.id, task_id=self.task.id,
                profile_id=self.profile["id"], prompt="write",
                source_repo=self.source, base_commit=self.base_commit,
                change_scope=["app.py"], timeout_seconds=1)

        clone = self.root / "potato" / "workspaces" / self.run.id / outcome.artifact.attempt_id
        self.assertFalse(clone.exists())
        self.assertTrue(any((self.root / "potato" / "quarantine" / self.run.id).rglob(".git")))
        self.assertEqual(self.store.get_attempt(outcome.artifact.attempt_id).state, AttemptState.COMPLETED)
        self.assertEqual(self.store.get_task(self.task.id).state, TaskState.COMPLETED)
        self.assertEqual(self.store.get_run(self.run.id).state, RunState.RUNNING)
        self.assertEqual([artifact.id for artifact in self.store.list_artifacts(self.run.id)],
                         [outcome.artifact.id])
        verify_candidate_artifact(outcome.artifact, self.base_commit)
        events = self.store.list_events(self.run.id)
        self.assertEqual(events[-2].event_type, "writer.artifact_frozen")
        self.assertEqual(events[-1].event_type, "writer.clone_cleanup_failed")
        self.assertEqual(events[-1].payload["quarantine_status"], "moved")
        self.assertEqual(events[-1].payload["error"], "cleanup denied")
        self.assertFalse(any(event.event_type == "task.late_result_ignored" for event in events))

    def test_destroy_and_quarantine_failures_leave_success_authoritative(self):
        with mock.patch("runtime.destroy_writer_clone", side_effect=OSError("destroy failed")), \
             mock.patch("runtime.quarantine_clone", side_effect=PermissionError("move failed")):
            outcome = self.make_runtime(FakeRunner("success_write")).run_writer(
                run_id=self.run.id, task_id=self.task.id,
                profile_id=self.profile["id"], prompt="write",
                source_repo=self.source, base_commit=self.base_commit,
                change_scope=["app.py"], timeout_seconds=1)

        clone = self.root / "potato" / "workspaces" / self.run.id / outcome.artifact.attempt_id
        self.assertTrue(clone.is_dir())
        self.assertEqual(self.store.get_attempt(outcome.artifact.attempt_id).state, AttemptState.COMPLETED)
        self.assertEqual(self.store.get_task(self.task.id).state, TaskState.COMPLETED)
        self.assertEqual(self.store.get_run(self.run.id).state, RunState.RUNNING)
        self.assertEqual([artifact.id for artifact in self.store.list_artifacts(self.run.id)],
                         [outcome.artifact.id])
        verify_candidate_artifact(outcome.artifact, self.base_commit)
        events = self.store.list_events(self.run.id)
        self.assertEqual(events[-2].event_type, "writer.artifact_frozen")
        self.assertEqual(events[-1].event_type, "writer.clone_cleanup_failed")
        self.assertEqual(events[-1].payload["quarantine_status"], "failed")
        self.assertEqual(events[-1].payload["quarantine_error"], "move failed")
        self.assertFalse(any(event.event_type == "task.late_result_ignored" for event in events))

    def test_three_successful_writers_leave_durable_packages_without_clones(self):
        artifacts = []
        for index in range(3):
            run = self.run if index == 0 else self.store.create_run({"request": f"write-{index}"}, {})
            task = self.task if index == 0 else self.store.get_task_by_step(run.id, "implement")
            outcome = self.make_runtime(FakeRunner("success_write")).run_writer(
                run_id=run.id, task_id=task.id, profile_id=self.profile["id"],
                prompt="write", source_repo=self.source, base_commit=self.base_commit,
                change_scope=["app.py"], timeout_seconds=1)
            artifacts.append(outcome.artifact)
            clone = self.root / "potato" / "workspaces" / run.id / outcome.artifact.attempt_id
            self.assertFalse(clone.exists())
        self.assertEqual(len(list((self.root / "potato" / "workspaces").rglob(".git"))), 0)
        self.assertEqual(list((self.root / "potato" / "workspaces").iterdir()), [])
        for artifact in artifacts:
            package = Path(artifact.location)
            self.assertTrue(package.is_file())
            self.assertEqual(hashlib.sha256(package.read_bytes()).hexdigest(), artifact.metadata["sha256"])
            manifest, diff = verify_candidate_artifact(artifact, self.base_commit)
            self.assertEqual(manifest["modified"], ["app.py"])
            self.assertIn(b"writer", diff)
        self.assertEqual((self.source / "app.py").read_text(), "print('base')\n")
        self.assertEqual(git(self.source, "status", "--porcelain"), "")

    def test_fsync_failure_never_records_candidate_artifact(self):
        with mock.patch("durability.os.fsync", side_effect=OSError("simulated fsync failure")):
            with self.assertRaisesRegex(OSError, "simulated fsync failure"):
                self.make_runtime(FakeRunner("success_write")).run_writer(
                    run_id=self.run.id, task_id=self.task.id,
                    profile_id=self.profile["id"], prompt="write",
                    source_repo=self.source, base_commit=self.base_commit,
                    change_scope=["app.py"], timeout_seconds=1)
        self.assertEqual(self.store.list_artifacts(self.run.id), [])
        self.assertFalse(list((self.root / "potato" / "artifacts").rglob("candidate.zip")))
        self.assertEqual(self.store.get_task(self.task.id).state, TaskState.BLOCKED)
        self.assertFalse(self.store.list_active_attempts(self.run.id))

    def test_cancelled_writer_keeps_quarantine_and_no_candidate(self):
        self.store.append_event(self.run.id, "run.cancel_requested", {})
        with self.assertRaises(WriterCancelledError):
            self.make_runtime(FakeRunner("timeout")).run_writer(
                run_id=self.run.id, task_id=self.task.id,
                profile_id=self.profile["id"], prompt="write",
                source_repo=self.source, base_commit=self.base_commit,
                change_scope=["app.py"], timeout_seconds=1)
        self.assertEqual(self.store.list_artifacts(self.run.id), [])
        self.assertFalse(any((self.root / "potato" / "workspaces").rglob(".git")))
        self.assertTrue(any((self.root / "potato" / "quarantine").rglob(".git")))

    def test_timeout_and_crash_never_create_canonical_artifact(self):
        for mode, expected_error in (
            ("timeout", WriterTimeoutError),
            ("crash", WriterExecutionError),
        ):
            with self.subTest(mode=mode):
                run = self.store.create_run({"request": mode}, {})
                task = self.store.list_tasks(run.id)[1]
                runtime = self.make_runtime(FakeRunner(mode))

                with self.assertRaises(expected_error):
                    runtime.run_writer(
                        run_id=run.id,
                        task_id=task.id,
                        profile_id=self.profile["id"],
                        prompt="write",
                        source_repo=self.source,
                        base_commit=self.base_commit,
                        change_scope=["app.py"],
                        timeout_seconds=0,
                    )

                count = self.store.connection.execute(
                    "SELECT COUNT(*) FROM artifacts WHERE run_id = ? AND kind = ?",
                    (run.id, ArtifactKind.SOURCE_SNAPSHOT.value),
                ).fetchone()[0]
                attempt = self.store.list_attempts(task.id)[0]
                self.assertEqual(count, 0)
                self.assertIn(attempt.state, {AttemptState.FAILED, AttemptState.INTERRUPTED})
                self.assertEqual(self.store.get_task(task.id).state, TaskState.BLOCKED)
                self.assertFalse((self.root / "potato" / "workspaces" / run.id / attempt.id).exists())
                self.assertTrue(any((self.root / "potato" / "quarantine" / run.id).rglob(".git")))

    def test_unconfirmed_stop_blocks_run_and_never_freezes_artifact(self):
        runtime = self.make_runtime(FakeRunner("unstoppable"))

        with self.assertRaises(WriterStopUnconfirmedError):
            runtime.run_writer(
                run_id=self.run.id,
                task_id=self.task.id,
                profile_id=self.profile["id"],
                prompt="write",
                source_repo=self.source,
                base_commit=self.base_commit,
                change_scope=["app.py"],
                timeout_seconds=0,
            )

        artifact_count = self.store.connection.execute(
            "SELECT COUNT(*) FROM artifacts WHERE run_id = ?",
            (self.run.id,),
        ).fetchone()[0]
        self.assertEqual(artifact_count, 0)
        self.assertEqual(self.store.get_run(self.run.id).state, RunState.BLOCKED)
        self.assertEqual(self.store.get_task(self.task.id).state, TaskState.BLOCKED)


if __name__ == "__main__":
    unittest.main()
