"""/arena --implementations dans `potato session`, par la vraie CLI
`potato arena-implementations` (en processus) ; application par le vrai `potato apply`
(processus enfant) ; rédacteurs et juge scriptés."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import unittest
from unittest import mock

import potato
from admission import AdmittedRunner
from implementations_command import run_implementations_command
from implementations_fixtures import (REGEX, SPLIT, Agents, ImplementationsFixture, favour,
                                      git)
from session import PotatoSession


class SessionCompetingTests(ImplementationsFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.output = []
        self.agents = Agents({"writer-a": REGEX, "writer-b": SPLIT},
                             judge=favour("variant-regex"))
        for patcher in (
                mock.patch.object(potato, "_admitted_runner",
                                  lambda root, **_: AdmittedRunner(root, backend=self.agents)),
                mock.patch("model_probe.probe_profile", self.ok_probe)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def launcher(self, arguments, on_interrupt=None):
        with mock.patch("builtins.print"):
            try:
                run_implementations_command([*arguments, "--runtime-root", str(self.runtime)])
            except SystemExit as stop:
                if stop.code not in (0, None, 4):
                    raise
        return 0

    def session(self):
        session = PotatoSession(
            self.repo, self.runtime, models=self.models, out=self.output.append,
            read=lambda _prompt: "/exit", launcher=lambda **_: self.fail("generic launch"),
            control=lambda command_, run_id: None, narrator_factory=lambda pool: None,
            pool_resolver=lambda: self.fail("pool"), model_notices=lambda _root: [],
            auto_qualification=lambda _root: [], auto_announcements=lambda _root: [],
            pool_describer=lambda pool: list(pool))
        session.competing_launcher = self.launcher
        self.addCleanup(session.store.close)
        return session

    def say(self, session, message):
        start = len(self.output)
        session.handle(message)
        return "\n".join(self.output[start:])

    def test_prepare_run_apply_commit_then_reopen_without_any_model(self):
        session = self.session()
        asked = self.say(session, f"/arena --implementations 2 --budget 8 Ajoute slug()")
        self.assertIn("Je prépare ? (oui/non)", asked)
        self.assertEqual(self.agents.calls, [])
        contract = self.say(session, "oui")
        for expected in ("IMPLÉMENTATIONS CONCURRENTES", "variante 1 : rédacteur writer-a",
                         "variante 2 : rédacteur writer-b", "Critères de comparaison (figés",
                         "Parallélisme effectif : 2", "aucune correction",
                         "Je lance les 2 variantes"):
            self.assertIn(expected, contract)
        plan_id = contract.split("contrat ")[1][:8]
        self.assertIn(f"/validate-plan {plan_id}", contract)
        self.say(session, "non")  # d'abord examiner le plan retenu, sans modèle
        checked = self.say(session, f"/validate-plan {plan_id}")
        self.assertIn("Verdict : cohérent sur les points contrôlés", checked)
        self.assertEqual(self.agents.calls, [])
        relaunch = self.say(session, f"/arena --launch {plan_id}")
        self.assertIn("Je lance les 2 variantes", relaunch)
        before = self.repo_state()
        finished = self.say(session, "oui")
        self.assertIn("Retenue : variante", finished)
        self.assertIn("Variante retenue selon les critères annoncés et vérifiée", finished)
        self.assertEqual(self.repo_state(), before)
        offered = self.say(session, "oui")  # application : vrai `potato apply`
        self.assertEqual((self.repo / "text.py").read_text(), REGEX["text.py"])
        self.assertIn("Je commite cette livraison ? (oui/non)", offered)
        self.say(session, "non")
        self.assertIn("Je commite cette livraison ? (oui/non)", self.say(session, "/commit"))
        self.assertIn("créé sur", self.say(session, "oui"))
        commit = git(self.repo, "rev-parse", "HEAD")
        self.assertEqual(git(self.repo, "show", "--name-only", "--format=", commit), "text.py")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD~1"), self.base)
        calls = len(self.agents.calls)
        self.say(session, "/exit")
        session.store.close()

        again = self.session()
        runs = self.say(again, "/runs")
        self.assertIn("implémentations : 2/2 vérifiée(s), 2 admissible(s), issue : judged", runs)
        shown = self.say(again, "/arena --show")
        for expected in ("variante 1 (writer-a) — ADMISSIBLE", "variante 2 (writer-b) — "
                         "ADMISSIBLE", "appréciation du juge", "Livraison : appliquée"):
            self.assertIn(expected, shown)
        self.assertIn(f"déjà intégrée dans le commit {commit[:12]}",
                      self.say(again, "/commit"))
        self.assertEqual(len(self.agents.calls), calls)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), commit)

    def test_arena_without_the_option_keeps_its_behaviour_and_usage_is_explicit(self):
        session = self.session()
        self.assertIn("Usage : /arena --implementations N --budget B",
                      self.say(session, "/arena --implementations 2 Ajoute slug()"))
        session.launcher = lambda **_: self.fail("no launch before yes")
        shown = self.say(session, "/arena compare deux façons de calculer le slug")
        self.assertNotIn("IMPLÉMENTATIONS CONCURRENTES", shown)
        self.assertIn("(oui/non)", shown)

    def test_help_explains_the_four_ways_to_compare_split_or_optimise(self):
        shown = self.say(self.session(), "/help")
        for expected in ("comparer des approches", "comparer des implémentations",
                         "répartir un travail", "optimiser une solution", "/sketch",
                         "/validate-plan"):
            self.assertIn(expected, shown)


if __name__ == "__main__":
    unittest.main()
