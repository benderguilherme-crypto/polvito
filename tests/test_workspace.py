import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit
import hashlib
import json
import os
import stat
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from workspace import (
    ChangeScopeError,
    DirtySourceRepositoryError,
    create_writer_clone,
    freeze_candidate,
    destroy_writer_clone,
    inspect_changes,
    validate_change_scope,
    validate_source_repo,
)


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.source = self.root / "source"
        self.source.mkdir()
        git(self.source, "init", "-q")
        git(self.source, "config", "user.name", "Test User")
        git(self.source, "config", "user.email", "user@example.test")
        (self.source / "app.py").write_text("print('human')\n")
        git(self.source, "add", "app.py")
        git(self.source, "commit", "-q", "-m", "initial")
        self.base_commit = git(self.source, "rev-parse", "HEAD")

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_dirty_source_repository_is_rejected(self):
        (self.source / "app.py").write_text("print('dirty')\n")

        with self.assertRaises(DirtySourceRepositoryError):
            validate_source_repo(self.source, self.base_commit)

    def test_clone_is_independent_at_base_without_remote_or_human_changes(self):
        writer = create_writer_clone(
            self.source,
            self.base_commit,
            self.root / "potato",
            run_id="run-1",
            attempt_id="attempt-1",
        )

        self.assertEqual(git(writer.path, "rev-parse", "HEAD"), self.base_commit)
        self.assertEqual(git(writer.path, "remote"), "")
        self.assertFalse((writer.path / ".git" / "objects" / "info" / "alternates").exists())

        (writer.path / "app.py").write_text("print('writer')\n")

        self.assertEqual((self.source / "app.py").read_text(), "print('human')\n")
        self.assertEqual(git(self.source, "status", "--porcelain"), "")

    def test_out_of_scope_change_is_rejected(self):
        writer = create_writer_clone(
            self.source,
            self.base_commit,
            self.root / "potato",
            run_id="run-1",
            attempt_id="attempt-1",
        )
        (writer.path / "outside.txt").write_text("not allowed\n")
        changes = inspect_changes(writer)

        with self.assertRaises(ChangeScopeError):
            validate_change_scope(changes, ["app.py"])

    def test_frozen_artifact_contains_manifest_diff_and_coherent_hash(self):
        writer = create_writer_clone(
            self.source,
            self.base_commit,
            self.root / "potato",
            run_id="run-1",
            attempt_id="attempt-1",
        )
        (writer.path / "app.py").write_text("print('candidate')\n")
        (writer.path / "new.txt").write_text("new\n")
        changes = inspect_changes(writer)
        validate_change_scope(changes, ["app.py", "new.txt"])

        frozen = freeze_candidate(writer, changes, self.root / "artifacts")

        package_bytes = frozen.package_path.read_bytes()
        self.assertEqual(hashlib.sha256(package_bytes).hexdigest(), frozen.sha256)
        with zipfile.ZipFile(frozen.package_path) as package:
            self.assertEqual(package.namelist(), ["manifest.json", "changes.diff"])
            manifest = json.loads(package.read("manifest.json"))
            diff = package.read("changes.diff").decode()
        self.assertEqual(manifest["base_commit"], self.base_commit)
        self.assertEqual(manifest["created"], ["new.txt"])
        self.assertEqual(manifest["modified"], ["app.py"])
        self.assertIn("print('candidate')", diff)

    def test_candidate_package_fsyncs_file_and_parent_before_hash(self):
        writer = create_writer_clone(self.source, self.base_commit, self.root / "potato",
                                     run_id="sync-run", attempt_id="sync-attempt")
        (writer.path / "app.py").write_text("print('durable')\n")
        seen = []
        real_fsync = os.fsync

        def tracked_fsync(fd):
            seen.append("directory" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file")
            return real_fsync(fd)

        with mock.patch("durability.os.fsync", side_effect=tracked_fsync):
            frozen = freeze_candidate(writer, inspect_changes(writer), self.root / "artifacts")
        self.assertEqual(seen, ["file", "directory"])
        self.assertEqual(hashlib.sha256(frozen.package_path.read_bytes()).hexdigest(), frozen.sha256)

    def test_parent_cleanup_race_does_not_invalidate_clone_removal(self):
        writer = create_writer_clone(self.source, self.base_commit, self.root / "potato",
                                     run_id="race-run", attempt_id="race-attempt")
        parent = writer.path.parent
        original_rmdir = Path.rmdir

        def raced_rmdir(path):
            if path == parent:
                raise FileNotFoundError("already removed by another cleanup")
            return original_rmdir(path)

        with mock.patch.object(Path, "rmdir", raced_rmdir):
            destroy_writer_clone(writer)
        self.assertFalse(writer.path.exists())
        self.assertTrue(self.source.exists())


class LiveFolderCopyTests(unittest.TestCase):
    """S4 : un fichier supprimé pendant la copie d'un dossier vivant (sans Git).

    Observé sous charge (test_v2_admission, 10 échecs sur 40) : le journal SQLite
    `governor.db-wal` d'une autre unité disparaissait entre la liste et la copie,
    `shutil.Error` faisait échouer l'unité. La disparition est rejouée ici sans
    délai : le fichier est supprimé juste après la liste du dossier."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "source"
        self.source.mkdir()
        (self.source / "app.py").write_text("VALUE = 1\n")
        (self.source / "governor.db-wal").write_text("transient")

    def vanishing(self, original):
        def ignore_factory(*args, **kwargs):
            ignore = original(*args, **kwargs)

            def listed(directory, names):
                (self.source / "governor.db-wal").unlink(missing_ok=True)
                return ignore(directory, names)
            return listed
        return ignore_factory

    def test_a_file_removed_during_a_readonly_copy_is_absent_not_an_error(self):
        import workspace

        with mock.patch.object(workspace, "_readonly_ignore",
                               self.vanishing(workspace._readonly_ignore)):
            copy = workspace.create_readonly_snapshot(
                self.source, self.root / "snapshots", execution_id="live-copy")
        self.assertEqual((copy / "app.py").read_text(), "VALUE = 1\n")
        self.assertFalse((copy / "governor.db-wal").exists())

    def test_a_file_removed_during_a_frozen_copy_is_absent_not_an_error(self):
        import workspace

        with mock.patch.object(workspace, "_frozen_ignore",
                               self.vanishing(workspace._frozen_ignore)):
            frozen = workspace.freeze_sources(self.source, self.root / "runtime",
                                              freeze_id="live-freeze")
        self.assertTrue((Path(frozen["path"]) / "app.py").is_file())
        self.assertFalse((Path(frozen["path"]) / "governor.db-wal").exists())

    def test_an_unreadable_file_that_still_exists_stays_an_error(self):
        import shutil

        import workspace

        def refuse(source, destination):
            raise FileNotFoundError(2, "refused", source)  # le fichier existe encore

        with mock.patch.object(shutil, "copy2", refuse), \
                self.assertRaises(shutil.Error):
            workspace.create_readonly_snapshot(
                self.source, self.root / "snapshots", execution_id="still-there")


if __name__ == "__main__":
    unittest.main()
