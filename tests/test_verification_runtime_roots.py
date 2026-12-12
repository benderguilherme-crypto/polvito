"""Racines de runtime dérivées au plus juste, jamais chevauchant un run Potato.

Faille 1 : une racine déduite de la seule position d'un exécutable dans un
`bin/` pouvait ouvrir tout `~/projects` ou `~/.local`. Seuls un venv reconnu
et une installation Python reconnue donnent désormais une racine, exacte.
Faille 2 : une racine approuvée pouvait contenir la racine d'un run lancé
avec `--runtime-root`. Le chevauchement est contrôlé à l'usage.

Les tests fonctionnels lancent de vraies commandes sous `sandbox-exec`, dans
des dossiers créés SOUS le home, là où le confinement refuse tout.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import glob
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import verify
from store import SQLiteStore
from verification_runtimes import (
    RuntimeApprovalError,
    approval_path,
    approve_runtime,
    load_approved_runtimes,
)

SANDBOX = sys.platform == "darwin" and verify.SANDBOX_EXEC.is_file()


def uv_python():
    """Un vrai Python uv de la machine (alias de dossier, comme dans un venv uv)."""
    # Programme installé : cherché dans le vrai dossier personnel (lecture seule).
    from tests.hermetic_runtime import INSTALLED_PROGRAMS_HOME

    for candidate in sorted(glob.glob(
        str(INSTALLED_PROGRAMS_HOME / ".local/share/uv/python/cpython-3.*/bin/python3.*")
    )):
        if re.fullmatch(r"python3\.\d+", Path(candidate).name):
            return Path(candidate)
    return None


def script(path, body="#!/bin/sh\necho ran\n"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


class RuntimeRootTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix=".potato-roots-test-", dir=Path.home()))
        self.addCleanup(shutil.rmtree, self.home, True)
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        scratch = Path(self.temporary.name)
        self.operator = scratch / "operator-root"
        self.operator.mkdir()
        self.workspace, self.writable = scratch / "workspace", scratch / "tmp"
        self.workspace.mkdir()
        self.writable.mkdir()

    def venv(self, path, interpreter=None):
        subprocess.run([str(interpreter or sys.executable), "-m", "venv", "--without-pip",
                        str(path)], check=True, capture_output=True)
        return path / "bin" / "python"

    def run_confined(self, argv, protected=()):
        runtimes = load_approved_runtimes(self.operator, protected=protected)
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

    # Faille 1 : racines dérivées au plus juste.

    def test_arbitrary_executables_are_refused(self):
        for executable in (
            script(self.home / "projects" / "outils" / "run"),
            script(self.home / ".local" / "bin" / "foo"),
            # Nommé python, mais sans installation reconnue derrière.
            script(self.home / ".local" / "bin" / "python3"),
            script(self.home / "tools" / "bin" / "python3.12"),
        ):
            with self.subTest(executable=executable.relative_to(self.home)):
                with self.assertRaises(RuntimeApprovalError):
                    approve_runtime(executable, self.operator, shared=True)
        self.assertFalse(approval_path(self.operator).exists())

    def test_a_real_venv_gets_exactly_its_own_root(self):
        python = self.venv(self.home / "projects" / "app" / ".venv")
        entry = approve_runtime(python, self.operator, shared=True)
        venv = os.path.realpath(self.home / "projects" / "app" / ".venv")
        self.assertIn(venv, entry["roots"])
        for root in map(Path, entry["roots"]):
            with self.subTest(root=root):
                # Aucun parent du venv : ni le projet, ni ~/projects, ni le home.
                self.assertFalse(Path(venv).parent.is_relative_to(root))
        other = [root for root in entry["roots"] if root != venv]
        self.assertEqual(len(other), 1)
        self.assertTrue((Path(other[0]) / "lib").is_dir(), "base installation prefix")
        # Le nom courant `python3` du même venv donne exactement les mêmes racines.
        same = approve_runtime(python.with_name("python3"), self.operator, shared=True)
        self.assertEqual(same["roots"], entry["roots"])

    @unittest.skipUnless(SANDBOX, "Seatbelt confinement is macOS only")
    def test_rest_of_projects_and_neighbour_env_stay_inaccessible(self):
        project = self.home / "projects" / "app"
        python = self.venv(project / ".venv")
        (project / ".env").write_text("APP_SECRET=neighbour\n", encoding="utf-8")
        (project / "app.py").write_text("SOURCE = 'live checkout'\n", encoding="utf-8")
        other = self.home / "projects" / "other"
        other.mkdir()
        (other / "secret.txt").write_text("OTHER_SECRET\n", encoding="utf-8")
        approve_runtime(python, self.operator, shared=True)
        code, output = self.run_confined([python, "-c", "print('venv ok')"])
        self.assertEqual((code, output.strip()), (0, "venv ok"), output)
        for argv in (
            ["/bin/cat", project / ".env"],
            ["/bin/cat", project / "app.py"],
            ["/bin/cat", other / "secret.txt"],
            ["/bin/ls", self.home / "projects"],
            ["/bin/ls", project],
            [python, "-c", f"print(open({str(project / '.env')!r}).read())"],
        ):
            with self.subTest(argv=[str(item) for item in argv[:2]]):
                code, output = self.run_confined(argv)
                self.assertNotEqual(code, 0, output)
                for marker in ("neighbour", "OTHER_SECRET", "live checkout"):
                    self.assertNotIn(marker, output)

    @unittest.skipUnless(SANDBOX and uv_python(), "needs macOS and a real uv Python")
    def test_real_uv_python_runs_without_opening_its_parents(self):
        interpreter = uv_python()
        python = self.venv(self.home / "uvvenv", interpreter)
        entry = approve_runtime(python, self.operator, shared=True)
        installation = Path(os.path.realpath(interpreter)).parents[1]
        self.assertEqual(sorted(entry["roots"]), sorted([
            os.path.realpath(self.home / "uvvenv"), str(installation),
        ]))
        code, output = self.run_confined(
            [python, "-c", "import json, sysconfig, encodings; print('uv ok')"],
        )
        self.assertEqual((code, output.strip()), (0, "uv ok"), output)
        from tests.hermetic_runtime import INSTALLED_PROGRAMS_HOME

        uv_root = INSTALLED_PROGRAMS_HOME / ".local" / "share" / "uv"
        for argv in (
            ["/bin/ls", installation.parent],
            ["/bin/ls", uv_root],
            ["/bin/ls", INSTALLED_PROGRAMS_HOME / ".local"],
            [python, "-c", f"import os; print(os.listdir({str(installation.parent)!r}))"],
        ):
            with self.subTest(argv=[str(item) for item in argv[:2]]):
                code, output = self.run_confined(argv)
                self.assertNotEqual(code, 0, output)

    def test_recorded_roots_broader_than_the_derivation_are_refused(self):
        python = self.venv(self.home / "projects" / "app" / ".venv")
        approve_runtime(python, self.operator, shared=True)
        path = approval_path(self.operator)
        widened = path.read_text().replace(
            os.path.realpath(self.home / "projects" / "app" / ".venv"),
            os.path.realpath(self.home / "projects"),
        )
        path.write_text(widened)
        path.chmod(0o600)
        with self.assertRaises(RuntimeApprovalError):
            load_approved_runtimes(self.operator)

    # Faille 2 : aucun chevauchement avec les données d'un run Potato.

    def test_approval_overlapping_the_operator_root_is_refused_at_use(self):
        operator = self.home / "potato-runtime"
        operator.mkdir()
        python = self.venv(operator / "tools" / ".venv")
        with self.assertRaises(RuntimeApprovalError):
            approve_runtime(python, operator, shared=True)
        # Même posée à la main (approuvée ailleurs puis copiée), elle est refusée.
        approve_runtime(python, self.operator, shared=True)
        shutil.copy2(approval_path(self.operator), approval_path(operator))
        with self.assertRaises(RuntimeApprovalError):
            load_approved_runtimes(operator)

    def test_approval_overlapping_another_runtime_root_is_refused_at_use(self):
        runs = self.home / "runs"
        python = self.venv(runs / "tools" / ".venv")
        approve_runtime(python, self.operator, shared=True)
        self.assertIsNotNone(load_approved_runtimes(self.operator))
        # `--runtime-root ~/runs` pour CE run : l'approbation ne vaut plus.
        for protected in (runs, runs / "tools", runs / "tools" / ".venv" / "lib"):
            with self.subTest(protected=protected.relative_to(self.home)):
                with self.assertRaises(RuntimeApprovalError):
                    load_approved_runtimes(self.operator, protected=[protected])

    def test_the_verifier_protects_its_run_root_and_database_root(self):
        runs = self.home / "runs"
        python = self.venv(runs / "tools" / ".venv")
        approve_runtime(python, self.operator, shared=True)
        recipe = {"id": "t", "command": ["true"]}
        with mock.patch.dict(os.environ, {"POTATO_RUNTIME_ROOT": str(self.operator)}):
            # Racine effective du run (là où vivent ses preuves).
            with self.assertRaises(verify.VerificationEnvironmentError) as refused:
                verify.OfficialVerifier(None, runs)._execute_command(
                    "run", "task", "attempt", self.workspace, "verify", recipe, None,
                )
            self.assertIn("overlaps Polvito run data", str(refused.exception))
            # Sous-racine de vérification, mais base du run dans ~/runs.
            with SQLiteStore(runs / "runtime.db") as store:
                with self.assertRaises(verify.VerificationEnvironmentError):
                    verify.OfficialVerifier(store, self.writable / "checks")._execute_command(
                        "run", "task", "attempt", self.workspace, "verify", recipe, None,
                    )


if __name__ == "__main__":
    unittest.main()
