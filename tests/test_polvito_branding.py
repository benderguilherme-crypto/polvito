"""Renommage public : commande `polvito`, compatibilité `potato`, identité Git neutre."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import io
import runpy
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import branding

ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = ROOT / "polvito"
RUN_LAUNCHER = runpy.run_path  # référence gardée avant toute simulation


class PolvitoCommandTests(unittest.TestCase):
    def test_version_names_product_and_author(self):
        result = subprocess.run([sys.executable, str(LAUNCHER), "--version"],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "Polvito — auteur : Guilherme Bender")

    def test_old_python_is_refused_before_the_engine_loads(self):
        stderr = io.StringIO()
        with mock.patch.object(sys, "version_info", (3, 9, 6, "final", 0)), \
                mock.patch.object(sys, "argv", ["polvito", "session"]), \
                mock.patch("runpy.run_path") as engine, redirect_stderr(stderr), \
                self.assertRaises(SystemExit) as stopped:
            RUN_LAUNCHER(str(LAUNCHER), run_name="__main__")
        self.assertEqual(stopped.exception.code, 1)
        self.assertIn("Polvito nécessite Python 3.13", stderr.getvalue())
        engine.assert_not_called()

    def test_arguments_go_unchanged_to_the_historical_entry_point(self):
        argv = ["polvito", "session", "--runtime-root", "/tmp/x"]
        with mock.patch.object(sys, "argv", list(argv)), \
                mock.patch("runpy.run_path") as engine, redirect_stdout(io.StringIO()):
            seen = []
            engine.side_effect = lambda *args, **kwargs: seen.append(list(sys.argv))
            RUN_LAUNCHER(str(LAUNCHER), run_name="__main__")
        engine.assert_called_once_with(str(ROOT / "potato.py"), run_name="__main__")
        self.assertEqual(seen, [[str(ROOT / "potato.py"), *argv[1:]]])

    def test_historical_command_is_kept(self):
        self.assertTrue((ROOT / "potato.py").is_file())
        self.assertTrue(LAUNCHER.stat().st_mode & 0o111)


class NeutralGitIdentityTests(unittest.TestCase):
    def test_engine_repositories_use_the_neutral_identity(self):
        self.assertEqual((branding.GIT_NAME, branding.GIT_EMAIL), ("Polvito", "polvito@localhost"))
        for name in ("workspace.py", "orchestration_source.py", "local_sources.py", "chat_demo.py"):
            source = (ROOT / name).read_text(encoding="utf-8")
            self.assertIn("GIT_NAME", source, name)
            # Aucune identité écrite en dur : chaque ligne qui règle user.name passe par GIT_NAME.
            lines = [line for line in source.splitlines() if "user.name" in line]
            self.assertTrue(lines, name)
            for line in lines:
                self.assertIn("GIT_NAME", line, f"{name}: {line.strip()}")

    def test_sanitized_writer_view_is_committed_as_polvito(self):
        import tempfile
        from workspace import _commit_sanitized_view

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            (path / "a.txt").write_text("a\n")
            blob = subprocess.run(["git", "hash-object", "--no-filters", "a.txt"], cwd=path,
                                  capture_output=True, text=True, check=True).stdout.strip()
            view = {"entries": [("100644", blob, "a.txt")], "timestamp": 0, "commit": "x"}
            commit = _commit_sanitized_view(path, view)
            author = subprocess.run(["git", "log", "-1", "--format=%an <%ae>", commit], cwd=path,
                                    capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(author, "Polvito <polvito@localhost>")


if __name__ == "__main__":
    unittest.main()
