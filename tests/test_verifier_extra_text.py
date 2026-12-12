"""Phrase de Grok avant un refus conforme (réception V3, inv-v3c, run ef6a4c39).

La seconde vérification d'inv-v3c a rendu une phrase puis un document JSON unique,
conforme au contrat, de verdict `failed` (12 constats bloquants). Le core extrait déjà
ce document (`structured_output_extra_text_ignored`). Mais tout motif d'échec était
ensuite préfixé `structured_output_extra_text_unusable:` et le document écarté, y
compris quand le motif est le verdict lui-même : le refus restait un refus, mais il
était attribué au format et ses constats disparaissaient du rapport.

Un verdict négatif n'est pas un défaut de contrat : il garde son motif et son
document. Toute autre non-conformité d'un document repêché reste refusée en bloc
(tests/test_verifier_refusals_campaign2.py, tests/test_repair_continuation.py).
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import unittest
from pathlib import Path

from bounded_output import EXTRA_TEXT_IGNORED, decode_structured_output
from models import RunState, VerificationVerdict
from multi_agent import REPAIR_REVIEW_ID
from tests.test_interrogate_repair import REQUEST, PanelBackend, real_blocking
from tests.test_repair_continuation import Harness

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "campaign2_verifiers" / "V3C-final-verifier.txt"


class RawVerifierBackend(PanelBackend):
    """Une review donnée en texte est rendue telle quelle, comme le CLI l'a écrite."""

    def start(self, invocation, context):
        request = self._request(invocation.prompt)
        if request["role"] == "final_verifier" and self.reviews and isinstance(
                self.reviews[0], str):
            self.calls.append({"role": "final_verifier", "request": request,
                               "profile": invocation.profile["id"]})
            return {"output": self.reviews.pop(0)}
        return super().start(invocation, context)


class RealRefusalAfterASentence(unittest.TestCase):
    def run_panel(self, second_review):
        harness = Harness(RawVerifierBackend(reviews=[
            {"verdict": "failed", "findings": real_blocking("C2"), "evidence": ["reconcile"]},
            second_review]), request=REQUEST, method="interrogate")
        self.addCleanup(harness.close)
        status = harness.start()
        failures = [item.payload for item in harness.events("task.failed")
                    if item.payload.get("task") == REPAIR_REVIEW_ID]
        task = harness.tasks()[REPAIR_REVIEW_ID]
        reports = [json.loads(Path(item.location).read_text(encoding="utf-8"))
                   for item in harness.store.list_artifacts(harness.run_id)
                   if item.task_id == task.id]
        return harness, status, failures, reports

    def test_the_real_output_is_one_conforming_negative_document(self):
        text = FIXTURE.read_text(encoding="utf-8")
        self.assertFalse(text.lstrip().startswith("{"))  # phrase réelle de Grok
        answer = decode_structured_output(text, allow_surrounding_text=True)
        self.assertEqual(answer.diagnostics, (EXTRA_TEXT_IGNORED,))
        self.assertEqual(set(answer.payload), {"evidence", "findings", "verdict"})
        self.assertEqual(answer.payload["verdict"], "failed")

    def test_a_negative_verdict_keeps_its_reason_and_its_findings(self):
        harness, status, failures, reports = self.run_panel(FIXTURE.read_text(encoding="utf-8"))
        self.assertEqual(status.run.state, RunState.BLOCKED)  # jamais APPROVED
        self.assertEqual([item["reason"] for item in failures], ["final_verification_failed"])
        self.assertEqual([item["result"]["verdict"] for item in reports], ["failed"])
        self.assertTrue(any(finding.get("severity") == "blocking"
                            for finding in reports[0]["result"]["findings"]))
        self.assertEqual(harness.reviews()[-1].verdict, VerificationVerdict.FAILED)

    def test_the_sentence_changes_nothing_the_bare_document_gives_the_same_outcome(self):
        text = FIXTURE.read_text(encoding="utf-8")
        bare = text[text.index("{"):]
        _, framed_status, framed, _ = self.run_panel(text)
        _, bare_status, alone, _ = self.run_panel(bare)
        self.assertEqual(framed_status.run.state, bare_status.run.state)
        self.assertEqual([item["reason"] for item in framed], [item["reason"] for item in alone])

    def test_a_non_conforming_document_after_a_sentence_is_still_discarded(self):
        _, status, failures, reports = self.run_panel(
            "Checked. " + json.dumps({"verdict": "failed", "findings": []}))
        self.assertEqual(status.run.state, RunState.BLOCKED)
        self.assertEqual(len(failures), 1)
        self.assertTrue(failures[0]["reason"].startswith("structured_output_extra_text_unusable:"))
        self.assertEqual([item["result"] for item in reports], [None])

    def test_two_documents_after_a_sentence_stay_refused(self):
        one = json.dumps({"verdict": "failed", "findings": [], "evidence": ["a"]})
        _, status, failures, _ = self.run_panel(f"First: {one}\nSecond: {one}")
        self.assertEqual(status.run.state, RunState.BLOCKED)
        self.assertEqual([item["reason"] for item in failures], ["multi_agent_output_invalid_json"])

    def test_a_passed_verdict_with_blocking_findings_after_a_sentence_is_refused(self):
        payload = json.loads(FIXTURE.read_text(encoding="utf-8")[
            FIXTURE.read_text(encoding="utf-8").index("{"):])
        payload["verdict"] = "passed"
        _, status, failures, _ = self.run_panel("Done. " + json.dumps(payload, ensure_ascii=False))
        self.assertEqual(status.run.state, RunState.BLOCKED)
        self.assertEqual(len(failures), 1)
        self.assertIn("review_verdict_contradicts_blocking_findings", failures[0]["reason"])


if __name__ == "__main__":
    unittest.main()
