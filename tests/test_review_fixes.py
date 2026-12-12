"""Correctifs issus de la revue du diff : chaque test fige un défaut trouvé.

Aucun modèle n'est appelé : les vérifications réelles sont simulées.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import contextlib
import importlib.util
import io
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import runner
import workspace as workspace_module
from model_selection import (
    ProbeResult, interactive_selection, plan_roles, probe_profile, probe_profiles,
    served_matches,
)
from multi_agent import compile_multi_agent_tasks
from workspace import freeze_sources, is_secret_name
import tests.test_multi_agent_intelligence as multi_agent_tests
from tests.test_multi_agent_intelligence import MultiAgentBackend

ROOT = Path(__file__).resolve().parent.parent
SHIPPED = {key: dict(value) for key, value in runner.CONFIG["profiles"].items()}


def cli():
    spec = importlib.util.spec_from_file_location("potato_cli_fixes", ROOT / "potato.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def ok_probe(profile, **options):
    return ProbeResult(profile["id"], profile["adapter"], profile["model"],
                       (profile["model"],), True, "réponse reçue")


def forbidden_probe(profile, **options):
    raise AssertionError("aucun appel de modèle ne doit avoir lieu")


class SpecialistRolesTests(unittest.TestCase):
    """Revue n° 1 : les spécialistes suivent les producteurs choisis."""

    def test_the_routers_preferred_profile_is_ignored_under_explicit_roles(self):
        plan = multi_agent_tests.routing_plan("how", fanout=3)
        plan["units"] = [
            {"id": f"u{index}", "objective": f"angle {index}",
             "required_capabilities": ["read_workspace", "structured_output"],
             "preferred_profile": "gamma", "write": False, "wave": 1, "required": True}
            for index in (1, 2, 3)
        ]
        plan["role_assignment"] = {"producers": ["alpha", "beta"], "judge": None,
                                   "synthesizer": "beta", "verifier": "judge"}
        compiled = compile_multi_agent_tasks(
            "how", request="explique", repository_path=str(ROOT), routing_plan=plan,
        )
        specialists = [task["profile"] for task in compiled.tasks
                       if task["id"].startswith("specialist-")]
        self.assertEqual(len(specialists), 3, "les unités doivent être compilées")
        self.assertEqual(specialists, ["alpha", "beta", "alpha"])
        self.assertNotIn("gamma", specialists)


class MissionGuardTests(unittest.TestCase):
    """Revues n° 2 et 3 : reprise contrôlée, refus sans arrêt du processus."""

    class Stage:
        def __init__(self, methodology, units=()):
            self.methodology, self.specialist_units = methodology, units
            self.write_intent, self.objective, self.task_type = False, "o", "investigation"

    def test_a_legacy_multi_model_stage_is_not_resumed_without_a_choice(self):
        module = cli()
        guard = module._mission_guard(str(ROOT), "/tmp/runtime", None)
        roles, refusal = guard(None, self.Stage("how"), ())
        self.assertIsNone(roles)
        self.assertIn("--models", refusal)

    def test_a_refused_stage_does_not_stop_the_mission_process(self):
        module = cli()

        def refusing(*args, **kwargs):
            raise module.ModelChoiceRefused("explicit_models_required", "refus nommé")

        module.run_natural_request = refusing
        run_stage = module._mission_stage_runner("/tmp/runtime", str(ROOT), None)
        execution = run_stage(None, self.Stage("bug-fix"), {})
        self.assertIn("refus nommé", execution.errors[0])

    def test_the_resumer_uses_the_guard_before_resuming(self):
        module = cli()
        refusals = []
        module._mission_guard = lambda *args, **kwargs: (
            lambda plan, stage, units: (refusals.append(stage.methodology) or (None, "bloqué")))
        helper = multi_agent_tests.MultiAgentIntelligenceTests()
        temporary, _, runtime, store, coordinator, compiled, _ = helper._run(
            "how", "how does this system work", backend=MultiAgentBackend(),
        )
        with temporary, store:
            run = store.create_program_run(compiled.program_spec, {"profiles": {}})
            resume = module._mission_stage_resumer(runtime, workspace=str(ROOT),
                                                  selection=["alpha", "beta"])
            execution = resume(None, self.Stage("how"), run.id)
        self.assertEqual(refusals, ["how"])
        self.assertIn("bloqué", execution.errors[0])


class ScopedSelectionTests(unittest.TestCase):
    """Revue n° 6 : la restriction aux profils choisis ne fuit pas."""

    def test_the_override_is_restored_after_the_command(self):
        module = cli()
        before = module._active_profiles()
        with module._selected_profiles(["claude-default", "grok-default"]):
            self.assertEqual(set(module._active_profiles()), {"claude-default", "grok-default"})
            self.assertEqual(module._MODEL_SELECTION, ("claude-default", "grok-default"))
        self.assertEqual(module._active_profiles(), before)
        self.assertIsNone(module._MODEL_SELECTION)


class ConcurrentSelectionTests(unittest.TestCase):
    """Seconde revue B1 : deux missions reprises en parallèle ne se mélangent pas."""

    def test_parallel_restrictions_are_serialized_and_restored(self):
        import threading
        import time

        module = cli()
        before = module._active_profiles()
        seen = {}

        def work(name, selection):
            with module._selected_profiles(selection):
                time.sleep(0.05)
                seen[name] = set(module._active_profiles())

        threads = [threading.Thread(target=work, args=("a", ["claude-default", "codex-default"])),
                   threading.Thread(target=work, args=("b", ["codex-default", "grok-default"]))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(seen["a"], {"claude-default", "codex-default"})
        self.assertEqual(seen["b"], {"codex-default", "grok-default"})
        self.assertEqual(module._active_profiles(), before)

    def test_an_unavailable_profile_is_a_named_refusal(self):
        module = cli()
        with self.assertRaises(module.ModelChoiceRefused):
            with module._selected_profiles(["claude-default", "absent-profile"]):
                pass


class SinglePathArenaTests(unittest.TestCase):
    """Seconde revue N1 : --models sur un parcours à un seul modèle reste solo."""

    def test_a_router_arena_is_brought_back_to_one_model(self):
        from routing import task_plan_from_dict

        module = cli()
        plan = task_plan_from_dict(multi_agent_tests.routing_plan("arena", topology="arena"))

        class Router:
            def plan(self, request, workspace):
                return plan

            def apply_frozen_authority(self, raw, **options):
                return raw

        captured = []
        module._execute_compiled_plan = lambda request, decision, applied, *a, **k: (
            captured.append(applied))
        with tempfile.TemporaryDirectory() as directory, \
                contextlib.redirect_stdout(io.StringIO()):
            with module._selected_profiles(["claude-default", "grok-default"]):
                module.run_natural_request(
                    "trouve la cause", workspace=directory, runtime_root=directory,
                    router_engine=Router(), methodology_override="figure-it-out",
                    require_explicit_models=True,
                )
        self.assertEqual(captured[0].topology, "solo")
        self.assertNotIn("arena", captured[0].playbooks)


class SpecialistBudgetTests(unittest.TestCase):
    """Seconde revue N2 : chaque spécialiste compte dans le budget."""

    def test_units_beyond_producers_are_counted(self):
        plan = plan_roles(["claude-default", "codex-default", "grok-default"], SHIPPED,
                          task_type="investigation", methodology="how", max_producers=4)
        self.assertEqual(plan.model_invocations(), 4)
        self.assertEqual(plan.model_invocations(parallel_tasks=4), 6)


class RunResumeSelectionTests(unittest.TestCase):
    """Seconde revue : la reprise d'un run relit les profils de sa répartition."""

    def test_the_stored_roles_give_the_resume_selection(self):
        module = cli()

        class Run:
            spec = {"tasks": [
                {"routing_plan": {"role_assignment": {
                    "producers": ["codex-default", "grok-default"], "judge": "claude-default",
                    "synthesizer": "grok-default", "verifier": None, "writer": None}}},
                {"routing_plan": {}},
            ]}

        self.assertEqual(module._run_selection(Run()),
                         ["codex-default", "grok-default", "claude-default"])

        class Legacy:
            spec = {"tasks": [{"routing_plan": {}}]}

        self.assertIsNone(module._run_selection(Legacy()))


class BudgetWithHoldsTests(unittest.TestCase):
    """Revue n° 5 : les commandes obligatoires réservent leur part du budget."""

    def test_mandatory_checks_are_counted_before_any_call(self):
        module = cli()
        recipes = [{"id": f"c{i}", "command": ["true"]} for i in range(5)]
        self.assertEqual(module._mandatory_holds(recipes, str(ROOT)), 5)
        self.assertEqual(module._mandatory_holds(
            [{"id": "x", "command": ["true"], "required": False}], str(ROOT)), 0)
        output, errors = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as runtime, \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            with self.assertRaises(SystemExit) as stop:
                module._select_verify_and_plan(
                    [("bug-fix", "bug_fix", None)],
                    "claude-default,codex-default,grok-default", str(ROOT), runtime,
                    interactive=False, probe=forbidden_probe, holds=5,
                )
        self.assertEqual(stop.exception.code, 3)
        self.assertIn("budget insuffisant", errors.getvalue())


class SinglePathSelectionTests(unittest.TestCase):
    """Revue n° 9 : --models sur un parcours à un seul modèle est respecté."""

    def test_the_choice_is_verified_and_kept(self):
        module = cli()
        with tempfile.TemporaryDirectory() as runtime, \
                contextlib.redirect_stdout(io.StringIO()):
            choice = module._prepare_models(
                "trouve la cause", "figure-it-out", "claude-default,grok-default",
                str(ROOT), runtime, interactive=False, probe=ok_probe,
            )
        self.assertEqual(choice.selection, ("claude-default", "grok-default"))
        self.assertEqual(choice.roles, {})


class ProbeFidelityTests(unittest.TestCase):
    """Revue n° 10 : correspondance des modèles et permissions du rédacteur."""

    def test_served_model_matching(self):
        cases = [("claude-opus-5-5", "claude-opus-5-5[1m]", True),
                 ("claude-opus-5-5", "claude-opus-5-5-20260901", True),
                 ("claude-opus-5", "claude-opus-5-5", False),
                 ("gpt-5.6-sol", "gpt-5.6-sol-mini", False),
                 ("cursor-grok-4.6-high", "Grok 4.6 High", True)]
        for requested, served, expected in cases:
            with self.subTest(requested=requested, served=served):
                self.assertEqual(served_matches(requested, served), expected)

    def test_the_writer_is_probed_with_write_permissions(self):
        seen = {}

        def execute(command, **options):
            seen[command[0]] = command
            return subprocess.CompletedProcess(command, 0, "OK", "model: gpt-5.6-sol\n")

        probe_profiles(["codex-default"], SHIPPED,
                       probe=lambda profile, **options: probe_profile(
                           profile, execute=execute, **options),
                       writers=["codex-default"])
        self.assertIn('default_permissions="potato_writer"', seen["codex"])


class OutcomeReconnectTests(unittest.TestCase):
    """Revue n° 11 : la reconnexion proposée est celle de l'outil du profil."""

    def test_a_claude_authentication_dropout_names_claude_auth_login(self):
        class ClaudeAuthFailure(MultiAgentBackend):
            def poll(self, handle):
                if handle.get("failed"):
                    return runner.RunnerResult("failed", None, 1, "authentication", None, {})
                return super().poll(handle)

        helper = multi_agent_tests.MultiAgentIntelligenceTests()
        temporary, _, _, store, coordinator, compiled, _ = helper._run(
            "arena", "arena with three alternatives", topology="arena", fanout=3,
            backend=ClaudeAuthFailure(fail_candidates={1}),
        )
        coordinator.profiles = {key: {**value, "adapter": "claude"}
                                for key, value in coordinator.profiles.items()}
        with temporary, store:
            status = coordinator.start(compiled.program_spec)
        missing = status.outcome["candidates"]["missing"]
        self.assertEqual(missing[0]["reconnect"], "claude auth login")


class FrozenCopyTests(unittest.TestCase):
    """Revue n° 12 : secrets supplémentaires, copie partielle, run à une tâche."""

    def test_more_secret_names_are_recognised(self):
        for name in (".envrc", "prod.tfvars", ".kube", ".docker", "secrets.yaml"):
            with self.subTest(name=name):
                self.assertTrue(is_secret_name(name))
        for name in (".env.example", "secrets.py", "config.json"):
            with self.subTest(name=name):
                self.assertFalse(is_secret_name(name))

    def test_a_partial_copy_is_removed(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source"
            source.mkdir()
            (source / "a.txt").write_text("a", encoding="utf-8")
            runtime = Path(directory) / "runtime"
            real_copytree = shutil.copytree

            def failing_copytree(src, dst, **options):
                real_copytree(src, dst, **options)
                raise OSError("disque plein")

            with mock.patch.object(workspace_module.shutil, "copytree", failing_copytree):
                with self.assertRaises(OSError):
                    freeze_sources(source, runtime, freeze_id="partial")
            self.assertFalse((runtime / "frozen-sources" / "partial").exists())

    def test_a_single_readonly_task_run_reads_a_frozen_copy_too(self):
        # Chaque rôle lit la copie figée, même seul : jamais le dossier humain.
        helper = multi_agent_tests.MultiAgentIntelligenceTests()
        temporary, _, _, store, coordinator, compiled, _ = helper._run(
            "how", "how does this system work", backend=MultiAgentBackend(),
        )
        spec = dict(compiled.program_spec)
        spec["tasks"] = [task for task in spec["tasks"] if task["id"] == "explore-architecture"]
        spec.pop("multi_agent_topology", None)
        with temporary, store:
            status = coordinator.start(spec)
            self.assertIn("frozen_sources", status.run.spec)


class MenuMessageTests(unittest.TestCase):
    """Revue n° 14 : un numéro hors liste est expliqué."""

    def test_an_out_of_range_number_is_explained(self):
        shown, answers = [], iter(["9,1", "1,2"])
        interactive_selection(SHIPPED, read=lambda prompt: next(answers), write=shown.append)
        refusal = next(line for line in shown if line.startswith("Sélection refusée"))
        self.assertNotEqual(refusal.strip(), "Sélection refusée :")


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
