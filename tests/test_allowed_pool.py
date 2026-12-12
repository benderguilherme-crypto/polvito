"""Pool autorisé → sélection automatique par rôle.

L'opérateur autorise des profils ; Potato choisit, rôle par rôle et par le
moteur de sélection, ceux qu'il utilise. Un profil autorisé peut rester sans
rôle : il n'est alors ni vérifié ni appelé, et ne consomme aucun budget.
Aucun modèle n'est appelé ici : les vérifications sont simulées.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import contextlib
import importlib.util
import io
import tempfile
import unittest
from pathlib import Path

import runner
from model_selection import (
    ProbeResult, SelectionError, budget_problem, interactive_selection, parse_selection,
    plan_roles,
)
from performance import PerformanceSnapshot
from selection import resolve_policy
from task_selection import plan_task_profiles

ROOT = Path(__file__).resolve().parent.parent
WRITE = ("write_isolated_workspace", "execute_commands", "write_code")


def profile(family, *, write=False, review=True, judge=True, adapter="claude", **quality):
    return {
        "adapter": adapter, "model": f"model-{family}", "family": family,
        "auth_ref": "test", "options": {"available": True, "qualifications": quality},
        "capabilities": {
            "read_workspace": "validated", "structured_output": "validated",
            "review": "validated" if review else "untested",
            "judge": "validated" if judge else "untested",
            **{name: "validated" if write else "rejected" for name in WRITE},
        },
    }


def pool_of(count):
    """`count` profils qualifiés, sans aucun nom de fournisseur réel."""
    families = ("fa", "fb", "fc", "fd", "fe", "ff")
    return {f"p{index + 1}": profile(families[index], architecture=0.9 - index * 0.1,
                                      investigation=0.9 - index * 0.1,
                                      judge=0.5 + index * 0.1, synthesis=0.8,
                                      review=0.7)
            for index in range(count)}


def cli():
    spec = importlib.util.spec_from_file_location("potato_cli_pool", ROOT / "potato.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def measured(profile_id, key, successes, attempts):
    return {"profile_id": profile_id, "dimension": "role", "key": key,
            "status": "measured", "sample_count": attempts,
            "success_count": successes, "task_failure_count": attempts - successes,
            "infra_failure_count": 0, "success_rate": successes / attempts}


class PoolPlanningTests(unittest.TestCase):
    def test_a_pool_of_four_can_use_only_some_profiles(self):
        profiles = pool_of(4)
        pool = sorted(profiles)
        # Deux spécialistes seulement : deux producteurs et une synthèse
        # indépendante suffisent ; le quatrième profil autorisé reste sans rôle.
        plan = plan_roles(pool, profiles, task_type="investigation",
                          methodology="figure-it-out", max_producers=2)
        self.assertEqual(len(plan.producers), 2)
        self.assertEqual(len(plan.used), 3)
        self.assertEqual(plan.allowed, tuple(pool))
        self.assertTrue(any("Sans rôle" in line for line in plan.explanation))

    def test_a_pool_of_six_arena_uses_the_useful_profiles_only(self):
        profiles = pool_of(6)
        plan = plan_roles(sorted(profiles), profiles, task_type="architecture")
        self.assertEqual(len(plan.producers), 3)            # plafond de l'arène
        self.assertNotIn(plan.judge, plan.producers)
        self.assertNotIn(plan.verifier, plan.producers)     # vérificateur indépendant
        self.assertLess(len(plan.used), 6)

    def test_each_role_is_ranked_by_quality_first_measurements(self):
        profiles = pool_of(3)
        # Déclaré : p1 est le meilleur architecte. Mesuré : p1 échoue, p3 réussit.
        snapshot = PerformanceSnapshot({"min_samples": 3, "qualifications": [
            measured("p1", "architecture", 0, 20), measured("p3", "architecture", 20, 20),
        ]})
        declared = plan_roles(sorted(profiles), profiles, task_type="architecture")
        self.assertIn("p1", declared.producers)
        plan = plan_roles(sorted(profiles), profiles, task_type="architecture",
                          snapshot=snapshot, policy=resolve_policy("quality_first"))
        self.assertEqual(plan.producers[0], "p3")
        self.assertNotIn("p1", plan.producers)
        self.assertTrue(any("politique quality_first" in line for line in plan.explanation))

    def test_operator_exclusions_of_the_engine_still_apply(self):
        profiles = pool_of(4)
        plan = plan_roles(sorted(profiles), profiles, task_type="architecture",
                          constraints={"excluded_profiles": ["p1"]})
        self.assertNotIn("p1", plan.used)

    def test_several_profiles_of_the_same_family_are_allowed(self):
        # Plusieurs générations ou niveaux d'un même fournisseur : permis. La
        # diversité de familles du moteur ne fait qu'ordonner, elle n'exclut pas.
        profiles = {
            "gen-a": profile("same", architecture=0.9, judge=0.5, synthesis=0.9),
            "gen-b": profile("same", architecture=0.8, judge=0.6, synthesis=0.8),
            "gen-c": profile("same", architecture=0.7, judge=0.9, synthesis=0.7),
        }
        for identifier, item in profiles.items():
            item["model"] = identifier
        plan = plan_roles(sorted(profiles), profiles, task_type="architecture")
        self.assertEqual(set(plan.producers), {"gen-a", "gen-b"})
        self.assertEqual(plan.judge, "gen-c")
        self.assertTrue(plan.independent)

    def test_the_judge_never_judges_its_own_proposal_when_the_pool_allows(self):
        for size in (3, 4, 5, 6):
            profiles = pool_of(size)
            with self.subTest(size=size):
                plan = plan_roles(sorted(profiles), profiles, task_type="architecture")
                self.assertTrue(plan.independent)
                self.assertNotIn(plan.judge, plan.producers)
                self.assertNotEqual(plan.synthesizer, plan.verifier)
        profiles = pool_of(2)
        with self.assertRaisesRegex(SelectionError, "indépendante"):
            plan_roles(sorted(profiles), profiles, task_type="architecture")

    def test_the_writer_is_chosen_only_among_write_capable_profiles(self):
        profiles = {**pool_of(4),
                    "w-low": profile("fw", write=True, feature=0.2),
                    "w-high": profile("fx", write=True, feature=0.9)}
        plan = plan_roles(sorted(profiles), profiles, task_type="bug_fix",
                          methodology="bug-fix")
        self.assertEqual(plan.synthesizer, "w-high")
        self.assertNotIn(plan.judge, plan.producers)
        no_writer = pool_of(4)
        with self.assertRaises(SelectionError) as refused:
            plan_roles(sorted(no_writer), no_writer, task_type="bug_fix", methodology="bug-fix")
        self.assertIn("write_code", str(refused.exception))

    def test_the_budget_drops_optional_producers_before_refusing(self):
        profiles = pool_of(5)
        pool = sorted(profiles)
        full = plan_roles(pool, profiles, task_type="investigation", methodology="how")
        self.assertEqual(len(full.producers), 4)
        needed = full.model_invocations()
        trimmed = plan_roles(pool, profiles, task_type="investigation", methodology="how",
                             invocation_limit=needed - 1)
        self.assertEqual(len(trimmed.producers), 3)
        self.assertTrue(trimmed.independent)
        self.assertIsNone(budget_problem(trimmed, needed - 1))
        smallest = plan_roles(pool, profiles, task_type="investigation", methodology="how",
                              invocation_limit=needed - 2)
        self.assertEqual(len(smallest.producers), 2)
        with self.assertRaises(SelectionError) as refused:
            plan_roles(pool, profiles, task_type="investigation", methodology="how",
                       invocation_limit=smallest.model_invocations() - 1)
        self.assertIn("même réduit à 2 producteurs", str(refused.exception))

    def test_unqualified_profiles_stay_authorized_but_unused(self):
        profiles = pool_of(3)
        profiles["new"] = profile("fn")
        profiles["new"]["capabilities"].update(read_workspace="untested",
                                               structured_output="untested")
        self.assertEqual(parse_selection("p1,p2,new", profiles), ["p1", "p2", "new"])
        plan = plan_roles(["p1", "p2", "new"], profiles, task_type="investigation", methodology="how")
        self.assertNotIn("new", plan.used)
        self.assertIn("new", plan.allowed)
        self.assertTrue(any("Exclu de ce parcours : new" in line for line in plan.explanation))

    def test_the_historical_profiles_keep_their_plan_when_the_engine_agrees(self):
        shipped = {key: dict(value) for key, value in runner.CONFIG["profiles"].items()}
        historic = ["claude-default", "codex-default", "grok-default"]
        arena = plan_roles(historic, shipped, task_type="architecture")
        # Plafond Codex (3 appels par lancement, 2 nov.) : juger ET vérifier coûtait
        # jusqu'à 4 appels Codex (connexion, jugement, vérification, seconde vérification) ;
        # Codex propose (2 appels au plus) et Grok, hors production, juge et vérifie.
        self.assertEqual((arena.producers, arena.judge, arena.synthesizer, arena.verifier),
                         (("claude-default", "codex-default"), "grok-default",
                          "claude-default", "grok-default"))
        writer = plan_roles(historic, shipped, task_type="bug_fix", methodology="bug-fix")
        self.assertEqual(writer.synthesizer, "grok-default")
        self.assertEqual(set(writer.used), set(historic))


class TaskPoolTests(unittest.TestCase):
    def test_tasks_spread_over_the_pool_and_leave_extra_profiles_idle(self):
        profiles = pool_of(5)
        tasks = [{"id": f"t{index}", "kind": "agent_readonly"} for index in range(3)]
        assignment, _ = plan_task_profiles(tasks, sorted(profiles), profiles,
                                           task_type="investigation")
        self.assertEqual(len(set(assignment.values())), 3)

    def test_a_reviewer_task_never_reviews_its_author(self):
        profiles = pool_of(2)
        tasks = [{"id": "a", "kind": "agent_readonly"},
                 {"id": "r", "kind": "review", "depends_on": ["a"]}]
        assignment, _ = plan_task_profiles(tasks, ["p1", "p2"], profiles,
                                           task_type="investigation")
        self.assertNotEqual(assignment["a"], assignment["r"])


class CommandPoolTests(unittest.TestCase):
    """Le chemin réel de la CLI : pool, plan, budget, vérifications."""

    def _run(self, inventory, models, stages, probe):
        module = cli()
        module._PROFILE_OVERRIDE = inventory
        with tempfile.TemporaryDirectory() as runtime, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            choice = module._select_verify_and_plan(
                stages, models, str(ROOT), runtime, interactive=False, probe=probe)
        return module, choice, output.getvalue()

    def test_an_allowed_but_unused_profile_is_never_probed_nor_visible(self):
        inventory = {key: {**value, "id": key} for key, value in pool_of(5).items()}
        probed = []

        def probe(item):
            probed.append(item["id"])
            return ProbeResult(item["id"], item["adapter"], item["model"], (item["model"],),
                               True, "réponse reçue", None)

        module, choice, output = self._run(
            inventory, "p1,p2,p3,p4,p5", [("figure-it-out", "investigation", 2)], probe)
        self.assertEqual(choice.allowed, ("p1", "p2", "p3", "p4", "p5"))
        self.assertEqual(sorted(probed), sorted(choice.selection))
        self.assertEqual(len(choice.selection), 3)
        unused = set(choice.allowed) - set(choice.selection)
        self.assertTrue(unused)
        self.assertIn("ni vérifiés ni appelés", output)
        # Pendant le run, seuls les profils planifiés sont visibles et appelables.
        module._PROFILE_OVERRIDE = inventory
        with module._selected_profiles(choice.selection):
            self.assertEqual(set(module._active_profiles()), set(choice.selection))

    def _ok(self, probed):
        def probe(item):
            probed.append(item["id"])
            return ProbeResult(item["id"], item["adapter"], item["model"], (item["model"],),
                               True, "ok", None)
        return probe

    def test_a_resumed_choice_is_entirely_verified(self):
        # Reprise : tout le choix figé reste visible, il est donc revérifié en
        # entier, même si la nouvelle répartition laisse un profil sans rôle.
        inventory = {key: {**value, "id": key} for key, value in pool_of(5).items()}
        module = cli()
        module._PROFILE_OVERRIDE = inventory
        probed = []
        with tempfile.TemporaryDirectory() as runtime, \
                contextlib.redirect_stdout(io.StringIO()):
            choice = module._select_verify_and_plan(
                [("figure-it-out", "investigation", 2)], "p1,p2,p3,p4,p5", str(ROOT),
                runtime, interactive=False, probe=self._ok(probed), verify_pool=True)
        self.assertEqual(sorted(probed), ["p1", "p2", "p3", "p4", "p5"])
        self.assertEqual(choice.selection, ("p1", "p2", "p3", "p4", "p5"))

    def test_the_mission_budget_skips_an_incompressible_stage(self):
        # Spécialistes figés : l'étape figure-it-out ne peut pas descendre ;
        # l'architecture perd alors un producteur facultatif, et tout tient.
        inventory = {key: {**value, "id": key} for key, value in pool_of(5).items()}
        module = cli()
        module._PROFILE_OVERRIDE = inventory
        with tempfile.TemporaryDirectory() as runtime, \
                contextlib.redirect_stdout(io.StringIO()):
            choice = module._select_verify_and_plan(
                [("figure-it-out", "investigation", 4), ("architect", "architecture")],
                "p1,p2,p3,p4,p5", str(ROOT), runtime, interactive=False,
                probe=self._ok([]), total_budget=10)
        self.assertEqual(len(choice.roles["architect"].producers), 2)
        total = (choice.roles["figure-it-out"].model_invocations(4)
                 + choice.roles["architect"].model_invocations())
        self.assertLessEqual(total, 10)

    def test_a_fifth_configured_profile_needs_no_code_change(self):
        inventory = {key: {**value, "id": key} for key, value in pool_of(4).items()}
        inventory["future-model-x"] = {
            **profile("future-lab", adapter="codex", architecture=1.0, judge=0.1,
                      synthesis=0.1, review=0.1), "id": "future-model-x"}
        _, choice, _ = self._run(
            inventory, "p1,p2,p3,p4,future-model-x", [("arena", "architecture")],
            lambda item: ProbeResult(item["id"], item["adapter"], item["model"],
                                     (item["model"],), True, "ok", None))
        self.assertIn("future-model-x", choice.roles["arena"].producers)

    def test_the_menu_is_built_from_the_configuration_without_a_fixed_size(self):
        profiles = pool_of(6)
        shown, answers = [], iter(["1,2,3,4,5"])
        chosen = interactive_selection(profiles, read=lambda prompt: next(answers),
                                       write=shown.append)
        self.assertEqual(chosen, ["p1", "p2", "p3", "p4", "p5"])
        text = "\n".join(shown)
        self.assertIn("Quels profils autorises-tu Polvito à utiliser pour ce run ?", text)
        self.assertIn("6. p6", text)


def setUpModule():
    # Le vrai cache Codex de Potato n'est jamais lu : la découverte hors ligne
    # voit ici un cache absent (chemin impossible à créer), sous-processus compris.
    from unittest import mock
    global _CODEX_CACHE_ISOLATION
    _CODEX_CACHE_ISOLATION = mock.patch.dict(
        "os.environ", {"POTATO_CODEX_MODELS_CACHE": "/dev/null.potato-tests-absent"})
    _CODEX_CACHE_ISOLATION.start()


def tearDownModule():
    _CODEX_CACHE_ISOLATION.stop()


if __name__ == "__main__":
    unittest.main()
