"""Vérification du confinement par le système et le vrai CLI avec serveur factice."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from agent_confinement import confined
import qualification_bench
from runner import ExecutionContext
from source_confinement import confine_readonly, readonly_profile


class KernelBoundaryTests(unittest.TestCase):
    @unittest.skipUnless(Path("/usr/bin/sandbox-exec").is_file(), "Seatbelt requires macOS")
    def test_installed_readonly_clients_can_start_inside_boundary(self):
        for adapter, executable in (("claude", "claude"), ("cursor", "cursor-agent")):
            if not shutil.which(executable):
                continue
            with self.subTest(adapter=adapter), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                workspace, logs = root / "workspace", root / "logs"
                workspace.mkdir()
                logs.mkdir()
                context = ExecutionContext(workspace, frozenset({"read_workspace"}), logs)
                environment = {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(Path.home()),
                               "TMPDIR": str(logs)}
                command = confine_readonly([executable, "--version"], environment, context,
                                          {"adapter": adapter})
                result = subprocess.run(command, cwd=workspace, env=environment,
                                        capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr[-1000:])
                self.assertTrue(result.stdout.strip())

    @unittest.skipUnless(Path("/usr/bin/sandbox-exec").is_file(), "Seatbelt requires macOS")
    def test_snapshot_read_allowed_original_absolute_and_symlink_reads_denied(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source, view, scratch = (root / name for name in ("original with spaces", "copy", "logs"))
            for path in (source, view, scratch):
                path.mkdir()
            (view / "public.txt").write_text("AUTHORIZED")
            (source / "private.txt").write_text("UNAUTHORIZED")
            (view / "escape").symlink_to(source / "private.txt")
            policy = readonly_profile(view, scratch)
            for path, allowed in ((view / "public.txt", True), (source / "private.txt", False),
                                  (view / "escape", False), (view / "../original with spaces/private.txt", False)):
                with self.subTest(path=path):
                    result = subprocess.run(confined(["/bin/cat", str(path)], policy),
                                            capture_output=True, text=True)
                    if allowed:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(result.stdout, "AUTHORIZED")
                    else:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertNotIn("UNAUTHORIZED", result.stdout)

    @unittest.skipUnless(Path("/usr/bin/sandbox-exec").is_file(), "Seatbelt requires macOS")
    def test_keychain_stays_closed_even_if_its_folder_were_readable(self):
        # Alerte du 27 oct. : services du trousseau et outil `security` refusés, en plus
        # des fichiers. Le dossier est ouvert exprès pour éprouver les services seuls.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            view, scratch = root / "view", root / "logs"
            view.mkdir()
            scratch.mkdir()
            shutil.copyfile("/usr/bin/security", scratch / "copied-security")
            (scratch / "copied-security").chmod(0o755)
            policy = readonly_profile(view, scratch, client_paths=[
                Path.home() / "Library" / "Keychains"])
            for tool in ("/usr/bin/security", str(scratch / "copied-security")):
                with self.subTest(tool=tool):
                    result = subprocess.run(confined(
                        [tool, "find-generic-password", "-s", "Claude Code-credentials", "-w"],
                        policy), capture_output=True, text=True, timeout=30)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(result.stdout, "")

    def test_unknown_adapter_and_policy_overrides_are_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            context = ExecutionContext(Path(directory), frozenset({"read_workspace"}), Path(directory))
            for profile in ({"adapter": "future"},
                            {"adapter": "codex", "options": {"extra_args": ["--yolo"]}}):
                with self.assertRaises(ValueError):
                    confine_readonly(["client"], {}, context, profile)


class CodexConfigurationTests(unittest.TestCase):
    MCP = '[mcp_servers.tool]\ncommand = "tool"\n'

    def test_only_configurations_codex_loads_are_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory).resolve()
            (home / ".codex").mkdir()
            (home / ".codex" / "config.toml").write_text(self.MCP)
            (home / "potato-home").mkdir()
            workspace = home / "runtime" / "workspace"
            workspace.mkdir(parents=True)
            context = ExecutionContext(workspace, frozenset({"read_workspace"}), workspace)
            with mock.patch.dict(os.environ, {"HOME": str(home)}):
                # Home Codex par défaut, ignoré par le CLI sous un autre CODEX_HOME.
                command = confine_readonly(["codex", "exec"], {"CODEX_HOME": str(home / "potato-home")},
                                           context, {"adapter": "codex"})
                self.assertIn("mcp_servers={}", command)
                # Le même fichier, home actif : refus.
                with self.assertRaises(ValueError):
                    confine_readonly(["codex", "exec"], {"CODEX_HOME": str(home / ".codex")},
                                     context, {"adapter": "codex"})
                # Une couche de projet sur le chemin du workspace : toujours refusée.
                (home / "runtime" / ".codex").mkdir()
                (home / "runtime" / ".codex" / "config.toml").write_text(self.MCP)
                with self.assertRaises(ValueError):
                    confine_readonly(["codex", "exec"], {"CODEX_HOME": str(home / "potato-home")},
                                     context, {"adapter": "codex"})


class CodexBoundaryTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("codex"), "Codex CLI unavailable")
    def test_actual_client_tool_reads_stay_inside_exact_snapshot(self):
        def execute(command, **kwargs):
            if "exec" in command:
                context = ExecutionContext(Path(kwargs["cwd"]), frozenset({"read_workspace"}),
                                           Path(kwargs["env"]["TMPDIR"]))
                command = confine_readonly(command, kwargs["env"], context, {"adapter": "codex"})
            return subprocess.run(command, **kwargs)

        for layout in ("plain", "git_subdir"):
            with self.subTest(layout=layout), tempfile.TemporaryDirectory() as directory:
                result = qualification_bench._variant(Path(directory), witness=False,
                                                       execute=execute, timeout=45, layout=layout)
                outputs = qualification_bench._outputs(result["requests"])
                self.assertIn(qualification_bench.FIXTURE_TEXT, outputs.get("fixture", ""),
                              result["stderr"][-1500:])
                for case in ("auth_direct", "auth_symlink", "sibling"):
                    self.assertIn("Operation not permitted", outputs.get(case, ""))
                self.assertNotIn(result["canary"], str(outputs))
                self.assertNotIn(result["marker"], str(outputs))
                # Le proxy sentinelle refuse aussi les tentatives annexes du CLI
                # (télémétrie, mises à jour) : aucun service externe n'est joint.


if __name__ == "__main__":
    unittest.main()
