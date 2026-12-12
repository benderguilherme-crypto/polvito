"""Politique produit A — qualité d'abord : la justesse vérifiée décide, jamais le coût à sa place.

Défaut corrigé (18 oct.) : avec une Arena par défaut (pool), un Solo démontré PLUS JUSTE
restait refusé faute de marge de non-infériorité, alors qu'aucune marge n'est nécessaire
pour un gain de qualité. Aucune marge de perte n'est déclarée par la politique A : sans
supériorité démontrée de l'un ou l'autre, le choix de référence reste et le motif le dit.
Profils et mesures fictifs, aucun appel de modèle.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import contextlib
import importlib.util
import io
import unittest
from unittest import mock

import method_learning
from model_selection import plan_roles
from performance import PerformanceSnapshot
from selection import select_profile_for_role
from test_decision_engine import BUG, CONTESTED, POOL, ROOT, choose, snapshot
from test_selection_calibration import outcome


class MethodChoiceTests(unittest.TestCase):
    def arena_default(self, solo, arena, **options):
        return choose(snapshot("bug_fix", solo, arena, **options), BUG, default="arena")

    def test_solo_zero_of_three_against_arena_three_of_three_keeps_the_arena(self):
        choice = self.arena_default((0, 3), (3, 3))
        self.assertEqual((choice.chosen, choice.changed), ("arena", False))

    def test_two_perfect_series_invent_no_equivalence(self):
        for count in (6, 30):
            with self.subTest(count=count):
                choice = self.arena_default((count, count), (count, count))
                self.assertEqual((choice.chosen, choice.separated), ("arena", False))
                self.assertIn(method_learning.MARGIN_MISSING, choice.reason)
                self.assertIn("quality first", choice.reason)

    def test_a_demonstrated_more_correct_solo_is_chosen_without_any_margin(self):
        choice = self.arena_default((10, 10), (2, 10))
        self.assertEqual((choice.lexical, choice.chosen, choice.separated),
                         ("arena", "solo", True))
        self.assertIn("separate in favour of solo", choice.reason)

    def test_unjudged_solo_runs_can_cancel_its_superiority(self):
        # 10 runs Solo de plus sans note, comptés comme échoués : 10/20 contre 2/10.
        choice = self.arena_default((10, 10), (2, 10), solo_attempted=20, arena_attempted=10)
        self.assertEqual(choice.chosen, "arena")

    def test_a_demonstrated_better_arena_is_kept_or_selected(self):
        self.assertEqual(self.arena_default((2, 10), (10, 10)).chosen, "arena")
        lexical = choose(snapshot("bug_fix", (2, 10), (10, 10)), BUG)
        self.assertEqual((lexical.lexical, lexical.chosen), ("solo", "arena"))

    def test_insufficient_evidence_keeps_the_reference_and_says_why(self):
        for solo, arena in (((2, 2), (0, 2)), ((0, 0), (0, 0))):
            with self.subTest(solo=solo, arena=arena):
                choice = self.arena_default(solo, arena)
                self.assertEqual((choice.chosen, choice.changed), ("arena", False))
                self.assertIn("insufficient_data", choice.reason)

    def test_an_explicitly_requested_comparison_stays_an_arena(self):
        choice = choose(snapshot("bug_fix", (10, 10), (2, 10)), CONTESTED, default="arena")
        self.assertEqual(choice.chosen, "arena")

    def test_without_a_pool_a_better_solo_simply_stays(self):
        choice = choose(snapshot("bug_fix", (10, 10), (2, 10)), BUG)
        self.assertEqual((choice.chosen, choice.changed), ("solo", False))


class LaunchJunctionTests(unittest.TestCase):
    """Configuration réelle (aucune marge déclarée) : la décision arrive au lancement."""

    def setUp(self):
        spec = importlib.util.spec_from_file_location("potato_quality_first", ROOT / "potato.py")
        self.potato = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.potato)

    def measured(self, snap):
        self.potato._performance_snapshot = lambda: snap
        selection = {key: value for key, value in (self.potato.CONFIG.get("selection") or {})
                     .items() if key != "method_non_inferiority_margin"}
        with contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.dict(self.potato.CONFIG, {"selection": selection}):
            return self.potato._measured_method_choice(BUG, pool_given=True, admissible=POOL)

    def test_a_more_correct_solo_runs_alone_and_equal_series_keep_the_arena(self):
        self.assertEqual(self.measured(snapshot("bug_fix", (10, 10), (2, 10))).chosen, "solo")
        self.assertTrue(self.potato._measured_single_writer())
        self.assertEqual(self.measured(snapshot("bug_fix", (30, 30), (30, 30))).chosen, "arena")
        self.assertFalse(self.potato._measured_single_writer())
        self.potato._METHOD_CHOICE = None


READ = {"read_workspace": "validated", "structured_output": "validated",
        "review": "validated", "judge": "validated"}
WRITE = {"write_isolated_workspace": "validated", "execute_commands": "validated",
         "write_code": "validated"}
# Plusieurs modèles par fournisseur, comme un inventaire réel peut en exposer.
MODELS = (("claude", "anthropic", "opus"), ("claude", "anthropic", "sonnet"),
          ("codex", "openai", "sol"), ("codex", "openai", "astra"), ("cursor", "xai", "grok"))


def inventory(count, *, writers=True):
    found = {}
    for index in range(count):
        adapter, family, model = MODELS[index % len(MODELS)]
        found[f"{model}-{index}"] = {
            "id": f"{model}-{index}", "adapter": adapter, "family": family,
            "model": f"{model}-{index}", "auth_ref": f"auth-{index}", "options": {},
            "capabilities": {**READ, **(WRITE if writers else {})}}
    return found


class DynamicSelectionTests(unittest.TestCase):
    def test_pools_of_two_to_ten_profiles_with_several_models_per_provider(self):
        for count in range(2, 11):
            for methodology, task_type in (("arena", "architecture"),
                                           ("interrogate", "review"), ("bug-fix", "bug_fix")):
                with self.subTest(count=count, methodology=methodology):
                    profiles = inventory(count)
                    if count == 2 and methodology == "arena":
                        # Une comparaison avec garant indépendant exige trois modèles.
                        from model_selection import SelectionError

                        with self.assertRaises(SelectionError):
                            plan_roles(list(profiles), profiles, task_type=task_type,
                                       methodology=methodology)
                        continue
                    roles = plan_roles(list(profiles), profiles, task_type=task_type,
                                       methodology=methodology)
                    used = {*roles.producers, roles.judge, roles.synthesizer,
                            roles.verifier} - {None}
                    self.assertTrue(used <= set(profiles))
                    if count == 2 and methodology == "bug-fix":
                        # Deux modèles en écriture : un rédacteur et un contrôleur
                        # (juge distinct, qui n'écrit pas), puis les tests officiels.
                        self.assertEqual(len(roles.producers), 1)
                        self.assertNotEqual(roles.judge, roles.synthesizer)
                        self.assertNotIn(roles.judge, roles.producers)
                        continue
                    self.assertGreaterEqual(len(roles.producers), 2)
                    if roles.verifier and roles.synthesizer:
                        self.assertNotEqual(roles.verifier, roles.synthesizer)

    def rank(self, profiles, entries, required=("review",)):
        view = PerformanceSnapshot({"qualifications": list(entries), "min_samples": 3})
        return select_profile_for_role(
            profiles, role="review", required_capabilities=("read_workspace", *required),
            declared_key="review", evidence_keys=(("outcome", "review"),), snapshot=view,
            policy="quality_first", count=len(profiles))

    def test_an_inadmissible_profile_never_wins_on_its_measures(self):
        profiles = inventory(10)
        profiles["grok-4"]["capabilities"]["review"] = "rejected"
        decision = self.rank(profiles, [
            outcome("grok-4", "review", passed=30),
            *(outcome(item, "review", passed=10, failed=20) for item in profiles
              if item != "grok-4")])
        self.assertNotIn("grok-4", decision.ranked)
        self.assertIn("grok-4", dict(decision.excluded))

    def test_cost_breaks_ties_only_between_indistinguishable_qualities(self):
        profiles = inventory(3)
        profiles["opus-0"]["options"] = {"cost_per_invocation": 5.0}
        profiles["sonnet-1"]["options"] = {"cost_per_invocation": 1.0}
        profiles["sol-2"]["options"] = {"cost_per_invocation": 0.1}
        equal = self.rank(profiles, [outcome("opus-0", "review", passed=10),
                                     outcome("sonnet-1", "review", passed=10),
                                     outcome("sol-2", "review", passed=10)])
        self.assertEqual(equal.ranked[0], "sol-2")
        separated = self.rank(profiles, [outcome("opus-0", "review", passed=30),
                                         outcome("sonnet-1", "review", passed=12, failed=18),
                                         outcome("sol-2", "review", passed=5, failed=25)])
        self.assertEqual(separated.ranked[0], "opus-0")  # le plus cher, le plus juste

    def test_adding_a_qualified_profile_needs_no_rule_change(self):
        def entries(profiles, best):
            return [outcome(item, "review", passed=30) if item == best else
                    outcome(item, "review", passed=10, failed=20) for item in profiles]

        before = inventory(4)
        self.assertEqual(self.rank(before, entries(before, "sonnet-1")).ranked[0], "sonnet-1")
        after = inventory(6)  # deux profils de plus, dont un second modèle Anthropic
        decision = self.rank(after, entries(after, "opus-5"))
        self.assertEqual(decision.ranked[0], "opus-5")
        self.assertEqual(set(decision.ranked), set(after))


if __name__ == "__main__":
    unittest.main()
