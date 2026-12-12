"""Mise en service de l'entretien : la confirmation montre aussi le contexte repris d'un
run précédent (et rien n'est ajouté après le « oui ») ; les interdictions d'une demande
restent protégées sans trou (fichier de test, nom introuvable, dossier nommé)."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import potato
import session_channel as channel
from mission_constraints import _TEST_HARNESS, protected_by_mission
from session import PotatoSession
from tests.test_approval_reliability import project
from tests.test_verification_repair import git

POOL = "claude-default,codex-default"
FACTS = {"request": "Ajoute la page de contact", "state": "completed", "result": "approved",
         "writer": True, "delivery": "applied",
         "files": {"created": ["contact.html"], "modified": [], "deleted": []},
         "synthesis": {"conclusion": "La page de contact existe et ses tests passent."}}


class ProhibitionGaps(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.repo, _ = project(Path(self.directory.name))
        (self.repo / "legacy").mkdir()
        (self.repo / "legacy" / "old.py").write_text("OLD = 1\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "legacy")
        self.base = git(self.repo, "rev-parse", "HEAD")

    def test_protecting_one_test_file_also_protects_the_test_harness(self):
        found = protected_by_mission("Ajoute slug() sans modifier tests/test_app.py.",
                                     self.repo, self.base)
        self.assertIn("tests/test_app.py", found.paths)
        self.assertIn("conftest.py", found.paths)  # sinon : contourné sans toucher au test

    def test_an_unknown_name_beside_a_known_one_still_fails_closed(self):
        for mission in ("Ajoute slug() sans modifier app stats_v2.",
                        "Ajoute slug() sans modifier app.py absent.py."):
            with self.subTest(mission=mission):
                found = protected_by_mission(mission, self.repo, self.base)
                self.assertTrue(found.unresolved, found)

    def test_a_named_directory_also_protects_files_created_inside(self):
        found = protected_by_mission("Ajoute slug() sans toucher le dossier legacy.",
                                     self.repo, self.base)
        self.assertIn("legacy/old.py", found.paths)
        self.assertIn("legacy/**", found.paths)
        self.assertEqual(found.unresolved, ())


class ResumedContextIsConfirmed(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo, _ = project(self.tmp)
        self.root, self.output, self.launches = self.tmp / "runtime", [], []
        patcher = mock.patch.object(potato, "load_project_verification", return_value={})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.session = PotatoSession(
            self.repo, self.root, new=True, models=POOL, out=self.output.append,
            read=lambda _prompt: "/exit", launcher=lambda **kw: self.launches.append(kw),
            control=lambda *_: None, narrator_factory=lambda _pool: None,
            pool_resolver=lambda: (POOL.split(","), "test"))
        self.addCleanup(self.session.store.close)
        self.facts = dict(FACTS)
        self.session._facts = lambda run_id: dict(self.facts)
        self.session.store.set_last_run(self.session.session.id, "a" * 32)

    def ask(self, message):
        start = len(self.output)
        self.session.handle(message)
        return "\n".join(self.output[start:])

    def pending(self):
        return self.session.store.get(self.session.session.id).pending or {}

    def test_the_question_shows_the_exact_request_including_the_previous_run_context(self):
        question = self.ask("/how comment le lien de contact est-il construit ?")
        pending = self.pending()
        self.assertEqual(pending["kind"], "confirm_action")
        self.assertIn("[Contexte vérifié", pending["request"])
        self.assertIn(pending["request"], question)  # mot pour mot, contexte compris
        self.assertIn("La page de contact existe et ses tests passent.", question)
        shown, reason = channel.presentation(pending, question.split("\n"), "")
        self.assertEqual(reason, "")
        self.assertIn(pending["request"], shown)

    def test_context_changed_after_the_yes_is_never_launched_silently(self):
        self.ask("/how comment le lien de contact est-il construit ?")
        self.facts["synthesis"] = {"conclusion": "Autre conclusion apparue après le oui."}
        answer = self.ask("oui")
        self.assertEqual(self.launches, [])
        self.assertIn("Rien n'a été lancé", answer)

    def test_the_channel_refuses_a_display_without_the_context_that_would_be_sent(self):
        pending = {"kind": "confirm_action", "message": "Ajoute un lien",
                   "request": "Ajoute un lien\n\n[Contexte vérifié, informatif]\n- x"}
        shown, reason = channel.presentation(
            pending, ["Je lance : « Ajoute un lien ». Je lance ? (oui/non)"], "")
        self.assertIsNone(shown)
        self.assertTrue(reason)


class SkillText(unittest.TestCase):
    def test_the_claude_skill_relays_the_interview_and_never_answers_it(self):
        text = (Path(__file__).resolve().parents[1] / "claude-skill" / "potato"
                / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("**Entretien.**", text)
        self.assertIn("interview_round", text)
        self.assertIn("Ne réponds jamais à sa place", text)
        self.assertIn("transmis par l'agent via le canal, non vérifié", text)


if __name__ == "__main__":
    unittest.main()
