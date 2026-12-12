"""Classement par rôle : rôles mesurés alignés, fiabilité pesée, latence à sa place.

Aucun modèle n'est appelé : les mesures sont des instantanés construits ici.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import unittest
from unittest import mock

from execution_roles import MEASURED_EVIDENCE, evidence_keys
from model_selection import plan_roles
from performance import PerformanceSnapshot, wilson_interval
from routing import IntelligenceRouter
from selection import POLICIES, _reliability_bound, select_profile_for_role


def profile(family, **declared):
    return {"adapter": "claude", "model": f"m-{family}", "family": family, "auth_ref": "t",
            "options": {"available": True, "qualifications": declared},
            "capabilities": {"read_workspace": "validated", "structured_output": "validated",
                             "review": "validated", "judge": "validated"}}


def role_entry(profile_id, dimension, key, successes, attempts, duration=None):
    return {"profile_id": profile_id, "dimension": dimension, "key": key,
            "status": "measured" if attempts >= 3 else "insufficient_data",
            "sample_count": attempts, "success_count": successes,
            "task_failure_count": attempts - successes, "infra_failure_count": 0,
            "success_rate": successes / attempts, "mean_duration_seconds": duration}


def launch(profile_id, successes, attempts, duration=None):
    return {"profile_id": profile_id, "dimension": "technical", "key": "launch",
            "status": "measured" if attempts >= 3 else "insufficient_data",
            "sample_count": attempts, "success_count": successes,
            "success_rate": successes / attempts, "mean_duration_seconds": duration,
            "failure_counts": {} if successes == attempts else {"internal_error": attempts - successes}}


def snapshot(*entries):
    return PerformanceSnapshot({"min_samples": 3, "qualifications": list(entries)})


def rank(profiles, key, snap, policy="quality_first"):
    inventory = {pid: {**value, "id": pid} for pid, value in profiles.items()}
    return list(select_profile_for_role(
        inventory, role=key, required_capabilities=("read_workspace",),
        evidence_keys=evidence_keys(key), declared_key=key, snapshot=snap,
        policy=policy, count=len(inventory)).ranked)


class MeasuredRoleAlignmentTests(unittest.TestCase):
    CASES = {
        "architecture": [("role", "architect_candidate")],
        "synthesis": [("role", "synthesizer")],
        "review": [("role", "reviewer")],
        "investigation": [("role", "investigator"), ("role", "explorer")],
        "bug_fix": [("benchmark_category", "bug"), ("role", "writer")],
    }

    def test_each_requested_key_finds_its_measured_roles(self):
        for key, measured in self.CASES.items():
            for dimension, measured_key in measured:
                with self.subTest(key=key, measured=measured_key):
                    # Déclaré : « low » est meilleur. Mesuré sur le rôle : « high ».
                    profiles = {"low": profile("fa", **{key: 0.1}),
                                "high": profile("fb", **{key: 0.0})}
                    snap = snapshot(role_entry("high", dimension, measured_key, 10, 10),
                                    role_entry("low", dimension, measured_key, 0, 10))
                    self.assertEqual(rank(profiles, key, snap)[0], "high")

    def test_the_table_is_the_single_source_for_routing_and_role_planning(self):
        self.assertEqual(set(MEASURED_EVIDENCE), set(self.CASES))
        router = IntelligenceRouter({"p": {**profile("fa"), "id": "p"}})
        for key in self.CASES:
            self.assertEqual(router._evidence_keys(key), evidence_keys(key))
        with mock.patch("execution_roles.evidence_keys", return_value=(("role", "x"),)):
            self.assertEqual(router._evidence_keys("architecture"), (("role", "x"),))
        import admission
        self.assertIs(admission.evidence_keys, evidence_keys)
        seen = []
        # _role_rankings lit la table à l'appel : la remplacer suffit à le prouver.
        with mock.patch("execution_roles.evidence_keys",
                        side_effect=lambda key, **kwargs: seen.append(key)
                        or evidence_keys(key, **kwargs)):
            profiles = {"a": profile("fa"), "b": profile("fb"), "c": profile("fc")}
            plan_roles(sorted(profiles), profiles, task_type="architecture")
        self.assertIn("architecture", seen)
        self.assertIn("synthesis", seen)

    def test_the_requested_key_keeps_priority_over_its_mapping(self):
        # Hors outcomes (consultés d'abord), l'ordre reste celui d'avant.
        def without_outcomes(key):
            return tuple(item for item in evidence_keys(key) if item[0] != "outcome")

        self.assertEqual(without_outcomes("architecture")[:2],
                         (("role", "architecture"), ("benchmark_category", "architecture")))
        self.assertEqual(without_outcomes("judge"),
                         (("role", "judge"), ("benchmark_category", "judge")))
        self.assertEqual(evidence_keys("judge")[0], ("outcome", "judge"))


class SampleSizeTests(unittest.TestCase):
    def test_three_out_of_three_does_not_beat_thirteen_out_of_thirteen(self):
        # Noms choisis contre l'ordre alphabétique : seul l'échantillon décide.
        profiles = {"a-small": profile("fa", architecture=0.9),
                    "z-large": profile("fb", architecture=0.9)}
        snap = snapshot(launch("a-small", 3, 3), launch("z-large", 13, 13))
        self.assertEqual(rank(profiles, "architecture", snap), ["z-large", "a-small"])

    def test_a_longer_imperfect_series_can_beat_a_tiny_perfect_one(self):
        profiles = {"a-tiny": profile("fa"), "z-long": profile("fb")}
        snap = snapshot(launch("a-tiny", 3, 3), launch("z-long", 11, 13))
        self.assertEqual(rank(profiles, "architecture", snap), ["z-long", "a-tiny"])

    def test_equivalent_reliabilities_are_decided_by_the_business_qualification(self):
        # 14/14 et 13/13 ne sont pas statistiquement différents : un lancement
        # de plus ne doit pas l'emporter sur la qualification métier.
        profiles = {"more-runs": profile("fa", architecture=0.1),
                    "better-fit": profile("fb", architecture=0.9)}
        snap = snapshot(launch("more-runs", 14, 14), launch("better-fit", 13, 13))
        self.assertEqual(rank(profiles, "architecture", snap), ["better-fit", "more-runs"])
        heavy = snapshot(launch("more-runs", 97, 100), launch("better-fit", 30, 30))
        self.assertEqual(rank(profiles, "architecture", heavy), ["better-fit", "more-runs"])

    def test_really_different_reliabilities_stay_separated(self):
        profiles = {"steady": profile("fa", architecture=0.1),
                    "shaky": profile("fb", architecture=0.9)}
        snap = snapshot(launch("steady", 20, 20), launch("shaky", 11, 20))
        self.assertEqual(rank(profiles, "architecture", snap), ["steady", "shaky"])

    def test_quality_first_orders_reliability_by_the_wilson_lower_bound(self):
        policy = POLICIES["quality_first"]
        snap = snapshot(launch("p", 3, 3))
        merit = select_profile_for_role(
            {"p": {**profile("fa"), "id": "p"}}, role="architecture", snapshot=snap,
            evidence_keys=evidence_keys("architecture"), declared_key="architecture").merits[0]
        self.assertEqual(_reliability_bound(merit, policy),
                         (0, -wilson_interval(3, 3, policy.confidence)[0]))

    def test_the_floor_still_judges_the_observed_rate(self):
        # 3/5 observé (60 %) passe le plancher malgré une borne basse < 0,5 ;
        # 2/5 (40 %) reste sous le plancher, derrière un profil non mesuré.
        profiles = {"passing": profile("fa"), "unknown": profile("fb"), "failing": profile("fc")}
        snap = snapshot(launch("passing", 3, 5), launch("failing", 2, 5))
        self.assertLess(wilson_interval(3, 5, 0.95)[0], 0.5)
        self.assertEqual(rank(profiles, "architecture", snap),
                         ["passing", "unknown", "failing"])


class LatencyTests(unittest.TestCase):
    def _profiles(self):
        return {"fast": profile("fa", architecture=0.5), "able": profile("fb", architecture=0.9)}

    def test_quality_first_ignores_a_short_latency_measured_elsewhere(self):
        snap = snapshot(launch("fast", 13, 13, duration=10.0),
                        launch("able", 13, 13, duration=150.0))
        self.assertEqual(rank(self._profiles(), "architecture", snap), ["able", "fast"])

    def test_latency_first_keeps_its_behaviour(self):
        snap = snapshot(launch("fast", 13, 13, duration=10.0),
                        launch("able", 13, 13, duration=150.0))
        self.assertEqual(rank(self._profiles(), "architecture", snap, "latency_first"),
                         ["fast", "able"])

    def test_a_latency_from_the_same_role_still_breaks_a_remaining_tie(self):
        profiles = {"slow": profile("fa", architecture=0.9), "quick": profile("fb", architecture=0.9)}
        snap = snapshot(launch("slow", 13, 13), launch("quick", 13, 13),
                        role_entry("slow", "role", "architect_candidate", 1, 1, duration=300.0),
                        role_entry("quick", "role", "architect_candidate", 1, 1, duration=60.0))
        self.assertEqual(rank(profiles, "architecture", snap), ["quick", "slow"])


class IndependenceTests(unittest.TestCase):
    def test_role_independence_is_unchanged_under_measured_ranking(self):
        profiles = {name: profile(family, architecture=0.8, judge=0.8, synthesis=0.8, review=0.8)
                    for name, family in (("a", "fa"), ("b", "fb"), ("c", "fc"), ("d", "fd"))}
        snap = snapshot(launch("a", 3, 3), launch("b", 13, 13), launch("c", 11, 13),
                        role_entry("d", "role", "architect_candidate", 5, 5))
        plan = plan_roles(sorted(profiles), profiles, task_type="architecture", snapshot=snap,
                          policy=POLICIES["quality_first"])
        self.assertTrue(plan.independent)
        self.assertNotIn(plan.judge, plan.producers)
        self.assertNotEqual(plan.synthesizer, plan.verifier)
        self.assertEqual(plan.producers[0], "d")     # seul mesuré sur le rôle


if __name__ == "__main__":
    unittest.main()
