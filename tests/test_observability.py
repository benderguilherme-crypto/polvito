import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit
import copy
import hashlib
import io
import json
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import potato
import runner
from models import (
    ArtifactKind,
    AttemptState,
    RunState,
    TaskState,
    VerificationKind,
    VerificationVerdict,
)
from observability import ErrorCategory, build_run_report, categorize_error
from policy import ExecutionQuotaManager, quota_execution_slot
from routing import RunnerAgentBackend
from store import SQLiteStore
from verify import recipe_digest


class SequenceRunner:
    def __init__(self, results):
        self.results = list(results)
        self.starts = 0

    def start(self, invocation, execution_context):
        self.starts += 1
        return object()

    def poll(self, handle):
        return self.results.pop(0)

    def stop(self, handle, force=False):
        return runner.RunnerResult("failed", None, None, "timeout", None, {})


def profile(**quota):
    value = copy.deepcopy(potato.CONFIG["profiles"]["codex-default"])
    value["options"]["quota"] = quota
    return value


class ObservabilityTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.database = self.root / "runtime.db"

    def tearDown(self):
        self.temporary.cleanup()

    def _nominal_run(self, *, methodology_binding=None, ready_decision=True):
        store = SQLiteStore(self.database)
        self.addCleanup(store.close)
        selected = profile(max_concurrency=2)
        run = store.create_program_run(
            {
                "workflow": "program.v2c",
                "request": "corriger le calcul",
                "base_commit": "abc123",
                **({"methodology_binding": methodology_binding}
                   if methodology_binding else {}),
                "task_type": "bug_fix",
                "complexity": "medium",
                "risk": "low",
                "topology": "solo",
                "tasks": [
                    {
                        "id": "implement",
                        "kind": "writer",
                        "objective": "corriger",
                        "profile": selected["id"],
                    }
                ],
            },
            {
                "profiles": {selected["id"]: selected},
                "plan": {
                    "task_type": "bug_fix",
                    "complexity": "medium",
                    "risk": "low",
                    "topology": "solo",
                    "reason": "correction locale évidente",
                    "team": {"writer": selected["id"]},
                },
            },
        )
        task = store.get_task_by_step(run.id, "implement")
        attempt = store.create_attempt(task.id)
        store.set_run_state(run.id, RunState.RUNNING)
        store.set_task_state(task.id, TaskState.RUNNING)
        store.set_attempt_state(attempt.id, AttemptState.RUNNING)
        store.append_event(
            run.id,
            "writer.attempt_created",
            {
                "profile_id": selected["id"],
                "adapter": selected["adapter"],
                "family": selected["family"],
                "model": selected["model"],
                "cli_version": "unknown",
            },
            task_id=task.id,
            attempt_id=attempt.id,
        )
        store.append_event(
            run.id,
            "writer.process_started",
            {"pid": 1234},
            task_id=task.id,
            attempt_id=attempt.id,
        )
        payload = self.root / "candidate.bundle"
        payload.write_bytes(b"candidate")
        digest = hashlib.sha256(payload.read_bytes()).hexdigest()
        lineage = recipe_digest([])
        artifact = store.record_artifact(
            run.id,
            ArtifactKind.SOURCE_SNAPSHOT,
            str(payload),
            task_id=task.id,
            attempt_id=attempt.id,
            metadata={
                "sha256": digest,
                "base_commit": "abc123",
                "role": "candidate",
                "profile_id": selected["id"],
                "input_artifacts": [],
                "input_lineage_digest": lineage,
            },
            require_authoritative_attempt=True,
            policy_verdict=VerificationVerdict.PASSED,
            policy_details={"business_evidence": False},
        )
        recipe = {"id": "tests", "command": ["python3", "-m", "unittest"]}
        verification = store.record_verification(
            run.id,
            VerificationKind.COMMAND,
            VerificationVerdict.PASSED,
            task_id=task.id,
            attempt_id=attempt.id,
            details={
                "artifact_id": artifact.id,
                "artifact_sha256": digest,
                "producer_attempt_id": attempt.id,
                "base_commit": "abc123",
                "recipe": recipe,
                "recipe_digest": recipe_digest([recipe]),
                "input_lineage_digest": lineage,
                "required": True,
                "verifier_profile": "local-command",
            },
            require_authoritative_attempt=True,
        )
        evidence = self.root / "evidence.txt"
        evidence.write_text("1 test passed\n")
        store.record_artifact(
            run.id,
            ArtifactKind.EVIDENCE,
            str(evidence),
            task_id=task.id,
            attempt_id=attempt.id,
            metadata={
                "sha256": hashlib.sha256(evidence.read_bytes()).hexdigest(),
                "verification_id": verification.id,
                "role": "verification_evidence",
            },
        )
        store.set_attempt_state(attempt.id, AttemptState.COMPLETED)
        store.set_task_state(task.id, TaskState.COMPLETED)
        store.set_run_state(run.id, RunState.FINISHED)
        if ready_decision:
            store.append_event(
                run.id,
                "run.decision",
                {"status": "READY", "reasons": ["all_required_verifications_passed"]},
            )
        return store, run.id, artifact

    def _readonly_analysis(self, *, review=VerificationVerdict.PASSED,
                           with_review=True):
        """Analyse readonly : un livrable vérifié, rien à livrer."""

        store = SQLiteStore(self.database)
        self.addCleanup(store.close)
        selected = profile()
        run = store.create_program_run(
            {
                "workflow": "program.v2c",
                "request": "conçois cette architecture",
                "base_commit": "abc123",
                "playbook": "architect",
                "methodology_binding": {
                    "selected_method_id": "architect",
                    "execution_role": "readonly",
                    "required_capabilities": ["read_workspace"],
                },
                "tasks": [{
                    "id": "architecture-synthesis", "kind": "agent_readonly",
                    "objective": "synthèse", "profile": selected["id"],
                }],
            },
            {"profiles": {selected["id"]: selected}},
        )
        task = store.get_task_by_step(run.id, "architecture-synthesis")
        attempt = store.create_attempt(task.id)
        store.set_run_state(run.id, RunState.RUNNING)
        store.set_task_state(task.id, TaskState.RUNNING)
        store.set_attempt_state(attempt.id, AttemptState.RUNNING)
        payload = self.root / f"synthesis-{run.id[:8]}.json"
        payload.write_text(json.dumps({"decision": "queue"}), encoding="utf-8")
        digest = hashlib.sha256(payload.read_bytes()).hexdigest()
        artifact = store.record_artifact(
            run.id,
            ArtifactKind.REPORT,
            str(payload),
            task_id=task.id,
            attempt_id=attempt.id,
            metadata={
                "sha256": digest, "base_commit": "abc123",
                "role": "agent_readonly", "input_artifacts": [],
                "input_lineage_digest": recipe_digest([]),
            },
            require_authoritative_attempt=True,
            policy_verdict=VerificationVerdict.PASSED,
            policy_details={"business_evidence": False},
        )
        if with_review:
            store.record_verification(
                run.id,
                VerificationKind.REVIEW,
                review,
                task_id=task.id,
                attempt_id=attempt.id,
                details={
                    "artifact_id": artifact.id, "artifact_sha256": digest,
                    "methodology": "architect", "required": True,
                },
                require_authoritative_attempt=True,
            )
        store.set_attempt_state(attempt.id, AttemptState.COMPLETED)
        store.set_task_state(task.id, TaskState.COMPLETED)
        store.set_run_state(run.id, RunState.FINISHED)
        return store, run.id, artifact

    def test_nominal_report_is_complete_and_identical_after_restart(self):
        store, run_id, _ = self._nominal_run()
        first = build_run_report(store, run_id)
        store.close()
        with SQLiteStore(self.database) as reopened:
            second = build_run_report(reopened, run_id)

        self.assertEqual(first, second)
        self.assertEqual(first["run"]["request"], "corriger le calcul")
        self.assertEqual(first["routing"]["topology"], "solo")
        self.assertEqual(first["execution"][0]["model"],
                         potato.CONFIG["profiles"]["codex-default"]["model"])
        self.assertEqual(first["execution"][0]["cli_version"], "unknown")
        self.assertTrue(first["execution"][0]["outcome_verified"])
        self.assertEqual(first["conclusion"]["status"], "READY")
        self.assertTrue(first["verifications"][1]["applicable"])
        self.assertEqual(first["resource_quota"][0]["usage"], "unknown")
        self.assertEqual(first["resource_quota"][0]["api_cost"], "unknown")

        output = io.StringIO()
        with redirect_stdout(output):
            potato.run_runtime_command(
                "report", [run_id, "--runtime-root", str(self.root), "--json"]
            )
        self.assertEqual(json.loads(output.getvalue()), first)

    def test_blocked_report_explains_reason_and_never_invents_usage(self):
        with SQLiteStore(self.database) as store:
            run = store.create_program_run(
                {
                    "workflow": "program.v2c",
                    "request": "analyser",
                    "base_commit": "abc",
                    "tasks": [
                        {"id": "A", "kind": "agent_readonly", "objective": "analyse"}
                    ],
                },
                {},
            )
            task = store.get_task_by_step(run.id, "A")
            attempt = store.create_attempt(task.id)
            store.set_run_state(run.id, RunState.BLOCKED)
            store.set_task_state(task.id, TaskState.BLOCKED)
            store.set_attempt_state(attempt.id, AttemptState.FAILED)
            store.append_event(
                run.id,
                "agent.failed",
                {"error_code": "provider_unavailable", "error": "provider offline"},
                task_id=task.id,
                attempt_id=attempt.id,
            )
            report = build_run_report(store, run.id)

        self.assertEqual(report["conclusion"]["status"], "BLOCKED")
        self.assertIn("provider_unavailable", report["conclusion"]["why"])
        self.assertEqual(report["execution"][0]["usage"], "unknown")

    def test_stale_artifact_is_explicit(self):
        store, run_id, artifact = self._nominal_run()
        Path(artifact.location).write_bytes(b"tampered")
        report = build_run_report(store, run_id)
        store.close()

        candidate = next(item for item in report["artifacts"] if item["id"] == artifact.id)
        self.assertFalse(candidate["applicable"])
        self.assertTrue(candidate["stale"])
        self.assertNotEqual(report["conclusion"]["status"], "READY")

    def test_verified_analysis_separates_result_from_delivery(self):
        """Une analyse vérifiée n'est pas en échec parce qu'il n'y a rien à livrer."""

        from observability import render_run_report

        store, run_id, _ = self._readonly_analysis()
        report = build_run_report(store, run_id)
        conclusion = report["conclusion"]

        self.assertEqual(conclusion["execution"], "finished")
        self.assertEqual(conclusion["result"]["status"], "verified")
        self.assertEqual(
            conclusion["result"]["why"], ["all_required_business_verifications_passed"]
        )
        self.assertIs(conclusion["delivery"]["applicable"], False)
        self.assertIn(
            "frozen_methodology_produces_no_change_to_deliver",
            conclusion["delivery"]["why"],
        )
        # Les valeurs brutes et la règle de livraison ne bougent pas.
        self.assertEqual(conclusion["status"], "NOT_READY")
        self.assertEqual(conclusion["why"], ["run_has_no_applicable_ready_decision"])
        self.assertEqual(report["run"]["final_state"], "NOT_READY")
        rendered = render_run_report(report)
        self.assertIn(
            "execution/result/delivery: finished / verified / not applicable", rendered
        )

    def test_analysis_without_passing_required_evidence_is_never_verified(self):
        """Preuve obligatoire absente ou négative : jamais affiché comme vérifié."""

        cases = {
            "preuve négative": (
                {"review": VerificationVerdict.FAILED},
                "required_verification_failed_or_inapplicable",
            ),
            "preuve absente": (
                {"with_review": False}, "no_required_business_verification"
            ),
        }
        for label, (arguments, expected) in cases.items():
            with self.subTest(case=label):
                store, run_id, _ = self._readonly_analysis(**arguments)
                conclusion = build_run_report(store, run_id)["conclusion"]
                self.assertEqual(conclusion["execution"], "finished")
                self.assertEqual(conclusion["result"]["status"], "not_verified")
                self.assertEqual(conclusion["result"]["why"], [expected])
                self.assertIs(conclusion["delivery"]["applicable"], False)

    def test_code_change_without_ready_decision_stays_applicable_and_not_ready(self):
        """Un changement vérifié reste livrable en puissance, mais pas déclaré prêt."""

        store, run_id, _ = self._nominal_run(
            methodology_binding={
                "selected_method_id": "bug-fix", "execution_role": "writer",
                "required_capabilities": ["write_code"],
            },
            ready_decision=False,
        )
        conclusion = build_run_report(store, run_id)["conclusion"]

        self.assertEqual(conclusion["execution"], "finished")
        self.assertEqual(conclusion["result"]["status"], "verified")
        self.assertIs(conclusion["delivery"]["applicable"], True)
        self.assertIn(
            "frozen_methodology_produces_a_change_to_deliver",
            conclusion["delivery"]["why"],
        )
        self.assertEqual(conclusion["status"], "NOT_READY")
        self.assertIn("run_has_no_applicable_ready_decision", conclusion["why"])

    def test_stale_evidence_blocks_verified_and_keeps_applicability_honest(self):
        """Preuve périmée : résultat non vérifié, et applicabilité non devinée."""

        store, run_id, artifact = self._nominal_run()
        Path(artifact.location).write_bytes(b"tampered")
        conclusion = build_run_report(store, run_id)["conclusion"]

        self.assertEqual(conclusion["result"]["status"], "not_verified")
        self.assertEqual(conclusion["result"]["why"], ["stale_artifact_or_lineage"])
        # Aucun binding figé dans ce run : l'incertitude est affichée telle quelle.
        self.assertEqual(conclusion["delivery"]["applicable"], "unknown")
        self.assertIn(
            "frozen_methodology_execution_role_unknown", conclusion["delivery"]["why"]
        )

    def test_ignored_late_result_is_not_reported_as_an_attempt_error(self):
        """Regression : une trace non autoritative devenait l'erreur de la
        tentative, et une exécution réussie s'affichait en `internal_error`."""

        store, run_id, _ = self._nominal_run()
        attempt = store.list_attempts(
            store.get_task_by_step(run_id, "implement").id
        )[-1]
        store.append_event(
            run_id, "task.late_result_ignored",
            {"attempt_id": attempt.id, "reason": "task_not_runnable"},
            task_id=attempt.task_id, attempt_id=attempt.id,
        )
        report = build_run_report(store, run_id)
        execution = next(
            item for item in report["execution"] if item["status"] == "completed"
        )
        self.assertIsNone(execution["error"])
        self.assertIsNone(execution["error_category"])

    def test_error_taxonomy_keeps_infrastructure_separate_from_reasoning(self):
        self.assertEqual(categorize_error("rate_limit"), ErrorCategory.RATE_LIMITED.value)
        self.assertEqual(categorize_error("timeout"), ErrorCategory.TIMEOUT.value)
        self.assertEqual(
            categorize_error("reasoning_failure"), ErrorCategory.REASONING_FAILURE.value
        )
        self.assertEqual(
            categorize_error("tests_failed", context="verification"),
            ErrorCategory.VERIFICATION_FAILURE.value,
        )
        normalized = runner.normalize_result(
            adapter="codex",
            exit_code=1,
            stdout="",
            stderr="HTTP 429: too many requests",
            raw_log_path=self.root / "runner.log",
        )
        self.assertEqual(normalized.error_code, "rate_limited")

    def test_retry_is_bounded_and_only_for_transient_provider_errors(self):
        transient = runner.RunnerResult(
            "failed", None, 1, "rate_limit", None, {}
        )
        success = runner.RunnerResult("completed", "ok", 0, None, None, {})
        backend_runner = SequenceRunner([transient, transient, success])
        backend = RunnerAgentBackend(
            runner_backend=backend_runner,
            timeout_seconds=1,
            log_root=self.root / "logs",
        )
        result = backend.execute(
            profile(max_retries=1, backoff_seconds=0), "inspect", self.root
        )
        self.assertEqual(backend_runner.starts, 2)
        self.assertEqual(result.error_code, "rate_limit")
        self.assertEqual(result.metadata["retry_count"], 1)

        reasoning_runner = SequenceRunner(
            [runner.RunnerResult("failed", None, 1, "reasoning_failure", None, {})]
        )
        backend = RunnerAgentBackend(runner_backend=reasoning_runner, log_root=self.root)
        backend.execute(profile(max_retries=3, backoff_seconds=0), "inspect", self.root)
        self.assertEqual(reasoning_runner.starts, 1)

    def test_routing_process_started_persists_strong_identity(self):
        class ProcessRunner:
            def start(self, invocation, execution_context):
                process = type("Process", (), {"pid": 4321})()
                return type("Handle", (), {"process": process})()

            def poll(self, handle):
                return runner.RunnerResult("completed", "ok", 0, None, None, {})

            def stop(self, handle, force=False):
                raise AssertionError("completed process must not be stopped")

        with SQLiteStore(self.database) as store:
            run = store.create_program_run({
                "workflow": "program.v2c", "request": "inspect",
                "tasks": [{"id": "A", "kind": "agent_readonly", "objective": "inspect"}],
            }, {})
            task = store.get_task_by_step(run.id, "A")
            attempt = store.create_attempt(task.id)
            backend = RunnerAgentBackend(
                runner_backend=ProcessRunner(), log_root=self.root / "logs",
            )
            admission = {
                "scope": "run", "root_run_id": run.id, "run_id": run.id,
                "store_path": str(self.database), "anchor_kind": "attempt",
                "anchor_id": attempt.id, "attempt_id": attempt.id,
                "task_id": task.id,
            }
            identity = {
                "pid": 4321, "boot_id": "boot-a", "process_start_id": "start-a",
            }
            with mock.patch("routing.process_started_payload", return_value=identity):
                result = backend.execute(profile(), "inspect", self.root, admission=admission)

            self.assertEqual(result.technical_status, "completed")
            event = [
                item for item in store.list_events(run.id)
                if item.event_type == "agent.process_started"
            ][-1]
            self.assertEqual(event.payload, identity)

    def test_quota_limits_profile_and_reserves_a_control_slot(self):
        manager = ExecutionQuotaManager(global_maximum=4)
        selected = profile(max_concurrency=2, account_max_concurrency=2)
        release = threading.Event()
        worker_entered = threading.Event()
        second_worker_entered = threading.Event()

        def worker(marker):
            with quota_execution_slot(
                selected,
                role="worker",
                reserve_control_slots=1,
                manager=manager,
            ):
                marker.set()
                release.wait(2)

        first = threading.Thread(target=worker, args=(worker_entered,))
        second = threading.Thread(target=worker, args=(second_worker_entered,))
        first.start()
        self.assertTrue(worker_entered.wait(1))
        second.start()
        time.sleep(0.05)
        self.assertFalse(second_worker_entered.is_set())

        with quota_execution_slot(selected, role="judge", manager=manager):
            self.assertFalse(second_worker_entered.is_set())

        release.set()
        first.join(2)
        second.join(2)
        self.assertTrue(second_worker_entered.is_set())
        snapshot = manager.snapshot()
        self.assertLessEqual(snapshot["max_observed_global"], 2)
        self.assertLessEqual(snapshot["profiles"][selected["id"]], 2)

        account_manager = ExecutionQuotaManager(global_maximum=4)
        first_profile = profile(max_concurrency=2, account_max_concurrency=1)
        second_profile = copy.deepcopy(first_profile)
        second_profile["id"] = "codex-secondary"
        first_active = threading.Event()
        allow_exit = threading.Event()
        second_active = threading.Event()

        def account_worker(selected_profile, entered):
            with quota_execution_slot(selected_profile, manager=account_manager):
                entered.set()
                allow_exit.wait(2)

        one = threading.Thread(
            target=account_worker, args=(first_profile, first_active)
        )
        two = threading.Thread(
            target=account_worker, args=(second_profile, second_active)
        )
        one.start()
        self.assertTrue(first_active.wait(1))
        two.start()
        time.sleep(0.05)
        self.assertFalse(second_active.is_set())
        allow_exit.set()
        one.join(2)
        two.join(2)
        self.assertTrue(second_active.is_set())
        self.assertEqual(
            account_manager.snapshot()["accounts"][first_profile["auth_ref"]], 1
        )


if __name__ == "__main__":
    unittest.main()
