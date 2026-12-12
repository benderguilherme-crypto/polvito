"""Un rédacteur Codex n'écrit aucun cache de bytecode dans son workspace.

Réel (R2, 15 oct.) : un rédacteur a lancé les tests du projet, Python a écrit des
`__pycache__/*.pyc` dans son clone, et le contrôle de périmètre l'a refusé à juste
titre. L'environnement minimal du runner ne transmettait pas ce que la vérification
officielle pose déjà (`PYTHONDONTWRITEBYTECODE=1`, verify.py).
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import runner
from runner import ExecutionContext, RunnerInvocation

WRITER = frozenset({"read_workspace", "write_isolated_workspace", "execute_commands", "write_code"})


def build(adapter_profile, permissions, root):
    profile = dict(runner.CONFIG["profiles"][adapter_profile])
    context = ExecutionContext(workspace=Path(root) / "work", permissions=permissions,
                               log_dir=Path(root) / "log")
    (Path(root) / "work").mkdir(exist_ok=True)
    _, env, _ = runner._build_command(RunnerInvocation(profile, "x"), context)
    return env


class WriterBytecodeEnvironmentTests(unittest.TestCase):
    def test_every_writer_cli_gets_no_bytecode_and_an_outside_cache_prefix(self):
        # R3 (17 oct.) : le rédacteur Grok a lancé les tests et déposé des `.pyc` refusés.
        for profile in ("grok-default", "claude-writer", "codex-default"):
            with self.subTest(profile), tempfile.TemporaryDirectory() as root:
                env = build(profile, WRITER, root)
                self.assertEqual(env["PYTHONDONTWRITEBYTECODE"], "1")
                prefix = Path(env["PYTHONPYCACHEPREFIX"])
                self.assertTrue(prefix.is_relative_to(Path(env["TMPDIR"])))
                self.assertFalse(prefix.resolve().is_relative_to((Path(root) / "work").resolve()))

    def test_codex_writer_gets_no_bytecode_and_an_outside_cache_prefix(self):
        with tempfile.TemporaryDirectory() as root:
            env = build("codex-default", WRITER, root)
            self.assertEqual(env["PYTHONDONTWRITEBYTECODE"], "1")
            prefix = Path(env["PYTHONPYCACHEPREFIX"])
            self.assertTrue(prefix.is_relative_to(Path(env["TMPDIR"])))
            self.assertFalse(prefix.is_relative_to(Path(root) / "work"))

    def test_minimal_environment_carries_no_secret(self):
        with tempfile.TemporaryDirectory() as root:
            env = build("codex-default", WRITER, root)
        self.assertEqual(sorted(env), sorted({
            "PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "XDG_CACHE_HOME", "CODEX_HOME",
            "PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX", *(("TERM",) if "TERM" in os.environ else ())}))
        self.assertFalse([key for key in env if re.search("KEY|TOKEN|SECRET|BASE_URL", key)])

    def test_readonly_codex_and_other_providers_are_unchanged(self):
        with tempfile.TemporaryDirectory() as root:
            readonly = build("codex-default", frozenset({"read_workspace"}), root)
            cursor = build("grok-default", frozenset({"read_workspace"}), root)
        for env in (readonly, cursor):
            self.assertNotIn("PYTHONDONTWRITEBYTECODE", env or {})
            self.assertNotIn("PYTHONPYCACHEPREFIX", env or {})

    def test_tests_run_with_the_writer_environment_leave_no_file_for_the_scope_check(self):
        with tempfile.TemporaryDirectory() as root:
            env = build("codex-default", WRITER, root)
            work = Path(root) / "work"
            (work / "pkg").mkdir()
            (work / "pkg" / "__init__.py").write_text("")
            (work / "pkg" / "mod.py").write_text("def f():\n    return 1\n")
            (work / "tests").mkdir()
            (work / "tests" / "__init__.py").write_text("")
            (work / "tests" / "test_mod.py").write_text(
                "import unittest\nfrom pkg.mod import f\n\n"
                "class T(unittest.TestCase):\n    def test(self):\n        self.assertEqual(f(), 1)\n")
            for command in (["git", "init", "-q"], ["git", "add", "-A"],
                            ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "b"]):
                subprocess.run(command, cwd=work, check=True)
            Path(env["TMPDIR"]).mkdir(parents=True, exist_ok=True)
            result = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests",
                                     "-t", "."], cwd=work, env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            status = subprocess.run(["git", "status", "--porcelain", "--untracked-files=all"],
                                    cwd=work, capture_output=True, text=True).stdout
            self.assertEqual(status, "")
            self.assertEqual(list(work.rglob("*.pyc")), [])


if __name__ == "__main__":
    unittest.main()
