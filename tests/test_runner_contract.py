import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit
import tempfile
import unittest
import os
import sys
from pathlib import Path
from unittest import mock

import runner
from admission import AdmittedRunner
from runner import normalize_result


class RunnerContractTests(unittest.TestCase):
    def test_completed_runner_logs_and_final_output_are_redacted(self):
        secret = "fake-runner-secret-123456"
        with tempfile.TemporaryDirectory() as temporary, mock.patch.dict(os.environ, {"POTATO_TEST_API_KEY": secret}):
            root = Path(temporary)
            command = [sys.executable, "-c", f"import sys; print({secret!r}); print({secret!r}, file=sys.stderr)"]
            profile = {"id": "fake", "adapter": "codex", "model": "fake", "family": "test",
                       "auth_ref": "test", "options": {},
                       "capabilities": {"read_workspace": "validated"}}
            context = runner.ExecutionContext(root, frozenset({"read_workspace"}), root / "logs")
            admitted = AdmittedRunner(root)
            with mock.patch.object(runner, "_build_command", return_value=(command, os.environ.copy(), False)), \
                 mock.patch.object(runner, "_cli_version", return_value="fake-cli"):
                handle = admitted.start(
                    runner.RunnerInvocation(profile, "prompt"), context
                )
                self.assertFalse(handle.stdout_path.exists())
                self.assertFalse(handle.stderr_path.exists())
                handle.process.wait(timeout=5)
                result = admitted.poll(handle)
            self.assertEqual(result.final_output, "[REDACTED]")
            self.assertNotIn(secret, handle.stdout_path.read_text() + handle.stderr_path.read_text())
            self.assertEqual(handle.stdout_path.read_text(), "[REDACTED]\n")
            self.assertEqual(handle.stderr_path.read_text(), "[REDACTED]\n")

    def test_all_adapters_return_the_same_normalized_shape(self):
        cases = {
            "claude": "Claude result",
            "codex": "Codex result",
            "cursor": (
                '{"type":"assistant","message":{"content":'
                '[{"type":"text","text":"Grok result"}]}}\n'
                '{"type":"result","result":"Grok result"}'
            ),
        }

        with tempfile.TemporaryDirectory() as temp_dir:
            for adapter, stdout in cases.items():
                with self.subTest(adapter=adapter):
                    result = normalize_result(
                        adapter=adapter,
                        exit_code=0,
                        stdout=stdout,
                        stderr="",
                        raw_log_path=Path(temp_dir) / f"{adapter}.log",
                    )

                    self.assertEqual(result.technical_status, "completed")
                    self.assertIsNotNone(result.final_output)
                    self.assertEqual(result.exit_code, 0)
                    self.assertIsNone(result.error_code)
                    self.assertTrue(result.raw_log_path.endswith(f"{adapter}.log"))


if __name__ == "__main__":
    unittest.main()
