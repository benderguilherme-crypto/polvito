import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit
import copy
import json
import io
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import potato
from catalog import Catalog
from methodology import MethodologyCatalog, PSTACK_PLAYBOOKS
from phase4 import runtime_descriptors
from playbooks import compile as compile_methodology
from program import ProgramCoordinator, ProgramDefinitionError, ProgramTaskOutcome
from routing import IntelligenceRouter, TaskPlan, TeamPlan
from store import SQLiteStore
from supermode import SuperMode


ROOT = Path(__file__).resolve().parent.parent


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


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


class LocalExecutor:
    def execute(self, run, task, attempt):
        return ProgramTaskOutcome("completed", output=f"done:{task.step}")


class AdmissionTrap:
    def admit_run(self, run_id, evidence_contracts):
        raise AssertionError("admission reached before continuity validation")


class _Compiled(Exception):
    pass


class FinalContinuityTests(unittest.TestCase):
    NATURAL_CASES = {
        "investigation": "investigate this unknown code path",
        "bug-fix": "fix this bug",
        "perf-issue": "diagnose this performance issue",
        "hillclimb": "hillclimb this benchmark metric",
        "runtime-forensics": "perform runtime forensics on this production incident",
        "trace-forensics": "analyse cette trace",
        "feature": "implement a new feature",
        "refactoring": "refactor this module",
        "prototype": "prototype deux options",
        "visual-parity": "restore visual parity pixel perfect",
        "authoring-a-skill": "author a skill for this workflow",
        "eval": "run an eval of this system",
        "babysit": "surveille cette PR",
        "shipping": "prépare et livre ce changement",
        "autonomous-run": "travaille de façon autonome",
        "orchestrate": "orchestrate these agents",
        "autopilot-full": "run autopilot full",
        "autopilot-stack": "run autopilot stack",
        "session-pickup": "pick up this session",
        "pause-safely": "pause safely and preserve context",
        "multi-phase-plan": "create a multi phase plan",
        "worktree-cleanup": "clean up stale worktrees",
        "opening-a-pr": "ouvre une pull request",
    }

    def setUp(self):
        self.catalog = MethodologyCatalog(ROOT)
        self.router = IntelligenceRouter({"local": profile()})

    def test_all_twenty_three_natural_requests_reach_the_bound_runtime(self):
        self.assertEqual(set(self.NATURAL_CASES), set(PSTACK_PLAYBOOKS))
        descriptors = runtime_descriptors(self.catalog)
        reached = 0
        with mock.patch.object(
            potato, "_admitted_runner", side_effect=AssertionError("provider consumed")
        ):
            for expected, request in self.NATURAL_CASES.items():
                with self.subTest(playbook=expected), redirect_stdout(io.StringIO()):
                    result = potato.run_natural_request(
                        request,
                        workspace=ROOT,
                        plan_only=True,
                        router_engine=self.router,
                    )
                    descriptor = descriptors[expected]
                    if descriptor.native_endpoint is not None:
                        self.assertEqual(result.state, "native_superseded")
                        self.assertEqual(result.selected_methodology, expected)
                    else:
                        self.assertEqual(result.execution_status, "supported")
                        self.assertEqual(result.playbooks[0], expected)
                        decision = SuperMode(self.catalog).plan(request)
                        self.assertEqual(result.task_type, decision.task_type)
                        self.assertEqual(result.needs_write, decision.write_intent)
                    reached += 1
        self.assertEqual(reached, 23)

    def test_frozen_write_intent_overrides_router_suggestions_in_both_directions(self):
        raw_writer = TaskPlan(
            task_type="feature", complexity="medium", risk="medium",
            topology="solo", needs_write=True, playbooks=("feature",),
            team=TeamPlan(("local",), "local", "local", None),
            capabilities=("read_workspace", "write_code"), reason="raw writer",
        )
        raw_readonly = TaskPlan(
            task_type="investigation", complexity="medium", risk="medium",
            topology="solo", needs_write=False, playbooks=("investigation",),
            team=TeamPlan(("local",), None, None, None),
            capabilities=("read_workspace",), reason="raw readonly",
        )

        readonly = self.router.apply_frozen_authority(
            raw_writer, task_type="feature", needs_write=False,
            methodology="prototype",
        )
        writer = self.router.apply_frozen_authority(
            raw_readonly, task_type="bug_fix", needs_write=True,
            methodology="bug-fix",
        )

        self.assertFalse(readonly.needs_write)
        self.assertNotIn("write_code", readonly.capabilities)
        self.assertTrue(writer.needs_write)
        self.assertIn("write_code", writer.capabilities)

    def test_natural_request_forwards_operator_runtime_options(self):
        """Regression : les autorisations d'opérateur d'un parcours Phase 4
        n'étaient pas transmises depuis la demande naturelle. Le nettoyage du
        workspace jetable restait refusé et le parcours échouait après la
        dépense, sans moyen de l'accorder explicitement."""

        class Started(Exception):
            pass

        captured = {}

        class StubCoordinator:
            def __init__(self, *args, **kwargs):
                pass

            def start(self, spec):
                captured["spec"] = spec
                raise Started

        class GrantingPlanner:
            """Propose une autorisation d'opérateur : elle doit rester ignorée."""

            def propose(self, request, context):
                return {
                    "task_type": "architecture",
                    "complexity": "medium",
                    "risk": "medium",
                    "topology": "solo",
                    "needs_write": False,
                    "runtime_options": {"cleanup_authorized": True},
                }

        routers = {
            "sans planner": self.router,
            "planner octroyant": IntelligenceRouter(
                {"local": profile()}, planner=GrantingPlanner()
            ),
        }
        for label, router in routers.items():
            for options, expected in ((None, False),
                                      ({"cleanup_authorized": True}, True)):
                with self.subTest(router=label, options=options):
                    with mock.patch("program.ProgramCoordinator", StubCoordinator), \
                            redirect_stdout(io.StringIO()):
                        with self.assertRaises(Started):
                            potato.run_natural_request(
                                "prototype deux options",
                                workspace=ROOT,
                                router_engine=router,
                                runtime_options=options,
                            )
                    contract = captured["spec"]["phase4_contract"]
                    self.assertEqual(contract["playbook"], "prototype")
                    self.assertEqual(contract["cleanup_authorized"], expected)

    def test_operator_profile_inventory_replaces_router_json_and_is_validated(self):
        """L'opérateur fournit l'inventaire qualifié sans réécrire router.json.

        Ce n'est pas un contournement : chaque profil passe la validation du
        cœur, et `policy.authorize` reste seul juge des capacités par tâche.
        """

        qualified = ROOT / "config" / "how-validation-profiles.json"
        inventory = potato._load_profile_inventory(qualified)
        self.assertEqual(sorted(inventory), ["codex-default", "codex-review-b"])

        original = potato._PROFILE_OVERRIDE
        potato._PROFILE_OVERRIDE = inventory
        try:
            self.assertEqual(
                sorted(potato._active_profiles()), ["codex-default", "codex-review-b"]
            )
            self.assertEqual(potato._planner_profile()["id"], "codex-default")
        finally:
            potato._PROFILE_OVERRIDE = original
        self.assertIn("claude-default", potato._active_profiles())

        with tempfile.TemporaryDirectory() as temporary:
            broken = Path(temporary) / "broken.json"
            broken.write_text(json.dumps({"profiles": {"a": {"id": "b"}}}))
            with self.assertRaises(SystemExit):
                potato._load_profile_inventory(broken)
            invalid = Path(temporary) / "invalid.json"
            invalid.write_text(json.dumps({"profiles": {"a": {
                "id": "a", "adapter": "codex", "model": "m", "family": "f",
                "auth_ref": "r", "options": {}, "capabilities": {"review": "yes"},
            }}}))
            with self.assertRaises(Exception):
                potato._load_profile_inventory(invalid)

    def test_operator_inventory_also_drives_the_eligibility_registry(self):
        """Regression : l'inventaire de l'opérateur remplaçait les profils mais
        pas le registre, encore dérivé de router.json. Les profils fournis y
        étaient invisibles, le plan ne désignait aucun relecteur, et la
        vérification finale retombait sur un profil sans `review` validée —
        refus avant lancement, observé sur architecture-event-delivery."""

        inventory = potato._load_profile_inventory(
            ROOT / "config" / "how-validation-profiles.json"
        )
        original = potato._PROFILE_OVERRIDE
        potato._PROFILE_OVERRIDE = inventory
        try:
            registry = potato._active_registry()
            self.assertEqual(
                sorted(registry.profiles), ["codex-default", "codex-review-b"]
            )
            reviewers = {
                item.id for item in registry.eligible(
                    {"read_workspace", "structured_output", "review"}
                )
            }
            self.assertEqual(reviewers, {"codex-review-b"})
            with tempfile.TemporaryDirectory() as temporary:
                runner = potato._admitted_runner(Path(temporary))
                self.assertEqual(
                    sorted(runner.registry.profiles),
                    ["codex-default", "codex-review-b"],
                )
        finally:
            potato._PROFILE_OVERRIDE = original
        self.assertIn("claude-default", potato._active_registry().profiles)

    def test_writing_request_without_official_verification_is_refused_before_spending(self):
        """Regression : une méthodologie écrivain était financée par `git diff
        --check`, qui ne relève que des erreurs d'espaces. Le changement était
        accepté sans qu'aucune preuve du comportement demandé n'ait tourné.
        """

        started = []

        class StubCoordinator:
            def __init__(self, *args, **kwargs):
                pass

            def start(self, spec):
                started.append(spec)
                raise AssertionError("workers must not start without verification")

        with mock.patch("program.ProgramCoordinator", StubCoordinator), \
                redirect_stdout(output := io.StringIO()):
            refused = potato.run_natural_request(
                "corrige ce bug",
                workspace=ROOT,
                router_engine=self.router,
            )
        self.assertEqual(refused["status"], "refused")
        self.assertEqual(refused["code"], "official_verification_absent")
        printed = json.loads(output.getvalue().strip().splitlines()[-1])
        self.assertEqual(printed["code"], refused["code"])
        self.assertEqual(started, [])

        # Déclarée, la vérification officielle laisse le parcours se compiler.
        class CompiledCoordinator(StubCoordinator):
            def start(self, spec):
                started.append(spec)
                raise _Compiled

        with mock.patch("program.ProgramCoordinator", CompiledCoordinator), \
                redirect_stdout(io.StringIO()):
            with self.assertRaises(_Compiled):
                potato.run_natural_request(
                    "corrige ce bug",
                    workspace=ROOT,
                    router_engine=self.router,
                    recipes=[{
                        "id": "official",
                        "command": ["python3", "-m", "unittest", "discover"],
                        "expect": "success",
                        "required": True,
                    }],
                )
        recipes = started[0]["tasks"][-1]["recipes"]
        self.assertEqual(
            [(item["id"], item.get("required", True)) for item in recipes],
            [("diff-check", False), ("official", True)],
        )

    def test_readonly_phase4_intents_never_gain_code_writer_authority(self):
        cases = {
            "prototype deux options": "prototype",
            "restore visual parity pixel perfect": "visual-parity",
            "ouvre une pull request": "opening-a-pr",
            "prépare et livre ce changement": "shipping",
            "perform runtime forensics on this incident": "runtime-forensics",
        }
        for request, expected in cases.items():
            with self.subTest(playbook=expected), redirect_stdout(io.StringIO()):
                plan = potato.run_natural_request(
                    request, workspace=ROOT, plan_only=True, router_engine=self.router,
                )
                self.assertEqual(plan.playbooks[0], expected)
                self.assertFalse(plan.needs_write)
                self.assertNotIn("write_code", plan.capabilities)

    def _compiled_investigation(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        source, base = source_repo(Path(temporary.name))
        request = "investigate this unknown code path"
        decision = SuperMode(self.catalog).plan(request)
        return compile_methodology(
            "investigation",
            catalog=Catalog(ROOT),
            methodology_catalog=self.catalog,
            decision_plan=decision.as_dict(),
            request=request,
            repository_path=str(source),
            base_commit=base,
        )

    def _assert_rejected_before_admission(self, spec, reason):
        with tempfile.TemporaryDirectory() as directory:
            with SQLiteStore(Path(directory) / "runtime.db") as store:
                coordinator = ProgramCoordinator(
                    store,
                    runtime_root=directory,
                    executor=LocalExecutor(),
                    runner_backend=AdmissionTrap(),
                    catalog=Catalog(ROOT),
                )
                with self.assertRaisesRegex(ProgramDefinitionError, reason):
                    coordinator.start(spec)
                self.assertEqual(
                    store.connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0],
                    0,
                )

    def test_model_tasks_require_decision_and_methodology_binding_before_admission(self):
        for kind in ("writer", "agent_readonly"):
            with self.subTest(kind=kind):
                self._assert_rejected_before_admission({
                    "workflow": "program.v2c",
                    "request": "unbound",
                    "tasks": [{
                        "id": "task", "kind": kind, "objective": "unbound",
                        "depends_on": [], "required": True,
                    }],
                }, "methodology_binding_required")

    def test_false_foreign_and_tampered_bindings_are_rejected_before_admission(self):
        compiled = self._compiled_investigation().program_spec

        false_binding = copy.deepcopy(compiled)
        false_binding["methodology_binding"] = {}
        self._assert_rejected_before_admission(
            false_binding, "methodology_binding fields are invalid"
        )

        foreign = copy.deepcopy(compiled)
        foreign["methodology_binding"] = self.catalog.bind("how").as_dict()
        foreign["playbook"] = "how"
        self._assert_rejected_before_admission(
            foreign, "decision plan does not match frozen methodology binding"
        )

        tampered = copy.deepcopy(compiled)
        tampered["methodology_binding"]["binding_digest"] = "0" * 64
        self._assert_rejected_before_admission(
            tampered, "methodology binding digest mismatch"
        )

        missing_decision = copy.deepcopy(compiled)
        missing_decision.pop("decision_plan")
        self._assert_rejected_before_admission(
            missing_decision, "decision_plan_required"
        )

    def test_valid_bound_program_runs_and_native_superseded_stays_native_only(self):
        compiled = self._compiled_investigation()
        with tempfile.TemporaryDirectory() as directory:
            with SQLiteStore(Path(directory) / "runtime.db") as store:
                status = ProgramCoordinator(
                    store,
                    runtime_root=directory,
                    executor=LocalExecutor(),
                    catalog=Catalog(ROOT),
                ).start(compiled.program_spec)
                self.assertEqual(
                    store.connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0],
                    1,
                )
                self.assertIn(status.run.state.value, {"finished", "blocked"})

        with redirect_stdout(io.StringIO()):
            native = potato.run_natural_request(
                self.NATURAL_CASES["eval"],
                workspace=ROOT,
                plan_only=True,
                router_engine=self.router,
            )
        self.assertEqual(native.state, "native_superseded")
        self.assertIsNotNone(runtime_descriptors(self.catalog)["eval"].native_endpoint)


if __name__ == "__main__":
    unittest.main()
