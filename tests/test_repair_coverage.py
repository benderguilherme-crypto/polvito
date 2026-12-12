"""Une réparation qui omet la couverture non contestée ne fait plus échouer une relecture juste.

Réel (2 nov., expérience 2, run df1dc59f) : relecture en panel (Claude, Codex), juge Grok ;
les quatre défauts injectés étaient trouvés et validés par Grok, mais le run s'est arrêté
NOT APPROVED : la réparation de la réconciliation (Codex) avait omis `coverage`, que le core
exige (CORE-COVERAGE-MISSING, seul constat bloquant de la seconde vérification). La
couverture relue, non contestée, est désormais reportée par le core, et tracée ; contestée,
elle reste à réparer par le modèle.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import unittest

from models import RunState
from program import _uncontested_coverage
from tests.test_interrogate_repair import real_blocking
import tests.test_reviewer_record_repair as panels  # module : ses tests ne sont pas réexécutés

COVERAGE = [{"requirement": "règle 1", "status": "examined", "evidence": ["app.py:1"]}]


def repair_without_coverage(request):
    return {"findings": [{"id": "F1", "claim": "dates au format américain (parse.py:5)",
                          "epistemic_status": "secondary_observation"}],
            "contradictions": [], "resolutions": [], "unresolved": [], "verdict": "corrigé"}


class CarriedCoverage(unittest.TestCase):
    def test_uncontested_coverage_is_carried_and_traced(self):
        panel = panels.RepairPanel("run_panel")
        harness, status, result = panel.run_panel(repair_without_coverage)
        self.addCleanup(panel.doCleanups)
        self.assertTrue(result.get("coverage"))
        events = harness.events("repair.coverage_carried")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["entries"], len(result["coverage"]))
        self.assertEqual(status.run.state, RunState.FINISHED)

    def test_contested_coverage_is_never_copied(self):
        review = {"role": "final_verifier", "content": {"result": {"findings": [
            {"id": "CORE-COVERAGE-STATUS-1", "contested": "coverage[0]"}]}}}
        reconciled = {"role": "review_reconciler", "content": {"result": {"coverage": COVERAGE}}}
        self.assertIsNone(_uncontested_coverage([reconciled, review], {}))

    def test_a_repair_with_its_own_coverage_keeps_it(self):
        reconciled = {"role": "review_reconciler", "content": {"result": {"coverage": COVERAGE}}}
        own = [{"requirement": "règle 2", "status": "examined", "evidence": ["b.py:2"]}]
        self.assertIsNone(_uncontested_coverage([reconciled], {"coverage": own}))
        self.assertEqual(_uncontested_coverage([reconciled], {"coverage": []}), COVERAGE)

    def test_nothing_to_carry_without_a_reconciled_coverage(self):
        self.assertIsNone(_uncontested_coverage(
            [{"role": "review_reconciler", "content": {"result": {}}}], {}))

    def test_real_blocking_review_is_not_a_coverage_contest(self):
        # Les constats bloquants réels du panel (catégories, faits externes) ne visent pas
        # la couverture : elle est reportée.
        review = {"role": "final_verifier", "content": {"result": {
            "findings": real_blocking("C2")}}}
        reconciled = {"role": "review_reconciler", "content": {"result": {"coverage": COVERAGE}}}
        self.assertEqual(_uncontested_coverage([reconciled, review], {}), COVERAGE)


if __name__ == "__main__":
    unittest.main()
