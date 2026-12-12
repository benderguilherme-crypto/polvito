"""Vérification du verrou d’essai sans lancer de fournisseur."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import runner
from chat_connections import load_live_profiles
from chat_trial import TrialBackend, TrialPolicy


class TrialTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(prefix="potato-trial-guard-")
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.policy = TrialPolicy({"models": ["claude-default", "codex-default", "grok-default"],
                                   "paths": ["chat_connections.py"], "max_calls": 4}, self.root)

    def test_single_use_and_exact_authorization(self):
        self.policy.claim()
        with self.assertRaises(FileExistsError):
            self.policy.claim()
        for models, paths, calls in [(self.policy.models, self.policy.paths, 5),
                                      (self.policy.models, ["."], 4),
                                      (["codex-default", "unauthorized-model"], self.policy.paths, 3),
                                      (["claude-default"], self.policy.paths, 4)]:
            with self.assertRaises(ValueError):
                self.policy.validate(models, paths, calls)

    def test_available_subset_can_be_confirmed_without_adding_a_model(self):
        self.policy.validate(["codex-default", "grok-default"], self.policy.paths, 3)

    def test_profiles_are_copied_and_retries_disabled(self):
        originals = load_live_profiles()
        profiles = self.policy.profiles(originals)
        for key, profile in profiles.items():
            self.assertEqual(profile["options"]["quota"]["max_retries"], 0)
            self.assertTrue(profile["options"]["single_trial_call"])
            self.assertNotIn("single_trial_call", originals[key]["options"])

    def test_four_calls_then_refusal_and_no_retry_of_a_task(self):
        backend = Mock()
        guard = TrialBackend(self.policy, backend)
        invocation = runner.RunnerInvocation({"id": "claude-default", "model": "exact"}, "request")
        def context(task):
            return runner.ExecutionContext(self.root, frozenset({"read_workspace"}), self.root,
                admission={"task_id": task, "store_path": "unused", "run_id": "run"}, isolated_sources=True)
        with patch("chat_trial.SQLiteStore") as store:
            store.return_value.__enter__.return_value.list_events.return_value = []
            for n in range(4):
                guard.start(invocation, context(str(n)))
            with self.assertRaises(RuntimeError):
                guard.start(invocation, context("fifth"))
            self.assertEqual(backend.start.call_count, 4)
        self.policy.calls = 1
        with self.assertRaisesRegex(RuntimeError, "tentative interdite"):
            guard.start(invocation, context("0"))

    def test_failure_or_unknown_model_identity_closes_the_gate(self):
        for status, identity in [("failed", "unconfirmed"), ("completed", "mismatch"), ("completed", "unconfirmed")]:
            backend = Mock()
            backend.poll.return_value = runner.RunnerResult(status, "text", 0, None, None, {"served_identity": identity})
            result = TrialBackend(self.policy, backend).poll(object())
            self.assertEqual(result.technical_status, "failed")
            self.assertTrue(self.policy.failed)

    def test_client_command_constraints_do_not_weaken_source_confinement(self):
        profiles = self.policy.profiles(load_live_profiles())
        for key, profile in profiles.items():
            context = runner.ExecutionContext(self.root, frozenset({"read_workspace"}), self.root/key)
            command, env, stdin = runner._build_command(runner.RunnerInvocation(profile, "not executed"), context)
            if profile["adapter"] == "claude":
                self.assertEqual(env["CLAUDE_CODE_MAX_RETRIES"], "0")
                self.assertEqual(env["CLAUDE_CODE_NO_MODEL_FALLBACK"], "1")
                self.assertIn("--restricted", command)
                self.assertEqual(command[command.index("--tools") + 1], "")
                self.assertEqual(command[command.index("--max-turns") + 1], "1")
                self.assertTrue(stdin)
                self.assertNotIn("not executed", command)
            if profile["adapter"] == "codex":
                overrides = "\n".join(command[i + 1] for i, value in enumerate(command) if value == "-c")
                config = tomllib.loads(overrides)
                self.assertEqual(config["model_provider"], "potato_trial_openai")
                self.assertNotIn("openai", config["model_providers"])
                provider = config["model_providers"][config["model_provider"]]
                self.assertEqual(provider["name"], "OpenAI")
                self.assertEqual(provider["wire_api"], "responses")
                self.assertTrue(provider["requires_openai_auth"])
                self.assertEqual(provider["request_max_retries"], 0)
                self.assertEqual(provider["stream_max_retries"], 0)
                self.assertEqual(env["CODEX_HOME"], str(runner.codex_home_for(profile)))
                self.assertEqual(command[command.index("-m") + 1], profile["model"])
                self.assertIn("read-only", command)


if __name__ == "__main__":
    unittest.main()
