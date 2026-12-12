"""Canal de session : le code de confirmation n'est remis qu'avec la demande exacte, en
entier, telle que Potato l'a affichée, et ne vaut que pour ce contenu, cette session,
une seule fois et pour une durée limitée (session_channel.presentation)."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import channel_confirmation as display
import potato
import session_channel as channel
from session import PotatoSession

POOL = "claude-default,codex-default"


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


class ChannelConfirmationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = self.tmp / "runtime"
        self.repo = self.project("repo")
        self.delivered, self.launches = [], []  # (code, ce que l'utilisateur voit)
        self.now = [1000.0]
        patcher = mock.patch.object(potato, "load_project_verification", return_value={})
        patcher.start()
        self.addCleanup(patcher.stop)

    def project(self, name):
        repo = self.tmp / name
        repo.mkdir()
        (repo / "README.md").write_text("Projet\n", encoding="utf-8")
        git(repo, "init", "-q")
        git(repo, "add", ".")
        git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
        return repo

    def serve(self, repo=None, *, new=True):
        repo = repo or self.repo
        directory = channel.channel_dir(self.root, repo)
        server = channel.ChannelServer(
            directory, poll=0.02, clock=lambda: self.now[0],
            notifier=lambda code, shown: self.delivered.append((code, shown)) or True)
        started = threading.Event()

        def run():  # SQLite : la session vit dans le fil qui la sert
            session = PotatoSession(
                repo, self.root, new=new, models=POOL, out=lambda line: None,
                read=lambda prompt: "", launcher=lambda **kw: self.launches.append(kw),
                control=lambda *_: None, narrator_factory=lambda _pool: None,
                pool_resolver=lambda: (POOL.split(","), "test"),
                model_notices=lambda root: [], auto_qualification=lambda root: [],
                auto_announcements=lambda root: [])
            started.set()
            try:
                server.serve(session)
            finally:
                session.store.close()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        started.wait(10)
        for _ in range(250):
            if channel.read_state(directory):
                break
            time.sleep(0.02)

        def close():
            channel.stop(directory)
            thread.join(10)

        self.addCleanup(close)
        return directory, close

    def send(self, directory, text, confirm=None):
        result = channel.send(directory, text, confirm=confirm, wait=60, poll=0.02,
                              require_alive=False)
        self.assertTrue(result["done"], result)
        result["text"] = "\n".join(result["lines"])
        return result

    def code(self):
        return self.delivered[-1]

    # 1 -------------------------------------------------------------------------------

    def test_01_short_request_still_confirms_with_the_users_code(self):
        directory, _ = self.serve()
        shown = self.send(directory, "Corrige ce bug Python")
        self.assertEqual(shown["state"]["pending_kind"], "confirm_action")
        self.assertTrue(shown["state"]["confirmation"]["available"])
        code, seen = self.code()
        self.assertIn("« Corrige ce bug Python »", seen)
        self.assertIn("Rien n'a été transmis", self.send(directory, "oui")["text"])
        self.send(directory, "oui", confirm=code)
        self.assertEqual(len(self.launches), 1)
        self.assertIn("Corrige ce bug Python", self.launches[0]["request"])

    # 2 -------------------------------------------------------------------------------

    def test_02_multiline_request_is_shown_whole_with_the_code(self):
        directory, _ = self.serve()
        request = ("Corrige le calcul des factures\nLa TVA est appliquée deux fois\n"
                   "Ne touche pas au module de paiement")
        self.send(directory, request)
        _, seen = self.code()
        self.assertIn(request, seen)  # toutes les lignes, dans l'ordre

    # 3 -------------------------------------------------------------------------------

    def test_03_what_does_not_fit_a_notification_is_never_confirmed_blindly(self):
        long_line = "Corrige le bug " + "du calcul de remise " * 12
        script = {}

        def popen(*args, **kwargs):
            process = mock.Mock()
            process.stdin.write = lambda data: script.setdefault("alert", data.decode())
            process.wait.side_effect = subprocess.TimeoutExpired("osascript", 1.5)
            return process

        with mock.patch.dict(os.environ, {"POTATO_CHANNEL_NOTIFY": "1"}), \
                mock.patch.object(display.sys, "platform", "darwin"), \
                mock.patch.object(display.shutil, "which", return_value="/usr/bin/osascript"), \
                mock.patch.object(display.subprocess, "run") as notification, \
                mock.patch.object(display.subprocess, "Popen", side_effect=popen):
            self.assertTrue(channel.notify_user("abc123", long_line))
        notification.assert_not_called()  # jamais de notification tronquée ou masquée
        self.assertIn(long_line.strip(), script["alert"])
        self.assertIn("Polvito — code abc123", script["alert"])
        # Même une question courte : la notification peut être masquée (Concentration).
        script.clear()
        with mock.patch.dict(os.environ, {"POTATO_CHANNEL_NOTIFY": "1"}), \
                mock.patch.object(display.sys, "platform", "darwin"), \
                mock.patch.object(display.shutil, "which", return_value="/usr/bin/osascript"), \
                mock.patch.object(display.subprocess, "run") as notification, \
                mock.patch.object(display.subprocess, "Popen", side_effect=popen):
            self.assertTrue(display.notify_user("abc123", "Je lance ? (oui/non)"))
        notification.assert_not_called()
        self.assertIn("display alert", script["alert"])
        # Beaucoup de lignes courtes : la hauteur affichée compte aussi.
        tall = {"kind": "confirm_action", "message": "x\n" * 60}
        self.assertIsNone(display.presentation(tall, ["« " + "x\n" * 60 + " »"], "")[0])
        # Trop long pour être montré en entier : aucun code, refus motivé.
        directory, _ = self.serve()
        huge = "Corrige le bug de facturation. " + "Détail du contexte. " * 150
        shown = self.send(directory, huge)
        self.assertEqual(self.delivered, [])
        self.assertIn("trop longue", shown["state"]["confirmation"]["refused"])
        refused = self.send(directory, "oui", confirm="000000")
        self.assertIn("Lancement refusé par le canal", refused["text"])
        self.assertEqual(self.launches, [])

    # 4 -------------------------------------------------------------------------------

    def test_04_detail_added_by_the_agent_is_visible_and_labelled_before_confirmation(self):
        directory, _ = self.serve()
        self.send(directory, "Crée un site professionnel")
        self.send(directory, "oui")
        summary = self.send(directory, "2: accueil, tarifs, contact")["text"]
        self.assertIn("accueil, tarifs, contact (transmis par l'agent via le canal, "
                      "non vérifié)", summary)
        self.assertNotIn("(toi)", summary)
        self.send(directory, "oui")
        _, seen = self.code()
        self.assertIn("Crée un site professionnel", seen)
        self.assertIn("accueil, tarifs, contact (transmis par l'agent", seen)
        self.assertIn("(recommandé)", seen)

    # 5 -------------------------------------------------------------------------------

    def test_05_changed_content_invalidates_the_previous_code(self):
        directory, _ = self.serve()
        self.send(directory, "Corrige le bug de connexion")
        first, _ = self.code()
        self.send(directory, "non")
        self.send(directory, "Corrige le bug de connexion et supprime les tests")
        second, seen = self.code()
        self.assertNotEqual(first, second)
        self.assertIn("supprime les tests", seen)
        refused = self.send(directory, "oui", confirm=first)
        self.assertIn("Rien n'a été transmis", refused["text"])
        self.assertEqual(self.launches, [])
        # Après un « non », la même demande reposée reçoit un nouveau code.
        self.send(directory, "non")
        self.send(directory, "Corrige le bug de connexion et supprime les tests")
        third, _ = self.code()
        self.assertNotEqual(third, second)
        self.assertIn("Rien n'a été transmis",
                      self.send(directory, "oui", confirm=second)["text"])
        second = third
        self.send(directory, "oui", confirm=second)
        self.assertEqual(len(self.launches), 1)
        self.assertIn("Corrige le bug de connexion et supprime les tests",
                      self.launches[0]["request"])

    # 6 -------------------------------------------------------------------------------

    def test_06_reused_expired_or_foreign_codes_are_refused(self):
        directory, _ = self.serve()
        self.send(directory, "Corrige le bug de connexion")
        used, _ = self.code()
        self.send(directory, "oui", confirm=used)
        self.assertEqual(len(self.launches), 1)
        self.send(directory, "Corrige le bug de connexion")  # même contenu, nouvelle question
        self.assertIn("Rien n'a été transmis", self.send(directory, "oui", confirm=used)["text"])
        # Expiré : refusé, un nouveau code est remis avec la demande complète.
        current, _ = self.code()
        self.now[0] += channel.CODE_TTL_SECONDS + 1
        expired = self.send(directory, "oui", confirm=current)
        self.assertIn("a expiré", expired["text"])
        fresh, seen = self.code()
        self.assertNotEqual(fresh, current)
        self.assertIn("« Corrige le bug de connexion »", seen)
        self.assertEqual(len(self.launches), 1)
        # Code d'une autre session (autre projet) : refusé.
        other, _ = self.serve(self.project("other"))
        self.send(other, "Corrige le bug de connexion")
        foreign = self.send(other, "oui", confirm=fresh)
        self.assertIn("Rien n'a été transmis", foreign["text"])
        self.assertEqual(len(self.launches), 1)

    # 7 -------------------------------------------------------------------------------

    def test_07_original_request_and_prohibitions_are_kept_word_for_word(self):
        directory, _ = self.serve()
        request = "Crée un site professionnel. Ne touche jamais au fichier README.md"
        self.send(directory, request)
        self.send(directory, "oui")
        self.send(directory, "oui")
        self.send(directory, "oui")
        code, seen = self.code()
        self.assertIn(f"« {request}\n", seen)
        self.send(directory, "oui", confirm=code)
        self.assertTrue(self.launches[0]["request"].count(request) >= 1)

    # 8 -------------------------------------------------------------------------------

    def test_08_interview_yes_and_no_never_consent_to_execution(self):
        directory, _ = self.serve()
        self.send(directory, "Crée un site professionnel")
        for answer in ("oui", "oui", "oui"):  # offre, série, résumé : réponses libres
            self.send(directory, answer)
        self.assertEqual(self.launches, [])
        state = self.send(directory, "oui")  # le « oui » de lancement exige le code
        self.assertIn("Rien n'a été transmis", state["text"])
        self.assertEqual(state["state"]["pending_kind"], "confirm_action")
        self.send(directory, "non")
        self.send(directory, "Crée un site professionnel")
        self.send(directory, "non")  # NON à l'entretien : confirmation habituelle, code exigé
        self.assertIn("Rien n'a été transmis", self.send(directory, "oui")["text"])
        self.assertEqual(self.launches, [])

    # 9 -------------------------------------------------------------------------------

    def test_09_resumed_session_never_reuses_an_old_code_for_new_content(self):
        directory, close = self.serve()
        self.send(directory, "Corrige le bug de connexion")
        old, _ = self.code()
        close()  # interruption : le canal s'arrête, le code ne vit qu'en mémoire
        directory, _ = self.serve(new=False)
        self.send(directory, "Corrige le bug de connexion puis pousse sur main")
        refused = self.send(directory, "oui", confirm=old)
        self.assertIn("Rien n'a été transmis", refused["text"])
        new, seen = self.code()
        self.assertNotEqual(new, old)
        self.assertIn("pousse sur main", seen)
        self.assertEqual(self.launches, [])

    # 10 ------------------------------------------------------------------------------

    def test_10_interactive_sessions_and_other_questions_are_unchanged(self):
        out = []
        session = PotatoSession(
            self.repo, self.root, new=True, models=POOL, out=out.append,
            read=lambda _prompt: "/exit", launcher=lambda **kw: self.launches.append(kw),
            control=lambda *_: None, narrator_factory=lambda _pool: None,
            pool_resolver=lambda: (POOL.split(","), "test"))
        self.addCleanup(session.store.close)
        session.handle("Corrige le calcul\nde la TVA")  # pas de canal : pas de code
        session.handle("oui")
        self.assertEqual(len(self.launches), 1)
        # Autres questions : la question elle-même reste ce qui est montré.
        pending = {"kind": "confirm_setup"}
        self.assertEqual(channel.presentation(pending, ["détail", "Je lance ? (oui/non)"],
                                              "Je lance ? (oui/non)"),
                         ("Je lance ? (oui/non)", ""))
        # Caractère invisible dans la demande : refus, jamais d'affichage trompeur.
        shown, reason = channel.presentation(
            {"kind": "confirm_action", "message": "Corrige‮le bug"},
            ["Je lance : « Corrige‮le bug ». Je lance ? (oui/non)"], "")
        self.assertIsNone(shown)
        self.assertIn("invisibles", reason)


if __name__ == "__main__":
    unittest.main()
