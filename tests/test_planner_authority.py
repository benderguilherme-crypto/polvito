"""Contrat planner / autorité : bornes transmises, une seule correction, refus définitifs.

Les deux propositions réelles refusées pendant les pilotes A/B sont rejouées
telles quelles (`fixtures/planner_proposals`). Aucun modèle n'est appelé : le
planner est un faux qui rend une séquence de réponses et compte ses appels.
Ces tests prouvent le contrat du cœur, pas le comportement du planner réel.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import io
import json
import sqlite3
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from multi_agent import _final_verifier
from planner import parse_proposal
from routing import (
    ARENA_VERIFIER_CAPABILITIES, JUDGE_CAPABILITIES, WRITER_CAPABILITIES,
    IntelligenceRouter, PlanValidationError,
)
from test_arena_write_intent import profile
from test_selection_common_plan import CommonPlanTests, POOL, T1
from selection_trial import campaign_state, file_sha256

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "planner_proposals"
PILOT1 = (FIXTURES / "pilot1_t1.txt").read_text(encoding="utf-8")
REPLAY = (FIXTURES / "replay_t1.txt").read_text(encoding="utf-8")
REQUEST = "compare deux approches contestées : " + T1
EXECUTION = {"write_isolated_workspace", "execute_commands", "write_code"}


class SequencePlanner:
    """Rend les réponses dans l'ordre ; retient chaque contexte reçu."""

    def __init__(self, *answers):
        self.answers, self.calls, self.requests, self.contexts = list(answers), 0, [], []

    def propose(self, request, context):
        self.calls += 1
        self.requests.append(request)
        self.contexts.append(context)
        answer = self.answers[min(self.calls, len(self.answers)) - 1]
        return answer if isinstance(answer, str) else json.dumps(answer)


def corrected(raw):
    """La proposition réelle ramenée dans l'autorité, sans changer la demande."""
    proposal = parse_proposal(raw)
    allowed = allowed_for(proposal["task_type"], proposal["topology"], proposal["needs_write"])
    # La répartition proposée est laissée vide : le sélecteur affecte les modèles.
    return {**{key: value for key, value in proposal.items() if key != "units"},
            "capabilities": [item for item in proposal["capabilities"] if item in allowed],
            "playbooks": ["arena"], "team": {}}


def allowed_for(task_type, topology, needs_write, table="capabilities"):
    key = f"{task_type}/{topology}" + (
        f"/{'write' if needs_write else 'readonly'}" if table == "capabilities" else "")
    authority = IntelligenceRouter.planner_authority()
    [group] = [item for item in authority[table] if key in item["for"]]
    return set(group["allowed"])


def router(planner):
    # Configuration des pilotes reproduite : mêmes identifiants de profils que les
    # propositions réelles archivées, profils fictifs (aucun modèle appelé).
    inventory = {name: profile(name, family) for name, family in (
        ("claude-default", "anthropic"), ("codex-default", "openai"),
        ("grok-default", "xai"))}
    return IntelligenceRouter(inventory, planner=planner)


class RealRefusalTests(unittest.TestCase):
    def test_replay_t1_is_refused_with_the_real_reasons(self):
        planner = SequencePlanner(REPLAY, REPLAY)
        with self.assertRaisesRegex(PlanValidationError, "refused twice") as refused:
            router(planner).plan(REQUEST, workspace=".")
        self.assertIn("execute_commands", str(refused.exception))
        self.assertEqual(planner.calls, 2)
        # La correction transmet le motif exact et la proposition refusée, pour la
        # même demande : le sens de la demande n'est jamais modifié.
        correction = planner.contexts[1]["correction"]
        self.assertIn("execute_commands", correction["refusal"])
        self.assertEqual(correction["refused_proposal"], parse_proposal(REPLAY))
        self.assertEqual(planner.requests, [REQUEST, REQUEST])
        self.assertNotIn("correction", planner.contexts[0])

    def test_pilot1_t1_review_is_accepted_but_invented_playbooks_are_refused(self):
        planner = SequencePlanner(PILOT1, PILOT1)
        with self.assertRaisesRegex(PlanValidationError, "not allowlisted") as refused:
            router(planner).plan(REQUEST, workspace=".")
        self.assertIn("concurrency_race_analysis", str(refused.exception))
        self.assertIn("allows", str(refused.exception))  # les playbooks permis sont nommés

    def test_arena_units_are_refused(self):
        proposal = {**corrected(REPLAY), "units": parse_proposal(REPLAY)["units"]}
        with self.assertRaisesRegex(PlanValidationError, "only allowed for swarm"):
            router(SequencePlanner(proposal, proposal)).plan(REQUEST, workspace=".")


class CorrectionTests(unittest.TestCase):
    def test_an_invalid_proposal_then_a_valid_correction_is_accepted(self):
        planner = SequencePlanner(REPLAY, corrected(REPLAY))
        plan = router(planner).plan(REQUEST, workspace=".")
        self.assertEqual(planner.calls, 2)
        self.assertEqual((plan.topology, plan.task_type), ("arena", "judgment"))
        # Le plan garde sa borne : la correction n'a rien élargi.
        self.assertEqual(set(plan.capabilities), {"read_workspace", "structured_output",
                                                   "judge"})
        self.assertFalse(set(plan.capabilities) & EXECUTION)

    def test_a_valid_first_proposal_needs_one_call(self):
        planner = SequencePlanner(corrected(REPLAY))
        router(planner).plan(REQUEST, workspace=".")
        self.assertEqual(planner.calls, 1)

    def test_two_invalid_proposals_fail_definitively_without_a_third_call(self):
        bad = {**corrected(REPLAY), "capabilities": ["write_code"]}
        planner = SequencePlanner(REPLAY, bad, corrected(REPLAY))
        with self.assertRaisesRegex(PlanValidationError, "refused twice.*write_code"):
            router(planner).plan(REQUEST, workspace=".")
        self.assertEqual(planner.calls, 2)

    def test_unreadable_output_keeps_the_previous_behaviour(self):
        planner = SequencePlanner("not json", corrected(REPLAY))
        plan = router(planner).plan(REQUEST, workspace=".")
        self.assertEqual((planner.calls, plan.topology), (2, "arena"))
        self.assertNotIn("correction", planner.contexts[1])
        planner = SequencePlanner("not json", "still not json")
        self.assertEqual(router(planner).plan(REQUEST, workspace=".").execution_status,
                         "routing_unresolved")
        self.assertEqual(planner.calls, 2)


class AuthorityTableTests(unittest.TestCase):
    """La table transmise est exactement ce que la validation applique ensuite."""

    def proposal(self, task_type, topology, needs_write, capabilities, playbooks):
        proposal = {"task_type": task_type, "complexity": "medium", "risk": "medium",
                    "topology": topology, "needs_write": needs_write, "team": {},
                    "capabilities": sorted(capabilities), "playbooks": sorted(playbooks),
                    "reason": "authority table check"}
        if topology == "swarm":
            write = needs_write and False
            proposal["units"] = [{"id": "unit-1", "objective": "inspect", "write": write,
                                  "required_capabilities": ["read_workspace"]}]
        return proposal

    def test_every_listed_combination_validates_and_nothing_beyond(self):
        checked = 0
        for task_type in ("bug_fix", "feature", "architecture", "review", "judgment",
                          "investigation"):
            for topology in ("solo", "arena", "swarm"):
                for needs_write in (False, True):
                    if topology == "swarm" and needs_write:
                        continue
                    capabilities = allowed_for(task_type, topology, needs_write)
                    playbooks = allowed_for(task_type, topology, needs_write, "playbooks")
                    good = self.proposal(task_type, topology, needs_write, capabilities,
                                         playbooks)
                    instance = router(SequencePlanner(good))
                    instance._validated_proposal(instance._proposal_dimensions(good), good)
                    for extra in sorted({"execute_commands", "write_code", "review",
                                         "judge"} - capabilities):
                        bad = {**good, "capabilities": [*good["capabilities"], extra]}
                        with self.assertRaises(PlanValidationError):
                            instance._validated_proposal(instance._proposal_dimensions(bad),
                                                         bad)
                    checked += 1
        self.assertGreaterEqual(checked, 30)

    def test_a_readonly_plan_never_gets_write_or_execution(self):
        for group in IntelligenceRouter.planner_authority()["capabilities"]:
            if any(key.endswith("/readonly") for key in group["for"]):
                self.assertFalse(set(group["allowed"]) & EXECUTION, group)

    def test_compiled_arena_roles_fit_every_arena_entry(self):
        verifier = set(_final_verifier("arena", "synthesis", None, "alpha")
                       ["required_capabilities"])
        authority = IntelligenceRouter.planner_authority()
        self.assertEqual(set(authority["compiled_roles"]["arena"]["final_verifier"]), verifier)
        for group in authority["capabilities"]:
            if any("/arena/" in key for key in group["for"]):
                self.assertLessEqual(verifier | JUDGE_CAPABILITIES, set(group["allowed"]))

    def test_the_planner_context_carries_the_authority(self):
        planner = SequencePlanner(corrected(REPLAY))
        router(planner).plan(REQUEST, workspace=".")
        self.assertEqual(planner.contexts[0]["authority"],
                         IntelligenceRouter.planner_authority())

    def test_writer_and_arena_verifier_sets_are_the_routing_registries(self):
        authority = IntelligenceRouter.planner_authority()
        self.assertEqual(set(authority["units"]["write_unit_capabilities"]), WRITER_CAPABILITIES)
        self.assertEqual(set(authority["compiled_roles"]["arena"]["final_verifier"]),
                         ARENA_VERIFIER_CAPABILITIES)


class CorrectedCommonPlanTests(CommonPlanTests):
    """Bout en bout : plan commun corrigé une fois, rejoué à l'identique par A et B."""

    def setUp(self):
        super().setUp()
        self.planner = SequencePlanner(REPLAY, corrected(REPLAY))

    def test_a_corrected_common_plan_is_frozen_and_replayed_by_both_arms(self):
        common = self.plan()
        self.assertEqual((self.planner.calls, common["planner_attempts"]), (2, 2))
        self.assertEqual(parse_proposal(common["proposal"]), corrected(REPLAY))
        run_a, run_b = self.arm("current"), self.arm("calibrated")
        self.assertEqual(self.planner.calls, 2)  # les bras rejouent, sans appel
        plans = [json.loads(item[1])["tasks"][0]["routing_plan"] for item in (run_a, run_b)]
        for name in ("task_type", "topology", "playbooks", "capabilities"):
            self.assertEqual(plans[0][name], plans[1][name])
        # Le plan figé est contrôlé au routage et sur l'enveloppe compilée (arrêt sinon) ;
        # les deux bras portent la preuve du même plan commun.
        evidence = [json.loads(item[1])["selection_trial"] for item in (run_a, run_b)]
        self.assertEqual({item["common_plan_sha256"] for item in evidence},
                         {file_sha256(self.plan_file)})
        self.assertFalse(campaign_state(self.campaign)["stopped"])

    def test_a_twice_refused_common_plan_stops_the_campaign(self):
        self.planner = SequencePlanner(REPLAY, REPLAY)
        with self.assertRaises(SystemExit):
            self.plan()
        state = campaign_state(self.campaign)
        self.assertTrue(state["stopped"])
        self.assertIn("refused twice", state["stop_reason"])
        self.assertEqual(self.planner.calls, 2)

    # Hérités et rejoués avec ce planner : seuls ceux qui ont un sens ici restent.
    test_one_planner_call_two_selectors_same_method = None
    test_a_forbidden_plan_is_refused_counted_and_stops_the_campaign = None
    test_without_trial_options_the_planner_is_called_live_as_before = None


if __name__ == "__main__":
    unittest.main()
