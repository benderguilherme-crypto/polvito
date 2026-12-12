"""Contrat unique de résolution du pool autorisé, de bout en bout.

Une seule étape décide des profils autorisés d'un run : --models, puis
--providers, puis le menu des modèles si un humain peut répondre ; sinon
refus. Après elle, les gardes ne savent que « pool résolu ou non » et « un
humain peut-il encore autoriser ». Les commandes réelles sont jouées jusqu'à
la frontière d'exécution : routeur à règles réel, vérifications simulées,
aucun planificateur ni runner. Aucun modèle n'est appelé.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import ast
import io
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import model_selection
import planner
import potato
import tests.test_methodology as methodology_tests
from model_selection import ProbeResult
from routing import IntelligenceRouter
from test_arena_write_intent import profile

ROOT = Path(__file__).resolve().parent.parent
ARENA_FEATURE = "Implémente cette fonctionnalité d'export CSV"
NATURAL_ARENA_FEATURE = ("Compare deux approches pour implémenter l'export CSV "
                         "et implémente la meilleure")
NATURAL_SOLO_FEATURE = "Implémente cette fonctionnalité d'export CSV"
ARCHITECTURE = "Compare deux architectures pour le cache"
SWARM = "Audit la sécurité et la performance de l'ensemble du projet"
# Deux profils Claude : un fournisseur peut en apporter plusieurs, distincts.
LABELS = {"alpha": ("anthropic", "Claude"), "delta": ("anthropic", "Claude"),
          "beta": ("xai", "Grok"), "gamma": ("openai", "OpenAI")}
EVERYONE = ("alpha", "beta", "delta", "gamma")


def profiles(*, extra=None):
    result = {}
    for name, (family, label) in LABELS.items():
        item = profile(name, family)
        item["options"]["provider_label"] = label
        result[name] = item
    result.update(extra or {})
    return result


class Contract(unittest.TestCase):
    """Commandes réelles jusqu'à l'exécution, rien d'autre de simulé que les appels."""

    interactive = True

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo, _ = methodology_tests.source_repo(Path(temp.name))
        self.runtime = Path(temp.name) / "runtime"
        self.probed, self.executed, self.routers = [], [], []
        stack = ExitStack()
        self.addCleanup(stack.close)
        previous = potato._PROFILE_OVERRIDE
        potato._PROFILE_OVERRIDE = self.inventory()
        self.addCleanup(setattr, potato, "_PROFILE_OVERRIDE", previous)
        forbidden = AssertionError("aucun runner ni planificateur dans ce test")
        stack.enter_context(mock.patch.object(model_selection, "probe_profile",
                                              side_effect=self.fake_probe))
        stack.enter_context(mock.patch.object(potato, "_natural_router",
                                              side_effect=self.rule_router))
        stack.enter_context(mock.patch.object(potato, "_admitted_runner",
                                              side_effect=forbidden))
        stack.enter_context(mock.patch.object(planner, "RunnerPlanner", side_effect=forbidden))
        stack.enter_context(mock.patch.object(potato, "_execute_compiled_plan",
                                              side_effect=self.capture))
        stack.enter_context(mock.patch.object(potato, "_interactive_terminal",
                                              side_effect=lambda: self.interactive))
        self.stdin = stack.enter_context(mock.patch.object(sys, "stdin", io.StringIO("")))
        self.output = self.errors = ""

    def inventory(self):
        return profiles()

    def fake_probe(self, item, **options):
        self.probed.append(item["id"])
        return ProbeResult(item["id"], item["adapter"], item["model"], (item["model"],),
                           True, "réponse simulée")

    def rule_router(self, workspace, runtime_root, planner=True):
        # Profils visibles à cet instant : ceux du pool une fois résolu.
        self.routers.append((tuple(sorted(potato._active_profiles())), planner))
        return IntelligenceRouter(potato._active_profiles())

    def capture(self, request, decision, plan, *args, **kwargs):
        if potato._PREFLIGHT is not None:
            # Comme la vraie exécution : un pré-vol s'arrête au programme compilé.
            potato._PREFLIGHT.update({"model_tasks": 0, "conditional": 0, "holds": 0,
                                      "droppable_repair": 0, "run_limit": 99,
                                      "work_limit": 99, "planned": 0})
            raise potato._PreflightDone()
        self.executed.append({"plan": plan, "selection": potato._MODEL_SELECTION,
                              "method": decision.selected_methodology})
        return {"status": "captured"}

    def type(self, *answers):
        self.stdin.seek(0)
        self.stdin.truncate()
        self.stdin.write("".join(f"{item}\n" for item in answers))
        self.stdin.seek(0)

    def run_command(self, command, request, *flags):
        with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
            try:
                potato.run_named_methodology_command(
                    command, [request, "--workspace", str(self.repo),
                              "--runtime-root", str(self.runtime), *flags])
            finally:
                self.output, self.errors = output.getvalue(), errors.getvalue()
        return self.output

    def run_natural(self, request, *flags):
        argv = ["potato", request, "--workspace", str(self.repo),
                "--runtime-root", str(self.runtime), *flags]
        with mock.patch.object(sys, "argv", argv), \
                redirect_stdout(io.StringIO()) as output, \
                redirect_stderr(io.StringIO()) as errors:
            try:
                potato.main()
            finally:
                self.output, self.errors = output.getvalue(), errors.getvalue()
        return self.output

    def assert_menu_then_pool(self, source="models_interactive"):
        self.assertIn("Quels profils autorises-tu Polvito à utiliser pour ce run ?", self.output)
        self.assertIn(f"(origine : {source})", self.output)

    def assert_executed_in_pool(self, topology, allowed=EVERYONE):
        [run] = self.executed
        self.assertEqual(run["plan"].topology, topology)
        self.assertTrue(run["selection"])
        self.assertTrue(set(run["selection"]) <= set(allowed))
        used = {*run["plan"].team.candidates, run["plan"].team.writer,
                run["plan"].team.judge, run["plan"].team.reviewer} - {None}
        self.assertTrue(used <= set(run["selection"]))
        self.assertEqual(sorted(self.probed), sorted(run["selection"]))
        return run

    def assert_refused_before_any_call(self):
        self.assertEqual(self.executed, [])
        self.assertEqual(self.probed, [])


class ExplicitArenaTests(Contract):
    def test_01_arena_architecture_interactive_menu_then_plan(self):
        self.type("1,2,3")
        self.run_command("arena", ARCHITECTURE)
        self.assert_menu_then_pool()
        run = self.assert_executed_in_pool("arena")
        self.assertNotIn(run["plan"].team.judge, run["plan"].team.candidates)

    def test_02_arena_feature_interactive_same_behaviour(self):
        self.type("1,2,3")
        self.run_command("arena", ARENA_FEATURE)
        self.assert_menu_then_pool()
        run = self.assert_executed_in_pool("arena")
        self.assertEqual(run["method"], "feature")
        self.assertTrue(run["plan"].needs_write)
        self.assertIsNotNone(run["plan"].team.writer)
        self.assertIsNotNone(run["plan"].role_assignment)


class NonInteractiveTests(Contract):
    interactive = False

    def test_03_arena_non_interactive_is_refused(self):
        for request in (ARCHITECTURE, ARENA_FEATURE):
            with self.subTest(request=request):
                with self.assertRaises((potato.ModelChoiceRefused, SystemExit)):
                    self.run_command("arena", request)
                self.assertNotIn("Quels profils", self.output)
                self.assert_refused_before_any_call()

    def test_06_natural_feature_routed_to_arena_is_refused(self):
        with self.assertRaises(potato.ModelChoiceRefused) as refused:
            self.run_natural(NATURAL_ARENA_FEATURE)
        self.assertEqual(refused.exception.code, "explicit_models_required")
        self.assert_refused_before_any_call()

    def test_dry_run_non_interactive_multi_model_is_refused(self):
        with self.assertRaises(potato.ModelChoiceRefused):
            self.run_natural(NATURAL_ARENA_FEATURE, "--dry-run")
        self.assert_refused_before_any_call()


class NaturalRequestTests(Contract):
    def test_04_natural_arena_comparison_asks_for_providers(self):
        self.type("1,3,4")
        self.run_command("architecture", ARCHITECTURE)
        self.assert_menu_then_pool()
        self.assertEqual(len(self.executed), 1)
        self.assertTrue(set(self.executed[0]["selection"]) <= {"alpha", "delta", "gamma"})

    def test_05_natural_feature_routed_to_arena_asks_before_the_guard(self):
        self.type("1,2,3")
        self.run_natural(NATURAL_ARENA_FEATURE)
        self.assert_menu_then_pool()
        run = self.assert_executed_in_pool("arena")
        self.assertEqual(run["method"], "feature")
        self.assertIsNotNone(run["plan"].team.writer)
        # Le plan exécuté a été refait dans le pool résolu, pas avec tous les profils.
        self.assertEqual(self.routers[-1][0], tuple(sorted(run["selection"])))

    def test_natural_and_explicit_arena_resolve_at_the_same_point(self):
        self.type("1,2,3")
        self.run_command("arena", ARENA_FEATURE)
        explicit = self.output.split("Quels profils")[0]
        self.executed.clear()
        self.probed.clear()
        self.type("1,2,3")
        self.run_natural(NATURAL_ARENA_FEATURE)
        natural = self.output.split("Quels profils")[0]
        # Avant le menu : aucune vérification, aucun plan des rôles, aucun refus.
        for before in (explicit, natural):
            self.assertNotIn("PLAN DES RÔLES", before)
            self.assertNotIn("ARRÊT", before)


class ExplicitFlagTests(Contract):
    def test_one_selected_writer_executes_a_solo_feature(self):
        self.run_command("feature", ARENA_FEATURE, "--models", "alpha")
        self.assert_executed_in_pool("solo", allowed=("alpha",))
        self.assertEqual(self.executed[0]["selection"], ("alpha",))

    def test_07_models_is_unchanged_and_never_asks(self):
        self.run_command("arena", ARENA_FEATURE, "--models", "gamma,alpha,beta")
        self.assertNotIn("Quels profils", self.output)
        self.assertIn("(origine : models_explicit)", self.output)
        self.assert_executed_in_pool("arena", allowed=("gamma", "alpha", "beta"))
        self.assertEqual(self.stdin.tell(), 0)

    def test_08_providers_expands_and_never_asks(self):
        self.run_command("arena", ARENA_FEATURE, "--providers", "claude,openai")
        self.assertNotIn("Quels profils", self.output)
        self.assertIn("(origine : providers_explicit)", self.output)
        self.assert_executed_in_pool("arena", allowed=("alpha", "delta", "gamma"))

    def test_09_models_and_providers_together_are_a_usage_error(self):
        with self.assertRaises(SystemExit) as stop:
            self.run_command("arena", ARENA_FEATURE, "--models", "alpha,beta",
                             "--providers", "claude,openai")
        self.assertEqual(stop.exception.code, 2)
        self.assertIn("not allowed with argument", self.errors)
        self.assert_refused_before_any_call()

    def test_models_on_a_single_model_command_keeps_the_writer_arena(self):
        # Historique : --models fait d'une écriture une arène d'écriture.
        self.run_command("feature", ARENA_FEATURE, "--models", "alpha,beta,gamma")
        self.assert_executed_in_pool("arena")


class SingleModelTests(Contract):
    def test_10_feature_command_stays_single_model(self):
        self.run_command("feature", ARENA_FEATURE)
        self.assertNotIn("Quels profils", self.output)
        [run] = self.executed
        self.assertEqual(run["plan"].topology, "solo")
        self.assertIsNone(run["selection"])
        self.assertEqual(self.probed, [])

    def test_11_bug_fix_command_stays_single_model(self):
        self.run_command("bug-fix", "le parsing des dates échoue")
        self.assertNotIn("Quels profils", self.output)
        [run] = self.executed
        self.assertEqual(run["plan"].topology, "solo")
        self.assertIsNone(run["selection"])

    def test_natural_solo_feature_stays_single_model(self):
        self.run_natural(NATURAL_SOLO_FEATURE)
        self.assertNotIn("Quels profils", self.output)
        self.assertEqual(self.executed[0]["plan"].topology, "solo")


class TopologyTests(Contract):
    def test_12b_a_command_and_its_natural_request_choose_the_same_method(self):
        # Réel (2 nov.) : `bug-fix X` jugeait la simplicité sur X sans « corrige ce bug : »
        # (non simple : arène), la demande naturelle équivalente sur la phrase entière
        # (simple : un rédacteur et un contrôleur).
        bug = "f renvoie None quand x vaut 0."
        self.run_command("bug-fix", bug, "--models", "alpha,beta,gamma")
        self.run_natural("Corrige le bug : " + bug, "--models", "alpha,beta,gamma")
        command, natural = self.executed
        self.assertEqual(command["plan"].topology, natural["plan"].topology)
        self.assertEqual(len(command["plan"].team.candidates), 1)
        self.assertEqual(len(natural["plan"].team.candidates), 1)

    def test_12_arena_with_three_individual_models(self):
        self.type("1,2,3")
        self.run_command("arena", ARCHITECTURE)
        self.assert_executed_in_pool("arena", allowed=("alpha", "beta", "delta"))

    def test_13_swarm_uses_the_same_resolution(self):
        self.type("1,2,3")
        self.run_natural(SWARM)
        self.assert_menu_then_pool()
        self.assertEqual(len(self.executed), 1)
        self.assertTrue(set(self.executed[0]["selection"]) <= set(EVERYONE))

    def test_14_other_multi_agent_methods_use_the_same_resolution(self):
        for command in ("architecture", "review"):
            with self.subTest(command=command):
                self.executed.clear()
                self.probed.clear()
                self.type("1,2,3")
                self.run_command(command, ARCHITECTURE)
                self.assert_menu_then_pool()
                self.assertEqual(len(self.executed), 1)


class ErrorPathTests(Contract):
    def inventory(self):
        mute = profile("mute", "nobody")
        mute["capabilities"] = {"read_workspace": "untested"}
        return profiles(extra={"mute": mute})

    def refused(self, *answers, command="arena", request=ARENA_FEATURE):
        self.type(*answers)
        with self.assertRaises(SystemExit):
            self.run_command(command, request)
        self.assert_refused_before_any_call()

    def test_15_cancel_is_fail_closed(self):
        self.refused()
        self.assertIn("aucune sélection saisie", self.errors)

    def test_16_three_invalid_choices_are_fail_closed(self):
        self.refused("9", "x", "0")
        self.assertIn("trop de sélections invalides", self.errors)

    def test_17_single_model_is_accepted_but_comparison_is_refused(self):
        self.refused("2")
        self.assertIn("au moins 2 profils compatibles", self.errors)

    def test_18_unqualified_profile_is_visible_but_never_assigned(self):
        self.type("1,2,3")
        self.run_command("arena", ARCHITECTURE)
        self.assertIn("mute", self.output.split("Pool autorisé")[0])
        self.assertNotIn("mute", self.executed[0]["selection"])
        self.executed.clear()
        self.probed.clear()
        with self.assertRaises(SystemExit):
            self.run_command("arena", ARENA_FEATURE, "--models", "alpha,mute")
        self.assertIn("après exclusion de mute", self.errors)
        self.assert_refused_before_any_call()

    def test_19_pool_without_independent_roles_is_refused(self):
        with mock.patch.object(model_selection, "plan_roles",
                               side_effect=model_selection.SelectionError("indépendance")):
            self.refused("1,2")
        self.assertIn("ARRÊT avant tout appel de modèle", self.errors)

    def test_20_insufficient_budget_is_refused(self):
        with mock.patch.object(model_selection, "run_invocation_limit", return_value=1):
            self.refused("1,2,3")
        self.assertIn("ARRÊT avant tout appel de modèle", self.errors)


class DryRunTests(Contract):
    def test_21_interactive_dry_run_resolves_without_any_call(self):
        self.type("1,2,3")
        self.run_natural(NATURAL_ARENA_FEATURE, "--dry-run")
        self.assert_menu_then_pool()
        self.assertIn("connexions non vérifiées", self.output)
        self.assertIn("PLAN DES RÔLES", self.output)
        self.assertIn("aucun parcours lancé", self.output)
        self.assertEqual((self.probed, self.executed), ([], []))
        self.assertTrue(all(planner_flag is False for _, planner_flag in self.routers))

    def test_22_providers_dry_run_makes_no_call(self):
        self.run_command("arena", ARCHITECTURE, "--providers", "claude,openai", "--dry-run")
        self.assertIn("(origine : providers_explicit)", self.output)
        self.assertIn("connexions non vérifiées", self.output)
        self.assertEqual((self.probed, self.executed), ([], []))

    def test_23_models_dry_run_makes_no_call(self):
        self.run_command("arena", ARENA_FEATURE, "--models", "alpha,beta,gamma", "--dry-run")
        self.assertIn("(origine : models_explicit)", self.output)
        self.assertIn("connexions non vérifiées", self.output)
        self.assertEqual((self.probed, self.executed), ([], []))

    def test_single_model_dry_run_says_so_without_any_call(self):
        self.run_command("feature", ARENA_FEATURE, "--dry-run")
        self.assertIn("parcours à un seul modèle", self.output)
        self.assertEqual((self.probed, self.executed), ([], []))


class ReplanInsidePoolTests(Contract):
    def test_router_and_planner_are_rebuilt_inside_a_partial_pool(self):
        self.type("1,3,4")  # Claude + OpenAI : Grok n'est pas autorisé.
        self.run_natural(NATURAL_ARENA_FEATURE)
        run = self.assert_executed_in_pool("arena", allowed=("alpha", "delta", "gamma"))
        first, second = self.routers
        self.assertEqual(first[0], EVERYONE)
        # Le plan exécuté vient d'un routeur (planificateur compris) qui ne voit
        # que le pool : aucun profil hors pool ne peut planifier ni travailler.
        self.assertEqual(second, (tuple(sorted(run["selection"])), True))
        self.assertNotIn("beta", run["selection"])

    def test_dry_run_never_builds_a_planner(self):
        self.type("1,3,4")
        self.run_natural(NATURAL_ARENA_FEATURE, "--dry-run")
        self.assertEqual([flag for _, flag in self.routers], [False, False])


class MissionStageTests(Contract):
    """Une étape de mission que le routeur rend multi-modèles, sans choix enregistré."""

    def stage(self):
        from types import SimpleNamespace

        return SimpleNamespace(objective=NATURAL_ARENA_FEATURE, specialist_units=(),
                               methodology=None, write_intent=True, task_type="feature")

    def run_stage(self, *, interactive):
        runner = potato._mission_stage_runner(str(self.runtime), str(self.repo), None,
                                              interactive=interactive)
        with mock.patch.object(potato, "_stage_report", return_value=({}, (), 0, ())), \
                redirect_stdout(io.StringIO()) as output, \
                redirect_stderr(io.StringIO()) as errors:
            result = runner(None, self.stage(), {})
        self.output, self.errors = output.getvalue(), errors.getvalue()
        return result

    def test_interactive_mission_stage_asks_when_the_router_needs_a_pool(self):
        self.type("1,2,3")
        self.run_stage(interactive=True)
        self.assert_menu_then_pool()
        self.assert_executed_in_pool("arena")

    def test_non_interactive_mission_stage_is_refused(self):
        result = self.run_stage(interactive=False)
        self.assertIn("sans choix explicite", " ".join(result.errors))
        self.assert_refused_before_any_call()

    def test_cancelled_menu_refuses_only_this_stage(self):
        result = self.run_stage(interactive=True)
        self.assertIn("pool non autorisé pour cette étape", " ".join(result.errors))
        self.assert_refused_before_any_call()


class MissionResumeTests(Contract):
    def test_a_stage_authorized_at_the_menu_resumes_only_with_its_recorded_pool(self):
        from types import SimpleNamespace

        import program
        import store as store_module

        record = SimpleNamespace(state=SimpleNamespace(value="running"),
                                 spec={"model_selection": ["alpha", "gamma", "beta"]})
        resumed = []

        class Store:
            def __init__(self, *args):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def get_run(self, run_id):
                return record

        class Coordinator:
            def __init__(self, *args, **kwargs):
                pass

            def resume(self, run_id):
                resumed.append(potato._MODEL_SELECTION)

        stage = SimpleNamespace(specialist_units=(), methodology="feature",
                                write_intent=True)
        resumer = potato._mission_stage_resumer(self.runtime, workspace=str(self.repo))
        with mock.patch.object(store_module, "SQLiteStore", Store), \
                mock.patch.object(program, "ProgramCoordinator", Coordinator), \
                mock.patch.object(program, "resumable_work", return_value=("work",)), \
                mock.patch.object(potato, "_admitted_runner", return_value=None), \
                mock.patch.object(potato, "_stage_report", return_value=({}, (), 0, ())), \
                mock.patch.object(potato, "_stage_findings", return_value=()), \
                redirect_stdout(io.StringIO()):
            resumer(None, stage, "run-1")
        self.assertEqual(resumed, [("alpha", "gamma", "beta")])
        self.assertEqual(sorted(self.probed), ["alpha", "beta", "gamma"])


class RegressionContractTests(unittest.TestCase):
    """24. Après résolution, aucune couche ne relit les options de pool."""

    RESOLUTION_STEP = {
        # Étape de résolution, et entrées qui lui transmettent les options.
        "_prepare_models", "_resolve_pool", "_select_verify_and_plan",
        "_select_verify_multi_step", "_guard_program_spec", "_run_with_pool",
        "run_named_methodology_command", "run_runtime_command", "run_phase1_command",
        "run_benchmark_command", "run_mission_command", "main",
        # Swarm d'écriture choisi par SuperMode : transmet les options au résolveur
        # de `potato swarm-write` (`parallel_write_command.prepare`), comme la commande.
        "_run_parallel_write_naturally",
        # Corps de `main`, exécuté dans la portée du runtime de la commande.
        "_dispatch",
    }
    # Lister les fournisseurs (`potato profiles --providers`) et déclarer les options.
    NOT_A_RUN = {"run_profiles_command", "_add_pool_arguments"}
    DOWNSTREAM = {"run_natural_request", "_execute_compiled_plan", "_apply_role_plan",
                  "_deferred_pool", "_dry_run_route"}

    def functions(self):
        tree = ast.parse((ROOT / "potato.py").read_text(encoding="utf-8"))
        found = {}
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                names = {item.id for item in ast.walk(node) if isinstance(item, ast.Name)}
                names |= {item.arg for item in ast.walk(node) if isinstance(item, ast.arg)}
                attributes = {item.attr for item in ast.walk(node)
                              if isinstance(item, ast.Attribute)}
                found[node.name] = (names, attributes)
        return found

    def test_only_the_resolution_step_reads_pool_options(self):
        readers = {name for name, (names, attributes) in self.functions().items()
                   if "models_argument" in names or "models" in attributes
                   or "providers" in attributes}
        self.assertEqual(readers - self.RESOLUTION_STEP - self.NOT_A_RUN, set())

    def test_downstream_layers_never_see_the_options(self):
        functions = self.functions()
        for name in self.DOWNSTREAM:
            names, attributes = functions[name]
            with self.subTest(function=name):
                self.assertNotIn("models_argument", names)
                self.assertNotIn("models", attributes)
                self.assertNotIn("providers", attributes)

    def test_every_multi_model_refusal_first_offers_the_resolver(self):
        source = (ROOT / "potato.py").read_text(encoding="utf-8")
        start = source.index("def run_natural_request(")
        body = source[start:source.index("\nMODERN_METHOD_COMMANDS", start)]
        refusals = body.count('"explicit_models_required",\n')
        offers = body.count("if pool_resolver is not None:\n")
        self.assertGreaterEqual(offers, refusals - 1)  # le refus du résolveur absent
        self.assertGreaterEqual(offers, 2)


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
