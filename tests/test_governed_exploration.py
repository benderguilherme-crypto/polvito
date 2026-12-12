"""Lot 3 (19 oct.) : exploration gouvernée des profils auto-qualifiés.

Écart initial : un modèle admis par l'auto-qualification (I3 : `gpt-5.6-luna`) restait
hors des pools par fournisseur et, nommé, était classé derrière les profils établis
(aucune note, aucune mesure) : il ne recevait jamais de rôle, donc jamais de preuve.
Désormais, une politique explicite et datée lui réserve UNE place de candidat dans un
plan d'au moins trois producteurs, sans appel de plus. Il ne tient jamais un rôle de
garant, la synthèse ni l'écriture ; mesuré, il est classé par ses mesures ; indisponible,
il est retiré et le run continue. Aucun appel de modèle.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import contextlib
import importlib.util
import io
import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

import exploration
import runner
from model_selection import ProbeResult, drop_explorers, plan_roles
from performance import PerformanceSnapshot
from provider_selection import providers
from task_selection import plan_task_profiles

NEW = "auto-codex-qual-gpt-5.6-luna-0123456789ab"
NOW = datetime(2026, 10, 19, 12, tzinfo=UTC)


def established():
    profiles = json.loads(json.dumps(runner.CONFIG["profiles"]))
    profiles.pop("claude-writer")
    return profiles


def newcomer(join=False):
    return {"adapter": "codex", "model": "gpt-5.6-luna", "family": "openai",
            "auth_ref": runner.QUAL_AUTH_REF,
            "options": {"available": True, "auto_qualified": True,
                        "join_provider_pools": join, "qualifications": {},
                        "scarce_credits": True,  # même client Codex (auto_profiles)
                        "provider_label": "OpenAI (auto-qualifié)"},
            "capabilities": {"read_workspace": "validated", "structured_output": "validated",
                             "judge": "validated", "review": "validated",
                             "write_isolated_workspace": "untested",
                             "execute_commands": "untested", "write_code": "untested"}}


def pool_profiles():
    return {**established(), NEW: newcomer()}


POOL = ["claude-default", "claude-fable-5-1", "codex-default", "grok-default", NEW]


def plan(pool, profiles, *, explore, snapshot=None, methodology="bug-fix",
         task_type="bug_fix", **options):
    return plan_roles(pool, profiles, task_type=task_type, methodology=methodology,
                      snapshot=snapshot or PerformanceSnapshot.empty(), explore=explore,
                      **options)


def measured(profile_id, role, successes, attempts):
    return PerformanceSnapshot({"min_samples": 3, "qualifications": [{
        "profile_id": profile_id, "dimension": "role", "key": role,
        "status": "measured", "sample_count": attempts, "success_count": successes,
        "task_failure_count": attempts - successes,
        "success_rate": successes / attempts, "quality_attempts": attempts,
        "mean_duration_seconds": None}]})


class ReservedSlotTests(unittest.TestCase):
    def test_without_exploration_the_new_model_never_gets_a_role(self):
        # Écart initial, conservé sans politique active : classé dernier, sans rôle.
        result = plan(POOL, pool_profiles(), explore=False)
        self.assertNotIn(NEW, result.used)
        self.assertEqual(result.explorers, ())

    def test_exploration_gives_it_one_candidate_slot_and_nothing_else(self):
        result = plan(POOL, pool_profiles(), explore=True)
        self.assertEqual(result.explorers, (NEW,))
        self.assertIn(NEW, result.producers)
        self.assertEqual(len(result.producers), 3)
        self.assertNotIn(NEW, (result.judge, result.synthesizer, result.verifier))
        self.assertEqual(len([item for item in result.producers if item != NEW]), 2)
        self.assertEqual(result.trace["exploration"]["reserved"], NEW)
        self.assertTrue(any(line.startswith("Exploration : ") for line in result.explanation))

    def test_no_extra_invocation_is_spent_on_exploration(self):
        without = plan(POOL, pool_profiles(), explore=False)
        with_it = plan(POOL, pool_profiles(), explore=True)
        self.assertEqual(with_it.model_invocations(), without.model_invocations())
        tight = plan(POOL, pool_profiles(), explore=True,
                     invocation_limit=without.model_invocations())
        self.assertEqual(tight.model_invocations(), without.model_invocations())

    def test_the_reserved_slot_never_displaces_two_established_producers(self):
        reduced = plan(POOL, pool_profiles(), explore=True, max_producers=2)
        self.assertNotIn(NEW, reduced.producers)
        self.assertEqual(reduced.explorers, ())
        self.assertIn("no exploration slot", reduced.trace["exploration"]["reason"])

    def test_a_small_pool_plans_exactly_as_without_exploration(self):
        # Trois profils : la place réservée rendrait le juge producteur ; refusé,
        # le plan reste celui du moteur sans exploration (juge indépendant).
        small = ["codex-default", "grok-default", NEW]
        with_it = plan(small, pool_profiles(), explore=True)
        without = plan(small, pool_profiles(), explore=False)
        self.assertEqual(with_it.as_assignment(), without.as_assignment())
        self.assertTrue(with_it.independent)
        self.assertEqual(with_it.explorers, ())
        self.assertNotIn(NEW, (with_it.judge, with_it.synthesizer))

    def test_it_never_judges_verifies_or_synthesises_even_in_read_only_methods(self):
        for methodology in ("arena", "architect", "how"):
            with self.subTest(methodology=methodology):
                result = plan(POOL, pool_profiles(), explore=True, methodology=methodology,
                              task_type="architecture")
                self.assertNotIn(NEW, (result.judge, result.synthesizer, result.verifier))

    def test_once_measured_it_is_ranked_by_its_measures_without_a_reserved_slot(self):
        snapshot = measured(NEW, "architect_candidate", 0, 3)
        result = plan(POOL, pool_profiles(), explore=True, snapshot=snapshot,
                      task_type="architecture", methodology="arena")
        info = result.trace["exploration"]
        self.assertEqual((info["reserved"], info["measured"]), (None, [NEW]))
        self.assertEqual(result.explorers, ())

    def test_unavailable_at_the_check_it_is_dropped_and_the_plan_stays_valid(self):
        result = drop_explorers(plan(POOL, pool_profiles(), explore=True), [NEW])
        self.assertNotIn(NEW, result.producers)
        self.assertEqual(len(result.producers), 2)
        self.assertEqual(result.trace["exploration"]["dropped"], [NEW])
        self.assertIn("retiré", result.explanation[-1])
        # Un profil établi n'est jamais retiré par ce chemin.
        same = plan(POOL, pool_profiles(), explore=True)
        self.assertEqual(drop_explorers(same, ["codex-default"]).producers, same.producers)


class LaunchFallbackTests(unittest.TestCase):
    """Chemin réel de la CLI : pool, plan, contrôles simulés, retour sûr."""

    def choose(self, failing, *, enabled=True):
        spec = importlib.util.spec_from_file_location(
            "potato_cli_exploration", Path(runner.__file__).with_name("potato.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module._PROFILE_OVERRIDE = {key: {**value, "id": key}
                                    for key, value in pool_profiles().items()}
        probed = []

        def probe(item, **options):
            probed.append(item["id"])
            ok = item["id"] not in failing
            return ProbeResult(item["id"], item["adapter"], item["model"], (item["model"],),
                               ok, "ok" if ok else "aucune réponse", None)

        with tempfile.TemporaryDirectory() as runtime, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            if enabled:
                exploration.enable(runtime, days=7)
            choice = module._select_verify_and_plan(
                [("arena", "architecture")], ",".join(POOL), str(Path(runner.__file__).parent),
                runtime, interactive=False, probe=probe)
        return choice, probed, output.getvalue()

    def test_an_enabled_policy_places_the_newcomer_after_its_check(self):
        choice, probed, _ = self.choose(())
        self.assertIn(NEW, choice.roles["arena"].producers)
        self.assertIn(NEW, probed)

    def test_a_disabled_policy_leaves_the_engine_order_untouched(self):
        # Nommé explicitement, il garde sa place dans l'ordre du moteur (comportement
        # d'avant) ; aucune place n'est réservée et aucun rôle de garant ne lui revient.
        choice, _, _ = self.choose((), enabled=False)
        arena = choice.roles["arena"]
        self.assertEqual(arena.explorers, ())
        self.assertIsNone(arena.trace["exploration"]["reserved"])
        self.assertNotIn(NEW, (arena.judge, arena.verifier, arena.synthesizer))

    def test_an_unavailable_newcomer_is_dropped_and_the_run_goes_on(self):
        choice, probed, output = self.choose((NEW,))
        self.assertNotIn(NEW, choice.roles["arena"].producers)
        self.assertNotIn(NEW, choice.selection)
        self.assertEqual(len(choice.roles["arena"].producers), 2)
        self.assertEqual(probed.count(NEW), 1)  # aucun contrôle de plus
        self.assertIn("exploration : " + NEW + " indisponible", output)

    def test_an_unavailable_established_profile_still_stops_everything(self):
        # Le nouveau venu et codex-default (même fournisseur, modèle servi non confirmé)
        # ne proposent plus ensemble dans une arène : on éprouve un profil établi planifié.
        planned, _, _ = self.choose(())
        established = next(item for item in planned.roles["arena"].used if item != NEW)
        with self.assertRaises(SystemExit):
            self.choose((established,))


class TaskPlanTests(unittest.TestCase):
    def test_a_judging_or_reviewing_task_never_goes_to_an_auto_qualified_profile(self):
        tasks = [
            {"id": "a", "kind": "agent_readonly"},
            {"id": "b", "kind": "agent_readonly"},
            {"id": "judge", "kind": "agent_readonly", "depends_on": ["a", "b"],
             "multi_agent": {"role": "arena_judge"}},
            {"id": "review", "kind": "review", "depends_on": ["judge"]},
        ]
        profiles = pool_profiles()
        assignment, _ = plan_task_profiles(tasks, ["codex-default", "grok-default", NEW],
                                           profiles, task_type="architecture")
        self.assertNotEqual(assignment["judge"], NEW)
        self.assertNotEqual(assignment["review"], NEW)


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())

    def test_disabled_by_default_and_explicitly_dated(self):
        self.assertFalse(exploration.active(self.root, NOW))
        policy = exploration.enable(self.root, days=7, now=NOW)
        self.assertTrue(exploration.active(self.root, NOW + timedelta(days=6)))
        self.assertFalse(exploration.active(self.root, NOW + timedelta(days=7)))
        self.assertEqual(policy["max_explorers_per_plan"], 1)
        exploration.disable(self.root)
        self.assertFalse(exploration.active(self.root, NOW))

    def test_limits_cannot_be_raised(self):
        for days in (0, 31):
            with self.subTest(days=days), self.assertRaises(exploration.ExplorationPolicyError):
                exploration.enable(self.root, days=days, now=NOW)
        policy = {**exploration.enable(self.root, days=7, now=NOW), "max_explorers_per_plan": 2}
        with self.assertRaises(exploration.ExplorationPolicyError):
            exploration.write_policy(self.root, policy)

    def test_an_invalid_file_turns_exploration_off(self):
        exploration.policy_path(self.root).write_text("{not json")
        self.assertFalse(exploration.active(self.root, NOW))
        exploration.policy_path(self.root).write_text(json.dumps({"enabled": True}))
        self.assertFalse(exploration.active(self.root, NOW))

    def test_provider_pools_take_it_only_when_it_joins(self):
        profiles = {**established(), NEW: newcomer(join=False)}
        openai = next(group for group in providers(profiles) if group["key"] == "openai")
        self.assertNotIn(NEW, openai["profiles"])
        profiles[NEW] = newcomer(join=True)
        openai = next(group for group in providers(profiles) if group["key"] == "openai")
        self.assertIn(NEW, openai["profiles"])


if __name__ == "__main__":
    unittest.main()
