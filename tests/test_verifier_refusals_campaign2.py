"""Refus du vérificateur final de campaign-2 (C1, A7, C2), rejoués sur leurs sorties réelles.

Diagnostic établi sur les traces du 16 oct. : aucun des trois n'est un défaut de
décodage. C1 et A7 (Grok) écrivent une phrase avant un document JSON unique et
conforme, que le core extrait déjà (`structured_output_extra_text_ignored`) ; leur
verdict est réellement `failed`. C2 (Codex) rend un JSON nu, verdict `failed`
fondé sur le format attendu de l'artefact.

Depuis la continuation de réparation d'interrogate (tests/test_interrogate_repair.py),
le vérificateur reçoit le contrat de constat bloquant. Ces sorties d'avant ne le
portent pas (`blocking: true`, sans `severity`) : rejouées, elles restent un refus
terminal motivé, sans réparation ni faux READY. Une réponse conforme entourée de
prose reste acceptée, une réponse ambiguë reste refusée.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import unittest
from pathlib import Path

from bounded_output import EXTRA_TEXT_IGNORED, decode_structured_output
from models import RunState
import tests.test_multi_agent_intelligence as intelligence
from tests.test_multi_agent_intelligence import MultiAgentBackend

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "campaign2_verifiers"
CONTRACT = {"evidence": "list", "findings": "list", "verdict": "passed|failed|insufficient_evidence"}


def raw(name):
    return (FIXTURES / f"{name}-final-verifier.txt").read_text(encoding="utf-8")


class RealOutputs(unittest.TestCase):
    def test_c1_and_a7_are_one_conforming_document_after_a_sentence(self):
        for name in ("C1", "A7"):
            text = raw(name)
            self.assertFalse(text.lstrip().startswith("{"), name)  # préambule réel
            with self.assertRaises(json.JSONDecodeError):
                decode_structured_output(text)  # chemin strict
            answer = decode_structured_output(text, allow_surrounding_text=True)
            self.assertEqual(answer.diagnostics, (EXTRA_TEXT_IGNORED,))
            self.assertEqual(set(answer.payload), set(CONTRACT), name)
            self.assertEqual(answer.payload["verdict"], "failed", name)  # vrai refus
            self.assertTrue(any(item.get("blocking") for item in answer.payload["findings"]), name)

    def test_c2_is_a_bare_document_with_a_real_negative_verdict(self):
        answer = decode_structured_output(raw("C2"))
        self.assertEqual(answer.diagnostics, ())
        self.assertEqual(answer.payload["verdict"], "failed")
        self.assertIn("Agreement Map", json.dumps(answer.payload, ensure_ascii=False))

    def test_two_documents_stay_ambiguous_and_refused(self):
        body = raw("C1")
        start = body.index("{")
        doubled = body + "\n" + body[start:]
        with self.assertRaises(json.JSONDecodeError):
            decode_structured_output(doubled, allow_surrounding_text=True)


class _VerifierBackend(MultiAgentBackend):
    def __init__(self, final_output):
        super().__init__()
        self.final_output = final_output

    def start(self, invocation, context):
        handle = super().start(invocation, context)
        if self.calls and self.calls[-1]["role"] == "final_verifier":
            handle = dict(handle, output=self.final_output)
        return handle


class InterrogateReplay(unittest.TestCase):
    """Le vrai ProgramCoordinator d'interrogate, vérificateur final = sortie réelle."""

    def replay(self, final_output):
        helper = intelligence.MultiAgentIntelligenceTests()
        temporary, _, _, store, coordinator, compiled, backend = helper._run(
            "interrogate", "review this change in depth", fanout=2,
            backend=_VerifierBackend(final_output))
        with temporary, store:
            status = coordinator.start(compiled.program_spec)
            reasons = [event.payload.get("reason") for event in store.list_events(status.run.id)
                       if event.event_type == "task.failed"]
        return status, reasons

    def assert_terminal_contract_refusal(self, status, reasons, prefix=""):
        self.assertEqual(status.run.state, RunState.BLOCKED)
        self.assertTrue(any(str(item).startswith(prefix + "reviewer_finding_contract_invalid:")
                            for item in reasons), reasons)

    def test_real_c1_refusal_is_reproduced_as_a_genuine_negative_verdict(self):
        status, reasons = self.replay(raw("C1"))
        self.assert_terminal_contract_refusal(status, reasons, "structured_output_extra_text_unusable:")

    def test_real_a7_refusal_is_reproduced_the_same_way(self):
        status, reasons = self.replay(raw("A7"))
        self.assert_terminal_contract_refusal(status, reasons, "structured_output_extra_text_unusable:")

    def test_the_sentence_is_not_the_cause_the_same_document_alone_is_refused(self):
        document = raw("C1")[raw("C1").index("{"):]
        payload = json.loads(document[:document.rindex("}") + 1])
        status, reasons = self.replay(json.dumps(payload))
        self.assert_terminal_contract_refusal(status, reasons)

    def test_a_conforming_passed_verdict_after_a_sentence_is_accepted(self):
        status, _ = self.replay("I'll verify the artifact first. " + json.dumps(
            {"verdict": "passed", "findings": [], "evidence": ["source artifact"]}))
        self.assertEqual(status.run.state, RunState.FINISHED)

    def test_a_passed_verdict_missing_a_contract_field_is_refused(self):
        status, reasons = self.replay("Checked. " + json.dumps({"verdict": "passed", "findings": []}))
        self.assertEqual(status.run.state, RunState.BLOCKED)
        self.assertTrue(any(str(item).startswith("structured_output_extra_text_unusable:")
                            for item in reasons), reasons)

    def test_two_passed_documents_are_refused(self):
        one = json.dumps({"verdict": "passed", "findings": [], "evidence": ["a"]})
        status, reasons = self.replay(f"First: {one}\nSecond: {one}")
        self.assertEqual(status.run.state, RunState.BLOCKED)
        self.assertIn("multi_agent_output_invalid_json", reasons)


if __name__ == "__main__":
    unittest.main()
