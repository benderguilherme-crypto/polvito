"""Régression du démarrage Claude et diagnostic expurgé, sans fournisseur distant."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import Mock

import runner
from chat_engine import Conversation, ObservedBackend
from source_confinement import confine_readonly


TRACE = "EPERM: operation not permitted, open '/tmp/claude-501'\n"
PROFILE = {"id": "claude-test", "adapter": "claude", "model": "requested-model",
           "options": {"single_trial_call": True}}


class ClaudeStartupTests(unittest.TestCase):
    def test_temp_directory_is_private_for_readers_and_writers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            for permissions in ({"read_workspace"}, {"read_workspace", "write_isolated_workspace"}):
                context = runner.ExecutionContext(root, frozenset(permissions), root / "logs")
                command, env, _ = runner._build_command(runner.RunnerInvocation(PROFILE, "unused"), context)
                self.assertEqual(env["CLAUDE_CODE_TMPDIR"], env["TMPDIR"])
                self.assertTrue(Path(env["CLAUDE_CODE_TMPDIR"]).is_relative_to(context.log_dir))
                self.assertEqual(env["CLAUDE_CODE_MAX_RETRIES"], "0")

    def test_recorded_error_has_safe_evidence_without_quoting_unknown_secrets(self):
        for errno, wording in (("EPERM", "operation not permitted"), ("EACCES", "permission denied")):
            result = runner.normalize_output(adapter="claude", auth_ref=None, exit_code=1, stdout="",
                stderr=f"{errno}: {wording}, open '/private/token-unknown-to-environment'\nAuthorization: Bearer private-value")
            self.assertEqual(result.error_code, "permission_denied")
            self.assertEqual(result.metadata["error_evidence"], {
                "source": "stderr", "kind": "local_filesystem_access_denied", "marker": errno,
                "operation": "open", "exit_code": 1})
            self.assertNotIn("private-value", json.dumps(result.metadata))
            self.assertNotIn("token-unknown", json.dumps(result.metadata))

    def test_success_and_unrelated_failure_are_not_misclassified(self):
        for code, stdout, stderr, expected in [(0, "answer", TRACE, None),
                (1, "", "an EPERM may happen", "process_exit_1"),
                (1, "", "HTTP 403 Forbidden", "permission_denied")]:
            result = runner.normalize_output(adapter="claude", auth_ref=None, exit_code=code,
                                             stdout=stdout, stderr=stderr)
            self.assertEqual(result.error_code, expected)
            self.assertNotEqual(result.metadata.get("error_evidence", {}).get("kind"),
                                "local_filesystem_access_denied")

    def test_real_error_reaches_journal_and_readable_conversation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chat = Conversation(root / "project", root / "runtime", demo=False, profiles={})
            backend = Mock()
            backend.poll.return_value = runner.normalize_output(adapter="claude", auth_ref=None,
                exit_code=1, stdout="", stderr=TRACE)
            observed = ObservedBackend(backend, chat.observe)
            request = {"role": "reviewer", "authorized_source_context": {"files": []}}
            prompt = "REFERENCE REQUEST\n" + json.dumps(request) + "\n\nMETHODOLOGY BINDING"
            handle = observed.start(runner.RunnerInvocation(PROFILE, prompt), Mock())
            observed.poll(handle)
            text = chat.response_summary()
            self.assertIn("accès local", text)
            self.assertIn("aucune réponse validée", text)
            self.assertNotIn("/tmp/claude-501", text)
            self.assertNotIn("process_exit_1", text)
            events = [json.loads(line) for line in (root / "runtime/chat-events.jsonl").read_text().splitlines()]
            self.assertEqual(events[-1]["data"]["error_evidence"]["marker"], "EPERM")


@unittest.skipUnless(os.environ.get("POTATO_TEST_OFFLINE_CLAUDE") == "1" and
                     Path("/usr/bin/sandbox-exec").exists() and shutil.which("claude"),
                     "Contrôle local explicite du client installé, réseau interdit par le noyau")
class InstalledClaudeOfflineTests(unittest.TestCase):
    def test_before_after_temp_initialization_with_network_denied(self):
        # Aucun jeton réel ni réseau : ce contrôle ne peut appeler aucun modèle.
        with tempfile.TemporaryDirectory(prefix="potato-offline-claude-") as directory:
            root = Path(directory).resolve()
            workspace, logs = root / "workspace", root / "logs"
            workspace.mkdir()
            context = runner.ExecutionContext(workspace, frozenset({"read_workspace"}), logs)
            command, env, _ = runner._build_command(runner.RunnerInvocation(PROFILE, "offline startup only"), context)
            fake_home = logs / "home"
            fake_home.mkdir()
            env.update(HOME=str(fake_home), CLAUDE_CONFIG_DIR=str(fake_home / ".claude"),
                       CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1")
            confined = confine_readonly(command, env, context, PROFILE)
            # Ajout uniquement au test : le profil de production reste intact.
            confined[2] += "\n(deny network*)"
            previous = dict(env)
            previous.pop("CLAUDE_CODE_TMPDIR")
            before = subprocess.run(confined, cwd=workspace, env=previous,
                                    capture_output=True, text=True, timeout=20)
            self.assertIn(f"open '/tmp/claude-{os.getuid()}'", before.stderr)
            after = subprocess.run(confined, cwd=workspace, env=env,
                                   capture_output=True, text=True, timeout=20)
            self.assertNotIn(f"open '/tmp/claude-{os.getuid()}'", after.stderr)
            self.assertTrue((Path(env["CLAUDE_CODE_TMPDIR"]) / f"claude-{os.getuid()}").is_dir(),
                            "Le vrai client doit initialiser son dossier dans le périmètre autorisé")
            # Le démarrage reste hors ligne ; aucune réponse de modèle n'est attendue.
            self.assertNotEqual(after.returncode, 0)


if __name__ == "__main__":
    unittest.main()
