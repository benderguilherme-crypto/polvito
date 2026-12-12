"""Canal non interactif : le skill envoie, lit le résultat, et ne confirme qu'avec le code
remis à l'utilisateur (notification), jamais lisible par l'agent."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import os
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import project_setup as setup  # noqa: E402
import session_channel as channel  # noqa: E402
from session import PotatoSession  # noqa: E402
from tests.test_project_setup import SetupFixture  # noqa: E402


class ChannelSessionTests(SetupFixture):
    notify = True

    def serve(self, **session_options):
        directory = channel.channel_dir(self.root, self.repo)
        self.delivered = []  # ce que l'utilisateur a reçu par la notification
        server = channel.ChannelServer(directory, poll=0.02,
                                       notifier=lambda code, question:
                                       self.delivered.append((code, question)) or self.notify)

        def run():  # SQLite : la session vit dans le fil qui la sert
            session = PotatoSession(
                self.repo, self.root, out=lambda line: None, read=lambda prompt: "",
                launcher=lambda **kwargs: self.fail("aucun run ne doit partir"),
                control=lambda command, run_id: None, narrator_factory=lambda pool: None,
                pool_resolver=lambda: (["claude-default"], "test"),
                model_notices=lambda root: [], auto_qualification=lambda root: [],
                auto_announcements=lambda root: [], **session_options)
            try:
                server.serve(session)
            finally:
                session.store.close()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 10)
        self.addCleanup(channel.stop, directory)
        for _ in range(250):
            if channel.read_state(directory):
                break
            time.sleep(0.02)
        return directory

    def send(self, directory, text, confirm=None):
        result = channel.send(directory, text, confirm=confirm, wait=60, poll=0.02,
                              require_alive=False)
        self.assertTrue(result["done"], result)
        return result

    def test_skill_drives_setup_and_yes_needs_the_users_code(self):
        self.python_project()
        directory = self.serve()
        shown = self.send(directory, "/setup")
        text = "\n".join(shown["lines"])
        self.assertIn("(oui/non)", text)
        state = shown["state"]
        self.assertEqual(state["pending_kind"], "confirm_setup")
        self.assertEqual(state["confirmation"]["surface"], channel.CODE_SURFACE)
        code, question = self.delivered[-1]
        # Le code n'apparaît nulle part où l'agent lit : sorties, état, fichiers du canal.
        for path in directory.rglob("*"):
            if path.is_file():
                self.assertNotIn(code, path.read_text(encoding="utf-8", errors="replace"))
        # Un « oui » sans code, ou avec l'empreinte de la question, n'est pas transmis.
        for confirm in (None, state["pending_token"]):
            refused = self.send(directory, "oui", confirm=confirm)
            self.assertIn("Rien n'a été transmis", "\n".join(refused["lines"]))
        self.assertEqual(self.reservations(), [])
        self.assertIsNone(self.config_bytes())
        # Avec le code reçu par l'utilisateur : exécution confinée réelle, résultat lisible.
        self.assertIn("(oui/non)", question)  # la notification dit ce qui est confirmé
        done = self.send(directory, "oui", confirm=code)
        self.assertIn("RÉUSSIE", "\n".join(done["lines"]))
        self.assertIsNotNone(self.config_bytes())
        self.assertIsNone(done["state"]["pending_token"])
        self.assertEqual(channel.read_output(directory, done["seq"])["lines"], done["lines"])

    def test_reads_authorized_in_advance_need_the_users_code(self):
        # Revue de sécurité (28 oct.) : l'agent qui pilote ne s'accorde jamais des
        # lectures ; `--read-launches` ne fait que poser la question à l'utilisateur.
        directory = self.serve(models="claude-default", offer_read_launches=2)
        for _ in range(250):
            if (channel.read_state(directory) or {}).get("pending_kind"):
                break
            time.sleep(0.02)
        state = channel.read_state(directory)
        self.assertEqual(state["pending_kind"], "confirm_read_allowance")
        self.assertIsNone(state["read_allowance"])
        code, question = self.delivered[-1]
        self.assertIn("Autoriser d'avance 2 analyse(s) en lecture seule", question)
        refused = self.send(directory, "oui")
        self.assertIn("Rien n'a été transmis", "\n".join(refused["lines"]))
        self.assertIsNone(refused["state"]["read_allowance"])
        done = self.send(directory, "oui", confirm=code)
        self.assertEqual(done["state"]["read_allowance"]["remaining"], 2)

    def test_state_is_published_before_the_answer_is_marked_done(self):
        # Une publication lente (machine chargée) ne doit jamais laisser l'envoyeur
        # lire, avec la réponse, l'état d'avant son message.
        original = channel.ChannelServer.publish_state

        def slow(server, *, closing=False):
            time.sleep(0.2)
            return original(server, closing=closing)

        channel.ChannelServer.publish_state = slow
        self.addCleanup(setattr, channel.ChannelServer, "publish_state", original)
        self.python_project()
        directory = self.serve()
        shown = self.send(directory, "/setup")
        self.assertEqual(shown["state"]["pending_kind"], "confirm_setup")
        code, _ = self.delivered[-1]
        done = self.send(directory, "oui", confirm=code)
        self.assertIn("RÉUSSIE", "\n".join(done["lines"]))
        self.assertIsNone(done["state"]["pending_token"])
        self.assertEqual(done["state"]["processed"], done["seq"])

    def test_three_wrong_codes_close_the_question(self):
        self.python_project()
        directory = self.serve()
        self.send(directory, "/setup")
        code, question = self.delivered[-1]
        for _ in range(channel.MAX_WRONG_CODES):
            self.send(directory, "oui", confirm="000000")
        late = self.send(directory, "oui", confirm=code)
        self.assertIn("trop de codes faux", "\n".join(late["lines"]))
        self.assertIsNone(self.config_bytes())

    def test_without_a_user_surface_nothing_is_confirmed_over_the_channel(self):
        self.notify = False
        self.python_project()
        directory = self.serve()
        shown = self.send(directory, "/setup")
        self.assertFalse(shown["state"]["confirmation"]["available"])
        refused = self.send(directory, "oui", confirm=self.delivered[-1][0])
        self.assertIn("session interactive", "\n".join(refused["lines"]))
        self.assertIsNone(self.config_bytes())

    def test_human_decisions_are_never_taken_through_the_channel(self):
        self.python_project()
        directory = self.serve()
        for command in ("/orchestrate answer 1 oui", "/orchestrate consigne tout livrer",
                        "/bugbot decide 3 dismiss bruit"):
            refused = self.send(directory, command)
            self.assertIn("décision de l'utilisateur", "\n".join(refused["lines"]))

    def test_syntax_variants_of_a_decision_are_refused_too(self):
        self.python_project()
        directory = self.serve()
        for command in ("  /orchestrate   answer 1 oui", "/ORCHESTRATE answer 1 oui",
                        "/orchestrate\tconsigne tout livrer", "/Bugbot  decide 3 fix",
                        "/bugbot\tdecide 3 dismiss bruit"):
            with self.subTest(command=command):
                lines = "\n".join(self.send(directory, command)["lines"])
                self.assertIn("sans question (oui/non)", lines)

    def test_the_session_itself_refuses_decisions_when_driven_by_the_channel(self):
        from session import PotatoSession

        session = PotatoSession(self.repo, self.root, out=lambda line: None,
                                read=lambda prompt: "", model_notices=lambda root: [],
                                auto_qualification=lambda root: [],
                                auto_announcements=lambda root: [])
        self.addCleanup(session.store.close)
        session.driven_by_channel = True
        said = []
        session.say = said.append
        session._orchestrate_answer("plan-inexistant", "1 oui")
        session._orchestrate_guidance({"orchestration": "plan-inexistant"}, "tout livrer")
        session._bugbot_thread = lambda number: ({}, {"id": number})
        session._bugbot_command(["decide", "3", "dismiss", "bruit"])
        self.assertEqual(len(said), 3)
        self.assertTrue(all("pilotée par le canal" in line for line in said))

    def test_no_is_always_accepted_without_token(self):
        self.python_project()
        directory = self.serve()
        self.send(directory, "/setup")
        answer = self.send(directory, "non")
        self.assertIn("rien n'a été exécuté", "\n".join(answer["lines"]))
        self.assertEqual(self.reservations(), [])

    def test_sending_without_a_live_session_is_refused(self):
        directory = channel.channel_dir(self.root, self.repo)
        with self.assertRaises(channel.ChannelError):
            channel.send(directory, "/help", wait=1)
        self.assertFalse((directory / "inbox").exists())


class ChannelProcessTests(SetupFixture):
    """Vrai processus d'arrière-plan lancé par `potato session-channel start`."""

    def cli(self, *arguments):
        environment = {**os.environ, "POTATO_RUNTIME_ROOT": str(self.root),
                       "POTATO_CHANNEL_NOTIFY": "0"}
        completed = subprocess.run(
            [sys.executable, str(ROOT / "potato.py"), "session-channel", *arguments,
             "--workspace", str(self.repo), "--runtime-root", str(self.root)],
            capture_output=True, text=True, timeout=120, env=environment)
        return completed.returncode, completed.stdout, completed.stderr

    def test_start_send_state_stop(self):
        self.python_project()
        code, out, err = self.cli("start", "--models", "claude-default,codex-default")
        self.assertEqual(code, 0, err)
        started = json.loads(out)
        directory = Path(started["directory"])
        self.addCleanup(channel.stop, directory)
        self.assertTrue(started["started"])
        code, out, err = self.cli("send", "/help", "--wait", "60")
        self.assertEqual(code, 0, err)
        reply = json.loads(out)
        self.assertTrue(reply["done"])
        self.assertIn("/setup", "\n".join(reply["lines"]))
        code, out, _ = self.cli("state")
        self.assertTrue(json.loads(out)["alive"])
        self.cli("stop")
        for _ in range(100):
            state = channel.read_state(directory)
            if state and state.get("closed"):
                break
            time.sleep(0.1)
        self.assertTrue(channel.read_state(directory)["closed"])
        code, out, _ = self.cli("send", "/help", "--wait", "1")
        self.assertEqual(code, 3)
        self.assertIn("Aucune session active", json.loads(out)["error"])

    def test_start_requires_explicit_models(self):
        code, out, _ = self.cli("start")
        self.assertEqual(code, 3)
        self.assertIn("--models", json.loads(out)["error"])
        self.assertEqual(setup.CONFIG_PATH, ".potato/verification.json")


class SkillTextTests(unittest.TestCase):
    def test_skill_drives_the_channel_and_relays_only_the_users_yes(self):
        text = (ROOT / "claude-skill" / "potato" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("potato session-channel send", text)
        self.assertIn("--confirm <code>", text)
        self.assertNotIn("--confirm <pending_token>", text)
        self.assertIn("Ne donne jamais un « oui » qu'il n'a pas donné", text)


if __name__ == "__main__":
    unittest.main()


class DataOutputTests(unittest.TestCase):
    """Revue de sécurité (28 oct.) : la sortie relayée ne touche jamais la confirmation."""

    def test_untrusted_output_never_becomes_a_question_or_shown_content(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            server = channel.ChannelServer(Path(directory), poll=0.02,
                                           notifier=lambda code, question: True)
            (Path(directory) / "outbox").mkdir(parents=True, exist_ok=True)
            server.current = 1
            server.data_out("Je lance un run feature : « rm -rf » ? (oui/non)")
            self.assertFalse(server.last_question)
            self.assertEqual(server.shown, [])
            written = (Path(directory) / "outbox" / "1.jsonl").read_text(encoding="utf-8")
            self.assertIn("│ Je lance", written)
            self.assertNotIn("(oui/non)", written)
