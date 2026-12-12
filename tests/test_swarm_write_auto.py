"""Choix automatique du Swarm d'écriture depuis une demande naturelle.

SuperMode propose un Swarm d'écriture seulement quand une fonctionnalité déclare
elle-même plusieurs parties indépendantes ; le parcours naturel délègue alors au
Swarm d'écriture existant (`parallel_write_command.prepare` puis `run`) : découpage
validé par le core, rédacteurs qualifiés, vérification officielle, livraison
seulement si elle passe.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import contextlib
import functools
import io
import unittest
from unittest import mock

import parallel_write as pw
import parallel_write_command as command
import potato
from admission import AdmittedRunner
from methodology import MethodologyCatalog
from models import RunState
from supermode import SuperMode

from tests.parallel_write_fixtures import ALPHA, BETA, Agents, Fixture, git

INDEPENDENT = ("Implémente deux fonctionnalités indépendantes : alpha() dans alpha.py et "
               "beta() dans beta.py.")
SINGLE = "Implémente une fonctionnalité alpha() dans alpha.py."
PLURAL_ONLY = "Implémente deux fonctionnalités : alpha() et beta()."


def decide(request):
    return SuperMode(MethodologyCatalog(potato.ROOT)).plan(request, selection_source="natural")


class DecisionTests(unittest.TestCase):
    def test_declared_independent_parts_propose_a_writing_swarm(self):
        decision = decide(INDEPENDENT)
        self.assertEqual(decision.selected_methodology, "feature")
        self.assertEqual(decision.topology_proposed, "swarm")
        self.assertTrue(decision.write_intent)

    def test_numbered_independent_parts_propose_a_writing_swarm(self):
        decision = decide("Implémente ces fonctionnalités indépendantes :\n"
                          "1. alpha() dans alpha.py\n2. beta() dans beta.py\n")
        self.assertEqual(decision.topology_proposed, "swarm")

    def test_simple_or_undeclared_work_stays_solo(self):
        for request in (SINGLE, PLURAL_ONLY,
                        "Implémente une fonctionnalité indépendante d'export CSV."):
            with self.subTest(request=request):
                self.assertEqual(decide(request).topology_proposed, "solo")

    def test_other_methods_are_untouched(self):
        self.assertEqual(decide("Corrige ce bug de cache.").selected_methodology, "bug-fix")
        self.assertEqual(decide("Corrige ce bug de cache.").topology_proposed, "solo")
        tdd = decide("Ajoute deux fonctions indépendantes avec leurs tests.")
        self.assertEqual((tdd.selected_methodology, tdd.topology_proposed), ("tdd", "solo"))
        self.assertEqual(decide("Lance une arena sur la conception du cache").topology_proposed,
                         "arena")

    def test_delegation_needs_a_pool_the_project_recipes_and_no_override(self):
        self.assertIsNotNone(potato._parallel_write_decision(INDEPENDENT, None, True, None))
        self.assertIsNone(potato._parallel_write_decision(INDEPENDENT, None, False, None))
        self.assertIsNone(potato._parallel_write_decision(INDEPENDENT, "feature", True, None))
        self.assertIsNone(potato._parallel_write_decision(INDEPENDENT, None, True, [{"id": "r"}]))
        self.assertIsNone(potato._parallel_write_decision(SINGLE, None, True, None))


class NaturalRouteTests(Fixture, unittest.TestCase):
    def _route(self, request, *, dry_run=False):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            potato._run_with_pool(request, models_argument="writer-a,reader-r",
                                  workspace=str(self.repo), runtime_root=str(self.runtime),
                                  recipes=None, dry_run=dry_run)
        return output.getvalue()

    def _hooks(self, agents):
        backend = AdmittedRunner(self.runtime, backend=agents)
        prepare = functools.partial(command.prepare, probe=self.ok_probe,
                                    runner_backend=backend)
        run = functools.partial(command.run, runner_backend=AdmittedRunner(
            self.runtime, backend=agents))
        return mock.patch.multiple(command, prepare=prepare, run=run)

    def test_dry_run_announces_the_writing_swarm_without_any_call(self):
        before = self.repo_state()
        with mock.patch.object(command, "prepare", side_effect=AssertionError("appel")):
            shown = self._route(INDEPENDENT, dry_run=True)
        self.assertIn("Swarm d'écriture", shown)
        self.assertIn("rédacteurs qualifiés : writer-a", shown)
        self.assertEqual(self.repo_state(), before)
        self.assertEqual(list(self.runtime.glob("parallel-write*")), [])

    def test_independent_feature_is_written_in_parallel_verified_then_delivered(self):
        agents = Agents({"alpha": ALPHA, "beta": BETA})
        with self._hooks(agents):
            self._route(INDEPENDENT)
        self.assertEqual(len(agents.phase("planner")), 1)
        self.assertEqual(sorted(call["unit"] for call in agents.phase("writer")),
                         ["alpha", "beta"])
        for path, content in {**ALPHA, **BETA}.items():
            self.assertEqual((self.repo / path).read_text(), content)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)

    def test_a_non_parallel_split_writes_nothing_and_does_not_fall_back(self):
        agents = Agents({"alpha": ALPHA, "beta": BETA},
                        proposal={"parallel": False, "reason": "dépendantes", "units": []})
        before = self.repo_state()
        with self._hooks(agents), self.assertRaises(SystemExit) as stopped:
            self._route(INDEPENDENT)
        self.assertEqual(stopped.exception.code, 4)
        self.assertEqual(agents.phase("writer"), [])
        self.assertEqual(self.repo_state(), before)

    def test_simple_feature_never_reaches_the_writing_swarm(self):
        with mock.patch.object(command, "prepare", side_effect=AssertionError("appel")), \
                contextlib.suppress(SystemExit, potato.PotatoRoutingError):
            self._route(SINGLE, dry_run=True)


if __name__ == "__main__":
    unittest.main()
