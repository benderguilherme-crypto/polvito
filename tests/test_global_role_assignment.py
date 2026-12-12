"""Lot 2 (19 oct.) : le meilleur juge admissible n'est plus sacrifié aux producteurs.

Phase 2 (p2-b07 et suivants) : le classement du juge plaçait Opus premier et Fable
dernier, mais la répartition gardait d'abord les trois meilleurs producteurs puis
prenait le juge parmi les restants : Fable jugeait par élimination. L'affectation est
désormais jugée globalement (somme des rangs de chaque profil dans le classement de son
rôle), l'ordre d'avant ne départageant qu'à égalité. Les capacités restent
l'autorité : un profil sans écriture validée n'écrit jamais. Aucun appel de modèle.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import unittest

import runner
from model_selection import ASSIGNMENT_RULES, plan_roles
from performance import PerformanceSnapshot

PHASE2_POOL = ["claude-default", "claude-fable-5-1", "codex-default", "grok-default"]


def shipped():
    return json.loads(json.dumps(runner.CONFIG["profiles"]))


def profile(adapter, model, family, *, write=False, **quality):
    capabilities = {"read_workspace": "validated", "structured_output": "validated",
                    "judge": "validated", "review": "validated"}
    for name in ("write_isolated_workspace", "execute_commands", "write_code"):
        capabilities[name] = "validated" if write else "rejected"
    return {"adapter": adapter, "model": model, "family": family,
            "options": {"available": True, "qualifications": quality},
            "capabilities": capabilities}


def plan(pool, profiles, methodology="bug-fix", task_type="bug_fix", **options):
    return plan_roles(pool, profiles, task_type=task_type, methodology=methodology,
                      snapshot=PerformanceSnapshot.empty(), **options)


class Phase2JudgeTests(unittest.TestCase):
    def test_the_best_ranked_judge_now_judges_the_phase2_pool(self):
        # Écart initial : judge = claude-fable-5-1, DERNIER du classement « judge ». Depuis
        # le contrat produit (2 nov.), codex-default (crédits limités) passe après à
        # qualité non mesurée : Opus et Fable à égalité de rang total, la règle
        # « producteurs d'abord » garde Opus producteur ; Fable n'est plus dernier juge.
        result = plan(PHASE2_POOL, shipped())
        ranked = result.trace["roles"]["judge"]["ranked"]
        self.assertEqual(ranked[0], "claude-default")
        self.assertLess(ranked.index(result.judge), len(ranked) - 1)
        self.assertIn("claude-default", result.producers)
        self.assertNotIn(result.judge, result.producers)

    def test_fable_never_writes_while_its_write_capabilities_are_rejected(self):
        profiles = shipped()
        for task_type, methodology in (("bug_fix", "bug-fix"), ("feature", "feature")):
            with self.subTest(methodology=methodology):
                result = plan(PHASE2_POOL, profiles, methodology, task_type)
                self.assertNotIn(result.synthesizer, ("claude-fable-5-1", "claude-default"))
                self.assertEqual(
                    profiles[result.synthesizer]["capabilities"]["write_code"], "validated")

    def test_families_stay_diverse_among_producers(self):
        result = plan(PHASE2_POOL, shipped())
        families = [shipped()[item]["family"] for item in result.producers]
        self.assertEqual(len(set(families)), len(families))

    def test_the_trace_names_the_global_rule_and_its_total(self):
        result = plan(PHASE2_POOL, shipped())
        # Crédits Codex limités (contrat produit) : producteurs grok, Opus, codex, juge Fable.
        self.assertEqual(result.trace["assignment_rank_total"], 5)
        self.assertIn("lowest total rank", " ".join(ASSIGNMENT_RULES))


class GlobalAssignmentTests(unittest.TestCase):
    def test_a_profile_best_at_judging_and_weakest_at_producing_still_judges(self):
        # Pas une préférence fixe pour Opus : la meilleure affectation globale décide.
        profiles = {
            "opus": profile("claude", "opus", "anthropic", bug_fix=0.6, judge=0.7),
            "fable": profile("claude", "fable", "anthropic", bug_fix=0.5, judge=0.95),
            "codex": profile("codex", "sol", "openai", write=True, bug_fix=1.0, judge=0.8),
            "grok": profile("cursor", "grok", "xai", write=True, bug_fix=0.9, judge=0.85),
        }
        result = plan(list(profiles), profiles)
        self.assertEqual(result.judge, "fable")
        self.assertIn("opus", result.producers)

    def test_a_clear_producer_is_not_pulled_out_for_a_marginal_judge(self):
        # Le meilleur producteur n'est retiré que si l'affectation globale y gagne.
        profiles = {
            "a": profile("claude", "a", "fa", bug_fix=1.0, judge=0.9),
            "b": profile("codex", "b", "fb", write=True, bug_fix=0.4, judge=0.89),
            "c": profile("cursor", "c", "fc", write=True, bug_fix=0.3, judge=0.88),
        }
        result = plan(list(profiles), profiles)
        self.assertEqual(result.producers[0], "a")
        self.assertEqual(result.judge, "c")

    def test_equal_totals_keep_the_producers_first_order(self):
        profiles = {
            "a": profile("claude", "a", "fa", bug_fix=1.0, judge=0.8),
            "b": profile("codex", "b", "fb", write=True, bug_fix=0.9, judge=0.9),
            "c": profile("cursor", "c", "fc", write=True, bug_fix=0.8, judge=0.7),
        }
        # Juge b : producteurs a, c = 0 + 2, juge 0 → 2 ; juge c : a, b = 0 + 1, juge 2 → 3.
        self.assertEqual(plan(list(profiles), profiles).judge, "b")
        # Totaux égaux (juge b ou c à 2) : l'ordre d'avant garde les producteurs a, b.
        profiles["c"]["options"]["qualifications"]["judge"] = 0.95
        result = plan(list(profiles), profiles)
        self.assertEqual((result.judge, result.producers), ("c", ("a", "b")))

    def test_several_models_of_one_provider_among_five_or_six_profiles(self):
        profiles = {
            "opus": profile("claude", "opus", "anthropic", bug_fix=0.65, judge=0.9),
            "fable": profile("claude", "fable", "anthropic", bug_fix=0.7, judge=0.6),
            "haiku": profile("claude", "haiku", "anthropic", bug_fix=0.4, judge=0.5),
            "codex": profile("codex", "sol", "openai", write=True, bug_fix=1.0, judge=0.8),
            "luna": profile("codex", "luna", "openai", bug_fix=0.8, judge=0.7),
            "grok": profile("cursor", "grok", "xai", write=True, bug_fix=0.9, judge=0.85),
        }
        for pool in (list(profiles)[:5], list(profiles)):
            with self.subTest(size=len(pool)):
                result = plan(pool, profiles)
                self.assertEqual(result.judge, "opus")
                self.assertNotIn("opus", result.producers)
                self.assertIn(result.synthesizer, ("codex", "grok"))

    def test_without_room_the_guardian_still_cannot_produce(self):
        profiles = {
            "opus": profile("claude", "opus", "anthropic", bug_fix=0.65, judge=0.9),
            "codex": profile("codex", "sol", "openai", write=True, bug_fix=1.0, judge=0.8),
            "grok": profile("cursor", "grok", "xai", write=True, bug_fix=0.9, judge=0.85),
        }
        result = plan(list(profiles), profiles)
        self.assertTrue(result.independent)
        self.assertNotIn(result.judge, result.producers)
        self.assertEqual(len(result.producers), 2)

    def test_read_only_methods_keep_their_guarantees(self):
        profiles = shipped()
        for methodology in ("arena", "architect", "how"):
            with self.subTest(methodology=methodology):
                result = plan(PHASE2_POOL, profiles, methodology, "architecture")
                guardian = result.judge or result.verifier
                self.assertNotIn(guardian, result.producers)
                if result.verifier is not None:
                    self.assertNotEqual(result.verifier, result.synthesizer)


if __name__ == "__main__":
    unittest.main()
