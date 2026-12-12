import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit
import copy
import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import potato
from admission import AdmittedRunner
from catalog import Catalog
from methodology import (
    MethodologyCatalog,
    MethodologyNotExecutable,
    PSTACK_PLAYBOOKS,
    PSTACK_PRINCIPLES,
    PSTACK_SKILLS,
)
from models import RunState, VerificationVerdict
from playbooks import compile as compile_methodology
from program import ProgramCoordinator
from routing import IntelligenceRouter, TaskPlan, TeamPlan
from runner import RunnerResult
from store import SQLiteStore


ROOT = Path(__file__).resolve().parent.parent


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def source_repo(root):
    source = root / "source"
    source.mkdir()
    git(source, "init", "-q")
    git(source, "config", "user.name", "Test User")
    git(source, "config", "user.email", "user@example.test")
    (source / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    git(source, "add", "app.py")
    git(source, "commit", "-q", "-m", "base")
    return source, git(source, "rev-parse", "HEAD")


def profile():
    return {
        "id": "local",
        "adapter": "codex",
        "model": "local",
        "family": "test",
        "auth_ref": "local",
        "options": {"available": True, "qualifications": {"general": 1.0}},
        "capabilities": {
            "read_workspace": "validated",
            "write_isolated_workspace": "validated",
            "execute_commands": "validated",
            "structured_output": "validated",
            "write_code": "validated",
            "review": "validated",
            "judge": "validated",
        },
    }


class CapturingBackend:
    def __init__(self, *, write=False):
        self.prompts = []
        self.write = write

    def describe(self, selected_profile):
        return {"adapter": selected_profile["adapter"], "cli_version": "test"}

    def start(self, invocation, context):
        self.prompts.append(invocation.prompt)
        if self.write:
            (context.workspace / "phase1.txt").write_text("bound\n", encoding="utf-8")
        role_outputs = {
            '"role": "final_verifier"': {
                "verdict": "passed", "findings": [], "evidence": ["artifact"],
            },
            '"role": "how_synthesizer"': {
                "architecture": [], "flow": [], "contracts": [], "evidence": ["app.py"],
                "unknowns": [], "summary": "synthesized",
            },
            '"role": "causal_synthesizer"': {
                "established_facts": ["fact"], "hypotheses": [],
                "proven_historical_reasons": [], "plausible_reasons": [],
                "unknowns": [], "evidence": ["app.py"], "conclusion": "because",
            },
            '"role": "explorer"': {
                "findings": ["finding"], "evidence": ["app.py"], "unknowns": [],
            },
            '"role": "investigator"': {
                "facts": ["fact"], "hypotheses": [], "historical_reasons": [],
                "plausible_reasons": [], "unknowns": [], "evidence": ["app.py"],
            },
        }
        output = next(
            (json.dumps(value) for marker, value in role_outputs.items() if marker in invocation.prompt),
            "methodology applied",
        )
        return {"output": output}

    def poll(self, handle):
        return RunnerResult("completed", handle.get("output", "methodology applied"), 0, None, None, {})

    def stop(self, handle, force=False):
        return RunnerResult("failed", None, -15, "stopped", None, {})


class ArenaBackend:
    def __init__(self):
        self.phases = []

    def describe(self, selected_profile):
        return {"adapter": selected_profile["adapter"], "cli_version": "test"}

    def start(self, invocation, context):
        prompt = invocation.prompt
        if '"role": "arena_writer"' in prompt or "arena / writer" in prompt:
            phase = "writer"
            output = "implemented winning approach"
            (context.workspace / "arena-result.txt").write_text(
                "winner\n", encoding="utf-8"
            )
        elif '"role": "arena_judge"' in prompt or "arena / judge" in prompt:
            phase = "judge"
            output = json.dumps({
                "verdict": "candidate_A",
                "reasons": ["best evidence"],
                "selected_elements": [{"candidate": "candidate_A", "element": "approach"}],
            })
        elif '"role": "final_verifier"' in prompt:
            phase = "conformity"  # relecture du changement livré contre la demande
            output = json.dumps({
                "verdict": "passed", "findings": [], "evidence": ["diff"],
                "requirements": [{"requirement": "request", "status": "met",
                                  "evidence": "diff"}], "uncertain": []})
        elif '"role": "arena_candidate"' in prompt or "arena / candidate" in prompt:
            phase = "candidate"
            output = json.dumps({
                "approach": f"candidate from {invocation.profile['id']}",
                "trade_offs": [], "evidence": ["app.py"], "assumptions": [], "risks": [],
            })
        else:
            phase = "unknown"
            output = "unexpected"
        self.phases.append((phase, invocation.profile["id"], prompt))
        return {"output": output}

    def poll(self, handle):
        return RunnerResult("completed", handle["output"], 0, None, None, {})

    def stop(self, handle, force=False):
        return RunnerResult("failed", None, -15, "stopped", None, {})


class MethodologyTests(unittest.TestCase):
    def test_catalog_covers_all_pstack_playbooks_principles_and_native_primitives(self):
        catalog = MethodologyCatalog(ROOT)

        self.assertEqual(set(catalog.playbook_names()), set(PSTACK_PLAYBOOKS))
        self.assertEqual(len(catalog.playbook_names()), 23)
        # 28 skills pstack (dont correct, benchmark-checklist, poteto-help depuis la
        # resynchronisation) + l'index des principes (section de poteto-mode).
        self.assertEqual(len(catalog.entries(kind="skill")), 29)
        # Chaque skill ou principe de la révision épinglée est catalogué.
        vendored = {path.name for path in (ROOT / "vendor/pstack/skills").iterdir() if path.is_dir()}
        catalogued = {name for name in PSTACK_SKILLS if name != "poteto-agent"}
        catalogued |= {f"principle-{name}" for name in PSTACK_PRINCIPLES}
        self.assertEqual(vendored, catalogued)
        self.assertEqual(len(catalog.entries(kind="principle")), len(PSTACK_PRINCIPLES))
        self.assertGreaterEqual(len(catalog.entries(kind="native")), 10)
        for entry in catalog.entries():
            rendered = entry.as_dict()
            for field in (
                "id", "kind", "version", "provenance", "execution_mode",
                "compatible_task_types", "methodology_dependencies",
                "required_capabilities", "evidence_requirements",
                "verification_requirements",
            ):
                self.assertIn(field, rendered)

    def _run_readonly(self, method):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, base = source_repo(root)
            runtime = root / "runtime"
            runtime.mkdir()
            backend = CapturingBackend()
            selected = profile()
            compiled = compile_methodology(
                method,
                catalog=Catalog(ROOT),
                methodology_catalog=MethodologyCatalog(ROOT),
                request=f"Apply {method}",
                repository_path=str(source),
                base_commit=base,
            )
            with SQLiteStore(runtime / "runtime.db") as store:
                status = ProgramCoordinator(
                    store,
                    profiles={selected["id"]: selected},
                    runtime_root=runtime,
                    runner_backend=AdmittedRunner(runtime, backend=backend),
                    catalog=Catalog(ROOT),
                ).start(compiled.program_spec)
                persisted = store.get_run(status.run.id).spec
            return backend.prompts, persisted

    def test_why_binding_reaches_provider_without_figure_it_out_fallback(self):
        prompts, persisted = self._run_readonly("why")

        self.assertEqual(persisted["methodology_binding"]["selected_method_id"], "why")
        self.assertIn("name: why", prompts[0])
        self.assertNotIn("name: figure-it-out", prompts[0])

    def test_how_binding_and_its_principles_reach_provider(self):
        prompts, persisted = self._run_readonly("how")

        binding = persisted["methodology_binding"]
        self.assertEqual(binding["selected_method_id"], "how")
        self.assertIn("principle-guard-the-context-window", binding["principle_ids"])
        self.assertIn("principle-minimize-reader-load", binding["principle_ids"])
        self.assertIn("name: how", prompts[0])
        self.assertIn("name: principle-guard-the-context-window", prompts[0])

    def test_bug_fix_and_feature_writer_receive_their_bound_methodology(self):
        for method, expected in (
            ("bug-fix", "### Bug fix"),
            ("feature", "### Feature"),
        ):
            with self.subTest(method=method), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                source, base = source_repo(root)
                runtime = root / "runtime"
                runtime.mkdir()
                backend = CapturingBackend(write=True)
                selected = profile()
                compiled = compile_methodology(
                    method,
                    catalog=Catalog(ROOT),
                    methodology_catalog=MethodologyCatalog(ROOT),
                    request=f"Implement {method}",
                    repository_path=str(source),
                    base_commit=base,
                    recipes=[{
                        "id": "check",
                        "command": ["python3", "-c", "print('ok')"],
                        "expect": "success",
                    }],
                )
                with SQLiteStore(runtime / "runtime.db") as store:
                    status = ProgramCoordinator(
                        store,
                        profiles={selected["id"]: selected},
                        runtime_root=runtime,
                        runner_backend=AdmittedRunner(runtime, backend=backend),
                        catalog=Catalog(ROOT),
                    ).start(compiled.program_spec)
                self.assertIn(expected, backend.prompts[0])
                self.assertIn("METHODOLOGY BINDING", backend.prompts[0])
                self.assertEqual(status.run.state, RunState.FINISHED)

    def test_tdd_and_refactoring_writer_receive_their_real_methodology(self):
        for method, expected in (("tdd", "name: tdd"), ("refactoring", "### Refactoring")):
            with self.subTest(method=method), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                source, base = source_repo(root)
                runtime = root / "runtime"
                runtime.mkdir()
                backend = CapturingBackend(write=True)
                selected = profile()
                compiled = compile_methodology(
                    method,
                    catalog=Catalog(ROOT),
                    methodology_catalog=MethodologyCatalog(ROOT),
                    request=f"Implement {method}",
                    repository_path=str(source),
                    base_commit=base,
                    recipes=[{
                        "id": "check",
                        "command": ["python3", "-c", "print('ok')"],
                        "expect": "success",
                    }],
                )
                with SQLiteStore(runtime / "runtime.db") as store:
                    status = ProgramCoordinator(
                        store,
                        profiles={selected["id"]: selected},
                        runtime_root=runtime,
                        runner_backend=AdmittedRunner(runtime, backend=backend),
                        catalog=Catalog(ROOT),
                    ).start(compiled.program_spec)
                self.assertIn(expected, backend.prompts[0])
                self.assertEqual(status.run.state, RunState.FINISHED)

    def test_verifier_distinguishes_silent_success_from_absent_or_skipped_tests(self):
        cases = (
            (
                {"id": "silent", "command": ["python3", "-c", "pass"], "expect": "success"},
                True,
                None,
            ),
            (
                {"id": "diff-check", "command": ["git", "diff", "--check"], "expect": "success"},
                True,
                None,
            ),
            (
                {"id": "skipped", "command": ["python3", "-c", "print('1 skipped')"], "expect": "success"},
                False,
                "tests_absent_or_all_skipped",
            ),
            (
                {"id": "zero-tests", "command": ["python3", "-c", "print('collected 0 items')"], "expect": "success"},
                False,
                "tests_absent_or_all_skipped",
            ),
            (
                {"id": "tests-ran", "command": ["python3", "-c", "print('2 passed')"], "expect": "success"},
                True,
                None,
            ),
            ({
                "id": "required-output",
                "command": ["python3", "-c", "pass"],
                "expect": "success",
                "required_output": "READY",
            }, False, "required_output_missing"),
        )
        for recipe, should_finish, expected_reason in cases:
            with self.subTest(recipe=recipe["id"]), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                source, base = source_repo(root)
                runtime = root / "runtime"
                runtime.mkdir()
                selected = profile()
                compiled = compile_methodology(
                    "feature",
                    catalog=Catalog(ROOT),
                    request="Implement silent verification",
                    repository_path=str(source),
                    base_commit=base,
                    recipes=[recipe],
                )
                with SQLiteStore(runtime / "runtime.db") as store:
                    status = ProgramCoordinator(
                        store,
                        profiles={selected["id"]: selected},
                        runtime_root=runtime,
                        runner_backend=AdmittedRunner(
                            runtime, backend=CapturingBackend(write=True)
                        ),
                        catalog=Catalog(ROOT),
                    ).start(compiled.program_spec)
                    verification = next(
                        item
                        for item in store.list_verifications(status.run.id)
                        if item.details.get("recipe_id") == recipe["id"]
                    )
                self.assertEqual(status.run.state is RunState.FINISHED, should_finish)
                self.assertEqual(
                    verification.verdict is VerificationVerdict.PASSED,
                    should_finish,
                )
                self.assertEqual(verification.details.get("reason"), expected_reason)

    def test_optional_recipes_alone_never_stand_as_official_verification(self):
        """Regression : un jeu de recettes facultatives valait vérification.

        Une recette d'hygiène — `git diff --check` ne relève que des erreurs
        d'espaces — laissait le verdict global à `passed` sans qu'aucune preuve
        obligatoire n'ait été exécutée, et le changement était accepté.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, base = source_repo(root)
            runtime = root / "runtime"
            runtime.mkdir()
            selected = profile()
            compiled = compile_methodology(
                "feature",
                catalog=Catalog(ROOT),
                request="Implement a feature",
                repository_path=str(source),
                base_commit=base,
                recipes=[{
                    "id": "hygiene", "command": ["git", "diff", "--check"],
                    "expect": "success", "required": False,
                }],
            )
            with SQLiteStore(runtime / "runtime.db") as store:
                status = ProgramCoordinator(
                    store,
                    profiles={selected["id"]: selected},
                    runtime_root=runtime,
                    runner_backend=AdmittedRunner(
                        runtime, backend=CapturingBackend(write=True)
                    ),
                    catalog=Catalog(ROOT),
                ).start(compiled.program_spec)
                verifications = store.list_verifications(status.run.id)

            self.assertIsNot(status.run.state, RunState.FINISHED)
            refusal = next(
                item for item in verifications
                if item.details.get("reason") == "official_recipe_absent"
            )
            self.assertIs(refusal.verdict, VerificationVerdict.FAILED)
            # La recette facultative n'a même pas été présentée comme preuve.
            self.assertFalse([
                item for item in verifications
                if item.details.get("recipe_id") == "hygiene"
            ])

    def test_writer_arena_runs_two_candidates_judge_writer_and_official_verification(self):
        for method, task_type in (
            ("bug-fix", "bug_fix"),
            ("feature", "feature"),
            ("refactoring", "refactoring"),
        ):
            with self.subTest(method=method), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                source, base = source_repo(root)
                runtime = root / "runtime"
                runtime.mkdir()
                profiles = {
                    name: {**profile(), "id": name, "model": f"model-{name}", "family": family}
                    for name, family in (
                        ("candidate-a", "family-a"),
                        ("candidate-b", "family-b"),
                        ("independent-judge", "family-c"),
                    )
                }
                plan = TaskPlan(
                    task_type=task_type,
                    complexity="high",
                    risk="high",
                    topology="arena",
                    needs_write=True,
                    playbooks=(method, "arena"),
                    team=TeamPlan(
                        ("candidate-a", "candidate-b"),
                        "candidate-a",
                        None,
                        "independent-judge",
                    ),
                    capabilities=(
                        "execute_commands", "judge", "read_workspace",
                        "structured_output", "write_code", "write_isolated_workspace",
                    ),
                    reason="test writer arena",
                )
                compiled = compile_methodology(
                    method,
                    catalog=Catalog(ROOT),
                    methodology_catalog=MethodologyCatalog(ROOT),
                    methodology_ids=(method, "arena"),
                    request=f"Implement {method} through arena",
                    repository_path=str(source),
                    base_commit=base,
                    recipes=[{
                        "id": "silent-diff-check",
                        "command": ["git", "diff", "--check"],
                        "expect": "success",
                    }],
                    routing_plan={**plan.as_dict(), "multi_agent_fanout": 2},
                    selection_source="natural",
                )
                backend = ArenaBackend()
                with SQLiteStore(runtime / "runtime.db") as store:
                    status = ProgramCoordinator(
                        store,
                        profiles=profiles,
                        runtime_root=runtime,
                        runner_backend=AdmittedRunner(runtime, backend=backend),
                        catalog=Catalog(ROOT),
                    ).start(compiled.program_spec)
                    persisted = store.get_run(status.run.id).spec
                    writer_artifact = next(
                        artifact for artifact in store.list_artifacts(status.run.id)
                        if artifact.kind.value == "source_snapshot"
                        and artifact.metadata.get("role") != "base"
                    )
                phases = [item[0] for item in backend.phases]
                self.assertEqual(compiled.program_spec["tasks"][0]["kind"], "agent_readonly")
                self.assertEqual(
                    compiled.program_spec["multi_agent_topology"]["kind"],
                    "governed-writer-arena",
                )
                self.assertEqual(phases.count("candidate"), 2)
                self.assertEqual(phases.count("judge"), 1)
                self.assertEqual(phases.count("writer"), 1)
                self.assertEqual(status.run.state, RunState.FINISHED)
                self.assertEqual(len(writer_artifact.metadata["source_candidate_ids"]), 2)
                self.assertEqual(len(writer_artifact.metadata["selected_elements"]), 1)
                self.assertEqual(
                    persisted["multi_agent_topology"]["budget"]["mandatory_holds"], 1
                )

    def test_explicit_and_natural_feature_compile_to_same_program_runtime(self):
        selected = profile()
        plan = IntelligenceRouter({selected["id"]: selected}).plan(
            "implémente une feature simple", workspace="."
        )
        explicit = compile_methodology(
            "feature",
            catalog=Catalog(ROOT),
            methodology_catalog=MethodologyCatalog(ROOT),
            request="implémente une feature simple",
            repository_path=str(ROOT),
            base_commit=git(ROOT, "rev-parse", "HEAD"),
            recipes=[{"id": "check", "command": ["python3", "-V"]}],
        )
        natural = compile_methodology(
            "feature",
            catalog=Catalog(ROOT),
            methodology_catalog=MethodologyCatalog(ROOT),
            request="implémente une feature simple",
            repository_path=str(ROOT),
            base_commit=git(ROOT, "rev-parse", "HEAD"),
            recipes=[{"id": "check", "command": ["python3", "-V"]}],
            routing_plan=plan.as_dict(),
            selection_source="natural",
        )

        self.assertEqual(explicit.program_spec["workflow"], "program.v2c")
        self.assertEqual(natural.program_spec["workflow"], "program.v2c")
        self.assertEqual(
            explicit.program_spec["methodology_binding"]["binding_digest"],
            natural.program_spec["methodology_binding"]["binding_digest"],
        )
        self.assertEqual(explicit.program_spec["tasks"][0]["kind"], "writer")
        self.assertEqual(natural.program_spec["tasks"][0]["kind"], "writer")

    def test_natural_request_enters_program_coordinator_with_same_binding(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, base = source_repo(root)
            runtime = root / "runtime"
            selected = profile()
            backend = CapturingBackend(write=True)
            router = IntelligenceRouter({selected["id"]: selected})
            explicit = compile_methodology(
                "feature",
                catalog=Catalog(ROOT),
                methodology_catalog=MethodologyCatalog(ROOT),
                request="implémente une feature simple",
                repository_path=str(source),
                base_commit=base,
                recipes=[{
                    "id": "diff-check",
                    "command": ["git", "diff", "--check"],
                    "expect": "success",
                    "required": True,
                }],
            )
            admitted = AdmittedRunner(runtime, backend=backend)
            with (
                mock.patch.object(
                    potato, "_active_profiles", return_value={selected["id"]: selected}
                ),
                mock.patch.object(potato, "_admitted_runner", return_value=admitted),
                redirect_stdout(io.StringIO()),
            ):
                status = potato.run_natural_request(
                    "implémente une feature simple",
                    workspace=source,
                    router_engine=router,
                    runtime_root=runtime,
                    recipes=[{
                        "id": "official",
                        "command": ["python3", "-c", "print('1 passed')"],
                        "expect": "success",
                        "required": True,
                    }],
                )
            with SQLiteStore(runtime / "runtime.db") as store:
                persisted = store.get_run(status.run.id).spec

        self.assertEqual(persisted["workflow"], "program.v2c")
        self.assertEqual(status.run.state, RunState.FINISHED)
        self.assertEqual(persisted["selection_source"], "natural")
        self.assertEqual(
            persisted["methodology_binding"]["binding_digest"],
            explicit.program_spec["methodology_binding"]["binding_digest"],
        )
        self.assertIn("METHODOLOGY BINDING", backend.prompts[0])
        self.assertIn("### Feature", backend.prompts[0])

    def test_persisted_binding_is_unchanged_when_caller_or_source_changes(self):
        compiled = compile_methodology(
            "why",
            catalog=Catalog(ROOT),
            methodology_catalog=MethodologyCatalog(ROOT),
            request="Explain why",
            repository_path=str(ROOT),
            base_commit=git(ROOT, "rev-parse", "HEAD"),
        )
        original = copy.deepcopy(compiled.program_spec["methodology_binding"])
        with tempfile.TemporaryDirectory() as directory:
            runtime = Path(directory)
            with SQLiteStore(runtime / "runtime.db") as store:
                run = store.create_program_run(compiled.program_spec, {})
                compiled.program_spec["methodology_binding"]["sources"][0]["content"] = "changed"
                persisted = store.get_run(run.id).spec["methodology_binding"]

        self.assertEqual(persisted, original)

    def test_binding_always_contains_its_selected_root_source(self):
        binding = MethodologyCatalog(ROOT).bind(
            "feature", methodology_ids=("why",)
        ).as_dict()

        self.assertEqual(binding["root_entry_id"], "playbook.feature")
        self.assertIn(
            "playbook.feature",
            {source["id"] for source in binding["sources"]},
        )

    def test_phase4_method_compiles_to_bounded_runtime_before_execution(self):
        compiled = compile_methodology(
            "autonomous-run",
            catalog=Catalog(ROOT),
            methodology_catalog=MethodologyCatalog(ROOT),
            request="Run autonomously",
            repository_path=str(ROOT),
            base_commit=git(ROOT, "rev-parse", "HEAD"),
        )
        self.assertEqual(compiled.program_spec["phase4_contract"]["max_iterations"], 3)
        self.assertEqual(len(compiled.program_spec["tasks"]), 8)
        self.assertEqual(
            [task["phase4_action"] for task in compiled.program_spec["tasks"]],
            ["autonomous.write", "autonomous.iteration"] * 3
            + ["autonomous.stop", "autonomous.verify"],
        )

    def test_phase4_list_is_honest_without_consuming_a_provider(self):
        with mock.patch.object(
            potato, "_admitted_runner", side_effect=AssertionError("provider consumed")
        ):
            with redirect_stdout(compile_output := io.StringIO()):
                potato.run_phase1_command(
                    "playbook",
                    [
                        "compile", "autonomous-run", "--request", "Run bounded",
                        "--repository-path", str(ROOT),
                        "--base-commit", git(ROOT, "rev-parse", "HEAD"),
                    ],
                )
        self.assertEqual(json.loads(compile_output.getvalue())["playbook"], "autonomous-run")
        with redirect_stdout(output := io.StringIO()):
            potato.run_phase1_command("playbook", ["list"])
        listed = json.loads(output.getvalue())
        self.assertEqual(listed["bug-fix"]["status"], "executable")
        # Compilable, mais aucun driver autonome n'est branché : annoncé bloqué.
        self.assertEqual(
            listed["autonomous-run"]["status"],
            "executable_but_blocked_without_capability",
        )

    def test_legacy_method_name_and_natural_request_both_reach_program_coordinator(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, _ = source_repo(root)
            runtime = root / "runtime"
            selected = profile()
            specs = []
            official = [{
                "id": "official", "command": ["python3", "-c", "print('1 passed')"],
                "expect": "success", "required": True,
            }]
            recipes_path = root / "recipes.json"
            recipes_path.write_text(json.dumps(official), encoding="utf-8")

            def capture_start(_coordinator, spec):
                specs.append(spec)
                return object()

            with (
                mock.patch.object(
                    potato, "_active_profiles", return_value={selected["id"]: selected}
                ),
                mock.patch.object(potato, "_runtime_root", return_value=runtime),
                mock.patch.object(potato, "_admitted_runner", return_value=object()),
                mock.patch.object(
                    potato,
                    "_natural_router",
                    return_value=IntelligenceRouter({selected["id"]: selected}),
                ),
                mock.patch.object(potato, "_print_program_status"),
                mock.patch("program.ProgramCoordinator.start", new=capture_start),
                mock.patch.object(potato, "run_group", return_value=({}, [])),
                redirect_stdout(io.StringIO()),
                mock.patch.object(
                    __import__("sys"),
                    "argv",
                    ["potato", "bug-fix", "repair it", "--workspace", str(source),
                     "--recipes", str(recipes_path)],
                ),
            ):
                potato.main()
                potato.run_natural_request(
                    "corrige ce bug",
                    workspace=source,
                    router_engine=IntelligenceRouter({selected["id"]: selected}),
                    runtime_root=runtime,
                    recipes=official,
                )

        self.assertEqual(len(specs), 2)
        self.assertTrue(all(spec["workflow"] == "program.v2c" for spec in specs))
        self.assertTrue(all(spec["playbook"] == "bug-fix" for spec in specs))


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
