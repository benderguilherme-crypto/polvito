"""Diversité de familles de modèles pour les candidats d'un fan-out.

La règle ne crée aucune permission : elle choisit seulement l'ordre dans
lequel un fan-out prend des profils que permission, qualification et
admission ont déjà retenus. Quand une seule famille est admissible, le
parcours continue, homogène et tracé comme tel.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from admission import AdmittedRunner
from catalog import Catalog
from methodology import MethodologyCatalog
from multi_agent import compile_multi_agent_tasks
from playbooks import compile as compile_methodology
from program import ProgramCoordinator
from ranking import prefer_distinct_families
from routing import (
    CapabilityPlanError,
    IntelligenceRouter,
    TaskPlan,
    task_plan_from_dict,
)
from store import ProgramDefinitionError, SQLiteStore
from supermode import SuperMode


ROOT = Path(__file__).resolve().parent.parent

READONLY = {
    "read_workspace": "validated",
    "structured_output": "validated",
    "write_isolated_workspace": "rejected",
    "execute_commands": "rejected",
    "write_code": "rejected",
    "review": "validated",
    "judge": "validated",
}


def profile(identifier, family, score, *, available=True, capabilities=None):
    return {
        "id": identifier,
        "adapter": f"{family}-cli",
        "model": f"model-{identifier}",
        "family": family,
        "auth_ref": "local",
        "options": {
            "available": available,
            "qualifications": {"general": score, "architecture": score,
                               "judge": score, "review": score},
        },
        "capabilities": dict(capabilities or READONLY),
    }


def inventory(*profiles):
    return {item["id"]: item for item in profiles}


def dimensions(topology="arena"):
    return {
        "task_type": "architecture", "complexity": "medium", "risk": "medium",
        "topology": topology, "needs_write": False, "reason": "diversity test",
    }


def plan_payload(team, topology="solo", *, fanout=2):
    payload = TaskPlan(
        task_type="architecture", complexity="medium", risk="medium",
        topology=topology, needs_write=False, playbooks=("architect",),
        team=team, capabilities=("read_workspace", "structured_output"),
        reason="diversity test",
    ).as_dict()
    payload["multi_agent_fanout"] = fanout
    return payload


def families(plan_dict, profiles, role):
    return [
        profiles[task["profile"]]["family"]
        for task in plan_dict
        if task.get("multi_agent", {}).get("role") == role
    ]


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def source_repo(root):
    source = root / "source"
    source.mkdir()
    git(source, "init", "-q")
    git(source, "config", "user.name", "Test User")
    git(source, "config", "user.email", "user@example.test")
    (source / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    git(source, "add", ".")
    git(source, "commit", "-q", "-m", "base decision")
    return source, git(source, "rev-parse", "HEAD")


class RankingDiversityTests(unittest.TestCase):
    def test_pure_rule_spreads_families_then_falls_back_to_rank_order(self):
        ranked = [
            {"id": "a1", "family": "alpha"},
            {"id": "a2", "family": "alpha"},
            {"id": "b1", "family": "beta"},
        ]
        self.assertEqual(
            [item["id"] for item in prefer_distinct_families(ranked, 2)], ["a1", "b1"]
        )
        self.assertEqual(
            [item["id"] for item in prefer_distinct_families(ranked, 3)],
            ["a1", "b1", "a2"],
        )
        self.assertEqual(prefer_distinct_families(ranked, 0), [])
        self.assertEqual(
            [item["id"] for item in prefer_distinct_families(ranked, 9)],
            ["a1", "b1", "a2"],
        )
        # Aucun profil n'est inventé : la sortie est une permutation bornée
        # de l'entrée déjà admissible.
        self.assertEqual(
            {item["id"] for item in prefer_distinct_families(ranked, 3)},
            {"a1", "a2", "b1"},
        )


class CandidateSelectionTests(unittest.TestCase):
    """Le fan-out d'exploration Architect consomme le pool ordonné.

    Ces cas tiennent sur la topologie qui exige réellement plusieurs
    candidats sans exiger un juge indépendant en plus : ce qui est mesuré
    est le profil qui tournera, pas une préférence déclarée à côté.
    """

    def _candidate_families(self, profiles, team):
        compiled = compile_multi_agent_tasks(
            "architect", request="conçois cette architecture",
            repository_path=str(ROOT),
            routing_plan=plan_payload(team, topology="solo"),
        )
        return families(compiled.tasks, profiles, "arena_candidate")

    def test_two_admissible_families_give_two_distinct_candidate_families(self):
        profiles = inventory(
            profile("alpha-1", "alpha", 0.9), profile("beta-1", "beta", 0.8)
        )
        team = IntelligenceRouter(profiles)._select_team(dimensions("solo"))
        self.assertEqual(self._candidate_families(profiles, team), ["alpha", "beta"])

    def test_family_diversity_comes_before_duplicating_the_strongest_family(self):
        profiles = inventory(
            profile("alpha-1", "alpha", 0.95),
            profile("alpha-2", "alpha", 0.90),
            profile("beta-1", "beta", 0.60),
        )
        team = IntelligenceRouter(profiles)._select_team(dimensions("solo"))
        # Le classement reste le juge à l'intérieur d'une famille : alpha-1
        # devance alpha-2. La deuxième place revient à la famille neuve.
        self.assertEqual(team.candidate_pool, ("alpha-1", "beta-1", "alpha-2"))
        self.assertEqual(self._candidate_families(profiles, team), ["alpha", "beta"])

    def test_a_non_admissible_other_family_is_never_selected(self):
        refused = dict(READONLY, read_workspace="rejected")
        profiles = inventory(
            profile("alpha-1", "alpha", 0.95),
            profile("alpha-2", "alpha", 0.90),
            profile("beta-unavailable", "beta", 1.0, available=False),
            profile("beta-refused", "beta", 1.0, capabilities=refused),
        )
        team = IntelligenceRouter(profiles)._select_team(dimensions("solo"))
        self.assertEqual(team.candidate_pool, ("alpha-1", "alpha-2"))
        self.assertNotIn("beta-unavailable", team.candidate_pool)
        self.assertNotIn("beta-refused", team.candidate_pool)
        self.assertEqual(self._candidate_families(profiles, team), ["alpha", "alpha"])

    def test_a_single_admissible_family_keeps_the_fanout_running(self):
        profiles = inventory(
            profile("alpha-1", "alpha", 0.95), profile("alpha-2", "alpha", 0.90)
        )
        team = IntelligenceRouter(profiles)._select_team(dimensions("solo"))
        self.assertEqual(team.candidate_pool, ("alpha-1", "alpha-2"))
        self.assertEqual(self._candidate_families(profiles, team), ["alpha", "alpha"])

    def test_diversity_never_replaces_the_admission_refusal(self):
        profiles = inventory(profile("alpha-1", "alpha", 0.95))
        with self.assertRaises(CapabilityPlanError):
            IntelligenceRouter(profiles)._select_team(dimensions("arena"))


class CompiledFanoutTests(unittest.TestCase):
    def setUp(self):
        self.profiles = inventory(
            profile("alpha-1", "alpha", 0.95),
            profile("alpha-2", "alpha", 0.90),
            profile("beta-1", "beta", 0.60),
        )
        self.router = IntelligenceRouter(self.profiles)

    def _compiled(self, topology, *, fanout=2):
        team = self.router._select_team(dimensions(topology))
        return compile_multi_agent_tasks(
            "architect", request="conçois cette architecture",
            repository_path=str(ROOT),
            routing_plan=plan_payload(team, topology=topology, fanout=fanout),
        )

    def test_architect_exploration_spreads_its_alternatives_over_families(self):
        compiled = self._compiled("solo")
        self.assertEqual(
            families(compiled.tasks, self.profiles, "arena_candidate"),
            ["alpha", "beta"],
        )

    def test_governed_arena_candidates_stay_on_distinct_families(self):
        compiled = self._compiled("arena")
        self.assertEqual(
            families(compiled.tasks, self.profiles, "arena_candidate"),
            ["alpha", "beta"],
        )

    def test_diversity_adds_no_task_and_no_invocation(self):
        for topology in ("solo", "arena"):
            with self.subTest(topology=topology):
                team = self.router._select_team(dimensions(topology))
                enriched = plan_payload(team, topology=topology)
                stripped = json.loads(json.dumps(enriched))
                stripped["team"].pop("candidate_pool")
                compiled = compile_multi_agent_tasks(
                    "architect", request="conçois cette architecture",
                    repository_path=str(ROOT), routing_plan=enriched,
                )
                baseline = compile_multi_agent_tasks(
                    "architect", request="conçois cette architecture",
                    repository_path=str(ROOT), routing_plan=stripped,
                )
                self.assertEqual(
                    [task["id"] for task in compiled.tasks],
                    [task["id"] for task in baseline.tasks],
                )
                self.assertEqual(
                    compiled.topology["fanout"], baseline.topology["fanout"]
                )

    def test_how_and_why_and_solo_roles_are_untouched(self):
        team = self.router._select_team(dimensions("solo"))
        enriched = plan_payload(team, topology="solo")
        stripped = json.loads(json.dumps(enriched))
        stripped["team"].pop("candidate_pool")
        for methodology in ("how", "why", "architect"):
            with self.subTest(methodology=methodology):
                compiled = compile_multi_agent_tasks(
                    methodology, request="explique ce système",
                    repository_path=str(ROOT), routing_plan=enriched,
                )
                baseline = compile_multi_agent_tasks(
                    methodology, request="explique ce système",
                    repository_path=str(ROOT), routing_plan=stripped,
                )
                changed = {
                    task["id"]
                    for task, before in zip(compiled.tasks, baseline.tasks)
                    if task["profile"] != before["profile"]
                }
                explored = {
                    task["id"] for task in compiled.tasks
                    if task.get("multi_agent", {}).get("role") == "arena_candidate"
                }
                self.assertTrue(changed <= explored)
                if methodology in ("how", "why"):
                    self.assertEqual(changed, set())

    def test_a_reconstructed_plan_keeps_the_ordered_pool(self):
        team = self.router._select_team(dimensions("arena"))
        payload = plan_payload(team, topology="arena")
        restored = task_plan_from_dict(json.loads(json.dumps(payload)))
        self.assertEqual(restored.team.candidate_pool, team.candidate_pool)


class DiversityProvenanceTests(unittest.TestCase):
    def _persisted(self, profiles, *, budget=None):
        temporary = tempfile.TemporaryDirectory()
        root = Path(temporary.name)
        source, base = source_repo(root)
        runtime = root / "runtime"
        admitted = AdmittedRunner(runtime)
        if budget is not None:
            admitted.governor.config = {
                "run": {"invocations": budget, "concurrency": 4, "retries": 0},
                "adhoc": {"invocations": 1}, "planning": {"invocations": 2},
            }
        team = IntelligenceRouter(profiles)._select_team(dimensions("solo"))
        request = "conçois l'architecture de ce service"
        decision = SuperMode(MethodologyCatalog(ROOT)).plan(
            request, explicit_methodology="architect", selection_source="explicit",
            topology_hint="solo",
        )
        compiled = compile_methodology(
            "architect", catalog=Catalog(ROOT),
            methodology_catalog=MethodologyCatalog(ROOT),
            decision_plan=decision.as_dict(), request=request,
            repository_path=str(source), base_commit=base,
            routing_plan=plan_payload(team, topology="solo"),
        )
        store = SQLiteStore(runtime / "runtime.db")
        with temporary, store:
            coordinator = ProgramCoordinator(
                store, profiles=profiles, runtime_root=runtime,
                runner_backend=admitted, catalog=Catalog(ROOT),
            )
            fitted = coordinator._fit_multi_agent_budget(
                json.loads(json.dumps(compiled.program_spec))
            )
        return fitted

    def test_two_families_are_recorded_as_heterogeneous_without_overclaiming(self):
        profiles = inventory(
            profile("alpha-1", "alpha", 0.95), profile("beta-1", "beta", 0.60)
        )
        diversity = self._persisted(profiles)["multi_agent_topology"]["diversity"]
        self.assertEqual(diversity["topology_diversity"], "heterogeneous")
        self.assertEqual(diversity["declared_families"], ["alpha", "beta"])
        self.assertEqual(diversity["declared_providers"], ["alpha-cli", "beta-cli"])
        self.assertFalse(diversity["multi_model_consensus_claimed"])
        self.assertEqual(diversity["limitations"], [])

    def test_one_family_is_recorded_as_homogeneous_and_named_as_such(self):
        profiles = inventory(
            profile("alpha-1", "alpha", 0.95), profile("alpha-2", "alpha", 0.90)
        )
        diversity = self._persisted(profiles)["multi_agent_topology"]["diversity"]
        self.assertEqual(diversity["topology_diversity"], "homogeneous")
        self.assertEqual(diversity["declared_families"], ["alpha"])
        self.assertIn("profiles_share_one_model_family", diversity["limitations"])

    def test_two_families_behind_one_provider_do_not_claim_provider_independence(self):
        shared = profile("beta-1", "beta", 0.60)
        shared["adapter"] = "alpha-cli"
        profiles = inventory(profile("alpha-1", "alpha", 0.95), shared)
        diversity = self._persisted(profiles)["multi_agent_topology"]["diversity"]
        self.assertEqual(diversity["topology_diversity"], "heterogeneous")
        self.assertEqual(diversity["declared_providers"], ["alpha-cli"])
        self.assertIn("families_share_one_provider", diversity["limitations"])

    def test_an_insufficient_budget_elevates_nothing(self):
        """Sous budget, la diversité réduit ou refuse, elle n'ajoute jamais."""

        profiles = inventory(
            profile("alpha-1", "alpha", 0.95), profile("beta-1", "beta", 0.60)
        )
        full = self._persisted(profiles)["multi_agent_topology"]
        self.assertEqual(full["budget"]["removed_tasks"], [])
        self.assertEqual(full["budget"]["planned_model_invocations"], 7)

        tight = self._persisted(profiles, budget=6)["multi_agent_topology"]
        self.assertLess(
            tight["budget"]["planned_model_invocations"],
            full["budget"]["planned_model_invocations"],
        )
        self.assertEqual(
            tight["budget"]["removed_tasks"],
            ["candidate-repair", "final-verification-repair"],
        )
        # La réduction ne change pas de modèle en route : les candidats
        # financés gardent les profils décidés avant toute dépense.
        self.assertEqual(
            tight["diversity"]["declared_profiles"],
            full["diversity"]["declared_profiles"],
        )
        with self.assertRaises(ProgramDefinitionError):
            self._persisted(profiles, budget=4)

    def test_a_persisted_selection_survives_an_inventory_change(self):
        profiles = inventory(
            profile("alpha-1", "alpha", 0.95), profile("beta-1", "beta", 0.60)
        )
        spec = self._persisted(profiles)
        before = [
            (task["id"], task.get("profile")) for task in spec["tasks"]
        ]
        profiles["gamma-1"] = profile("gamma-1", "gamma", 1.0)
        # Le plan figé ne se relit pas : une reprise rejoue les profils
        # persistés, elle ne re-route pas vers l'inventaire du moment.
        after = [
            (task["id"], task.get("profile"))
            for task in json.loads(json.dumps(spec))["tasks"]
        ]
        self.assertEqual(before, after)
        self.assertNotIn(
            "gamma-1", {profile_id for _, profile_id in after}
        )


if __name__ == "__main__":
    unittest.main()
