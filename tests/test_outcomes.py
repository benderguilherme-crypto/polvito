import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit
import hashlib
import sqlite3
import tempfile
from contextlib import closing
import unittest
from pathlib import Path

import outcomes
from governor import GovernorError, ResourceGovernor
from models import AttemptState, ArtifactKind, VerificationKind, VerificationVerdict
from outcomes import (
    FALSE_ACCEPT_SIGNAL, TRUE_ACCEPT_SIGNAL, WRITER_SIGNAL,
    capture_run_outcomes, extract_run_outcomes,
)
from store import SQLiteStore


ROOT = Path(__file__).resolve().parents[1]
RECIPES = {
    "check": [
        {"id": "functional", "command": ["true"], "required": True},
        {"id": "lint", "command": ["true"], "required": False},
    ],
    "non_regression": [{"id": "tests", "command": ["true"]}],
}


class OutcomeFixture(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.store = SQLiteStore(self.root / "potato.db")
        self.governor = ResourceGovernor(self.root / "runtime")
        self.run = self.store.create_run({
            "workflow": "bugfix.v1", "playbook": "debug-first",
            "writer_profile": "requested-writer", "reviewer_profile": "reviewer-a",
            "verification_plan": RECIPES,
        }, {})
        self.tasks = {task.step: task for task in self.store.list_tasks(self.run.id)}
        self._counter = 0

    def tearDown(self):
        self.store.close()
        self.temp_dir.cleanup()

    def _close(self, attempt):
        if attempt.state is AttemptState.CREATED:
            self.store.set_attempt_state(attempt.id, AttemptState.RUNNING)
            attempt = self.store.get_attempt(attempt.id)
        if attempt.state is AttemptState.RUNNING:
            self.store.set_attempt_state(attempt.id, AttemptState.COMPLETED)

    def _file(self, content: str) -> tuple[str, str]:
        self._counter += 1
        path = self.root / f"file-{self._counter}.bin"
        path.write_text(content)
        return str(path), hashlib.sha256(content.encode()).hexdigest()

    def snapshot(self, profile_id="actual-writer", *, inputs=(), model_event=None,
                 observed=None, extra=None):
        task_id = self.tasks["implement"].id
        for attempt in self.store.list_attempts(task_id):
            self._close(attempt)
        attempt = self.store.create_attempt(task_id)
        if model_event is not None:
            self.store.append_event(self.run.id, "writer.attempt_created", {
                "profile_id": profile_id, "model": model_event,
            }, task_id=task_id, attempt_id=attempt.id)
        location, sha = self._file(f"candidate-{self._counter}-{profile_id}")
        metadata = {
            "sha256": sha, "role": "candidate",
            "input_artifacts": [
                {"artifact_id": item.id, "producer_attempt_id": item.attempt_id,
                 "sha256": item.metadata["sha256"]} for item in inputs
            ],
            **({"profile_id": profile_id} if profile_id else {}),
            **({"observed_models": observed} if observed is not None else {}),
            **(extra or {}),
        }
        return self.store.record_artifact(
            self.run.id, ArtifactKind.SOURCE_SNAPSHOT, location,
            task_id=task_id, attempt_id=attempt.id, metadata=metadata,
        )

    def checks(self, artifact, verdicts, *, reasons=None):
        """Une exécution officielle : {recipe_id: verdict} sur cet artefact exact."""
        task_id = self.tasks["check"].id
        for attempt in self.store.list_attempts(task_id):
            self._close(attempt)
        attempt = self.store.create_attempt(task_id)
        required = {"functional": True, "lint": False, "tests": True}
        rows = []
        for recipe_id, verdict in verdicts.items():
            rows.append(self.store.record_verification(
                self.run.id, VerificationKind.COMMAND, verdict,
                task_id=task_id, attempt_id=attempt.id,
                details={
                    "phase": "check", "recipe_id": recipe_id,
                    "required": required.get(recipe_id, True),
                    "reason": (reasons or {}).get(recipe_id),
                    "artifact_id": artifact.id,
                    "artifact_sha256": artifact.metadata["sha256"],
                    "producer_attempt_id": artifact.attempt_id,
                },
            ))
        return rows

    def review(self, artifact, verdict, *, profile="reviewer-a", model="claude-x",
               observed=None):
        task_id = self.tasks["review"].id
        attempt = self.store.create_attempt(task_id)
        self.store.append_event(self.run.id, "review.attempt_created", {
            "profile_id": profile, "model": model,
        }, task_id=task_id, attempt_id=attempt.id)
        location, sha = self._file(f"review-{self._counter}")
        report = self.store.record_artifact(
            self.run.id, ArtifactKind.REPORT, location, task_id=task_id,
            attempt_id=attempt.id, metadata={
                "sha256": sha, "role": "review_report", "input_artifacts": [],
                **({"observed_models": observed} if observed else {}),
            },
        )
        verification = self.store.record_verification(
            self.run.id, VerificationKind.REVIEW, verdict,
            task_id=task_id, attempt_id=attempt.id,
            details={
                "writer_profile": artifact.metadata.get("profile_id"),
                "reviewer_profile": profile,
                "report_artifact_id": report.id,
                "candidate_artifact_id": artifact.id,
                "candidate_artifact_sha256": artifact.metadata["sha256"],
            },
        )
        self._close(self.store.get_attempt(attempt.id))
        return verification

    def events(self, signal=None, role=None):
        return [
            event for event in extract_run_outcomes(self.store, self.run.id)
            if (signal is None or event.signal == signal)
            and (role is None or event.role == role)
        ]


PASS = VerificationVerdict.PASSED
FAIL = VerificationVerdict.FAILED
INCONCLUSIVE = VerificationVerdict.INCONCLUSIVE


class WriterOutcomeTests(OutcomeFixture):
    def test_all_required_recipes_passed_is_success(self):
        artifact = self.snapshot()
        # Une recette facultative en échec n'empêche pas le succès.
        self.checks(artifact, {"functional": PASS, "lint": FAIL, "tests": PASS})
        [event] = self.events(WRITER_SIGNAL)
        self.assertEqual((event.result, event.neutral_reason), ("success", None))
        self.assertEqual(event.artifact_id, artifact.id)
        self.assertEqual(event.attempt_id, artifact.attempt_id)
        self.assertEqual(event.artifact_sha256, artifact.metadata["sha256"])
        self.assertEqual(len(event.verification_ids), 3)

    def test_one_required_recipe_failed_is_failure(self):
        artifact = self.snapshot()
        self.checks(artifact, {"functional": FAIL, "tests": PASS})
        [event] = self.events(WRITER_SIGNAL)
        self.assertEqual(event.result, "failure")

    def test_real_failure_wins_over_inconclusive_sibling(self):
        artifact = self.snapshot()
        self.checks(artifact, {"functional": FAIL, "tests": INCONCLUSIVE},
                    reasons={"tests": "environment_error"})
        self.assertEqual(self.events(WRITER_SIGNAL)[0].result, "failure")

    def test_inconclusive_and_environment_error_are_neutral(self):
        cases = {
            "inconclusive": ({"functional": INCONCLUSIVE, "tests": PASS}, {}),
            "environment_error": (
                {"functional": INCONCLUSIVE, "tests": PASS},
                {"functional": "environment_error"},
            ),
        }
        for expected, (verdicts, reasons) in cases.items():
            with self.subTest(expected=expected):
                artifact = self.snapshot()
                self.checks(artifact, verdicts, reasons=reasons)
                event = [item for item in self.events(WRITER_SIGNAL)
                         if item.artifact_id == artifact.id][0]
                self.assertEqual((event.result, event.neutral_reason), ("neutral", expected))

    def test_optional_recipe_environment_error_does_not_block_success(self):
        artifact = self.snapshot()
        task_id = self.tasks["check"].id
        attempt = self.store.create_attempt(task_id)
        for recipe_id, verdict, extra in (
            ("functional", PASS, {}), ("tests", PASS, {}),
            # Forme réelle de verify.py : required forcé à True, recette facultative.
            ("lint", INCONCLUSIVE, {"reason": "environment_error",
                                    "recipe": {"id": "lint", "required": False}}),
        ):
            self.store.record_verification(
                self.run.id, VerificationKind.COMMAND, verdict,
                task_id=task_id, attempt_id=attempt.id,
                details={"phase": "check", "recipe_id": recipe_id, "required": True,
                         "artifact_id": artifact.id,
                         "artifact_sha256": artifact.metadata["sha256"],
                         "producer_attempt_id": artifact.attempt_id, **extra},
            )
        self.assertEqual(self.events(WRITER_SIGNAL)[0].result, "success")

    def test_missing_required_recipe_is_neutral_never_failure(self):
        artifact = self.snapshot()
        self.checks(artifact, {"functional": PASS})  # « tests » n'a jamais tourné
        [event] = self.events(WRITER_SIGNAL)
        self.assertEqual((event.result, event.neutral_reason), ("neutral", "incomplete_recipes"))

    def test_absence_of_evidence_creates_no_outcome(self):
        self.snapshot()
        self.assertEqual(self.events(), [])

    def test_no_cross_attribution_between_artifacts_or_attempts(self):
        first = self.snapshot("writer-one")
        second = self.snapshot("writer-two")
        self.checks(second, {"functional": FAIL, "tests": PASS})
        events = self.events(WRITER_SIGNAL)
        self.assertEqual([(item.artifact_id, item.profile_id, item.result) for item in events],
                         [(second.id, "writer-two", "failure")])
        self.assertNotIn(first.id, {item.artifact_id for item in events})

    def test_profile_comes_from_real_artifact_not_requested_profile(self):
        artifact = self.snapshot("actual-writer")
        self.checks(artifact, {"functional": PASS, "tests": PASS})
        [event] = self.events(WRITER_SIGNAL)
        self.assertEqual(self.run.spec["writer_profile"], "requested-writer")
        self.assertEqual(event.profile_id, "actual-writer")

    def test_repair_by_other_profile_is_neutral_for_both(self):
        original = self.snapshot("writer-one")
        repaired = self.snapshot("writer-two", inputs=[original])
        self.checks(repaired, {"functional": PASS, "tests": PASS})
        events = {item.artifact_id: item for item in self.events(WRITER_SIGNAL)}
        self.assertEqual(
            (events[repaired.id].result, events[repaired.id].neutral_reason),
            ("neutral", "repaired_by_other_profile"),
        )
        self.assertEqual(
            (events[original.id].result, events[original.id].neutral_reason,
             events[original.id].profile_id),
            ("neutral", "modified_by_other_profile", "writer-one"),
        )
        self.assertNotIn("success", {item.result for item in events.values()})

    def test_repair_by_same_profile_stays_attributable(self):
        original = self.snapshot("writer-one")
        repaired = self.snapshot("writer-one", inputs=[original])
        self.checks(repaired, {"functional": PASS, "tests": PASS})
        [event] = self.events(WRITER_SIGNAL)
        self.assertEqual((event.artifact_id, event.result), (repaired.id, "success"))

    def test_artifact_without_profile_is_ambiguous_neutral(self):
        artifact = self.snapshot(profile_id=None)
        self.checks(artifact, {"functional": FAIL, "tests": PASS})
        [event] = self.events(WRITER_SIGNAL)
        self.assertEqual((event.result, event.neutral_reason, event.profile_id),
                         ("neutral", "ambiguous_attribution", None))

    def test_models_kept_when_known_and_optional_when_absent(self):
        known = self.snapshot("writer-one", model_event="gpt-x", observed=["gpt-x-2026"])
        legacy = self.snapshot("writer-two")
        self.checks(known, {"functional": PASS, "tests": PASS})
        self.checks(legacy, {"functional": PASS, "tests": PASS})
        events = {item.artifact_id: item for item in self.events(WRITER_SIGNAL)}
        self.assertEqual(events[known.id].model_requested, "gpt-x")
        self.assertEqual(events[known.id].model_served, ("gpt-x-2026",))
        self.assertIsNone(events[legacy.id].model_requested)
        self.assertIsNone(events[legacy.id].model_served)
        self.assertEqual(self.governor.record_outcomes(events.values()), 2)
        rows = {row["artifact_id"]: row for row in self.governor.list_outcomes(run_id=self.run.id)}
        self.assertEqual(rows[known.id]["model_requested"], "gpt-x")
        self.assertEqual(rows[known.id]["model_served"], ["gpt-x-2026"])
        self.assertIsNone(rows[legacy.id]["model_requested"])
        self.assertIsNone(rows[legacy.id]["model_served"])


class ReviewerOutcomeTests(OutcomeFixture):
    def test_reviewer_passed_then_required_failure_is_false_accept(self):
        artifact = self.snapshot()
        review = self.review(artifact, PASS, observed=["claude-x-served"])
        failed = self.checks(artifact, {"functional": FAIL, "tests": PASS})
        [event] = self.events(role="reviewer")
        self.assertEqual((event.signal, event.result), (FALSE_ACCEPT_SIGNAL, "failure"))
        self.assertEqual(event.profile_id, "reviewer-a")
        self.assertEqual(event.artifact_id, artifact.id)
        self.assertEqual(event.attempt_id, review.attempt_id)
        self.assertIn(review.id, event.verification_ids)
        self.assertIn(failed[0].id, event.verification_ids)
        self.assertEqual(event.context["failed_required_recipes"], ["functional"])
        self.assertTrue(event.context["recipes_after_review"])
        self.assertEqual((event.model_requested, event.model_served),
                         ("claude-x", ("claude-x-served",)))

    def test_reviewer_failed_creates_no_reviewer_outcome(self):
        artifact = self.snapshot()
        self.review(artifact, FAIL)
        self.checks(artifact, {"functional": FAIL, "tests": PASS})
        self.assertEqual(self.events(role="reviewer"), [])
        self.assertEqual(self.events(WRITER_SIGNAL)[0].result, "failure")

    def test_reviewer_inconclusive_or_recipes_inconclusive_learn_nothing(self):
        artifact = self.snapshot()
        self.review(artifact, INCONCLUSIVE)
        self.review(artifact, PASS, profile="reviewer-b")
        self.checks(artifact, {"functional": INCONCLUSIVE, "tests": PASS},
                    reasons={"functional": "environment_error"})
        self.assertEqual(self.events(role="reviewer"), [])

    def test_reviewer_passed_and_recipes_passed_is_control_success(self):
        artifact = self.snapshot()
        self.review(artifact, PASS)
        self.checks(artifact, {"functional": PASS, "tests": PASS})
        [event] = self.events(role="reviewer")
        self.assertEqual((event.signal, event.result), (TRUE_ACCEPT_SIGNAL, "success"))

    def test_review_of_other_artifact_is_never_judged_by_these_recipes(self):
        reviewed = self.snapshot("writer-one")
        other = self.snapshot("writer-two")
        self.review(reviewed, PASS)
        self.checks(other, {"functional": FAIL, "tests": PASS})
        self.assertEqual(self.events(role="reviewer"), [])


class OutcomePersistenceTests(OutcomeFixture):
    def _seed(self):
        artifact = self.snapshot()
        self.review(artifact, PASS)
        self.checks(artifact, {"functional": FAIL, "tests": PASS})
        return artifact

    def test_deduplication_is_idempotent_across_rereads_and_reopen(self):
        self._seed()
        first = extract_run_outcomes(self.store, self.run.id)
        second = extract_run_outcomes(self.store, self.run.id)
        self.assertEqual([item.dedup_key for item in first], [item.dedup_key for item in second])
        self.assertEqual(self.governor.record_outcomes(first), 2)
        self.assertEqual(self.governor.record_outcomes(second), 0)
        reopened = ResourceGovernor(self.root / "runtime")
        self.assertEqual(capture_run_outcomes(self.store, reopened, self.run.id), 0)
        self.assertEqual(len(reopened.list_outcomes()), 2)

    def test_new_check_execution_is_a_new_proof(self):
        artifact = self._seed()
        self.governor.record_outcomes(extract_run_outcomes(self.store, self.run.id))
        self.checks(artifact, {"functional": PASS, "tests": PASS})
        self.assertEqual(capture_run_outcomes(self.store, self.governor, self.run.id), 2)

    def test_schema_fields_and_flags(self):
        self._seed()
        capture_run_outcomes(self.store, self.governor, self.run.id)
        rows = self.governor.list_outcomes(run_id=self.run.id)
        writer = next(row for row in rows if row["role"] == "writer")
        self.assertEqual(writer["schema"], "potato.outcome.v1")
        self.assertFalse(writer["backfill"])
        self.assertEqual(writer["root_run_id"], self.run.id)
        self.assertEqual(writer["runtime_db"], self.store.database_path)
        self.assertEqual(writer["methodology"], "debug-first")
        self.assertEqual(writer["task_type"], "bugfix.v1")
        self.assertTrue(writer["observed_at"].endswith("Z"))
        self.assertEqual(len(writer["dedup_key"]), 64)

    def test_update_delete_and_replace_are_refused(self):
        self._seed()
        capture_run_outcomes(self.store, self.governor, self.run.id)
        [row] = [item for item in self.governor.list_outcomes() if item["role"] == "writer"]
        with closing(sqlite3.connect(self.governor.database_path, isolation_level=None)) as connection:
            with self.assertRaisesRegex(sqlite3.DatabaseError, "append-only"):
                connection.execute("UPDATE outcome_observations SET result='success'")
            with self.assertRaisesRegex(sqlite3.DatabaseError, "append-only"):
                connection.execute("DELETE FROM outcome_observations")
            connection.execute(
                "INSERT OR REPLACE INTO outcome_observations (outcome_id,dedup_key,schema,"
                "observed_at,runtime_db,run_id,root_run_id,artifact_id,verification_ids_json,"
                "role,signal,result,context_json) VALUES "
                "('x',?,'potato.outcome.v1','t','db','r','r','a','[]','writer','s','success','{}')",
                (row["dedup_key"],),
            )
        [after] = [item for item in self.governor.list_outcomes() if item["role"] == "writer"]
        self.assertEqual((after["outcome_id"], after["result"]), (row["outcome_id"], "failure"))

    def test_schema_rejects_invalid_results_and_backfill(self):
        with closing(sqlite3.connect(self.governor.database_path, isolation_level=None)) as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "INSERT INTO outcome_observations (outcome_id,dedup_key,schema,observed_at,"
                    "runtime_db,run_id,root_run_id,artifact_id,verification_ids_json,role,"
                    "signal,result,context_json) VALUES "
                    "('y','k','potato.outcome.v1','t','db','r','r','a','[]','writer','s',"
                    "'neutral','{}')"
                )
        artifact = self.snapshot()
        self.checks(artifact, {"functional": PASS, "tests": PASS})
        row = extract_run_outcomes(self.store, self.run.id)[0].as_row()
        with self.assertRaises(GovernorError):
            self.governor.record_outcomes([{**row, "backfill": True}])

    def test_capture_failure_never_breaks_the_run(self):
        class Broken:
            def record_outcomes(self, events):
                raise RuntimeError("disk full")

        self._seed()
        self.assertEqual(capture_run_outcomes(self.store, Broken(), self.run.id), 0)
        self.assertTrue(self.store.has_event(self.run.id, "outcomes.capture_failed"))
        self.assertEqual(capture_run_outcomes(self.store, object(), self.run.id), 0)

    def test_extraction_writes_nothing(self):
        self._seed()
        before = self.store.connection.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        extract_run_outcomes(self.store, self.run.id)
        after = self.store.connection.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        self.assertEqual(before, after)
        self.assertEqual(self.governor.list_outcomes(), [])


class ScoringIsolationTests(OutcomeFixture):
    def test_scoring_modules_never_read_outcomes(self):
        # Seule la compilation hors-run (qualification.py) lit les outcomes,
        # en lecture seule ; la sélection ne voit que l'instantané compilé.
        for name in ("performance.py", "selection.py", "ranking.py",
                     "model_selection.py", "routing.py", "admission.py", "evidence.py"):
            text = (ROOT / name).read_text()
            with self.subTest(module=name):
                self.assertNotRegex(text, r"outcome_observations|list_outcomes|from outcomes|import outcomes")
        compiler = (ROOT / "qualification.py").read_text()
        self.assertNotRegex(compiler, r"(?i)(INSERT|UPDATE|DELETE)[^\n]*outcome_observations")
        self.assertIn('"?mode=ro"', compiler)

    def test_recording_outcomes_touches_no_other_governor_table(self):
        artifact = self.snapshot()
        self.review(artifact, PASS)
        self.checks(artifact, {"functional": FAIL, "tests": PASS})

        def counts():
            with closing(sqlite3.connect(self.governor.database_path, isolation_level=None)) as connection:
                tables = [row[0] for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name NOT IN ('outcome_observations','sqlite_sequence')"
                )]
                return {table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                        for table in tables}

        before = counts()
        self.assertEqual(capture_run_outcomes(self.store, self.governor, self.run.id), 2)
        self.assertEqual(before, counts())


class WorkflowCaptureTests(unittest.TestCase):
    """Bout en bout : un vrai run bugfix conclu écrit ses outcomes dans governor.db."""

    def test_bugfix_run_conclusion_captures_writer_and_reviewer_outcomes(self):
        import test_bugfix_workflow as bugfix
        from admission import AdmittedRunner, CommandAdmission
        from runtime import BugfixWorkflow

        harness = bugfix.BugfixWorkflowTests("test_realistic_local_nominal_flow_is_ready_and_preserves_checkout")
        harness.setUp()
        self.addCleanup(harness.tearDown)
        backend = AdmittedRunner(harness.root / "runtime", backend=bugfix.WorkflowRunner())
        workflow = BugfixWorkflow(
            store=harness.store, profiles=harness.profiles,
            runtime_root=harness.root / "runtime", runner_backend=backend,
            command_admission=CommandAdmission(harness.root / "runtime"), poll_interval=0,
        )
        outcome = workflow.start(harness.spec())
        self.assertEqual(outcome.decision.status, "READY", outcome.decision.reasons)
        rows = backend.governor.list_outcomes(run_id=outcome.run_id)
        by_role = {row["role"]: row for row in rows}
        self.assertEqual(set(by_role), {"writer", "reviewer"})
        self.assertEqual((by_role["writer"]["profile_id"], by_role["writer"]["result"]),
                         ("writer", "success"))
        self.assertEqual(by_role["writer"]["model_requested"], "fake")
        self.assertEqual((by_role["reviewer"]["signal"], by_role["reviewer"]["result"]),
                         (TRUE_ACCEPT_SIGNAL, "success"))
        self.assertIsNotNone(by_role["writer"]["decision_id"])
        # Relire la conclusion ne duplique rien.
        self.assertEqual(capture_run_outcomes(harness.store, backend.governor, outcome.run_id), 0)

    def test_failed_official_check_captures_writer_failure(self):
        import sys
        import test_bugfix_workflow as bugfix
        from admission import AdmittedRunner, CommandAdmission
        from runtime import BugfixWorkflow

        harness = bugfix.BugfixWorkflowTests("test_realistic_local_nominal_flow_is_ready_and_preserves_checkout")
        harness.setUp()
        self.addCleanup(harness.tearDown)
        spec = harness.spec()
        spec["verification_plan"]["check"] = [{
            "id": "failed", "command": [sys.executable, "-c", "raise SystemExit(2)"],
            "expect": "success",
        }]
        backend = AdmittedRunner(harness.root / "runtime", backend=bugfix.WorkflowRunner())
        workflow = BugfixWorkflow(
            store=harness.store, profiles=harness.profiles,
            runtime_root=harness.root / "runtime", runner_backend=backend,
            command_admission=CommandAdmission(harness.root / "runtime"), poll_interval=0,
        )
        outcome = workflow.start(spec)
        self.assertEqual(outcome.decision.status, "NOT_READY")
        [row] = backend.governor.list_outcomes(run_id=outcome.run_id)
        self.assertEqual((row["role"], row["result"]), ("writer", "failure"))


if __name__ == "__main__":
    unittest.main()
