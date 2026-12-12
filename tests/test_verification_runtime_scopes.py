"""S2 — portée des runtimes approuvés : propres à un projet, ou partagés explicitement.

Une approbation de projet n'est lue que pour la vérification de CE projet,
identifié par son dossier physique (système de fichiers, inode, date de
création) : jamais par son commit racine, partagé par les dépôts issus d'un
même modèle. Les anciennes approbations sans portée n'accordent plus rien.
Aucun appel de modèle ; les tests fonctionnels lancent de vraies commandes
sous Seatbelt, dans des dossiers créés SOUS le home.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import verify
from tests.test_verification_runtimes import make_tool
from verification_runtimes import (
    APPROVAL_VERSION,
    LEGACY_APPROVAL_VERSION,
    RuntimeApprovalError,
    approval_path,
    approve_runtime,
    load_approved_runtimes,
    project_identity,
    revoke_runtime,
)

SANDBOX = sys.platform == "darwin" and verify.SANDBOX_EXEC.is_file()
SHARED = {"kind": "shared"}


def git(directory, *args):
    subprocess.run(["git", "-C", str(directory), "-c", "user.name=Test",
                    "-c", "user.email=test@example.test", *args],
                   check=True, capture_output=True)


class Base(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix=".potato-scope-test-", dir=Path.home()))
        self.addCleanup(shutil.rmtree, self.home, True)
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.runtime_root = Path(self.temporary.name) / "potato-runtime"
        self.runtime_root.mkdir()
        self.tool = make_tool(self.home)
        self.project_a = self.project("a")
        self.project_b = self.project("b")

    def project(self, name):
        path = self.home / "projects" / name
        path.mkdir(parents=True)
        return path

    def write(self, payload):
        path = approval_path(self.runtime_root)
        path.write_text(json.dumps(payload), encoding="utf-8")
        path.chmod(0o600)
        return path

    def granted(self, project=None, **options):
        approved = load_approved_runtimes(self.runtime_root, project=project, **options)
        return bool(approved and approved.roots)


class ProjectIdentityTests(Base):
    def test_identity_names_filesystem_inode_and_creation_date(self):
        info = os.stat(self.project_a)
        identity = project_identity(self.project_a)
        self.assertEqual(identity, f"fs:{info.st_dev}:ino:{info.st_ino}"
                                   f":birth:{round(info.st_birthtime * 1_000_000)}")
        # Le même dossier atteint par un lien a la même identité.
        alias = self.home / "alias"
        os.symlink(self.project_a, alias)
        self.assertEqual(project_identity(alias), identity)
        self.assertNotEqual(project_identity(self.project_b), identity)

    def test_a_reused_inode_with_another_creation_date_is_another_project(self):
        # Ne repose pas sur la non-réutilisation des inodes : même système de
        # fichiers et même inode, date de création différente ⇒ autre projet.
        real = os.stat(self.project_a)

        def stat_with(birth):
            fields = {name: getattr(real, name) for name in dir(real) if name.startswith("st_")}
            return SimpleNamespace(**{**fields, "st_birthtime": birth})

        with mock.patch("verification_runtimes.os.stat", return_value=stat_with(1000.5)):
            first = project_identity(self.project_a)
        with mock.patch("verification_runtimes.os.stat", return_value=stat_with(2000.5)):
            second = project_identity(self.project_a)
        self.assertNotEqual(first, second)

    def test_an_uncertain_identity_is_none(self):
        real = os.stat(self.project_a)
        without_birth = SimpleNamespace(**{name: getattr(real, name) for name in dir(real)
                                           if name.startswith("st_") and name != "st_birthtime"})
        file = self.home / "file.txt"
        file.write_text("x")
        cases = {"absent": self.home / "nowhere", "file": file, "root": Path("/"),
                 "home": Path.home(), "home ancestor": Path.home().parent}
        for name, path in cases.items():
            with self.subTest(case=name):
                self.assertIsNone(project_identity(path))
        with mock.patch("verification_runtimes.os.stat", return_value=without_birth):
            self.assertIsNone(project_identity(self.project_a))

    def test_moved_project_keeps_its_identity_recreated_folder_does_not(self):
        identity = project_identity(self.project_a)
        moved = self.home / "projects" / "a-moved"
        os.rename(self.project_a, moved)
        self.assertEqual(project_identity(moved), identity)
        os.rename(moved, self.project_a)
        shutil.rmtree(self.project_a)
        self.project_a.mkdir()
        self.assertNotEqual(project_identity(self.project_a), identity)

    def test_clones_of_one_template_have_distinct_identities(self):
        template = self.project("template")
        git(template, "init", "-q")
        (template / "README").write_text("modèle\n")
        git(template, "add", ".")
        git(template, "commit", "-q", "-m", "base")
        first, second = self.home / "projects" / "first", self.home / "projects" / "second"
        for clone in (first, second):
            subprocess.run(["git", "clone", "-q", str(template), str(clone)], check=True)
        roots = {subprocess.run(["git", "-C", str(clone), "rev-list", "--max-parents=0", "HEAD"],
                                check=True, capture_output=True, text=True).stdout
                 for clone in (first, second)}
        self.assertEqual(len(roots), 1)  # même commit racine…
        self.assertNotEqual(project_identity(first), project_identity(second))  # …autres projets
        approve_runtime(self.tool, self.runtime_root, project=first)
        self.assertTrue(self.granted(first))
        self.assertFalse(self.granted(second))


class ScopeLoadingTests(Base):
    def test_a_project_runtime_is_read_only_for_its_project(self):
        entry = approve_runtime(self.tool, self.runtime_root, project=self.project_a)
        self.assertEqual(entry["scope"], {"kind": "project",
                                          "project_id": project_identity(self.project_a),
                                          "path": str(self.project_a.resolve())})
        self.assertTrue(self.granted(self.project_a))
        self.assertFalse(self.granted(self.project_b))
        self.assertFalse(self.granted(None))

    def test_a_shared_runtime_must_be_declared_and_reaches_every_project(self):
        approve_runtime(self.tool, self.runtime_root, shared=True)
        for project in (self.project_a, self.project_b, None):
            with self.subTest(project=project):
                self.assertTrue(self.granted(project))

    def test_approval_requires_exactly_one_certain_scope(self):
        inside_runtime = self.runtime_root / "workspaces" / "clone"
        inside_runtime.mkdir(parents=True)
        for options in ({}, {"project": self.project_a, "shared": True},
                        {"project": self.home / "nowhere"}, {"project": Path.home()},
                        {"project": inside_runtime}):
            with self.subTest(options=options):
                with self.assertRaises(RuntimeApprovalError):
                    approve_runtime(self.tool, self.runtime_root, **options)
        self.assertFalse(approval_path(self.runtime_root).exists())

    def test_uncertain_project_identity_grants_only_shared_runtimes(self):
        approve_runtime(self.tool, self.runtime_root, project=self.project_a)
        # Identité incertaine : dossier absent, données du run (protégées), clone
        # temporaire sous la racine opérateur.
        clone = self.runtime_root / "workspaces" / "clone"
        clone.mkdir(parents=True)
        for project, protected in ((self.home / "nowhere", ()), (self.project_a,
                                   [self.project_a]), (clone, ())):
            with self.subTest(project=project):
                self.assertFalse(self.granted(project, protected=protected))

    def test_another_project_entries_never_block_or_open(self):
        approve_runtime(self.tool, self.runtime_root, project=self.project_a)
        valid = json.loads(approval_path(self.runtime_root).read_text())["runtimes"][0]
        other = make_tool(self.home / "b-runtime")
        approve_runtime(other, self.runtime_root, project=self.project_b)
        entry_b = json.loads(approval_path(self.runtime_root).read_text())["runtimes"]
        entry_b = next(item for item in entry_b if item["executable"] == str(other))
        # L'entrée de A est falsifiée (racine trop large) : B n'est pas bloqué, A l'est.
        self.write({"version": APPROVAL_VERSION, "runtimes": [
            {**valid, "roots": [os.path.realpath(Path.home())]}, entry_b]})
        self.assertTrue(self.granted(self.project_b))
        with self.assertRaises(RuntimeApprovalError):
            load_approved_runtimes(self.runtime_root, project=self.project_a)
        # Projet A supprimé : son entrée ne gêne plus rien, n'ouvre rien.
        self.write({"version": APPROVAL_VERSION, "runtimes": [valid, entry_b]})
        shutil.rmtree(self.project_a)
        self.project_a.mkdir()  # un nouveau dossier au même chemin n'hérite de rien
        self.assertFalse(self.granted(self.project_a))
        self.assertTrue(self.granted(self.project_b))

    def test_global_integrity_checks_still_refuse_everything(self):
        approve_runtime(self.tool, self.runtime_root, project=self.project_a)
        path = approval_path(self.runtime_root)
        valid = json.loads(path.read_text())
        entry = valid["runtimes"][0]
        scope = entry["scope"]
        cases = {
            "group-writable": lambda: path.chmod(0o664),
            "unknown scope kind": lambda: self.write(
                {**valid, "runtimes": [{**entry, "scope": {"kind": "everyone"}}]}),
            "scope with extra key": lambda: self.write(
                {**valid, "runtimes": [{**entry, "scope": {**SHARED, "project_id": "x"}}]}),
            "forged project id": lambda: self.write(
                {**valid, "runtimes": [{**entry, "scope": {**scope, "project_id": "git:abc"}}]}),
            "relative project path": lambda: self.write(
                {**valid, "runtimes": [{**entry, "scope": {**scope, "path": "a"}}]}),
            "scope not an object": lambda: self.write(
                {**valid, "runtimes": [{**entry, "scope": "shared"}]}),
            "malformed other entry": lambda: self.write(
                {**valid, "runtimes": [entry, {**entry, "roots": 5, "scope": SHARED}]}),
            "unknown version": lambda: self.write({**valid, "version": "x"}),
        }
        for name, tamper in cases.items():
            with self.subTest(case=name):
                path.unlink(missing_ok=True)
                approve_runtime(self.tool, self.runtime_root, project=self.project_a)
                tamper()
                for project in (self.project_a, self.project_b, None):
                    with self.assertRaises(RuntimeApprovalError):
                        load_approved_runtimes(self.runtime_root, project=project)

    def test_projects_without_commit_or_without_git_can_be_approved(self):
        git(self.project_b, "init", "-q")  # dépôt sans aucun commit
        for project in (self.project_a, self.project_b):  # A : pas même Git
            with self.subTest(project=project.name):
                approval_path(self.runtime_root).unlink(missing_ok=True)
                approve_runtime(self.tool, self.runtime_root, project=project)
                self.assertTrue(self.granted(project))

    def test_a_moved_project_keeps_outside_runtimes_and_orphans_inside_ones(self):
        inside = make_tool(self.project_a / "runtime")
        approve_runtime(self.tool, self.runtime_root, project=self.project_a)
        approve_runtime(inside, self.runtime_root, project=self.project_a)
        moved = self.home / "projects" / "a-moved"
        os.rename(self.project_a, moved)
        approved = load_approved_runtimes(self.runtime_root, project=moved)
        # Le runtime hors du projet suit le projet déplacé…
        self.assertTrue(any(root.startswith(str(self.home / "pythons")) for root in approved.roots))
        # …celui qui était dedans a changé de chemin : orphelin, sans accès ni blocage.
        self.assertEqual(approved.orphans, (str(inside),))
        self.assertFalse(any(root.startswith(str(self.project_a)) for root in approved.roots))

    def test_revoke_can_target_one_scope(self):
        approve_runtime(self.tool, self.runtime_root, project=self.project_a)
        approve_runtime(self.tool, self.runtime_root, project=self.project_b)
        approve_runtime(self.tool, self.runtime_root, shared=True)
        self.assertTrue(revoke_runtime(self.tool, self.runtime_root, shared=True))
        self.assertFalse(self.granted(None))
        self.assertTrue(revoke_runtime(self.tool, self.runtime_root, project=self.project_a))
        self.assertFalse(self.granted(self.project_a))
        self.assertTrue(self.granted(self.project_b))
        self.assertTrue(revoke_runtime(self.tool, self.runtime_root))
        self.assertFalse(self.granted(self.project_b))


class LegacyApprovalTests(Base):
    def legacy_entry(self):
        approve_runtime(self.tool, self.runtime_root, shared=True)
        entry = json.loads(approval_path(self.runtime_root).read_text())["runtimes"][0]
        return {key: entry[key] for key in ("executable", "roots", "links")}

    def test_unscoped_approvals_grant_nothing_and_are_never_shared(self):
        entry = self.legacy_entry()
        for version in (LEGACY_APPROVAL_VERSION, APPROVAL_VERSION):
            with self.subTest(version=version):
                self.write({"version": version, "runtimes": [entry]})
                for project in (self.project_a, None):
                    approved = load_approved_runtimes(self.runtime_root, project=project)
                    self.assertEqual((approved.roots, approved.legacy), ((), (str(self.tool),)))

    def test_a_legacy_file_keeps_its_integrity_checks(self):
        entry = self.legacy_entry()
        for runtimes in ([{**entry, "roots": 5}], [{**entry, "extra": 1}],
                         [{**entry, "executable": "relative"}]):
            with self.subTest(runtimes=runtimes):
                self.write({"version": LEGACY_APPROVAL_VERSION, "runtimes": runtimes})
                with self.assertRaises(RuntimeApprovalError):
                    load_approved_runtimes(self.runtime_root, project=self.project_a)
        # Une portée dans un fichier ancien est une falsification.
        self.write({"version": LEGACY_APPROVAL_VERSION,
                    "runtimes": [{**entry, "scope": SHARED}]})
        with self.assertRaises(RuntimeApprovalError):
            load_approved_runtimes(self.runtime_root)

    def test_explicit_reapproval_replaces_the_legacy_entry(self):
        entry = self.legacy_entry()
        self.write({"version": LEGACY_APPROVAL_VERSION, "runtimes": [entry]})
        approve_runtime(self.tool, self.runtime_root, project=self.project_a)
        saved = json.loads(approval_path(self.runtime_root).read_text())
        self.assertEqual(saved["version"], APPROVAL_VERSION)
        self.assertEqual([item["scope"]["kind"] for item in saved["runtimes"]], ["project"])
        approved = load_approved_runtimes(self.runtime_root, project=self.project_a)
        self.assertEqual(approved.legacy, ())
        self.assertTrue(approved.roots)
        self.assertFalse(self.granted(self.project_b))


class CommandLineTests(Base):
    def cli(self, *arguments):
        import potato

        output = io.StringIO()
        with mock.patch.dict(os.environ, {"POTATO_RUNTIME_ROOT": str(self.runtime_root)}), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
            potato.run_verification_runtime_command([str(item) for item in arguments])
        return output.getvalue()

    def test_approve_demands_an_explicit_scope(self):
        for arguments in (("approve", self.tool),
                          ("approve", self.tool, "--shared", "--project", self.project_a)):
            with self.subTest(arguments=arguments), self.assertRaises(SystemExit):
                self.cli(*arguments)
        self.assertFalse(approval_path(self.runtime_root).exists())
        self.assertIn(str(self.project_a.resolve()),
                      self.cli("approve", self.tool, "--project", self.project_a))

    def test_list_groups_scopes_and_names_repairs(self):
        legacy = make_tool(self.home / "old")
        approve_runtime(legacy, self.runtime_root, shared=True)
        payload = json.loads(approval_path(self.runtime_root).read_text())
        payload["runtimes"][0].pop("scope")
        self.write(payload)
        self.cli("approve", self.tool, "--project", self.project_a)
        self.cli("approve", self.tool, "--shared")
        gone = self.project("gone")
        self.cli("approve", self.tool, "--project", gone)
        shutil.rmtree(gone)
        listing = self.cli("list")
        self.assertIn(f"partagée : {self.tool}", listing)
        self.assertIn(f"projet {self.project_a.resolve()} : {self.tool}", listing)
        self.assertIn(f"projet {gone.resolve()} (introuvable) : {self.tool}", listing)
        self.assertIn(f"ancienne, sans portée (ignorée) : {legacy}", listing)
        self.assertIn(f"à réapprouver : potato verification-runtime approve {legacy} "
                      "--project <dossier> | --shared", listing)
        self.cli("revoke", self.tool, "--project", self.project_a)
        self.assertNotIn(f"projet {self.project_a.resolve()}", self.cli("list"))


@unittest.skipUnless(SANDBOX, "Seatbelt confinement is macOS only")
class ProjectSandboxTests(Base):
    def setUp(self):
        super().setUp()
        scratch = Path(self.temporary.name)
        self.workspace, self.writable = scratch / "workspace", scratch / "tmp"
        self.workspace.mkdir()
        self.writable.mkdir()
        subprocess.run([sys.executable, "-m", "venv", "--without-pip",
                        str(self.project_a / ".venv")], check=True)
        self.python = self.project_a / ".venv" / "bin" / "python"

    def run_confined(self, argv, project):
        runtimes = load_approved_runtimes(self.runtime_root, project=project)
        launched = verify.confined_command(
            [str(item) for item in argv], self.workspace, (self.writable,),
            self.writable / "verification.sb", runtimes)
        result = subprocess.run(launched, cwd=self.workspace, capture_output=True, text=True,
                                env={"PATH": "/usr/bin:/bin", "HOME": str(self.writable),
                                     "PYTHONDONTWRITEBYTECODE": "1"})
        return result.returncode, result.stdout + result.stderr

    def test_project_a_runtime_is_unreadable_when_verifying_project_b(self):
        approve_runtime(self.python, self.runtime_root, project=self.project_a)
        probe = [self.python, "-c", "import sys; print(sys.prefix)"]
        code, output = self.run_confined(probe, self.project_a)
        self.assertEqual(code, 0, output)
        code, output = self.run_confined(probe, self.project_b)
        self.assertNotEqual(code, 0, output)
        code, output = self.run_confined(["/bin/ls", self.project_a / ".venv"], self.project_b)
        self.assertNotEqual(code, 0, output)
        # Partagé explicitement : les deux projets l'atteignent.
        approve_runtime(self.python, self.runtime_root, shared=True)
        code, output = self.run_confined(probe, self.project_b)
        self.assertEqual(code, 0, output)

    def test_the_verifier_takes_the_identity_from_the_trusted_source(self):
        approve_runtime(self.python, self.runtime_root, project=self.project_a)
        seen = []

        def capture(*args, **options):
            seen.append(options.get("runtimes"))
            raise verify.VerificationEnvironmentError("stop before launch")

        verifier = verify.OfficialVerifier(None, self.runtime_root / "integration")
        recipe = {"id": "t", "command": ["true"]}
        with mock.patch.dict(os.environ, {"POTATO_RUNTIME_ROOT": str(self.runtime_root)}), \
                mock.patch.object(verify, "confined_command", side_effect=capture):
            # Le workspace est un clone temporaire : seule la source compte.
            for project in (self.project_a, self.project_b, None):
                with self.assertRaises(verify.VerificationEnvironmentError):
                    verifier._execute_command("run", "task", "attempt", self.workspace,
                                              "verify", recipe, None, project=project)
            for project in (self.project_a, self.project_b, None):
                verify.run_confined_measure(["true"], self.workspace, protected=[],
                                            timeout_seconds=5, project=project)
        roots = [bool(item and item.roots) for item in seen]
        self.assertEqual(roots, [True, False, False, True, False, False])

    def test_run_evidence_reports_ignored_legacy_approvals(self):
        from admission import CommandAdmission
        from models import ArtifactKind
        from store import SQLiteStore
        from tests.test_program import program_spec, task
        from workspace import create_writer_clone, freeze_candidate, inspect_changes

        # Une ancienne approbation (sans portée) et celle, explicite, du projet A.
        legacy = make_tool(self.home / "old")
        approve_runtime(legacy, self.runtime_root, shared=True)
        payload = json.loads(approval_path(self.runtime_root).read_text())
        payload["runtimes"][0].pop("scope")
        self.write(payload)
        git(self.project_a, "init", "-q")
        (self.project_a / "one.txt").write_text("base\n")
        git(self.project_a, "add", "one.txt")
        git(self.project_a, "commit", "-q", "-m", "base")
        approve_runtime(self.python, self.runtime_root, project=self.project_a)
        base = subprocess.run(["git", "-C", str(self.project_a), "rev-parse", "HEAD"],
                              check=True, capture_output=True, text=True).stdout.strip()
        scratch = Path(self.temporary.name)
        recipe = {"id": "venv", "expect": "success", "command": [
            str(self.python), "-c", "print('1 passed')"]}
        with SQLiteStore(scratch / "runtime.db") as store, mock.patch.dict(
                os.environ, {"POTATO_RUNTIME_ROOT": str(self.runtime_root)}):
            run = store.create_program_run(program_spec(
                [task("A", kind="writer")], repository_path=str(self.project_a),
                base_commit=base), {})
            record = store.list_tasks(run.id)[0]
            attempt = store.create_attempt(record.id)
            workspace = create_writer_clone(self.project_a, base, scratch / "candidates",
                                            run_id=run.id, attempt_id="w-one")
            (workspace.path / "one.txt").write_text("changed\n")
            frozen = freeze_candidate(workspace, inspect_changes(workspace),
                                      scratch / "artifacts")
            artifact = store.record_artifact(
                run.id, ArtifactKind.SOURCE_SNAPSHOT, str(frozen.package_path),
                task_id=record.id, attempt_id=attempt.id,
                metadata={"sha256": frozen.sha256, "manifest": frozen.manifest,
                          "role": "candidate", "base_commit": base})
            outcome = verify.OfficialVerifier(
                store, scratch / "checks", command_admission=CommandAdmission(scratch / "checks"),
            ).run_candidate_checks(run_id=run.id, task_id=record.id, attempt_id=attempt.id,
                                   source_repo=self.project_a, base_commit=base,
                                   artifact=artifact, recipes=[recipe])
        self.assertEqual(outcome.status, "passed")
        self.assertEqual(outcome.verifications[0].details["ignored_legacy_runtimes"], 1)


if __name__ == "__main__":
    unittest.main()
