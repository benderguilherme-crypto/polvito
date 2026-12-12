"""Le contrôle de connexion d'un lecteur passe par le lancement isolé des runs.

Diagnostic du 9 déc. 2026 : le contrôle appelait `_build_command` seul, hors
confinement et avec la session de l'opérateur, alors que tout lecteur d'un run
part isolé (`routing`, `planner`, narrateur : `isolated_sources=True`). Il pouvait
réussir quand le run échouait, et l'inverse. Aucun modèle ni trousseau réel ici.
"""

from __future__ import annotations

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import itertools
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import model_probe
import runner
from policy import ALL_CAPABILITIES
from tests.probe_fixtures import CLAUDE_WITNESS, CURSOR_WITNESS, fake_isolation

READERS = ("claude-default", "codex-default", "grok-default")


def shipped(profile_id):
    return {**runner.CONFIG["profiles"][profile_id], "id": profile_id}


def recording_execute(seen, *, stdout="", stderr="", code=0, effect=None):
    def execute(command, **options):
        seen.update(command=list(command), **options)
        if effect is not None:
            effect(command, options)
        return subprocess.CompletedProcess(command, code, stdout, stderr)
    return execute


def no_secret(test, result):
    text = repr(result.as_dict())
    test.assertNotIn(CLAUDE_WITNESS, text)
    test.assertNotIn(CURSOR_WITNESS, text)


class LaunchClassificationTests(unittest.TestCase):
    """Lecteur, rédacteur ou refus : une seule règle, pour tous les ensembles possibles."""

    def test_every_capability_combination_is_classified_or_refused(self):
        capabilities = sorted(ALL_CAPABILITIES)
        for size in range(len(capabilities) + 1):
            for combination in itertools.combinations(capabilities, size):
                permissions = frozenset(combination)
                with self.subTest(permissions=sorted(permissions)):
                    if "write_isolated_workspace" in permissions:
                        self.assertEqual(runner.launch_kind(permissions), "writer")
                    elif ("read_workspace" in permissions
                          and permissions <= runner.ISOLATED_READ_PERMISSIONS):
                        self.assertEqual(runner.launch_kind(permissions), "reader")
                    else:
                        with self.assertRaises(ValueError):
                            runner.launch_kind(permissions)

    def test_the_sets_in_use_are_classified_as_expected(self):
        self.assertEqual(runner.launch_kind(model_probe.READ_PERMISSIONS), "reader")
        self.assertEqual(runner.launch_kind(model_probe.WRITE_PERMISSIONS), "writer")
        self.assertEqual(runner.launch_kind({"read_workspace", "structured_output"}), "reader")
        self.assertEqual(runner.launch_kind({"read_workspace", "review", "judge"}), "reader")
        self.assertEqual(runner.launch_kind({"read_workspace", "write_isolated_workspace"}),
                         "writer")

    def test_an_unclassified_set_is_refused_before_any_launch(self):
        seen = {}
        with fake_isolation() as keychain:
            result = model_probe.probe_profile(
                shipped("grok-default"), execute=recording_execute(seen),
                permissions=frozenset({"read_workspace", "execute_commands"}))
        self.assertFalse(result.ok)
        self.assertEqual(result.error_kind, "configuration")
        self.assertEqual(seen, {})
        keychain.assert_not_called()


class ReaderProbeUsesTheRunLaunchTests(unittest.TestCase):
    def _probe(self, profile_id, **execute_options):
        seen, prepared = {}, []
        real = runner.prepare_launch_command

        def spy(invocation, context):
            output = real(invocation, context)
            prepared.append((context, output))
            return output

        with fake_isolation(), mock.patch.object(runner, "prepare_launch_command", side_effect=spy):
            result = model_probe.probe_profile(
                shipped(profile_id), execute=recording_execute(seen, **execute_options))
        return result, seen, prepared

    def test_each_reader_probe_runs_the_command_prepared_for_an_isolated_run(self):
        for profile_id in READERS:
            with self.subTest(profile=profile_id):
                result, seen, prepared = self._probe(profile_id)
                self.assertEqual(len(prepared), 1)
                context, (command, env, _) = prepared[0]
                self.assertTrue(context.isolated_sources)
                self.assertEqual(context.permissions, model_probe.READ_PERMISSIONS)
                self.assertEqual(seen["command"], command)
                no_secret(self, result)

    def test_claude_and_grok_readers_start_under_seatbelt(self):
        for profile_id in ("claude-default", "grok-default"):
            with self.subTest(profile=profile_id):
                _, seen, _ = self._probe(profile_id)
                self.assertEqual(seen["command"][0], "/usr/bin/sandbox-exec")
                self.assertIn("(deny file-read*)", seen["command"][2])

    def test_the_codex_reader_gets_the_precise_source_permissions_not_read_only(self):
        _, seen, _ = self._probe("codex-default")
        command = seen["command"]
        self.assertNotIn("-s", command)
        self.assertIn('default_permissions="potato_sources"', command)
        self.assertIn("mcp_servers={}", command)

    def test_claude_reader_receives_its_session_through_a_descriptor(self):
        _, seen, _ = self._probe("claude-default")
        self.assertIn("CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR", seen["env"])
        self.assertEqual(len(seen["pass_fds"]), 1)
        self.assertNotIn(CLAUDE_WITNESS, repr(seen["env"]))
        self.assertIn("--strict-mcp-config", seen["command"])

    def test_grok_reader_gets_the_disposable_home_and_the_file_store(self):
        _, seen, _ = self._probe("grok-default")
        env = seen["env"]
        self.assertTrue(env["HOME"].startswith("/private/tmp/potato-cursor-"))
        self.assertEqual(env["AGENT_CLI_CREDENTIAL_STORE"], "file")
        self.assertEqual(env["CURSOR_AUTH_TOKEN"], CURSOR_WITNESS)
        self.assertEqual(len(seen["pass_fds"]), 1)

    def test_the_run_itself_prepares_its_command_through_the_same_function(self):
        from admission import AdmittedRunner

        calls = []
        command = [sys.executable, "-c", "print('local check passed')"]

        def prepared(invocation, context):
            calls.append(context)
            return command, {"PATH": os.environ.get("PATH", ""), "USER": "local-test"}, False

        profile = {"id": "local-test", "adapter": "claude", "model": "local-test",
                   "family": "test", "auth_ref": "test", "options": {},
                   "capabilities": {"read_workspace": "validated"}}
        with tempfile.TemporaryDirectory() as directory, fake_isolation(), \
                mock.patch.object(runner, "prepare_launch_command", side_effect=prepared), \
                mock.patch.object(runner, "_cli_version", return_value="local-test"):
            root = Path(directory)
            context = runner.ExecutionContext(root, frozenset({"read_workspace"}),
                                              root / "logs", isolated_sources=True)
            admitted = AdmittedRunner(root)
            handle = admitted.start(runner.RunnerInvocation(profile, "unused"), context)
            handle.process.wait(timeout=10)
            result = admitted.poll(handle)
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0].isolated_sources)
        self.assertEqual(result.final_output, "local check passed")


class WriterProbeUnchangedTests(unittest.TestCase):
    def test_writer_probes_run_the_plain_writer_command_without_isolated_session(self):
        for profile_id in READERS:
            with self.subTest(profile=profile_id):
                seen, built = {}, []
                real = runner._build_command

                def spy(invocation, context):
                    output = real(invocation, context)
                    built.append((context, output))
                    return output

                with fake_isolation() as keychain, \
                        mock.patch.object(runner, "_build_command", side_effect=spy), \
                        mock.patch.object(runner, "writer_launch_finished", return_value=None):
                    model_probe.probe_profile(shipped(profile_id),
                                              execute=recording_execute(seen),
                                              permissions=model_probe.WRITE_PERMISSIONS)
                context, (command, env, _) = built[0]
                self.assertFalse(context.isolated_sources)
                self.assertEqual(seen["command"], command)
                self.assertEqual(seen["env"], env)
                self.assertNotIn("pass_fds", seen)
                self.assertNotIn("CURSOR_AUTH_TOKEN", seen["env"])
                keychain.assert_not_called()


class ProbeErrorKindTests(unittest.TestCase):
    def _refused(self, profile_id, **isolation):
        seen = {}
        with fake_isolation(**isolation):
            result = model_probe.probe_profile(shipped(profile_id),
                                               execute=recording_execute(seen))
        self.assertFalse(result.ok)
        self.assertEqual(seen, {}, "rien ne doit être lancé")
        no_secret(self, result)
        return result

    def test_a_missing_claude_session_is_an_authentication_error(self):
        result = self._refused("claude-default", claude=False)
        self.assertEqual(result.error_kind, "authentication")
        self.assertEqual(result.reconnect, "claude auth login")

    def test_a_missing_cursor_session_is_an_authentication_error(self):
        result = self._refused("grok-default", cursor=False)
        self.assertEqual(result.error_kind, "authentication")
        self.assertEqual(result.reconnect, "cursor-agent login")

    def test_missing_seatbelt_is_a_confinement_error_and_nothing_runs_unconfined(self):
        import agent_confinement

        for profile_id in ("claude-default", "grok-default"):
            with self.subTest(profile=profile_id), \
                    mock.patch.object(agent_confinement, "SANDBOX_EXEC",
                                      Path("/nonexistent/sandbox-exec")):
                result = self._refused(profile_id)
                self.assertEqual(result.error_kind, "confinement")
                self.assertIsNone(result.reconnect)

    def test_a_codex_mcp_override_is_a_confinement_error(self):
        seen = {}
        with fake_isolation():
            (runner.potato_codex_home() / "config.toml").write_text(
                '[mcp_servers.extra]\ncommand = "x"\n', encoding="utf-8")
            result = model_probe.probe_profile(shipped("codex-default"),
                                               execute=recording_execute(seen))
        self.assertFalse(result.ok)
        self.assertEqual(result.error_kind, "confinement")
        self.assertEqual(seen, {})

    def test_an_unknown_adapter_is_a_configuration_error(self):
        seen = {}
        profile = {**shipped("grok-default"), "adapter": "unknown-tool"}
        with fake_isolation():
            result = model_probe.probe_profile(profile, execute=recording_execute(seen))
        self.assertEqual(result.error_kind, "configuration")
        self.assertEqual(seen, {})

    def test_a_cli_authentication_failure_keeps_its_kind(self):
        seen = {}
        with fake_isolation():
            result = model_probe.probe_profile(
                shipped("grok-default"),
                execute=recording_execute(seen, stderr="Error: Authentication required.",
                                          code=1))
        self.assertFalse(result.ok)
        self.assertEqual(result.error_kind, "authentication")
        self.assertEqual(result.reconnect, "cursor-agent login")


class ProbeCleanupTests(unittest.TestCase):
    """Session, verrou et lien retirés sur tous les chemins de sortie."""

    def _grok(self, effect):
        seen = {}
        finished = []
        from claude_session import finish_cursor_reader

        def spy(temp_dir):
            finished.append(temp_dir)
            return finish_cursor_reader(temp_dir)

        def write_session(command, options):
            home = Path(options["env"]["HOME"])
            (home / ".cursor" / "auth.json").write_text("{}", encoding="utf-8")
            seen["link"] = str(home)
            seen["fds"] = tuple(options["pass_fds"])
            effect()

        with fake_isolation(), mock.patch("claude_session.finish_cursor_reader",
                                          side_effect=spy):
            try:
                result = model_probe.probe_profile(
                    shipped("grok-default"),
                    execute=recording_execute(seen, effect=write_session))
            except RuntimeError as error:
                result = error
        self.assertEqual(len(finished), 1, "la session du lecteur doit être retirée")
        self.assertFalse(os.path.lexists(seen["link"]))
        for descriptor in seen["fds"]:
            with self.assertRaises(OSError):
                os.fstat(descriptor)
        return result

    def test_after_an_answer(self):
        result = self._grok(lambda: None)
        self.assertIsInstance(result, model_probe.ProbeResult)

    def test_after_a_timeout(self):
        def timeout():
            raise subprocess.TimeoutExpired("cursor-agent", 1)
        result = self._grok(timeout)
        self.assertFalse(result.ok)
        self.assertIn("aucune réponse", result.detail)

    def test_after_an_unexpected_exception(self):
        def crash():
            raise RuntimeError("panne du lancement")
        result = self._grok(crash)
        self.assertIsInstance(result, RuntimeError)

    def test_claude_descriptor_is_closed_after_a_timeout(self):
        seen = {}

        def timeout(command, options):
            raise subprocess.TimeoutExpired("claude", 1)

        with fake_isolation():
            result = model_probe.probe_profile(
                shipped("claude-default"), execute=recording_execute(seen, effect=timeout))
        self.assertFalse(result.ok)
        for descriptor in seen["pass_fds"]:
            with self.assertRaises(OSError):
                os.fstat(descriptor)

    def test_a_writer_timeout_also_finishes_its_launch(self):
        calls = []

        def timeout(command, options):
            raise subprocess.TimeoutExpired("cursor-agent", 1)

        with fake_isolation(), mock.patch.object(
                runner, "writer_launch_finished",
                side_effect=lambda context, profile: calls.append(profile["id"])):
            result = model_probe.probe_profile(
                shipped("grok-default"), execute=recording_execute({}, effect=timeout),
                permissions=model_probe.WRITE_PERMISSIONS)
        self.assertFalse(result.ok)
        self.assertEqual(calls, ["grok-default"])


GRANDCHILD = (
    "import subprocess, sys, time\n"
    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],\n"
    "                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
    "open(sys.argv[1], 'w').write(str(child.pid))\n"
    "print('ok', flush=True)\n"
    "if sys.argv[2] == 'wait':\n"
    "    time.sleep(60)\n"
)


def _gone(pid, seconds=10.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


class ProbeProcessGroupTests(unittest.TestCase):
    """Aucun descendant d'un client ne survit au contrôle (local, sans modèle)."""

    def _run(self, mode, timeout):
        with tempfile.TemporaryDirectory() as directory:
            record = Path(directory) / "pid"
            started = []
            try:
                completed = model_probe.run_probe_process(
                    [sys.executable, "-c", GRANDCHILD, str(record), mode],
                    capture_output=True, text=True, timeout=timeout, check=False,
                    stdin=subprocess.DEVNULL, on_start=started.append)
            except subprocess.TimeoutExpired:
                completed = None
            deadline = time.monotonic() + 5
            while not record.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            return completed, int(record.read_text()), started

    def test_descendants_are_stopped_after_a_normal_exit(self):
        completed, grandchild, started = self._run("exit", 30)
        self.assertEqual(completed.stdout.strip(), "ok")
        self.assertEqual(len(started), 1)
        self.assertTrue(_gone(grandchild))

    def test_descendants_are_stopped_after_a_timeout(self):
        completed, grandchild, _ = self._run("wait", 3)
        self.assertIsNone(completed)
        self.assertTrue(_gone(grandchild))

    def test_governed_probes_declare_the_real_process_to_the_governor(self):
        import autonomous_checks

        governor = mock.MagicMock()
        governor.can_fund.return_value = True
        governor.reserve.return_value = mock.Mock(id="reservation-1")
        outcome = {}

        def probe(profile, *, execute, **options):
            completed = execute([sys.executable, "-c",
                                 "import os; print(os.getsid(0) == os.getpid())"],
                                env={"PATH": os.environ.get("PATH", "")},
                                capture_output=True, text=True, timeout=30, check=False,
                                stdin=subprocess.DEVNULL)
            outcome["own_session"] = completed.stdout.strip()
            return "result"

        with mock.patch("governor.ResourceGovernor", return_value=governor), \
                mock.patch.object(autonomous_checks, "_candidate", return_value=object()):
            results = autonomous_checks.governed_probes(
                Path("/unused"), "root:connections", ["grok-default"],
                {"grok-default": shipped("grok-default")}, writers=[], probe=probe)
        self.assertEqual(results, ["result"])
        self.assertEqual(outcome["own_session"], "True")
        pids = [call.args[1] for call in governor.process_started.call_args_list]
        self.assertEqual(len(pids), 2)  # le processus réel, puis l'appel compté
        self.assertNotEqual(pids[0], os.getpid())
        governor.settle.assert_called_once_with("reservation-1")


if __name__ == "__main__":
    unittest.main()
