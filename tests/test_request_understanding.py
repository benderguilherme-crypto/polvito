"""Compréhension des demandes : un ordre réel l'emporte sur un mot employé comme nom,
des intentions compatibles ne font pas une ambiguïté, une vraie ambiguïté reste bloquée.

Formulations inédites (aucune n'est une tâche de benchmark) ; aucun modèle appelé.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import subprocess
import tempfile
import unittest
from pathlib import Path

import potato
from methodology import MethodologyCatalog
from supermode import SuperMode

ROOT = Path(__file__).resolve().parents[1]
PERF_RECIPE = {"id": "bench", "command": ["true"], "expect": "success", "required": True,
               "proves": "performance"}
TEST_RECIPE = {"id": "tests", "command": ["true"], "expect": "success", "required": True}


def plan(request):
    return SuperMode(MethodologyCatalog(ROOT)).plan(request)


class OrderedPerformanceWrites(unittest.TestCase):
    """Un nom d'opération (« l'analyse », « la revue ») est le sujet d'un ordre de
    performance, jamais un ordre de lecture seule."""

    WRITES = (
        "Rends l'analyse des journaux beaucoup plus rapide, sans changer ses résultats.",
        "La revue des factures prend dix minutes : accélère-la, le rapport doit rester identique.",
        "Make the inspection of uploaded archives faster; the output must stay the same.",
        "L'audit nocturne est trop lent : optimise-le sans toucher à son format de sortie.",
        "Speed up the review of pending orders; keep every existing test green.",
    )

    def test_each_is_a_writer_route_that_requires_a_performance_proof(self):
        for request in self.WRITES:
            with self.subTest(request=request[:50]):
                decision = plan(request)
                self.assertTrue(decision.write_intent, decision.decision_reasons)
                self.assertEqual(decision.selected_methodology, "bug-fix")
                self.assertTrue(potato.performance_proof_required(
                    decision.normalized_objective, decision.selected_methodology))

    READONLY = (
        "Analyse pourquoi l'export mensuel est devenu si lent.",
        "Fais une analyse de la lenteur de l'import, sans rien modifier.",
        "Inspecte le module de cache et dis-moi ce qui ralentit les requêtes.",
        "Optimise la requête, aucune modification du code : un rapport des lenteurs.",
        "Review the slow checkout path and report findings; read-only.",
    )

    def test_diagnosis_orders_and_global_prohibitions_stay_readonly(self):
        for request in self.READONLY:
            with self.subTest(request=request[:50]):
                self.assertFalse(plan(request).write_intent)

    def test_whole_code_prohibitions_stay_global(self):
        for request in ("Dis-moi comment optimiser le cache ; ne modifie rien du tout.",
                        "Optimise la requête ; ne modifie rien du code, rends des constats.",
                        "Speed up the export but do not modify anything in the repo."):
            with self.subTest(request=request[:50]):
                self.assertFalse(plan(request).write_intent)

    def test_a_localized_prohibition_does_not_forbid_the_whole_code(self):
        decision = plan("Accélère le calcul des remises ; ne modifie rien dans vendor/.")
        self.assertTrue(decision.write_intent)
        self.assertEqual(decision.selected_methodology, "bug-fix")
        self.assertFalse(plan("Accélère le calcul ; ne modifie rien.").write_intent)


class CompatibleIntentsAreOneObjective(unittest.TestCase):
    ONE_WRITER = (
        ("Corrige l'arrondi des remises et ajoute les tests qui manquent.", "bug-fix"),
        ("Répare le parseur de dates ; ajoute des tests pour chaque format du README.",
         "bug-fix"),
        ("Fix the retry loop and add regression tests for the timeout case.", "bug-fix"),
        ("Refactorise le module d'export et ajoute des tests de non-régression.",
         "refactoring"),
    )

    def test_tests_accompany_the_ordered_change(self):
        for request, expected in self.ONE_WRITER:
            with self.subTest(request=request[:50]):
                decision = plan(request)
                self.assertEqual(decision.selected_methodology, expected,
                                 decision.decision_reasons)
                self.assertTrue(decision.write_intent)

    GENUINE = (
        "Fais une revue du module de paie puis corrige ce que tu trouves.",
        "Corrige le bug de l'export et refactorise le module d'import.",
    )

    def test_genuinely_conflicting_objectives_stay_ambiguous(self):
        for request in self.GENUINE:
            with self.subTest(request=request[:50]):
                self.assertIsNone(plan(request).selected_methodology)


class NaturalPathReachesTheWriterVerification(unittest.TestCase):
    """Le chemin réel : classement → vérification d'écriture → preuve de performance."""

    def setUp(self):
        self.repo = Path(tempfile.mkdtemp())
        (self.repo / "app.py").write_text("VALUE = 1\n")
        (self.repo / "bench.py").write_text("print('ok')\n")
        for args in (["init", "-q"], ["add", "."],
                     ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base"]):
            subprocess.run(["git", "-C", str(self.repo), *args], check=True)
        self.base = subprocess.run(["git", "-C", str(self.repo), "rev-parse", "HEAD"],
                                   check=True, capture_output=True, text=True).stdout.strip()

    def test_performance_writer_is_accepted_with_proof_and_refused_without(self):
        request = ("Rends l'analyse de app.py plus rapide sans changer son résultat ; "
                   "ne modifie ni bench.py ni les tests existants.")
        decision = plan(request)
        accepted = potato._writer_verification(
            self.repo, self.base, [TEST_RECIPE, PERF_RECIPE], decision.selected_methodology,
            objective=decision.normalized_objective)
        self.assertNotIn("status", accepted)
        self.assertIn("bench.py", accepted["protected_paths"])
        refused = potato._writer_verification(
            self.repo, self.base, [TEST_RECIPE], decision.selected_methodology,
            objective=decision.normalized_objective)
        self.assertEqual(refused.get("code"), "performance_verification_absent")


if __name__ == "__main__":
    unittest.main()
