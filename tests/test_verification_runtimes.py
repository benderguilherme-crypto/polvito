"""Runtimes de vérification approuvés par l'opérateur, et seulement eux.

Les tests fonctionnels lancent de vraies commandes sous le confinement Seatbelt
de la vérification. Ils travaillent dans un dossier temporaire créé SOUS le
répertoire personnel, là où le confinement refuse tout par défaut.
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
from unittest import mock

import runner
import verify
from admission import CommandAdmission
from models import ArtifactKind
from potato import load_project_verification
from program import integrate_artifacts
from store import SQLiteStore
from tests.test_execution_contracts import _profile as agent_profile
from tests.test_program import program_spec, task
from verification_runtimes import (
    APPROVAL_VERSION,
    RuntimeApprovalError,
    approval_path,
    approve_runtime,
    load_approved_runtimes,
    operator_root,
    revoke_runtime,
)
from workspace import create_writer_clone, freeze_candidate, inspect_changes

ROOT = Path(__file__).resolve().parent.parent
SHARED = {"kind": "shared"}  # portée explicite (S2) des entrées écrites à la main
SANDBOX = sys.platform == "darwin" and verify.SANDBOX_EXEC.is_file()


def make_tool(home):
    """Python factice façon uv : installation reconnue, alias de dossier, venv.

    `<préfixe>/bin/python3.99` (script) + `<préfixe>/lib/python3.99/os.py`,
    un alias de dossier en lien vers le préfixe versionné, et un venv
    (`pyvenv.cfg`) dont `bin/python` passe par cet alias.
    """
    prefix = home / "pythons" / "cpython-9.9.1"
    (prefix / "bin").mkdir(parents=True)
    (prefix / "lib" / "python3.99").mkdir(parents=True)
    (prefix / "lib" / "python3.99" / "os.py").write_text("", encoding="utf-8")
    interpreter = prefix / "bin" / "python3.99"
    interpreter.write_text("#!/bin/sh\necho ran\n", encoding="utf-8")
    interpreter.chmod(0o755)
    os.symlink("cpython-9.9.1", home / "pythons" / "cpython-9.9")
    environment = home / "env"
    (environment / "bin").mkdir(parents=True)
    (environment / "pyvenv.cfg").write_text(
        f"home = {home / 'pythons' / 'cpython-9.9' / 'bin'}\nversion = 3.99.1\n",
        encoding="utf-8",
    )
    os.symlink(home / "pythons" / "cpython-9.9" / "bin" / "python3.99",
               environment / "bin" / "python")
    return environment / "bin" / "python"


@unittest.skipUnless(SANDBOX, "Seatbelt confinement is macOS only")
class ApprovedRuntimeSandboxTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix=".potato-runtime-test-", dir=Path.home()))
        self.addCleanup(shutil.rmtree, self.home, True)
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        scratch = Path(self.temporary.name)
        self.workspace, self.writable = scratch / "workspace", scratch / "tmp"
        self.workspace.mkdir()
        self.writable.mkdir()
        self.runtime_root = scratch / "potato-runtime"
        self.runtime_root.mkdir()
        subprocess.run([sys.executable, "-m", "venv", "--without-pip",
                        str(self.home / "venv")], check=True)
        self.python = self.home / "venv" / "bin" / "python"
        (self.home / "secret.txt").write_text("TOP-SECRET\n", encoding="utf-8")
        self.tool = make_tool(self.home)

    def run_confined(self, argv, runtime_root=None):
        runtimes = load_approved_runtimes(runtime_root or self.runtime_root)
        launched = verify.confined_command(
            [str(item) for item in argv], self.workspace, (self.writable,),
            self.writable / "verification.sb", runtimes,
        )
        result = subprocess.run(
            launched, cwd=self.workspace, capture_output=True, text=True,
            env={"PATH": "/usr/bin:/bin", "HOME": str(self.writable),
                 "PYTHONDONTWRITEBYTECODE": "1"},
        )
        return result.returncode, result.stdout + result.stderr

    def test_approved_runtime_runs(self):
        approve_runtime(self.python, self.runtime_root, shared=True)
        code, output = self.run_confined(
            [self.python, "-c", "import sys; print(sys.prefix)"],
        )
        self.assertEqual(code, 0, output)
        self.assertIn(str(self.home / "venv"), output)
        # Interpréteur réel sous /Users, atteint par un lien de dossier (uv).
        approve_runtime(self.tool, self.runtime_root, shared=True)
        code, output = self.run_confined([self.tool])
        self.assertEqual((code, output.strip()), (0, "ran"), output)

    def test_a_deleted_project_runtime_never_blocks_another_project(self):
        # Projet A (venv) et projet B (installation façon uv) sont approuvés.
        approve_runtime(self.python, self.runtime_root, shared=True)
        approve_runtime(self.tool, self.runtime_root, shared=True)
        shutil.rmtree(self.home / "venv")  # le projet A est supprimé du disque
        code, output = self.run_confined([self.tool])
        self.assertEqual((code, output.strip()), (0, "ran"), output)
        # Le vérificateur officiel ne lève plus d'erreur d'environnement pour B.
        with mock.patch.dict(os.environ, {"POTATO_RUNTIME_ROOT": str(self.runtime_root)}):
            approved = load_approved_runtimes(operator_root())
        self.assertEqual(approved.orphans, (str(self.python),))
        self.assertFalse(any(root.startswith(str(self.home / "venv"))
                             for root in approved.roots))
        # Le reste des refus de B demeure : ses fichiers voisins restent fermés.
        code, output = self.run_confined(["/bin/cat", self.home / "secret.txt"])
        self.assertNotEqual(code, 0, output)
        self.assertNotIn("TOP-SECRET", output)

    def test_unapproved_runtime_is_refused(self):
        code, _ = self.run_confined([self.python, "-c", "print(1)"])
        self.assertNotEqual(code, 0)
        approve_runtime(self.tool, self.runtime_root, shared=True)  # un autre runtime
        code, _ = self.run_confined([self.python, "-c", "print(1)"])
        self.assertNotEqual(code, 0)

    def test_arbitrary_users_paths_stay_denied(self):
        approve_runtime(self.python, self.runtime_root, shared=True)
        for argv in (
            ["/bin/cat", self.home / "secret.txt"],
            ["/bin/ls", Path.home()],
            ["/bin/ls", self.home],
            ["/usr/bin/touch", self.home / "venv" / "written"],
            [self.python, "-c", f"open({str(self.home / 'secret.txt')!r}).read()"],
        ):
            with self.subTest(argv=argv[0]):
                code, output = self.run_confined(argv)
                self.assertNotEqual(code, 0, output)
                self.assertNotIn("TOP-SECRET", output)
        self.assertFalse((self.home / "venv" / "written").exists())

    def test_symlink_inside_an_approved_runtime_cannot_reach_other_files(self):
        approve_runtime(self.python, self.runtime_root, shared=True)
        os.symlink(self.home / "secret.txt", self.home / "venv" / "leak")
        code, output = self.run_confined(
            [self.python, "-c", f"print(open({str(self.home / 'venv' / 'leak')!r}).read())"],
        )
        self.assertNotEqual(code, 0)
        self.assertNotIn("TOP-SECRET", output)

    def test_a_retargeted_link_or_root_is_refused_fail_closed(self):
        approve_runtime(self.tool, self.runtime_root, shared=True)
        alias = self.home / "pythons" / "cpython-9.9"
        alias.unlink()
        (self.home / "elsewhere").mkdir()
        os.symlink(self.home / "elsewhere", alias)
        with self.assertRaises(RuntimeApprovalError):
            load_approved_runtimes(self.runtime_root)
        # Racine remplacée par un lien : l'approbation ne suit pas.
        revoke_runtime(self.tool, self.runtime_root)
        approve_runtime(self.python, self.runtime_root, shared=True)
        venv = self.home / "venv"
        venv.rename(self.home / "venv-moved")
        os.symlink(self.home / "venv-moved", venv)
        with self.assertRaises(RuntimeApprovalError):
            load_approved_runtimes(self.runtime_root)

    def test_a_repository_cannot_grant_itself_a_runtime(self):
        # Le dépôt candidat ne contient pas l'autorité : une approbation forgée
        # dans le workspace n'est jamais lue.
        forged = {"version": APPROVAL_VERSION, "runtimes": [{
            "executable": str(self.python), "roots": [str(self.home)], "links": [],
        }]}
        for place in (self.workspace, self.workspace / ".potato"):
            place.mkdir(exist_ok=True)
            (place / "verification-runtimes.json").write_text(json.dumps(forged))
        code, _ = self.run_confined([self.python, "-c", "print(1)"])
        self.assertNotEqual(code, 0)
        # Le schéma de vérification du projet ne peut pas déclarer de runtime.
        (self.workspace / ".potato" / "verification.json").write_text(json.dumps({
            "version": "potato-verification-1",
            "recipes": [{"id": "t", "command": ["true"], "expect": "success"}],
            "runtimes": [str(self.home)],
        }))
        with self.assertRaises(SystemExit):
            load_project_verification(self.workspace)

    def test_the_verifier_reads_only_the_operator_runtime_root(self):
        approve_runtime(self.python, self.runtime_root, shared=True)
        seen = {}

        def capture(*args, **options):
            seen["runtimes"] = args[4] if len(args) > 4 else options.get("runtimes")
            raise verify.VerificationEnvironmentError("stop before launch")

        # La racine propre du vérificateur (ici une sous-racine sans
        # approbation) n'est jamais lue : seule la racine opérateur compte.
        verifier = verify.OfficialVerifier(None, self.runtime_root / "integration")
        with mock.patch.dict(os.environ, {"POTATO_RUNTIME_ROOT": str(self.runtime_root)}), \
                mock.patch.object(verify, "confined_command", side_effect=capture):
            with self.assertRaises(verify.VerificationEnvironmentError):
                verifier._execute_command(
                    "run", "task", "attempt", self.workspace, "verify",
                    {"id": "t", "command": ["true"]}, None,
                )
        self.assertIn(str(self.home / "venv"), seen["runtimes"].roots)
        self.assertFalse(approval_path(self.runtime_root / "integration").exists())

    def test_candidate_then_integration_verification_use_the_same_runtime(self):
        """Point bloquant de la review : approve → candidat OK → intégration OK."""
        scratch = Path(self.temporary.name)
        # Le projet source vit hors des données du run (base, preuves), comme en vrai.
        source = self.home / "source"
        source.mkdir()
        for args in (("init", "-q"), ("config", "user.name", "Test User"),
                     ("config", "user.email", "user@example.test")):
            subprocess.run(["git", "-C", str(source), *args], check=True)
        (source / "one.txt").write_text("base one\n")
        (source / "two.txt").write_text("base two\n")
        subprocess.run(["git", "-C", str(source), "add", "."], check=True)
        subprocess.run(["git", "-C", str(source), "commit", "-q", "-m", "base"], check=True)
        base = subprocess.run(["git", "-C", str(source), "rev-parse", "HEAD"],
                              check=True, capture_output=True, text=True).stdout.strip()
        # Approbation propre au projet source (S2) : le candidat et l'intégration
        # tournent dans des clones, mais l'identité vient du dépôt source.
        approve_runtime(self.python, self.runtime_root, project=source)
        # La recette exige l'interpréteur du .venv approuvé, sous /Users.
        recipe = {"id": "venv-check", "expect": "success", "command": [
            str(self.python), "-c",
            f"import sys; assert sys.prefix == {str(self.home / 'venv')!r}; print('1 passed')",
        ]}
        with SQLiteStore(scratch / "runtime.db") as store, mock.patch.dict(
            os.environ, {"POTATO_RUNTIME_ROOT": str(self.runtime_root)},
        ):
            run = store.create_program_run(program_spec(
                [task("A", kind="writer"), task("B", kind="writer"),
                 task("I", ["A", "B"], kind="integration")],
                repository_path=str(source), base_commit=base,
            ), {})
            task_a, task_b, integration_task = store.list_tasks(run.id)
            artifacts = []
            for record, filename in ((task_a, "one.txt"), (task_b, "two.txt")):
                attempt = store.create_attempt(record.id)
                workspace = create_writer_clone(
                    source, base, scratch / "candidates", run_id=run.id,
                    attempt_id=f"w-{filename[:3]}",
                )
                (workspace.path / filename).write_text("changed\n")
                frozen = freeze_candidate(
                    workspace, inspect_changes(workspace), scratch / "artifacts",
                )
                artifacts.append(store.record_artifact(
                    run.id, ArtifactKind.SOURCE_SNAPSHOT, str(frozen.package_path),
                    task_id=record.id, attempt_id=attempt.id,
                    metadata={"sha256": frozen.sha256, "manifest": frozen.manifest,
                              "role": "candidate", "base_commit": base},
                ))
            candidate = verify.OfficialVerifier(
                store, scratch / "candidate-checks",
                command_admission=CommandAdmission(scratch / "candidate-checks"),
            ).run_candidate_checks(
                run_id=run.id, task_id=task_a.id,
                attempt_id=store.get_latest_attempt(task_a.id).id,
                source_repo=source, base_commit=base, artifact=artifacts[0],
                recipes=[recipe],
            )
            self.assertEqual(candidate.status, "passed")
            integration_attempt = store.create_attempt(integration_task.id)
            integrated = integrate_artifacts(
                store=store, run_id=run.id, task_id=integration_task.id,
                attempt_id=integration_attempt.id, source_repo=source, base_commit=base,
                artifacts=artifacts, recipes=[recipe],
                runtime_root=self.runtime_root / "integration",
                command_admission=CommandAdmission(self.runtime_root / "integration"),
            )
            self.assertEqual(integrated.status, "completed")
            # Aucune seconde source d'autorité n'a été créée.
            self.assertFalse(approval_path(self.runtime_root / "integration").exists())
            # Contrôle : sans approbation, la même recette échoue.
            revoke_runtime(self.python, self.runtime_root)
            refused = verify.OfficialVerifier(
                store, scratch / "control-checks",
                command_admission=CommandAdmission(scratch / "control-checks"),
            ).run_candidate_checks(
                run_id=run.id, task_id=task_a.id,
                attempt_id=store.get_latest_attempt(task_a.id).id,
                source_repo=source, base_commit=base, artifact=artifacts[0],
                recipes=[recipe],
            )
            self.assertNotEqual(refused.status, "passed")

    def test_accented_runtime_path_works_under_the_sandbox(self):
        accented = self.home / "Projetos" / "São Paulo"
        accented.mkdir(parents=True)
        subprocess.run([sys.executable, "-m", "venv", "--without-pip",
                        str(accented / ".venv")], check=True)
        python = accented / ".venv" / "bin" / "python"
        code, _ = self.run_confined([python, "-c", "print(1)"])
        self.assertNotEqual(code, 0)
        approve_runtime(python, self.runtime_root, shared=True)
        code, output = self.run_confined([python, "-c", "import sys; print(sys.prefix)"])
        self.assertEqual(code, 0, output)
        self.assertIn("São Paulo", output)
        # La règle reste précise : le voisin accentué non approuvé reste fermé.
        (accented / "secret São.txt").write_text("TOP-SECRET\n", encoding="utf-8")
        code, output = self.run_confined(["/bin/cat", accented / "secret São.txt"])
        self.assertNotEqual(code, 0)
        self.assertNotIn("TOP-SECRET", output)

    def test_the_operator_runtime_root_under_home_stays_unreadable(self):
        """La racine runtime réelle vit sous le home : le code candidat ne la voit pas."""
        root = self.home / ".potato-runtime"
        root.mkdir()
        (root / "runtime.db").write_text("PRIVATE-DATABASE\n", encoding="utf-8")
        approve_runtime(self.python, root, shared=True)
        approval = approval_path(root)
        code, output = self.run_confined([self.python, "-c", "print('runtime ok')"], root)
        self.assertEqual((code, output.strip()), (0, "runtime ok"), output)
        for argv in (
            ["/bin/cat", approval],
            ["/bin/cat", root / "runtime.db"],
            ["/bin/ls", root],
            [self.python, "-c", f"print(open({str(approval)!r}).read())"],
            [self.python, "-c", f"import os; print(os.listdir({str(root)!r}))"],
        ):
            with self.subTest(argv=[str(item) for item in argv[:2]]):
                code, output = self.run_confined(argv, root)
                self.assertNotEqual(code, 0, output)
                self.assertNotIn("PRIVATE-DATABASE", output)
                self.assertNotIn(APPROVAL_VERSION, output)


class ApprovalFileTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix=".potato-runtime-test-", dir=Path.home()))
        self.addCleanup(shutil.rmtree, self.home, True)
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.runtime_root = Path(self.temporary.name)
        self.tool = make_tool(self.home)

    def write(self, payload):
        path = approval_path(self.runtime_root)
        path.write_text(json.dumps(payload), encoding="utf-8")
        path.chmod(0o600)
        return path

    def test_no_file_means_no_runtime(self):
        self.assertIsNone(load_approved_runtimes(self.runtime_root))

    def test_operator_root_is_the_single_authority(self):
        with mock.patch.dict(os.environ, {"POTATO_RUNTIME_ROOT": str(self.runtime_root)}):
            self.assertEqual(operator_root(), self.runtime_root.resolve())
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(operator_root(), Path.home() / ".potato-runtime")

    def test_malformed_types_are_named_refusals(self):
        approve_runtime(self.tool, self.runtime_root, shared=True)
        valid = json.loads(approval_path(self.runtime_root).read_text())["runtimes"][0]
        for field, value in (("roots", 5), ("roots", "/"), ("roots", None),
                             ("links", 5), ("links", "x"), ("executable", 3),
                             ("roots", [5])):
            with self.subTest(field=field, value=value):
                self.write({"version": APPROVAL_VERSION,
                            "runtimes": [{**valid, field: value}]})
                with self.assertRaises(RuntimeApprovalError):
                    load_approved_runtimes(self.runtime_root)
        # Converti en erreur d'environnement par le runner, jamais un TypeError brut.
        self.write({"version": APPROVAL_VERSION, "runtimes": [{**valid, "roots": 5}]})
        with tempfile.TemporaryDirectory() as workspace, mock.patch.dict(
            os.environ, {"POTATO_RUNTIME_ROOT": str(self.runtime_root)},
        ):
            with self.assertRaises(verify.VerificationEnvironmentError) as refused:
                verify.OfficialVerifier(None, Path(workspace))._execute_command(
                    "run", "task", "attempt", Path(workspace), "verify",
                    {"id": "t", "command": ["true"]}, None,
                )
        self.assertIn("approved verification runtimes are refused", str(refused.exception))

    def test_too_broad_or_secret_roots_are_refused(self):
        repository = self.home / "repo"
        (repository / ".git").mkdir(parents=True)
        secret = self.home / ".ssh"
        secret.mkdir()
        for root in (Path.home(), Path("/Users"), Path("/"), repository, secret,
                     self.runtime_root):
            with self.subTest(root=root):
                self.write({"version": APPROVAL_VERSION, "runtimes": [{
                    "executable": str(self.tool), "roots": [str(os.path.realpath(root))],
                    "links": [], "scope": SHARED,
                }]})
                with self.assertRaises(RuntimeApprovalError):
                    load_approved_runtimes(self.runtime_root)

    def test_executables_reaching_secret_or_broad_locations_are_not_approved(self):
        # Une vraie installation au format Python, mais rangée sous `.ssh`.
        prefix = self.home / ".ssh" / "py"
        (prefix / "bin").mkdir(parents=True)
        (prefix / "lib" / "python3.99").mkdir(parents=True)
        (prefix / "lib" / "python3.99" / "os.py").write_text("", encoding="utf-8")
        hidden = prefix / "bin" / "python3.99"
        hidden.write_text("#!/bin/sh\n", encoding="utf-8")
        hidden.chmod(0o755)
        (self.home / "innocent").mkdir()
        link = self.home / "innocent" / "python"
        os.symlink(hidden, link)
        with self.assertRaises(RuntimeApprovalError):
            approve_runtime(link, self.runtime_root, shared=True)
        with self.assertRaises(RuntimeApprovalError):
            approve_runtime(Path.home(), self.runtime_root, shared=True)
        self.assertFalse(approval_path(self.runtime_root).exists())

    def test_tampered_approval_files_are_refused(self):
        approve_runtime(self.tool, self.runtime_root, shared=True)
        path = approval_path(self.runtime_root)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        valid = json.loads(path.read_text())
        cases = {
            "group-writable": lambda: path.chmod(0o664),
            "unknown key": lambda: self.write({**valid, "extra": True}),
            "wrong version": lambda: self.write({**valid, "version": "x"}),
            "relative root": lambda: self.write({"version": APPROVAL_VERSION, "runtimes": [
                {**valid["runtimes"][0], "roots": ["relative"]}]}),
            "invalid json": lambda: path.write_text("{"),
        }
        for name, tamper in cases.items():
            with self.subTest(case=name):
                path.unlink(missing_ok=True)
                approve_runtime(self.tool, self.runtime_root, shared=True)
                tamper()
                with self.assertRaises(RuntimeApprovalError):
                    load_approved_runtimes(self.runtime_root)
        # Le fichier d'approbation remplacé par un lien : refusé.
        elsewhere = self.runtime_root / "elsewhere.json"
        elsewhere.write_text(json.dumps(valid))
        path.unlink()
        os.symlink(elsewhere, path)
        with self.assertRaises(RuntimeApprovalError):
            load_approved_runtimes(self.runtime_root)

    # --- Autorisation orpheline : un projet supprimé ne bloque pas les autres ---

    def test_an_orphaned_entry_is_ignored_and_grants_nothing(self):
        # Projet A et projet B ont chacun leur runtime approuvé ; A est supprimé.
        other = make_tool(self.home / "b")
        approve_runtime(self.tool, self.runtime_root, shared=True)
        entry_b = approve_runtime(other, self.runtime_root, shared=True)
        shutil.rmtree(self.home / "env")
        shutil.rmtree(self.home / "pythons")
        approved = load_approved_runtimes(self.runtime_root)
        # B reste approuvé, exactement ; A n'apporte plus aucune racine ni aucun lien.
        self.assertEqual(list(approved.roots), entry_b["roots"])
        self.assertEqual(list(approved.links), entry_b["links"])
        self.assertEqual(approved.orphans, (str(self.tool),))
        # Le venv seul a disparu, son installation de base existe encore :
        # toujours orphelin, et cette installation n'est pas accordée pour autant.
        third = make_tool(self.home / "c")
        approve_runtime(third, self.runtime_root, shared=True)
        shutil.rmtree(self.home / "c" / "env")
        approved = load_approved_runtimes(self.runtime_root)
        self.assertEqual(list(approved.roots), entry_b["roots"])
        self.assertIn(str(third), approved.orphans)
        # Sans orphelin, le champ est vide : rien ne change pour l'appelant.
        self.assertTrue(revoke_runtime(self.tool, self.runtime_root))
        self.assertTrue(revoke_runtime(third, self.runtime_root))
        self.assertEqual(load_approved_runtimes(self.runtime_root).orphans, ())

    def test_an_orphan_cannot_hide_a_forbidden_or_tampered_entry(self):
        gone = str(self.home / "deleted-project" / ".venv" / "bin" / "python")
        repository = self.home / "repo"
        (repository / ".git").mkdir(parents=True)
        secret = self.home / ".ssh"
        secret.mkdir()
        alias = self.home / "alias"
        os.symlink(self.home / "pythons", alias)
        for roots in ([os.path.realpath(Path.home())], ["/"], [str(repository)],
                      [str(secret)], [str(self.runtime_root.resolve())], [str(alias)],
                      ["relative"], [], 5):
            with self.subTest(roots=roots):
                self.write({"version": APPROVAL_VERSION, "runtimes": [
                    {"executable": gone, "roots": roots, "links": [], "scope": SHARED}]})
                with self.assertRaises(RuntimeApprovalError):
                    load_approved_runtimes(self.runtime_root)
        # Un exécutable relatif ou de mauvais type reste un refus, orphelin ou non.
        for executable in ("relative/python", 3):
            with self.subTest(executable=executable):
                self.write({"version": APPROVAL_VERSION, "runtimes": [
                    {"executable": executable, "roots": ["/nonexistent"], "links": [],
                     "scope": SHARED}]})
                with self.assertRaises(RuntimeApprovalError):
                    load_approved_runtimes(self.runtime_root)
        # Exécutable retiré mais sa racine est encore là : ce n'est pas un projet
        # supprimé, c'est une anomalie, refusée.
        approval_path(self.runtime_root).unlink()
        approve_runtime(self.tool, self.runtime_root, shared=True)
        self.tool.unlink()
        with self.assertRaises(RuntimeApprovalError):
            load_approved_runtimes(self.runtime_root)
        # Exécutable devenu lien cassé : refusé, jamais traité comme orphelin.
        os.symlink(self.home / "nowhere" / "python3.99", self.tool)
        with self.assertRaises(RuntimeApprovalError):
            load_approved_runtimes(self.runtime_root)
        # Racines disparues : l'entrée est orpheline, sans erreur et sans accès.
        self.write({"version": APPROVAL_VERSION, "runtimes": [
            {"executable": gone, "roots": [str(self.home / "deleted-project" / ".venv")],
             "links": [], "scope": SHARED}]})
        approved = load_approved_runtimes(self.runtime_root)
        self.assertEqual((approved.roots, approved.links, approved.orphans), ((), (), (gone,)))

    def test_a_reappearing_executable_is_checked_again_in_full(self):
        approve_runtime(self.tool, self.runtime_root, shared=True)
        shutil.rmtree(self.home / "env")
        self.assertEqual(load_approved_runtimes(self.runtime_root).orphans, (str(self.tool),))
        # Le chemin réapparaît sur une autre installation : racines différentes, refus.
        replacement = make_tool(self.home / "other")
        (self.home / "env" / "bin").mkdir(parents=True)
        shutil.copy(self.home / "other" / "env" / "pyvenv.cfg", self.home / "env")
        os.symlink(os.readlink(replacement), self.tool)
        with self.assertRaises(RuntimeApprovalError):
            load_approved_runtimes(self.runtime_root)

    def test_list_names_orphans_and_revoke_repairs(self):
        import potato

        approve_runtime(self.tool, self.runtime_root, shared=True)
        shutil.rmtree(self.home / "env")
        with mock.patch.dict(os.environ, {"POTATO_RUNTIME_ROOT": str(self.runtime_root)}):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                potato.run_verification_runtime_command(["list"])
            self.assertIn(f"orpheline (ignorée) : {self.tool}", output.getvalue())
            self.assertIn("revoke", output.getvalue())
            with contextlib.redirect_stdout(io.StringIO()):
                potato.run_verification_runtime_command(["revoke", str(self.tool)])
        self.assertEqual(load_approved_runtimes(self.runtime_root).orphans, ())

    def test_approval_records_canonical_roots_and_traversed_links(self):
        entry = approve_runtime(self.tool, self.runtime_root, shared=True)
        self.assertEqual(entry["roots"], sorted([
            os.path.realpath(self.home / "pythons" / "cpython-9.9.1"),
            os.path.realpath(self.home / "env"),
        ]))
        self.assertIn(str(self.home / "pythons" / "cpython-9.9"), entry["links"])
        self.assertTrue(revoke_runtime(self.tool, self.runtime_root))
        self.assertEqual(load_approved_runtimes(self.runtime_root).roots, ())


class IsolationTests(unittest.TestCase):
    """Seul le runner de vérification utilise une approbation."""

    def test_profile_is_unchanged_without_approved_runtime(self):
        workspace, writable = Path("/tmp/ws"), [Path("/tmp/w")]
        expected = """(version 1)
(deny default)
(allow process* sysctl* mach* signal ipc-posix*)
(allow file-read*)
(deny file-read* (subpath "/Users") (subpath "/private/var/root"))
(allow file-read* (subpath "/tmp/ws"))
(allow file-write*
  (subpath "/tmp/ws")
  (subpath "/tmp/w")
  (literal "/dev/null")
  (literal "/dev/tty"))
(deny network*)
"""
        self.assertEqual(verify._sandbox_profile(workspace, writable), expected)
        self.assertEqual(verify._sandbox_profile(workspace, writable, None), expected)

    def test_only_the_verification_runner_reads_approvals(self):
        for module in ROOT.glob("*.py"):
            if module.name in {"verify.py", "verification_runtimes.py", "potato.py"}:
                continue
            with self.subTest(module=module.name):
                self.assertNotIn("verification_runtimes", module.read_text(encoding="utf-8"))
        potato_source = (ROOT / "potato.py").read_text(encoding="utf-8")
        # La CLI écrit l'approbation ; elle ne la transmet à aucun agent.
        self.assertEqual(potato_source.count("from verification_runtimes import"), 1)

    def test_model_and_writer_commands_do_not_inherit_approvals(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = Path(tempfile.mkdtemp(prefix=".potato-runtime-test-", dir=Path.home()))
            self.addCleanup(shutil.rmtree, home, True)
            approve_runtime(make_tool(home), root / "potato-runtime", shared=True)
            workspace = root / "clone"
            (workspace / ".git").mkdir(parents=True)
            for permissions in ({"read_workspace"},
                                {"read_workspace", "write_isolated_workspace"}):
                command, env, _ = runner._build_command(
                    runner.RunnerInvocation(agent_profile(), "prompt"),
                    runner.ExecutionContext(
                        workspace=workspace, permissions=frozenset(permissions),
                        log_dir=root / "logs",
                    ),
                )
                rendered = json.dumps([command, env])
                self.assertNotIn(str(home), rendered)
                self.assertNotIn("sandbox-exec", rendered)



class XcrunShimTests(unittest.TestCase):
    """Un outil enveloppe `xcrun` de /usr/bin est remplacé par l'outil réel, hors
    confinement : sinon « couldn't create cache file » accompagne un code 0."""

    @unittest.skipUnless(Path("/usr/bin/xcrun").exists() and Path("/usr/bin/git").exists(),
                         "outils Apple absents")
    def test_the_real_tool_replaces_the_shim_and_keeps_the_arguments(self):
        import verify

        found = subprocess.run(["/usr/bin/xcrun", "--find", "git"], capture_output=True,
                               text=True, check=False)
        if found.returncode != 0:
            self.skipTest("xcrun ne trouve pas git")
        command = verify._without_xcrun_shim(["git", "diff", "--check"], "/usr/bin:/bin")
        self.assertTrue(command[0].startswith(verify.DEVELOPER_ROOTS), command)
        self.assertEqual(command[1:], ["diff", "--check"])

    def test_other_commands_and_a_failing_lookup_are_left_untouched(self):
        import verify

        self.assertEqual(verify._without_xcrun_shim([sys.executable, "-V"], os.defpath),
                         [sys.executable, "-V"])
        with mock.patch.object(verify, "XCRUN", Path("/usr/bin/false")):
            self.assertEqual(verify._without_xcrun_shim(["git", "status"], "/usr/bin:/bin"),
                             ["git", "status"])


if __name__ == "__main__":
    unittest.main()
