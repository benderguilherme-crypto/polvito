"""Simulation de toutes les combinaisons des profils livrés, sans aucun modèle.

Pour chaque parcours multi-modèles (arena, architecture, review, how, why,
écriture) et chaque choix de 2 ou 3 profils parmi ceux de router.json :
répartition valide ou refus expliqué, budget insuffisant, connexion en échec
sur chaque profil, absence de juge indépendant ; puis l'écriture et les
missions de bout en bout avec un fournisseur simulé.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import contextlib
import importlib.util
import io
import itertools
import json
import tempfile
import unittest
from pathlib import Path

import runner
from catalog import Catalog
from methodology import MethodologyCatalog
from model_selection import (
    unqualified_capabilities,
    METHOD_SHAPES, WRITER_METHODS, ProbeResult, SelectionError, budget_problem, plan_roles,
)
from models import RunState
from multi_agent import compile_writer_arena_tasks
from playbooks import compile as compile_methodology
from program import ProgramCoordinator
from admission import AdmittedRunner
from routing import TaskPlan, TeamPlan
from store import SQLiteStore
import tests.test_methodology as methodology_tests

ROOT = Path(__file__).resolve().parent.parent
SHIPPED = {key: dict(value) for key, value in runner.CONFIG["profiles"].items()}
TASK_TYPES = {"arena": "architecture", "architect": "architecture", "how": "investigation",
              "why": "investigation", "interrogate": "review", "bug-fix": "bug_fix",
              "feature": "feature", "refactoring": "refactoring",
              "figure-it-out": "investigation"}
SELECTIONS = [list(combo) for size in (2, 3) for combo in itertools.combinations(sorted(SHIPPED), size)]
WRITE = ("write_isolated_workspace", "execute_commands", "write_code")


def validated(profile_id, *capabilities):
    return all(SHIPPED[profile_id]["capabilities"].get(name) == "validated"
               for name in capabilities)


# Les profils incompatibles restent autorisés mais ne participent pas au parcours.
UNQUALIFIED = {item for item in SHIPPED
               if not validated(item, "read_workspace", "structured_output")}
# Qualifiés pour proposer, ni pour juger ni pour relire (Sonnet 5.5, 2 nov.) : un plan
# valide ne leur confie jamais un rôle de garant, sinon le refus est motivé.
PRODUCER_ONLY = {item for item in SHIPPED if item not in UNQUALIFIED
                 and not validated(item, "judge") and not validated(item, "review")}


def cli():
    spec = importlib.util.spec_from_file_location("potato_cli_combinations", ROOT / "potato.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class EveryCombinationTests(unittest.TestCase):
    """Chaque parcours × chaque choix : plan cohérent, ou refus qui dit pourquoi."""

    def test_every_method_and_selection(self):
        for method, selection in itertools.product(sorted(METHOD_SHAPES), SELECTIONS):
            with self.subTest(method=method, selection=selection):
                writer = method in WRITER_METHODS
                compatible = [item for item in selection if item not in UNQUALIFIED]
                can_write = any(validated(item, *WRITE) for item in selection)
                roleless = UNQUALIFIED.intersection(selection)
                # Comparaison avec garant : trois modèles. Écriture : deux suffisent
                # (un rédacteur et un juge distinct qui contrôle son approche).
                minimum = 3 if method in {"arena", "architect"} else 2
                models = {SHIPPED[item]["model"] for item in compatible}
                if PRODUCER_ONLY.intersection(selection):
                    try:
                        plan = plan_roles(selection, SHIPPED, task_type=TASK_TYPES[method],
                                          methodology=method)
                    except SelectionError as refused:
                        self.assertIn("aucune répartition valide", str(refused))
                        continue
                    self.assertFalse({plan.judge, plan.verifier} & PRODUCER_ONLY)
                    self.assertTrue(set(plan.used) <= set(selection))
                    continue
                if (len(compatible) < minimum or (writer and not can_write)
                        or (writer and len(models) < 2)):
                    with self.assertRaises(SelectionError):
                        plan_roles(selection, SHIPPED, task_type=TASK_TYPES[method],
                                   methodology=method)
                    continue
                plan = plan_roles(selection, SHIPPED, task_type=TASK_TYPES[method],
                                  methodology=method)
                used = {*plan.producers, plan.synthesizer} | {plan.judge, plan.verifier} - {None}
                self.assertTrue(used <= set(selection))
                self.assertFalse(set(plan.producers) & UNQUALIFIED)
                if not writer:
                    self.assertFalse(used & UNQUALIFIED)
                self.assertEqual(set(plan.allowed), set(selection))
                self.assertNotEqual(plan.synthesizer, plan.verifier)
                if minimum == 3:
                    self.assertEqual(len(set(plan.producers)), len(plan.producers))
                if writer and len(plan.producers) == 1:
                    # Rédacteur + contrôleur : le juge n'écrit pas et n'a rien proposé.
                    self.assertNotEqual(SHIPPED[plan.judge]["model"],
                                        SHIPPED[plan.synthesizer]["model"])
                else:
                    self.assertEqual(len(plan.producers), 2)
                if METHOD_SHAPES[method]["judge"]:
                    self.assertTrue(validated(plan.judge, "judge"))
                else:
                    self.assertIsNone(plan.judge)
                if writer:
                    self.assertIsNone(plan.verifier)
                    self.assertTrue(validated(plan.synthesizer, *WRITE))
                elif not METHOD_SHAPES[method]["verifier"]:
                    self.assertIsNone(plan.verifier)
                else:
                    self.assertTrue(validated(plan.verifier, "review"))
                if method == "interrogate":
                    self.assertTrue(all(validated(item, "review") for item in plan.producers))
                self.assertTrue(plan.independent)
                self.assertFalse(plan.cross_review)
                if plan.verifier:
                    self.assertNotIn(plan.verifier, plan.producers)
                if plan.judge:
                    self.assertNotIn(plan.judge, plan.producers)

    def test_an_insufficient_budget_is_named_for_every_plan(self):
        for method, selection in itertools.product(sorted(METHOD_SHAPES), SELECTIONS):
            try:
                plan = plan_roles(selection, SHIPPED, task_type=TASK_TYPES[method],
                                  methodology=method)
            except SelectionError:
                continue
            needed = plan.model_invocations()
            with self.subTest(method=method, selection=selection):
                self.assertIsNone(budget_problem(plan, needed))
                problem = budget_problem(plan, needed - 1)
                self.assertIn(f"au moins {needed} appels", problem)
                self.assertIn("Aucun rôle obligatoire n'est retiré", problem)


class FailedConnectionTests(unittest.TestCase):
    """Un profil en échec, quel qu'il soit, arrête tout avant le parcours."""

    def test_each_failing_profile_stops_with_its_own_reconnect(self):
        for selection in SELECTIONS:
            for failing in selection:
                with self.subTest(selection=selection, failing=failing):
                    module = cli()
                    adapter = SHIPPED[failing]["adapter"]

                    def probe(profile, failing=failing):
                        ok = profile["id"] != failing
                        return ProbeResult(
                            profile["id"], profile["adapter"], profile["model"],
                            (profile["model"],) if ok else (), ok,
                            "réponse reçue" if ok else "échec authentication",
                            None if ok else runner.reconnect_command(profile["adapter"]),
                        )

                    probed = []

                    def counting(profile, probe=probe):
                        probed.append(profile["id"])
                        return probe(profile)

                    output, errors = io.StringIO(), io.StringIO()
                    compatible = set(selection) - UNQUALIFIED
                    should_stop = len(compatible) < 3 or failing in compatible
                    with tempfile.TemporaryDirectory() as runtime, \
                            contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
                        if should_stop:
                            with self.assertRaises(SystemExit) as stop:
                                module._select_verify_and_plan(
                                    [("arena", "architecture")], ",".join(selection), str(ROOT),
                                    runtime, interactive=False, probe=counting)
                            self.assertEqual(stop.exception.code, 3)
                        else:
                            choice = module._select_verify_and_plan(
                                [("arena", "architecture")], ",".join(selection), str(ROOT),
                                runtime, interactive=False, probe=counting)
                            self.assertEqual(set(choice.selection), compatible)
                    self.assertTrue(set(probed) <= compatible)
                    if len(compatible) < 3:
                        self.assertEqual(probed, [])
                        self.assertIn("ARRÊT avant tout appel", errors.getvalue())
                    elif failing in compatible:
                        self.assertIn(runner.reconnect_command(adapter), output.getvalue())
                        self.assertIn(failing, errors.getvalue())
                        self.assertNotIn("PLAN DES RÔLES", output.getvalue())
                    else:
                        self.assertNotIn(failing, probed)
                        self.assertIn("Exclu de ce parcours", output.getvalue())
                    self.assertIsNone(module._PROFILE_OVERRIDE)


class WriterTests(unittest.TestCase):
    ROLES = {"producers": ["candidate-b", "candidate-a"], "judge": "independent-judge",
             "synthesizer": "candidate-b", "writer": "candidate-b", "verifier": None}

    def _plan(self):
        return TaskPlan(
            task_type="bug_fix", complexity="high", risk="high", topology="arena",
            needs_write=True, playbooks=("bug-fix", "arena"),
            team=TeamPlan(("candidate-a", "candidate-b"), "candidate-a", None,
                          "independent-judge"),
            capabilities=("execute_commands", "judge", "read_workspace",
                          "structured_output", "write_code", "write_isolated_workspace"),
            reason="explicit writer roles", role_assignment=self.ROLES,
        )

    def test_the_writer_arena_follows_the_chosen_roles(self):
        compiled = compile_writer_arena_tasks(
            "bug-fix", request="corrige", routing_plan=self._plan().as_dict(),
            change_scope=["**"], required_capabilities=list(WRITE), profile_id="candidate-a",
        )
        profiles = {task["id"]: task.get("profile") for task in compiled.tasks}
        self.assertEqual(profiles["candidate-1"], "candidate-b")
        self.assertEqual(profiles["candidate-2"], "candidate-a")
        self.assertEqual(profiles["judge"], "independent-judge")
        self.assertEqual(profiles["implement"], "candidate-b")

    def test_choosing_models_for_writing_turns_the_plan_into_an_arena(self):
        solo = TaskPlan(
            task_type="bug_fix", complexity="low", risk="low", topology="solo",
            needs_write=True, playbooks=("bug-fix",),
            team=TeamPlan(("codex-default",), "codex-default", None, None),
            capabilities=("read_workspace", *WRITE), reason="planner",
        )
        roles = plan_roles(["claude-default", "codex-default", "grok-default"], SHIPPED,
                           task_type="bug_fix", methodology="bug-fix")
        applied = cli()._apply_role_plan(solo, roles)
        self.assertEqual(applied.topology, "arena")
        self.assertIn("arena", applied.playbooks)
        self.assertIn("judge", applied.capabilities)
        # Sans aucune mesure, les crédits Codex limités passent après (contrat produit §2).
        self.assertEqual(applied.team.writer, "grok-default")
        self.assertEqual(applied.role_assignment["writer"], "grok-default")

    def test_a_writer_arena_is_approved_only_through_its_official_checks(self):
        for recipe, expected in ((["git", "diff", "--check"], "approved"),
                                 (["false"], "not_approved")):
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                source, base = methodology_tests.source_repo(root)
                runtime = root / "runtime"
                runtime.mkdir()
                profiles = {
                    name: {**methodology_tests.profile(), "id": name, "model": f"model-{name}", "family": family}
                    for name, family in (("candidate-a", "fa"), ("candidate-b", "fb"),
                                         ("independent-judge", "fc"))
                }
                compiled = compile_methodology(
                    "bug-fix", catalog=Catalog(ROOT), methodology_catalog=MethodologyCatalog(ROOT),
                    methodology_ids=("bug-fix", "arena"), request="Corrige via l'arène",
                    repository_path=str(source), base_commit=base,
                    recipes=[{"id": "check", "command": recipe, "expect": "success"}],
                    routing_plan=self._plan().as_dict(), selection_source="natural",
                )
                with SQLiteStore(runtime / "runtime.db") as store:
                    status = ProgramCoordinator(
                        store, profiles=profiles, runtime_root=runtime,
                        runner_backend=AdmittedRunner(
                            runtime, backend=methodology_tests.ArenaBackend()),
                        catalog=Catalog(ROOT),
                    ).start(compiled.program_spec)
                    tasks = {task.step: task.metadata.get("profile")
                             for task in store.list_tasks(status.run.id)}
                self.assertEqual(tasks["implement"], "candidate-b")
                self.assertEqual(tasks["judge"], "independent-judge")
                self.assertEqual(status.outcome["result"], expected)
                if expected == "approved":
                    self.assertEqual(status.run.state, RunState.FINISHED)
                    self.assertEqual(status.outcome["verification"], "passed")
                else:
                    self.assertEqual(status.outcome["verification"], "failed")


class MissionTests(unittest.TestCase):
    """Une mission lancée par l'opérateur ne contourne ni le choix ni les contrôles."""

    class Stage:
        def __init__(self, methodology, units=(), write=False):
            self.methodology, self.specialist_units = methodology, units
            self.write_intent, self.objective, self.task_type = write, "objectif", "investigation"

    def _runner(self, module, **options):
        calls = []

        def fake_run(request, **kwargs):
            calls.append(kwargs)
            return {"status": "refused"}

        module.run_natural_request = fake_run
        return module._mission_stage_runner("/tmp/runtime", str(ROOT), None, **options), calls

    def test_a_multi_model_stage_without_a_choice_never_starts(self):
        module = cli()
        run_stage, calls = self._runner(module)
        for stage in (self.Stage("how"), self.Stage("feature", units=({}, {}))):
            with self.subTest(methodology=stage.methodology):
                execution = run_stage(None, stage, {})
                self.assertEqual(calls, [])
                self.assertIn("--models", execution.errors[0])

    def test_a_single_model_stage_runs_under_the_same_guard(self):
        module = cli()
        run_stage, calls = self._runner(module)
        run_stage(None, self.Stage("bug-fix", write=True), {})
        self.assertIsNone(calls[0]["role_plan"])
        self.assertTrue(calls[0]["require_explicit_models"])

    def test_the_chosen_roles_reach_the_stage(self):
        module = cli()
        roles = {"how": plan_roles(["claude-default", "grok-default"], SHIPPED,
                                   task_type="investigation", methodology="how")}
        run_stage, calls = self._runner(
            module, selection=["claude-default", "grok-default"], roles=roles)
        run_stage(None, self.Stage("how"), {})
        self.assertIs(calls[0]["role_plan"], roles["how"])

    def test_a_resumed_mission_verifies_its_stored_choice_once(self):
        module = cli()
        verified = []
        module._select_verify_and_plan = lambda stages, models, *args, **kwargs: (
            verified.append(models) or module.ModelChoice(tuple(models.split(",")),
                                                          {"how": "roles-how"}))

        class Plan:
            stages = ()

        run_stage, calls = self._runner(module, selection=["claude-default", "grok-default"])
        run_stage(Plan(), self.Stage("how"), {})
        run_stage(Plan(), self.Stage("how"), {})
        self.assertEqual(verified, ["claude-default,grok-default"])
        self.assertEqual([call["role_plan"] for call in calls], ["roles-how", "roles-how"])

    def test_a_failed_reverification_blocks_the_stage(self):
        module = cli()

        def failing(*args, **kwargs):
            raise SystemExit(3)

        module._select_verify_and_plan = failing

        class Plan:
            stages = ()

        run_stage, calls = self._runner(module, selection=["claude-default", "grok-default"])
        execution = run_stage(Plan(), self.Stage("how"), {})
        self.assertEqual(calls, [])
        self.assertIn("code 3", execution.errors[0])

    def test_the_mission_command_requires_a_choice_without_terminal(self):
        import subprocess
        import sys
        with tempfile.TemporaryDirectory() as directory:
            source, _ = methodology_tests.source_repo(Path(directory))
            completed = subprocess.run(
                [sys.executable, str(ROOT / "potato.py"), "run",
                 "Explique comment fonctionne ce module.", "--workspace", str(source),
                 "--runtime-root", str(Path(directory) / "runtime")],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120,
            )
        self.assertEqual(completed.returncode, 2, completed.stderr)
        self.assertIn("choix des modèles refusé", completed.stderr)
        self.assertIn("--models", completed.stderr)


class RequiredRoleTests(unittest.TestCase):
    def test_an_incomplete_required_role_is_never_approved(self):
        from models import TaskState
        from tests.test_multi_agent_intelligence import MultiAgentBackend
        import tests.test_multi_agent_intelligence as multi_agent_tests

        helper = multi_agent_tests.MultiAgentIntelligenceTests()
        temporary, _, _, store, coordinator, compiled, _ = helper._run(
            "arena", "arena with three alternatives", topology="arena", fanout=3,
            backend=MultiAgentBackend(),
        )
        with temporary, store:
            status = coordinator.start(compiled.program_spec)
            self.assertEqual(status.outcome["result"], "approved")
            judge = next(task for task in store.list_tasks(status.run.id) if task.step == "judge")
            # État incohérent simulé : la règle défensive doit l'attraper.
            store.connection.execute(
                "UPDATE tasks SET state=? WHERE id=?", (TaskState.BLOCKED.value, judge.id))
            store.connection.commit()
            outcome = coordinator.outcome(status.run.id)
        self.assertEqual(outcome["result"], "not_approved")
        self.assertIn("required_roles_incomplete:judge", outcome["reasons"])


class ProducerDropoutTests(unittest.TestCase):
    def test_a_lost_explorer_above_the_minimum_is_named_and_does_not_block(self):
        from runner import RunnerResult
        from tests.test_multi_agent_intelligence import MultiAgentBackend
        import tests.test_multi_agent_intelligence as multi_agent_tests

        class LosingOneExplorer(MultiAgentBackend):
            lost = False

            def start(self, invocation, context):
                handle = super().start(invocation, context)
                if self.calls[-1]["role"] == "explorer" and not self.lost:
                    self.lost = True
                    return {"failed": True}
                return handle

        helper = multi_agent_tests.MultiAgentIntelligenceTests()
        temporary, _, _, store, coordinator, compiled, _ = helper._run(
            "how", "how does this system work", fanout=3, backend=LosingOneExplorer(),
        )
        with temporary, store:
            status = coordinator.start(compiled.program_spec)
        outcome = status.outcome
        self.assertEqual(outcome["candidates"]["planned"], 3)
        self.assertEqual(outcome["candidates"]["completed"], 2)
        # Deux explorateurs sur trois atteignent le minimum : le manquant est nommé,
        # il ne bloque pas ; la vérification indépendante décide.
        self.assertEqual(len(outcome["candidates"]["tolerated"]), 1)
        self.assertNotIn("candidates_missing", outcome["reasons"])
        self.assertEqual(outcome["result"], "approved")


class SwarmRolesTests(unittest.TestCase):
    def test_specialists_follow_the_displayed_plan(self):
        module = cli()
        captured = []
        roles = plan_roles(["claude-default", "codex-default", "grok-default"], SHIPPED,
                           task_type="investigation", methodology="how")
        from tests.test_multi_agent_intelligence import routing_plan
        from routing import task_plan_from_dict

        plan = task_plan_from_dict(routing_plan("how", topology="swarm", fanout=3))

        class Router:
            def plan_specialists(self, request, **kwargs):
                return plan

        module._execute_compiled_plan = lambda request, decision, plan, *a, **k: captured.append(plan)
        with tempfile.TemporaryDirectory() as directory:
            module.run_natural_request(
                "Explique comment fonctionne ce module.", workspace=directory,
                runtime_root=directory, router_engine=Router(), methodology_override="how",
                swarm_units=[{"id": "u1"}, {"id": "u2"}], role_plan=roles,
            )
        self.assertEqual(captured[0].role_assignment["producers"], list(roles.producers))
        self.assertEqual(captured[0].role_assignment["verifier"], roles.verifier)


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
