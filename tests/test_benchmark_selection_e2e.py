"""Bout en bout : benchmark noté → résultat → compilation → lecture calibrée → choix.

La chaîne réelle est exercée : `BenchmarkHarness.run` (fixture git, preuves écrites
une fois, notation par la grille figée du cas, `results.jsonl`), puis
`compile_qualifications` et `load_qualifications` (instantané canonique), puis
`select_profile_for_role`. Seule la réponse du modèle est scriptée ; son audit a la
forme exacte de `AgentAloneAdapter` (un profil lancé, un fournisseur). Les
comparaisons Arena passent par le vrai `ResourceGovernor.record_outcomes`.
Runtime temporaire isolé, aucun appel de modèle.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import unittest
from pathlib import Path

from arena_outcomes import ARENA_SIGNAL
from benchmark import BenchmarkHarness, SystemOutput, get_case
from execution_roles import evidence_keys
from performance import PerformanceSnapshot
from qualification import compile_qualifications, load_qualifications
from selection import calibrated_policy, proven_below_floor, select_profile_for_role

from test_outcome_qualification import OutcomeQualificationFixture
from test_selection_calibration import profile

ARCHITECTURE = get_case("architecture-event-delivery")
REVIEW = get_case("review-auth-cache")
SYSTEM_PROFILE = {"codex": "codex-default", "claude": "claude-default", "grok": "grok-default"}
CALIBRATED = calibrated_policy("quality_first")


def answer(case, good):
    """Réponse que la vraie grille du cas accepte (exemple figé) ou refuse."""
    if good:
        return json.dumps(case.rubric["passing_example"], ensure_ascii=False)
    fields = case.rubric["required_fields"]
    return json.dumps({field: "réponse sans les termes exigés" for field in fields})


class ScriptedAgent:
    """Remplace seulement le CLI : même audit que AgentAloneAdapter, réponse scriptée."""

    def __init__(self, profile_id, outcomes):
        self.profile_id, self.outcomes = profile_id, list(outcomes)

    def run(self, case, fixture, runtime_root, system):
        good = self.outcomes.pop(0)
        return SystemOutput("completed", final_output=answer(case, good), audit={
            "profile_id": self.profile_id, "provider": f"adapter-{self.profile_id}",
            "agents_launched": [self.profile_id], "topology_executed": "solo",
            "fallback_used": False,
        })


class BenchmarkToSelectionTests(OutcomeQualificationFixture):
    PROFILES = [profile("codex-default"), profile("claude-default"), profile("grok-default")]

    def bench(self, case, passed):
        """Un run réel du harnais par système : `passed[system]` = (réussites, essais)."""
        results = {}
        for system, (successes, attempts) in passed.items():
            pattern = [True] * successes + [False] * (attempts - successes)
            harness = BenchmarkHarness(self.benchmark, adapters={
                system: ScriptedAgent(SYSTEM_PROFILE[system], pattern)})
            results[system] = harness.run(case, system, repetitions=attempts)
        return results

    def snapshot(self):
        compile_qualifications(self.root, benchmark_root=self.benchmark, output=self.output)
        payload = load_qualifications(self.output)  # refuse tout fichier non canonique
        return payload, PerformanceSnapshot.load(self.output)

    def decide(self, view, *, profiles=None, policy=CALIBRATED, role="architecture"):
        inventory = {item["id"]: item for item in (profiles or self.PROFILES)}
        return select_profile_for_role(
            inventory, role=role, required_capabilities={"read_workspace"},
            evidence_keys=evidence_keys(role), declared_key=role, snapshot=view,
            policy=policy, count=len(inventory))

    @staticmethod
    def used(decision, profile_id):
        merit = next(item for item in decision.merits if item.profile_id == profile_id)
        return None if merit.evidence is None else (merit.evidence.dimension, merit.evidence.key)

    def test_results_are_recorded_graded_and_read_back(self):
        recorded = self.bench(ARCHITECTURE, {"codex": (9, 10)})["codex"]
        self.assertEqual(sum(item.verified_success for item in recorded), 9)
        lines = (self.benchmark / "results.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 10)
        for item in recorded:
            evidence = self.benchmark / "executions" / item.result_id / "evidence"
            self.assertTrue((evidence / "evaluation.json").is_file())
        payload, _ = self.snapshot()
        entry = self.entry(payload, "codex-default", "benchmark_category", "architecture")
        self.assertEqual((entry["success_count"], entry["sample_count"]), (9, 10))
        self.assertEqual(sorted(entry["provenance"]["result_ids"]),
                         sorted(item.result_id for item in recorded))

    def test_nine_of_ten_against_three_is_recognised(self):
        self.bench(ARCHITECTURE, {"codex": (9, 10), "claude": (3, 10), "grok": (3, 10)})
        _, view = self.snapshot()
        decision = self.decide(view)
        self.assertEqual(decision.ranked[0], "codex-default")
        self.assertTrue(decision.leader_separated)
        self.assertEqual(self.used(decision, "codex-default"),
                         ("benchmark_category", "architecture"))

    def test_five_of_ten_against_four_declares_no_superiority(self):
        self.bench(ARCHITECTURE, {"codex": (5, 10), "claude": (4, 10), "grok": (4, 10)})
        _, view = self.snapshot()
        self.assertFalse(self.decide(view).leader_separated)

    def test_insufficient_results_keep_the_uncertainty(self):
        self.bench(ARCHITECTURE, {"codex": (2, 2), "claude": (0, 2)})
        payload, view = self.snapshot()
        entry = self.entry(payload, "codex-default", "benchmark_category", "architecture")
        self.assertEqual(entry["status"], "insufficient_data")
        decision = self.decide(view)
        self.assertEqual(decision.confidence, "insufficient_data")
        self.assertFalse(decision.leader_separated)

    def test_another_category_does_not_contaminate(self):
        self.bench(REVIEW, {"grok": (10, 10)})
        _, view = self.snapshot()
        decision = self.decide(view)
        self.assertIsNone(self.used(decision, "grok-default"))
        self.assertFalse(decision.leader_separated)

    def test_a_measure_never_authorises_an_unqualified_model(self):
        self.bench(ARCHITECTURE, {"grok": (10, 10), "codex": (3, 10)})
        _, view = self.snapshot()
        unqualified = profile("grok-default")
        unqualified["capabilities"]["read_workspace"] = "rejected"
        profiles = [profile("codex-default"), profile("claude-default"), unqualified]
        decision = self.decide(view, profiles=profiles)
        self.assertNotIn("grok-default", decision.ranked)
        self.assertIn("grok-default", [item[0] for item in decision.excluded])

    def test_arena_comparisons_are_never_read_as_absolute(self):
        self.outcomes("codex-default", failure=4, role="architect_candidate",
                      signal=ARENA_SIGNAL, task_type="program.v2c", methodology="arena")
        self.outcomes("claude-default", success=2, failure=2, role="architect_candidate",
                      signal=ARENA_SIGNAL, task_type="program.v2c", methodology="arena")
        _, view = self.snapshot()
        alone = self.decide(view)
        codex = next(item for item in alone.merits if item.profile_id == "codex-default")
        self.assertEqual(self.used(alone, "codex-default"), ("outcome", "architect_candidate"))
        self.assertFalse(proven_below_floor(codex, CALIBRATED))
        self.assertFalse(alone.leader_separated)
        # Le même instantané plus un benchmark noté : la preuve absolue passe devant.
        self.bench(ARCHITECTURE, {"codex": (9, 10), "claude": (3, 10)})
        _, view = self.snapshot()
        decision = self.decide(view)
        self.assertEqual(self.used(decision, "codex-default"),
                         ("benchmark_category", "architecture"))
        self.assertEqual(decision.ranked[0], "codex-default")
        # Lecture opérationnelle inchangée : la comparaison relative reste lue d'abord.
        active = self.decide(view, policy="quality_first")
        self.assertEqual(self.used(active, "codex-default"), ("outcome", "architect_candidate"))


if __name__ == "__main__":
    unittest.main()
