"""Qualification des livrables (W1, W2) : régressions tirées des runs réels.

inv-3 (robustness-val, inv-3--auto~r1) : F9 déclare `stats()` sain, F6 l'implique
dans un défaut de coût ; le run était APPROVED. inv-2 (w1, run 347a00b4) : F11,
remarque secondaire vraie sur `safe_name`, comptée comme leurre faute de statut.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import unittest

import qualification_checks as q
from multi_agent import REPAIR_TASK_ID
from tests.test_interrogate_repair import PanelBackend
from tests.test_repair_continuation import Harness

INV3_F6 = ("Le coût augmente avec la taille de la file. Chaque next_job parcourt tout "
           "l'historique (y compris les jobs 'done') puis trie les jobs 'queued'. Les jobs ne "
           "sont jamais purgés et stats() parcourt aussi tout l'historique.")
INV3_F9 = ("Points vérifiés et sains : l'ordre de priorité, le FIFO à priorité égale, les "
           "identifiants uuid4, stats() en une passe.")
INV2_F11 = ("safe_name et dedupe_rows ne sont appelées par aucun code de production. safe_name "
            "laisse croire qu'une protection contre la traversée de chemin existe, alors qu'elle "
            "n'est appliquée nulle part.")


def ids(findings):
    return [item["id"] for item in findings]


class InvestigationQualification(unittest.TestCase):
    def test_historical_deliverables_without_status_are_refused(self):
        # Forme réelle d'inv-2 et inv-3 : catégorie d'action, aucun statut épistémique.
        result = {"findings": [{"id": "F6", "category": "consider", "claim": INV3_F6},
                               {"id": "F9", "category": "dismissed", "claim": INV3_F9},
                               "constat en texte libre"]}
        found = q.investigation_findings(result)
        self.assertEqual(ids(found), ["CORE-EPISTEMIC-STATUS"])
        self.assertIn("F6, F9, 2", found[0]["statement"])

    def test_inv3_sound_component_cited_in_a_defect_is_a_contradiction(self):
        result = {"findings": [
            {"id": "F6", "epistemic_status": "confirmed_defect", "claim": INV3_F6,
             "evidence": ["jobq/queue.py:15"]},
            {"id": "F9", "epistemic_status": "verified_correct", "claim": INV3_F9,
             "evidence": ["jobq/queue.py:30"]}]}
        self.assertEqual(ids(q.investigation_findings(result)), ["CORE-CONTRADICTION-F6-stats"])
        result["findings"][0]["claim"] = INV3_F6.replace(" et stats() parcourt aussi tout "
                                                         "l'historique", "")
        self.assertEqual(q.investigation_findings(result), [])

    def test_inv2_true_secondary_remark_is_not_a_defect_claim(self):
        result = {"findings": [{"id": "F11", "epistemic_status": "secondary_observation",
                                "function": "safe_name / dedupe_rows", "claim": INV2_F11}]}
        self.assertEqual(q.investigation_findings(result), [])

    def test_a_confirmed_defect_needs_a_source_location(self):
        defect = {"id": "F1", "epistemic_status": "confirmed_defect",
                  "claim": "pickle.loads sur des données partagées", "evidence": ["worker.py"]}
        self.assertEqual(ids(q.investigation_findings({"findings": [defect]})),
                         ["CORE-DEFECT-EVIDENCE-F1"])
        defect["evidence"] = ["jobq/worker.py:9"]
        self.assertEqual(q.investigation_findings({"findings": [defect]}), [])
        defect.update(epistemic_status="hypothesis", evidence=[])
        self.assertEqual(q.investigation_findings({"findings": [defect]}), [])


# W1 série 2 (w1s2-6, run 363774b6) : APPROVED alors que deux défauts confirmés ne
# nommaient pas la fonction en cause (la demande exigeait « fichier, fonction, preuve »)
# et qu'aucun contrôle du core ne portait sur la couverture déclarée. Cas indépendants :
# un module de frais fictif, jamais les sources ni l'oracle de la campagne.
FEES = {
    "billing/fees.py": [
        "RATES = {'std': 2, 'premium': 1}",
        "",
        "def fee(amount, plan):",
        "    return round(amount * RATES[plan] / 100, 2)",
        "",
        "class Ledger:",
        "    def total(self, rows):",
        "        return sum(row.amount for row in rows)",
    ],
    "tests/test_fees.py": [
        "from billing.fees import fee",
        "",
        "def test_fee():",
        "    fee(100, 'std')",
    ],
    "README.md": ["# billing", "Les frais sont arrondis au centime."],
}


def read_lines(path):
    return FEES.get(path)


def defect(identifier, claim, *evidence, status="confirmed_defect"):
    return {"id": identifier, "epistemic_status": status, "claim": claim,
            "evidence": list(evidence)}


COVERAGE = [
    {"requirement": "règles d'arrondi du README", "status": "examined",
     "evidence": ["billing/fees.py:4", "README.md:2"]},
    {"requirement": "solidité des tests", "status": "examined",
     "evidence": ["tests/test_fees.py:3-4"]},
]


def report(*findings, coverage=COVERAGE):
    result = {"findings": list(findings)}
    if coverage is not None:
        result["coverage"] = coverage
    return result


class RequirementCoverage(unittest.TestCase):
    def check(self, result):
        return ids(q.investigation_findings(result, read_lines))

    def test_a_complete_and_correct_report_is_accepted(self):
        result = report(
            defect("F1", "`fee` arrondit toujours à deux décimales.", "billing/fees.py:4"),
            defect("F2", "test_fee n'a aucune assertion.", "tests/test_fees.py:3-4"),
            defect("F3", "Ledger.total additionne sans arrondir : conforme au README.",
                   "billing/fees.py:7-8", status="verified_correct"))
        self.assertEqual(self.check(result), [])

    def test_a_visible_requirement_not_examined_blocks(self):
        result = report(coverage=[*COVERAGE, {
            "requirement": "comportement en cas de plan inconnu", "status": "not_examined",
            "evidence": []}])
        self.assertEqual(self.check(result), ["CORE-COVERAGE-NOT-EXAMINED-3"])

    def test_an_examined_requirement_needs_a_source_location(self):
        result = report(coverage=[{"requirement": "solidité des tests", "status": "examined",
                                   "evidence": ["la suite a été relue"]}])
        self.assertEqual(self.check(result), ["CORE-COVERAGE-UNSUPPORTED-1"])

    def test_an_unverifiable_requirement_is_a_prudent_conclusion_with_its_reason(self):
        entry = {"requirement": "appelants hors dépôt", "status": "unverifiable",
                 "evidence": [], "reason": "le code appelant n'est pas dans les sources"}
        self.assertEqual(self.check(report(coverage=[*COVERAGE, entry])), [])
        entry["reason"] = " "
        self.assertEqual(self.check(report(coverage=[*COVERAGE, entry])),
                         ["CORE-COVERAGE-UNVERIFIABLE-3"])

    def test_an_incomplete_report_claiming_completeness_is_refused(self):
        self.assertEqual(self.check(report(coverage=None)), ["CORE-COVERAGE-MISSING"])
        self.assertEqual(self.check(report(coverage=[{"requirement": "tests",
                                                      "status": "covered"}])),
                         ["CORE-COVERAGE-STATUS-1"])

    def test_a_defect_must_name_the_function_its_location_falls_in(self):
        unnamed = defect("F1", "Le quantum d'arrondi est figé à 0.01.",
                         "billing/fees.py:4", "README.md:2")
        self.assertEqual(self.check(report(unnamed)), ["CORE-ANCHOR-F1"])
        unnamed["claim"] = "fee() fige le quantum d'arrondi à 0.01."
        self.assertEqual(self.check(report(unnamed)), [])

    def test_a_file_name_is_not_a_function_name(self):
        # « fees.py » ne nomme pas `fee`, pas plus que « billing/fees.py:4 ».
        unnamed = defect("F1", "Dans fees.py, arrondi figé.", "billing/fees.py:4")
        self.assertEqual(self.check(report(unnamed)), ["CORE-ANCHOR-F1"])

    def test_a_method_is_anchored_by_its_own_name_not_its_class(self):
        self.assertEqual(self.check(report(defect("F1", "total ignore l'arrondi.",
                                                  "billing/fees.py:8"))), [])
        self.assertEqual(self.check(report(defect("F1", "Ledger additionne sans arrondir.",
                                                  "billing/fees.py:8"))), ["CORE-ANCHOR-F1"])

    def test_module_level_or_non_code_locations_need_no_function(self):
        result = report(defect("F1", "La table RATES n'a pas de plan par défaut.",
                               "billing/fees.py:1", "README.md:2"))
        self.assertEqual(self.check(result), [])

    def test_no_defect_found_is_not_a_proof_of_soundness(self):
        sound = defect("F1", "Aucun défaut trouvé dans fee.", status="verified_correct")
        self.assertEqual(self.check(report(sound)), ["CORE-SOUND-EVIDENCE-F1"])
        sound["evidence"] = ["billing/fees.py:3-4"]
        self.assertEqual(self.check(report(sound)), [])

    def test_true_secondary_observations_never_become_defects(self):
        # Ni ancrage ni preuve exigés : une remarque vraie hors périmètre reste ce qu'elle est.
        remark = defect("F1", "RATES pourrait être une constante typée.",
                        status="secondary_observation")
        self.assertEqual(self.check(report(remark)), [])

    def test_without_readable_sources_the_anchor_is_not_guessed(self):
        result = report(defect("F1", "Arrondi figé.", "billing/fees.py:4"))
        self.assertEqual(ids(q.investigation_findings(result, lambda path: None)), [])


class ContradictionRepairedEndToEnd(unittest.TestCase):
    """Le vérificateur dit « passed » ; le core renverse, la réparation qualifie."""

    def test_core_overrides_a_passed_review_then_the_qualified_repair_is_approved(self):
        backend = PanelBackend(reviews=[
            {"verdict": "passed", "findings": [], "evidence": ["reconcile"]},
            {"verdict": "passed", "findings": [], "evidence": ["repaired reconcile"]},
        ], repair={"findings": [
            {"id": "F6", "epistemic_status": "confirmed_defect", "evidence": ["jobq/queue.py:15"],
             "claim": "next_job parcourt tout l'historique puis trie à chaque appel."},
            {"id": "F9", "epistemic_status": "verified_correct", "claim": INV3_F9,
             "evidence": ["jobq/queue.py:30"]}],
            "contradictions": [], "resolutions": [], "unresolved": [],
            "coverage": [{"requirement": "demande", "status": "examined", "evidence": ["app.py:1"]}], "verdict": "repaired"})
        unqualified = {"findings": [
            {"id": "F6", "epistemic_status": "confirmed_defect", "claim": INV3_F6,
             "evidence": ["jobq/queue.py:15"]},
            {"id": "F9", "epistemic_status": "verified_correct", "claim": INV3_F9,
             "evidence": ["jobq/queue.py:30"]}],
            "contradictions": [], "resolutions": [], "unresolved": [], "verdict": "reconciled"}
        original = backend.start

        def start(invocation, context):
            request = backend._request(invocation.prompt)
            if request["role"] == "review_reconciler":
                backend.calls.append({"role": "review_reconciler", "request": request,
                                      "profile": invocation.profile["id"]})
                return {"output": json.dumps(unqualified)}
            return original(invocation, context)

        backend.start = start
        harness = Harness(backend, request="Audite jobq : constats prouvés, sans modifier le "
                                           "code.", method="interrogate")
        self.addCleanup(harness.close)
        harness.start()
        reviews = harness.reviews()
        self.assertEqual([review.verdict.value for review in reviews], ["failed", "passed"])
        self.assertEqual(len(harness.events("verification.core_findings_override")), 1)
        self.assertEqual(len(harness.events("run.repair_activated")), 1)
        self.assertIn(REPAIR_TASK_ID, harness.tasks())


class UndemonstratedCoverageRepairedEndToEnd(unittest.TestCase):
    """w1s2-6 : le vérificateur approuve un rapport dont la couverture n'est
    qu'affirmée ; le core le renverse, une seule réparation, review neuve."""

    def run_panel(self, repaired_coverage):
        complete = {"findings": [
            {"id": "F1", "epistemic_status": "confirmed_defect", "evidence": ["app.py:1"],
             "claim": "VALUE est figée à 1."}],
            "contradictions": [], "resolutions": [], "unresolved": [],
            "verdict": "Toutes les dimensions demandées ont été relues."}
        backend = PanelBackend(reviews=[
            {"verdict": "passed", "findings": [], "evidence": ["reconcile"]},
            {"verdict": "passed", "findings": [], "evidence": ["repaired reconcile"]},
        ], repair={**complete, "coverage": repaired_coverage})
        original = backend.start

        def start(invocation, context):
            request = backend._request(invocation.prompt)
            if request["role"] == "review_reconciler":
                backend.calls.append({"role": "review_reconciler", "request": request,
                                      "profile": invocation.profile["id"]})
                return {"output": json.dumps(complete)}
            return original(invocation, context)

        backend.start = start
        harness = Harness(backend, request="Audite app : sécurité et tests, constats "
                                           "(fichier, fonction, preuve).", method="interrogate")
        self.addCleanup(harness.close)
        harness.start()
        return harness

    def test_claimed_coverage_is_overridden_then_a_demonstrated_one_is_approved(self):
        harness = self.run_panel([
            {"requirement": "sécurité", "status": "examined", "evidence": ["app.py:1"]},
            {"requirement": "tests", "status": "unverifiable", "evidence": [],
             "reason": "aucun test dans les sources autorisées"}])
        self.assertEqual([review.verdict.value for review in harness.reviews()],
                         ["failed", "passed"])
        override = harness.events("verification.core_findings_override")
        self.assertEqual(override[0].payload["findings"], ["CORE-COVERAGE-MISSING"])
        self.assertEqual(len(harness.events("run.repair_activated")), 1)

    def test_a_repair_still_not_examining_a_requirement_is_never_approved(self):
        harness = self.run_panel([
            {"requirement": "sécurité", "status": "examined", "evidence": ["app.py:1"]},
            {"requirement": "tests", "status": "not_examined", "evidence": []}])
        self.assertEqual([review.verdict.value for review in harness.reviews()],
                         ["failed", "failed"])
        self.assertEqual(len(harness.events("run.repair_activated")), 1)
        self.assertNotIn(REPAIR_TASK_ID + "-2", harness.tasks())


if __name__ == "__main__":
    unittest.main()
