"""Intégration des accès réels, contrôlée uniquement avec des exécutants simulés."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import copy
from contextlib import nullcontext
import json
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import runner
from chat_connections import check_connection, check_connections, describe_models, load_live_profiles
from chat_demo import DemoBackend, create_project, profiles
from chat_engine import ChatError, Conversation
from tests import test_chat


class ConnectionTests(unittest.TestCase):
    def setUp(self):
        # Les tests de dialogue ne consultent jamais le vrai trousseau.
        session = patch("chat_connections.isolated_session", side_effect=lambda p, env, **kw: nullcontext((env, ())))
        confinement = patch("chat_connections.confine_readonly", side_effect=lambda command, *args: command)
        self.session = session.start()
        self.confinement = confinement.start()
        self.addCleanup(session.stop)
        self.addCleanup(confinement.stop)

    def profile(self, adapter, auth="test"):
        return {**profiles(1)["demo-1"], "adapter": adapter, "auth_ref": auth}

    def test_only_status_commands_use_the_actual_auth_environment(self):
        cases = [("claude", "test", {"loggedIn": True}, ["--safe-mode", "--restricted", "auth", "status", "--json"]),
                 ("cursor", "test", {"isAuthenticated": True}, ["status", "--format", "json"]),
                 ("codex", "codex-potato-home", None, ["login", "status"]),
                 ("codex", runner.QUAL_AUTH_REF, None, ["login", "status"])]
        for adapter, auth, payload, arguments in cases:
            with self.subTest(adapter=adapter, auth=auth):
                def execute(command, **kwargs):
                    self.assertEqual(list(command)[1:], arguments)
                    self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
                    self.assertNotIn("OPENAI_API_KEY", kwargs["env"])
                    if adapter == "codex":
                        self.assertEqual(kwargs["env"]["CODEX_HOME"], str(runner.codex_home_for(self.profile(adapter, auth))))
                    return subprocess.CompletedProcess(command, 0, json.dumps(payload) if payload else "", "Logged in using ChatGPT" if payload is None else "")
                with patch("chat_connections.shutil.which", return_value="/fake/client"), \
                     patch("chat_connections.subprocess.run", side_effect=execute), \
                     patch("runner.start", side_effect=AssertionError("Génération interdite")):
                    status = check_connection(self.profile(adapter, auth))
                self.assertEqual(status["status"], "authenticated")
                if adapter == "claude":
                    self.confinement.assert_called_once()
                    self.assertTrue(self.session.call_args.kwargs["isolated"])

    def test_unusable_session_does_not_launch_client(self):
        from claude_session import SessionUnavailable
        self.session.side_effect = SessionUnavailable("Session inutilisable")
        with patch("chat_connections.shutil.which", return_value="/fake/client"), \
             patch("chat_connections.subprocess.run") as execute:
            self.assertEqual(check_connection(self.profile("claude"))["status"], "signed_out")
        execute.assert_not_called()

    def test_private_descriptor_is_inherited_by_status_command(self):
        self.session.side_effect = lambda p, env, **kw: nullcontext((dict(env, CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR="42"), (42,)))
        with patch("chat_connections.shutil.which", return_value="/fake/client"), \
             patch("chat_connections.subprocess.run", return_value=subprocess.CompletedProcess([], 0, '{"loggedIn":true}', "")) as execute:
            self.assertEqual(check_connection(self.profile("claude"))["status"], "authenticated")
        self.assertEqual(execute.call_args.kwargs["pass_fds"], (42,))

    def test_credentials_and_personal_details_never_enter_the_catalog(self):
        profile = self.profile("claude")
        payload = {"loggedIn": True, "email": "secret@example.test", "apiKey": "private-secret"}
        with patch("chat_connections.shutil.which", return_value="/fake/client"), \
             patch("chat_connections.subprocess.run", return_value=subprocess.CompletedProcess([], 0, json.dumps(payload), "private stderr")):
            result = check_connection(profile)
        catalog = json.dumps(describe_models({"p": profile}, {"p": result}))
        self.assertNotIn("secret", catalog)
        self.assertNotIn("stderr", catalog)
        self.assertNotIn("email", catalog)

    def test_errors_are_per_access_and_never_upgrade_qualifications(self):
        catalog = {"a": self.profile("claude"), "b": self.profile("claude"), "c": self.profile("cursor")}
        before = copy.deepcopy(catalog)
        with patch("chat_connections.check_connection", side_effect=lambda p: {"status": "signed_out" if p["adapter"] == "claude" else "authenticated"}) as check:
            result = check_connections(catalog)
        self.assertEqual(check.call_count, 2)
        self.assertEqual(result["c"]["status"], "authenticated")
        self.assertEqual(catalog, before)
        def broken_check(profile):
            if profile["adapter"] == "claude":
                raise RuntimeError("Accès défectueux")
            return {"status": "authenticated"}
        with patch("chat_connections.check_connection", side_effect=broken_check):
            result = check_connections(catalog)
        self.assertEqual(result["a"]["status"], "unknown")
        self.assertEqual(result["c"]["status"], "authenticated")
        with patch("chat_connections.subprocess.run", side_effect=AssertionError("Commande inconnue interdite")):
            self.assertEqual(check_connection(self.profile("future"))["status"], "unknown")

    def test_signed_out_missing_and_timeout_are_not_connected(self):
        with patch("chat_connections.shutil.which", return_value=None):
            self.assertEqual(check_connection(self.profile("codex"))["status"], "missing")
        with patch("chat_connections.shutil.which", return_value="/fake/client"), \
             patch("chat_connections.subprocess.run", return_value=subprocess.CompletedProcess([], 1, "", "Not logged in")):
            self.assertEqual(check_connection(self.profile("codex"))["status"], "signed_out")
        with patch("chat_connections.shutil.which", return_value="/fake/client"), \
             patch("chat_connections.subprocess.run", side_effect=subprocess.TimeoutExpired([], 20)):
            self.assertEqual(check_connection(self.profile("claude"))["status"], "unknown")


class LiveModeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="potato live integration ")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        (self.root / "demo").mkdir()
        (self.root / "live").mkdir()
        self.demo = create_project(self.root / "demo")
        self.live = create_project(self.root / "live")
        self.catalog = load_live_profiles()
        self.checker = lambda ps: {key: {"status": "authenticated", "label": "Session simulée"} for key in ps}
        self.chat = Conversation(self.demo, self.root / "runtime", backend=DemoBackend(0),
            live_workspace=self.live, profile_loader=lambda: self.catalog, connection_checker=self.checker)

    def live_mode(self):
        self.chat.configure("live")
        self.chat.check_worker.join(3)
        self.assertFalse(self.chat.check_worker.is_alive())

    def test_real_profiles_use_existing_orchestrator_only_after_single_use_consent(self):
        with patch("runner.start", side_effect=AssertionError("Appel réel interdit")):
            self.live_mode()
            self.assertEqual(self.chat.state["selected"], [])
            state = self.chat.message("Analyse mon projet.", list(self.catalog), ["receipt.py"])
            plan = self.chat.pending["roles"]
            self.assertNotIn(plan.verifier, (*plan.producers, plan.synthesizer))
            for key in plan.used:
                self.assertEqual(self.catalog[key]["capabilities"]["structured_output"], "validated")
            with self.assertRaises(ChatError):
                self.chat.confirm(state["plan"]["id"], True, False)
            self.assertIsNone(self.chat.worker)
            self.chat.confirm(state["plan"]["id"], True, True)
            self.chat.worker.join(20)
            self.assertEqual(self.chat.state["phase"], "finished")
            self.assertEqual(self.chat.state["source_count"], 1)
            self.assertEqual({step["profile"] for step in self.chat.state["steps"]}, set(plan.used))
            with self.assertRaises(ChatError):
                self.chat.confirm(state["plan"]["id"], True, True)

    def test_mode_change_invalidates_plan_and_never_reuses_demo_as_live_workspace(self):
        state = self.chat.message("Analyse mon projet.", ["demo-1", "demo-2"], ["."])
        self.live_mode()
        self.assertEqual(self.chat.workspace, self.live)
        with self.assertRaises(ChatError):
            self.chat.confirm(state["plan"]["id"], True, True)
        self.chat.configure("demo")
        self.assertEqual(self.chat.workspace, self.demo)
        self.assertIsNone(self.chat.pending)

    def test_disconnected_profile_does_not_block_compatible_ones(self):
        self.live_mode()
        self.chat.connections["claude-default"] = {"status": "signed_out"}
        state = self.chat.message("Analyse mon projet.", list(self.catalog), ["."])
        self.assertEqual(state["phase"], "confirmation")
        self.assertNotIn("claude-default", state["plan"]["used"])
        state = self.chat.message("Analyse mon projet.", ["codex-default"], ["."])
        self.assertEqual(state["phase"], "blocked")
        self.assertIsNone(self.chat.worker)

    def test_auth_failure_excludes_access_from_new_trial_plan_without_resuming(self):
        from chat_trial import TrialPolicy
        self.live_mode()
        self.chat.trial = TrialPolicy({"models": ["claude-default", "codex-default", "grok-default"],
                                      "paths": ["receipt.py"], "max_calls": 4}, self.chat.runtime)
        record = {"profile": "claude-default", "role": "review_producer",
                  "model": self.catalog["claude-default"]["model"], "files": ["receipt.py"]}
        self.chat.observe("call_started", record)
        self.chat.observe("call_finished", dict(record, status="failed", error_code="authentication"))
        self.assertEqual(self.chat.connections["claude-default"]["status"], "signed_out")
        self.assertIn("authentification", self.chat.response_summary())
        state = self.chat.message("Analyse mon projet.", list(self.chat.trial.models), ["receipt.py"])
        self.assertEqual(state["phase"], "confirmation")
        self.assertEqual(set(state["plan"]["used"]), {"codex-default", "grok-default"})
        roles = self.chat.pending["roles"]
        self.assertNotIn(roles.verifier, (*roles.producers, roles.synthesizer))
        self.assertLessEqual(state["plan"]["calls"], 4)
        self.assertIn("Accès indisponibles exclus", " ".join(m["text"] for m in state["messages"]))
        self.assertIsNone(self.chat.worker)
        self.chat.trial.claim()
        with self.assertRaisesRegex(ChatError, "déjà consommé"):
            self.chat.confirm(state["plan"]["id"], True, True)
        self.assertIsNone(self.chat.worker)

    def test_checks_cannot_race_mode_or_run_changes(self):
        release = threading.Event()
        self.addCleanup(release.set)
        self.chat.connection_checker = lambda ps: (release.wait(3), self.checker(ps))[1]
        self.chat.configure("live")
        self.assertTrue(self.chat.state["connections_checking"])
        with self.assertRaises(ChatError):
            self.chat.configure("demo")
        with self.assertRaises(ChatError):
            self.chat.message("Analyse mon projet.", ["codex-default"], ["."])
        release.set()
        self.chat.check_worker.join(3)
        self.assertFalse(self.chat.state["connections_checking"])

    def test_default_live_backend_is_runner_and_never_demo(self):
        chat = Conversation(self.demo, self.root / "other-runtime", live_workspace=self.live,
            profile_loader=lambda: self.catalog, connection_checker=self.checker)
        with patch("runner.start", side_effect=AssertionError("Appel réel interdit")):
            chat.configure("live")
            chat.check_worker.join(3)
        self.assertIs(chat.backend, runner)


class ModeHTTPTests(test_chat.LocalHTTPTests):
    def test_mode_and_connection_checks_require_private_session_and_origin(self):
        self.assertEqual(self.request("/api/mode", {"mode": "live"})[0], 401)
        self.assertEqual(self.request("/api/connections", {})[0], 401)
        self.authenticate()
        self.assertEqual(self.request("/api/mode", {"mode": "live"}, {"Origin": "https://example.test"})[0], 403)
        self.chat.profile_loader = lambda: profiles(5)
        self.chat.connection_checker = lambda ps: {key: {"status": "authenticated"} for key in ps}
        with patch("runner.start", side_effect=AssertionError("Appel réel interdit")):
            self.assertEqual(self.request("/api/mode", {"mode": "live"})[0], 200)
            self.chat.check_worker.join(3)
            self.assertEqual(len(self.chat.snapshot()["models"]), 5)
            self.assertEqual(self.request("/api/connections", {})[0], 200)
            self.chat.check_worker.join(3)


if __name__ == "__main__":
    unittest.main()
