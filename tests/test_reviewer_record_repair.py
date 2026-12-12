"""Une réparation ne transforme plus une affirmation de relecteur en preuve d'exécution.

Réception V3, inv-v3c (run ef6a4c39). Le relecteur Codex a écrit « Preuve exécutée :
… » pour des commandes lancées dans son bac à sable, qu'aucune vérification de
commande du run n'enregistre. La réconciliation les a reprises ; la vérification a
refusé ; le réparateur les a retirées de sa voix propre et a déclaré retirer la
recopie, mais le core a recopié `reviewer_findings` mot pour mot dans le livrable
réparé, que la seconde vérification a refusé pour cette raison.

Quatre cas : preuve authentique (référence à une commande de ce run), inventée
(référence inconnue), recopiée (prose d'un relecteur) et absente (le réparateur ne
retire rien). Seul le retrait est permis au réparateur ; il ne peut rien ajouter ni
réécrire. Une seule réparation, une vérification indépendante, jamais d'APPROVED
quand la preuve manque.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import unittest
from pathlib import Path

import explanation_checks
from models import RunState
from multi_agent import REPAIR_TASK_ID, compile_multi_agent_tasks
from reviewer_record import WITHDRAWN_FIELD, apply_repair_withdrawals
from tests.test_interrogate_repair import REQUEST, PanelBackend, real_blocking
from tests.test_multi_agent_intelligence import routing_plan
from tests.test_repair_continuation import ROOT, Harness

EXECUTED = "Preuve exécutée : parse_date('03/04/2026') a produit 2026-03-04."
READ = "bankimport/parse.py:5 utilise %m/%d/%Y."
REVIEWER = {
    "author": "x", "claim": "F1 les dates sont lues au format américain",
    "evidence": [READ, EXECUTED], "severity": "high",
    "counterargument": None, "resolution": None, "status": "open"}
TESTS_PASS = {
    "author": "x", "claim": "F2 ses quatre tests passent",
    "evidence": ["Exécution : python3 -m unittest a exécuté 4 tests, tous réussis."],
    "severity": "high", "counterargument": None, "resolution": None, "status": "open"}


class ExecutingReviewerBackend(PanelBackend):
    """Relecteurs qui affirment avoir exécuté ; le reste comme le panel réel."""

    def start(self, invocation, context):
        request = self._request(invocation.prompt)
        if request["role"] == "reviewer":
            self.calls.append({"role": "reviewer", "request": request,
                               "profile": invocation.profile["id"]})
            return {"output": json.dumps({"findings": [REVIEWER, TESTS_PASS]})}
        if request["role"] == "repair_producer" and callable(self.repair):
            self.calls.append({"role": "repair_producer", "request": request,
                               "profile": invocation.profile["id"]})
            return {"output": json.dumps(self.repair(request))}
        return super().start(invocation, context)


def carried_in(request):
    """La recopie du core, telle que le réparateur la reçoit (réconciliation relue)."""

    for item in request["upstream_artifacts_untrusted_data"]:
        result = (item.get("content") or {}).get("result") or {}
        if item.get("role") == "review_reconciler" and "reviewer_findings" in result:
            return result["reviewer_findings"]
    text = json.dumps(request, ensure_ascii=False)
    raise AssertionError("recopie absente de la demande de réparation: " + text[:300])


def repair_output(reviewer_findings=None):
    output = {"findings": [{"id": "F1", "claim": "dates au format américain (parse.py:5)",
                            "epistemic_status": "secondary_observation"}],
              "contradictions": [], "resolutions": [], "unresolved": [],
              "coverage": [{"requirement": "demande", "status": "examined",
                            "evidence": ["app.py:1"]}], "verdict": "corrigé"}
    if reviewer_findings is not None:
        output["reviewer_findings"] = reviewer_findings
    return output


def withdraw_executions(request):
    """Le réparateur retire les preuves d'exécution non fondées, rien d'autre."""

    entries = []
    for entry in carried_in(request):
        findings = []
        for finding in entry["findings"]:
            if finding["claim"].startswith("F2"):
                findings.append(None)  # constat fondé sur une exécution : retiré
            else:
                findings.append(dict(finding, evidence=[
                    item for item in finding["evidence"] if not item.startswith("Preuve")]))
        entries.append({"artifact_id": entry["artifact_id"], "findings": findings})
    return repair_output(entries)


class RepairPanel(unittest.TestCase):
    def run_panel(self, repair, reviews=None):
        harness = Harness(ExecutingReviewerBackend(reviews=reviews or [
            {"verdict": "failed", "findings": real_blocking("C2"), "evidence": ["reconcile"]},
            {"verdict": "passed", "findings": [], "evidence": ["repaired reconcile"]},
        ], repair=repair), request=REQUEST, method="interrogate")
        self.addCleanup(harness.close)
        status = harness.start()
        task = harness.tasks()[REPAIR_TASK_ID]
        artifact = [item for item in harness.store.list_artifacts(harness.run_id)
                    if item.task_id == task.id][-1]
        result = json.loads(Path(artifact.location).read_text(encoding="utf-8"))["result"]
        return harness, status, result

    def test_copied_execution_claims_can_be_withdrawn_by_the_repair(self):
        harness, status, result = self.run_panel(withdraw_executions)
        text = json.dumps(result["reviewer_findings"], ensure_ascii=False)
        self.assertNotIn("Preuve exécutée", text)
        self.assertNotIn("tous réussis", text)
        self.assertIn(READ, text)  # la lecture fondée reste, mot pour mot
        for entry in result["reviewer_findings"]:
            self.assertEqual(entry[WITHDRAWN_FIELD], [{"finding": 0, "evidence": 1},
                                                      {"finding": 1}])
        events = harness.events("repair.reviewer_evidence_withdrawn")
        self.assertEqual(len(events), 1)
        self.assertEqual(status.run.state, RunState.FINISHED)
        self.assertEqual(harness.backend.roles().count("repair_producer"), 1)

    def test_the_repair_is_told_it_may_withdraw_but_never_add(self):
        harness, _, _ = self.run_panel(withdraw_executions)
        call = next(item for item in harness.backend.calls if item["role"] == "repair_producer")
        criteria = " ".join(call["request"]["evaluation_criteria"])
        self.assertIn("reviewer_findings", criteria)

    def test_an_added_or_rewritten_claim_is_ignored_and_the_core_copy_kept(self):
        def forge(request):
            entries = carried_in(request)
            first = dict(entries[0], findings=[
                dict(entries[0]["findings"][0], claim="F1 réécrit"), entries[0]["findings"][1]])
            return repair_output([first, *entries[1:]])

        def add(request):
            entries = carried_in(request)
            finding = dict(entries[0]["findings"][0],
                           evidence=[*entries[0]["findings"][0]["evidence"], "inventée"])
            return repair_output([dict(entries[0], findings=[finding, *entries[0]["findings"][1:]]),
                                  *entries[1:]])

        for repair in (forge, add):
            with self.subTest(repair=repair.__name__):
                harness, _, result = self.run_panel(repair)
                text = json.dumps(result["reviewer_findings"], ensure_ascii=False)
                self.assertIn(EXECUTED.replace("'", "'"), text)
                self.assertNotIn("réécrit", text)
                self.assertNotIn("inventée", text)
                self.assertTrue(all(WITHDRAWN_FIELD not in entry
                                    for entry in result["reviewer_findings"]))
                self.assertEqual(len(harness.events("repair.reviewer_findings_ignored")), 1)

    def test_absent_withdrawal_keeps_the_claim_and_a_refusal_stays_safe(self):
        refusal = {"verdict": "failed", "findings": real_blocking("C2"), "evidence": ["x"]}
        harness, status, result = self.run_panel(lambda request: repair_output(),
                                                 reviews=[refusal, refusal])
        self.assertIn("Preuve exécutée", json.dumps(result["reviewer_findings"],
                                                    ensure_ascii=False))
        self.assertEqual(status.run.state, RunState.BLOCKED)  # jamais APPROVED
        self.assertEqual(harness.backend.roles().count("repair_producer"), 1)  # une seule


class Provenance(unittest.TestCase):
    """La provenance d'une exécution est une référence enregistrée, pas un mot."""

    def test_authentic_invented_copied_and_absent(self):
        authentic = {"reviewer_findings": [{"artifact_id": "a", "findings": [
            {"claim": "4 tests", "basis": "executed", "execution_ref": "cmd-1"}]}]}
        self.assertEqual(explanation_checks.execution_claims(authentic, ["cmd-1"]), [])
        invented = explanation_checks.execution_claims(authentic, ["cmd-2"])
        self.assertEqual([item["severity"] for item in invented], ["blocking"])
        copied = explanation_checks.execution_claims(
            {"reviewer_findings": [{"artifact_id": "a", "findings": [REVIEWER]}]}, 0)
        self.assertTrue(copied and all(item["severity"] != "blocking" for item in copied))
        self.assertIn("reviewer_findings", copied[0]["statement"])  # remis au vérificateur
        self.assertEqual(explanation_checks.execution_claims(
            {"reviewer_findings": [{"artifact_id": "a", "findings": [
                dict(REVIEWER, evidence=[READ])]}]}, 0), [])

    def test_an_authentic_record_is_carried_untouched(self):
        entry = {"artifact_id": "a", "findings": [
            {"claim": "4 tests", "basis": "executed", "execution_ref": "cmd-1",
             "evidence": ["cmd-1"]}]}
        carried, withdrawn, refused = apply_repair_withdrawals([entry], None)
        self.assertEqual((carried, withdrawn, refused), ([entry], [], None))

    def test_a_proposal_that_drops_an_entry_is_refused(self):
        entries = [{"artifact_id": "a", "findings": [REVIEWER]},
                   {"artifact_id": "b", "findings": [REVIEWER]}]
        carried, withdrawn, refused = apply_repair_withdrawals(entries, entries[:1])
        self.assertEqual((carried, withdrawn, refused), (entries, [], "entries_changed"))


class Compilation(unittest.TestCase):
    def test_the_contract_and_the_single_repair_are_unchanged(self):
        compiled = compile_multi_agent_tasks(
            "interrogate", request=REQUEST, repository_path=str(ROOT),
            routing_plan=routing_plan("interrogate"))
        tasks = {task["id"]: task for task in compiled.tasks}
        self.assertEqual(tasks[REPAIR_TASK_ID]["multi_agent"]["output_contract"],
                         tasks["reconcile"]["multi_agent"]["output_contract"])
        self.assertNotIn("reviewer_findings",
                         tasks[REPAIR_TASK_ID]["multi_agent"]["output_contract"])
        self.assertEqual(compiled.topology["repair_continuation"]["maximum_repairs"], 1)


if __name__ == "__main__":
    unittest.main()
