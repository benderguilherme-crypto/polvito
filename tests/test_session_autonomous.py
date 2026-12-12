"""`/autonomous-run` dans `potato session` : contrat visible, un « oui » pour tous les
cycles, application au dépôt confirmée à part, /commit ensuite.

Vraie session, vrai dépôt, vrais modules (autonomous_command) ; seuls les modèles
sont scriptés et la commande enfant est appelée dans le processus.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import unittest
from unittest import mock

import autonomous as auto
import autonomous_command as command
from admission import AdmittedRunner
from autonomous_fixtures import DURATION, REPORT, Agents, AutonomousFixture, git
from program import ProgramCoordinator
from session import PotatoSession
from store import SQLiteStore

OBJECTIVE = "Ajoute parse() dans duration.py puis total() dans report.py"


class SessionAutonomousTests(AutonomousFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.output, self.child_calls = [], []
        self.agents = Agents([DURATION, REPORT])

    def launcher(self, arguments, on_interrupt=None):
        self.child_calls.append(list(arguments))
        backend = AdmittedRunner(self.runtime, backend=self.agents)
        if arguments[0] == "prepare":
            options, rest = {}, arguments[2:]
            while rest:
                if rest[0] == "--quiet":
                    rest = rest[1:]
                    continue
                options[rest[0]], rest = rest[1], rest[2:]
            plan = command.prepare(
                objective=arguments[1], workspace=options["--workspace"],
                runtime_root=self.runtime, models=options["--models"],
                budget=int(options["--budget"]), cycles=int(options["--cycles"]),
                minutes=int(options["--minutes"]), plan_id=options["--plan-id"],
                expected_base=options["--expected-base"], probe=self.ok_probe,
                say=lambda _line: None, runner_backend=backend)
            if plan.state != auto.PREPARED:
                raise SystemExit(4)
            return 0
        if arguments[0] == "apply":
            with SQLiteStore(self.runtime / "runtime.db") as store:
                ProgramCoordinator(store, runtime_root=self.runtime).deliver(arguments[1])
            return 0
        with mock.patch("builtins.print"):
            command.run(arguments[2], self.runtime, runner_backend=backend)
        return 0

    def session(self):
        session = PotatoSession(
            self.repo, self.runtime, models="reader-r,writer-a", out=self.output.append,
            read=lambda _prompt: "/exit", launcher=lambda **_: self.fail("generic launch"),
            control=lambda command_, run_id: self.output.append(f"control {command_}"),
            narrator_factory=lambda pool: None, pool_resolver=lambda: self.fail("pool"),
            model_notices=lambda _root: [], auto_qualification=lambda _root: [],
            auto_announcements=lambda _root: [], pool_describer=lambda pool: list(pool))
        session.autonomous_launcher = self.launcher
        self.addCleanup(session.store.close)
        return session

    def say(self, session, message):
        start = len(self.output)
        session.handle(message)
        return "\n".join(self.output[start:])

    def test_contract_then_one_yes_for_all_cycles_then_separate_apply(self):
        session = self.session()
        asked = self.say(session, f"/autonomous-run --budget 12 --cycles 3 {OBJECTIVE}")
        self.assertIn("comptés dans ton plafond de 12 invocations", asked)
        self.assertEqual(self.child_calls, [])
        shown = self.say(session, "oui")
        for expected in ("Critères de réussite", "vérifié par :", "Périmètre d'écriture",
                         "rédacteur writer-a", "12 invocations de modèles", "3 cycle(s)",
                         "Ce « oui » vaut pour tous les cycles"):
            self.assertIn(expected, shown)
        before = self.repo_state()
        finished = self.say(session, "oui")
        self.assertEqual([call[0] for call in self.child_calls], ["prepare", "run"])
        self.assertEqual(len(self.agents.writers()), 2)  # deux cycles, un seul « oui »
        self.assertIn("Je l'applique au dépôt", finished)
        self.assertEqual(self.repo_state(), before)  # rien d'appliqué avant ce « oui »
        applied = self.say(session, "oui")
        self.assertEqual(self.child_calls[-1][0], "apply")
        self.assertTrue((self.repo / "report.py").is_file())
        self.assertIn("?? report.py", git(self.repo, "status", "--porcelain"))
        self.assertIn("Je commite cette livraison ? (oui/non)", applied)  # /commit : son « oui »
        self.assertEqual(git(self.repo, "log", "--oneline").count("\n"), 0)
        committed = self.say(session, "oui")
        self.assertIn("créé sur", committed)
        self.assertEqual(git(self.repo, "log", "--oneline").count("\n"), 1)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        runs = self.say(session, "/runs")
        self.assertIn("autonome : 2/3 cycle(s), critères 2/2, arrêt : finished", runs)

    def test_refusing_the_application_keeps_the_repo_untouched(self):
        session = self.session()
        self.say(session, f"/autonomous-run --budget 12 {OBJECTIVE}")
        self.say(session, "oui")
        before = self.repo_state()
        self.say(session, "oui")
        self.say(session, "non")
        self.assertEqual(self.repo_state(), before)
        self.assertNotIn("apply", [call[0] for call in self.child_calls])

    def test_usage_and_generic_paths_launch_nothing(self):
        session = self.session()
        self.assertIn("Usage : /autonomous-run", self.say(session, f"/autonomous-run {OBJECTIVE}"))
        self.assertIn("--cycles attend", self.say(session, "/autonomous-run --budget 5 "
                                                           "--cycles 12 objectif"))
        redirected = self.say(session, "/mission travaille de façon autonome sur ce dépôt")
        self.assertIn("/autonomous-run --budget N", redirected)
        self.assertEqual(self.child_calls, [])
        help_text = self.say(session, "/help")
        self.assertIn("/autonomous-run --budget N", help_text)
        self.assertNotIn("autonomous-run (moteur absent)", help_text)
        # hillclimb et perf-issue ont désormais leur commande dédiée (session_performance).
        self.assertIn("/hillclimb --budget N", help_text)
        self.assertIn("/perf-issue --budget N", help_text)
        self.assertNotIn("hillclimb (moteur absent)", help_text)


if __name__ == "__main__":
    unittest.main()
