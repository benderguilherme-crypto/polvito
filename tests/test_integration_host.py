"""U5 : un lancement fait depuis un agent dans un terminal ORCA se déclare comme tel."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent))
sys.path.insert(0, str(ROOT))

import control  # noqa: E402
import control_server  # noqa: E402
import integration_bridges  # noqa: E402
import integration_setup  # noqa: E402
import integrations  # noqa: E402
import mcp_server  # noqa: E402
from test_integrations import PROFILES, Base, _create_run  # noqa: E402

ORCA_ENV = {"ORCA_WORKTREE_ID": "repo-1::/projects/demo", "ORCA_TERMINAL_HANDLE": "term_42"}


class HostTests(Base):
    def test_only_a_complete_orca_terminal_is_a_host(self):
        self.assertEqual(integrations.detect_host(ORCA_ENV),
                         "orca term_42 in repo-1::/projects/demo")
        self.assertIsNone(integrations.detect_host({"ORCA_WORKTREE_ID": "repo-1::/x"}))
        self.assertIsNone(integrations.detect_host({}))

    def test_a_launch_from_an_orca_terminal_reaches_the_cockpit(self):
        server = mcp_server.Server("claude-code", self.runtime)
        with mock.patch.dict("os.environ", ORCA_ENV), \
                mock.patch.object(integrations, "qualified_profiles", return_value=PROFILES), \
                mock.patch.object(integrations, "_spawn_detached", self.spawn):
            reply = server.call("potato_launch", {
                "methodology": "how", "request": "explique", "workspace": str(self.repo),
                "models": ["codex-default", "claude-default"], "budget": 4})
        run_id = json.loads(reply["content"][0]["text"])["run_id"]
        self.assertEqual(integrations.read_record(self.runtime, run_id)["host"],
                         "orca term_42 in repo-1::/projects/demo")
        integrations.supervise(self.runtime, run_id,
                               execute=lambda argv: _create_run(self.runtime, run_id) or 0,
                               orca=lambda *_: None)
        reader = control.ControlReader(self.runtime)
        with mock.patch("run_overview.build", return_value={"methodology": "how"}):
            _, _, runs = control_server.route(reader, "GET", "/api/runs", {})
            _, _, page = control_server.route(reader, "GET", "/runs", {})
        self.assertTrue(runs["runs"][0]["host"].startswith("orca term_42"))
        self.assertIn("claude-code · via ORCA", page)

    def test_a_launch_outside_orca_declares_no_host(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            record = self.launch("codex")
        self.assertIsNone(record["host"])

    def test_the_orca_card_links_to_the_configured_cockpit_port(self):
        with mock.patch.object(integrations, "_spawn_detached", self.spawn):
            record = self.launch("claude-code", port=8792)
        self.assertEqual(record["cockpit_port"], 8792)
        calls = []
        with mock.patch.object(integration_bridges, "orca_enabled", return_value=True), \
                mock.patch.object(integration_bridges, "_orca",
                                  side_effect=lambda *a: calls.append(a) or {}):
            integration_bridges.orca_sync(record, "running")
        comment = calls[-1][calls[-1].index("--comment") + 1]
        self.assertIn(f"http://127.0.0.1:8792/runs/{record['run_id']}", comment)
        self.assertEqual(calls[-1][-1], "in-progress")
        with mock.patch.object(integration_bridges, "orca_enabled", return_value=True), \
                mock.patch.object(integration_bridges, "_orca",
                                  side_effect=lambda *a: calls.append(a) or {}):
            integration_bridges.orca_sync(record, "blocked")
        self.assertEqual(calls[-1][-1], "in-review")  # un run bloqué ne reste pas « en cours »
        self.assertIn(": blocked —", calls[-1][calls[-1].index("--comment") + 1])

    def test_an_older_launch_takes_the_installed_cockpit_port(self):
        integration_setup.install(self.repo, ["claude-code", "orca"], self.runtime, 8792)
        record = {"run_id": "r" * 36, "workspace": str(self.repo), "methodology": "how"}
        self.assertEqual(integration_bridges._cockpit_port(record), 8792)
        self.assertEqual(integration_bridges._cockpit_port({**record, "cockpit_port": 8800}),
                         8800)

    def test_status_without_a_run_id_is_a_usage_error(self):
        with self.assertRaises(SystemExit) as caught, mock.patch("sys.stderr"):
            integration_setup.run_integrations_command(["status"])
        self.assertEqual(caught.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
