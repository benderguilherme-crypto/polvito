"""Application au workspace cible de l'artefact exact vérifié par un run APPROVED."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import hashlib
import os
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import potato
import verified_delivery
from models import ArtifactKind, AttemptState, RunState, TaskState
from program import ProgramCoordinator
from store import SQLiteStore
from verification_runtimes import project_identity
from workspace import create_writer_clone, destroy_writer_clone, freeze_candidate, inspect_changes


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def sha(data):
    return hashlib.sha256(data).hexdigest()


NEW = b"def parse():\n    return 'verified'\n"
EDITED = b"VALUE = 2\n"
SCRIPT = b"#!/bin/sh\necho ok\n"


class VerifiedDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        base = Path(self.temporary.name).resolve()
        self.root = base / "runtime"
        self.repo = base / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        git(self.repo, "config", "user.email", "t@example.com")
        git(self.repo, "config", "user.name", "Test")
        (self.repo / "app").mkdir()
        (self.repo / "app" / "existing.py").write_bytes(b"VALUE = 1\n")
        (self.repo / "app" / "obsolete.py").write_bytes(b"OLD = True\n")
        (self.repo / "README.md").write_bytes(b"readme\n")
        (self.repo / "tests").mkdir()
        (self.repo / "tests" / "conftest.py").write_bytes(b"# frozen\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "base")
        self.base = git(self.repo, "rev-parse", "HEAD")
        # Fichiers non suivis préexistants : ils doivent survivre intacts.
        (self.repo / "notes.txt").write_bytes(b"operator notes\n")
        (self.repo / ".serena").mkdir()
        (self.repo / ".serena" / "cache").write_bytes(b"cache\n")
        self.root.mkdir()
        self.store = SQLiteStore(self.root / "runtime.db")

    def tearDown(self):
        self.store.close()
        self.temporary.cleanup()

    # --- fabrication d'un run d'écriture vérifié ------------------------------

    def candidate(self, run_id, edits, attempt_id="writer"):
        clone = create_writer_clone(self.repo, self.base, self.root,
                                    run_id=run_id, attempt_id=attempt_id)
        try:
            for path, content in edits.items():
                target = clone.path / path
                if content is None:
                    target.unlink()
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
                if path.endswith(".sh"):
                    target.chmod(0o755)
            return freeze_candidate(clone, inspect_changes(clone), self.root / "artifacts")
        finally:
            destroy_writer_clone(clone)

    def make_run(self, edits=None, *, verdict="passed", role="writer",
                 change_scope=("**",), protected=("tests/conftest.py",),
                 second_artifact=False, state=RunState.FINISHED, writer_metadata=None):
        edits = edits if edits is not None else {
            "app/tw/one.py": NEW, "app/existing.py": EDITED,
            "app/obsolete.py": None, "bin/run.sh": SCRIPT,
        }
        spec = {
            "workflow": "program.v2c", "request": "feature",
            "base_commit": self.base, "repository_path": str(self.repo),
            # Ce que le gel de spec du programme établit depuis la source (rappel /recall).
            "project_identity": project_identity(self.repo),
            "change_scope": list(change_scope), "protected_paths": list(protected),
            "methodology_binding": {"execution_role": role},
            "tasks": [
                {"id": "implement", "kind": "writer", "objective": "write",
                 "depends_on": [], "required": True},
                {"id": "verify", "kind": "verify", "objective": "check",
                 "depends_on": ["implement"], "required": True},
            ],
        }
        run = self.store.create_program_run(spec, {})
        frozen = self.candidate(run.id, edits)
        tasks = {task.step: task for task in self.store.list_tasks(run.id)}
        writer = self.store.create_attempt(tasks["implement"].id)
        artifact = self.store.record_artifact(
            run.id, ArtifactKind.SOURCE_SNAPSHOT, str(frozen.package_path),
            task_id=tasks["implement"].id, attempt_id=writer.id,
            metadata={"sha256": frozen.sha256, "manifest": frozen.manifest,
                      "base_commit": self.base, **(writer_metadata or {})},
        )
        self.artifact = artifact
        checker = self.store.create_attempt(tasks["verify"].id)
        self.store.record_verification(
            run.id, "command", verdict, task_id=tasks["verify"].id,
            attempt_id=checker.id,
            details={"artifact_id": artifact.id, "required": True,
                     "artifact_sha256": frozen.sha256},
        )
        if second_artifact:
            other = self.candidate(run.id, {"app/tw/one.py": b"other\n"}, "writer-2")
            extra = self.store.record_artifact(
                run.id, ArtifactKind.SOURCE_SNAPSHOT, str(other.package_path),
                task_id=tasks["implement"].id, attempt_id=writer.id,
                metadata={"sha256": other.sha256, "manifest": other.manifest,
                          "base_commit": self.base},
            )
            self.store.record_verification(
                run.id, "command", "passed", task_id=tasks["verify"].id,
                attempt_id=checker.id,
                details={"artifact_id": extra.id, "required": True,
                         "artifact_sha256": other.sha256},
            )
        passed = verdict == "passed"
        for task_id, attempt, ok in ((tasks["implement"].id, writer, True),
                                     (tasks["verify"].id, checker, passed)):
            self.store.set_task_state(task_id, TaskState.RUNNING)
            self.store.set_attempt_state(attempt.id, AttemptState.RUNNING)
            self.store.set_attempt_state(
                attempt.id, AttemptState.COMPLETED if ok else AttemptState.FAILED)
            self.store.set_task_state(
                task_id, TaskState.COMPLETED if ok else TaskState.BLOCKED)
        self.store.set_run_state(run.id, RunState.RUNNING)
        self.store.set_run_state(run.id, state)
        self.frozen = frozen
        return run.id

    def coordinator(self):
        return ProgramCoordinator(self.store, runtime_root=self.root)

    def snapshot(self):
        files = {}
        for path in self.repo.rglob("*"):
            if ".git" in path.relative_to(self.repo).parts or not path.is_file():
                continue
            files[path.relative_to(self.repo).as_posix()] = path.read_bytes()
        return files, git(self.repo, "status", "--porcelain", "--untracked-files=all")

    def delivery_events(self, run_id):
        return [event.event_type for event in self.store.list_events(run_id)
                if event.event_type.startswith("delivery.")]

    # --- chemin nominal ----------------------------------------------------------

    def test_approved_run_writes_exactly_the_verified_artifact(self):
        run_id = self.make_run()
        coordinator = self.coordinator()
        self.assertEqual(coordinator.outcome(run_id)["result"], "approved")

        result = coordinator.deliver(run_id)

        self.assertEqual(result["status"], "applied", result)
        self.assertEqual(result["artifact_sha256"], self.frozen.sha256)
        self.assertEqual((self.repo / "app/tw/one.py").read_bytes(), NEW)
        self.assertEqual((self.repo / "app/existing.py").read_bytes(), EDITED)
        self.assertFalse((self.repo / "app/obsolete.py").exists())
        self.assertTrue(os.access(self.repo / "bin/run.sh", os.X_OK))
        self.assertEqual(result["files"]["app/tw/one.py"], sha(NEW))
        self.assertIsNone(result["files"]["app/obsolete.py"])
        # Le reste est préservé, l'index et HEAD ne bougent pas.
        self.assertEqual((self.repo / "notes.txt").read_bytes(), b"operator notes\n")
        self.assertEqual((self.repo / ".serena/cache").read_bytes(), b"cache\n")
        self.assertEqual((self.repo / "README.md").read_bytes(), b"readme\n")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)
        self.assertEqual(git(self.repo, "diff", "--cached", "--name-only"), "")
        status = subprocess.run(["git", "-C", str(self.repo), "status", "--porcelain",
                                 "--untracked-files=all"], check=True,
                                capture_output=True, text=True).stdout
        self.assertEqual(sorted(status.splitlines()), sorted([
            " D app/obsolete.py", " M app/existing.py", "?? .serena/cache",
            "?? app/tw/one.py", "?? bin/run.sh", "?? notes.txt",
        ]))
        self.assertFalse(list(self.repo.rglob(".potato-apply-*")))
        self.assertEqual(self.delivery_events(run_id),
                         ["delivery.apply_started", "delivery.applied"])
        self.assertEqual(coordinator.outcome(run_id)["delivery"]["status"], "applied")

    def test_created_file_under_an_ignore_rule_is_applied(self):
        (self.repo / ".git/info/exclude").write_text("generated/\n")
        run_id = self.make_run({"generated/out.py": NEW, "app/tw/one.py": NEW})
        result = self.coordinator().deliver(run_id)
        self.assertEqual(result["status"], "applied", result)
        self.assertEqual((self.repo / "generated/out.py").read_bytes(), NEW)

    def test_second_delivery_never_rewrites(self):
        run_id = self.make_run()
        self.coordinator().deliver(run_id)
        with mock.patch.object(verified_delivery, "_write") as write:
            again = self.coordinator().deliver(run_id)
        write.assert_not_called()
        self.assertEqual(again["status"], "already_applied")
        (self.repo / "app/tw/one.py").write_bytes(b"edited by hand\n")
        drift = self.coordinator().deliver(run_id)
        self.assertEqual(drift["status"], "human_required")
        self.assertEqual(drift["reason"], "applied_files_changed_since")
        self.assertEqual((self.repo / "app/tw/one.py").read_bytes(), b"edited by hand\n")

    def test_check_only_writes_nothing_and_records_nothing(self):
        run_id = self.make_run()
        before = self.snapshot()
        result = self.coordinator().deliver(run_id, check_only=True)
        self.assertEqual(result["status"], "ready")
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.delivery_events(run_id), [])

    def test_delivery_never_invokes_a_model(self):
        run_id = self.make_run()
        coordinator = ProgramCoordinator(self.store, runtime_root=self.root,
                                         executor=mock.Mock(), runner_backend=mock.Mock())
        self.assertEqual(coordinator.deliver(run_id)["status"], "applied")
        self.assertEqual(coordinator.executor.mock_calls, [])
        self.assertEqual(coordinator.runner_backend.mock_calls, [])

    # --- jamais avant APPROVED ---------------------------------------------------

    def test_not_approved_run_is_never_applied(self):
        run_id = self.make_run(verdict="failed")
        before = self.snapshot()
        result = self.coordinator().deliver(run_id)
        self.assertEqual(result, {"status": "not_applicable", "reason": "run_not_approved"})
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.delivery_events(run_id), [])

    def test_unfinished_run_is_never_applied(self):
        run_id = self.make_run(state=RunState.BLOCKED)
        self.assertEqual(self.coordinator().deliver(run_id)["status"], "not_applicable")

    def test_readonly_methodology_has_nothing_to_apply(self):
        run_id = self.make_run(role="readonly")
        result = self.coordinator().deliver(run_id)
        self.assertEqual(result["reason"], "methodology_produces_no_change")

    # --- fail closed : rien n'est écrit -----------------------------------------

    def assert_refused(self, run_id, reason):
        before = self.snapshot()
        result = self.coordinator().deliver(run_id)
        self.assertEqual(result["status"], "human_required", result)
        self.assertEqual(result["reason"], reason, result)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.delivery_events(run_id), ["delivery.human_required"])
        return result

    def test_moved_head_refuses(self):
        run_id = self.make_run()
        (self.repo / "README.md").write_bytes(b"next\n")
        git(self.repo, "commit", "-qam", "moved on")
        self.assert_refused(run_id, "target_base_changed")

    def test_tracked_change_elsewhere_refuses(self):
        run_id = self.make_run()
        (self.repo / "README.md").write_bytes(b"work in progress\n")
        self.assert_refused(run_id, "target_has_tracked_changes")

    def test_staged_change_refuses(self):
        run_id = self.make_run()
        (self.repo / "README.md").write_bytes(b"staged\n")
        git(self.repo, "add", "README.md")
        self.assert_refused(run_id, "target_has_tracked_changes")

    def test_untracked_file_on_a_created_path_is_never_overwritten(self):
        run_id = self.make_run()
        (self.repo / "app/tw").mkdir()
        (self.repo / "app/tw/one.py").write_bytes(b"operator draft\n")
        self.assert_refused(run_id, "target_path_occupied")
        self.assertEqual((self.repo / "app/tw/one.py").read_bytes(), b"operator draft\n")

    def test_symlinked_parent_refuses(self):
        run_id = self.make_run({"app/tw/one.py": NEW})
        outside = Path(self.temporary.name) / "outside"
        outside.mkdir()
        (self.repo / "app/tw").symlink_to(outside)
        self.assert_refused(run_id, "target_parent_not_directory")
        self.assertEqual(list(outside.iterdir()), [])

    def test_tampered_package_refuses(self):
        run_id = self.make_run()
        package = self.frozen.package_path
        package.chmod(0o644)
        with zipfile.ZipFile(package, "a") as archive:
            archive.writestr("extra", b"x")
        self.assert_refused(run_id, "artifact_integrity_failed")

    def test_two_verified_artifacts_are_ambiguous(self):
        run_id = self.make_run(second_artifact=True)
        self.assert_refused(run_id, "verified_artifact_ambiguous")

    def test_change_outside_scope_refuses(self):
        run_id = self.make_run(change_scope=("app/**",))
        self.assert_refused(run_id, "outside_change_scope")

    def test_protected_path_content_was_never_verified(self):
        run_id = self.make_run({"app/tw/one.py": NEW, "tests/conftest.py": b"# hacked\n"})
        self.assert_refused(run_id, "protected_path_not_verified")

    # --- échec d'écriture et contrôle final ---------------------------------------

    def test_write_failure_rolls_back_to_the_base(self):
        run_id = self.make_run()
        os.chmod(self.repo / "app/existing.py", 0o600)
        before = self.snapshot()
        real_unlink = os.unlink

        def failing(path, *args, **kwargs):
            # La suppression vient en dernier : tout le reste doit être défait.
            if str(path).endswith("obsolete.py"):
                raise OSError("disk full")
            return real_unlink(path, *args, **kwargs)

        with mock.patch.object(verified_delivery.os, "unlink", side_effect=failing):
            result = self.coordinator().deliver(run_id)
        self.assertEqual(result["status"], "apply_failed", result)
        self.assertEqual(result["reason"], "write_failed_rolled_back")
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(os.stat(self.repo / "app/existing.py").st_mode & 0o777, 0o600)
        self.assertFalse((self.repo / "app/tw").exists())
        self.assertFalse(list(self.repo.rglob(".potato-apply-*")))
        self.assertEqual(self.coordinator().outcome(run_id)["delivery"]["status"],
                         "apply_failed")

    def test_created_path_appearing_during_write_is_not_overwritten(self):
        run_id = self.make_run()
        real_temp = verified_delivery._write_temp

        def intrude(directory, name, data, permissions):
            temp = real_temp(directory, name, data, permissions)
            if name == "one.py":
                (directory / name).write_bytes(b"operator wrote this\n")
            return temp

        with mock.patch.object(verified_delivery, "_write_temp", side_effect=intrude):
            result = self.coordinator().deliver(run_id)
        self.assertEqual(result["status"], "apply_failed", result)
        self.assertEqual(result["reason"], "target_changed_during_write_rolled_back")
        self.assertEqual((self.repo / "app/tw/one.py").read_bytes(), b"operator wrote this\n")
        self.assertEqual((self.repo / "app/existing.py").read_bytes(), b"VALUE = 1\n")
        self.assertFalse(list(self.repo.rglob(".potato-apply-*")))

    def test_modified_file_edited_during_write_is_not_overwritten(self):
        run_id = self.make_run()
        real_temp = verified_delivery._write_temp

        def edit(directory, name, data, permissions):
            if name == "existing.py":
                (directory / name).write_bytes(b"VALUE = 99  # operator\n")
            return real_temp(directory, name, data, permissions)

        with mock.patch.object(verified_delivery, "_write_temp", side_effect=edit):
            result = self.coordinator().deliver(run_id)
        self.assertEqual(result["status"], "apply_failed", result)
        self.assertEqual((self.repo / "app/existing.py").read_bytes(),
                         b"VALUE = 99  # operator\n")
        self.assertFalse((self.repo / "app/tw/one.py").exists())
        self.assertFalse(list(self.repo.rglob(".potato-apply-*")))

    def test_modified_file_keeps_its_permissions(self):
        run_id = self.make_run()
        os.chmod(self.repo / "app/existing.py", 0o600)
        self.assertEqual(self.coordinator().deliver(run_id)["status"], "applied")
        self.assertEqual(os.stat(self.repo / "app/existing.py").st_mode & 0o777, 0o600)

    def test_concurrent_delivery_on_the_same_repository_is_refused_unrecorded(self):
        run_id = self.make_run()
        with verified_delivery._target_lock(self.repo):
            result = self.coordinator().deliver(run_id)
        self.assertEqual(result["reason"], "apply_already_in_progress")
        self.assertEqual(self.delivery_events(run_id), [])
        self.assertEqual(self.coordinator().deliver(run_id)["status"], "applied")

    def test_start_without_outcome_reads_as_interrupted(self):
        run_id = self.make_run()
        self.store.append_event(run_id, "delivery.apply_started", {"target": "x"})
        delivery = self.coordinator().outcome(run_id)["delivery"]
        self.assertEqual(delivery["status"], "apply_interrupted")
        text = "\n".join(potato._delivery_lines(delivery))
        self.assertIn("PARTIALLY written", text)

    def test_already_applied_does_not_need_the_package(self):
        run_id = self.make_run()
        self.coordinator().deliver(run_id)
        self.frozen.package_path.chmod(0o644)
        self.frozen.package_path.unlink()
        self.assertEqual(self.coordinator().deliver(run_id)["status"], "already_applied")

    def test_unexpected_error_is_recorded_not_raised(self):
        run_id = self.make_run()
        with mock.patch.object(verified_delivery, "expected_files",
                               side_effect=KeyError("created")):
            result = self.coordinator().deliver(run_id)
        self.assertEqual(result["status"], "human_required")
        self.assertEqual(result["reason"], "delivery_error")
        self.assertEqual(self.delivery_events(run_id), ["delivery.human_required"])

    def test_post_check_failure_is_not_presented_as_applied(self):
        run_id = self.make_run()
        with mock.patch.object(verified_delivery, "_post_check",
                               return_value=["sha256_mismatch:app/tw/one.py"]):
            result = self.coordinator().deliver(run_id)
        self.assertEqual(result["status"], "human_required")
        self.assertEqual(result["reason"], "post_apply_check_failed")
        self.assertEqual(self.delivery_events(run_id)[-1], "delivery.human_required")

    def test_post_check_sees_a_foreign_change(self):
        run_id = self.make_run({"app/tw/one.py": NEW})
        real_write = verified_delivery._write

        def write_then_intrude(target, files, bases):
            real_write(target, files, bases)
            (self.repo / "intruder.txt").write_bytes(b"x")

        with mock.patch.object(verified_delivery, "_write", side_effect=write_then_intrude):
            result = self.coordinator().deliver(run_id)
        self.assertEqual(result["status"], "human_required")
        self.assertIn("git_status_mismatch", result["detail"])


class DeliveryRenderingTests(unittest.TestCase):
    def outcome(self, delivery):
        return {"execution": "finished", "candidates": {"planned": 0, "completed": 0,
                "missing": []}, "verification": "passed", "result": "approved",
                "reasons": [], "delivery": delivery}

    def test_failed_delivery_is_never_shown_as_finished(self):
        lines = potato._outcome_lines(self.outcome(
            {"status": "human_required", "reason": "target_base_changed",
             "detail": "HEAD x != base y"}))
        text = "\n".join(lines)
        self.assertIn("delivery: HUMAN_REQUIRED — target_base_changed", text)
        self.assertIn("NOT in the workspace", text)

    def test_missing_delivery_is_shown_as_not_applied(self):
        text = "\n".join(potato._outcome_lines(self.outcome(None)))
        self.assertIn("delivery: NOT APPLIED", text)

    def test_applied_delivery_is_shown(self):
        text = "\n".join(potato._outcome_lines(self.outcome(
            {"status": "applied", "target": "/repo", "files": {"a": "1"}})))
        self.assertIn("delivery: APPLIED to /repo — 1 file(s)", text)

    def test_cli_exits_non_zero_when_an_approved_run_is_not_applied(self):
        status = mock.Mock(outcome={"result": "approved",
                                    "delivery": {"status": "human_required"}})
        with self.assertRaises(SystemExit):
            potato._exit_if_not_delivered(status)
        status = mock.Mock(outcome={"result": "approved", "delivery": {"status": "applied"}})
        potato._exit_if_not_delivered(status)

    def test_mission_stages_never_auto_deliver(self):
        source = Path(potato.__file__).read_text()
        start = source.index("status = run_natural_request(")
        self.assertIn("deliver=False", source[start:start + 900])

    def test_cli_delivers_only_after_approval_and_once(self):
        coordinator = mock.Mock()
        coordinator.deliver.return_value = {"status": "applied"}
        status = mock.Mock(outcome={"result": "not_approved", "delivery": None})
        self.assertIs(potato._deliver_after_run(coordinator, status), status)
        status = mock.Mock(outcome={"result": "approved", "delivery": {"status": "applied"}})
        self.assertIs(potato._deliver_after_run(coordinator, status), status)
        coordinator.deliver.assert_not_called()
        status = mock.Mock(outcome={"result": "approved", "delivery": None})
        potato._deliver_after_run(coordinator, status)
        coordinator.deliver.assert_called_once_with(status.run.id)


if __name__ == "__main__":
    unittest.main()
