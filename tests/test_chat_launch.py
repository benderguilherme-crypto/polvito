"""Le lanceur ne peut pas annoncer une ouverture après un échec masqué."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from chat_launch import launch_status, wait_for_launch
from chat_server import main


class LaunchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="potato launch ")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.child = Mock()
        self.child.poll.return_value = None

    def test_waits_until_orca_confirms_instead_of_accepting_starting(self):
        launch_status(self.root, "starting")
        with patch("chat_launch.time.sleep", side_effect=lambda _: launch_status(self.root, "ready")) as sleep:
            wait_for_launch(self.child, self.root)
        sleep.assert_called_once()

    def test_child_crash_cannot_be_reported_as_success(self):
        launch_status(self.root, "ready")
        self.child.poll.return_value = 1
        with self.assertRaisesRegex(RuntimeError, "arrêté"):
            wait_for_launch(self.child, self.root)

    def test_orca_failure_and_timeout_are_explicit(self):
        launch_status(self.root, "error", "Espace ORCA non activé")
        with self.assertRaisesRegex(RuntimeError, "non activé"):
            wait_for_launch(self.child, self.root)
        with self.assertRaisesRegex(RuntimeError, "délai"):
            wait_for_launch(self.child, self.root, timeout=0)

    def test_background_failure_returns_nonzero_to_command_launcher(self):
        with patch("chat_server.subprocess.Popen", return_value=self.child), \
             patch("chat_server.wait_for_launch", side_effect=RuntimeError("ORCA indisponible")), \
             patch("builtins.print") as output:
            result = main(["--background", "--open-orca", "--runtime-root", str(self.root)])
        self.assertEqual(result, 1)
        self.assertFalse(any("Polvito est ouvert" in str(call) for call in output.call_args_list))


if __name__ == "__main__":
    unittest.main()
