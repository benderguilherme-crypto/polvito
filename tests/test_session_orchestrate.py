"""`/orchestrate` dans `potato session` : brouillon, contrat, un « oui », question, reprise.

Vraie session, vrais dépôts, vrais runs enfants (modèles scriptés), commandes
enfants appelées dans le processus.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import unittest

import orchestration as orch
import orchestration_command as command
import potato
from orchestration_fixtures import OrchestrationFixture, git
from session import PotatoSession


class SessionOrchestrateTests(OrchestrationFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.output, self.child_calls = [], []

    def launcher(self, arguments, on_interrupt=None):
        self.child_calls.append(list(arguments))
        if arguments[0] == "prepare":
            options, objectives, rest = {}, [], arguments[1:]
            while rest:
                if rest[0] == "--quiet":
                    rest = rest[1:]
                    continue
                if rest[0] == "--objective":
                    objectives.append(rest[1])
                else:
                    options[rest[0]] = rest[1]
                rest = rest[2:]
            plan = command.prepare(objectives=objectives, workspace=options["--workspace"],
                                   runtime_root=self.runtime, models=options["--models"],
                                   cap=int(options["--budget"]),
                                   parallel=int(options["--parallel"]),
                                   guidance=options["--guidance"],
                                   plan_id=options["--plan-id"])
            if plan.state != orch.PREPARED:
                raise SystemExit(4)
            return 0
        command.run(arguments[1], self.runtime)
        return 0

    def control(self, name, run_id):
        self.output.append(f"control {name}")
        potato.run_runtime_command(name, [run_id, "--runtime-root", str(self.runtime)])

    def session(self):
        session = PotatoSession(
            self.repo, self.runtime, models=self.models, out=self.output.append,
            read=lambda _prompt: "/exit", launcher=lambda **_: self.fail("generic launch"),
            control=self.control, narrator_factory=lambda pool: None,
            pool_resolver=lambda: self.fail("pool"), model_notices=lambda _root: [],
            auto_qualification=lambda _root: [], auto_announcements=lambda _root: [],
            pool_describer=lambda pool: list(pool))
        session.orchestrate_launcher = self.launcher
        self.addCleanup(session.store.close)
        return session

    def say(self, session, message):
        start = len(self.output)
        session.handle(message)
        return "\n".join(self.output[start:])

    def test_one_yes_runs_the_shown_objectives_and_a_question_waits_for_the_user(self):
        session = self.session()
        self.say(session, "/orchestrate add /feature UNIT-ALPHA ajoute alpha() avec son test")
        listed = self.say(session, f'/orchestrate add --project {self.other} --decision '
                                   f'"Ajouter beta() ?" /feature UNIT-BETA ajoute beta()')
        self.assertIn("2 objectif(s)", listed)
        shown = self.say(session, "/orchestrate start --budget 40 --parallel 2")
        for expected in ("ORCHESTRATION — contrat", "projet :", "méthode : feature",
                         "part du plafond", "Plafond global : 40", "parallélisme : 2",
                         "Décisions déjà nécessaires : objectif 2", "n'autorise ni /commit"):
            self.assertIn(expected, shown)
        self.assertEqual([call[0] for call in self.child_calls], ["prepare"])
        before_other = self.repo_state()
        self.say(session, "oui")
        self.assertEqual(self.child_calls[-1][0], "run")
        self.assertTrue((self.repo / "alpha.py").is_file())
        self.assertFalse((self.other / "beta.py").exists())
        status = self.say(session, "/orchestrate status")
        self.assertIn("2. /feature — en attente d'une décision", status)
        self.assertIn("1. /feature — terminé", status)
        self.assertIn("commit : non (livraison non commitée)", status)
        self.assertIn("/orchestrate answer 2", status)
        answered = self.say(session, "/orchestrate answer 2 oui")
        self.assertIn("Décision enregistrée pour l'objectif 2 : « oui »", answered)
        self.say(session, "oui")  # reprise confirmée
        self.assertTrue((self.other / "beta.py").is_file())
        self.assertEqual(git(self.repo, "log", "--oneline").count("\n"), 0)  # aucun commit
        runs = self.say(session, "/runs")
        self.assertIn("orchestration : terminé 2", runs)
        self.assertNotEqual(before_other, self.repo_state())

    def test_commit_takes_exactly_an_orchestrated_delivery_and_reopening_relaunches_nothing(self):
        session = self.session()
        self.say(session, "/orchestrate add /feature UNIT-ALPHA ajoute alpha() avec son test")
        self.say(session, "/orchestrate start --budget 40 --parallel 2")
        self.say(session, "oui")
        self.assertTrue((self.repo / "alpha.py").is_file())
        before = git(self.repo, "rev-parse", "HEAD").strip()
        proposed = self.say(session, "/commit")
        self.assertIn("(oui/non)", proposed)
        self.say(session, "oui")
        self.assertNotEqual(git(self.repo, "rev-parse", "HEAD").strip(), before)
        changed = git(self.repo, "show", "--name-only", "--format=", "HEAD").split()
        self.assertEqual(sorted(changed), ["alpha.py", "test_alpha.py"])
        self.assertEqual(git(self.repo, "status", "--porcelain").strip(), "")
        calls, writes = len(self.child_calls), list(self.writers.units())
        reopened = self.session()  # même runtime : réouverture
        status = self.say(reopened, "/orchestrate status")
        self.assertIn("1. /feature — terminé", status)
        self.assertIn("commit : oui (HEAD contient le contenu livré)", status)
        self.assertEqual((len(self.child_calls), self.writers.units()), (calls, writes))

    def test_commit_ignores_a_child_refused_before_its_run_existed(self):
        def refuse(arguments):
            print("[potato] ARRÊT avant le parcours : feature : 8 tâches de modèle")
            raise SystemExit(3)  # refusé avant la création du run enfant

        self.hooks["feature"] = refuse
        session = self.session()
        self.say(session, "/orchestrate add /feature UNIT-ALPHA ajoute alpha() avec son test")
        self.say(session, "/orchestrate start --budget 40 --parallel 2")
        self.say(session, "oui")
        status = self.say(session, "/orchestrate status")
        self.assertIn("1. /feature — échoué", status)
        self.assertIn("refusé avant le lancement", status)
        self.assertIn("Aucune livraison appliquée à commiter", self.say(session, "/commit"))

    def test_generic_paths_and_help_point_to_orchestrate(self):
        session = self.session()
        help_text = self.say(session, "/help")
        self.assertIn("/orchestrate add … ; start", help_text)
        self.assertIn("Usage : /orchestrate", self.say(session, "/orchestrate start"))
        self.assertIn("méthode", self.say(session, "/orchestrate add ajoute alpha"))
        for action in ("status", "resume", "cancel", "answer 1 oui"):
            shown = self.say(session, f"/orchestrate {action}")
            self.assertIn("Aucune orchestration lancée", shown)
            self.assertNotIn("Usage : /orchestrate", shown)
        self.assertEqual(self.child_calls, [])


if __name__ == "__main__":
    unittest.main()
