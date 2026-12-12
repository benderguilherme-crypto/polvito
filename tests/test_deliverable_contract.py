"""Le contrat du livrable accepté à l'entrée survit jusqu'à la vérification.

Un gabarit de rôle ne peut pas lui substituer une autre structure. Les tests
traversent la vraie compilation (SuperMode, routeur, compilation multi-agents)
et la vraie validation de forme, sans aucune invocation fournisseur.
"""

from __future__ import annotations

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import copy
import json
import unittest
from pathlib import Path

from methodology import MethodologyCatalog
from multi_agent import (
    REPAIR_REVIEW_CRITERIA, REVIEW_SUBSTANCE_CRITERIA,
    compile_multi_agent_tasks,
    requested_output_fields,
)
from routing import IntelligenceRouter
from supermode import SuperMode


ROOT = Path(__file__).resolve().parent.parent
ROUTER = json.loads((ROOT / "router.json").read_text())

HOW_REQUEST = (
    "Explique comment l'annulation passe de cancel() au worker et au "
    "checkpoint. Réponds en JSON avec flow, invariants, evidence et unknowns."
)
HOW_BRIEF = (
    HOW_REQUEST
    + "\n\nAcceptance criteria:\n- Ordre du signal\n- Checkpoint avant arrêt"
    + "\n- Limites explicites"
)

# Sortie réellement produite le 20/09 par le parcours How avant correction :
# la synthèse exposait `contracts` au lieu de `invariants`. Conservée ici
# comme exemple rejeté, jamais comme attendu.
HISTORICAL_SYNTHESIS = {
    "architecture": [{"component": "Job.cancel()"}],
    "contracts": ["L'annulation est coopérative: cancel() n'arrête pas le worker."],
    "evidence": [{"artifact_id": "workspace:jobs.py", "lines": "6-7"}],
    "flow": ["1. Un appelant invoque Job.cancel()."],
    "summary": "Le passage de cancel() au worker repose sur un drapeau partagé.",
    "unknowns": ["Qui appelle worker_tick() et à quelle fréquence."],
}


def _profiles() -> dict:
    producer = copy.deepcopy(ROUTER["profiles"]["codex-default"])
    reviewer = copy.deepcopy(ROUTER["profiles"]["codex-default"])
    reviewer["id"] = "codex-review-b"
    reviewer["capabilities"] = {**reviewer["capabilities"], "review": "validated"}
    reviewer["options"] = copy.deepcopy(producer["options"])
    reviewer["options"]["qualifications"] = {
        **producer["options"]["qualifications"], "general": 0.5, "investigation": 0.5,
    }
    return {"codex-default": producer, "codex-review-b": reviewer}


def _compiled_how(request: str = HOW_BRIEF) -> dict[str, dict]:
    """Compilation réelle : décision, autorité figée, puis programme."""

    profiles = _profiles()
    decision = SuperMode(MethodologyCatalog(ROOT)).plan(request)
    router = IntelligenceRouter(profiles, planner=None)
    plan = router.apply_frozen_authority(
        router.plan(request, workspace=str(ROOT)),
        task_type=decision.task_type,
        needs_write=decision.write_intent,
        methodology=decision.selected_methodology,
    )
    compiled = compile_multi_agent_tasks(
        decision.selected_methodology,
        request=request,
        repository_path=str(ROOT),
        routing_plan=plan.as_dict(),
    )
    return {task["multi_agent"]["role"]: task for task in compiled.tasks}


def _missing_fields(payload: dict, contract: dict) -> set[str]:
    """Réplique exacte du contrôle de forme de ProgramCoordinator."""

    return set(contract) - set(payload)


class DeliverableContractTests(unittest.TestCase):
    def test_requested_fields_are_read_from_the_entry_request(self):
        self.assertEqual(
            requested_output_fields(HOW_REQUEST),
            ("flow", "invariants", "evidence", "unknowns"),
        )

    def test_synthesizer_receives_the_requested_contract(self):
        roles = _compiled_how()
        contract = roles["how_synthesizer"]["multi_agent"]["output_contract"]
        # Réserves des enquêteurs : obligation du core, jamais retirée par la forme
        # demandée (réel, 28 oct. : lectures refusées pour « réserves perdues »).
        self.assertEqual(
            set(contract),
            {"flow", "invariants", "evidence", "unknowns", "reservations_carried"},
        )
        self.assertNotIn("contracts", contract)
        self.assertEqual(
            roles["how_synthesizer"]["multi_agent"]["deliverable_contract_source"],
            "request",
        )

    def test_verifier_receives_the_same_requirement(self):
        roles = _compiled_how()
        verifier = roles["final_verifier"]["multi_agent"]
        self.assertEqual(
            set(verifier["reviewed_deliverable_contract"]),
            {"flow", "invariants", "evidence", "unknowns", "reservations_carried"},
        )
        self.assertTrue(
            any("invariants" in item for item in verifier["criteria"]),
            verifier["criteria"],
        )

    def test_verifier_keeps_its_own_verdict_shape(self):
        """Aligner la review ne change pas la forme du verdict qu'elle rend."""

        verifier = _compiled_how()["final_verifier"]["multi_agent"]
        self.assertEqual(
            set(verifier["output_contract"]), {"verdict", "findings", "evidence"}
        )

    def test_proof_obligation_survives_a_request_that_omits_it(self):
        roles = _compiled_how(
            "Explique comment marche l'annulation. "
            "Réponds en JSON avec flow et invariants."
        )
        contract = roles["how_synthesizer"]["multi_agent"]["output_contract"]
        self.assertEqual(set(contract),
                         {"flow", "invariants", "evidence", "reservations_carried"})

    def test_no_explicit_format_keeps_the_role_default(self):
        roles = _compiled_how("Explique comment marche l'annulation dans ce module.")
        contract = roles["how_synthesizer"]["multi_agent"]["output_contract"]
        self.assertIn("contracts", contract)
        self.assertNotIn("invariants", contract)
        # Sans forme demandée, l'alignement n'ajoute aucun critère de forme.
        # Les obligations de fond de la review, elles, ne dépendent pas de
        # l'énumération de champs par le demandeur : elles sont toujours dues.
        criteria = roles["final_verifier"]["multi_agent"].get("criteria", [])
        self.assertFalse(
            [item for item in criteria if "requested fields" in item], criteria
        )
        # how porte la correction unique : sa review reçoit en plus la forme des
        # constats bloquants exploitables (REPAIR_REVIEW_CRITERIA), rien d'autre.
        self.assertEqual(tuple(criteria),
                         (*REVIEW_SUBSTANCE_CRITERIA, *REPAIR_REVIEW_CRITERIA))

    def test_contracts_is_not_globally_renamed(self):
        """Le défaut de rôle garde son vocabulaire ; seule la demande prime."""

        source = (ROOT / "multi_agent.py").read_text()
        self.assertIn('"contracts": "list"', source)

    def test_historical_output_is_rejected_without_calling_a_reviewer(self):
        contract = _compiled_how()["how_synthesizer"]["multi_agent"]["output_contract"]
        missing = _missing_fields(HISTORICAL_SYNTHESIS, contract)
        self.assertEqual(missing, {"invariants", "reservations_carried"})
        self.assertEqual(
            "multi_agent_output_missing_fields:" + ",".join(sorted(missing)),
            "multi_agent_output_missing_fields:invariants,reservations_carried",
        )

    def test_a_conforming_output_passes_the_same_check(self):
        contract = _compiled_how()["how_synthesizer"]["multi_agent"]["output_contract"]
        conforming = {
            "flow": ["1. cancel() positionne cancel_requested."],
            "invariants": ["checkpoint est affecté avant SIGTERM."],
            "evidence": [{"artifact_id": "workspace:jobs.py", "lines": "9-13"}],
            "unknowns": ["La cible de send_signal()."],
            "reservations_carried": [],
        }
        self.assertEqual(_missing_fields(conforming, contract), set())

    def test_other_methodologies_follow_the_same_rule(self):
        compiled = compile_multi_agent_tasks(
            "architect",
            request=(
                "Conçois l'architecture de la livraison d'événements. "
                "Réponds en JSON avec decision, rationale, tradeoffs, evidence."
            ),
            repository_path=str(ROOT),
            routing_plan={
                "task_type": "architecture", "complexity": "medium", "risk": "medium",
                "topology": "solo", "needs_write": False,
                "team": {"candidates": ["codex-default"], "writer": None,
                         "reviewer": "codex-review-b", "judge": None,
                         "synthesizer": None},
            },
        )
        roles = {task["multi_agent"]["role"]: task for task in compiled.tasks}
        terminal = roles["architecture_synthesizer"]["multi_agent"]["output_contract"]
        self.assertEqual(
            set(terminal) - {"obligation_coverage"},
            {"decision", "rationale", "tradeoffs", "evidence"},
        )


class SealedArtifactsUntouchedTests(unittest.TestCase):
    """La campagne scellée reste hors de portée de cette correction."""

    SEALED = Path("/private/tmp/potato-pstack-final-8afcab2/prepared-v5")

    def test_frozen_oracle_still_requires_invariants(self):
        oracle = self.SEALED / "oracles" / "how-cancellation-flow.json"
        if not oracle.is_file():
            self.skipTest("campagne scellée absente de cette machine")
        rubric = json.loads(oracle.read_text())["rubric"]
        self.assertEqual(
            rubric["required_fields"], ["flow", "invariants", "evidence", "unknowns"]
        )


if __name__ == "__main__":
    unittest.main()
