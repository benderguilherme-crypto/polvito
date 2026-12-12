"""Refus réels de l'essai /why et /teach (12 oct 2026), transformés en régressions.

Les réponses et verdicts ci-dessous gardent le format réellement observé
(anonymisé : dépôt fictif « shop »). Causes :
- why : `sources_consulted` exigé par why@1 mais absent du contrat du synthétiseur
  (contrat producteur ≠ contrat vérifié), et R100 affirmé sans source ;
- how/teach : `key_concepts` exigé par how@1 et par la demande, absent du contrat.
Le contrôle mécanique de complétude doit maintenant refuser ces anciennes formes
dès la production, et le producteur doit recevoir le sens de ces champs.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import unittest

from models import RunState

try:
    import tests.test_multi_agent_intelligence as mai
except ImportError:
    import test_multi_agent_intelligence as mai

# Forme réelle de la synthèse why refusée (sans sources_consulted, R100 en fait établi).
REAL_WHY = {
    "conclusion": "unit_price applique une remise de 10 % lorsque l'article est loyal.",
    "established_facts": [
        "pricing.py:4-7 retourne base * (1 - LOYALTY_RATE) si item.get(\"loyal\").",
        "Le renommage de price.py vers pricing.py au commit 4bc0f129 était un renommage "
        "R100 et n'a pas modifié cette logique."],
    "proven_historical_reasons": ["Le commit 63a8a398 affirme une demande marketing."],
    "plausible_reasons": [], "hypotheses": [], "evidence": ["pricing.py:4-7"],
    "unknowns": ["Aucun ticket ne corrobore la demande."],
}
# Forme réelle de la synthèse how refusée (concepts seulement cités en passant).
REAL_HOW = {
    "summary": "main.py déclenche le calcul, checkout.py agrège, pricing.py calcule.",
    "architecture": [{"component": "checkout.py", "responsibility": "agrège le panier"}],
    "flow": [{"step": 1, "operation": "main.py appelle checkout.total"}],
    "contracts": ["checkout.total rend la somme arrondie"],
    "evidence": ["checkout.py:4-5"], "unknowns": ["Une base absente lève KeyError."],
}


class Backend(mai.MultiAgentBackend):
    """Backend de test dont un rôle rend exactement une forme donnée."""

    def __init__(self, role, payload):
        super().__init__()
        self.forced_role, self.payload = role, payload

    def start(self, invocation, context):
        handle = super().start(invocation, context)
        call = self.calls[-1]
        if call["role"] == self.forced_role:
            payload = dict(self.payload)
            if payload.pop("carry_all", False):
                # Le producteur reporte chaque réserve reçue, avec sa destination.
                payload["reservations_carried"] = [
                    {"id": item["id"], "kept_in": "unknowns", "reason": "kept as stated"}
                    for item in call["request"].get("upstream_reservations_untrusted_data", [])]
            return {"output": json.dumps(payload)}
        return handle


class ContractTests(unittest.TestCase):
    _compiled = mai.MultiAgentIntelligenceTests._compiled
    _run = mai.MultiAgentIntelligenceTests._run

    def run_with(self, method, role, payload):
        temporary, _, _, store, coordinator, compiled, backend = self._run(
            method, f"{method} question about this system", fanout=2,
            backend=Backend(role, payload))
        with temporary, store:
            status = coordinator.start(compiled.program_spec)
            reasons = [event.payload.get("reason") for event in store.list_events(status.run.id)
                       if event.event_type == "task.failed"]
        request = next(call["request"] for call in backend.calls if call["role"] == role)
        return status, reasons, request

    def test_old_why_form_is_refused_before_review_and_the_field_is_explained(self):
        status, reasons, request = self.run_with("why", "causal_synthesizer", REAL_WHY)
        self.assertNotEqual(status.run.state, RunState.FINISHED)
        # Champ obligatoire absent : refus mécanique qui le nomme (missing_fields ou
        # invalid_lists selon le contrôle qui parle en dernier).
        self.assertTrue(any(str(reason).startswith("multi_agent_output_")
                            and "sources_consulted" in str(reason).split(":")[-1].split(",")
                            for reason in reasons), reasons)
        self.assertEqual(request["output_contract"]["sources_consulted"], "list")
        self.assertTrue(any(rule.startswith("sources_consulted: one entry per source")
                            for rule in request["rules"]))
        self.assertTrue(any("established fact only if a cited source shows it" in rule
                            for rule in request["rules"]))

    def test_complete_why_form_reaches_the_real_verifier(self):
        complete = {**REAL_WHY, "carry_all": True, "sources_consulted": [
            "git history: pricing.py, commits 2c1b8a5 63a8a39 4bc0f12",
            "issue tracker: not consulted (no access in this run)"]}
        status, reasons, _ = self.run_with("why", "causal_synthesizer", complete)
        self.assertEqual(status.run.state, RunState.FINISHED)
        self.assertFalse([reason for reason in reasons if "missing_fields" in str(reason)])

    def test_old_how_form_is_refused_and_concepts_are_requested(self):
        status, reasons, request = self.run_with("how", "how_synthesizer", REAL_HOW)
        self.assertNotEqual(status.run.state, RunState.FINISHED)
        # Champ obligatoire absent : refus mécanique qui le nomme (missing_fields ou
        # invalid_lists selon le contrôle qui parle en dernier).
        self.assertTrue(any(str(reason).startswith("multi_agent_output_")
                            and "key_concepts" in str(reason).split(":")[-1].split(",")
                            for reason in reasons), reasons)
        self.assertEqual(request["output_contract"]["key_concepts"], "list")
        self.assertEqual(request["output_contract"]["gotchas"], "optional list")
        rules = " ".join(request["rules"])
        self.assertIn("key_concepts:", rules)
        self.assertIn("Quote code literals verbatim", rules)

    def test_complete_how_form_finishes(self):
        complete = {**REAL_HOW, "carry_all": True, "key_concepts": [
            "panier : liste de dict {base, loyal} (main.py:4)",
            "LOYALTY_RATE : constante de module partagée par import (discount.py:2)"],
            "gotchas": ["une base absente lève KeyError (pricing.py:6)"]}
        status, reasons, _ = self.run_with("how", "how_synthesizer", complete)
        self.assertEqual(status.run.state, RunState.FINISHED)


if __name__ == "__main__":
    unittest.main()
