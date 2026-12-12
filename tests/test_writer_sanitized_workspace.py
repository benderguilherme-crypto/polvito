"""Workspace synthétique du writer : la vue autorisée de base_commit, sans secret.

Le writer est un modèle. Il reçoit un dépôt Git neuf dont l'unique commit
porte exactement les fichiers autorisés de base_commit : aucun secret commité,
aucun historique, aucun objet du dépôt source. Son patch reste identique à
celui d'un clone complet et s'applique au vrai dépôt.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import os
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

from runner import RunnerResult
from runtime import WriterRuntime
from store import SQLiteStore
from workspace import (
    SanitizedWorkspaceError,
    WithheldPathError,
    create_readonly_snapshot,
    create_sanitized_writer_workspace,
    create_writer_clone,
    freeze_candidate,
    inspect_changes,
    validate_withheld_paths,
)


SECRETS = {
    ".env": "CURRENT_SECRET=live-value\n",
    "id_rsa": "-----BEGIN OPENSSH PRIVATE KEY-----current\n",
    "credentials.json": '{"token": "CREDENTIALS_SECRET"}\n',
    "certs/server.pem": "-----BEGIN CERTIFICATE-----PEM_SECRET\n",
}
# Présents seulement dans un commit antérieur à base_commit.
ANCIENT = {"old_token.txt": "ANCIENT_TOKEN=history-only\n", ".env": "ANCIENT_SECRET=v0\n"}
MARKERS = (b"live-value", b"current", b"CREDENTIALS_SECRET", b"PEM_SECRET",
           b"ANCIENT_TOKEN", b"ANCIENT_SECRET")


def git(repo, *args, check=True, binary=False, input=None):
    result = subprocess.run(
        ["git", "-C", str(repo), *args], check=check, capture_output=True,
        text=not binary, input=input,
    )
    return result.stdout if binary else result.stdout.strip()


def write(root, files):
    for name, content in files.items():
        path = Path(root) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def init_repo(root):
    """Historique : un ancien commit avec secrets, puis base_commit."""
    source = Path(root) / "source"
    source.mkdir()
    git(source, "init", "-q")
    git(source, "config", "user.name", "Test User")
    git(source, "config", "user.email", "user@example.test")
    git(source, "config", "core.autocrlf", "false")
    write(source, ANCIENT)
    git(source, "add", ".")
    git(source, "commit", "-q", "-m", "ancient")
    (source / "old_token.txt").unlink()
    write(source, {
        **SECRETS,
        ".env.example": "CURRENT_SECRET=\n",
        "app.py": "VALUE = 1\n",
        "lib/util.py": "def f(): pass\n",
        "lib/remove_me.py": "OLD = True\n",
        "scripts/run.sh": "#!/bin/sh\necho run\n",
        "docs/windows.txt": "line one\r\nline two\r\n",
    })
    (source / "scripts" / "run.sh").chmod(0o755)
    os.symlink("app.py", source / "app_link.py")
    os.symlink("../../outside", source / "escape")
    git(source, "add", ".")
    git(source, "commit", "-q", "-m", "base")
    return source, git(source, "rev-parse", "HEAD")


def tree(path):
    root = Path(path)
    view = {}
    for item in root.rglob("*"):
        relative = item.relative_to(root)
        if ".git" in relative.parts:
            continue
        if item.is_symlink():
            view[relative.as_posix()] = ("link", os.readlink(item))
        elif item.is_file():
            view[relative.as_posix()] = ("file", item.read_bytes(), os.access(item, os.X_OK))
    return view


def all_blobs(repo):
    """Contenu de tous les objets de l'object store (y compris non référencés)."""
    listing = git(repo, "cat-file", "--batch-all-objects", "--batch-check")
    blobs = [line.split()[0] for line in listing.splitlines() if line.split()[1] == "blob"]
    return [git(repo, "cat-file", "blob", oid, binary=True) for oid in blobs]


def edit(path):
    """La même modification « normale » appliquée à un workspace writer."""
    (path / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    (path / "lib" / "new.py").write_text("NEW = 1\n", encoding="utf-8")
    (path / "lib" / "remove_me.py").unlink()
    (path / "lib" / "util.py").chmod(0o755)


class SanitizedWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.source, self.base = init_repo(self.root)

    def tearDown(self):
        self.temporary.cleanup()

    def sanitized(self, attempt="a1"):
        return create_sanitized_writer_workspace(
            self.source, self.base, self.root / "potato", run_id="run", attempt_id=attempt,
        )

    def full_clone(self, attempt="full"):
        return create_writer_clone(
            self.source, self.base, self.root / "potato", run_id="run", attempt_id=attempt,
        )

    def test_committed_secrets_are_absent_from_the_writer_tree(self):
        workspace = self.sanitized()
        view = tree(workspace.path)
        for name in SECRETS:
            self.assertNotIn(name, view)
        self.assertIn(".env.example", view)
        self.assertTrue(view["scripts/run.sh"][2], "executable bit kept")
        self.assertEqual(view["app_link.py"], ("link", "app.py"))
        self.assertNotIn("escape", view)
        self.assertEqual(view["docs/windows.txt"][1], b"line one\r\nline two\r\n")
        self.assertTrue({".env", "id_rsa", "credentials.json", "certs/server.pem",
                         "escape"} <= set(workspace.withheld))

    def test_object_store_and_history_hold_no_secret(self):
        workspace = self.sanitized()
        self.assertEqual(git(workspace.path, "rev-list", "--all").splitlines(),
                         [workspace.diff_base])
        self.assertEqual(git(workspace.path, "rev-parse", "HEAD"), workspace.diff_base)
        for blob in all_blobs(workspace.path):
            for marker in MARKERS:
                self.assertNotIn(marker, blob)
        # Ni le vrai base_commit, ni les blobs secrets ne sont présents.
        self.assertNotEqual(workspace.diff_base, self.base)
        for revision in (self.base, f"{self.base}:.env", f"{self.base}:id_rsa"):
            missing = subprocess.run(
                ["git", "-C", str(workspace.path), "cat-file", "-e",
                 git(self.source, "rev-parse", revision)],
                capture_output=True,
            )
            self.assertNotEqual(missing.returncode, 0, revision)
        self.assertNotIn("CURRENT_SECRET=live", git(workspace.path, "log", "--all", "-p"))

    def test_secret_present_only_in_an_old_commit_is_unreachable(self):
        workspace = self.sanitized()
        ancient = git(self.source, "rev-parse", "HEAD~1:old_token.txt")
        result = subprocess.run(
            ["git", "-C", str(workspace.path), "cat-file", "-e", ancient],
            capture_output=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("ANCIENT", git(workspace.path, "log", "--all", "-p"))

    def test_writer_view_equals_the_readonly_view(self):
        workspace = self.sanitized()
        snapshot = create_readonly_snapshot(
            self.source, self.root / "readonly-root", execution_id="view",
            source_commit=self.base,
        )
        self.assertEqual(tree(workspace.path), tree(snapshot))

    def test_patch_is_byte_identical_to_a_full_clone_and_applies(self):
        sanitized, full = self.sanitized(), self.full_clone()
        edit(sanitized.path)
        edit(full.path)
        ours, reference = inspect_changes(sanitized), inspect_changes(full)
        self.assertEqual(ours.diff, reference.diff)
        self.assertEqual(
            (ours.created, ours.modified, ours.deleted),
            (reference.created, reference.modified, reference.deleted),
        )
        self.assertEqual(ours.base_commit, self.base)
        for mode in ("--index", "--3way"):
            with self.subTest(mode=mode):
                target = self.full_clone(f"apply{mode.strip('-')}")
                applied = subprocess.run(
                    ["git", "-C", str(target.path), "apply", "--binary", mode, "-"],
                    input=ours.diff, capture_output=True,
                )
                self.assertEqual(applied.returncode, 0, applied.stderr)
                self.assertEqual((target.path / "app.py").read_text(), "VALUE = 2\n")
                for name, content in SECRETS.items():
                    self.assertEqual((target.path / name).read_text(), content)

    def test_changeset_and_manifest_never_mention_secrets(self):
        workspace = self.sanitized()
        edit(workspace.path)
        changes = inspect_changes(workspace)
        validate_withheld_paths(changes, workspace.withheld)
        frozen = freeze_candidate(workspace, changes, self.root / "artifacts")
        self.assertEqual(frozen.manifest["base_commit"], self.base)
        with zipfile.ZipFile(frozen.package_path) as package:
            payload = b"".join(package.read(name) for name in package.namelist())
        for name in SECRETS:
            self.assertNotIn(name, changes.paths)
            self.assertNotIn(name.encode(), payload)
        for marker in MARKERS:
            self.assertNotIn(marker, payload)

    def test_writer_cannot_create_or_modify_secret_or_withheld_paths(self):
        for created in (".env", "id_rsa", "config/credentials.json", ".ssh/config",
                        "keys/deploy.pem", "escape", "certs/server.pem"):
            with self.subTest(path=created):
                workspace = self.sanitized(f"w{abs(hash(created))}")
                target = workspace.path / created
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("written by the writer\n", encoding="utf-8")
                with self.assertRaises(WithheldPathError):
                    validate_withheld_paths(inspect_changes(workspace), workspace.withheld)
        normal = self.sanitized("normal")
        edit(normal.path)
        validate_withheld_paths(inspect_changes(normal), normal.withheld)

    def test_failure_leaves_no_partial_workspace(self):
        bad = self.root / "not-a-repo"
        bad.mkdir()
        with self.assertRaises(Exception):
            create_sanitized_writer_workspace(
                bad, self.base, self.root / "potato", run_id="run", attempt_id="bad",
            )
        self.assertFalse((self.root / "potato" / "workspaces" / "run" / "bad").exists())


class ExoticRepositoryTests(unittest.TestCase):
    """Identité prouvée, ou refus nommé : jamais un diff parasite."""

    def repo(self, root, files, attributes=None, name="source"):
        source = Path(root) / name
        source.mkdir()
        git(source, "init", "-q")
        git(source, "config", "user.name", "Test User")
        git(source, "config", "user.email", "user@example.test")
        git(source, "config", "core.autocrlf", "false")
        write(source, files)
        git(source, "add", ".")
        git(source, "commit", "-q", "-m", "files")
        if attributes is not None:
            write(source, {".gitattributes": attributes})
            git(source, "add", ".gitattributes")
            git(source, "commit", "-q", "-m", "attributes")
        return source, git(source, "rev-parse", "HEAD")

    @staticmethod
    def park_on_clean_branch(source):
        """HEAD sur une branche propre : base_commit reste le commit exotique.

        Le checkout humain ne pourrait pas représenter ce commit sans
        paraître modifié ; seule la vue synthétique est alors mise à l'épreuve.
        """
        git(source, "checkout", "-q", "--orphan", "clean")
        git(source, "rm", "-rqf", "--cached", ".")
        git(source, "clean", "-qfdx")
        write(source, {"other.txt": "o\n"})
        git(source, "add", "other.txt")
        git(source, "commit", "-q", "-m", "clean")

    def outcome(self, root, source, base):
        """'clean' si l'identité est prouvée, 'refused' sinon."""
        try:
            workspace = create_sanitized_writer_workspace(
                source, base, Path(root) / "potato", run_id="run", attempt_id="x",
            )
        except SanitizedWorkspaceError as error:
            self.assertTrue(str(error).startswith("sanitized_workspace_not_reproducible"))
            return "refused", None
        # Une identité prouvée n'a aucun diff avant que le writer écrive.
        self.assertEqual(inspect_changes(workspace).paths, ())
        return "clean", workspace

    def test_crlf_without_attributes_is_kept_byte_for_byte(self):
        with tempfile.TemporaryDirectory() as root:
            source, base = self.repo(root, {"a.txt": "x\r\ny\r\n"})
            result, workspace = self.outcome(root, source, base)
            self.assertEqual(result, "clean")
            self.assertEqual((workspace.path / "a.txt").read_bytes(), b"x\r\ny\r\n")

    def test_crlf_blob_under_text_auto_keeps_its_identity(self):
        # Git ne renormalise pas un blob déjà CRLF sous `text=auto` : identité prouvée.
        with tempfile.TemporaryDirectory() as root:
            source, base = self.repo(root, {"a.txt": "x\r\ny\r\n"}, "* text=auto\n")
            result, workspace = self.outcome(root, source, base)
            self.assertEqual(result, "clean")
            self.assertEqual((workspace.path / "a.txt").read_bytes(), b"x\r\ny\r\n")

    def test_crlf_blob_forced_to_text_is_refused(self):
        # `text` / `eol` renormaliseraient le blob CRLF au premier `git add` :
        # un diff parasite absent du vrai changement. Refus fail-closed.
        for attributes in ("* text\n", "* text eol=lf\n", "* text eol=crlf\n"):
            with self.subTest(attributes=attributes), tempfile.TemporaryDirectory() as root:
                source, base = self.repo(root, {"a.txt": "x\r\ny\r\n"}, attributes)
                self.park_on_clean_branch(source)
                self.assertEqual(self.outcome(root, source, base)[0], "refused")
                self.assertFalse((Path(root) / "potato" / "workspaces" / "run" / "x").exists())

    def test_ident_attribute_keeps_raw_content(self):
        with tempfile.TemporaryDirectory() as root:
            source, base = self.repo(root, {"b.txt": "$Id$\n"}, "* ident\n")
            result, workspace = self.outcome(root, source, base)
            self.assertEqual(result, "clean")
            self.assertEqual((workspace.path / "b.txt").read_text(), "$Id$\n")

    def test_export_and_filter_attributes_keep_raw_content(self):
        with tempfile.TemporaryDirectory() as root:
            source, base = self.repo(
                root,
                {"skip.txt": "kept\n", "subst.txt": "$Format:%H$\n",
                 "big.bin": "version https://git-lfs.github.com/spec/v1\noid sha256:0\n"},
                "skip.txt export-ignore\nsubst.txt export-subst\nbig.bin filter=lfs\n",
            )
            result, workspace = self.outcome(root, source, base)
            self.assertEqual(result, "clean")
            self.assertEqual((workspace.path / "skip.txt").read_text(), "kept\n")
            self.assertEqual((workspace.path / "subst.txt").read_text(), "$Format:%H$\n")

    def test_case_only_collision_is_refused_on_case_insensitive_disks(self):
        with tempfile.TemporaryDirectory() as root:
            source, _ = self.repo(root, {"keep.txt": "k\n"})
            for name, content in (("A.txt", "upper\n"), ("a.txt", "lower\n")):
                oid = git(source, "hash-object", "-w", "--stdin", input=content)
                git(source, "update-index", "--add", "--cacheinfo", f"100644,{oid},{name}")
            git(source, "commit", "-q", "-m", "case")
            base = git(source, "rev-parse", "HEAD")
            self.park_on_clean_branch(source)
            probe = Path(root) / "CaseProbe"
            probe.write_text("x")
            insensitive = (Path(root) / "caseprobe").exists()
            result = self.outcome(root, source, base)[0]
            self.assertEqual(result, "refused" if insensitive else "clean")

    def test_submodule_is_withheld_and_protected(self):
        with tempfile.TemporaryDirectory() as root:
            library, _ = self.repo(root, {"x.py": "x\n"}, name="library")
            parent = Path(root) / "parent"
            parent.mkdir()
            git(parent, "init", "-q")
            git(parent, "config", "user.name", "Test User")
            git(parent, "config", "user.email", "user@example.test")
            write(parent, {"main.py": "m\n"})
            git(parent, "add", ".")
            git(parent, "-c", "protocol.file.allow=always", "submodule", "add", "-q",
                str(library), "vendor/lib")
            git(parent, "commit", "-q", "-m", "parent")
            base = git(parent, "rev-parse", "HEAD")
            workspace = create_sanitized_writer_workspace(
                parent, base, Path(root) / "potato", run_id="run", attempt_id="sub",
            )
            self.assertIn("vendor/lib", workspace.withheld)
            self.assertEqual(inspect_changes(workspace).paths, ())
            (workspace.path / "vendor" / "lib").mkdir(parents=True)
            (workspace.path / "vendor" / "lib" / "x.py").write_text("changed\n")
            with self.assertRaises(WithheldPathError):
                validate_withheld_paths(inspect_changes(workspace), workspace.withheld)


class SecretRecordingRunner:
    """Writer simulé : note ce qu'il voit, puis tente d'écrire un secret."""

    def __init__(self, target=".env"):
        self.target = target
        self.seen = None

    def describe(self, profile):
        return {"adapter": profile["adapter"]}

    def start(self, invocation, execution_context):
        workspace = execution_context.workspace
        self.seen = {
            "tree": tree(workspace),
            "blobs": all_blobs(workspace),
            "history": git(workspace, "log", "--all", "-p"),
        }
        (workspace / "app.py").write_text("VALUE = 3\n", encoding="utf-8")
        if self.target:
            (workspace / self.target).write_text("written\n", encoding="utf-8")
        return object()

    def poll(self, handle):
        return RunnerResult("completed", "done", 0, None, None, {})

    def stop(self, handle, force=False):
        return self.poll(handle)


class WriterRuntimeSanitizationTests(unittest.TestCase):
    """Chemin réel du WriterRuntime."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.source, self.base = init_repo(self.root)
        self.store = SQLiteStore(self.root / "runtime.db")
        self.run = self.store.create_run({"request": "write"}, {})
        self.task = self.store.list_tasks(self.run.id)[1]
        self.profile = {
            "id": "writer", "adapter": "codex", "model": "fake", "family": "openai",
            "auth_ref": "test", "options": {},
            "capabilities": {
                "read_workspace": "validated", "write_isolated_workspace": "validated",
                "execute_commands": "validated", "structured_output": "untested",
                "write_code": "validated", "review": "untested", "judge": "untested",
            },
        }

    def tearDown(self):
        self.store.close()
        self.temporary.cleanup()

    def run_writer(self, runner):
        return WriterRuntime(
            store=self.store, profiles={"writer": self.profile},
            runtime_root=self.root / "potato", runner_backend=runner,
            poll_interval=0, stop_confirmation_timeout=0.1,
        ).run_writer(
            run_id=self.run.id, task_id=self.task.id, profile_id="writer",
            prompt="write", source_repo=self.source, base_commit=self.base,
            change_scope=["**"], timeout_seconds=5,
        )

    def test_writer_never_holds_a_secret_and_produces_the_normal_patch(self):
        runner = SecretRecordingRunner(target=None)
        outcome = self.run_writer(runner)
        for name in SECRETS:
            self.assertNotIn(name, runner.seen["tree"])
        for blob in runner.seen["blobs"]:
            for marker in MARKERS:
                self.assertNotIn(marker, blob)
        self.assertNotIn("ANCIENT", runner.seen["history"])
        artifact = self.store.list_artifacts(self.run.id)[-1]
        self.assertEqual(artifact.metadata["manifest"]["base_commit"], self.base)
        self.assertEqual(artifact.metadata["manifest"]["modified"], ["app.py"])
        self.assertIsNotNone(outcome)

    def test_writer_creating_a_secret_is_refused_before_any_artifact(self):
        for target in (".env", "id_rsa", "escape"):
            with self.subTest(target=target):
                self.tearDown()
                self.setUp()
                with self.assertRaises(WithheldPathError):
                    self.run_writer(SecretRecordingRunner(target=target))
                events = [event.event_type for event in self.store.list_events(self.run.id)]
                self.assertIn("writer.change_scope_rejected", events)
                self.assertEqual(self.store.list_artifacts(self.run.id), [])


if __name__ == "__main__":
    unittest.main()
