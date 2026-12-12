import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit
import copy
import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import potato
from routing import (
    CapabilityPlanError,
    IntelligenceExecutor,
    IntelligenceRouter,
    PlanValidationError,
)
from runner import RunnerResult


class FakePlanner:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    def propose(self, request, context):
        self.calls += 1
        return self.responses.pop(0)


class FakeAgents:
    def __init__(self, failed_profiles=()):
        self.failed_profiles = set(failed_profiles)
        self.calls = []

    def execute(self, profile, prompt, workspace):
        self.calls.append(profile["id"])
        if profile["id"] in self.failed_profiles:
            return RunnerResult("failed", None, 7, "process_exit_7", None, {})
        if '"output_contract"' in prompt and "candidate_A" in prompt:
            output = json.dumps({"verdict": "candidate_A", "reason": "stronger"})
        else:
            output = f"answer from {profile['id']}"
        return RunnerResult("completed", output, 0, None, None, {})


class IntelligenceTests(unittest.TestCase):
    def setUp(self):
        self.profiles = copy.deepcopy(potato.CONFIG["profiles"])
        self.router = IntelligenceRouter(self.profiles)

    def test_simple_bug_routes_to_solo_writer_without_planner(self):
        planner = FakePlanner([])
        plan = IntelligenceRouter(self.profiles, planner=planner).plan(
            "corrige ce petit bug de validation",
            workspace=".",
        )

        self.assertEqual(plan.task_type, "bug_fix")
        self.assertEqual(plan.topology, "solo")
        self.assertTrue(plan.needs_write)
        self.assertIsNotNone(plan.team.writer)
        self.assertEqual(planner.calls, 0)

    def test_v1_1_routing_contract_freezes_current_readonly_and_writer_intents(self):
        cases = (
            ("Répare ce bug", "bug_fix", True, True),
            ("Explique comment réparer ce bug", "investigation", False, False),
            ("Analyse et corrige le bug", "investigation", False, False),
            ("audit ce changement", "investigation", False, False),
        )
        for request, task_type, needs_write, has_writer in cases:
            with self.subTest(request=request):
                plan = self.router.plan(request, workspace=".")
                self.assertEqual((plan.task_type, plan.needs_write, plan.topology),
                                 (task_type, needs_write, "solo"))
                self.assertEqual(plan.team.writer is not None, has_writer)

    def test_contested_architecture_routes_to_arena_with_distinct_judge(self):
        plan = self.router.plan(
            "compare deux approches contestées pour cette architecture",
            workspace=".",
        )

        self.assertEqual(plan.task_type, "architecture")
        self.assertEqual(plan.topology, "arena")
        self.assertEqual(len(plan.team.candidates), 2)
        self.assertNotIn(plan.team.judge, plan.team.candidates)

    def test_validated_arena_prepares_two_candidates_and_one_independent_judge(self):
        plan = self.router.plan(
            "compare deux approches contestées pour cette architecture", workspace="."
        )
        agents = FakeAgents()
        IntelligenceExecutor(self.profiles, agent_backend=agents).execute(
            plan, "compare deux approches contestées pour cette architecture", Path(".")
        )
        self.assertEqual(len(plan.team.candidates), 2)
        self.assertEqual(set(agents.calls), {*plan.team.candidates, plan.team.judge})
        self.assertEqual(len(agents.calls), 3)

    def test_judge_is_dynamic_and_grok_is_not_systematic(self):
        architecture = self.router.plan(
            "compare des approches d'architecture",
            workspace=".",
        )
        uncertain_bug = self.router.plan(
            "compare plusieurs causes possibles pour ce bug incertain",
            workspace=".",
        )

        # Sans mesure, codex-default (crédits limités, contrat produit) n'est plus candidat
        # et juge les deux plans ; le juge reste hors des candidats, et ce n'est pas Grok.
        for plan in (architecture, uncertain_bug):
            self.assertNotIn(plan.team.judge, plan.team.candidates)
        self.assertTrue(
            any(
                self.profiles[plan.team.judge]["adapter"] != "cursor"
                for plan in (architecture, uncertain_bug)
            )
        )

    def test_product_judgment_can_select_claude_and_grok_with_codex_judge(self):
        plan = self.router.plan(
            "compare ces approches produit et choisis la meilleure stratégie",
            workspace=".",
        )

        candidate_adapters = {
            self.profiles[profile_id]["adapter"] for profile_id in plan.team.candidates
        }
        self.assertEqual(candidate_adapters, {"claude", "cursor"})
        self.assertEqual(self.profiles[plan.team.judge]["adapter"], "codex")

    def test_insufficient_capability_rejects_plan(self):
        profiles = copy.deepcopy(self.profiles)
        for profile in profiles.values():
            profile["capabilities"]["write_code"] = "untested"

        with self.assertRaises(CapabilityPlanError):
            IntelligenceRouter(profiles).plan("implémente une petite feature", workspace=".")

    def test_planner_cannot_increase_permissions(self):
        proposal = {
            "task_type": "investigation",
            "complexity": "medium",
            "risk": "low",
            "topology": "solo",
            "needs_write": False,
            "playbooks": ["figure-it-out"],
            "team": {},
            "capabilities": ["write_code"],
            "reason": "Need broad access",
        }

        # Une correction est permise, une seule : insister ne fait rien gagner.
        planner = FakePlanner([proposal, proposal])
        with self.assertRaisesRegex(PlanValidationError, "refused twice.*write_code"):
            IntelligenceRouter(self.profiles, planner=planner).plan(
                "le résultat obtenu ne correspond pas à mon intention",
                workspace=".",
            )
        self.assertEqual(planner.calls, 2)

    def test_invalid_planner_output_retries_once_then_remains_unresolved(self):
        planner = FakePlanner(["not-json", {"invalid": True}])

        plan = IntelligenceRouter(self.profiles, planner=planner).plan(
            "le résultat obtenu ne correspond pas à mon intention",
            workspace=".",
        )

        self.assertEqual(planner.calls, 2)
        self.assertEqual(plan.task_type, "unresolved")
        self.assertEqual(plan.topology, "solo")
        self.assertFalse(plan.needs_write)
        self.assertEqual(plan.execution_status, "routing_unresolved")
        self.assertIn("ROUTING_UNRESOLVED", plan.reason)
        self.assertEqual(plan.team.candidates, ())

    def test_unavailable_planner_remains_unresolved_without_agent(self):
        planner = FakePlanner([])
        with mock.patch.object(planner, "propose", side_effect=OSError("planner unavailable")) as propose:
            plan = IntelligenceRouter(self.profiles, planner=planner).plan(
                "le résultat obtenu ne correspond pas à mon intention", workspace="."
            )
        self.assertEqual(propose.call_count, 2)
        self.assertEqual(plan.execution_status, "routing_unresolved")
        self.assertEqual(plan.team.candidates, ())

    def test_repair_and_choice_intentions_survive_unavailable_planner(self):
        planner = FakePlanner(["not-json", {"invalid": True}])
        repair = IntelligenceRouter(self.profiles, planner=planner).plan(
            "Répare la pagination lorsque plusieurs événements partagent le même timestamp",
            workspace=".",
        )
        choice = IntelligenceRouter(self.profiles, planner=planner).plan(
            "Choisis entre appel synchrone et file durable pour ces événements",
            workspace=".",
        )
        self.assertEqual(planner.calls, 0)
        self.assertEqual((repair.task_type, repair.needs_write), ("bug_fix", True))
        self.assertEqual(choice.task_type, "judgment")
        self.assertFalse(choice.needs_write)
        self.assertEqual(repair.execution_status, "supported")
        self.assertEqual(choice.execution_status, "supported")

    def test_repair_command_is_distinct_from_analytical_context(self):
        expected = (
            ("Répare ce bug", "bug_fix", True),
            ("Corrige ce bug", "bug_fix", True),
            ("Réparer ce bug", "bug_fix", True),
            ("Explique comment réparer ce bug", "investigation", False),
            ("Analyse comment réparer ce bug", "investigation", False),
            ("analyse cet objectif : Répare ce bug", "investigation", False),
        )
        for request, task_type, needs_write in expected:
            with self.subTest(request=request):
                plan = self.router.plan(request, workspace=".")
                self.assertEqual((plan.task_type, plan.needs_write), (task_type, needs_write))

    def test_multidimensional_analysis_keeps_swarm_despite_repair_context(self):
        plan = self.router.plan(
            "analyse tout ce système : sécurité, tests, architecture et performance. Répare...",
            workspace=".",
        )
        self.assertEqual((plan.task_type, plan.topology, plan.needs_write),
                         ("investigation", "swarm", False))
        self.assertEqual({unit.id for unit in plan.units},
                         {"security", "tests", "architecture", "performance"})

    def test_explaining_how_to_repair_does_not_grant_write(self):
        plan = self.router.plan("explique comment réparer la pagination", workspace=".")
        self.assertFalse(plan.needs_write)
        self.assertIsNone(plan.team.writer)

    def test_unknown_request_does_not_prepare_or_launch_an_agent(self):
        planner = FakePlanner(["not-json", {"invalid": True}])
        plan = IntelligenceRouter(self.profiles, planner=planner).plan(
            "le résultat obtenu ne correspond pas à mon intention", workspace="."
        )
        agents = FakeAgents()
        result = IntelligenceExecutor(self.profiles, agent_backend=agents).execute(
            plan, "le résultat obtenu ne correspond pas à mon intention", Path(".")
        )
        self.assertEqual(result.status, "routing_unresolved")
        self.assertEqual(agents.calls, [])

    def test_repair_need_without_validated_writer_is_explicitly_blocked(self):
        profiles = copy.deepcopy(self.profiles)
        for profile in profiles.values():
            profile["capabilities"]["write_code"] = "untested"
        with self.assertRaises(CapabilityPlanError):
            IntelligenceRouter(profiles, planner=FakePlanner([])).plan(
                "Répare la pagination", workspace="."
            )

    def test_degraded_arena_never_declares_survivor_as_winner(self):
        plan = self.router.plan("compare des approches d'architecture", workspace=".")
        agents = FakeAgents(failed_profiles={plan.team.candidates[0]})

        result = IntelligenceExecutor(self.profiles, agent_backend=agents).execute(
            plan,
            "compare des approches d'architecture",
            Path("."),
        )

        self.assertEqual(result.status, "degraded_evaluation")
        self.assertIsNone(result.winner)

    def test_arena_winner_for_code_uses_single_runtime_writer(self):
        proposal = {
            "task_type": "feature",
            "complexity": "high",
            "risk": "medium",
            "topology": "arena",
            "needs_write": True,
            "playbooks": ["feature", "arena", "prove-it-works"],
            "team": {},
            "capabilities": [],
            "reason": "Competing implementation approaches",
        }
        plan = IntelligenceRouter(
            self.profiles,
            planner=FakePlanner([proposal]),
        ).plan("propose une solution inédite puis implémente-la", workspace=".")
        calls = []

        result = IntelligenceExecutor(
            self.profiles,
            agent_backend=FakeAgents(),
            writer_executor=lambda **kwargs: calls.append(kwargs) or "artifact-1",
        ).execute(plan, "propose une solution inédite puis implémente-la", Path("."))

        self.assertEqual(result.status, "completed")
        self.assertEqual(len(calls), 1)
        self.assertEqual(result.artifact, "artifact-1")

    def test_plan_only_executes_no_worker_and_manual_roles_remain(self):
        class FailingExecutor:
            def execute(self, *args, **kwargs):
                raise AssertionError("worker must not run")

        output = io.StringIO()
        with redirect_stdout(output):
            potato.run_natural_request(
                "analyse cette architecture",
                workspace=".",
                plan_only=True,
                router_engine=self.router,
                executor=FailingExecutor(),
            )

        rendered = json.loads(output.getvalue())
        self.assertEqual(rendered["task_type"], "architecture")
        self.assertIn("agents", rendered)
        for role in ("feature", "bug-fix", "architecture", "arena", "cross-judge", "review"):
            self.assertIn(role, potato.CONFIG["roles"])

    def test_legacy_multi_agent_commands_are_refused_before_any_call(self):
        # Ces rôles historiques font travailler plusieurs modèles figés dans
        # router.json, sans choix explicite ni plan des rôles : refus net.
        for role in ("feature", "bug-fix", "refactoring", "hardest-tasks", "arena"):
            with self.subTest(role=role):
                with (
                    mock.patch.object(potato, "run_group", return_value=({}, [])) as run_group,
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()),
                ):
                    with self.assertRaises(SystemExit) as stop:
                        potato.run_legacy_command([role, "ajoute un bouton", "--workspace", "."])
                    self.assertEqual(stop.exception.code, 3)
                    run_group.assert_not_called()

    def test_single_agent_legacy_commands_keep_their_route(self):
        for role, agents in potato.CONFIG["roles"].items():
            if len(agents) != 1 or role == "arena":
                continue
            with self.subTest(role=role):
                with (
                    mock.patch.object(potato, "build_prompt", return_value="prompt"),
                    mock.patch.object(potato, "_frozen_prompt_material",
                                      return_value=({}, None)),
                    mock.patch.object(potato, "run_group", return_value=({}, [])) as run_group,
                    redirect_stdout(io.StringIO()),
                ):
                    try:
                        potato.run_legacy_command([role, "analyse", "--workspace", "."])
                    except Exception:
                        pass
                    self.assertEqual(run_group.call_args[0][0], agents)


if __name__ == "__main__":
    unittest.main()
