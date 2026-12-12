import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit
import copy
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

import potato
import runner as runner_module
from models import ArtifactKind, AttemptState, TaskState
from models import VerificationKind, VerificationVerdict
from program import (
    ProgramCoordinator,
    ProgramTaskOutcome,
    artifact_lineage_is_current,
    compute_frontier,
    verification_is_applicable,
)
from routing import IntelligenceExecutor, IntelligenceRouter, RunnerAgentBackend
from runner import ExecutionContext, RunnerInvocation, RunnerResult
from runtime import WriterRuntime
from store import RelationshipIntegrityError, SQLiteStore
from verify import OfficialVerifier, recipe_digest


def git(repo, *args):
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


class SuccessfulAgents:
    def __init__(self, mutate_workspace=False):
        self.mutate_workspace = mutate_workspace

    def execute(self, profile, prompt, workspace):
        if self.mutate_workspace:
            (workspace / "agent-write.txt").write_text("isolated\n")
        if '"output_contract"' in prompt and "candidate_A" in prompt:
            output = json.dumps({"verdict": "candidate_A", "reason": "evidence"})
        else:
            output = f"analysis by {profile['id']}"
        return RunnerResult("completed", output, 0, None, None, {})


class CompletedExecutor:
    def execute(self, run, task, attempt):
        return ProgramTaskOutcome("completed", output=f"done:{task.step}")


class WritingRunner:
    def describe(self, profile):
        return {"adapter": profile["adapter"]}

    def start(self, invocation, execution_context):
        (execution_context.workspace / "app.py").write_text("changed\n")
        return object()

    def poll(self, handle):
        return RunnerResult("completed", "done", 0, None, None, {})

    def stop(self, handle, force=False):
        return self.poll(handle)


class ArenaControlAgents:
    def __init__(self, verdict="none_acceptable", judge_available=True):
        self.verdict = verdict
        self.judge_available = judge_available
        self.candidate_a_profiles = []

    def execute(self, profile, prompt, workspace):
        if "candidate_A" in prompt and "candidates_untrusted_data" in prompt:
            for profile_id in ("claude-default", "codex-default", "grok-default"):
                if f'"candidate_A": "proposal:{profile_id}"' in prompt:
                    self.candidate_a_profiles.append(profile_id)
            if not self.judge_available:
                return RunnerResult(
                    "failed", None, 75, "provider_unavailable", None, {}
                )
            return RunnerResult(
                "completed",
                json.dumps({"verdict": self.verdict, "reason": "controlled"}),
                0,
                None,
                None,
                {},
            )
        return RunnerResult(
            "completed", f"proposal:{profile['id']}", 0, None, None, {}
        )


class CountingRunner:
    def __init__(self):
        self.active = 0
        self.max_active = 0
        self.lock = threading.Lock()

    def start(self, invocation, execution_context):
        handle = {"deadline": time.monotonic() + 0.03, "finished": False}
        with self.lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        return handle

    def poll(self, handle):
        if time.monotonic() < handle["deadline"]:
            return RunnerResult("running", None, None, None, None, {})
        if not handle["finished"]:
            with self.lock:
                self.active -= 1
            handle["finished"] = True
        return RunnerResult("completed", "ok", 0, None, None, {})

    def stop(self, handle, force=False):
        handle["deadline"] = 0
        return self.poll(handle)


class CrossCuttingHardeningTests(unittest.TestCase):
    def test_nested_execution_pools_share_one_global_limit_of_four(self):
        runner = CountingRunner()
        backend = RunnerAgentBackend(runner_backend=runner, timeout_seconds=1)
        profile = copy.deepcopy(potato.CONFIG["profiles"]["codex-default"])

        def nested_group(_):
            with ThreadPoolExecutor(max_workers=4) as inner:
                return list(
                    inner.map(
                        lambda __: backend.execute(profile, "inspect", Path(".")),
                        range(4),
                    )
                )

        with ThreadPoolExecutor(max_workers=4) as outer:
            groups = list(outer.map(nested_group, range(4)))

        self.assertEqual(sum(map(len, groups)), 16)
        self.assertEqual(runner.max_active, 4)

    def test_late_attempt_cannot_commit_a_canonical_artifact(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with SQLiteStore(root / "runtime.db") as store:
                run = store.create_run({"request": "fix"}, {})
                task = store.get_task_by_step(run.id, "implement")
                old_attempt = store.create_attempt(task.id)
                store.set_task_state(task.id, TaskState.RUNNING)
                store.set_attempt_state(old_attempt.id, AttemptState.RUNNING)
                store.set_attempt_state(old_attempt.id, AttemptState.INTERRUPTED)
                current_attempt = store.create_attempt(task.id)
                payload = root / "candidate.zip"
                payload.write_bytes(b"late candidate")

                with self.assertRaises(RelationshipIntegrityError):
                    store.record_artifact(
                        run.id,
                        ArtifactKind.SOURCE_SNAPSHOT,
                        str(payload),
                        task_id=task.id,
                        attempt_id=old_attempt.id,
                        metadata={
                            "sha256": hashlib.sha256(payload.read_bytes()).hexdigest()
                        },
                        require_authoritative_attempt=True,
                    )
                with self.assertRaises(RelationshipIntegrityError):
                    store.record_verification(
                        run.id,
                        VerificationKind.COMMAND,
                        VerificationVerdict.PASSED,
                        task_id=task.id,
                        attempt_id=old_attempt.id,
                        details={"reason": "late result"},
                        require_authoritative_attempt=True,
                    )

                self.assertEqual(store.list_artifacts(run.id), [])
                self.assertEqual(
                    store.get_latest_attempt(task.id).id,
                    current_attempt.id,
                )

    def test_solo_and_arena_readonly_are_traced_and_cannot_write_human_checkout(self):
        profiles = copy.deepcopy(potato.CONFIG["profiles"])
        router = IntelligenceRouter(profiles)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            human = root / "human"
            human.mkdir()
            (human / "source.txt").write_text("human\n")
            runtime_root = root / "runtime"
            agents = SuccessfulAgents(mutate_workspace=True)
            executor = IntelligenceExecutor(
                profiles,
                agent_backend=agents,
                runtime_root=runtime_root,
            )

            solo = router.plan("analyse ce module", workspace=human)
            arena = router.plan(
                "compare des approches d'architecture contestées",
                workspace=human,
            )
            self.assertEqual(executor.execute(solo, "analyse", human).status, "completed")
            self.assertEqual(executor.execute(arena, "compare", human).status, "completed")

            self.assertEqual((human / "source.txt").read_text(), "human\n")
            self.assertFalse((human / "agent-write.txt").exists())
            readonly_root = runtime_root / "readonly"
            self.assertFalse(readonly_root.exists() and any(readonly_root.iterdir()))
            with SQLiteStore(runtime_root / "intelligence.db") as store:
                run_ids = [
                    row["id"]
                    for row in store.connection.execute(
                        "SELECT id FROM runs ORDER BY created_at"
                    ).fetchall()
                ]
                self.assertEqual(len(run_ids), 4)  # solo + 2 candidats + judge
                for run_id in run_ids:
                    tasks = store.list_tasks(run_id)
                    attempts = store.list_attempts(tasks[0].id)
                    artifacts = store.list_artifacts(run_id)
                    verifications = store.list_verifications(run_id)
                    self.assertEqual(len(attempts), 1)
                    self.assertEqual(attempts[0].state, AttemptState.COMPLETED)
                    self.assertEqual(len(artifacts), 1)
                    self.assertEqual(len(verifications), 1)
                    self.assertEqual(verifications[0].kind, VerificationKind.POLICY)
                    self.assertEqual(
                        verifications[0].details["artifact_id"], artifacts[0].id
                    )
                    self.assertFalse(verifications[0].details["business_evidence"])

    def test_replacing_an_upstream_artifact_stales_descendants_and_their_proof(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with SQLiteStore(root / "runtime.db") as store:
                coordinator = ProgramCoordinator(
                    store,
                    runtime_root=root / "runtime",
                    executor=CompletedExecutor(),
                )
                run_record = store.create_program_run(
                    {
                        "workflow": "program.v2c",
                        "request": "lineage",
                        "base_commit": "base-1",
                        "tasks": [
                            {"id": "A", "kind": "agent_readonly", "objective": "A", "depends_on": []},
                            {"id": "B", "kind": "agent_readonly", "objective": "B", "depends_on": ["A"]},
                            {"id": "D", "kind": "agent_readonly", "objective": "D", "depends_on": ["B"]},
                        ],
                    },
                    {},
                )
                status = coordinator.resume(run_record.id)
                run = status.run
                task_a = store.get_task_by_step(run.id, "A")
                task_b = store.get_task_by_step(run.id, "B")
                attempt_a = store.get_latest_attempt(task_a.id)
                attempt_b = store.get_latest_attempt(task_b.id)
                artifact_a = next(
                    artifact for artifact in store.list_artifacts(run.id)
                    if artifact.task_id == task_a.id
                )
                artifact_b = next(
                    artifact for artifact in store.list_artifacts(run.id)
                    if artifact.task_id == task_b.id
                )
                recipe = {"id": "lineage", "command": ["true"], "expect": "success"}
                verification = store.record_verification(
                    run.id,
                    VerificationKind.COMMAND,
                    VerificationVerdict.PASSED,
                    task_id=task_b.id,
                    attempt_id=attempt_b.id,
                    details={
                        "artifact_id": artifact_b.id,
                        "artifact_sha256": artifact_b.metadata["sha256"],
                        "producer_attempt_id": attempt_b.id,
                        "base_commit": "base-1",
                        "recipe": recipe,
                        "recipe_digest": recipe_digest([recipe]),
                        "input_lineage_digest": artifact_b.metadata["input_lineage_digest"],
                    },
                )
                evidence = root / "evidence.json"
                evidence.write_text("{}\n")
                store.record_artifact(
                    run.id,
                    ArtifactKind.EVIDENCE,
                    str(evidence),
                    task_id=task_b.id,
                    attempt_id=attempt_b.id,
                    metadata={
                        "sha256": hashlib.sha256(evidence.read_bytes()).hexdigest(),
                        "verification_id": verification.id,
                    },
                )
                self.assertTrue(
                    verification_is_applicable(
                        store, verification, artifact_b, recipe, "base-1"
                    )
                )

                replacement_path = root / "replacement.json"
                replacement_path.write_text('{"replacement":true}\n')
                replacement = store.record_artifact(
                    run.id,
                    ArtifactKind.REPORT,
                    str(replacement_path),
                    task_id=task_a.id,
                    attempt_id=attempt_a.id,
                    metadata={
                        "sha256": hashlib.sha256(replacement_path.read_bytes()).hexdigest(),
                        "role": artifact_a.metadata["role"],
                        "base_commit": "base-1",
                        "input_artifacts": [],
                        "input_lineage_digest": artifact_a.metadata["input_lineage_digest"],
                    },
                )

                self.assertFalse(artifact_lineage_is_current(store, artifact_a, "base-1"))
                self.assertTrue(artifact_lineage_is_current(store, replacement, "base-1"))
                self.assertFalse(
                    verification_is_applicable(
                        store, verification, artifact_b, recipe, "base-1"
                    )
                )
                frontier = compute_frontier(store, run.id)
                self.assertEqual(set(frontier.stale), {"B", "D"})
                self.assertEqual(frontier.ready_to_integrate, ())

    def test_official_commands_isolate_secrets_cache_and_ports(self):
        from admission import CommandAdmission

        command = [
            sys.executable,
            "-c",
            (
                "import os,time; from pathlib import Path; "
                "assert 'POTATO_AUDIT_SECRET' not in os.environ; "
                "assert 'CODEX_HOME' not in os.environ; "
                "assert 'OPENAI_API_KEY' not in os.environ; "
                "assert 'ANTHROPIC_API_KEY' not in os.environ; "
                "assert 'GROK_API_KEY' not in os.environ; "
                "assert 'AWS_SECRET_ACCESS_KEY' not in os.environ; "
                "cache=Path(os.environ['XDG_CACHE_HOME'])/'marker'; "
                "assert not cache.exists(); cache.write_text('x'); "
                "assert int(os.environ['POTATO_PORT']) > 0; "
                "print(os.environ['HOME'], os.environ['POTATO_PORT'], '1 passed'); time.sleep(.05)"
            ),
        ]
        recipe = {"id": "isolated", "command": command, "expect": "success"}

        def execute(index):
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                with SQLiteStore(root / "store.db") as store:
                    run = store.create_run({"request": "environment test"}, {})
                    task = store.list_tasks(run.id)[0]
                    attempt = store.create_attempt(task.id)
                    verifier = OfficialVerifier(
                        store, root, command_admission=CommandAdmission(root)
                    )
                    return verifier._run_command(
                        run.id, task.id, attempt.id, Path("."), "check", recipe
                    )

        with mock.patch.dict(os.environ, {
            "POTATO_AUDIT_SECRET": "must-not-leak", "CODEX_HOME": "/real/codex",
            "OPENAI_API_KEY": "fake", "ANTHROPIC_API_KEY": "fake",
            "GROK_API_KEY": "fake", "AWS_SECRET_ACCESS_KEY": "fake",
        }):
            with ThreadPoolExecutor(max_workers=2) as pool:
                outcomes = list(pool.map(execute, range(2)))

        self.assertTrue(all(item[0] is VerificationVerdict.PASSED for item in outcomes))
        homes_and_ports = [item[2].split()[:2] for item in outcomes]
        self.assertEqual(len({item[0] for item in homes_and_ports}), 2)
        self.assertEqual(len({item[1] for item in homes_and_ports}), 2)
        self.assertTrue(all(not Path(item[0]).exists() for item in homes_and_ports))

    def test_freeze_and_sqlite_commit_crashes_never_publish_a_canonical_artifact(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            source.mkdir()
            git(source, "init", "-q")
            git(source, "config", "user.name", "Test User")
            git(source, "config", "user.email", "user@example.test")
            (source / "app.py").write_text("base\n")
            git(source, "add", "app.py")
            git(source, "commit", "-q", "-m", "base")
            base = git(source, "rev-parse", "HEAD")
            profile = copy.deepcopy(potato.CONFIG["profiles"]["codex-default"])

            for failure in ("freeze", "sqlite"):
                with self.subTest(failure=failure):
                    with SQLiteStore(root / f"{failure}.db") as store:
                        run = store.create_run({"request": failure}, {})
                        task = store.get_task_by_step(run.id, "implement")
                        if failure == "sqlite":
                            store.connection.execute(
                                """
                                CREATE TRIGGER reject_policy_verification
                                BEFORE INSERT ON verifications
                                WHEN NEW.kind = 'policy'
                                BEGIN SELECT RAISE(ABORT, 'simulated sqlite crash'); END
                                """
                            )
                        runtime = WriterRuntime(
                            store=store,
                            profiles={profile["id"]: profile},
                            runtime_root=root / f"runtime-{failure}",
                            runner_backend=WritingRunner(),
                            poll_interval=0,
                        )
                        context = (
                            mock.patch("runtime.freeze_candidate", side_effect=OSError("freeze crash"))
                            if failure == "freeze"
                            else mock.patch("runtime.freeze_candidate", wraps=__import__("runtime").freeze_candidate)
                        )
                        with context, self.assertRaises((OSError, sqlite3.IntegrityError)):
                            runtime.run_writer(
                                run_id=run.id,
                                task_id=task.id,
                                profile_id=profile["id"],
                                prompt="change",
                                source_repo=source,
                                base_commit=base,
                                change_scope=["app.py"],
                                timeout_seconds=1,
                            )

                        self.assertEqual(store.list_artifacts(run.id), [])
                        self.assertEqual(store.list_verifications(run.id), [])
                        self.assertEqual(
                            store.get_latest_attempt(task.id).state,
                            AttemptState.FAILED,
                        )
                        self.assertEqual(store.get_task(task.id).state, TaskState.BLOCKED)
                        self.assertEqual((source / "app.py").read_text(), "base\n")

    def test_arena_control_failures_never_create_a_winner_or_business_proof(self):
        profiles = copy.deepcopy(potato.CONFIG["profiles"])
        plan = IntelligenceRouter(profiles).plan(
            "compare des approches d'architecture contestées",
            workspace=".",
        )
        with tempfile.TemporaryDirectory() as temporary:
            none_result = IntelligenceExecutor(
                profiles,
                agent_backend=ArenaControlAgents("none_acceptable"),
                runtime_root=Path(temporary) / "none",
            ).execute(plan, "contradictory candidates", Path("."), seed=0)
            unavailable_result = IntelligenceExecutor(
                profiles,
                agent_backend=ArenaControlAgents(judge_available=False),
                runtime_root=Path(temporary) / "unavailable",
            ).execute(plan, "judge unavailable", Path("."), seed=0)

            self.assertEqual(none_result.judge_verdict, "none_acceptable")
            self.assertIsNone(none_result.winner)
            self.assertEqual(
                unavailable_result.judge_verdict,
                "insufficient_evidence",
            )
            self.assertIsNone(unavailable_result.winner)
            self.assertIsNone(unavailable_result.artifact)
            with SQLiteStore(Path(temporary) / "none" / "intelligence.db") as store:
                verifications = store.connection.execute(
                    "SELECT details_json FROM verifications"
                ).fetchall()
                self.assertTrue(verifications)
                self.assertTrue(
                    all(
                        json.loads(row["details_json"])["business_evidence"] is False
                        for row in verifications
                    )
                )

    def test_arena_seed_can_reverse_neutral_candidate_order(self):
        profiles = copy.deepcopy(potato.CONFIG["profiles"])
        plan = IntelligenceRouter(profiles).plan(
            "compare des approches d'architecture contestées",
            workspace=".",
        )
        agents = ArenaControlAgents("tie")
        with tempfile.TemporaryDirectory() as temporary:
            executor = IntelligenceExecutor(
                profiles,
                agent_backend=agents,
                runtime_root=temporary,
            )
            for seed in range(8):
                result = executor.execute(plan, "compare", Path("."), seed=seed)
                self.assertEqual(result.judge_verdict, "tie")

        self.assertEqual(set(agents.candidate_a_profiles), set(plan.team.candidates))

    def test_direct_runner_write_is_refused_before_any_process_starts(self):
        with mock.patch.object(runner_module, "start") as start:
            with self.assertRaises(SystemExit):
                runner_module.run_agent("codex", "change", ".", "write_workspace")
        start.assert_not_called()

    def test_cross_run_lineage_and_evidence_references_are_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with SQLiteStore(root / "runtime.db") as store:
                first = store.create_run({"request": "first"}, {})
                second = store.create_run({"request": "second"}, {})
                first_task = store.get_task_by_step(first.id, "check")
                second_task = store.get_task_by_step(second.id, "check")
                first_attempt = store.create_attempt(first_task.id)
                second_attempt = store.create_attempt(second_task.id)
                payload = root / "report.json"
                payload.write_text("{}\n")
                digest = hashlib.sha256(payload.read_bytes()).hexdigest()
                upstream = store.record_artifact(
                    first.id,
                    ArtifactKind.REPORT,
                    str(payload),
                    task_id=first_task.id,
                    attempt_id=first_attempt.id,
                    metadata={"sha256": digest, "role": "report", "input_artifacts": []},
                )
                verification = store.record_verification(
                    first.id,
                    VerificationKind.POLICY,
                    VerificationVerdict.PASSED,
                    task_id=first_task.id,
                    attempt_id=first_attempt.id,
                )

                with self.assertRaises(RelationshipIntegrityError):
                    store.record_artifact(
                        second.id,
                        ArtifactKind.REPORT,
                        str(payload),
                        task_id=second_task.id,
                        attempt_id=second_attempt.id,
                        metadata={
                            "sha256": digest,
                            "role": "derived",
                            "input_artifacts": [
                                {
                                    "artifact_id": upstream.id,
                                    "producer_attempt_id": upstream.attempt_id,
                                    "sha256": digest,
                                }
                            ],
                        },
                    )
                with self.assertRaises(RelationshipIntegrityError):
                    store.record_artifact(
                        second.id,
                        ArtifactKind.EVIDENCE,
                        str(payload),
                        task_id=second_task.id,
                        attempt_id=second_attempt.id,
                        metadata={
                            "sha256": digest,
                            "verification_id": verification.id,
                        },
                    )

    def test_all_agent_adapters_receive_sanitized_distinct_caches(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            environments = []
            with mock.patch.dict(os.environ, {"POTATO_AUDIT_SECRET": "must-not-leak"}):
                for index, profile in enumerate(potato.CONFIG["profiles"].values()):
                    context = ExecutionContext(
                        workspace=Path("."),
                        permissions=frozenset({"read_workspace"}),
                        log_dir=root / f"logs-{index}",
                    )
                    _, environment, _ = runner_module._build_command(
                        RunnerInvocation(profile, "inspect"),
                        context,
                    )
                    self.assertIsNotNone(environment)
                    self.assertNotIn("POTATO_AUDIT_SECRET", environment)
                    environments.append(environment)

            self.assertEqual(
                len({environment["XDG_CACHE_HOME"] for environment in environments}),
                len(environments),
            )

    def test_legacy_readonly_command_uses_the_traced_isolated_path(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            human = root / "human"
            human.mkdir()
            (human / "source.txt").write_text("human\n")
            runtime_root = root / "runtime"
            with (
                mock.patch.dict(
                    os.environ,
                    {"POTATO_RUNTIME_ROOT": str(runtime_root)},
                ),
                mock.patch(
                    "routing.RunnerAgentBackend",
                    return_value=SuccessfulAgents(mutate_workspace=True),
                ),
            ):
                _, exit_code, _, _ = potato.run(
                    "claude", "analyse", str(human), "read_only"
                )

            self.assertEqual(exit_code, 0)
            self.assertFalse((human / "agent-write.txt").exists())
            with SQLiteStore(runtime_root / "legacy" / "intelligence.db") as store:
                run_id = store.connection.execute("SELECT id FROM runs").fetchone()["id"]
                task = store.list_tasks(run_id)[0]
                self.assertEqual(len(store.list_attempts(task.id)), 1)
                self.assertEqual(len(store.list_artifacts(run_id)), 1)
                self.assertEqual(len(store.list_verifications(run_id)), 1)


if __name__ == "__main__":
    unittest.main()
