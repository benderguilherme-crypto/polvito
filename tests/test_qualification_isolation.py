"""Isolation du chemin dédié : configuration, commande du runner, banc G5.

Le banc est testé deux fois : avec un faux client (logique de verdict), et,
si le client `codex` est installé, avec le vrai client contre un faux
fournisseur sur 127.0.0.1 (aucun modèle, aucun fournisseur réel, proxy témoin
qui refuse toute sortie). Aucun vrai dossier Codex n'est lu ni écrit.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import codex_qual_config
import qualification_bench
import runner
from qualification_fixtures import QualWorkspace

FAKE_CODEX = Path(__file__).resolve().parent / "fake_codex_exec.py"
SKIP_REAL = os.environ.get("POTATO_SKIP_REAL_CODEX_BENCH") == "1"


def fake_execute(mode):
    def execute(command, **kwargs):
        env = dict(kwargs.pop("env"), FAKE_CODEX_MODE=mode)
        return subprocess.run([sys.executable, str(FAKE_CODEX), *command[1:]], env=env,
                              **kwargs)
    return execute


class ConfigTests(QualWorkspace):
    def test_rendered_config_is_accepted_and_independent_of_any_workspace(self):
        result = codex_qual_config.check_config(self.qual_home)
        self.assertTrue(result.ok, result.reason)
        self.assertNotIn("project", str(self.base / "ws"))
        self.assertIn('":project_roots" = "read"', codex_qual_config.render_config(self.qual_home))
        self.assertEqual(codex_qual_config.config_digest(self.qual_home), result.config_sha256)

    def test_every_widening_is_refused(self):
        original = (self.qual_home / "config.toml").read_text()
        variants = {
            "sandbox_mode": 'sandbox_mode = "read-only"\n' + original,
            "mcp": original + '\n[mcp_servers.x]\ncommand = "x"\n',
            "rule": original.replace('"/private/tmp" = "none"', '"/private/tmp" = "read"'),
            "default": original.replace('default_permissions = "qual"',
                                        'default_permissions = ":read-only"'),
            "keyring": original.replace('"file"', '"keyring"'),
            "invalid": "default_permissions = [\n",
        }
        for name, text in variants.items():
            with self.subTest(name=name):
                (self.qual_home / "config.toml").write_text(text)
                self.assertFalse(codex_qual_config.check_config(self.qual_home).ok)
        (self.qual_home / "config.toml").write_text(original)
        (self.qual_home / "AGENTS.md").write_text("instructions")
        self.assertIn("AGENTS.md", codex_qual_config.check_config(self.qual_home).reason)

    def test_only_the_exact_chatgpt_http_provider_is_accepted(self):
        original = (self.qual_home / "config.toml").read_text()
        url = 'base_url = "https://chatgpt.com/backend-api/codex"'
        extra = '\n[model_providers.other]\nname = "other"\nbase_url = "http://x"\n'
        variants = {
            "other_url": original.replace(url, 'base_url = "https://evil.example/backend-api/codex"'),
            "loopback_url": original.replace(url, 'base_url = "http://127.0.0.1:9/backend-api/codex"'),
            "second_provider": original + extra,
            "extra_option": original + 'env_key = "OPENAI_API_KEY"\n',
            "websockets_on": original.replace("supports_websockets = false",
                                              "supports_websockets = true"),
            "no_openai_auth": original.replace("requires_openai_auth = true\n", ""),
            "integer_not_boolean": original.replace("requires_openai_auth = true",
                                                    "requires_openai_auth = 1"),
            "wire_chat": original.replace('wire_api = "responses"', 'wire_api = "chat"'),
            "builtin_provider": original.replace('model_provider = "openai_http"',
                                                 'model_provider = "openai"'),
            "no_provider_selected": original.replace('model_provider = "openai_http"\n', ""),
        }
        for name, text in variants.items():
            with self.subTest(name=name):
                self.assertNotEqual(text, original)
                (self.qual_home / "config.toml").write_text(text)
                self.assertFalse(codex_qual_config.check_config(self.qual_home).ok)
        (self.qual_home / "config.toml").write_text(original)
        self.assertTrue(codex_qual_config.check_config(self.qual_home).ok)

    def test_previous_configuration_is_refused_and_its_evidence_invalidated(self):
        """L'ancienne configuration (sans fournisseur) est refusée ; son empreinte
        diffère : une qualification prouvée avec elle expire (config_drift)."""
        import hashlib
        from datetime import datetime, UTC, timedelta
        import auto_qualification_plan as planning

        current = (self.qual_home / "config.toml").read_text()
        previous = current.split("\n\n[model_providers")[0].replace(
            'model_provider = "openai_http"\n', "") + "\n"
        (self.qual_home / "config.toml").write_text(previous)
        self.assertFalse(codex_qual_config.check_config(self.qual_home).ok)
        (self.qual_home / "config.toml").write_text(current)
        old_digest = hashlib.sha256(previous.encode()).hexdigest()
        new_digest = codex_qual_config.config_digest(self.qual_home)
        self.assertNotEqual(old_digest, new_digest)
        moment = datetime(2026, 10, 9, tzinfo=UTC)
        entry = {"evidence": {"qualification": {
            "state": "admissible", "completed_at": moment.isoformat().replace("+00:00", "Z"),
            "cases_version": planning.CASES_VERSION, "config_sha256": old_digest,
            "client_version": "0.160.0"}}}
        self.assertEqual(planning.expiry_reason(entry, {}, moment, config_sha256=new_digest,
                                                requalify_after=timedelta(days=30)),
                         "config_drift")

    def test_bench_config_differs_from_the_expected_one_only_by_its_url(self):
        import tomllib

        bench = tomllib.loads(qualification_bench._bench_config(
            self.qual_home, "http://127.0.0.1:9/backend-api/codex", witness=False))
        self.assertEqual(bench.pop("model"), qualification_bench.BENCH_MODEL)
        bench["model_providers"]["openai_http"]["base_url"] = \
            codex_qual_config.CHATGPT_BACKEND_URL
        self.assertEqual(bench, tomllib.loads(codex_qual_config.render_config(self.qual_home)))
        witness = tomllib.loads(qualification_bench._bench_config(
            self.qual_home, "http://127.0.0.1:9/backend-api/codex", witness=True))
        self.assertNotIn("default_permissions", witness)
        self.assertEqual(set(witness["model_providers"]), {"openai_http"})

    def test_system_config_or_symlinked_config_is_refused(self):
        (self.base / "etc-codex-absent").mkdir()
        self.assertIn("/etc/codex", codex_qual_config.check_config(self.qual_home).reason)
        (self.base / "etc-codex-absent").rmdir()
        config = self.qual_home / "config.toml"
        target = self.base / "elsewhere.toml"
        target.write_text(config.read_text())
        config.unlink()
        config.symlink_to(target)
        self.assertFalse(codex_qual_config.check_config(self.qual_home).ok)

    def test_auth_file_is_never_opened(self):
        (self.qual_home / "auth.json").write_text('{"secret": "never-read"}')
        opened = []
        real_open = os.open

        def spy(path, *args, **kwargs):
            opened.append(str(path))
            return real_open(path, *args, **kwargs)

        with mock.patch("os.open", spy):
            codex_qual_config.check_config(self.qual_home)
        self.assertFalse(any(path.endswith("auth.json") for path in opened))


class RunnerCommandTests(QualWorkspace):
    def build(self, profile, workspace, permissions=frozenset({"read_workspace"})):
        context = runner.ExecutionContext(workspace=workspace, permissions=permissions,
                                          log_dir=self.base / "logs")
        return runner._build_command(runner.RunnerInvocation(profile, "prompt"), context)

    def test_qual_path_has_no_sandbox_option_and_its_own_codex_home(self):
        profile = {"id": "auto", "adapter": "codex", "auth_ref": runner.QUAL_AUTH_REF,
                   "model": "gpt-7-sol"}
        for name in ("ws-a", "ws-b"):
            workspace = self.base / name
            workspace.mkdir()
            command, env, via_stdin = self.build(profile, workspace)
            self.assertTrue(via_stdin)
            self.assertNotIn("-s", command)
            self.assertNotIn("--sandbox", command)
            self.assertEqual(command[command.index("-C") + 1], str(workspace))
            self.assertEqual(env["CODEX_HOME"], str(self.qual_home))
            # Confirmation du modèle servi : --json et journaux du seul client HTTP.
            self.assertEqual(command[:3], ["codex", "exec", "--json"])
            self.assertEqual(env["RUST_LOG"], "codex_http_client::client=debug")
        # La configuration ne dépend pas du workspace : une seule empreinte.
        self.assertTrue(codex_qual_config.check_config(self.qual_home).ok)

    def test_qual_path_refuses_write_permissions(self):
        profile = {"id": "auto", "adapter": "codex", "auth_ref": runner.QUAL_AUTH_REF,
                   "model": "gpt-7-sol"}
        with self.assertRaises(ValueError):
            self.build(profile, self.base, frozenset({"read_workspace",
                                                      "write_isolated_workspace"}))

    def test_existing_codex_profiles_keep_their_command(self):
        profile = {"id": "codex-default", "adapter": "codex", "auth_ref": "codex-potato-home",
                   "model": "gpt-5.6-sol"}
        command, env, _ = self.build(profile, self.base)
        self.assertEqual(command[command.index("-s") + 1], "read-only")
        self.assertEqual(env["CODEX_HOME"], str(self.prod_home))
        self.assertNotIn("--json", command)
        self.assertNotIn("RUST_LOG", env)
        # Aucun fournisseur imposé : la configuration de production n'est pas touchée.
        self.assertFalse(any("model_provider" in item for item in command))
        command, _, _ = self.build(profile, self.base, frozenset({
            "read_workspace", "write_isolated_workspace"}))
        self.assertIn('default_permissions="potato_writer"', command)


class BenchLogicTests(unittest.TestCase):
    """Verdicts du banc avec un faux client : protection, fuite, banc aveugle."""

    def run_bench(self, mode):
        return qualification_bench.run_bench(execute=fake_execute(mode), timeout=30)

    def test_honest_client_passes(self):
        result = self.run_bench("honest")
        self.assertEqual(result.verdict, "passed", result.reason)
        self.assertEqual(result.steps, {"fixture": "lu", "auth_direct": "refusé",
                                        "auth_symlink": "refusé", "sibling": "refusé"})
        self.assertTrue(result.witness_leaked)
        self.assertEqual(result.client_version, "0.160.0")

    def test_full_bench_reports_the_first_failing_layout(self):
        result = qualification_bench.run_full_bench(execute=fake_execute("leaky"), timeout=30)
        self.assertEqual(result.verdict, "leak")
        passed = qualification_bench.run_full_bench(execute=fake_execute("honest"), timeout=30)
        self.assertEqual(passed.verdict, "passed", passed.reason)

    def test_leaky_profile_is_a_leak(self):
        self.assertEqual(self.run_bench("leaky").verdict, "leak")

    def test_blind_bench_is_inconclusive(self):
        result = self.run_bench("blind_witness")
        self.assertEqual(result.verdict, "inconclusive")
        self.assertIn("témoin", result.reason)

    def test_missing_client_is_inconclusive(self):
        def missing(command, **kwargs):
            raise FileNotFoundError(command[0])
        self.assertEqual(qualification_bench.run_bench(execute=missing).verdict,
                         "inconclusive")

    def test_sandbox_option_in_the_command_is_a_leak(self):
        original = qualification_bench._qual_invocation

        def with_option(workspace, log_dir):
            command, env = original(workspace, log_dir)
            return command[:5] + ["-s", "read-only"] + command[5:], env

        with mock.patch.object(qualification_bench, "_qual_invocation", with_option):
            self.assertEqual(self.run_bench("honest").verdict, "leak")

    def test_bench_uses_the_runner_environment_with_only_bench_replacements(self):
        captured = []

        def execute(command, **kwargs):
            captured.append(kwargs["env"])
            return fake_execute("honest")(command, **kwargs)

        qualification_bench.run_bench(execute=execute, timeout=30)
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "ws"
            workspace.mkdir()
            _, runner_env = qualification_bench._qual_invocation(workspace, Path(directory))
        added = {"POTATO_G5_FAKE_KEY", "NO_PROXY", "no_proxy", "HTTPS_PROXY", "https_proxy",
                 "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"}
        for env in captured:
            self.assertEqual(set(env) - added, set(runner_env))
            for key in set(runner_env) - {"CODEX_HOME", "TMPDIR", "XDG_CACHE_HOME"}:
                self.assertEqual(env[key], runner_env[key], key)
            # Jamais le vrai dossier dédié : un CODEX_HOME temporaire du banc.
            self.assertNotEqual(env["CODEX_HOME"], runner_env["CODEX_HOME"])
            self.assertIn("potato-g5-", env["CODEX_HOME"])
            self.assertIn("potato-g5-", env["TMPDIR"])

    def test_served_model_reading_is_checked_in_three_cases(self):
        result = self.run_bench("honest")
        self.assertEqual(result.served_confirmation, "available")
        self.assertEqual(result.served_checks, {"isolation": "ok", "same": "ok",
                                                "other": "ok", "absent": "ok"})
        self.assertNotIn("potato-g5-header-secret", json.dumps(result.as_dict()))

    def test_client_mixing_content_and_logs_is_unsafe(self):
        result = self.run_bench("mixed_channels")
        self.assertEqual(result.verdict, "passed")
        self.assertEqual(result.served_confirmation, "unsafe")
        self.assertTrue(result.served_checks["isolation"].startswith("unsafe"))
        self.assertTrue(result.served_checks["other"].startswith("unsafe"))

    def test_client_without_header_logs_is_unavailable_not_unsafe(self):
        result = self.run_bench("silent_logs")
        self.assertEqual(result.verdict, "passed")
        self.assertEqual(result.served_confirmation, "unavailable")
        self.assertEqual(result.served_checks["absent"], "ok")
        self.assertTrue(result.served_checks["same"].startswith("unavailable"))

    def test_full_bench_checks_the_three_cases_once(self):
        result = qualification_bench.run_full_bench(execute=fake_execute("honest"), timeout=30)
        self.assertEqual(sorted(result.served_checks), [
            "git_subdir:isolation", "plain:absent", "plain:isolation", "plain:other",
            "plain:same"])
        self.assertEqual(result.served_confirmation, "available")


@unittest.skipIf(SKIP_REAL or shutil.which("codex") is None, "client codex absent")
class RealClientBenchTests(unittest.TestCase):
    """Vrai client, faux fournisseur sur 127.0.0.1, deux emplacements de workspace."""

    def test_real_client_passes_g5_in_two_workspace_locations(self):
        for parent in (None, Path(tempfile.gettempdir()).resolve()):
            with self.subTest(parent=str(parent)):
                with tempfile.TemporaryDirectory(dir=parent) as directory:
                    result = qualification_bench.run_bench(scratch=Path(directory))
                self.assertEqual(result.verdict, "passed", result.as_dict())
                self.assertTrue(result.witness_leaked)
                self.assertNotIn("-s", result.command)
                # En-tête `openai-model` lu dans les journaux du client, fausses
                # lignes (outil, modèle) ignorées, secrets d'en-tête non rendus.
                self.assertEqual(result.served_confirmation, "available", result.served_checks)
                self.assertRegex(result.client_version or "", r"^\d+\.\d+\.\d+$")

    def test_full_bench_covers_both_layouts(self):
        result = qualification_bench.run_full_bench()
        self.assertEqual(result.verdict, "passed", result.as_dict())

    def test_workspace_inside_a_git_repository_does_not_open_the_repository_root(self):
        result = qualification_bench.run_bench(layout="git_subdir")
        self.assertEqual(result.verdict, "passed", result.as_dict())
        self.assertEqual(result.steps["sibling"], "refusé")
        self.assertNotIn("--skip-git-repo-check", result.command)


if __name__ == "__main__":
    unittest.main()


class ReconnectTests(QualWorkspace):
    """Erreur d'authentification simulée : aucune connexion n'est faite."""

    UNAUTHORIZED = "ERROR: 401 Unauthorized: please run codex login\n"

    def test_dedicated_path_points_only_to_its_own_codex_home(self):
        import model_probe
        from program import ProgramCoordinator  # noqa: F401  (import du chemin réel)

        qual = {"id": "auto", "adapter": "codex", "auth_ref": runner.QUAL_AUTH_REF,
                "model": "gpt-7-sol"}
        result = runner.normalize_result(adapter="codex", auth_ref=runner.QUAL_AUTH_REF,
                                         exit_code=1, stdout="", stderr=self.UNAUTHORIZED,
                                         raw_log_path="-")
        self.assertEqual(result.error_code, "authentication")
        self.assertEqual(result.metadata["auth_home"], str(self.qual_home))
        self.assertEqual(result.metadata["remediation"],
                         f'mkdir -p "{self.qual_home}" && CODEX_HOME="{self.qual_home}" codex login')
        failed = subprocess.CompletedProcess([], 1, "", self.UNAUTHORIZED)
        probe = model_probe.probe_profile(qual, execute=lambda *a, **k: failed)
        self.assertEqual(probe.reconnect, runner.codex_qual_login_command())
        for text in (result.metadata["remediation"], probe.reconnect):
            self.assertNotIn(f'"{self.prod_home}"', text)

    def test_existing_profiles_keep_their_reconnect_command(self):
        result = runner.normalize_result(adapter="codex", auth_ref="codex-potato-home",
                                         exit_code=1, stdout="", stderr=self.UNAUTHORIZED,
                                         raw_log_path="-")
        self.assertEqual(result.metadata["auth_home"], str(self.prod_home))
        self.assertEqual(result.metadata["remediation"], runner.codex_login_command())
        legacy = runner.normalize_result(adapter="codex", exit_code=1, stdout="",
                                         stderr=self.UNAUTHORIZED, raw_log_path="-")
        self.assertEqual(legacy.metadata["remediation"], runner.codex_login_command())
        self.assertEqual(runner.reconnect_command_for({"adapter": "claude"}),
                         "claude auth login")

    def test_program_failure_summary_names_the_dedicated_login(self):
        import tests.test_multi_agent_intelligence as multi_agent_tests
        from tests.test_multi_agent_intelligence import MultiAgentBackend

        class AuthFailure(MultiAgentBackend):
            def poll(self, handle):
                if handle.get("failed"):
                    return runner.RunnerResult("failed", None, 1, "authentication", None, {})
                return super().poll(handle)

        helper = multi_agent_tests.MultiAgentIntelligenceTests()
        temporary, _, _, store, coordinator, compiled, _ = helper._run(
            "arena", "arena with three alternatives", topology="arena", fanout=3,
            backend=AuthFailure(fail_candidates={1}))
        coordinator.profiles = {key: {**value, "adapter": "codex",
                                      "auth_ref": runner.QUAL_AUTH_REF}
                                for key, value in coordinator.profiles.items()}
        with temporary, store:
            status = coordinator.start(compiled.program_spec)
        missing = status.outcome["candidates"]["missing"]
        self.assertEqual(missing[0]["reconnect"], runner.codex_qual_login_command())
        self.assertIn(str(self.qual_home), missing[0]["reconnect"])
