"""Parcours réel Potato simulé et frontières HTTP privées de la conversation."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import hashlib
import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from chat_demo import DemoBackend, create_project, profiles
from chat_engine import ChatError, Conversation
from chat_server import ChatServer


class ConversationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="potato-chat-test-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = create_project(self.root)

    def chat(self, **kwargs):
        return Conversation(self.source, self.root / "runtime", backend=DemoBackend(0), **kwargs)

    def finish(self, chat, state):
        chat.confirm(state["plan"]["id"], True)
        chat.worker.join(20)
        self.assertFalse(chat.worker.is_alive())
        self.assertEqual(chat.snapshot()["phase"], "finished", (chat.runtime / "chat-events.jsonl").read_text())
        return chat.snapshot()

    def test_free_selection_and_existing_independence_for_two_three_five_and_seven(self):
        for count in (2, 3, 5, 7):
            with self.subTest(count=count):
                catalog = profiles(count)
                catalog["incompatible"] = {**profiles(1)["demo-1"], "id": "incompatible",
                    "capabilities": {"read_workspace": "rejected", "structured_output": "untested"}}
                chat = self.chat(profiles=catalog)
                state = chat.message("Analyse mon projet et trouve les problèmes importants.", list(catalog), ["."])
                self.assertNotIn("incompatible", state["plan"]["used"])
                plan = chat.pending["roles"]
                self.assertNotIn(plan.verifier, (*plan.producers, plan.synthesizer))
                # Un éventuel appel réel rendrait ce test immédiatement rouge.
                with patch("runner.start", side_effect=AssertionError("Appel réel interdit")):
                    state = self.finish(chat, state)
                used = {step["profile"] for step in state["steps"]}
                self.assertEqual(used, set(plan.used))
                self.assertIn("receipt.py:4", state["messages"][-1]["text"])
                self.assertIn("Aucune validation par une IA réelle", state["messages"][-1]["text"])

    def test_one_model_is_selectable_but_cannot_certify_itself(self):
        chat = self.chat()
        state = chat.message("Analyse mon projet.", ["demo-1"], ["."])
        self.assertEqual(state["phase"], "blocked")
        self.assertIn("indépendante", state["messages"][-1]["text"])
        self.assertIsNone(chat.worker)

    def test_aliases_cannot_bypass_independence(self):
        catalog = profiles(2)
        catalog["demo-2"]["model"] = catalog["demo-1"]["model"]
        state = self.chat(profiles=catalog).message("Analyse mon projet.", list(catalog), ["."])
        self.assertEqual(state["phase"], "blocked")

    def test_local_source_bytes_are_delivered_and_origin_is_unchanged(self):
        (self.source / "untracked.py").write_text("LOCAL = 42\n")
        (self.source / "receipt.py").write_text((self.source / "receipt.py").read_text() + "# Local edit\n")
        before = {p.name: p.read_bytes() for p in self.source.iterdir() if p.is_file()}
        chat = self.chat()
        state = self.finish(chat, chat.message("Analyse mon projet.", ["demo-1", "demo-2"], ["receipt.py", "untracked.py"]))
        records = [json.loads(line) for line in (chat.runtime / "chat-events.jsonl").read_text().splitlines()]
        calls = [r["data"] for r in records if r["kind"] == "call_started"]
        self.assertGreaterEqual(len(calls), 4)
        for call in calls:
            self.assertEqual({f["path"] for f in call["files"]}, {"receipt.py", "untracked.py"})
            for item in call["files"]:
                self.assertEqual(item["sha256"], hashlib.sha256(before[item["path"]]).hexdigest())
        self.assertNotIn("demo-secret-never-send", (chat.runtime / "chat-events.jsonl").read_text())
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.source.iterdir() if p.is_file()})
        self.assertEqual(state["source_count"], 2)

    def test_confirmation_is_explicit_single_use_and_bound_to_latest_plan(self):
        chat = self.chat()
        old = chat.message("Analyse mon projet.", ["demo-1", "demo-2"], ["."])
        new = chat.message("Analyse les risques du projet.", ["demo-2", "demo-3"], ["receipt.py"])
        with self.assertRaises(ChatError):
            chat.confirm(old["plan"]["id"], True)
        with self.assertRaises(ChatError):
            chat.confirm(new["plan"]["id"], False)
        self.assertIsNone(chat.worker)
        self.finish(chat, new)
        with self.assertRaises(ChatError):
            chat.confirm(new["plan"]["id"], True)

    def test_live_calls_need_an_additional_explicit_confirmation(self):
        chat = self.chat(demo=False, profiles=profiles(2))
        state = chat.message("Analyse mon projet.", ["demo-1", "demo-2"], ["."])
        with self.assertRaises(ChatError):
            chat.confirm(state["plan"]["id"], True)
        self.assertIsNone(chat.worker)

    def test_scope_escape_and_unknown_models_are_rejected(self):
        chat = self.chat()
        for paths in (["../"], ["/tmp"], [], ["x\0y"]):
            with self.subTest(paths=paths), self.assertRaises(ChatError):
                chat.message("Analyse mon projet.", ["demo-1", "demo-2"], paths)
        with self.assertRaises(ChatError):
            chat.message("Analyse mon projet.", ["foreign"], ["."])

    def test_empty_scope_fails_without_fallback_or_provider_call(self):
        chat = self.chat()
        state = chat.message("Analyse mon projet.", ["demo-1", "demo-2"], ["missing.py"])
        chat.confirm(state["plan"]["id"], True)
        chat.worker.join(10)
        self.assertEqual(chat.snapshot()["phase"], "blocked")
        self.assertFalse(chat.snapshot()["steps"])

    def test_natural_greeting_write_refusal_and_result_followup(self):
        chat = self.chat()
        for text in ("Bonjour", "Corrige le bug."):
            self.assertIsNone(chat.message(text, ["demo-1", "demo-2"], ["."])["plan"])
        self.finish(chat, chat.message("Analyse mon projet.", ["demo-1", "demo-2"], ["."]))
        state = chat.message("Résume le résultat", [], ["."])
        self.assertIn("panier vide", state["messages"][-1]["text"])


class LocalHTTPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="potato-chat-http-")
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.chat = Conversation(create_project(root), root / "runtime", backend=DemoBackend(0))
        self.server = ChatServer(self.chat)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.close)
        self.cookie = None

    def close(self):
        self.server.shutdown()
        self.thread.join(3)
        self.server.server_close()

    def request(self, path, data=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        all_headers = {"Origin": self.server.origin, "Content-Type": "application/json"}
        if self.cookie:
            all_headers["Cookie"] = self.cookie
        all_headers.update(headers or {})
        connection.request("POST" if data is not None else "GET", path,
                           json.dumps(data) if data is not None else None, all_headers)
        response = connection.getresponse()
        result = response.status, dict(response.getheaders()), response.read()
        connection.close()
        return result

    def authenticate(self):
        code, headers, _ = self.request("/api/access", {"token": self.server.access_token})
        self.assertEqual(code, 200)
        self.cookie = headers["Set-Cookie"].split(";", 1)[0]
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("SameSite=Strict", headers["Set-Cookie"])

    def test_loopback_only_and_no_unauthenticated_state_or_logs(self):
        with self.assertRaises(ValueError):
            ChatServer(self.chat, host="0.0.0.0")
        for path in ("/api/state", "/api/log"):
            self.assertEqual(self.request(path)[0], 401)
        code, headers, html = self.request("/")
        self.assertEqual(code, 200)
        self.assertNotIn(self.server.access_token.encode(), html)
        self.assertNotIn(str(self.chat.workspace).encode(), html)
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])

    def test_host_origin_cookie_and_body_security(self):
        self.assertEqual(self.request("/", headers={"Host": "evil.example"})[0], 421)
        self.assertEqual(self.request("/api/access", {"token": "wrong"})[0], 401)
        self.assertEqual(self.request("/api/access", {"token": self.server.access_token},
                                      {"Origin": "https://evil.example"})[0], 403)
        self.authenticate()
        self.assertEqual(self.request("/api/state")[0], 200)
        self.assertEqual(self.request("/api/message", {"text": "hi"}, {"Origin": "null"})[0], 403)
        self.assertEqual(self.request("/api/message", {"text": "x" * 40000})[0], 413)
        self.assertEqual(self.request("/../chat_engine.py")[0], 404)
        self.assertEqual(self.request("/api/state?token=anything")[0], 400)

    def test_http_dialogue_reaches_real_coordinator_and_separate_log(self):
        self.authenticate()
        code, _, body = self.request("/api/message", {"text": "Analyse mon projet.",
            "models": ["demo-1", "demo-2", "demo-3"], "paths": ["."]})
        self.assertEqual(code, 200)
        state = json.loads(body)
        code, _, _ = self.request("/api/confirm", {"plan_id": state["plan"]["id"], "consent": True})
        self.assertEqual(code, 200)
        self.chat.worker.join(20)
        state = json.loads(self.request("/api/state")[2])
        self.assertEqual(state["phase"], "finished")
        self.assertIn("receipt.py:4", state["messages"][-1]["text"])
        code, headers, log = self.request("/api/log")
        self.assertEqual(code, 200)
        self.assertIn("attachment", headers["Content-Disposition"])
        self.assertIn(b"sha256", log)
        self.assertNotIn(self.server.access_token.encode(), log)

    def test_service_stop_is_authenticated_and_refused_during_execution(self):
        self.assertEqual(self.request("/api/stop", {})[0], 401)
        self.authenticate()
        from unittest.mock import Mock
        self.chat.worker = Mock()
        self.chat.worker.is_alive.return_value = True
        self.assertEqual(self.request("/api/stop", {})[0], 409)
        self.chat.worker = None
        self.assertEqual(self.request("/api/stop", {})[0], 200)
        self.thread.join(3)
        self.assertFalse(self.thread.is_alive())


if __name__ == "__main__":
    unittest.main()
