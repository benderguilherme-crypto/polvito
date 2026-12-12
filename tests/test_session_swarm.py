"""`/swarm --write` dans `potato session` : deux confirmations, plan visible, run suivi.

Vraie session, vrai dépôt, vrais modules de préparation et d'exécution
(parallel_write_command) ; seuls les modèles sont scriptés et la commande
enfant est appelée dans le processus.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import sqlite3
import unittest
from unittest import mock

import parallel_write as pw
import parallel_write_command as command
from admission import AdmittedRunner
from session import PotatoSession

try:
    from tests.parallel_write_fixtures import ALPHA, BETA, Agents, Fixture, git
except ImportError:
    from parallel_write_fixtures import ALPHA, BETA, Agents, Fixture, git

OBJECTIVE = "Add alpha() and beta() in separate files with their tests"


class SessionSwarmTests(Fixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.output, self.child_calls = [], []
        self.agents = Agents({"alpha": ALPHA, "beta": BETA})

    def launcher(self, arguments, on_interrupt=None):
        self.child_calls.append(list(arguments))
        backend = AdmittedRunner(self.runtime, backend=self.agents)
        if arguments[0] == "prepare":
            options = {}
            rest = arguments[2:]
            while rest:
                if rest[0] == "--quiet":
                    rest = rest[1:]
                    continue
                options[rest[0]], rest = rest[1], rest[2:]
            plan = command.prepare(
                objective=arguments[1], workspace=options["--workspace"],
                runtime_root=self.runtime, models=options["--models"],
                budget=int(options["--budget"]), plan_id=options["--plan-id"],
                expected_base=options["--expected-base"], probe=self.ok_probe,
                say=lambda _line: None, runner_backend=backend)
            if plan.state != pw.PREPARED:
                raise SystemExit(4)
            return 0
        with mock.patch("builtins.print"):
            command.run(arguments[2], self.runtime, runner_backend=backend)
        return 0

    def session(self):
        session = PotatoSession(
            self.repo, self.runtime, models="writer-a,reader-r", out=self.output.append,
            read=lambda _prompt: "/exit", launcher=lambda **_: self.fail("not a /swarm run"),
            control=lambda command_, run_id: self.output.append(f"control {command_}"),
            narrator_factory=lambda pool: None, pool_resolver=lambda: self.fail("pool"),
            model_notices=lambda _root: [], auto_qualification=lambda _root: [],
            auto_announcements=lambda _root: [], pool_describer=lambda pool: list(pool))
        session.swarm_launcher = self.launcher
        self.addCleanup(session.store.close)
        return session

    def say(self, session, message):
        start = len(self.output)
        session.handle(message)
        return "\n".join(self.output[start:])

    def runs(self):
        database = self.runtime / "runtime.db"
        if not database.exists():
            return []
        connection = sqlite3.connect(database)
        try:
            return [row[0] for row in connection.execute("SELECT id FROM runs")]
        finally:
            connection.close()

    def test_swarm_without_write_stays_read_only_and_launches_nothing(self):
        session = self.session()
        text = self.say(session, "/swarm étudie le module")
        self.assertIn("lecture seule", text)
        self.assertIsNone(session.store.get(session.session.id).pending)
        self.assertEqual(self.child_calls, [])

    def test_missing_budget_shows_usage(self):
        session = self.session()
        self.assertIn("Usage : /swarm --write --budget N",
                      self.say(session, f"/swarm --write {OBJECTIVE}"))
        self.assertEqual(self.child_calls, [])

    def test_two_confirmations_then_parallel_writers_assembled_applied_and_commit_offered(self):
        session = self.session()
        before = self.repo_state()
        ask = self.say(session, f"/swarm --write --budget 24 {OBJECTIVE}")
        self.assertIn("Je prépare ? (oui/non)", ask)
        self.assertIn("plafond de 24", ask)
        self.assertEqual((self.child_calls, self.agents.calls), ([], []))

        shown = self.say(session, "oui")
        # Avant le second « oui » : découpage, rédacteurs et modèles, base, plafond.
        self.assertIn(f"Base Git commune : {self.base}", shown)
        self.assertIn("alpha → writer-a (model-writer-a)", shown)
        self.assertIn("fichiers : alpha.py, test_alpha.py", shown)
        self.assertIn("beta → writer-a (model-writer-a)", shown)
        self.assertIn("Plafond global : 23 invocations", shown)  # 24, 1 connexion déduite
        self.assertIn("agents distincts, pas des fournisseurs distincts", shown)
        self.assertIn("Je lance ces 2 rédacteurs en même temps", shown)
        self.assertEqual([call["phase"] for call in self.agents.calls], ["planner"])
        self.assertEqual(self.runs(), [])
        self.assertEqual(self.repo_state(), before)

        done = self.say(session, "oui")
        plan_id = self.child_calls[-1][2]
        self.assertEqual(self.runs(), [plan_id])
        self.assertIn(f"run {plan_id[:8]} (swarm) : finished", done)
        self.assertEqual(session.store.get(session.session.id).last_run_id, plan_id)
        for path, content in {**ALPHA, **BETA}.items():
            self.assertEqual((self.repo / path).read_text(), content)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)  # rien commité
        self.assertEqual(session.store.get(session.session.id).pending["kind"],
                         "confirm_commit")  # /commit : parcours existant, sa propre question
        self.say(session, "non")
        listing = self.say(session, "/runs")
        self.assertIn(f"{plan_id[:8]} [swarm] finished", listing)
        self.assertIn("rédacteurs : alpha→writer-a completed, beta→writer-a completed", listing)
        self.assertIn("intégration completed ; vérification completed", listing)

    def test_no_at_launch_runs_nothing_and_only_the_preparation_was_spent(self):
        session = self.session()
        self.say(session, f"/swarm --write --budget 24 {OBJECTIVE}")
        self.say(session, "oui")
        plan_id = self.child_calls[-1][self.child_calls[-1].index("--plan-id") + 1]
        self.assertIn("rien n'est lancé", self.say(session, "non"))
        self.assertEqual(self.runs(), [])
        from parallel_write_view import consumption

        spent = consumption(self.runtime, plan_id)
        self.assertEqual((spent["preparation"], spent["models"], spent["commands"]), (1, 0, 0))

    def test_head_moved_after_preparation_refuses_the_launch(self):
        session = self.session()
        self.say(session, f"/swarm --write --budget 24 {OBJECTIVE}")
        self.say(session, "oui")
        (self.repo / "other.txt").write_text("x\n")
        git(self.repo, "add", "other.txt")
        git(self.repo, "commit", "-q", "-m", "moved")
        refused = self.say(session, "oui")
        self.assertIn("n'est plus la base du plan", refused)
        self.assertEqual(self.runs(), [])

    def test_dirty_repository_refuses_before_any_preparation(self):
        session = self.session()
        (self.repo / "shared.py").write_text("def base():\n    return 9\n")
        text = self.say(session, f"/swarm --write --budget 24 {OBJECTIVE}")
        self.assertIn("modifications non commitées", text)
        self.assertIsNone(session.store.get(session.session.id).pending)
        self.assertEqual(self.child_calls, [])

    def test_undecomposable_request_is_explained_without_a_launch_question(self):
        self.agents.proposal = {"parallel": False, "units": [], "reason": "un seul fichier"}
        session = self.session()
        self.say(session, f"/swarm --write --budget 24 {OBJECTIVE}")
        shown = self.say(session, "oui")
        self.assertIn("Travail non décomposable en écritures indépendantes : un seul fichier",
                      shown)
        self.assertNotIn("Je lance", shown)
        self.assertIsNone(session.store.get(session.session.id).pending)
        self.assertEqual(self.runs(), [])


if __name__ == "__main__":
    unittest.main()
