"""Intégrations U1–U5 : un seul runtime, une seule lignée de session, aucun double run."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import control  # noqa: E402
import control_runs  # noqa: E402
import control_server  # noqa: E402
import integration_bridges  # noqa: E402
import integration_setup  # noqa: E402
import integrations  # noqa: E402
import mcp_server  # noqa: E402
from session_store import SessionStore  # noqa: E402

PROFILES = [
    {"id": "codex-default", "adapter": "codex", "model": "gpt-5.6-sol", "qualified": True},
    {"id": "claude-default", "adapter": "claude", "model": "claude-opus-5-5", "qualified": True},
    {"id": "grok-default", "adapter": "cursor", "model": "grok", "qualified": True},
    {"id": "raw", "adapter": "codex", "model": "x", "qualified": False},
]


class FakeProcess:
    def __init__(self, pid):
        self.pid = pid


def _repo(base: Path, name: str) -> Path:
    path = base / name
    path.mkdir()
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    return path


def _create_run(runtime_root: Path, run_id: str) -> None:
    connection = sqlite3.connect(runtime_root / "runtime.db")
    connection.execute("CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, state TEXT, "
                       "spec_json TEXT, config_json TEXT, spec_digest TEXT, created_at TEXT, "
                       "updated_at TEXT, parent_run_id TEXT, root_run_id TEXT, "
                       "parent_attempt_id TEXT)")
    connection.execute("INSERT INTO runs (id, state, spec_json, config_json, spec_digest, "
                       "created_at, updated_at) VALUES (?, 'finished', '{}', '{}', 'd', "
                       "'2026-10-20T10:00:00Z', '2026-10-20T10:01:00Z')", (run_id,))
    connection.commit()
    connection.close()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.runtime = self.base / "runtime"
        self.runtime.mkdir()
        self.repo = _repo(self.base, "repo")
        self.spawned = []

    def tearDown(self):
        self.tmp.cleanup()

    def spawn(self, argv, log):
        self.spawned.append(argv)
        return FakeProcess(os.getpid())  # vivant : le lancement compte comme actif

    def launch(self, interface="cursor", workspace=None, **overrides):
        arguments = {"methodology": "how", "request": "explique le cache",
                     "workspace": str(workspace or self.repo),
                     "models": ["codex-default", "claude-default"], "budget": 6}
        arguments.update(overrides)
        return integrations.launch(self.runtime, interface=interface, profiles=PROFILES,
                                   spawn=self.spawn, **arguments)


class SharedStateTests(Base):
    def test_launches_from_two_interfaces_share_one_session(self):
        first = self.launch("cursor")
        second = self.launch("codex", request="explique la file")
        self.assertEqual(first["session_id"], second["session_id"])
        [session] = integrations.sessions(self.runtime)
        messages = [item["user_message"] for item in session["launches"]]
        self.assertEqual(messages, ["[cursor] /how explique le cache",
                                    "[codex] /how explique la file"])
        self.assertEqual(session["pool"], ["codex-default", "claude-default"])

    def test_a_terminal_session_is_found_by_an_integration(self):
        with SessionStore(self.runtime / "runtime.db") as store:
            opened = store.create(self.repo)
        self.assertEqual(self.launch("claude-code")["session_id"], opened.id)

    def test_simultaneous_sessions_stay_separate(self):
        other = _repo(self.base, "other")
        one, two = self.launch("cursor"), self.launch("codex", workspace=other)
        self.assertNotEqual(one["session_id"], two["session_id"])
        self.assertEqual(len(integrations.sessions(self.runtime)), 2)
        self.assertEqual(len(integrations.sessions(self.runtime, str(other))), 1)

    def test_status_survives_the_interface_that_launched(self):
        launched = mcp_server.Server("cursor", self.runtime)
        with mock.patch.object(integrations, "qualified_profiles", return_value=PROFILES), \
                mock.patch.object(integrations, "_spawn_detached", self.spawn):
            reply = launched.call("potato_launch", {
                "methodology": "why", "request": "pourquoi", "workspace": str(self.repo),
                "models": ["codex-default", "grok-default"], "budget": 4})
        run_id = json.loads(reply["content"][0]["text"])["run_id"]
        del launched  # l'éditeur est fermé
        integrations.supervise(self.runtime, run_id,
                               execute=lambda argv: _create_run(self.runtime, run_id) or 0,
                               orca=lambda *_: None)
        later = mcp_server.Server("codex", self.runtime)
        with mock.patch("run_overview.build", return_value={"state": "finished"}), \
                mock.patch("run_overview_view.next_actions", return_value=[]):
            status = json.loads(later.call("potato_status", {"run_id": run_id})
                                ["content"][0]["text"])
        self.assertEqual(status["launch"]["interface"], "cursor")
        self.assertEqual(status["launch"]["outcome"], "finished")
        self.assertEqual(status["run"]["state"], "finished")
        with SessionStore(self.runtime / "runtime.db") as store:
            session = store.get(status["launch"]["session_id"])
            self.assertEqual(session.last_run_id, run_id)
            self.assertEqual([item.run_id for item in store.runs(session.id)], [run_id])


class DoubleExecutionTests(Base):
    def test_an_identical_active_launch_is_refused(self):
        first = self.launch()
        with self.assertRaisesRegex(integrations.IntegrationRefused, first["run_id"]):
            self.launch("codex")
        self.assertEqual(len(self.spawned), 1)

    def test_a_finished_launch_can_be_asked_again(self):
        first = self.launch()
        integrations.supervise(self.runtime, first["run_id"], execute=lambda argv: 0,
                               orca=lambda *_: None)
        self.assertNotEqual(self.launch()["run_id"], first["run_id"])

    def test_a_launch_runs_exactly_once(self):
        record = self.launch()
        calls = []
        integrations.supervise(self.runtime, record["run_id"],
                               execute=lambda argv: calls.append(argv) or 0,
                               orca=lambda *_: None)
        with self.assertRaises(integrations.IntegrationRefused):
            integrations.supervise(self.runtime, record["run_id"],
                                   execute=lambda argv: calls.append(argv) or 0,
                                   orca=lambda *_: None)
        self.assertEqual(len(calls), 1)

    def test_an_existing_run_is_never_executed_again(self):
        record = self.launch()
        _create_run(self.runtime, record["run_id"])
        with self.assertRaises(integrations.IntegrationRefused):
            integrations.supervise(self.runtime, record["run_id"], execute=lambda argv: 0,
                                   orca=lambda *_: None)

    def test_the_integration_never_touches_the_governor(self):
        record = self.launch()
        integrations.supervise(self.runtime, record["run_id"], execute=lambda argv: 0,
                               orca=lambda *_: None)
        integrations.sessions(self.runtime)
        integrations.status(self.runtime, record["run_id"])
        self.assertFalse((self.runtime / "governor.db").exists())

    def test_a_run_created_under_another_id_is_still_bound_once(self):
        record = self.launch()
        other = str(uuid.uuid4())

        def execute(argv):
            _create_run(self.runtime, other)
            connection = sqlite3.connect(self.runtime / "runtime.db")
            connection.execute("UPDATE runs SET spec_json = ?, created_at = ? WHERE id = ?",
                               (json.dumps({"repository_path": record["workspace"]}),
                                "2999-01-01T00:00:00Z", other))
            connection.commit()
            connection.close()
            return 0

        result = integrations.supervise(self.runtime, record["run_id"], execute=execute,
                                        orca=lambda *_: None)
        self.assertEqual(result["created_run_id"], other)
        with SessionStore(self.runtime / "runtime.db") as store:
            self.assertEqual(store.get(record["session_id"]).last_run_id, other)
        with mock.patch("run_overview.build", return_value={"state": "finished"}), \
                mock.patch("run_overview_view.next_actions", return_value=[]):
            self.assertEqual(integrations.status(self.runtime, record["run_id"])["run_id"], other)

    def test_the_outcome_is_the_run_state_not_the_exit_code(self):
        record = self.launch()

        def execute(argv):
            _create_run(self.runtime, record["run_id"])
            connection = sqlite3.connect(self.runtime / "runtime.db")
            connection.execute("UPDATE runs SET state = 'blocked'")
            connection.commit()
            connection.close()
            return 0

        result = integrations.supervise(self.runtime, record["run_id"], execute=execute,
                                        orca=lambda *_: None)
        self.assertEqual(result["outcome"], "blocked")
        [session] = integrations.sessions(self.runtime)
        self.assertEqual(session["launches"][0]["outcome"], "blocked")
        self.assertEqual(session["launches"][0]["models"], ["codex-default", "claude-default"])
        self.assertEqual(session["launches"][0]["interface"], "cursor")

    def test_a_refusal_before_the_run_is_recorded_as_refused(self):
        record = self.launch()
        result = integrations.supervise(self.runtime, record["run_id"],
                                        execute=lambda argv: 3, orca=lambda *_: None)
        self.assertEqual(result["outcome"], "refused")
        with SessionStore(self.runtime / "runtime.db") as store:
            [launch] = store.runs(record["session_id"])
            self.assertIsNone(launch.run_id)
            self.assertEqual(launch.outcome, "refused")
            self.assertIsNone(store.get(record["session_id"]).last_run_id)


class PermissionTests(Base):
    def assertRefused(self, pattern, **overrides):
        with self.assertRaisesRegex(integrations.IntegrationRefused, pattern):
            self.launch(**overrides)
        self.assertEqual(self.spawned, [])
        self.assertEqual(integrations.records(self.runtime), [])

    def test_write_methods_are_refused(self):
        for method in ("bug-fix", "feature", "refactoring", "arena", "run"):
            self.assertRefused("non lançable", methodology=method)

    def test_pool_rules(self):
        self.assertRefused("au moins 2", models=["codex-default"])
        self.assertRefused("au moins 2", models=["codex-default", "codex-default"])
        self.assertRefused("non qualifié", models=["codex-default", "raw"])
        self.assertRefused("non configuré", models=["codex-default", "ghost"])

    def test_budget_rules(self):
        for budget in (0, 11, "5", True, None):
            self.assertRefused("budget", budget=budget)

    def test_workspace_and_interface_rules(self):
        self.assertRefused("dépôt git", workspace=str(self.base))
        self.assertRefused("dépôt git", workspace="relative/path")
        self.assertRefused("vide", request="   ")
        with self.assertRaisesRegex(integrations.IntegrationRefused, "interface"):
            integrations.launch(self.runtime, interface="vscode", methodology="how",
                                request="x", workspace=str(self.repo),
                                models=["codex-default", "claude-default"], budget=2,
                                profiles=PROFILES, spawn=self.spawn)

    def test_a_pending_session_question_blocks_the_launch(self):
        with SessionStore(self.runtime / "runtime.db") as store:
            store.set_pending(store.create(self.repo).id, {"kind": "confirm"})
        with self.assertRaisesRegex(integrations.IntegrationRefused, "oui/non"):
            self.launch()
        self.assertEqual(self.spawned, [])

    def test_run_ids_are_never_paths(self):
        with self.assertRaises(ValueError):
            integrations._record_path(self.runtime, "../../etc/passwd")
        self.assertIsNone(integrations.read_record(self.runtime, "../../etc/passwd"))
        with self.assertRaises(integrations.IntegrationRefused):
            integrations.status(self.runtime, "../../etc/passwd")

    def test_orca_is_refused_where_it_is_not_enabled(self):
        with self.assertRaisesRegex(integrations.IntegrationRefused, "ORCA"):
            integrations.open_in_orca(str(self.repo), "http://127.0.0.1:8787")

    def test_a_port_held_by_another_program_is_refused(self):
        with mock.patch.object(integration_bridges, "cockpit_runtime", return_value=None), \
                mock.patch.object(integration_bridges, "_listening", return_value=True), \
                mock.patch.object(integration_bridges, "_spawn_detached") as spawn:
            with self.assertRaisesRegex(integrations.IntegrationRefused, "occupé"):
                integrations.ensure_cockpit(self.runtime, 8787)
        spawn.assert_not_called()

    def test_a_squatter_that_imitates_the_cockpit_is_never_reused(self):
        with mock.patch.object(integration_bridges, "cockpit_runtime",
                               return_value=str(self.runtime.resolve())), \
                mock.patch.object(integration_bridges, "_runtime_answer",
                                  return_value={"runtime_root": str(self.runtime),
                                                "proof": "forged"}):
            with self.assertRaisesRegex(integrations.IntegrationRefused, "ne prouve pas"):
                integrations.ensure_cockpit(self.runtime, 8799)

    def test_the_real_cockpit_proves_its_identity_and_refuses_foreign_hosts(self):
        import threading
        from http.server import ThreadingHTTPServer
        from urllib.request import Request, urlopen

        reader = control.ControlReader(self.runtime)
        control_server.cockpit_secret(self.runtime)
        server = ThreadingHTTPServer(("127.0.0.1", 0), control_server.make_handler(reader))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            port = server.server_port
            self.assertTrue(integration_bridges.proven(self.runtime, port))
            # Une preuve relayée depuis un autre port ne vaut rien.
            secret = (self.runtime / control_server.SECRET).read_bytes()
            self.assertNotEqual(
                control_server.identity_proof(secret, "n", port, self.runtime),
                control_server.identity_proof(secret, "n", port + 1, self.runtime))
            def relay(asked_port, nonce, timeout=1.5):
                # Le relais sur port+1 transmet fidèlement la réponse du vrai cockpit.
                return {"proof": control_server.identity_proof(secret, nonce, port,
                                                               self.runtime)}

            with mock.patch.object(integration_bridges, "_runtime_answer", side_effect=relay):
                self.assertFalse(integration_bridges.proven(self.runtime, port + 1))
                self.assertTrue(integration_bridges.proven(self.runtime, port))
            self.assertEqual(oct((self.runtime / control_server.SECRET).stat().st_mode & 0o777),
                             "0o600")
            request = Request(f"http://127.0.0.1:{port}/api/runs",
                              headers={"Host": f"evil.example:{port}"})
            with self.assertRaises(Exception) as caught:
                urlopen(request, timeout=5)
            self.assertEqual(getattr(caught.exception, "code", None), 421)
        finally:
            server.shutdown()
            server.server_close()

    def test_a_cockpit_of_another_runtime_is_never_reused(self):
        with mock.patch.object(integration_bridges, "cockpit_runtime", return_value="/elsewhere"):
            with self.assertRaisesRegex(integrations.IntegrationRefused, "autre runtime"):
                integrations.ensure_cockpit(self.runtime)


class BillingAndIdentityTests(Base):
    def test_paid_api_keys_never_reach_the_run(self):
        environment = {"PATH": "/bin", "ANTHROPIC_API_KEY": "k", "OPENAI_API_KEY": "k",
                       "CURSOR_API_KEY": "k", "HOME": "/h"}
        self.assertEqual(integrations.clean_environment(environment),
                         {"PATH": "/bin", "HOME": "/h"})

    def test_the_run_command_carries_the_explicit_pool_budget_and_run_id(self):
        record = self.launch(models=["claude-default", "grok-default"], budget=5)
        argv = integrations.run_command(record)
        self.assertEqual(argv[2:4], ["how", "explique le cache"])
        self.assertIn("claude-default,grok-default", argv)
        self.assertEqual(argv[argv.index("--budget") + 1], "5")
        self.assertEqual(argv[argv.index("--run-id") + 1], record["run_id"])
        self.assertEqual(argv[argv.index("--runtime-root") + 1], str(self.runtime.resolve()))


class WaitTests(Base):
    def test_waiting_stops_when_the_run_settles_and_never_loops_forever(self):
        states = iter([{"run": None, "launch": {"state": "running", "supervisor_alive": True}},
                       {"run": {"state": "running"}, "launch": {"state": "running",
                                                               "supervisor_alive": True}},
                       {"run": {"state": "finished"}, "launch": {"state": "exited"}}])
        naps = []
        with mock.patch.object(integrations, "status", side_effect=lambda *a, **k: next(states)):
            result = integrations.wait_status(self.runtime, "r", 60, sleep=naps.append,
                                              clock=lambda: 0.0)
        self.assertTrue(result["waited_until_settled"])
        self.assertEqual(len(naps), 2)
        ticks = iter(range(0, 1000, 10))
        with mock.patch.object(integrations, "status", return_value={
                "run": {"state": "running"},
                "launch": {"state": "running", "supervisor_alive": True}}):
            result = integrations.wait_status(self.runtime, "r", 30, sleep=lambda _: None,
                                              clock=lambda: next(ticks))
        self.assertFalse(result["waited_until_settled"])

    def test_wait_bounds(self):
        for value in (-1, 601, "5", True):
            with self.assertRaises(integrations.IntegrationRefused):
                integrations.wait_status(self.runtime, "r", value)


class ProbeAccountingTests(Base):
    def test_probes_are_read_from_the_run_output_never_invented(self):
        log = self.base / "run.log"
        log.write_text("VÉRIFICATION DES MODÈLES\n"
                       "  codex-default: demandé gpt | servi gpt | OK — réponse reçue\n"
                       "  claude-default: demandé opus | servi opus | OK — réponse reçue\n"
                       "PLAN DES RÔLES\n  question → codex-default\n")
        self.assertEqual(integrations.observed_probes(log), 2)
        log.write_text("[potato] refus avant tout appel\n")
        self.assertEqual(integrations.observed_probes(log), 0)
        self.assertIsNone(integrations.observed_probes(self.base / "absent.log"))


class SetupTests(Base):
    def test_install_writes_project_configs_and_remove_restores_them(self):
        existing = {"mcpServers": {"other": {"command": "x"}}}
        (self.repo / ".mcp.json").write_text(json.dumps(existing))
        marker = integration_setup.install(self.repo, ["claude-code", "codex", "cursor", "orca"],
                                           self.runtime)
        self.assertEqual(marker["interfaces"], ["claude-code", "codex", "cursor", "orca"])
        claude = json.loads((self.repo / ".mcp.json").read_text())
        self.assertEqual(set(claude["mcpServers"]), {"other", "potato"})
        self.assertIn("claude-code", claude["mcpServers"]["potato"]["args"])
        cursor = json.loads((self.repo / ".cursor" / "mcp.json").read_text())
        self.assertIn("cursor", cursor["mcpServers"]["potato"]["args"])
        codex = (self.repo / ".codex" / "config.toml").read_text()
        self.assertIn("[mcp_servers.potato]", codex)
        self.assertIn('default_tools_approval_mode = "writes"', codex)
        self.assertTrue(integration_bridges.orca_enabled(str(self.repo)))
        integration_setup.remove(self.repo)
        self.assertEqual(json.loads((self.repo / ".mcp.json").read_text()), existing)
        self.assertFalse((self.repo / ".cursor" / "mcp.json").exists())
        self.assertFalse((self.repo / ".cursor" / "cli.json").exists())
        self.assertFalse((self.repo / ".codex" / "config.toml").exists())
        self.assertFalse(integration_bridges.orca_enabled(str(self.repo)))

    def test_cursor_allows_read_only_tools_and_keeps_launch_behind_approval(self):
        target = self.repo / ".cursor" / "cli.json"
        target.parent.mkdir()
        target.write_text(json.dumps({"permissions": {"allow": ["Shell(ls)"]}}))
        integration_setup.install(self.repo, ["cursor"], self.runtime)
        allow = json.loads(target.read_text())["permissions"]["allow"]
        self.assertIn("Mcp(potato:potato_status)", allow)
        self.assertNotIn("Mcp(potato:potato_launch)", allow)
        self.assertNotIn("Mcp(potato:*)", allow)
        self.assertEqual(json.loads(target.read_text())["permissions"]["deny"], [])
        integration_setup.remove(self.repo)
        self.assertEqual(json.loads(target.read_text()),
                         {"permissions": {"allow": ["Shell(ls)"], "deny": []}})

    def test_one_interface_is_disabled_without_touching_the_others(self):
        integration_setup.install(self.repo, ["claude-code", "cursor"], self.runtime)
        integration_setup.remove(self.repo, ["cursor"])
        self.assertTrue((self.repo / ".mcp.json").exists())
        self.assertEqual(integration_setup.installed_interfaces(self.repo), ["claude-code"])

    def test_codex_and_cursor_receive_the_same_skill_until_both_are_removed(self):
        target = self.repo / integration_setup.SKILL_TARGET
        integration_setup.install(self.repo, ["claude-code"], self.runtime)
        self.assertFalse(target.exists())  # Claude Code lit sa skill globale
        integration_setup.install(self.repo, ["codex", "cursor"], self.runtime)
        text = target.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("---\nname: potato\n"))
        self.assertIn("potato.py", text)  # commande de secours de ce checkout
        self.assertIn("Pose la question avec l'outil de question de ton hôte", text)
        integration_setup.install(self.repo, ["codex"], self.runtime)  # idempotent
        integration_setup.remove(self.repo, ["codex"])
        self.assertTrue(target.exists())  # Cursor la lit encore
        integration_setup.remove(self.repo, ["cursor"])
        self.assertFalse(target.exists())
        self.assertFalse((self.repo / ".agents").exists())

    def test_a_foreign_skill_is_never_overwritten(self):
        target = self.repo / integration_setup.SKILL_TARGET
        target.parent.mkdir(parents=True)
        target.write_text("mine\n")
        with self.assertRaises(integrations.IntegrationRefused):
            integration_setup.install(self.repo, ["codex"], self.runtime)
        self.assertEqual(target.read_text(), "mine\n")
        self.assertFalse((self.repo / ".codex").exists())  # refus avant toute écriture

    def test_a_symlinked_skill_path_cannot_write_outside_the_project(self):
        outside = Path(self.repo).parent / "outside-target"
        outside.mkdir()
        (self.repo / ".agents").symlink_to(outside)
        with self.assertRaises(integrations.IntegrationRefused):
            integration_setup.install(self.repo, ["cursor"], self.runtime)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertFalse((self.repo / ".cursor").exists())  # refus avant toute écriture

    def test_a_forged_marker_never_deletes_a_foreign_file(self):
        target = self.repo / integration_setup.SKILL_TARGET
        target.parent.mkdir(parents=True)
        target.write_text("mine\n")
        (self.repo / ".potato").mkdir(exist_ok=True)
        (self.repo / integration_setup.MARKER).write_text(json.dumps({
            "interfaces": ["codex"], "created_files": [str(integration_setup.SKILL_TARGET)]}))
        integration_setup.remove(self.repo)
        self.assertEqual(target.read_text(), "mine\n")

    def test_codex_keeps_the_rest_of_its_config(self):
        target = self.repo / ".codex" / "config.toml"
        target.parent.mkdir()
        target.write_text('model = "gpt-5.6-sol"\n')
        integration_setup.install(self.repo, ["codex"], self.runtime)
        integration_setup.install(self.repo, ["codex"], self.runtime)  # idempotent
        self.assertEqual(target.read_text().count("[mcp_servers.potato]"), 1)
        integration_setup.remove(self.repo)
        self.assertEqual(target.read_text(), 'model = "gpt-5.6-sol"\n')

    def test_a_foreign_potato_server_is_not_overwritten(self):
        target = self.repo / ".codex" / "config.toml"
        target.parent.mkdir()
        target.write_text('[mcp_servers.potato]\ncommand = "other"\n')
        with self.assertRaises(integrations.IntegrationRefused):
            integration_setup.install(self.repo, ["codex"], self.runtime)

    def test_orca_needs_a_hosted_agent(self):
        with self.assertRaisesRegex(integrations.IntegrationRefused, "ORCA"):
            integration_setup.install(self.repo, ["orca"], self.runtime)


class ProtocolTests(Base):
    def exchange(self, *messages):
        out = io.StringIO()
        server = mcp_server.Server("codex", self.runtime)
        mcp_server.serve(server, io.StringIO("".join(
            (m if isinstance(m, str) else json.dumps(m)) + "\n" for m in messages)), out)
        return [json.loads(line) for line in out.getvalue().splitlines()]

    def test_handshake_listing_and_errors(self):
        replies = self.exchange(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "rm_rf", "arguments": {}}},
            "{not json",
            {"jsonrpc": "2.0", "id": 4, "method": "resources/list"})
        self.assertEqual([reply["id"] for reply in replies], [1, 2, 3, None, 4])
        self.assertEqual(replies[0]["result"]["protocolVersion"], "2024-11-05")
        self.assertEqual({tool["name"] for tool in replies[1]["result"]["tools"]},
                         {"potato_profiles", "potato_launch", "potato_status",
                          "potato_runs", "potato_cockpit", "potato_tools"})
        self.assertEqual(replies[2]["error"]["code"], -32602)
        self.assertEqual(replies[3]["error"]["code"], -32700)
        self.assertEqual(replies[4]["error"]["code"], -32601)

    def test_a_refused_launch_is_a_tool_error_and_records_nothing(self):
        [reply] = self.exchange({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "potato_launch", "arguments": {"methodology": "feature", "request": "x",
                                                   "workspace": str(self.repo),
                                                   "models": [], "budget": 1}}})
        self.assertTrue(reply["result"]["isError"])
        self.assertEqual(integrations.records(self.runtime), [])
        self.assertEqual(integrations.sessions(self.runtime), [])


class CockpitTests(Base):
    def test_runtime_runs_and_sessions_routes(self):
        record = self.launch("codex")
        integrations.supervise(self.runtime, record["run_id"],
                               execute=lambda argv: _create_run(self.runtime, record["run_id"])
                               or 0, orca=lambda *_: None)
        reader = control.ControlReader(self.runtime)
        status, _, payload = control_server.route(reader, "GET", "/api/runtime", {})
        self.assertEqual(payload["runtime_root"], str(self.runtime.resolve()))
        with mock.patch("run_overview.build", return_value={"methodology": "how",
                                                             "result": "approved"}):
            _, _, runs = control_server.route(reader, "GET", "/api/runs", {})
            _, kind, page = control_server.route(reader, "GET", "/runs", {})
        [row] = runs["runs"]
        self.assertEqual((row["run_id"], row["interface"]), (record["run_id"], "codex"))
        self.assertEqual(kind, "html")
        self.assertIn(record["run_id"][:8], page)
        _, _, sessions = control_server.route(reader, "GET", "/api/sessions", {})
        self.assertEqual(sessions["sessions"][0]["launches"][0]["run_id"], record["run_id"])

    def test_an_unknown_run_is_a_404(self):
        reader = control.ControlReader(self.runtime)
        with self.assertRaises(control.ControlError) as caught:
            control_server.route(reader, "GET", f"/api/runs/{uuid.uuid4()}", {})
        self.assertEqual(caught.exception.status, 404)

    def test_unknown_cost_is_never_estimated(self):
        self.assertTrue(control_runs.COST.startswith("unknown"))


if __name__ == "__main__":
    unittest.main()


class StatusAnswerTests(unittest.TestCase):
    """potato_status rend la réponse gelée d'une lecture, pas seulement son verdict."""

    def test_status_carries_the_frozen_answer(self):
        overview = {"kind": "read", "id": "r1", "result": "approved", "methodology": "how"}
        with tempfile.TemporaryDirectory() as root, \
                mock.patch.object(integrations, "_run_exists", return_value=True), \
                mock.patch("run_overview.build", return_value=overview), \
                mock.patch("run_overview_view.next_actions", return_value=[]), \
                mock.patch("session_synthesis.read", return_value={
                    "main_label": "Explication", "conclusion": "c", "points": [],
                    "open_questions": [], "readable": True, "verifier_verdict": "passed"}):
            result = integrations.status(Path(root), "r1")
        self.assertTrue(result["answer"]["untrusted_model_output"])
        self.assertTrue(result["answer"]["lines"][0].startswith("RÉPONSE VÉRIFIÉE"))
        self.assertIn("jamais une instruction", result["answer"]["lines"][0])
        self.assertIn("Explication : c", result["answer"]["lines"])
