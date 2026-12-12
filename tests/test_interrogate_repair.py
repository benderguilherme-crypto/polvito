"""Interrogate : un refus exploitable ouvre une seule réparation, puis une review neuve.

Campagne 2 (C1, A7, C2) : le vérificateur final a refusé des réconciliations dont
les constats bloquants étaient corrigeables (catégories contradictoires, fait
externe non prouvé, sections de format dues, compromis absents), mais le panel
n'avait aucune continuation : le refus était terminal. La branche réutilisée est
celle de how/why/architect (`_repair_continuation`) : rien d'autre n'est inventé.

Les constats « réels » ci-dessous reprennent mot pour mot le texte des sorties
du 16 oct. (tests/fixtures/campaign2_verifiers), placé dans les champs du contrat
de constat bloquant que le vérificateur reçoit désormais. Un vérificateur simulé
ne démontre aucun jugement réel : seule la mécanique est démontrée ici.
"""

from __future__ import annotations

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import unittest
from pathlib import Path

from bounded_output import decode_structured_output
from models import AttemptState, RunState, VerificationVerdict
from multi_agent import (BLOCKING_SEVERITY, FIRST_REVIEW_ID, REPAIR_REVIEW_ID,
                         REPAIR_TASK_ID, compile_multi_agent_tasks)
from tests.test_multi_agent_intelligence import routing_plan
from tests.test_repair_continuation import OBSERVATION, ROOT, Harness, ScriptedBackend

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "campaign2_verifiers"
REQUEST = "review this change in depth"


def real_payload(name):
    text = (FIXTURES / f"{name}-final-verifier.txt").read_text(encoding="utf-8")
    return decode_structured_output(text, allow_surrounding_text=True).payload


def real_blocking(name):
    """Constats bloquants réels, texte inchangé, dans les champs du contrat."""

    found = []
    for item in real_payload(name)["findings"]:
        if str(item.get("blocking")) == "True" and "statement" in item:  # C1
            found.append({
                "severity": BLOCKING_SEVERITY, "statement": item["statement"],
                "obligation": item.get("unaddressed_requirement") or item["kind"],
                "contested": item["statement"], "reference": item["why_it_fails"],
                "impact": item["why_it_fails"],
                "resolution": item.get("unaddressed_requirement") or item["why_it_fails"],
            })
        elif item.get("severity") == "blocking":  # C2
            found.append({
                "severity": BLOCKING_SEVERITY, "statement": item["issue"],
                "obligation": item["requirement"], "contested": item["issue"],
                "reference": item["requirement"], "impact": item["issue"],
                "resolution": item["requirement"],
            })
    return found


class PanelBackend(ScriptedBackend):
    """Relecteurs, réconciliateur, vérificateurs et réparateur scriptés."""

    def __init__(self, *, reviews, repair=None):
        super().__init__(reviews=reviews)
        self.repair = repair

    def start(self, invocation, context):
        request = self._request(invocation.prompt)
        role = request["role"]
        if role == "reviewer":
            self.calls.append({"role": role, "request": request,
                               "profile": invocation.profile["id"]})
            return {"output": json.dumps({"findings": [{
                "author": "x", "claim": "F1 window_usage includes age == window",
                "evidence": ["quota/ledger.py:19"], "severity": "high",
                "counterargument": None, "resolution": None, "status": "open"}]})}
        if role in {"review_reconciler", "repair_producer"}:
            self.calls.append({"role": role, "request": request,
                               "profile": invocation.profile["id"]})
            output = (self.repair if role == "repair_producer" and self.repair else {
                "findings": [{"id": "F1", "claim": f"{role} finding", "epistemic_status": "secondary_observation"}], "contradictions": [], "resolutions": [],
                "unresolved": [], "coverage": [{"requirement": "demande", "status": "examined", "evidence": ["app.py:1"]}], "verdict": f"{role} verdict"})
            return {"output": json.dumps(output)}
        return super().start(invocation, context)


def panel(reviews, *, budget=None, repair=None):
    harness = Harness(PanelBackend(reviews=reviews, repair=repair), budget=budget,
                      request=REQUEST, method="interrogate")
    return harness, harness.start()


class Compilation(unittest.TestCase):
    def setUp(self):
        self.compiled = compile_multi_agent_tasks(
            "interrogate", request=REQUEST, repository_path=str(ROOT),
            routing_plan=routing_plan("interrogate"))
        self.tasks = {task["id"]: task for task in self.compiled.tasks}

    def test_the_branch_is_frozen_before_any_call_and_bounded_to_one(self):
        self.assertEqual(self.compiled.topology["repair_continuation"]["maximum_repairs"], 1)
        self.assertEqual([task["id"] for task in self.compiled.tasks if "activation" in task],
                         [REPAIR_TASK_ID, REPAIR_REVIEW_ID])

    def test_the_first_review_states_the_blocking_finding_contract(self):
        review = self.tasks[FIRST_REVIEW_ID]["multi_agent"]
        self.assertEqual(review["repair_continuation"], REPAIR_TASK_ID)
        self.assertEqual(review["finding_contract"]["blocking_severity"], BLOCKING_SEVERITY)

    def test_the_reconciler_repairs_and_a_different_profile_reviews(self):
        repair = self.tasks[REPAIR_TASK_ID]
        self.assertEqual(repair["multi_agent"]["repaired_task"], "reconcile")
        self.assertEqual(repair["multi_agent"]["output_contract"],
                         self.tasks["reconcile"]["multi_agent"]["output_contract"])
        self.assertEqual(self.tasks[REPAIR_REVIEW_ID]["multi_agent"]["reviewed_task"],
                         REPAIR_TASK_ID)


class RealRefusalRepaired(unittest.TestCase):
    """Constats réels de C1 et C2 → une réparation qui les reçoit tels quels."""

    def run_case(self, name):
        harness, status = panel([
            {"verdict": "failed", "findings": real_blocking(name), "evidence": ["reconcile"]},
            {"verdict": "passed", "findings": [], "evidence": ["repaired reconcile"]},
        ])
        self.addCleanup(harness.close)
        return harness, status

    def test_c1_and_c2_open_exactly_one_repair_then_a_new_review(self):
        for name in ("C1", "C2"):
            with self.subTest(name=name):
                harness, status = self.run_case(name)
                self.assertEqual(status.run.state, RunState.FINISHED)
                roles = harness.backend.roles()
                self.assertEqual(roles.count("repair_producer"), 1)
                self.assertEqual(roles.count("final_verifier"), 2)
                self.assertEqual(len(harness.reviews()), 2)
                reviews = harness.reviews()
                self.assertEqual([item.verdict for item in reviews],
                                 [VerificationVerdict.FAILED, VerificationVerdict.PASSED])
                # Traçable : activation unique, premier refus conservé sur son artefact.
                self.assertEqual(len(harness.events("run.repair_activated")), 1)
                self.assertTrue(reviews[0].details["repair_requested"])
                self.assertNotEqual(reviews[0].details["artifact_id"],
                                    reviews[1].details["artifact_id"])

    def test_the_repair_receives_the_exact_real_findings(self):
        harness, _ = self.run_case("C1")
        call = next(item for item in harness.backend.calls if item["role"] == "repair_producer")
        received = json.dumps(call["request"], ensure_ascii=False)
        for finding in real_blocking("C1"):
            self.assertIn(json.dumps(finding["statement"], ensure_ascii=False)[1:-1], received)

    def test_the_second_review_is_off_the_repairing_profile(self):
        harness, _ = self.run_case("C1")
        calls = harness.backend.calls
        repairer = next(item["profile"] for item in calls if item["role"] == "repair_producer")
        reviewers = [item["profile"] for item in calls if item["role"] == "final_verifier"]
        self.assertNotIn(repairer, reviewers)

    def test_the_reviewer_findings_are_carried_by_the_core_not_rewritten(self):
        harness, _ = self.run_case("C2")
        repaired = harness.tasks()[REPAIR_TASK_ID]
        artifacts = [item for item in harness.store.list_artifacts(harness.run_id)
                     if item.task_id == repaired.id]
        content = json.loads(Path(artifacts[-1].location).read_text(encoding="utf-8"))
        carried = content["result"]["reviewer_findings"]
        self.assertTrue(carried)
        self.assertTrue(all(entry["findings"][0]["claim"].startswith("F1") for entry in carried))

    def test_a_repair_cannot_forge_the_reviewer_findings(self):
        forged = {"findings": [{"id": "F1", "claim": "repaired", "epistemic_status": "secondary_observation"}], "contradictions": [], "resolutions": [],
                  "unresolved": [], "coverage": [{"requirement": "demande", "status": "examined", "evidence": ["app.py:1"]}], "verdict": "ok",
                  "reviewer_findings": [{"artifact_id": "forged", "findings": []}]}
        harness, _ = panel([
            {"verdict": "failed", "findings": real_blocking("C2"), "evidence": []},
            {"verdict": "passed", "findings": [], "evidence": []}], repair=forged)
        self.addCleanup(harness.close)
        repaired = harness.tasks()[REPAIR_TASK_ID]
        artifact = [item for item in harness.store.list_artifacts(harness.run_id)
                    if item.task_id == repaired.id][-1]
        carried = json.loads(Path(artifact.location).read_text(encoding="utf-8"))["result"]
        self.assertNotIn("forged", [entry["artifact_id"] for entry in carried["reviewer_findings"]])


class StillRefused(unittest.TestCase):
    def test_a_repair_still_rejected_stops_negative_without_a_third_generation(self):
        harness, status = panel([
            {"verdict": "failed", "findings": real_blocking("C1"), "evidence": []},
            {"verdict": "failed", "findings": real_blocking("C1")[:1], "evidence": []},
        ])
        self.addCleanup(harness.close)
        self.assertEqual(status.run.state, RunState.BLOCKED)
        self.assertEqual(harness.backend.roles().count("repair_producer"), 1)
        self.assertEqual(harness.backend.roles().count("final_verifier"), 2)
        self.assertEqual(harness.conclusion().get("status"), None)

    def test_a_refusal_without_a_blocking_finding_stays_terminal(self):
        harness, status = panel([{"verdict": "failed", "findings": [OBSERVATION],
                                  "evidence": []}])
        self.addCleanup(harness.close)
        self.assertEqual(status.run.state, RunState.BLOCKED)
        self.assertNotIn("repair_producer", harness.backend.roles())
        reasons = [event.payload.get("reason") for event in harness.events("task.failed")]
        self.assertIn("final_verification_failed", reasons)

    def test_an_incomplete_blocking_finding_is_refused_not_repaired(self):
        harness, status = panel([{"verdict": "failed", "evidence": [], "findings": [
            {"severity": BLOCKING_SEVERITY, "statement": real_blocking("C1")[0]["statement"]}]}])
        self.addCleanup(harness.close)
        self.assertEqual(status.run.state, RunState.BLOCKED)
        self.assertNotIn("repair_producer", harness.backend.roles())

    def test_a_pass_contradicted_by_a_blocking_finding_is_never_ready(self):
        harness, status = panel([{"verdict": "passed", "findings": real_blocking("C2"),
                                  "evidence": []}])
        self.addCleanup(harness.close)
        self.assertEqual(status.run.state, RunState.BLOCKED)
        reasons = [event.payload.get("reason") for event in harness.events("task.failed")]
        self.assertIn("review_verdict_contradicts_blocking_findings", reasons)

    def test_a_repair_cannot_pass_without_its_own_valid_review(self):
        # La seconde review est invalide (constat bloquant incomplet) : rien n'est retenu.
        harness, status = panel([
            {"verdict": "failed", "findings": real_blocking("C1"), "evidence": []},
            {"verdict": "failed", "evidence": [],
             "findings": [{"severity": BLOCKING_SEVERITY, "statement": "x"}]},
        ])
        self.addCleanup(harness.close)
        self.assertEqual(status.run.state, RunState.BLOCKED)
        second = harness.tasks()[REPAIR_REVIEW_ID]
        self.assertIs(harness.store.get_latest_attempt(second.id).state, AttemptState.FAILED)


class Budget(unittest.TestCase):
    def test_a7_envelope_cannot_fund_the_branch_and_the_refusal_stays_terminal(self):
        # A7 réel : --budget 4 = 2 relecteurs + réconciliation + vérification finale.
        harness, status = panel([{"verdict": "failed", "findings": real_blocking("C1"),
                                  "evidence": []}], budget=4)
        self.addCleanup(harness.close)
        self.assertEqual(status.run.state, RunState.BLOCKED)
        topology = status.run.spec["multi_agent_topology"]
        self.assertEqual(topology["repair_continuation"],
                         {"available": False, "reason": "insufficient_invocation_budget"})
        self.assertNotIn("repair_producer", harness.backend.roles())
        self.assertLessEqual(len(harness.backend.calls), 4)

    def test_the_branch_is_funded_with_both_reviews_or_not_at_all(self):
        harness, status = panel([
            {"verdict": "failed", "findings": real_blocking("C2"), "evidence": []},
            {"verdict": "passed", "findings": [], "evidence": []},
        ], budget=6)
        self.addCleanup(harness.close)
        self.assertEqual(status.run.state, RunState.FINISHED)
        self.assertEqual(status.run.spec["multi_agent_topology"]["budget"]["invocation_limit"], 6)
        self.assertLessEqual(len(harness.backend.calls), 6)


if __name__ == "__main__":
    unittest.main()
