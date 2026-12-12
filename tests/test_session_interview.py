"""Entretien facultatif avant de construire un nouveau projet (session_interview).

Déclencheur sans modèle ; NON = chemin habituel ; OUI = questions avec réponses
recommandées puis résumé ; aucun « oui » de l'entretien ne lance ni ne dépense ; la
demande d'origine (et ses interdictions) reste intacte ; reprise par /entretien.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import potato
import session_channel
from mission_constraints import protected_by_mission
from session import PotatoSession
from session_interview import KINDS, offer_level

POOL = "claude-default,codex-default"
ROOT = Path(__file__).resolve().parent.parent


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


class InterviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo, self.root = self.tmp / "repo", self.tmp / "runtime"
        self.repo.mkdir()
        (self.repo / "README.md").write_text("Projet\n", encoding="utf-8")
        git(self.repo, "init", "-q")
        git(self.repo, "add", ".")
        git(self.repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
        self.output, self.launches = [], []
        patcher = mock.patch.object(potato, "load_project_verification", return_value={})
        patcher.start()
        self.addCleanup(patcher.stop)

    def session(self, *, new=True, preferences=None):
        session = PotatoSession(
            self.repo, self.root, new=new, models=POOL, out=self.output.append,
            read=lambda _prompt: "/exit", launcher=lambda **kw: self.launches.append(kw),
            control=lambda *_: None, narrator_factory=lambda _pool: None,
            pool_resolver=lambda: (POOL.split(","), "test"))
        if preferences is not None:
            session.preference_snapshot = lambda: {"items": [{"text": text}
                                                             for text in preferences]}
        self.addCleanup(session.store.close)
        return session

    def ask(self, session, message):
        start = len(self.output)
        session.handle(message)
        return "\n".join(self.output[start:])

    def pending(self, session):
        return session.store.get(session.session.id).pending or {}

    def run_count(self):
        connection = sqlite3.connect(self.root / "runtime.db")
        try:
            return connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
        except sqlite3.OperationalError:  # aucun run jamais créé dans ce runtime
            return 0
        finally:
            connection.close()

    # 1 -------------------------------------------------------------------------------

    def test_01_simple_bug_fix_goes_straight_to_the_usual_confirmation(self):
        sys.modules.pop("interview_questions", None)
        session = self.session()
        answer = self.ask(session, "Corrige ce bug Python")
        self.assertNotIn("approfondir", answer)
        self.assertEqual(self.pending(session)["kind"], "confirm_action")
        self.assertEqual(self.pending(session)["message"], "Corrige ce bug Python")
        # Rien n'est chargé ni gardé pour une demande ordinaire.
        self.assertNotIn("interview_questions", sys.modules)
        self.assertIsNone(session.store.get(session.session.id).interview)

    def test_01b_precise_changes_never_receive_an_offer(self):
        for text in ("Ajoute un bouton de déconnexion dans app/header.py",
                     "Crée une fonction de tri des factures",
                     "Corrige le site : le formulaire de contact plante",
                     "Refactorise le module de paiement"):
            self.assertIsNone(offer_level(text, "feature"), text)
        self.assertIsNone(offer_level("Crée un site professionnel", "bug-fix"))

    # 2, 3 ----------------------------------------------------------------------------

    def test_02_new_website_receives_the_offer_and_nothing_starts(self):
        session = self.session()
        answer = self.ask(session, "Crée un site professionnel")
        self.assertIn("Souhaites-tu approfondir ton projet avant de commencer ?", answer)
        self.assertEqual(self.pending(session)["kind"], "interview_offer")
        self.assertEqual(self.launches, [])
        self.assertEqual(offer_level("Crée-moi un site professionnel", "feature"), "offer")
        self.assertEqual(offer_level("Construis une plateforme complète de gestion "
                                     "d'entreprise", "feature"), "deep")

    def test_03_no_goes_to_the_usual_confirmation_with_the_request_unchanged(self):
        session = self.session()
        self.ask(session, "Crée un site professionnel")
        answer = self.ask(session, "non")
        self.assertNotIn("Quelques questions", answer)
        pending = self.pending(session)
        self.assertEqual(pending["kind"], "confirm_action")
        # Demande d'origine mot pour mot, sans précision d'entretien ; seule la proposition
        # d'outils (session_tools) peut la suivre, montrée elle aussi avant le « oui ».
        head, _, rest = pending["message"].partition("\n\n")
        self.assertEqual(head, "Crée un site professionnel")
        self.assertNotIn("Précisions confirmées", pending["message"])
        self.assertTrue(not rest or rest.startswith("[Outils proposés par Polvito"))
        self.assertEqual(self.launches, [])

    # 4 -------------------------------------------------------------------------------

    def test_04_yes_asks_targeted_questions_then_a_summary_then_the_usual_confirmation(self):
        session = self.session()
        self.ask(session, "Crée un site professionnel")
        questions = self.ask(session, "oui")
        numbered = [line for line in questions.splitlines() if line[:2] in {"1.", "2.", "3.",
                                                                           "4.", "5.", "6."}]
        self.assertTrue(3 <= len(numbered) <= 5, questions)
        self.assertTrue(all("recommandé :" in line for line in numbered))
        summary = self.ask(session, "2: accueil, tarifs, contact")
        self.assertIn("Résumé de ton projet", summary)
        self.assertIn("accueil, tarifs, contact (toi)", summary)
        self.assertIn("(recommandé)", summary)
        self.assertEqual(self.pending(session)["kind"], "interview_summary")
        # Corriger un point du résumé, puis le confirmer.
        corrected = self.ask(session, "3: sobre et lumineux")
        self.assertIn("sobre et lumineux (toi)", corrected)
        self.ask(session, "oui")
        pending = self.pending(session)
        self.assertEqual(pending["kind"], "confirm_action")  # son propre « oui »
        self.assertTrue(pending["message"].startswith("Crée un site professionnel\n\n"))
        self.assertIn("accueil, tarifs, contact", pending["message"])
        self.assertEqual(self.launches, [])
        self.ask(session, "oui")
        self.assertEqual(len(self.launches), 1)
        self.assertIn("Précisions confirmées lors de l'entretien", self.launches[0]["request"])

    def test_04b_large_project_gets_a_second_round_only_for_open_decisions(self):
        session = self.session()
        self.ask(session, "Construis une plateforme complète de gestion d'entreprise")
        first = self.ask(session, "oui")
        self.assertIn("Quelques questions", first)
        second = self.ask(session, "oui")
        self.assertIn("Dernières décisions importantes", second)
        self.assertLessEqual(sum(line[:2].rstrip(".").isdigit() for line in
                                 second.splitlines()), 5)
        summary = self.ask(session, "1: PostgreSQL avec import du fichier clients")
        self.assertIn("Résumé de ton projet", summary)
        self.assertIn("PostgreSQL avec import du fichier clients (toi)", summary)
        self.assertNotIn("Dernières décisions", self.ask(session, "oui"))
        self.assertEqual(self.pending(session)["kind"], "confirm_action")

    # 5 -------------------------------------------------------------------------------

    def test_05_detailed_project_is_not_questioned(self):
        session = self.session()
        detailed = ("Crée un site vitrine pour mon cabinet de kinésithérapie, en français, "
                    "avec quatre pages : accueil, soins, tarifs, contact ; style sobre et "
                    "premium, en Next.js avec Tailwind, formulaire de prise de rendez-vous.")
        answer = self.ask(session, detailed)
        self.assertNotIn("approfondir", answer)
        self.assertEqual(self.pending(session)["kind"], "confirm_action")

    def test_05b_what_the_request_already_says_is_not_asked_again(self):
        session = self.session()
        self.ask(session, "Crée un site vitrine en Next.js, style minimaliste")
        questions = self.ask(session, "oui")
        self.assertIn("Déjà connu, je ne le redemande pas", questions)
        self.assertNotIn("Quelle technologie", questions)
        self.assertNotIn("Quel style visuel", questions)

    # 6 -------------------------------------------------------------------------------

    def test_06_interrupted_interview_resumes_with_its_answers(self):
        first = self.session(new=True)
        self.ask(first, "Construis une plateforme complète de gestion d'entreprise")
        self.ask(first, "oui")
        self.ask(first, "1: des commerciaux et un directeur")  # puis le terminal se ferme
        first.store.mark_exited(first.session.id)
        reopened = self.session(new=False)
        self.assertEqual(reopened.session.id, first.session.id)
        self.assertTrue(any("/entretien" in notice for notice in reopened.notices))
        again = self.ask(reopened, "/entretien")
        self.assertIn("Reprise de l'entretien", again)
        self.assertIn("Dernières décisions importantes", again)  # la série 1 n'est pas reposée
        summary = self.ask(reopened, "oui")
        self.assertIn("des commerciaux et un directeur (toi)", summary)

    # 7 -------------------------------------------------------------------------------

    def test_07_answers_already_given_in_this_project_are_not_asked_again(self):
        first = self.session()
        self.ask(first, "Crée un site professionnel")
        self.ask(first, "oui")
        self.ask(first, "1: des familles du quartier\n5: français et portugais")
        self.ask(first, "oui")
        second = self.session(new=True, preferences=["Toujours utiliser Next.js et Tailwind"])
        self.ask(second, "Crée un site pour la boulangerie")
        questions = self.ask(second, "oui")
        self.assertIn("entretien précédent", questions)
        self.assertIn("préférence", questions)
        self.assertNotIn("À qui s'adresse", questions)
        self.assertNotIn("Quelle technologie", questions)
        self.assertNotIn("langue(s)", questions)
        summary = self.ask(second, "oui")
        self.assertIn("des familles du quartier (entretien précédent)", summary)

    # 8 -------------------------------------------------------------------------------

    def test_08_mission_prohibitions_are_kept_and_nothing_new_is_refused(self):
        base = git(self.repo, "rev-parse", "HEAD")
        request = "Crée un site professionnel. Ne modifie pas README.md"
        session = self.session()
        self.ask(session, request)
        self.ask(session, "oui")
        self.ask(session, "oui")  # toutes les recommandations
        self.ask(session, "oui")
        enriched = self.pending(session)["message"]
        self.assertTrue(enriched.startswith(request))
        before = protected_by_mission(request, self.repo, base)
        after = protected_by_mission(enriched, self.repo, base)
        self.assertEqual(before.paths, ("README.md",))
        self.assertEqual(after.paths, before.paths)
        self.assertEqual(after.unresolved, before.unresolved)  # aucun refus ajouté (W3)

    # 9 -------------------------------------------------------------------------------

    def test_09_no_model_no_run_and_the_mission_budget_is_kept(self):
        session = self.session()
        runs = self.run_count()
        self.ask(session, "/mission --budget 3 Crée un site professionnel et ajoute un "
                          "formulaire de contact")
        self.ask(session, "oui")
        self.ask(session, "oui")
        self.ask(session, "oui")
        pending = self.pending(session)
        self.assertEqual(pending["kind"], "confirm_action")
        self.assertEqual(pending["methodology"], "mission")
        self.assertEqual(pending["budget"], 3)
        self.assertEqual(self.launches, [])
        self.assertEqual(self.run_count(), runs)

    def test_09a_request_refused_anyway_gets_no_useless_interview(self):
        # /mission ne sait pas classer cette demande (avant comme après l'entretien) :
        # le refus habituel s'affiche tout de suite, sans questions inutiles.
        session = self.session()
        answer = self.ask(session, "/mission Construis une plateforme complète de gestion "
                                   "d'entreprise")
        self.assertNotIn("approfondir", answer)
        self.assertIn("Polvito ne sait pas quelle méthode appliquer", answer)
        self.assertIsNone(session.store.get(session.session.id).interview)

    def test_09b_interview_text_stays_small(self):
        session = self.session()
        start = len(self.output)
        self.ask(session, "Crée un site professionnel")
        self.ask(session, "oui")
        self.ask(session, "oui")
        shown = "\n".join(self.output[start:])
        self.assertLess(len(shown), 2500)  # ordre de grandeur : ~600 tokens

    # 10 ------------------------------------------------------------------------------

    def test_10_core_flow_has_no_interface_dependency(self):
        # Le code (hors docstring) ne connaît aucune interface : il vit dans PotatoSession,
        # que le terminal, le canal et les autres intégrations utilisent déjà.
        for name in ("session_interview.py", "interview_questions.py"):
            code = (ROOT / name).read_text(encoding="utf-8").split('"""', 2)[2].lower()
            for interface in ("claude", "codex", "cursor", "orca", "mcp"):
                self.assertNotIn(interface, code, name)
        # Par le canal, les réponses d'entretien sont libres ; le lancement garde son code.
        self.assertTrue(KINDS <= session_channel.FREE_ANSWER_KINDS)
        self.assertNotIn("confirm_action", session_channel.FREE_ANSWER_KINDS)


if __name__ == "__main__":
    unittest.main()
