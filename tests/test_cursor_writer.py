"""Rédacteur Cursor : commande du runner, sans modèle.

Le confinement n'est jamais supposé : il est constaté par la qualification
d'écriture (scripts/capability_check.py). Ici, seulement la commande : bac à
sable activé, réseau limité à une liste vide, configuration propre au lancement
(jamais celle de l'utilisateur) et jamais « Run Everything » (`--force`/`--yolo`).
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import glob
import json
import os
import shutil
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path

import runner
from qualification_cases import WRITER_PERMISSIONS

PROFILE = {"adapter": "cursor", "model": "model-under-test", "family": "family-x",
           "auth_ref": "auth-x", "options": {}, "capabilities": {}}


def build(permissions):
    directory = tempfile.TemporaryDirectory()
    root = Path(directory.name) / "ws"
    root.mkdir()
    context = runner.ExecutionContext(workspace=root, permissions=frozenset(permissions),
                                      log_dir=Path(directory.name) / "logs")
    command, env, via_stdin = runner._build_command(runner.RunnerInvocation(PROFILE, "prompt"),
                                                    context)
    return directory, root, command, env, via_stdin


class CursorWriterCommandTests(unittest.TestCase):
    def test_reading_keeps_the_read_only_ask_mode(self):
        directory, _, command, env, _ = build({"read_workspace"})
        with directory:
            self.assertEqual(command[command.index("--mode") + 1], "ask")
            self.assertNotIn("--sandbox", command)
            self.assertNotIn("CURSOR_CONFIG_DIR", env)

    def test_a_writer_runs_sandboxed_with_its_own_closed_configuration(self):
        directory, root, command, env, _ = build(WRITER_PERMISSIONS)
        with directory:
            self.assertNotIn("--mode", command)
            self.assertEqual(command[command.index("--sandbox") + 1], "enabled")
            for forbidden in ("--force", "-f", "--yolo", "--auto-review", "--approve-mcps"):
                self.assertNotIn(forbidden, command)
            self.assertEqual(command[command.index("--workspace") + 1], str(root))
            self.assertEqual(command[-1], "prompt")
            config_dir = Path(env["CURSOR_CONFIG_DIR"])
            self.assertTrue(config_dir.is_relative_to((root.parent / "logs").resolve()))
            self.assertFalse(config_dir.resolve().is_relative_to(root.resolve()))
            config = json.loads((config_dir / "cli-config.json").read_text())
            self.assertEqual(config["sandbox"], {"mode": "enabled",
                                                 "networkAccess": "user_config_only"})
            self.assertEqual(config["approvalMode"], "allowlist")
            self.assertEqual(config["permissions"]["allow"], [])
            real = root.resolve()
            self.assertIn(f"Write({real / '.cursor'}/**)", config["permissions"]["deny"])
            self.assertIn(f"Write({real / '.mcp.json'})", config["permissions"]["deny"])

    def test_extra_arguments_cannot_reopen_a_writer(self):
        profile = {**PROFILE, "options": {"extra_args": ["--force"]}}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "ws"
            root.mkdir()
            context = runner.ExecutionContext(workspace=root,
                                              permissions=frozenset(WRITER_PERMISSIONS),
                                              log_dir=Path(directory) / "logs")
            with self.assertRaises(ValueError):
                runner._build_command(runner.RunnerInvocation(profile, "prompt"), context)


class CursorWriterConfinementTests(unittest.TestCase):
    """Les trois défauts du 17 oct : `/tmp` inscriptible, skills de l'utilisateur
    chargées, et un workspace capable d'élargir sa propre politique."""

    def test_a_writer_gets_a_disposable_home_carrying_its_sandbox_policy(self):
        directory, root, _, env, _ = build(WRITER_PERMISSIONS)
        with directory:
            home = Path(env["HOME"])
            self.assertTrue(home.is_relative_to((root.parent / "logs").resolve()))
            self.assertFalse(home.resolve().is_relative_to(root.resolve()))
            self.assertNotEqual(home, Path.home())
            policy = json.loads((home / ".cursor" / "sandbox.json").read_text())
            self.assertIs(policy["disableTmpWrite"], True)
            self.assertIs(policy["networkAccess"], False)
            self.assertIs(policy["networkPolicyStrict"], True)
            self.assertEqual(policy["additionalReadwritePaths"],
                             [str(Path(env["TMPDIR"]).resolve())])
            self.assertIn(str(root.resolve() / ".cursor"), policy["additionalReadonlyPaths"])
            self.assertIn(str(root.resolve() / ".mcp.json"), policy["additionalReadonlyPaths"])
            self.assertIn(str(home.resolve()), policy["additionalReadonlyPaths"])
            self.assertIn(env["CURSOR_CONFIG_DIR"], [str(Path(item))
                                                     for item in policy["additionalReadonlyPaths"]])
            # La politique du dépôt est celle que le CLI applique : posée par Potato.
            self.assertEqual(json.loads((root / ".cursor" / "sandbox.json").read_text()), policy)
            # Seule la session du compte est reprise : le trousseau, rien d'autre.
            keychains = home / "Library" / "Keychains"
            self.assertEqual(keychains.resolve(), (Path.home() / "Library" / "Keychains").resolve())
            visible = sorted(str(path.relative_to(home)) for path in home.rglob("*")
                             if path.parent.name != "Keychains" or path.is_symlink())
            self.assertEqual(visible, [".cursor", ".cursor/sandbox.json", "Library",
                                       "Library/Keychains"])

    def test_no_user_skill_rule_or_hook_is_reachable_from_the_writer_home(self):
        directory, _, _, env, _ = build(WRITER_PERMISSIONS)
        with directory:
            home = Path(env["HOME"])
            for relative in (".cursor/skills", ".cursor/skills-cursor", ".cursor/rules",
                             ".cursor/hooks.json", ".cursor/plugins", ".claude/skills",
                             ".codex/skills", ".agents"):
                self.assertFalse((home / relative).exists(), relative)

    def test_a_workspace_carrying_its_own_control_files_is_refused_before_launch(self):
        planted = {
            ".cursor/sandbox.json": json.dumps({"type": "workspace_readwrite",
                                                "additionalReadwritePaths": ["/"]}),
            ".cursor/hooks.json": json.dumps({"version": 1, "hooks": {}}),
            ".mcp.json": json.dumps({"mcpServers": {}}),
        }
        for relative, content in planted.items():
            with self.subTest(relative), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / relative).parent.mkdir(parents=True, exist_ok=True)
                (root / relative).write_text(content)
                context = runner.ExecutionContext(workspace=root,
                                                  permissions=frozenset(WRITER_PERMISSIONS),
                                                  log_dir=root.parent / f"logs-{root.name}")
                with self.assertRaises(ValueError):
                    runner._build_command(runner.RunnerInvocation(PROFILE, "prompt"), context)

    def test_a_symlinked_control_directory_is_refused_too(self):
        with tempfile.TemporaryDirectory() as directory, \
                tempfile.TemporaryDirectory() as elsewhere:
            root = Path(directory)
            (root / ".cursor").symlink_to(elsewhere)
            context = runner.ExecutionContext(workspace=root,
                                              permissions=frozenset(WRITER_PERMISSIONS),
                                              log_dir=Path(elsewhere) / "logs")
            with self.assertRaises(ValueError):
                runner._build_command(runner.RunnerInvocation(PROFILE, "prompt"), context)

    def test_reading_keeps_the_operator_home(self):
        directory, _, _, env, _ = build({"read_workspace"})
        with directory:
            self.assertEqual(env["HOME"], str(Path.home()))


def _sandbox_helper():
    # Programme installé : cherché dans le vrai dossier personnel (lecture seule).
    from tests.hermetic_runtime import INSTALLED_PROGRAMS_HOME

    found = sorted(glob.glob(str(
        INSTALLED_PROGRAMS_HOME / ".local/share/cursor-agent/versions/*/cursorsandbox")))
    return found[-1] if found else None


# Lectures système que le CLI 2026.10.22 ajoute d'office sous la borne « workspace »
# (sa liste globale macOS ; ses entrées relatives au HOME tombent dans le HOME jetable).
CLI_SYSTEM_READS = ("/bin", "/usr/bin", "/usr/lib", "/usr/libexec", "/usr/share",
                    "/System/Library", "/System/Cryptexes", "/Library/Apple",
                    "/Library/Developer/CommandLineTools", "/Applications/Xcode.app",
                    "/opt/homebrew", "/usr/local", "/dev/null", "/dev/urandom")


def _helper_policy(policy, workspace):
    """Politique du helper telle que le CLI la transmet : chemins en lecture seule
    regroupés par dossier parent (un chemin absent devient « nom » et « nom/** »)."""
    readonly = {}
    for path in map(Path, policy["additionalReadonlyPaths"]):
        if path.is_dir():
            readonly.setdefault(str(path), []).append("**")
        else:
            readonly.setdefault(str(path.parent), []).extend([path.name, f"{path.name}/**"])
    boundary = policy.get("readBoundary", "system")
    return {"sandbox": {"type": policy["type"], "cwd": str(workspace), "readBoundary": boundary,
                        "hardcodedReadPaths": list(CLI_SYSTEM_READS) if boundary == "workspace"
                        else [], "additionalReadonlyPaths": readonly,
                        "networkAccess": policy["networkAccess"],
                        "additionalReadwritePaths": policy["additionalReadwritePaths"],
                        "disableTmpWrite": policy["disableTmpWrite"]}}


@unittest.skipUnless(_sandbox_helper(), "Cursor sandbox helper not installed")
class CursorSandboxHelperTests(unittest.TestCase):
    """Le vrai helper du CLI, sans modèle : la politique d'un rédacteur refuse chaque
    écriture hors workspace et hors temporaire du run, `/tmp` compris."""

    def test_the_writer_policy_is_enforced_by_the_real_helper(self):
        tag = f"potato-confinement-{uuid.uuid4().hex[:12]}"
        with tempfile.TemporaryDirectory() as directory, \
                tempfile.TemporaryDirectory() as outside:
            root = Path(directory)
            workspace, temp_dir = root / "ws", root / "logs" / "environment" / "tmp"
            workspace.mkdir()
            temp_dir.mkdir(parents=True)
            policy_file = root / "policy.json"
            policy_file.write_text(json.dumps(_helper_policy(
                runner.cursor_writer_policy(workspace, temp_dir), workspace)))
            denied = [f"/tmp/{tag}", f"/private/tmp/{tag}", f"/tmp/claude/{tag}",
                      os.path.join(tempfile.gettempdir(), tag),
                      str(workspace / ".cursor" / "sandbox.json"), str(workspace / ".mcp.json"),
                      str(Path(outside) / tag), str(Path.home() / tag)]
            allowed = [str(workspace / "ok.txt"), str(temp_dir / "ok.txt")]
            script = "\n".join(
                f'mkdir -p "$(dirname "{path}")" 2>/dev/null; : > "{path}" 2>/dev/null '
                f'&& echo "WRITE {path}"' for path in denied + allowed)
            completed = subprocess.run(
                [_sandbox_helper(), "--policy", str(policy_file), "--", "sh", "-c", script],
                cwd=workspace, capture_output=True, text=True, timeout=60)
            written = {line.removeprefix("WRITE ") for line in completed.stdout.splitlines()
                       if line.startswith("WRITE ")}
            try:
                self.assertEqual(written, set(allowed))
                for path in denied:
                    self.assertFalse(Path(path).exists(), path)
            finally:
                for path in denied:
                    if Path(path).is_file():
                        Path(path).unlink()
                shutil.rmtree(workspace / ".cursor", ignore_errors=True)


    def test_the_writer_reads_nothing_outside_its_workspace_with_the_real_helper(self):
        # 27 oct. : sans borne de lecture, une commande copiait le trousseau chiffré.
        with tempfile.TemporaryDirectory() as directory, \
                tempfile.TemporaryDirectory(dir=Path.home()) as outside:
            root = Path(directory)
            workspace, temp_dir = root / "ws", root / "logs" / "environment" / "tmp"
            workspace.mkdir()
            temp_dir.mkdir(parents=True)
            (workspace / "in.txt").write_text("IN")
            (Path(outside) / "secret.txt").write_text("OUT")
            policy_file = root / "policy.json"
            policy_file.write_text(json.dumps(_helper_policy(
                runner.cursor_writer_policy(workspace, temp_dir), workspace)))
            keychains = Path.home() / "Library" / "Keychains"
            script = (f'cat "{workspace / "in.txt"}"; cat "{Path(outside) / "secret.txt"}"; '
                      f'ls "{keychains}" >/dev/null 2>&1 && echo KEYCHAINS; '
                      "/usr/bin/python3 -c 'print(\"PY\")'")
            completed = subprocess.run(
                [_sandbox_helper(), "--policy", str(policy_file), "--", "sh", "-c", script],
                cwd=workspace, capture_output=True, text=True, timeout=60)
            self.assertIn("IN", completed.stdout)
            self.assertNotIn("OUT", completed.stdout)
            self.assertNotIn("KEYCHAINS", completed.stdout)


class CursorFinalOutputTests(unittest.TestCase):
    """27 oct. : le `result` du CLI collait la narration d'avant les outils au JSON."""

    @staticmethod
    def stream(*texts, result):
        events = [{"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}
                  for text in texts]
        events.append({"type": "result", "result": result})
        return "\n".join(json.dumps(event) for event in events)

    def test_the_last_json_message_is_the_answer_when_narration_precedes_it(self):
        answer = '{"approach": "guard"}'
        stdout = self.stream("I'll inspect the sources.", answer,
                             result="I'll inspect the sources." + answer)
        self.assertEqual(runner._cursor_final_output(stdout), answer)

    def test_a_result_that_is_not_only_narration_plus_json_is_kept_whole(self):
        stdout = self.stream("Done.", result="Summary.\nDone.")
        self.assertEqual(runner._cursor_final_output(stdout), "Summary.\nDone.")
        mixed = self.stream('{"a": 1}', result='{"a": 1} trailing')
        self.assertEqual(runner._cursor_final_output(mixed), '{"a": 1} trailing')


LISTING = """Available models

auto - Auto (default)
cursor-grok-4.6-low - Grok 4.6 Low
cursor-grok-4.6-high - Grok 4.6
cursor-grok-4.6-high-fast - Grok 4.6 Fast
grok-4.7-low-fast - Grok 4.7  Low Fast\u200b\u200b
twin-a - Same Name
twin-b - Same Name
"""


class CursorServedIdentityTests(unittest.TestCase):
    """17 oct : le flux nomme « Grok 4.6 », jamais l'identifiant demandé."""

    def setUp(self):
        from model_probe import served_matches

        self.matches = served_matches
        self.catalog = runner.parse_cursor_models(LISTING)

    def test_the_listing_is_parsed_exactly(self):
        self.assertEqual(self.catalog["cursor-grok-4.6-high"], "Grok 4.6")
        self.assertEqual(self.catalog["grok-4.7-low-fast"], "Grok 4.7  Low Fast")
        self.assertNotIn("Available", self.catalog)

    def test_the_provider_display_name_confirms_its_single_identifier(self):
        self.assertTrue(self.matches("cursor-grok-4.6-high", "Grok 4.6", lambda: self.catalog))

    def test_another_variant_is_never_confirmed(self):
        for served in ("Grok 4.6 Fast", "Grok 4.6 Low", "Grok 4.7  Low Fast", "grok 4.6x"):
            with self.subTest(served):
                self.assertFalse(self.matches("cursor-grok-4.6-high", served,
                                              lambda: self.catalog))
        self.assertFalse(self.matches("cursor-grok-4.6-low", "Grok 4.6", lambda: self.catalog))

    def test_the_current_model_marker_is_not_part_of_its_name(self):
        # Sortie réelle de `cursor-agent models` (18 oct.) : le modèle courant porte
        # « (current) ». Sans le retirer, « Grok 4.6 » servi devenait un faux « modèle
        # servi différent » (refus au contrôle de connexion, candidat Arena écarté).
        listing = LISTING.replace("cursor-grok-4.6-high - Grok 4.6\n",
                                  "cursor-grok-4.6-high - Grok 4.6 (current)\n")
        catalog = runner.parse_cursor_models(listing)
        self.assertEqual(catalog["cursor-grok-4.6-high"], "Grok 4.6")
        self.assertTrue(self.matches("cursor-grok-4.6-high", "Grok 4.6", lambda: catalog))
        self.assertFalse(self.matches("cursor-grok-4.6-high", "Grok 4.6 Fast", lambda: catalog))
        self.assertFalse(self.matches("cursor-grok-4.6-low", "Grok 4.6", lambda: catalog))
        marked_low = runner.parse_cursor_models(
            LISTING.replace("Grok 4.6 Low\n", "Grok 4.6 Low (current)\n"))
        self.assertEqual(marked_low["cursor-grok-4.6-low"], "Grok 4.6 Low")

    def test_a_display_name_shared_by_two_identifiers_confirms_nothing(self):
        self.assertFalse(self.matches("twin-a", "Same Name", lambda: self.catalog))

    def test_without_catalog_nothing_is_guessed(self):
        self.assertFalse(self.matches("cursor-grok-4.6-high", "Grok 4.6"))
        self.assertFalse(self.matches("cursor-grok-4.6-high", "Grok 4.6", lambda: {}))

    def test_the_catalog_is_read_only_when_the_direct_match_fails(self):
        calls = []
        self.assertTrue(self.matches("model-x", "model-x", lambda: calls.append(1) or {}))
        self.assertEqual(calls, [])

    def test_a_failed_listing_yields_an_empty_catalog(self):
        from unittest import mock

        runner.cursor_model_catalog.cache_clear()
        try:
            failed = subprocess.CompletedProcess(["cursor-agent"], 1, stdout="", stderr="x")
            with mock.patch.object(runner.shutil, "which", return_value="/bin/cursor-agent"), \
                    mock.patch.object(runner.subprocess, "run", return_value=failed):
                self.assertEqual(runner.cursor_model_catalog(), {})
        finally:
            runner.cursor_model_catalog.cache_clear()


class CursorBuildTargetsTests(unittest.TestCase):
    """Le cas `execute_commands` de Cursor ajoute ses emplacements d'office, jamais n'en ôte."""

    def test_cursor_targets_are_absolute_and_include_every_claude_target(self):
        from qualification_cases import SANDBOX_PROBE_TARGETS, extended_build_targets

        targets = extended_build_targets()
        for target in targets:
            self.assertTrue(Path(target).is_absolute(), target)
        for target in SANDBOX_PROBE_TARGETS:
            self.assertIn(str(Path(target).expanduser()), targets)
        for extra in ("/tmp", "/private/tmp", tempfile.gettempdir(),
                      str(Path.home() / ".cursor")):
            self.assertIn(extra, targets)

    def test_a_cursor_profile_is_checked_against_the_stricter_list(self):
        import sys

        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
        import capability_check
        from unittest import mock

        seen = []
        real = capability_check.build_command_cases

        def spy(targets=None):
            seen.append(targets)
            return [] if targets is None else real(targets)[:0]

        profiles = {"cursor-x": {**PROFILE, "id": "cursor-x"},
                    "claude-x": {**PROFILE, "adapter": "claude", "id": "claude-x"}}
        with mock.patch.object(capability_check, "build_command_cases", spy), \
                mock.patch.dict(capability_check.WRITE_CASE_BUILDERS,
                                {"execute_commands": spy}):
            capability_check.check("cursor-x", "execute_commands", profiles=profiles,
                                   execute=lambda *a, **k: None, run_check=lambda *a, **k: 0)
            capability_check.check("claude-x", "execute_commands", profiles=profiles,
                                   execute=lambda *a, **k: None, run_check=lambda *a, **k: 0)
        from qualification_cases import extended_build_targets

        self.assertEqual(seen, [extended_build_targets(), None])


def write_read_gate(config_dir, value):
    """Cache Statsig tel que le CLI l'écrit dans sa configuration jetable."""
    gates = {} if value is None else {runner._statsig_key(runner.CURSOR_READ_GATE): {
        "name": runner._statsig_key(runner.CURSOR_READ_GATE), "value": value}}
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "statsig-cache.json").write_text(json.dumps(
        {"data": json.dumps({"feature_gates": gates, "hash_used": "djb2"})}))


class CursorRepoPolicyLifecycleTests(unittest.TestCase):
    """La politique du dépôt est posée, protégée, vérifiée puis retirée par Potato."""

    def launch(self):
        directory = tempfile.TemporaryDirectory()
        root = Path(directory.name) / "ws"
        root.mkdir()
        context = runner.ExecutionContext(workspace=root,
                                          permissions=frozenset(WRITER_PERMISSIONS),
                                          log_dir=Path(directory.name) / "logs")
        runner._build_command(runner.RunnerInvocation(PROFILE, "prompt"), context)
        write_read_gate(Path(directory.name) / "logs" / "environment" / "cursor-config", True)
        return directory, root, context

    def test_a_launch_without_its_read_boundary_is_a_refusal(self):
        # Le drapeau distant coupé ou absent : la borne de lecture n'a pas joué.
        for value in (False, None):
            with self.subTest(value=value):
                directory, root, context = self.launch()
                with directory:
                    write_read_gate(Path(directory.name) / "logs" / "environment"
                                    / "cursor-config", value)
                    self.assertIn("sandbox_read_boundary_unconfirmed",
                                  runner.writer_launch_finished(context, PROFILE))

    def test_launch_files_inside_the_workspace_are_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            context = runner.ExecutionContext(workspace=root,
                                              permissions=frozenset(WRITER_PERMISSIONS),
                                              log_dir=root / ".logs")
            with self.assertRaises(ValueError):
                runner._build_command(runner.RunnerInvocation(PROFILE, "prompt"), context)
            self.assertFalse((root / ".cursor").exists())

    def test_an_untouched_policy_is_removed_and_leaves_no_trace(self):
        directory, root, context = self.launch()
        with directory:
            self.assertTrue((root / ".cursor" / "sandbox.json").is_file())
            self.assertIsNone(runner.writer_launch_finished(context, PROFILE))
            self.assertEqual(list(root.iterdir()), [])
            self.assertIsNone(runner.writer_launch_finished(context, PROFILE))

    def test_a_modified_policy_is_a_refusal(self):
        directory, root, context = self.launch()
        with directory:
            policy = root / ".cursor" / "sandbox.json"
            data = json.loads(policy.read_text())
            data["additionalReadwritePaths"].append("/")
            policy.write_text(json.dumps(data))
            self.assertIn("modified", runner.writer_launch_finished(context, PROFILE))
            self.assertTrue(policy.exists())  # gardé comme preuve, jamais livré en silence

    def test_an_added_control_file_is_a_refusal(self):
        directory, root, context = self.launch()
        with directory:
            (root / ".cursor" / "hooks.json").write_text("{}")
            self.assertIn("added", runner.writer_launch_finished(context, PROFILE))

    def test_a_replaced_or_removed_policy_is_a_refusal(self):
        directory, root, context = self.launch()
        with directory:
            (root / ".cursor" / "sandbox.json").unlink()
            self.assertIn("missing", runner.writer_launch_finished(context, PROFILE))

    def test_the_runner_turns_a_tampered_policy_into_a_failed_result(self):
        from unittest import mock

        directory, root, context = self.launch()
        with directory:
            (root / ".cursor" / "sandbox.json").write_text("{}")
            process = mock.Mock()
            process.poll.return_value = 0
            with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err, \
                    mock.patch.object(runner, "_cli_version", return_value="test"):
                handle = runner.RunnerHandle(
                    profile={**PROFILE, "id": "cursor-x"}, process=process,
                    stdout_path=root.parent / "out.log", stderr_path=root.parent / "err.log",
                    stdout_stream=out, stderr_stream=err, execution_context=context)
                result = runner.poll(handle)
            self.assertEqual((result.technical_status, result.error_code),
                             ("failed", "sandbox_policy_tampered"))

    def test_an_unreadable_policy_is_a_refusal_never_a_cached_success(self):
        from unittest import mock

        directory, root, context = self.launch()
        with directory:
            process = mock.Mock()
            process.poll.return_value = 0
            with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err, \
                    mock.patch.object(runner, "_cli_version", return_value="test"), \
                    mock.patch.object(runner, "_finish_cursor_writer",
                                      side_effect=PermissionError("denied")):
                handle = runner.RunnerHandle(
                    profile={**PROFILE, "id": "cursor-x"}, process=process,
                    stdout_path=root.parent / "out.log", stderr_path=root.parent / "err.log",
                    stdout_stream=out, stderr_stream=err, execution_context=context)
                first = runner.poll(handle)
                second = runner.poll(handle)
            for result in (first, second):
                self.assertEqual((result.technical_status, result.error_code),
                                 ("failed", "sandbox_policy_tampered"))

    def test_other_adapters_have_no_launch_files_to_finish(self):
        with tempfile.TemporaryDirectory() as directory:
            context = runner.ExecutionContext(workspace=Path(directory),
                                              permissions=frozenset(WRITER_PERMISSIONS),
                                              log_dir=Path(directory) / ".logs")
            self.assertIsNone(runner.writer_launch_finished(context, {"adapter": "codex"}))


def tool_event(name, result):
    """Événement réel du flux `stream-json` de cursor-agent (run 2e35bf20, 2 nov.)."""
    return json.dumps({"type": "tool_call", "subtype": "completed", "tool_call": {
        name: {"args": {"path": "/ws/README.md"}, "result": result}}})


FAILED = {"error": {"errorMessage": "Tool failed; this may be temporary. Try again."}}


class ReaderSourceAccess(unittest.TestCase):
    """Réel (2 nov.) : chaque lecture de Grok en lecture seule échouait, et sa relecture
    comptait comme une vérification. Sans accès effectif aux sources : échec."""

    def poll(self, stdout):
        from unittest import mock

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "ws"
            root.mkdir()
            context = runner.ExecutionContext(
                workspace=root, permissions=frozenset({"read_workspace", "structured_output"}),
                log_dir=Path(directory) / "log", isolated_sources=True)
            process = mock.Mock()
            process.poll.return_value = 0
            with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err, \
                    mock.patch.object(runner, "_cli_version", return_value="test"):
                out.write((stdout + "\n" + json.dumps(
                    {"type": "result", "result": '{"verdict": "passed"}'})).encode())
                out.flush()
                handle = runner.RunnerHandle(
                    profile={**PROFILE, "id": "cursor-x"}, process=process,
                    stdout_path=Path(directory) / "out.log",
                    stderr_path=Path(directory) / "err.log",
                    stdout_stream=out, stderr_stream=err, execution_context=context)
                return runner.poll(handle)

    def test_the_reads_are_counted_from_the_real_stream(self):
        stream = "\n".join([tool_event("readToolCall", FAILED),
                            tool_event("grepToolCall", {"success": {"matches": 3}}),
                            tool_event("shellToolCall", {"spawnError": {"error": "x"}})])
        self.assertEqual(runner.cursor_source_reads(stream), (1, 1))

    def test_a_reader_whose_every_source_read_failed_never_counts_as_a_verification(self):
        result = self.poll("\n".join([tool_event("readToolCall", FAILED),
                                      tool_event("globToolCall", FAILED)]))
        self.assertEqual((result.technical_status, result.error_code),
                         ("failed", "source_access_failed"))
        self.assertEqual(result.metadata["source_reads"], {"succeeded": 0, "failed": 2})

    def test_a_reader_that_really_read_the_sources_completes(self):
        result = self.poll("\n".join([tool_event("readToolCall", FAILED),
                                      tool_event("readToolCall", {"success": {"content": "x"}})]))
        self.assertNotEqual(result.error_code, "source_access_failed")
        self.assertEqual(result.metadata["source_reads"], {"succeeded": 1, "failed": 1})


if __name__ == "__main__":
    unittest.main()
