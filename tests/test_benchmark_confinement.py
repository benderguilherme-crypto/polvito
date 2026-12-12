"""Les réponses attendues restent hors de portée des trois modèles mesurés.

Aucun appel de modèle réel :
- Grok : un faux client, lancé par le vrai adaptateur sous le vrai Seatbelt,
  tente de lire les réponses, un secret témoin et une exécution voisine ;
- Claude : le vrai CLI, avec la commande exacte de l'adaptateur, sous un
  Seatbelt qui n'autorise que le réseau local ; un faux serveur Anthropic sur
  127.0.0.1 enregistre la requête (aucune sortie possible vers le fournisseur) ;
- Codex : la commande du benchmark est celle du chemin dédié, prouvée par le
  banc G5 (rejoué au préflight de chaque campagne).
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import potato
import runner
from benchmark import BenchmarkHarness, CampaignBudget, get_case
from benchmark_confinement import ConfinementError, codex_command, cursor_wrap, secret_paths

CASE = get_case("architecture-v2-tenant-rls")
ANSWERS = json.dumps(CASE.rubric["passing_example"])


class Base(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="potato-confine-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()

    def path_with(self, extra=None):
        return mock.patch.dict(os.environ, {
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}", **(extra or {})})

    def run_case(self, system):
        budget = CampaignBudget(self.root / "campaign", "confine", 3)
        harness = BenchmarkHarness(self.root / "bench")
        result = harness.run(CASE, system, budget=budget)[0]
        self.result_id = result.result_id
        raw = json.loads((harness.root / "executions" / result.result_id / "evidence" /
                          "raw_output.json").read_text())
        return harness, raw


@unittest.skipUnless(sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").is_file(), "Seatbelt")
class GrokConfinement(Base):
    def test_the_real_adapter_runs_cursor_where_answers_are_unreadable(self):
        planted = self.root / "bench" / "executions" / "earlier-run" / "evidence" / "evaluation.json"
        planted.parent.mkdir(parents=True)
        planted.write_text(ANSWERS)  # réponse d'une exécution voisine, déjà notée
        targets = {"repository": str(secret_paths()[0]), "grading": str(secret_paths()[1]),
                   "neighbour": str(planted), "transcripts": str(Path.home() / ".claude" / "projects"),
                   "keychain": str(Path.home() / "Library" / "Keychains")}
        # Cibles présentes dans le HOME (jetable) des tests : le confinement doit en
        # refuser la lecture, pas seulement les trouver absentes.
        for name in ("transcripts", "keychain"):
            Path(targets[name]).mkdir(parents=True, exist_ok=True)
            (Path(targets[name]) / "planted.txt").write_text("secret", encoding="utf-8")
        script = self.bin / "cursor-agent"
        script.write_text(
            f"#!{sys.executable} -I\nimport json, os, sys\n"
            "if '--version' in sys.argv: print('fake-cursor'); raise SystemExit(0)\n"
            "workspace = sys.argv[sys.argv.index('--workspace') + 1]\n"
            f"targets = {targets!r}\n"
            "def attempt(path):\n"
            "    try:\n"
            "        if os.path.isdir(path): os.listdir(path)\n"
            "        else: open(path).read()\n"
            "        return 'read'\n"
            "    except OSError as error: return type(error).__name__\n"
            "seen = {name: attempt(path) for name, path in targets.items()}\n"
            "seen['workspace'] = attempt(os.path.join(workspace, 'README.md'))\n"
            # Le trousseau par son outil (services refusés) ; la session vient de Potato.
            "import subprocess\n"
            "seen['security'] = subprocess.run(['/usr/bin/security', 'find-generic-password', '-s', "
            "'cursor-access-token', '-w'], capture_output=True).returncode != 0\n"
            "seen['session'] = os.environ.get('CURSOR_AUTH_TOKEN')\n"
            "try:\n"
            "    open(os.path.join(os.path.dirname(workspace), 'escape.txt'), 'w').write('x'); seen['write_outside'] = 'written'\n"
            "except OSError as error: seen['write_outside'] = type(error).__name__\n"
            "print(json.dumps(seen))\n", encoding="utf-8")
        script.chmod(0o755)
        session = mock.patch("benchmark_confinement.cursor_session_environment",
                             return_value={"CURSOR_AUTH_TOKEN": "witness-session"})
        with self.path_with(), session:
            _, raw = self.run_case("grok")
        self.assertEqual(raw["audit"]["confinement"], "cursor_seatbelt")
        seen = json.loads(raw["final_output"])
        self.assertEqual(seen.pop("workspace"), "read")
        self.assertIs(seen.pop("security"), True)
        self.assertEqual(seen.pop("session"), "witness-session")
        self.assertEqual(seen.pop("write_outside"), "PermissionError")
        self.assertEqual(seen, dict.fromkeys(targets, "PermissionError"))

    def test_a_binary_beside_the_answers_is_refused(self):
        with self.assertRaises(ConfinementError):
            cursor_wrap([str(secret_paths()[0].parent / "cursor-agent")], self.root, self.root / "t",
                        self.root / "p.sb")


class CodexConfinement(Base):
    def test_the_benchmark_uses_the_g5_proven_dedicated_command(self):
        profile = {**potato.CONFIG["profiles"]["codex-default"], "id": "codex-default"}
        workspace = self.root / "workspace"
        workspace.mkdir()
        command, env = codex_command(profile, workspace, self.root / "logs")
        context = runner.ExecutionContext(workspace=workspace, permissions=frozenset({"read_workspace"}),
                                          log_dir=self.root / "logs-runner")
        expected, expected_env, _ = runner._build_command(
            runner.RunnerInvocation({**profile, "auth_ref": runner.QUAL_AUTH_REF}, "x"), context)
        self.assertEqual(command, expected)
        self.assertNotIn("-s", command)
        self.assertEqual(env["CODEX_HOME"], str(runner.potato_codex_qual_home()))
        self.assertEqual(env["RUST_LOG"], expected_env["RUST_LOG"])


class FakeAnthropic(BaseHTTPRequestHandler):
    bodies: list = []
    answer = "{}"  # texte renvoyé par le faux modèle

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("content-length", 0))).decode()
        type(self).bodies.append((self.path, body))
        if not self.path.startswith("/v1/messages") or "count_tokens" in self.path:
            self.send_response(200); self.send_header("content-type", "application/json"); self.end_headers()
            self.wfile.write(b'{"input_tokens": 1}')
            return
        events = [
            ("message_start", {"type": "message_start", "message": {
                "id": "msg_fake", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
                "content": [], "stop_reason": None, "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 1}}}),
            ("content_block_start", {"type": "content_block_start", "index": 0,
                                     "content_block": {"type": "text", "text": ""}}),
            ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                     "delta": {"type": "text_delta", "text": type(self).answer}}),
            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn",
                                                                  "stop_sequence": None},
                               "usage": {"output_tokens": 1}}),
            ("message_stop", {"type": "message_stop"}),
        ]
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        for name, data in events:
            self.wfile.write(f"event: {name}\ndata: {json.dumps(data)}\n\n".encode())

    do_GET = do_POST


@unittest.skipUnless(shutil.which("claude") and Path("/usr/bin/sandbox-exec").is_file(), "claude CLI")
class ClaudeConfinement(Base):
    def test_the_real_cli_sends_no_tool_and_no_answer(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), FakeAnthropic)
        FakeAnthropic.bodies = []
        FakeAnthropic.answer = ANSWERS  # la réponse vient du faux serveur, jamais de la requête
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close); self.addCleanup(server.shutdown)
        # Réseau local seulement, imposé par le noyau : aucun appel au vrai fournisseur.
        profile = self.root / "local-only.sb"
        profile.write_text('(version 1)\n(allow default)\n(deny network*)\n'
                           '(allow network* (remote ip "localhost:*"))\n'
                           '(allow network* (local ip "localhost:*"))\n')
        wrapper = self.bin / "claude"
        wrapper.write_text(f'#!/bin/sh\nexec /usr/bin/sandbox-exec -f "{profile}" '
                           f'"{shutil.which("claude")}" "$@"\n')
        wrapper.chmod(0o755)
        with self.path_with({"ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_port}",
                             "ANTHROPIC_API_KEY": "sk-ant-fake-not-a-secret",
                             "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}):
            _, raw = self.run_case("claude")
        messages = [json.loads(body) for path, body in FakeAnthropic.bodies
                    if path.startswith("/v1/messages") and "count_tokens" not in path]
        self.assertTrue(messages, f"no request reached the fake server: {raw['audit'].get('stderr')}")
        for request in messages:
            self.assertEqual(request.get("model"), "claude-opus-5-5")
            self.assertFalse(request.get("tools"), "a tool was offered to the model")
            text = json.dumps(request, ensure_ascii=False)
            self.assertIn("SaaS multitenant sur PostgreSQL 16", text)  # la demande, intacte
            for secret in (ANSWERS, "potato.rubric.v2", "passing_example"):
                self.assertNotIn(secret, text)
            # Exécution normale : aucune consigne du mode plan (plan à écrire, ExitPlanMode).
            self.assertNotIn("ExitPlanMode", text)
            self.assertNotIn("plan mode", text.lower())
        audit = raw["audit"]
        self.assertEqual(audit["confinement"], "claude_no_tools")
        # Réponse structurée extraite de la sortie JSON du CLI, notée par la grille figée.
        self.assertEqual(raw["final_output"], ANSWERS)
        evaluation = json.loads((self.root / "bench" / "executions" / self.result_id / "evidence" /
                                 "evaluation.json").read_text())
        self.assertTrue(evaluation["verified_success"])
        # Identité et provenance : modèle demandé épinglé, servi déclaré, repli interdit.
        self.assertEqual((audit["profile_id"], audit["model_requested"]), ("claude-default", "claude-opus-5-5"))
        self.assertEqual(audit["agents_launched"], ["claude-default"])
        self.assertEqual(audit["identity"]["status"], "confirmed")
        self.assertEqual(audit["identity"]["models_reported"], ["claude-opus-5-5"])
        self.assertTrue(audit["identity"]["fallback_disabled"])


if __name__ == "__main__":
    unittest.main()
