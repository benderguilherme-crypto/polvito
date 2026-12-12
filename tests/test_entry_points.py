"""Tentatives de contournement du choix explicite, entrée par entrée.

Chaque entrée capable de faire travailler plusieurs modèles doit, sans choix,
refuser avant tout appel ; avec un choix, appliquer une répartition affichée.
Aucun modèle n'est appelé.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import contextlib
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import runner
from model_selection import ProbeResult, plan_roles
from task_selection import capable_profiles, plan_task_profiles
from model_selection import SelectionError
import tests.test_methodology as methodology_tests

ROOT = Path(__file__).resolve().parent.parent
SHIPPED = {key: dict(value) for key, value in runner.CONFIG["profiles"].items()}
# Profils livrés capables de tenir un rôle : un profil présent mais pas encore
# qualifié reste hors des choix que ces tests font tenir.
QUALIFIED = {key: value for key, value in SHIPPED.items()
             if all(value["capabilities"].get(name) == "validated"
                    for name in ("read_workspace", "structured_output"))}


def cli():
    spec = importlib.util.spec_from_file_location("potato_cli_entries", ROOT / "potato.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def ok_probe(profile, **options):
    return ProbeResult(profile["id"], profile["adapter"], profile["model"],
                       (profile["model"],), True, "réponse reçue")


def run_cli(*arguments, cwd=ROOT):
    return subprocess.run(
        [sys.executable, str(ROOT / "potato.py"), *arguments],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120, cwd=cwd,
    )


def source_repo(directory):
    return methodology_tests.source_repo(Path(directory))


READ = {"kind": "agent_readonly", "required": True}


def task(identifier, kind="agent_readonly", depends_on=(), role=None, **extra):
    item = {"id": identifier, "kind": kind, "objective": "o", "depends_on": list(depends_on),
            "required": True, **extra}
    if role:
        item["multi_agent"] = {"role": role}
    return item


class DeveloperCommandTests(unittest.TestCase):
    """playbook run, program-v2c, benchmark, legacy : plus de voie détournée."""

    def test_playbook_run_of_a_multi_model_method_requires_a_choice(self):
        with tempfile.TemporaryDirectory() as directory:
            source, base = source_repo(directory)
            for method in ("how", "why", "interrogate", "architect", "arena", "prototype"):
                with self.subTest(method=method):
                    completed = run_cli(
                        "playbook", "run", method, "--request", "analyse ce module",
                        "--repository-path", str(source), "--base-commit", base,
                        "--runtime-root", str(Path(directory) / "runtime"),
                    )
                    self.assertEqual(completed.returncode, 3, completed.stderr[-400:])
                    self.assertIn("--models", completed.stderr)

    def test_program_v2c_with_several_model_tasks_requires_a_choice(self):
        with tempfile.TemporaryDirectory() as directory:
            spec = {"workflow": "program.v2c", "request": "x",
                    "tasks": [task("a"), task("b", depends_on=["a"])]}
            path = Path(directory) / "spec.json"
            path.write_text(json.dumps(spec))
            completed = run_cli("program-v2c", str(path), "--runtime-root",
                                str(Path(directory) / "runtime"))
        self.assertEqual(completed.returncode, 3, completed.stderr[-400:])
        self.assertIn("--models", completed.stderr)

    def test_benchmark_potato_system_requires_a_choice(self):
        with tempfile.TemporaryDirectory() as directory:
            completed = run_cli("benchmark", "run", "any-case", "--system", "potato",
                                "--runtime-root", directory)
        self.assertEqual(completed.returncode, 2, completed.stderr[-400:])
        self.assertIn("choix des modèles refusé", completed.stderr)


class ProgramGuardTests(unittest.TestCase):
    """Le garde universel des programmes lancés depuis la ligne de commande."""

    def _guard(self, module, spec, **options):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            result = module._guard_program_spec(spec, source="test", **options)
        return result, output.getvalue()

    def test_every_model_task_gets_a_chosen_capable_independent_profile(self):
        module = cli()
        spec = {"tasks": [
            task("need"), task("candidate", kind="writer", depends_on=["need"]),
            task("review", kind="review", depends_on=["candidate"]),
            {"id": "verify", "kind": "verify", "depends_on": ["candidate"], "required": True},
        ]}
        with tempfile.TemporaryDirectory() as runtime:
            (guarded, selection), output = self._guard(
                module, spec, models_argument="claude-default,codex-default,grok-default",
                runtime_root=runtime, probe=ok_probe,
            )
        profiles = {item["id"]: item.get("profile") for item in guarded["tasks"]}
        from parallel_write import writer_profiles

        # Un rédacteur qualifié (codex ou grok depuis le 17 oct.), jamais claude-default.
        self.assertIn(profiles["candidate"], writer_profiles(list(selection), SHIPPED))
        self.assertNotEqual(profiles["review"], profiles["candidate"])
        self.assertEqual(set(filter(None, profiles.values())), set(selection))
        self.assertIsNone(profiles["verify"])                      # commande, pas un modèle
        self.assertEqual(guarded["model_selection"], selection)
        self.assertIn("PLAN DES RÔLES (test, par tâche)", output)

    def _budgeted(self, runtime, invocations):
        Path(runtime, "governor.json").write_text(json.dumps(
            {"run": {"invocations": invocations, "concurrency": 4, "retries": 0},
             "adhoc": {"invocations": 0}, "planning": {"invocations": 0}}))

    def test_an_unfunded_repair_continuation_is_dropped_never_a_launch_refusal(self):
        # Interrogate (C1, budget 4) : la branche de réparation se retire au démarrage
        # (program.py) ; le garde ne refusait pas moins que le programme ne sait faire.
        module = cli()
        spec = {"tasks": [task("a"), task("b"), task("join", depends_on=["a", "b"]),
                          task("final", kind="review", depends_on=["join"]),
                          task("repair", depends_on=["final"]),
                          task("final-repair", kind="review", depends_on=["repair"])],
                "multi_agent_topology": {"repair_continuation": {
                    "repair": "repair", "final_review": "final-repair"}}}
        with tempfile.TemporaryDirectory() as runtime:
            self._budgeted(runtime, 4)
            envelope = module.program_envelope(spec, runtime)
            self.assertEqual((envelope["model_tasks"], envelope["droppable_repair"]), (6, 2))
            _, output = self._guard(module, spec, runtime_root=runtime, probe=ok_probe,
                                    models_argument="claude-default,codex-default,grok-default")
            self.assertIn("ne sera pas financée", output)
            self._budgeted(runtime, 3)
            with self.assertRaises(module.ModelChoiceRefused) as refused:
                self._guard(module, spec, runtime_root=runtime, probe=ok_probe,
                            models_argument="claude-default,codex-default,grok-default")
            self.assertIn("insufficient_budget", str(refused.exception.code))

    def test_no_choice_is_a_named_refusal(self):
        module = cli()
        with self.assertRaises(module.ModelChoiceRefused):
            module._guard_program_spec({"tasks": [task("a"), task("b")]}, source="test")

    def test_a_pin_outside_the_choice_is_refused(self):
        module = cli()
        spec = {"tasks": [task("a", profile="grok-default"), task("b")]}
        with self.assertRaises(module.ModelChoiceRefused):
            self._guard(module, spec, models_argument="claude-default,codex-default",
                        probe=ok_probe)

    def test_an_internal_arena_without_roles_is_refused(self):
        module = cli()
        spec = {"tasks": [task("a", kind="arena")]}
        with self.assertRaises(module.ModelChoiceRefused) as refused:
            self._guard(module, spec, models_argument="claude-default,codex-default",
                        probe=ok_probe)
        self.assertIn("sans plan des rôles", refused.exception.detail)

    def test_the_budget_counts_every_model_task(self):
        module = cli()
        spec = {"tasks": [task(str(index)) for index in range(3)]}
        with tempfile.TemporaryDirectory() as runtime:
            Path(runtime, "governor.json").write_text(json.dumps({
                "run": {"invocations": 2, "concurrency": 1, "retries": 0},
                "adhoc": {"invocations": 1}, "planning": {"invocations": 1}}))
            with self.assertRaises(module.ModelChoiceRefused) as refused:
                self._guard(module, spec, models_argument="claude-default,codex-default",
                            runtime_root=runtime, probe=ok_probe)
        self.assertIn("Aucun profil n'est retiré", refused.exception.detail)

    def test_a_single_capable_profile_is_single_model_de_facto(self):
        module = cli()
        writers = {"tasks": [task("w1", kind="writer"), task("w2", kind="writer")]}
        # Inventaire figé où un seul profil peut écrire (indépendant de router.json).
        from parallel_write import writer_profiles

        others = set(writer_profiles(list(SHIPPED), SHIPPED)) - {"codex-default"}
        single = {key: value for key, value in SHIPPED.items() if key not in others}
        self.assertEqual(capable_profiles(writers["tasks"], single), {"codex-default"})
        previous, module._PROFILE_OVERRIDE = module._PROFILE_OVERRIDE, single
        try:
            guarded, selection = module._guard_program_spec(writers, source="test")
        finally:
            module._PROFILE_OVERRIDE = previous
        self.assertIsNone(selection)

    def test_an_explicit_role_plan_is_checked_not_rewritten(self):
        module = cli()
        roles = {"producers": ["codex-default", "grok-default"], "judge": None,
                 "synthesizer": "grok-default", "verifier": "claude-default"}
        spec = {"tasks": [
            task("a", profile="codex-default", routing_plan={"role_assignment": roles}),
            task("b", profile="grok-default", routing_plan={"role_assignment": roles}),
        ]}
        with module._selected_profiles(["claude-default", "codex-default", "grok-default"]):
            guarded, _ = module._guard_program_spec(spec, source="test")
        self.assertEqual([item["profile"] for item in guarded["tasks"]],
                         ["codex-default", "grok-default"])

    def test_the_author_never_reviews_its_own_work_even_when_best_qualified(self):
        def profile(write, review_quality):
            return {"capabilities": {
                "read_workspace": "validated", "structured_output": "validated",
                "review": "validated",
                **{name: ("validated" if write else "rejected")
                   for name in ("write_isolated_workspace", "execute_commands", "write_code")}},
                "options": {"qualifications": {"general": review_quality}}}

        profiles = {"author": profile(True, 1.0), "other": profile(False, 0.1)}
        # Deux modèles distincts : l'indépendance se juge par modèle.
        profiles["author"]["model"], profiles["other"]["model"] = "model-author", "model-other"
        tasks = [task("w", kind="writer"), task("r", kind="review", depends_on=["w"]),
                 task("x")]
        assignment, _ = plan_task_profiles(tasks, ["author", "other"], profiles,
                                           task_type="general")
        self.assertEqual(assignment["w"], "author")
        self.assertEqual(assignment["r"], "other")

    def test_an_allowed_profile_without_a_task_stays_idle(self):
        # Que des tâches d'écriture : claude et grok sont autorisés, mais seul
        # un profil capable d'écrire reçoit le travail ; les autres restent
        # sans tâche au lieu de faire échouer la répartition.
        tasks = [task(f"w{index}", kind="writer") for index in range(3)]
        assignment, _ = plan_task_profiles(
            tasks, ["claude-default", "codex-default", "grok-default"], SHIPPED,
            task_type="general")
        from parallel_write import writer_profiles

        writers = set(writer_profiles(["claude-default", "codex-default", "grok-default"],
                                      SHIPPED))
        self.assertNotIn("claude-default", writers)
        self.assertTrue(set(assignment.values()) <= writers)


class MultiStepMethodTests(unittest.TestCase):
    """Playbooks à plusieurs étapes : choix exigé avant le planificateur."""

    def test_a_multi_step_request_requires_a_choice_before_any_call(self):
        module = cli()
        output, errors = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as runtime, \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            with self.assertRaises(SystemExit) as stop:
                module._prepare_models("mesure la performance", "prototype", None,
                                       str(ROOT), runtime, interactive=False)
        self.assertEqual(stop.exception.code, 2)

    def test_a_multi_step_request_shows_its_task_plan(self):
        module = cli()
        with tempfile.TemporaryDirectory() as runtime, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            choice = module._prepare_models(
                "mesure la performance", "prototype", "claude-default,codex-default,grok-default",
                str(ROOT), runtime, interactive=False, probe=ok_probe)
        self.assertEqual(set(choice.selection),
                         {"claude-default", "codex-default", "grok-default"})
        self.assertIn("PLAN DES RÔLES (prototype, par tâche)", output.getvalue())

    def test_a_multi_step_mission_stage_requires_the_choice(self):
        module = cli()

        class Stage:
            methodology, specialist_units, task_type = "perf-issue", (), "investigation"

        self.assertTrue(module._stage_uses_several_models(Stage(), (), None))
        guard = module._mission_guard(str(ROOT), "/tmp/runtime", None)
        roles, refusal = guard(None, Stage(), ())
        self.assertIn("--models", refusal)


class FigureItOutTests(unittest.TestCase):
    """Spécialistes de figure-it-out : producteurs choisis et synthèse désignée."""

    def test_specialists_and_synthesis_follow_the_plan(self):
        from routing import SwarmUnit, TaskPlan, TeamPlan

        module = cli()
        roles = plan_roles(["claude-default", "codex-default", "grok-default"], SHIPPED,
                           task_type="investigation", methodology="figure-it-out",
                           max_producers=3)
        units = tuple(SwarmUnit(f"u{index}", "o", ("read_workspace",), "claude-default", False)
                      for index in range(3))
        plan = TaskPlan("investigation", "high", "medium", "swarm", False, ("figure-it-out",),
                        TeamPlan(("claude-default",), None, None, None, "claude-default"),
                        ("read_workspace",), "test", units=units)
        applied = module._apply_role_plan(plan, roles, keep_units=True)
        assigned = [unit.preferred_profile for unit in applied.units]
        self.assertEqual(set(assigned), set(roles.producers))
        self.assertEqual(applied.team.synthesizer, roles.synthesizer)
        self.assertNotIn(roles.synthesizer, roles.producers)   # 3 profils : synthèse indépendante

    def test_a_stage_with_fewer_specialists_is_replanned(self):
        module = cli()
        # Exactement quatre profils, quel que soit le nombre de profils livrés qualifiés.
        three = {key: QUALIFIED[key] for key in sorted(QUALIFIED)[:3]}
        four = {**three, "extra-default": {**SHIPPED["grok-default"], "id": "extra-default",
                                           "family": "extra"}}
        chosen = sorted(four)
        module._PROFILE_OVERRIDE = four
        planned = plan_roles(chosen, four, task_type="investigation",
                             methodology="figure-it-out", max_producers=4)
        self.assertEqual(len(planned.producers), 3)
        module._select_verify_and_plan = lambda *args, **kwargs: module.ModelChoice(
            tuple(chosen), {"figure-it-out": planned})

        class Stage:
            methodology, specialist_units, task_type = "figure-it-out", (), "investigation"

        class Plan:
            stages = ()

        guard = module._mission_guard(str(ROOT), "/tmp/runtime", chosen)
        with contextlib.redirect_stdout(io.StringIO()):
            roles, refusal = guard(Plan(), Stage(), [{"id": "one"}, {"id": "two"}])
        self.assertIsNone(refusal)
        self.assertEqual(len(roles.producers), 2)


class BugfixWorkflowTests(unittest.TestCase):
    def test_declared_profiles_are_checked_and_probed(self):
        module = cli()
        probed = []

        def probe(profile, **options):
            probed.append((profile["id"], "write" if options else "read"))
            return ok_probe(profile)

        for spec, message in (
            ({"writer_profile": "codex-default", "reviewer_profile": "codex-default"}, "autre profil"),
            ({"writer_profile": "claude-default", "reviewer_profile": "codex-default"}, "capacités"),
        ):
            with self.subTest(message=message), self.assertRaises(SystemExit), \
                    contextlib.redirect_stderr(io.StringIO()) as errors:
                module._guard_bugfix(spec, "/tmp/runtime", probe=probe)
            self.assertIn(message, errors.getvalue())
        self.assertEqual(probed, [])
        with contextlib.redirect_stdout(io.StringIO()):
            chosen = module._guard_bugfix(
                {"writer_profile": "codex-default", "reviewer_profile": "claude-default"},
                "/tmp/runtime", probe=probe)
        self.assertEqual(chosen, ["codex-default", "claude-default"])
        self.assertIn(("codex-default", "write"), probed)


class PinnedProfileExecutionTests(unittest.TestCase):
    """Vrai test du 30/09 : le plan affiché n'était pas appliqué aux tâches génériques."""

    def test_generic_tasks_run_on_their_pinned_profile_without_fallback(self):
        from admission import AdmittedRunner
        from catalog import Catalog
        from program import ProgramCoordinator
        from runner import RunnerResult
        from store import SQLiteStore
        from tests.test_multi_agent_intelligence import profiles, source_repo as repo

        class Recording:
            def __init__(self):
                self.used = {}

            def describe(self, selected_profile):
                return {"adapter": selected_profile["adapter"], "cli_version": "test"}

            def start(self, invocation, context):
                self.used[len(self.used)] = invocation.profile["id"]
                return {"output": json.dumps({"summary": "ok"})}

            def poll(self, handle):
                return RunnerResult("completed", handle["output"], 0, None, None, {})

            def stop(self, handle, force=False):
                return RunnerResult("failed", None, -15, "stopped", None, {})

        with tempfile.TemporaryDirectory() as directory:
            source, base = repo(Path(directory))
            runtime = Path(directory) / "runtime"
            runtime.mkdir()
            backend = Recording()
            from methodology import MethodologyCatalog
            from playbooks import compile as compile_playbook

            # Étapes génériques d'un parcours Phase 4 : trace-forensics (le prototype
            # n'en garde qu'une ; ses variantes sont structurées et exécutées).
            spec = compile_playbook(
                "trace-forensics", catalog=Catalog(ROOT),
                methodology_catalog=MethodologyCatalog(ROOT),
                request="analyse cette trace", repository_path=str(source),
                base_commit=base, recipes=[],
            ).program_spec
            # La vérification finale indépendante relit toute contribution amont :
            # jamais un modèle qui a produit, même une étape intermédiaire.
            pins = {"validate": "gamma", "parse": "beta", "attribute": "beta",
                    "correlate": "gamma", "synthesize": "gamma", "final-verification": "alpha"}
            for item in spec["tasks"]:
                if item["id"] in pins:
                    item["profile"] = pins[item["id"]]
            spec["model_selection"] = ["alpha", "beta", "gamma"]
            with SQLiteStore(runtime / "runtime.db") as store:
                status = ProgramCoordinator(
                    store, profiles=profiles(), runtime_root=runtime,
                    runner_backend=AdmittedRunner(runtime, backend=backend),
                    catalog=Catalog(ROOT),
                ).start(spec)
        # Ordre d'exécution : validate, parse, attribute, correlate, synthesize, vérification.
        self.assertEqual([backend.used[index] for index in sorted(backend.used)],
                         ["gamma", "beta", "beta", "gamma", "gamma", "alpha"])
        served = {item["task"]: item["profile"] for item in status.outcome["roles"]}
        self.assertEqual(served, pins)


class ResumeTests(unittest.TestCase):
    def test_a_generic_run_resumes_with_its_stored_choice(self):
        module = cli()

        class Run:
            spec = {"model_selection": ["claude-default", "codex-default"], "tasks": []}

        self.assertEqual(module._run_selection(Run()), ["claude-default", "codex-default"])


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
