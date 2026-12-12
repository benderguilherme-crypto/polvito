"""Choix explicite étendu à tous les parcours multi-modèles, et ses garde-fous.

Couvre : l'échec de connexion Claude rendu dans sa réponse JSON (B1), le
choix exigé pour arena, architecture, review et la demande libre, la
faisabilité et le budget vérifiés avant tout appel de modèle, le refus au
lieu d'un retrait silencieux par le budget, et la copie figée sans secrets
ni reste en cas d'échec. Aucun modèle n'est appelé.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import runner
from model_selection import SelectionError, plan_roles, probe_profile
from multi_agent import compile_multi_agent_tasks
from routing import task_plan_from_dict
from store import ProgramDefinitionError
from workspace import freeze_sources, source_fingerprint
import tests.test_multi_agent_intelligence as multi_agent_tests
from tests.test_multi_agent_intelligence import MultiAgentBackend
from tests.probe_fixtures import fake_isolation

ROOT = Path(__file__).resolve().parent.parent
CLAUDE_LOGGED_OUT = json.dumps({
    "type": "result", "subtype": "success", "is_error": True,
    "result": "Invalid API key · Please run /login",
})


def shipped():
    return {key: dict(value) for key, value in runner.CONFIG["profiles"].items()}


def cli(profiles=None):
    spec = importlib.util.spec_from_file_location("potato_cli_coverage", ROOT / "potato.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if profiles is not None:
        module._PROFILE_OVERRIDE = profiles
    return module


def without_review(*profile_ids):
    profiles = json.loads(json.dumps(shipped()))
    for profile_id in profile_ids or ("codex-default", "grok-default"):
        profiles[profile_id]["capabilities"]["review"] = "untested"
    return profiles


def forbidden_probe(profile):
    raise AssertionError("no model may be called before feasibility and budget pass")


def _stopped(function, *args, **kwargs):
    output, errors = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
        try:
            function(*args, **kwargs)
        except SystemExit as stop:
            return stop.code, output.getvalue(), errors.getvalue()
    raise AssertionError("the launch was expected to stop")


class ClaudeAuthenticationTests(unittest.TestCase):
    """B1 : Claude rend son erreur dans la réponse JSON, pas sur stderr."""

    def test_the_json_error_is_an_authentication_failure(self):
        for code in (0, 1):
            result = runner.normalize_result(
                adapter="claude", exit_code=code, stdout=CLAUDE_LOGGED_OUT,
                stderr="", raw_log_path="-",
            )
            self.assertEqual(result.error_code, "authentication")
            self.assertEqual(result.metadata["remediation"], "claude auth login")
            self.assertIn("Invalid API key", result.metadata["provider_error"])

    def test_the_probe_shows_the_message_and_the_claude_reconnect(self):
        profile = {**shipped()["claude-default"], "id": "claude-default"}
        with fake_isolation():  # lancement isolé réel, trousseau factice
            result = probe_profile(profile, execute=lambda command, **options:
                                   subprocess.CompletedProcess(command, 1, CLAUDE_LOGGED_OUT, ""))
        self.assertFalse(result.ok)
        self.assertIn("authentication", result.detail)
        self.assertIn("Invalid API key", result.detail)
        self.assertEqual(result.reconnect, "claude auth login")


class EveryMultiModelEntryTests(unittest.TestCase):
    """Sans terminal ni --models, chaque entrée multi-modèles refuse tout de suite."""

    def _refused(self, *arguments):
        # Dossier runtime temporaire : la découverte hors ligne y écrit.
        with tempfile.TemporaryDirectory() as runtime:
            completed = subprocess.run(
                [sys.executable, str(ROOT / "potato.py"), *arguments],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60, cwd=ROOT,
                env={**os.environ, "POTATO_RUNTIME_ROOT": runtime},
            )
        return completed.returncode, completed.stderr

    def test_architecture_review_and_free_requests_require_a_choice(self):
        cases = (
            (("architecture", "conçois la diffusion"), "architect"),
            (("review", "relis ce changement"), "interrogate"),
            (("Explique comment fonctionne ce module.",), "how"),
            (("Pourquoi cette décision existe dans ce dépôt ?",), "why"),
        )
        for arguments, method in cases:
            with self.subTest(method=method):
                code, errors = self._refused(*arguments)
                self.assertEqual(code, 2, errors)
                self.assertIn(method, errors)
                self.assertIn("--models", errors)

    def test_a_single_model_request_needs_no_choice(self):
        with tempfile.TemporaryDirectory() as runtime:
            self.assertIsNone(cli()._prepare_models(
                "corrige ce bug dans app.py", None, None, str(ROOT), runtime,
                interactive=False, probe=forbidden_probe,
            ))


class FeasibilityBeforeCallsTests(unittest.TestCase):
    """Rôles et budget sont validés avant le premier appel de modèle."""

    def test_an_arena_without_a_review_profile_stops_before_any_call(self):
        with tempfile.TemporaryDirectory() as runtime:
            code, _, errors = _stopped(
                cli(without_review())._prepare_models, "compare", "arena", "codex-default,grok-default",
                str(ROOT), runtime, interactive=False, probe=forbidden_probe,
            )
        self.assertEqual(code, 3)
        self.assertIn("avant tout appel de modèle", errors)
        self.assertIn("claude-default", errors)

    def test_a_review_panel_needs_two_review_capable_profiles(self):
        with tempfile.TemporaryDirectory() as runtime:
            code, _, errors = _stopped(
                cli(without_review())._prepare_models, "relis", "interrogate", "claude-default,codex-default",
                str(ROOT), runtime, interactive=False, probe=forbidden_probe,
            )
        self.assertEqual(code, 3)
        self.assertIn("review", errors)

    def test_an_insufficient_budget_is_refused_with_the_numbers(self):
        with tempfile.TemporaryDirectory() as runtime:
            Path(runtime, "governor.json").write_text(json.dumps({
                "run": {"invocations": 4, "concurrency": 4, "retries": 0},
                "adhoc": {"invocations": 1}, "planning": {"invocations": 2},
            }))
            code, _, errors = _stopped(
                cli()._prepare_models, "compare", "arena",
                "claude-default,codex-default,grok-default", str(ROOT), runtime,
                interactive=False, probe=forbidden_probe,
            )
        self.assertEqual(code, 3)
        self.assertIn("budget insuffisant", errors)
        self.assertIn("5 appels", errors)
        self.assertIn("même réduit à 2 producteurs", errors)
        self.assertIn("Aucun rôle obligatoire n'est retiré", errors)


class RolesAcrossMethodsTests(unittest.TestCase):
    def _sound(self, plan, selected):
        used = {*plan.producers, plan.synthesizer, plan.verifier} | (
            {plan.judge} if plan.judge else set())
        self.assertEqual(used, set(selected))
        self.assertNotEqual(plan.synthesizer, plan.verifier)

    def test_how_with_three_profiles_keeps_the_verifier_out_of_production(self):
        selected = ["claude-default", "codex-default", "grok-default"]
        plan = plan_roles(selected, shipped(), task_type="investigation", methodology="how")
        self._sound(plan, selected)
        self.assertIsNone(plan.judge)
        self.assertEqual(len(plan.producers), 2)
        self.assertNotIn(plan.verifier, plan.producers)
        self.assertTrue(plan.independent)

    def test_two_profiles_share_a_producer_and_keep_an_independent_verifier(self):
        # Vérification indépendante obligatoire : plus de revue croisée. how/why
        # partagent un producteur, l'autre modèle vérifie seul.
        for method in ("how", "why"):
            with self.subTest(method=method):
                plan = plan_roles(["claude-default", "grok-default"], shipped(),
                                  task_type="architecture", methodology=method)
                self._sound(plan, ["claude-default", "grok-default"])
                self.assertFalse(plan.cross_review)
                self.assertNotIn(plan.verifier, plan.producers)
                self.assertTrue(plan.independent)

    def test_two_profiles_cannot_compare_architectures_with_a_guarantor(self):
        # Deux alternatives distinctes et un garant exigent trois modèles.
        with self.assertRaises(SelectionError):
            plan_roles(["claude-default", "grok-default"], shipped(),
                       task_type="architecture", methodology="architect")

    def test_why_never_plans_more_investigators_than_available_angles(self):
        selected = ["claude-default", "codex-default", "grok-default"]
        plan = plan_roles(selected, shipped(), task_type="investigation",
                          methodology="why", max_producers=2)
        self.assertEqual(len(plan.producers), 2)
        with self.assertRaises(SelectionError):
            plan_roles(selected, shipped(), task_type="investigation",
                       methodology="why", max_producers=1)

    def test_each_method_compiles_the_explicit_assignment(self):
        cases = {
            "how": (["alpha", "beta", "gamma"], "synthesize", "explore-"),
            "interrogate": (["alpha", "beta"], "reconcile", "review-"),
            "architect": (["alpha", "beta"], "architecture-synthesis", "alternative-"),
        }
        for method, (producers, synthesis_id, prefix) in cases.items():
            with self.subTest(method=method):
                plan = multi_agent_tests.routing_plan(method, fanout=4)
                plan["role_assignment"] = {
                    "producers": producers, "judge": None,
                    "synthesizer": producers[-1], "verifier": "judge",
                }
                compiled = compile_multi_agent_tasks(
                    method, request="analyse", repository_path=str(ROOT),
                    routing_plan=plan,
                )
                profiles = {task["id"]: task["profile"] for task in compiled.tasks}
                produced = [value for key, value in profiles.items() if key.startswith(prefix)]
                self.assertEqual(produced, producers)
                self.assertEqual(profiles[synthesis_id], producers[-1])
                self.assertEqual(profiles["final-verification"], "judge")


class NoSilentRemovalTests(unittest.TestCase):
    def test_an_explicit_selection_is_refused_rather_than_reduced(self):
        helper = multi_agent_tests.MultiAgentIntelligenceTests()
        temporary, _, _, store, coordinator, compiled, _ = helper._run(
            "arena", "arena with three alternatives", topology="arena", fanout=3,
            budget=4, backend=MultiAgentBackend(),
        )
        for task in compiled.program_spec["tasks"]:
            task.setdefault("routing_plan", {})["role_assignment"] = {
                "producers": ["alpha", "beta", "gamma"], "judge": "judge",
                "synthesizer": "gamma", "verifier": "judge",
            }
        with temporary, store:
            with self.assertRaises(ProgramDefinitionError) as raised:
                coordinator.start(compiled.program_spec)
            runs = store.connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
            self.assertEqual(runs, 0)
        self.assertIn("no selected profile is removed", str(raised.exception))

    def test_the_writer_route_turned_multi_model_is_refused(self):
        plan = task_plan_from_dict(
            multi_agent_tests.routing_plan("bug-fix", topology="arena", write=True))

        class Router:
            def plan(self, request, workspace):
                return plan

            def apply_frozen_authority(self, raw, **options):
                return raw

        module = cli()
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(module.ModelChoiceRefused) as refused:
                module.run_natural_request(
                    "corrige ce bug", workspace=directory, runtime_root=directory,
                    router_engine=Router(), methodology_override="bug-fix",
                    require_explicit_models=True,
                )
        self.assertIn("Rien n'a été lancé", refused.exception.detail)

    def test_an_architecture_routed_to_arena_keeps_the_displayed_plan(self):
        plan = task_plan_from_dict(multi_agent_tests.routing_plan("arena", topology="arena"))
        # Deux alternatives et un garant indépendant : trois modèles.
        roles = plan_roles(["claude-default", "grok-default", "codex-default"], shipped(),
                           task_type="architecture", methodology="architect")

        class Router:
            def plan(self, request, workspace, **_options):
                return plan

            def apply_frozen_authority(self, raw, **options):
                return raw

        module = cli()
        captured = []
        module._execute_compiled_plan = lambda request, decision, applied, *a, **k: (
            captured.append(applied))
        with tempfile.TemporaryDirectory() as directory:
            module.run_natural_request(
                "conçois", workspace=directory, runtime_root=directory,
                router_engine=Router(), methodology_override="architect", role_plan=roles,
            )
        applied = captured[0]
        # Pas de juge ajouté en douce : la forme affichée (sans juge) s'applique.
        self.assertEqual(applied.topology, "solo")
        self.assertNotIn("arena", applied.playbooks)
        self.assertIsNone(applied.team.judge)
        self.assertEqual(applied.role_assignment["producers"], list(roles.producers))


class FrozenSecretsTests(unittest.TestCase):
    def test_secrets_are_not_duplicated_and_templates_are_kept(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source"
            (source / ".ssh").mkdir(parents=True)
            (source / ".ssh" / "config").write_text("host", encoding="utf-8")
            for name in (".env", ".env.local", ".env.example", "id_rsa",
                         "server.pem", "app.py"):
                (source / name).write_text("x", encoding="utf-8")
            record = freeze_sources(source, Path(directory) / "runtime", freeze_id="s1")
            frozen = Path(record["path"])
            present = sorted(item.name for item in frozen.iterdir())
            live_digest = source_fingerprint(source)["digest"]
        self.assertEqual(present, [".env.example", "app.py"])
        self.assertEqual(sorted(record["excluded_secrets"]),
                         [".env", ".env.local", ".ssh", "id_rsa", "server.pem"])
        # Le secret présent en vrai ne fait pas croire à un workspace modifié.
        self.assertEqual(live_digest, record["fingerprint"])

    def test_a_failed_run_creation_removes_the_freeze(self):
        helper = multi_agent_tests.MultiAgentIntelligenceTests()
        temporary, _, runtime, store, coordinator, compiled, _ = helper._run(
            "arena", "arena with three alternatives", topology="arena", fanout=3,
            backend=MultiAgentBackend(),
        )

        def broken(*args, **kwargs):
            raise RuntimeError("database unavailable")

        with temporary, store:
            store.create_program_run = broken
            with self.assertRaises(RuntimeError):
                coordinator.start(compiled.program_spec)
            leftovers = list((runtime / "frozen-sources").iterdir())
        self.assertEqual(leftovers, [])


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
