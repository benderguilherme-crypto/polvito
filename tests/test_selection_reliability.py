"""Décisions de sélection fiables et traçables (après le run réel fbd41898, 14 oct 2026).

Constats du run : l'ordre calibré du palier d'architecture était tranché par des
latences de benchmark prises sous des confinements différents (Claude sans
outils 7,7 s, Codex 12,7 s, Grok sous Seatbelt 107 s) ; la trace ne disait pas
pourquoi Grok vérifiait alors que Claude menait le classement « review » ; un run
autorisé portait le libellé « calibrated(shadow) ». Aucun appel de modèle ici.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import unittest

import performance
from model_selection import METHOD_SHAPES, plan_roles
from potato import _role_plan_evidence
from qualification import _benchmark_context
from runner import SERVED_IDENTITY_SOURCES
from selection import (CALIBRATED_TIE_BREAK, calibrated_policy, latency_comparability,
                       resolve_policy)
from selection_trial import served_confirmation
from test_absolute_evidence_priority import bench, completion
from test_selection_calibration import CALIBRATED, choose, profile, snapshot

DECLARED = {"claude": 1.0, "codex": 0.85, "grok": 0.75}
CASES = [f"architecture-v2-{index}" for index in range(9)]


def timed(profile_id, passed, seconds, environment=None, cases=CASES):
    """Catégorie de benchmark notée, avec durée et environnement d'exécution."""
    entry = bench(profile_id, "architecture", passed, len(cases))
    entry["mean_duration_seconds"] = seconds
    entry["provenance"]["case_ids"] = list(cases)
    if environment is not None:
        entry["provenance"]["execution_context"] = environment
    return entry


def profiles(declared=DECLARED):
    return [profile(name, quals={"architecture": value}) for name, value in declared.items()]


def decide(view, declared=DECLARED, policy=CALIBRATED):
    return choose(view, profiles(declared), "architecture", policy=policy)


# Le cas réel : mêmes cas, trois confinements distincts.
REAL = snapshot(timed("claude", 8, 7.656223, "claude_no_tools"),
                timed("codex", 9, 12.663407, "codex_qual_permissions"),
                timed("grok", 8, 107.015045, "cursor_seatbelt"))


class ComparableLatency(unittest.TestCase):
    def test_latencies_from_different_environments_never_break_a_tie(self):
        decision = decide(REAL)
        basis = decision.as_dict()["order_basis"]
        self.assertEqual(basis["rule"], "tie_break")
        self.assertEqual(basis["decided_by"], "declared_qualification")
        self.assertFalse(basis["latency"]["comparable"])
        self.assertEqual(basis["latency"]["reason"], "different measurement contexts")
        self.assertIn("latency excluded: different measurement contexts", basis["explanation"])

    def test_no_artificial_advantage_from_the_benchmark_environment(self):
        # La plus rapide sous son confinement (claude) n'y gagne rien : l'ordre
        # suit la note déclarée, qu'on inverse ici.
        reverse = {"claude": 0.75, "codex": 0.85, "grok": 1.0}
        self.assertEqual(decide(REAL, reverse).ranked[0], "grok")
        self.assertEqual(decide(REAL).ranked[0], "claude")

    def test_same_cases_and_environment_make_latency_decisive(self):
        view = snapshot(timed("claude", 8, 30.0, "same"), timed("codex", 9, 10.0, "same"),
                        timed("grok", 8, 20.0, "same"))
        decision = decide(view)
        basis = decision.as_dict()["order_basis"]
        self.assertTrue(basis["latency"]["comparable"])
        self.assertEqual(basis["decided_by"], "latency")
        self.assertEqual(decision.ranked, ("codex", "grok", "claude"))

    def test_different_case_sets_are_not_comparable(self):
        view = snapshot(timed("claude", 8, 7.0, "same"),
                        timed("codex", 9, 12.0, "same", cases=[f"other-{i}" for i in range(9)]))
        merits = decide(view).merits
        self.assertFalse(latency_comparability(merits)["comparable"])

    def test_unrecorded_or_mixed_environment_is_uncontrolled(self):
        for environment in (None, "mixed"):
            view = snapshot(timed("claude", 8, 7.0, environment), timed("codex", 9, 12.0, "same"))
            basis = decide(view).as_dict()["order_basis"]
            self.assertFalse(basis["latency"]["comparable"])
            self.assertIn("uncontrolled latency for claude", basis["latency"]["reason"])

    def test_technical_launch_latency_is_never_comparable(self):
        self.assertIsNone(performance._latency_context("technical", "launch", {
            "provenance": {"execution_context": "x", "case_ids": ["a"]}}))
        self.assertIsNone(performance._latency_context("role", "review", {
            "provenance": {"execution_context": "x", "case_ids": ["a"]}}))

    def test_unknown_cost_and_latency_never_count_as_zero(self):
        self.assertEqual(CALIBRATED_TIE_BREAK.index("known_cost"),
                         CALIBRATED_TIE_BREAK.index("latency") - 1)
        merits = decide(snapshot(timed("claude", 8, None, "same"),
                                 timed("codex", 9, 5.0, "same"))).merits
        self.assertEqual(latency_comparability(merits)["reason"],
                         "latency unknown for claude, grok")

    def test_operational_reading_is_unchanged(self):
        # Classement opérationnel historique de ce cas (claude > codex > grok) :
        # la correction ne touche que la lecture calibrée.
        decision = decide(REAL, policy="quality_first")
        self.assertNotIn("order_basis", decision.as_dict())
        self.assertEqual(decision.ranked, ("claude", "codex", "grok"))


class CompiledProvenance(unittest.TestCase):
    def row(self, environment):
        return {"identity": {"execution_context": environment}}

    def test_environment_is_unique_mixed_or_absent(self):
        self.assertEqual(_benchmark_context([self.row("a"), self.row("a")]),
                         {"execution_context": "a"})
        self.assertEqual(_benchmark_context([self.row("a"), self.row("b")]),
                         {"execution_context": "mixed"})
        self.assertEqual(_benchmark_context([self.row("a"), self.row(None)]),
                         {"execution_context": "mixed"})
        # Résultats antérieurs : provenance identique à avant.
        self.assertEqual(_benchmark_context([self.row(None)]), {})


class AssignmentTrace(unittest.TestCase):
    POOL = ["claude", "codex", "grok"]

    def plan(self, methodology, task_type="architecture", pool=None, **extra):
        inventory = {item["id"]: item for item in profiles()}
        inventory.update({item["id"]: item for item in extra.get("more", ())})
        view = snapshot(timed("claude", 8, 7.0, "a"), timed("codex", 9, 12.0, "b"),
                        timed("grok", 8, 107.0, "c"))
        return plan_roles(pool or self.POOL, inventory, task_type=task_type,
                          methodology=methodology, snapshot=view,
                          policy=calibrated_policy("quality_first", scope="run"))

    def test_the_verifier_choice_explains_every_better_ranked_profile(self):
        plan = self.plan("architect")
        self.assertEqual((plan.producers, plan.synthesizer, plan.verifier),
                         (("claude", "codex"), "claude", "grok"))
        verifier = plan.trace["roles"]["verifier"]
        self.assertEqual(verifier["selected"], "grok")
        reasons = {item["profile_id"]: item["reason"] for item in verifier["skipped"]}
        self.assertEqual(set(reasons), {"claude", "codex"})
        self.assertIn("nobody verifies its own synthesis", reasons["claude"])
        self.assertIn("producer in this plan", reasons["claude"])
        self.assertIn("producer in this plan", reasons["codex"])
        self.assertEqual(plan.trace["guardian_role"], "verifier")
        self.assertTrue(plan.trace["independent"])
        self.assertTrue(plan.trace["rules"])

    def test_every_role_with_roles_is_traced_and_selected(self):
        for methodology in METHOD_SHAPES:
            writer = methodology in {"bug-fix", "feature", "refactoring"}
            pool = [profile(name, quals={"architecture": 1.0}, writer=writer)
                    for name in self.POOL] if writer else None
            with self.subTest(methodology=methodology):
                inventory = {item["id"]: item for item in (pool or profiles())}
                plan = plan_roles(self.POOL, inventory, task_type="architecture",
                                  methodology=methodology, snapshot=REAL,
                                  policy=calibrated_policy("quality_first", scope="run"))
                roles = plan.trace["roles"]
                self.assertEqual(roles["producers"]["selected"], list(plan.producers))
                self.assertEqual(roles["synthesizer"]["selected"], plan.synthesizer)
                if plan.verifier:
                    self.assertEqual(roles["verifier"]["selected"], plan.verifier)
                if plan.judge:
                    self.assertEqual(roles["judge"]["selected"], plan.judge)
                # Le libellé dit un run autorisé, jamais « shadow ».
                for decision in plan.decisions:
                    self.assertIn("reading=calibrated(run)", decision["rationale"][0])

    def test_an_unqualified_profile_is_never_promoted(self):
        weak = profile("zeta", quals={"architecture": 1.0, "review": 1.0, "synthesis": 1.0})
        weak["capabilities"]["review"] = "rejected"
        inventory = {item["id"]: item for item in [*profiles(), weak]}
        plan = plan_roles([*self.POOL, "zeta"], inventory, task_type="architecture",
                          methodology="architect", snapshot=REAL, policy=CALIBRATED)
        self.assertNotEqual(plan.verifier, "zeta")
        self.assertNotIn("zeta", plan.trace["roles"]["verifier"]["ranked"])

    def test_run_evidence_gets_role_decisions_and_trace_once(self):
        plan = self.plan("architect")
        router = [{"role": "architecture", "selected": "claude"}]
        evidence = _role_plan_evidence(router, plan)
        roles = [item.get("role") for item in evidence if "role" in item]
        self.assertEqual(sorted(roles), ["architecture", "review", "synthesis"])
        self.assertEqual(evidence[0], router[0])  # celle du routeur reste en tête
        self.assertEqual(evidence[-1]["kind"], "role_assignment")
        self.assertEqual(sum(item.get("kind") == "role_assignment" for item in evidence), 1)


class ServedIdentity(unittest.TestCase):
    def test_confirmation_never_exceeds_its_source(self):
        self.assertEqual(served_confirmation(SERVED_IDENTITY_SOURCES["claude"], ["m"]),
                         "provider_confirmed")
        self.assertEqual(served_confirmation(SERVED_IDENTITY_SOURCES["codex"], ["m"]),
                         "client_declared")
        self.assertEqual(served_confirmation(SERVED_IDENTITY_SOURCES["cursor"], ["m"]),
                         "client_declared")
        self.assertEqual(served_confirmation("provider_header:openai-model", ["m"]),
                         "provider_confirmed")
        self.assertEqual(served_confirmation(None, ["m"]), "unrecorded")
        self.assertEqual(served_confirmation("provider_usage:modelUsage", []), "none")


class NoInventedQuality(unittest.TestCase):
    def test_completion_alone_never_measures_a_synthesizer_or_verifier(self):
        view = snapshot(completion("claude", "synthesis", 9, 9), completion("grok", "synthesis", 1, 9),
                        completion("claude", "review", 9, 9), completion("grok", "review", 1, 9))
        for role in ("synthesis", "review"):
            with self.subTest(role=role):
                decision = choose(view, profiles(), role, policy=CALIBRATED)
                self.assertFalse(decision.leader_separated)
                self.assertNotEqual(decision.as_dict()["order_basis"]["rule"], "separated")


class DefaultSelectorUnchanged(unittest.TestCase):
    def test_calibrated_is_never_on_by_default(self):
        self.assertFalse(resolve_policy(None).calibrated)
        self.assertEqual(calibrated_policy(None).scope, "shadow")
        self.assertEqual(calibrated_policy(None, scope="run").scope, "run")
        with self.assertRaises(Exception):
            calibrated_policy(None, scope="global")


if __name__ == "__main__":
    unittest.main()
