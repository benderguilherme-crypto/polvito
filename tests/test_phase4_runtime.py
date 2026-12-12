import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit
import hashlib
import json
import tempfile
import unittest
import subprocess
import sqlite3
from contextlib import closing
from pathlib import Path

import local_authority
from catalog import Catalog
from admission import AdmittedRunner
from methodology import MethodologyCatalog, PSTACK_PLAYBOOKS
from phase4 import (
    PHASE4_PLAYBOOKS,
    EffectAuthority,
    Phase4ProgramExecutor,
    RuntimeContractError,
    compile_runtime_path,
    parity_matrix,
    runtime_descriptors,
)
from models import ArtifactKind, AttemptState, RunState, TaskState, VerificationKind, VerificationVerdict
from program import ProgramCoordinator, ProgramTaskOutcome, compute_frontier, recipe_digest
from playbooks import compile as compile_playbook
from store import SQLiteStore
from supermode import SuperMode


ROOT = Path(__file__).resolve().parent.parent


class Delegate:
    def execute(self, run, task, attempt):
        return ProgramTaskOutcome("completed", output=f"delegated:{task.step}")


class MechanicalTrapDelegate:
    def __init__(self):
        self.actions = []

    def execute(self, run, task, attempt):
        action = task.metadata.get("phase4_action")
        if action not in Phase4ProgramExecutor.GENERIC_LLM_ACTIONS:
            raise AssertionError(f"mechanical action reached delegate: {action}")
        self.actions.append(action)
        return ProgramTaskOutcome("completed", output=json.dumps({"summary": "interpreted"}))


class FakeVisualDriver:
    def __init__(self, *, match=False, healthy=True):
        self.match = match
        self.healthy = healthy
        self.baseline = b"baseline"
        self.calls = []

    def launch(self, context):
        self.calls.append("launch")
        return {"session": "visual-1"}

    def health(self, context):
        self.calls.append("health")
        return {"healthy": self.healthy}

    def states(self, context):
        self.calls.append("states")
        return ["default"]

    def capture(self, context):
        self.calls.append("capture")
        return {"candidate": "candidate.png", "bytes": "candidate"}

    def compare(self, context):
        self.calls.append("compare")
        return {"match": self.match, "differences": [] if self.match else ["pixel"]}

    def cleanup(self, context):
        self.calls.append("cleanup")
        return {"cleaned": True}


class FakeForge:
    def __init__(self):
        self.created = 0
        self.pr = None
        self.states = []

    def inspect(self, context):
        contract = context.get("contract", {})
        return {
            "remote": "fake", "base": "main", "head": "feature",
            "base_commit": contract.get("expected_base_commit"),
        }

    def find_existing(self, context):
        return self.pr

    def create(self, context):
        self.created += 1
        self.pr = {"id": "pr-1", "head_sha": "sha-1", "receipt": "receipt-1"}
        return self.pr

    def fetch(self, context):
        if self.states:
            return self.states.pop(0)
        return self.pr or {"id": "pr-1", "head_sha": "sha-1", "checks": "pending"}

    def comments_checks(self, context):
        return {"comments": [], "checks": []}


class FakePerformance:
    def __init__(self, before, after, *, correct=True):
        self.before = before
        self.after = after
        self.correct = correct
        self.calls = []

    def baseline(self, context):
        self.calls.append("baseline")
        return self.before

    def measure_after(self, context):
        self.calls.append("measure_after")
        return self.after

    def correctness(self, context):
        self.calls.append("correctness")
        return {"passed": self.correct}


class FakeRuntimeInstrumentation:
    def identity(self, context):
        return {"identity": context["contract"]["authorized_instance"]}

    def health(self, context):
        return {"healthy": True}

    def capture(self, context):
        return {"artifact": "capture.json"}

    def cleanup(self, context):
        return {"cleaned": True}


class FakeDelivery:
    def __init__(self):
        self.receipt = None
        self.deliveries = 0

    def find_receipt(self, context):
        return self.receipt

    def deliver(self, context):
        self.deliveries += 1
        self.receipt = {"receipt": "delivery-1"}
        return self.receipt

    def inspect(self, context):
        return {
            "target": context["contract"].get("target"), "current": True,
            "base_commit": context["contract"].get("expected_base_commit"),
        }


class Phase4ContractTests(unittest.TestCase):
    def test_parity_matrix_is_complete_and_has_no_runtime_gap(self):
        rows = parity_matrix(MethodologyCatalog(ROOT))
        descriptors = runtime_descriptors(MethodologyCatalog(ROOT))
        self.assertEqual({row["playbook"] for row in rows}, set(PSTACK_PLAYBOOKS))
        self.assertEqual(len(rows), 23)
        self.assertNotIn("runtime_not_implemented", {row["status"] for row in rows})
        self.assertEqual(
            {row["status"] for row in rows},
            {"executable", "native_superseded", "executable_but_blocked_without_capability",
             "executable_via_dedicated_command"},
        )
        self.assertTrue(all(name in descriptors for name in PSTACK_PLAYBOOKS))
        self.assertTrue(all(
            Phase4ProgramExecutor.playbook_is_wired(name) for name in PHASE4_PLAYBOOKS
        ))

    def test_supermode_reports_phase4_paths_honestly(self):
        mode = SuperMode(MethodologyCatalog(ROOT))
        cases = {
            # Moteur (driver) branché par aucune commande : annoncé bloqué, pas exécutable.
            # Décision B (22 oct.) : « optimise » ordonne un changement ; le diagnostic
            # seul reste perf-issue.
            "diagnostique la lenteur de cette requête SQL": (
                "perf-issue", "executable_but_blocked_without_capability"),
            "analyse cette trace": ("trace-forensics", "executable"),
            "prototype deux options": ("prototype", "executable"),
            "ouvre une pull request": ("opening-a-pr", "executable_but_blocked_without_capability"),
            "travaille de façon autonome": (
                "autonomous-run", "executable_but_blocked_without_capability"),
        }
        for request, expected in cases.items():
            with self.subTest(request=request):
                decision = mode.plan(request)
                self.assertEqual(
                    (decision.selected_methodology, decision.runtime_status), expected
                )

    def test_all_sixteen_playbooks_compile_to_real_program_dags(self):
        for name in PHASE4_PLAYBOOKS:
            with self.subTest(name=name):
                path = compile_runtime_path(name, request=f"run {name}")
                self.assertTrue(path.tasks)
                self.assertEqual(path.contract["playbook"], name)
                self.assertTrue(all(task["objective"] for task in path.tasks))
                self.assertTrue(all("phase4_action" in task for task in path.tasks))

    def test_mechanical_engines_run_through_program_coordinator_without_delegate_fallback(self):
        base_measurement = {
            "value": 100, "protocol": "fixed", "environment": "fake",
            "metric": "latency", "variance": 1,
        }
        cases = {
            "perf-issue": ({"performance": FakePerformance(base_measurement, {**base_measurement, "value": 80})}, {}),
            "visual-parity": ({"visual": FakeVisualDriver(match=True)}, {"states": "ui"}),
            "runtime-forensics": ({"runtime_instrumentation": FakeRuntimeInstrumentation()}, {"authorized_instance": "fake-runtime"}),
        }
        grants = {"visual-parity": [{"action": "visual_render", "path": "ui"}],
                  "runtime-forensics": [{"action": "runtime_instrumentation",
                                         "path": "fake-runtime"}]}
        for name, (adapters, options) in cases.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                source, base = self._source_repo(root)
                compiled = compile_playbook(
                    name, catalog=Catalog(ROOT), methodology_catalog=MethodologyCatalog(ROOT),
                    request=f"simulate {name}", repository_path=str(source),
                    base_commit=base, runtime_options=options,
                )
                # Une capacité de profil ne suffit plus : l'action locale est autorisée
                # pour ce run (local_authority).
                compiled.program_spec[local_authority.SPEC_KEY] = grants.get(name, [])
                delegate = MechanicalTrapDelegate()
                admitted = AdmittedRunner(root)
                with SQLiteStore(root / "runtime.db") as store:
                    status = ProgramCoordinator(
                        store, runtime_root=root, executor=delegate, catalog=Catalog(ROOT),
                        profiles={"effects": self._effect_profile()}, adapters=adapters,
                        effect_approvals=("system_instrumentation",), runner_backend=admitted,
                    ).start(compiled.program_spec)
                self.assertEqual(status.run.state, RunState.FINISHED)

    @staticmethod
    def _source_repo(root):
        source = root / "source"
        source.mkdir()
        subprocess.run(["git", "-C", str(source), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(source), "config", "user.name", "Test User"], check=True)
        subprocess.run(["git", "-C", str(source), "config", "user.email", "user@example.test"], check=True)
        (source / "README.md").write_text("simulation\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(source), "add", "README.md"], check=True)
        subprocess.run(["git", "-C", str(source), "commit", "-q", "-m", "base"], check=True)
        base = subprocess.run(
            ["git", "-C", str(source), "rev-parse", "HEAD"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        return source, base

    @staticmethod
    def _effect_profile():
        return {
            "id": "effects", "adapter": "fake", "model": "fake",
            "family": "test", "auth_ref": "local", "options": {},
            "capabilities": {
                "read_workspace": "validated", "structured_output": "validated",
                "write_isolated_workspace": "validated", "execute_commands": "validated",
                "write_code": "validated", "review": "validated", "judge": "validated",
                "visual_driver": "validated", "system_instrumentation": "validated",
                "forge_read": "validated", "forge_write": "validated",
                "delivery_write": "validated",
            },
        }

    @staticmethod
    def _verified_source(store, root, base_commit):
        run = store.create_program_run({
            "workflow": "program.v2c", "base_commit": base_commit,
            "tasks": [{
                "id": "produce", "kind": "writer", "objective": "produce",
                "depends_on": [], "required": True,
            }],
        }, {})
        store.set_run_state(run.id, RunState.RUNNING)
        task = store.get_task_by_step(run.id, "produce")
        attempt = store.create_attempt(task.id)
        store.set_task_state(task.id, TaskState.RUNNING)
        store.set_attempt_state(attempt.id, AttemptState.RUNNING)
        artifact_path = root / f"{run.id}-artifact.bin"
        artifact_path.write_bytes(b"verified candidate")
        digest = hashlib.sha256(artifact_path.read_bytes()).hexdigest()
        artifact = store.record_artifact(
            run.id, ArtifactKind.SOURCE_SNAPSHOT, str(artifact_path),
            task_id=task.id, attempt_id=attempt.id,
            metadata={"sha256": digest, "base_commit": base_commit},
        )
        recipe = {"id": "local-check", "command": ["true"], "expect": "success"}
        verification = store.record_verification(
            run.id, VerificationKind.COMMAND, VerificationVerdict.PASSED,
            task_id=task.id, attempt_id=attempt.id,
            details={
                "artifact_id": artifact.id, "artifact_sha256": digest,
                "base_commit": base_commit, "recipe": recipe,
                "recipe_digest": recipe_digest([recipe]), "required": True,
            },
            require_authoritative_attempt=True,
        )
        evidence_path = root / f"{run.id}-evidence.json"
        evidence_path.write_text("{}\n", encoding="utf-8")
        store.record_artifact(
            run.id, ArtifactKind.EVIDENCE, str(evidence_path),
            task_id=task.id, attempt_id=attempt.id,
            metadata={
                "sha256": hashlib.sha256(evidence_path.read_bytes()).hexdigest(),
                "verification_id": verification.id,
            },
        )
        store.set_attempt_state(attempt.id, AttemptState.COMPLETED)
        store.set_task_state(task.id, TaskState.COMPLETED)
        store.set_run_state(run.id, RunState.FINISHED)
        return run, artifact, verification

    def test_perf_keeps_comparable_measurements_and_readonly_fallback(self):
        path = compile_runtime_path("perf-issue", request="optimise SQL")
        actions = [task["phase4_action"] for task in path.tasks]
        self.assertEqual(actions[0], "perf.baseline")
        self.assertIn("perf.measure_after", actions)
        self.assertIn("perf.correctness", actions)
        self.assertNotIn("perf.change", actions)
        self.assertEqual(path.contract["mode"], "readonly_recommendation")

    def test_perf_reports_gain_regression_and_no_data_without_false_success(self):
        base = {
            "value": 100, "protocol": "fixed", "environment": "fake",
            "metric": "latency", "variance": 2,
        }
        gain = Phase4ProgramExecutor.evaluate_performance(base, {**base, "value": 80})
        regression = Phase4ProgramExecutor.evaluate_performance(base, {**base, "value": 120})
        no_data = Phase4ProgramExecutor.evaluate_performance(base, None)
        incomparable = Phase4ProgramExecutor.evaluate_performance(
            base, {**base, "value": 80, "environment": "other"}
        )
        self.assertEqual(gain["status"], "improvement")
        self.assertEqual(regression["status"], "regression")
        self.assertEqual(no_data["status"], "insufficient_data")
        self.assertFalse(incomparable["gain_claimed"])

    def test_perf_outcomes_come_from_driver_measurements_end_to_end(self):
        before = {
            "value": 100, "protocol": "fixed", "environment": "fake",
            "metric": "latency", "variance": 2,
        }
        cases = (
            ({**before, "value": 80}, True, "improvement"),
            ({**before, "value": 120}, True, "regression"),
            ({**before, "value": 80, "environment": "other"}, True, "insufficient_data"),
            ({**before, "value": 80}, False, "regression"),
        )
        for after, correct, expected in cases:
            with self.subTest(expected=expected, correct=correct), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                source, base = self._source_repo(root)
                driver = FakePerformance(before, after, correct=correct)
                compiled = compile_playbook(
                    "perf-issue", catalog=Catalog(ROOT),
                    methodology_catalog=MethodologyCatalog(ROOT), request="measure performance",
                    repository_path=str(source), base_commit=base,
                )
                delegate = MechanicalTrapDelegate()
                with SQLiteStore(root / "runtime.db") as store:
                    status = ProgramCoordinator(
                        store, runtime_root=root, executor=delegate,
                        profiles={"effects": self._effect_profile()},
                        adapters={"performance": driver},
                        runner_backend=AdmittedRunner(root), catalog=Catalog(ROOT),
                    ).start(compiled.program_spec)
                    states = [
                        event.payload for event in store.list_events(status.run.id)
                        if event.event_type == "phase4.performance_state"
                    ]
                self.assertEqual(status.run.state, RunState.FINISHED)
                self.assertEqual(states[-1]["result"]["status"], expected)
                self.assertEqual(driver.calls, ["baseline", "measure_after", "correctness"])
                self.assertEqual(delegate.actions, ["perf.diagnose", "perf.hypothesis"])

    def test_hillclimb_compiles_the_cycle_program_of_the_autonomous_mode(self):
        # Un seul moteur : le programme à cycles, jugé par le protocole de mesure figé
        # (bout en bout dans tests/test_performance.py).
        path = compile_runtime_path("hillclimb", request="improve",
                                    options={"max_iterations": 2})
        self.assertEqual([task["id"] for task in path.tasks],
                         ["write-1", "cycle-1", "write-2", "cycle-2", "stop", "verify"])
        self.assertEqual({task["phase4_action"] for task in path.tasks},
                         {"autonomous.write", "autonomous.iteration", "autonomous.stop",
                          "autonomous.verify"})
        self.assertTrue(path.contract["keep_or_revert_required"])
        self.assertNotIn("finished", path.contract["stop_predicates"])
        self.assertTrue(path.tasks[-1]["bind_source_snapshots_only"])
        with self.assertRaises(RuntimeContractError):
            compile_runtime_path("hillclimb", request="x", options={"max_iterations": 10})

    def test_runtime_forensics_requires_identity_persists_capture_and_cleans_up(self):
        driver = FakeRuntimeInstrumentation()
        contract = compile_runtime_path(
            "runtime-forensics", request="inspect", options={"authorized_instance": "fake-runtime"}
        ).contract
        result = Phase4ProgramExecutor.run_runtime_forensics(driver, contract)
        self.assertEqual(result["identity"]["identity"], "fake-runtime")
        self.assertTrue(result["capture_persisted"])
        with self.assertRaisesRegex(RuntimeContractError, "unidentified"):
            Phase4ProgramExecutor.run_runtime_forensics(driver, {**contract, "authorized_instance": None})

    def test_visual_driver_mismatch_does_not_mutate_baseline(self):
        driver = FakeVisualDriver(match=False)
        original = driver.baseline
        result = Phase4ProgramExecutor.run_visual(driver, {"baseline": "locked"})
        self.assertFalse(result["match"])
        self.assertEqual(driver.baseline, original)
        self.assertEqual(driver.calls[-1], "cleanup")

    def test_visual_without_driver_blocks_honestly(self):
        path = compile_runtime_path("visual-parity", request="compare UI")
        executor = Phase4ProgramExecutor(Delegate(), adapters={})
        task = type("Task", (), {"metadata": path.tasks[0], "step": "launch", "kind": "integration"})()
        run = type("Run", (), {"id": "run", "spec": {"phase4_contract": path.contract}})()
        attempt = type("Attempt", (), {"id": "attempt"})()
        outcome = executor.execute(run, task, attempt)
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.reason, "visual_driver_unavailable")

    def test_visual_outcomes_are_mechanical_end_to_end(self):
        for driver, expected_state, expected_reason in (
            (FakeVisualDriver(match=True), RunState.FINISHED, None),
            (FakeVisualDriver(match=False), RunState.BLOCKED, "visual_mismatch"),
            (FakeVisualDriver(match=True, healthy=False), RunState.BLOCKED, "visual_driver_unhealthy"),
        ):
            with self.subTest(match=driver.match, healthy=driver.healthy), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                source, base = self._source_repo(root)
                compiled = compile_playbook(
                    "visual-parity", catalog=Catalog(ROOT),
                    methodology_catalog=MethodologyCatalog(ROOT), request="compare UI",
                    repository_path=str(source), base_commit=base,
                    runtime_options={"states": "ui"},
                )
                compiled.program_spec[local_authority.SPEC_KEY] = [
                    {"action": "visual_render", "path": "ui"}]
                delegate = MechanicalTrapDelegate()
                with SQLiteStore(root / "runtime.db") as store:
                    status = ProgramCoordinator(
                        store, runtime_root=root, executor=delegate,
                        profiles={"effects": self._effect_profile()},
                        adapters={"visual": driver}, runner_backend=AdmittedRunner(root),
                        catalog=Catalog(ROOT),
                    ).start(compiled.program_spec)
                    failures = [
                        event.payload.get("reason") for event in store.list_events(status.run.id)
                        if event.event_type == "task.failed"
                    ]
                self.assertEqual(status.run.state, expected_state)
                self.assertEqual(delegate.actions, [])
                self.assertEqual(driver.calls[-1], "cleanup")
                if expected_reason:
                    self.assertIn(expected_reason, failures)

    def test_skill_authoring_is_candidate_only_and_requires_promotion_approval(self):
        path = compile_runtime_path("authoring-a-skill", request="author a skill")
        self.assertFalse(path.contract["auto_activate"])
        self.assertTrue(path.contract["promotion_requires_approval"])
        self.assertIn("permissions", path.contract["skill_spec_fields"])
        self.assertIn("tests", path.contract["skill_spec_fields"])

    def test_multiphase_compiles_dependencies_and_revision_invalidation(self):
        path = compile_runtime_path(
            "multi-phase-plan",
            request="plan",
            options={"phases": [
                {"id": "design", "depends_on": []},
                {"id": "build", "depends_on": ["design"]},
                {"id": "verify", "depends_on": ["build"]},
            ]},
        )
        self.assertEqual(path.tasks[1]["depends_on"], ["design"])
        affected = path.invalidate_for_revision({"design"})
        self.assertEqual(affected, {"design", "build", "verify"})

    def test_orchestrate_frontier_context_relay_and_resume_use_program_coordinator(self):
        path = compile_runtime_path(
            "orchestrate",
            request="coordinate",
            options={"units": [
                {"id": "a", "depends_on": []},
                {"id": "b", "depends_on": ["a"]},
            ]},
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with SQLiteStore(root / "runtime.db") as store:
                run = store.create_program_run({"workflow": "program.v2c", "tasks": path.tasks}, {})
                self.assertEqual(compute_frontier(store, run.id).runnable, ("a",))
                status = ProgramCoordinator(store, runtime_root=root, executor=Delegate()).resume(run.id)
                self.assertEqual(status.run.state.value, "finished")
                self.assertEqual(status.frontier.completed, ("a", "b"))
        self.assertEqual(path.tasks[1]["context_relay"], ["artifact", "context", "evidence", "version"])

    def test_autonomous_run_compiles_bounded_cycles_then_stop_then_verify(self):
        # Le moteur est couvert de bout en bout par tests/test_autonomous.py.
        path = compile_runtime_path(
            "autonomous-run", request="work autonomously", options={"max_iterations": 3})
        ids = [task["id"] for task in path.tasks]
        self.assertEqual(ids, ["write-1", "cycle-1", "write-2", "cycle-2", "write-3",
                               "cycle-3", "stop", "verify"])
        self.assertEqual(path.contract["max_iterations"], 3)
        self.assertIn("budget_exhausted", path.contract["stop_predicates"])
        self.assertIn("no_progress", path.contract["stop_predicates"])
        terminal = [task["id"] for task in path.tasks if task.get("phase4_terminal")]
        self.assertEqual(terminal, ["stop"])
        self.assertFalse(path.tasks[0]["required"])
        self.assertEqual(path.tasks[1]["soft_dependencies"], ["write-1"])
        with self.assertRaises(RuntimeContractError):
            compile_runtime_path("autonomous-run", request="x", options={"max_iterations": 10})

    def test_autopilot_stack_has_one_topology_owner_and_descendant_invalidation(self):
        path = compile_runtime_path(
            "autopilot-stack", request="stack", options={"units": ["a", "b", "c"]}
        )
        self.assertEqual(path.contract["topology_managers"], 1)
        self.assertEqual(path.tasks[1]["depends_on"], ["a"])
        self.assertEqual(
            path.invalidate_for_revision({"b"}),
            {"b", "verify-b", "c", "verify-c", "integrate", "review"},
        )
        self.assertFalse(path.contract["implicit_remote_rebase_or_push"])

    def test_autopilot_full_uses_isolated_owners_and_independent_verdicts(self):
        path = compile_runtime_path(
            "autopilot-full", request="parallel", options={"units": ["a", "b"]}
        )
        writers = [task for task in path.tasks if task["phase4_action"] == "full.implement"]
        reviews = [task for task in path.tasks if task["phase4_action"] == "full.verify"]
        self.assertEqual(len({task["owner"] for task in writers}), 2)
        self.assertTrue(all(task["owner"] != task["verifier"] for task in reviews))

    def test_cleanup_is_dry_run_owned_and_idempotent(self):
        path = compile_runtime_path("worktree-cleanup", request="cleanup")
        self.assertTrue(path.contract["dry_run"])
        self.assertTrue(path.contract["idempotent"])
        self.assertIn("unknown_identity", path.contract["never_delete"])
        records = [
            {"path": "/owned-stale", "owned_by_potato": True, "classification": "stale", "identity_known": True},
            {"path": "/active", "owned_by_potato": True, "classification": "active", "identity_known": True},
            {"path": "/foreign", "owned_by_potato": False, "classification": "stale", "identity_known": True},
            {"path": "/recovery", "owned_by_potato": True, "classification": "stale", "identity_known": True, "recovery_required": True},
        ]
        first = Phase4ProgramExecutor.cleanup_plan(records)
        second = Phase4ProgramExecutor.cleanup_plan(records)
        self.assertEqual(first, second)
        self.assertEqual(first["eligible"], ["/owned-stale"])
        self.assertEqual(set(first["retained"]), {"/active", "/foreign", "/recovery"})

    def test_authorized_cleanup_uses_owned_writer_workspace_primitive_idempotently(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "workspaces" / "run-1" / "attempt-1"
            target.mkdir(parents=True)
            (target / "owned.txt").write_text("owned", encoding="utf-8")
            records = [{
                "path": str(target), "owned_by_potato": True,
                "classification": "stale", "identity_known": True,
                "run_id": "run-1", "attempt_id": "attempt-1",
                "source_path": str(root / "source"), "base_commit": "base",
            }]
            first = Phase4ProgramExecutor.apply_cleanup(records, root)
            second = Phase4ProgramExecutor.apply_cleanup(records, root)
            self.assertEqual(first["removed"], [str(target.resolve())])
            self.assertEqual(second["removed"], [])

    def test_git_effect_recovery_does_not_reapply_confirmed_receipt(self):
        class Topology:
            def __init__(self):
                self.calls = 0
                self.receipt = None

            def find_receipt(self, context):
                return self.receipt

            def apply(self, context):
                self.calls += 1
                self.receipt = {"receipt": "git-effect-1"}
                return self.receipt

        adapter = Topology()
        one = Phase4ProgramExecutor.apply_once(adapter, {"effect": "integrate"})
        two = Phase4ProgramExecutor.apply_once(adapter, {"effect": "integrate"})
        self.assertEqual(one, two)
        self.assertEqual(adapter.calls, 1)

    def test_opening_pr_reconciles_before_create_and_prevents_duplicate(self):
        forge = FakeForge()
        contract = compile_runtime_path("opening-a-pr", request="open PR").contract
        context = {"artifact": "sha", "target": "main"}
        first = Phase4ProgramExecutor.reconcile_pr(forge, contract, context)
        second = Phase4ProgramExecutor.reconcile_pr(forge, contract, context)
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(forge.created, 1)

    def test_opening_pr_requires_real_authoritative_evidence_end_to_end(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, base = self._source_repo(root)
            forge = FakeForge()
            with SQLiteStore(root / "runtime.db") as store:
                source_run, artifact, verification = self._verified_source(store, root, base)
                options = {
                    "verified_artifact": artifact.id, "verification_id": verification.id,
                    "source_run_id": source_run.id, "expected_base_commit": base,
                    "target": "main",
                }
                compiled = compile_playbook(
                    "opening-a-pr", catalog=Catalog(ROOT),
                    methodology_catalog=MethodologyCatalog(ROOT), request="open PR",
                    repository_path=str(source), base_commit=base, runtime_options=options,
                )
                status = ProgramCoordinator(
                    store, runtime_root=root, executor=MechanicalTrapDelegate(),
                    profiles={"effects": self._effect_profile()}, adapters={"forge": forge},
                    effect_approvals=("forge_write",), runner_backend=AdmittedRunner(root),
                    catalog=Catalog(ROOT),
                ).start(compiled.program_spec)
                repeated = ProgramCoordinator(
                    store, runtime_root=root, executor=MechanicalTrapDelegate(),
                    profiles={"effects": self._effect_profile()}, adapters={"forge": forge},
                    effect_approvals=("forge_write",), runner_backend=AdmittedRunner(root),
                    catalog=Catalog(ROOT),
                ).start(compiled.program_spec)
            self.assertEqual(status.run.state, RunState.FINISHED)
            self.assertEqual(repeated.run.state, RunState.FINISHED)
            self.assertEqual(forge.created, 1)

    def test_hostile_pr_verified_boolean_without_evidence_is_blocked(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, base = self._source_repo(root)
            compiled = compile_playbook(
                "opening-a-pr", catalog=Catalog(ROOT),
                methodology_catalog=MethodologyCatalog(ROOT), request="open PR",
                repository_path=str(source), base_commit=base,
                runtime_options={"verified_artifact": True, "target": "main"},
            )
            forge = FakeForge()
            with SQLiteStore(root / "runtime.db") as store:
                status = ProgramCoordinator(
                    store, runtime_root=root, executor=MechanicalTrapDelegate(),
                    profiles={"effects": self._effect_profile()}, adapters={"forge": forge},
                    effect_approvals=("forge_write",), catalog=Catalog(ROOT),
                ).start(compiled.program_spec)
            self.assertEqual(status.run.state, RunState.BLOCKED)
            self.assertEqual(forge.created, 0)

    def test_babysit_detects_sha_change_and_is_bounded(self):
        forge = FakeForge()
        forge.states = [
            {"head_sha": "sha-1", "checks": "pending", "reviews": "pending", "conflicts": False},
            {"head_sha": "sha-2", "checks": "passed", "reviews": "approved", "conflicts": False},
        ]
        result = Phase4ProgramExecutor.babysit(forge, {"max_cycles": 3}, {"head_sha": "sha-1"})
        self.assertEqual(result["status"], "merge_ready")
        self.assertEqual(result["invalidated_sha"], "sha-1")
        self.assertLessEqual(result["cycles"], 3)

    def test_shipping_requires_fresh_evidence_authority_and_receipt(self):
        class Delivery:
            def __init__(self):
                self.calls = 0
                self.receipt = None

            def find_receipt(self, context):
                return self.receipt

            def deliver(self, context):
                self.calls += 1
                self.receipt = {"receipt": "delivered-1"}
                return self.receipt

        adapter = Delivery()
        contract = compile_runtime_path("shipping", request="ship").contract
        context = {"artifact": "sha", "target": "main", "fresh_evidence": True, "authorized": True}
        one = Phase4ProgramExecutor.ship(adapter, contract, context)
        two = Phase4ProgramExecutor.ship(adapter, contract, context)
        self.assertEqual(one, two)
        self.assertEqual(adapter.calls, 1)
        with self.assertRaises(RuntimeContractError):
            Phase4ProgramExecutor.ship(adapter, contract, {**context, "authorized": False})

    def test_shipping_uses_real_fresh_evidence_and_rejects_fresh_boolean(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, base = self._source_repo(root)
            delivery = FakeDelivery()
            with SQLiteStore(root / "runtime.db") as store:
                source_run, artifact, verification = self._verified_source(store, root, base)
                valid = compile_playbook(
                    "shipping", catalog=Catalog(ROOT),
                    methodology_catalog=MethodologyCatalog(ROOT), request="ship",
                    repository_path=str(source), base_commit=base,
                    runtime_options={
                        "verified_artifact": artifact.id,
                        "verification_id": verification.id,
                        "source_run_id": source_run.id,
                        "expected_base_commit": base,
                        "target": "release",
                    },
                )
                status = ProgramCoordinator(
                    store, runtime_root=root, executor=MechanicalTrapDelegate(),
                    profiles={"effects": self._effect_profile()},
                    adapters={"delivery": delivery},
                    effect_approvals=("delivery_write",), runner_backend=AdmittedRunner(root),
                    catalog=Catalog(ROOT),
                ).start(valid.program_spec)
                repeated = ProgramCoordinator(
                    store, runtime_root=root, executor=MechanicalTrapDelegate(),
                    profiles={"effects": self._effect_profile()},
                    adapters={"delivery": delivery},
                    effect_approvals=("delivery_write",), runner_backend=AdmittedRunner(root),
                    catalog=Catalog(ROOT),
                ).start(valid.program_spec)
                hostile = compile_playbook(
                    "shipping", catalog=Catalog(ROOT),
                    methodology_catalog=MethodologyCatalog(ROOT), request="ship hostile",
                    repository_path=str(source), base_commit=base,
                    runtime_options={
                        "verified_artifact": True, "fresh_verification": True,
                        "target": "release",
                    },
                )
                hostile_status = ProgramCoordinator(
                    store, runtime_root=root, executor=MechanicalTrapDelegate(),
                    profiles={"effects": self._effect_profile()},
                    adapters={"delivery": FakeDelivery()},
                    effect_approvals=("delivery_write",), catalog=Catalog(ROOT),
                ).start(hostile.program_spec)
            self.assertEqual(status.run.state, RunState.FINISHED)
            self.assertEqual(repeated.run.state, RunState.FINISHED)
            self.assertEqual(delivery.receipt, {"receipt": "delivery-1"})
            self.assertEqual(delivery.deliveries, 1)
            self.assertEqual(hostile_status.run.state, RunState.BLOCKED)

    def test_external_effect_authority_requires_capability_and_approval(self):
        authority = EffectAuthority()
        profile = {
            "id": "effect", "adapter": "fake", "model": "fake", "family": "test",
            "auth_ref": "local", "options": {},
            "capabilities": {"forge_write": "validated"},
        }
        with self.assertRaises(RuntimeContractError):
            authority.authorize(profile, "forge_write", approvals=set())
        self.assertEqual(
            authority.authorize(profile, "forge_write", approvals={"forge_write"}),
            frozenset({"forge_write"}),
        )

    def test_external_adapter_uses_admission_token_and_governor_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            profile = {
                "id": "effect", "adapter": "fake", "model": "fake", "family": "test",
                "auth_ref": "local", "options": {},
                "capabilities": {"forge_write": "validated"},
            }
            admitted = AdmittedRunner(root)
            executor = Phase4ProgramExecutor(
                Delegate(),
                profiles={"effect": profile},
                approvals=("forge_write",),
                runner_backend=admitted,
                runtime_root=root,
            )
            result = executor._adapter_call(
                "forge_write",
                lambda: {"receipt": "fake"},
                {"run_id": "run-1", "attempt_id": "attempt-1", "task_id": "task-1"},
                approval_required=True,
            )
            self.assertEqual(result, {"receipt": "fake"})
            with closing(sqlite3.connect(root / "governor.db")) as connection:
                reservation = connection.execute(
                    "SELECT state, class, profile_id FROM reservations"
                ).fetchone()
            self.assertEqual(reservation, ("committed", "work", "effect"))


if __name__ == "__main__":
    unittest.main()
