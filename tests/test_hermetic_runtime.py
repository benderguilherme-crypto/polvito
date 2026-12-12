"""Les tests ne touchent jamais l'environnement de l'utilisateur.

Garde-fou de `tests/hermetic_runtime.py` : chaque module de test l'importe en
premier ; l'isolement tient pour un module lancé seul comme dans la suite.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import ast
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.hermetic_runtime import HOME, RUNTIME_ROOT, _real_home, scrubbed

ROOT = Path(__file__).resolve().parent.parent
TESTS = ROOT / "tests"
MARKER = "tests.hermetic_runtime"


def first_import(path):
    """Nom du premier module importé (hors `from __future__`)."""
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.ImportFrom) and node.module == "__future__":
            continue
        if isinstance(node, ast.Import):
            return node.names[0].name
        if isinstance(node, ast.ImportFrom):
            return node.module
    return None


class EveryTestModuleIsHermetic(unittest.TestCase):
    def test_every_test_module_imports_the_isolation_first(self):
        modules = sorted(TESTS.glob("test_*.py"))
        self.assertGreater(len(modules), 200)
        missing = [path.name for path in modules if first_import(path) != MARKER]
        self.assertEqual(missing, [], "import tests.hermetic_runtime doit être le premier import")


class ThisProcessIsIsolated(unittest.TestCase):
    def test_home_and_potato_runtime_are_disposable(self):
        import potato
        import runner
        from verification_runtimes import operator_root

        real = _real_home()
        self.assertEqual(Path.home(), HOME)
        self.assertNotEqual(HOME, real)
        self.assertTrue(HOME.is_relative_to(real))  # sous /Users : le confinement le refuse
        self.assertTrue(HOME.name.startswith(".potato-tests-home-"))
        self.assertEqual(operator_root(), RUNTIME_ROOT)
        self.assertEqual(potato._runtime_root(), RUNTIME_ROOT)
        for path in (runner.potato_codex_home(), runner.potato_codex_qual_home()):
            self.assertTrue(path.is_relative_to(HOME), path)
        for personal in (".potato-runtime", ".codex", ".codex-potato", ".claude"):
            self.assertFalse(operator_root().is_relative_to(real / personal))

    def test_no_provider_identity_is_inherited(self):
        leaked = [name for name in os.environ
                  if scrubbed(name) and name != "POTATO_RUNTIME_ROOT"]
        self.assertEqual(leaked, [])
        for name in ("OPENAI_API_KEY", "YOUTUBE_API_KEY", "GH_TOKEN", "AWS_SECRET_ACCESS_KEY",
                     "CODEX_HOME", "SSH_AUTH_SOCK", "SOME_SERVICE_PASSWORD"):
            self.assertTrue(scrubbed(name), name)
        for name in ("PATH", "LANG", "TMPDIR", "USER", "SHELL", "TERM"):
            self.assertFalse(scrubbed(name), name)


@unittest.skipUnless(sys.platform == "darwin" and Path("/usr/bin/security").exists(),
                     "trousseau macOS")
class TheUsersKeychainIsOutOfReach(unittest.TestCase):
    """Avant l'isolement, deux tests lisaient les vrais jetons Claude et Cursor du
    trousseau (claude_session) pour les passer à de faux clients. Le HOME jetable
    retire le trousseau de connexion de la recherche : la lecture échoue."""

    def test_provider_sessions_cannot_be_read_from_the_keychain(self):
        for service in ("Claude Code-credentials", "cursor-access-token"):
            with self.subTest(service=service):
                # Code de retour seulement : aucune sortie n'est lue ni affichée.
                found = subprocess.run(
                    ["/usr/bin/security", "find-generic-password", "-s", service],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, timeout=20)
                self.assertNotEqual(found.returncode, 0)

    def test_potato_reports_the_sessions_unavailable(self):
        from claude_session import SessionUnavailable, cursor_session_token

        with self.assertRaises(SessionUnavailable):
            cursor_session_token()


class AModuleRunAloneIsIsolatedToo(unittest.TestCase):
    def test_a_fresh_process_ignores_the_users_home_runtime_and_keys(self):
        # Un processus neuf, comme `python3 -m unittest tests.test_x` lancé à la main
        # depuis un shell qui porte le vrai HOME, un runtime et des identifiants.
        with tempfile.TemporaryDirectory() as decoy:
            environment = {**os.environ, "HOME": str(_real_home()),
                           "POTATO_RUNTIME_ROOT": decoy, "OPENAI_API_KEY": "not-a-real-key",
                           "ANTHROPIC_API_KEY": "not-a-real-key", "CODEX_HOME": decoy,
                           "SERVICE_TOKEN": "not-a-real-token"}
            script = ("import tests.hermetic_runtime, json, os, potato, runner\n"
                      "from verification_runtimes import operator_root\n"
                      "print(json.dumps({'home': os.environ['HOME'],"
                      " 'runtime': str(operator_root()), 'potato': str(potato._runtime_root()),"
                      " 'codex': str(runner.potato_codex_home()),"
                      " 'keys': sorted(k for k in os.environ if k.endswith(('_API_KEY',"
                      " '_TOKEN')) or k == 'CODEX_HOME')}))\n")
            result = subprocess.run([sys.executable, "-c", script], cwd=ROOT, env=environment,
                                    capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stderr)
            seen = json.loads(result.stdout.strip().splitlines()[-1])
            home = Path(seen["home"])
            self.assertNotEqual(home, _real_home())
            self.assertTrue(home.name.startswith(".potato-tests-home-"))
            for key in ("runtime", "potato", "codex"):
                self.assertTrue(Path(seen[key]).is_relative_to(home), seen)
                self.assertFalse(Path(seen[key]).is_relative_to(Path(decoy)), seen)
            self.assertEqual(seen["keys"], [])
            # Le dossier jetable du processus fils est effacé à sa sortie.
            self.assertFalse(home.exists())

    def test_a_child_process_reuses_the_parents_home_and_leaves_nothing(self):
        # Un enfant (multiprocessing, sous-processus) hérite du HOME jetable : il le
        # réutilise, même s'il se termine sans `atexit`, et ne crée aucun dossier.
        before = set(_real_home().glob(".potato-tests-home-*"))
        script = ("import os, tests.hermetic_runtime as h\n"
                  "print(h.HOME, flush=True)\n"
                  "os._exit(0)\n")
        result = subprocess.run([sys.executable, "-c", script], cwd=ROOT,
                                capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(Path(result.stdout.strip()), HOME)
        self.assertEqual(set(_real_home().glob(".potato-tests-home-*")), before)


if __name__ == "__main__":
    unittest.main()
