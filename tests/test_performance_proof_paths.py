"""Correctif 1B : la preuve de performance ne dépend ni de la méthode ni du chemin d'écriture.

Lot 1 (39aefb2) : un ordre d'améliorer la performance n'est admis qu'avec une recette
obligatoire `proves: performance`. Le contrôle vivait sur le seul chemin naturel : une
demande combinée classée `tdd` (« add unit tests … and speed it up ») ou lancée par
l'écriture parallèle, l'orchestration, le mode autonome ou les implémentations
concurrentes y échappait. Il est désormais dans `_writer_verification`, leur passage
commun, et lu sur l'objectif. /hillclimb garde son propre protocole de mesure.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

import autonomous_command
import orchestration
import parallel_write_command
import potato
from autonomous import AutonomousRefused
from methodology import MethodologyCatalog
from supermode import SuperMode


ROOT = Path(__file__).resolve().parent.parent
TESTS = {"id": "tests", "command": ["python3", "-m", "unittest"], "expect": "success"}
BENCH = {"id": "bench", "command": ["python3", "check_bench.py"], "expect": "success",
         "proves": "performance"}
WRITERS = ("bug-fix", "feature", "tdd", "refactoring")

COMBINED = (
    "Ajoute cette fonctionnalité et optimise son temps de réponse.",
    "Add unit tests for the importer and speed it up.",
    "Ajoute des tests pour le parseur puis rends-le plus rapide.",
    "Implémente le cache et réduis la latence de l'API.",
    "Refactorise ce module et améliore ses performances.",
    "Write the CSV exporter, then cut its response time in half.",
    "Ajoute deux fonctions indépendantes avec leurs tests et optimise-les.",
)
NOT_PERFORMANCE = (
    "Corrige le bug d'arrondi ; l'export est aussi lent.",
    "Améliore le message d'erreur ; l'export est lent.",
    "Fix the rounding bug; the export is slow too.",
    "Ajoute un test de régression pour le parseur lent.",
    "Analyse pourquoi c'est lent.",
)


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def project_with_functional_checks_only(root):
    """Dépôt dont la vérification officielle ne déclare que des tests fonctionnels."""
    repo = root / "project"
    (repo / ".potato").mkdir(parents=True)
    git(repo, "init", "-q")
    git(repo, "config", "user.name", "Test User")
    git(repo, "config", "user.email", "user@example.test")
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / ".potato" / "verification.json").write_text(json.dumps({
        "version": potato.PROJECT_VERIFICATION_VERSION, "recipes": [TESTS]}))
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "base")
    return repo, git(repo, "rev-parse", "HEAD")


class PerformanceProofIsMethodIndependentTests(unittest.TestCase):
    def setUp(self):
        self.supermode = SuperMode(MethodologyCatalog(ROOT))
        self.directory = tempfile.TemporaryDirectory()
        self.repo, self.base = project_with_functional_checks_only(Path(self.directory.name))

    def tearDown(self):
        self.directory.cleanup()

    def verification(self, objective, methodology="feature", recipes=None):
        return potato._writer_verification(self.repo, self.base, recipes, methodology,
                                           objective=objective)

    def test_every_writer_method_requires_the_proof(self):
        for request in COMBINED:
            for methodology in WRITERS:
                with self.subTest(request=request[:40], methodology=methodology):
                    refused = self.verification(request, methodology)
                    self.assertEqual(refused.get("code"), "performance_verification_absent")
                    admitted = self.verification(request, methodology, [TESTS, BENCH])
                    self.assertNotIn("status", admitted)

    def test_a_combined_request_never_writes_without_the_proof(self):
        # Classée ambiguë (aucune écriture) ou classée writer : jamais sans preuve.
        for request in COMBINED:
            with self.subTest(request=request[:40]):
                decision = self.supermode.plan(request)
                if decision.write_intent:
                    self.assertEqual(self.verification(
                        decision.normalized_objective,
                        decision.selected_methodology).get("code"),
                        "performance_verification_absent")
                else:
                    self.assertIsNone(decision.selected_methodology)

    def test_the_tdd_route_no_longer_escapes(self):
        # Naturellement, les tests accompagnent l'accélération ordonnée : une seule
        # écriture (bug-fix), soumise à la preuve. Choisie explicitement (/tdd), elle
        # reste soumise à la preuve aussi.
        natural = self.supermode.plan(COMBINED[1])
        self.assertEqual(natural.selected_methodology, "bug-fix")
        self.assertEqual(self.verification(natural.normalized_objective, "bug-fix")
                         .get("code"), "performance_verification_absent")
        decision = self.supermode.plan(COMBINED[1], explicit_methodology="tdd",
                                       selection_source="explicit")
        self.assertEqual(decision.selected_methodology, "tdd")
        self.assertEqual(self.verification(decision.normalized_objective, "tdd").get("code"),
                         "performance_verification_absent")

    def test_a_slowness_mention_alone_requires_no_proof(self):
        for request in NOT_PERFORMANCE:
            with self.subTest(request=request):
                self.assertFalse(potato.performance_proof_required(request, "bug-fix"))
                self.assertNotIn("status", self.verification(request, "bug-fix"))

    def test_hillclimb_keeps_its_own_protocol(self):
        self.assertFalse(potato.performance_proof_required(
            "optimise itérativement ce benchmark", "hillclimb"))
        # Commande dédiée : appelée sans objectif, comme avant.
        self.assertNotIn("status", potato._writer_verification(
            self.repo, self.base, None, "feature"))

    def test_parallel_write_refuses_before_any_model_call(self):
        with self.assertRaises(parallel_write_command.ParallelWriteRefused) as raised:
            parallel_write_command.base_program(COMBINED[0], self.repo, self.base, None)
        self.assertEqual(raised.exception.code, "performance_verification_absent")

    def test_autonomous_and_competing_implementations_refuse(self):
        # `implementations_command` passe par la même fonction, avec son objectif.
        with self.assertRaises(AutonomousRefused) as raised:
            autonomous_command._verification(self.repo, self.base, COMBINED[3])
        self.assertEqual(raised.exception.code, "performance_verification_absent")
        self.assertIn("recipes", autonomous_command._verification(
            self.repo, self.base, "ajoute un export CSV"))

    def test_orchestration_refuses_the_objective(self):
        plan = orchestration.prepare(
            [{"method": "feature", "request": COMBINED[0]}], plan_id="p1",
            workspace=self.repo, pool=["local"], cap=10, parallel=1)
        self.assertTrue(any("proves" in reason for reason in plan.reasons), plan.reasons)


if __name__ == "__main__":
    unittest.main()
