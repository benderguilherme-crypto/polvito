"""Rattrapage historique des outcomes : relecture seule, ajout idempotent.

Une vraie base runtime (SQLiteStore) est remplie avec des preuves datées dans
le passé, puis relue par `backfill_outcomes`. Aucun modèle n'est appelé.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import hashlib
import json
import subprocess
import unittest
from contextlib import ExitStack, closing
from pathlib import Path
from unittest import mock

import sqlite3

from arena_outcomes import ARENA_SIGNAL
from models import ArtifactKind, RunState, VerificationKind, VerificationVerdict
from multi_agent import arena_blinding
from outcome_backfill import backfill_outcomes, render_backfill
from outcomes import WRITER_SIGNAL, capture_run_outcomes
from qualification import compile_qualifications, load_qualifications
from test_outcomes import OutcomeFixture

PASS = VerificationVerdict.PASSED
FAIL = VerificationVerdict.FAILED
INCONCLUSIVE = VerificationVerdict.INCONCLUSIVE
HISTORY = "2026-03-01T10:00:00.000000Z"
EPOCH = "2026-06-01T00:00:00Z"


class BackfillFixture(OutcomeFixture):
    def setUp(self):
        super().setUp()
        self.runtime = self.root / "runtime"
        self.source = self.root / "potato.db"
        self.stack = ExitStack()
        self.stack.enter_context(mock.patch("store._utc_now", return_value=HISTORY))
        self.addCleanup(self.stack.close)

    def judge(self, profiles, *, judge="judge-x", verdict="candidate_A", blind=True,
              judge_in_producers=False):
        """Un jugement Arena enregistré dans le store, avec ou sans audit d'aveuglement."""
        task_id = self.tasks["review"].id
        candidates = []
        for profile_id in profiles:
            attempt = self.store.create_attempt(task_id)
            location, sha = self._file(f"arena-{self._counter}-{profile_id}")
            candidates.append(self.store.record_artifact(
                self.run.id, ArtifactKind.REPORT, location, task_id=task_id,
                attempt_id=attempt.id, metadata={
                    "sha256": sha, "profile_id": profile_id, "model": f"model-{profile_id}",
                    "multi_agent_role": "arena_candidate",
                }))
            self._close(self.store.get_attempt(attempt.id))
        original = [item.id for item in candidates]
        blinding = arena_blinding(original, seed=f"seed-{self._counter}")
        attempt = self.store.create_attempt(task_id)
        content = json.dumps({"status": "completed", "role": "arena_judge",
                              "result": {"verdict": verdict}}).encode()
        self._counter += 1
        report = self.root / f"judge-{self._counter}.json"
        report.write_bytes(content)
        metadata = {
            "sha256": hashlib.sha256(content).hexdigest(), "profile_id": judge,
            "model": f"model-{judge}", "multi_agent_role": "arena_judge",
            "blind_mapping": dict(blinding["mapping"]),
        }
        if blind:
            metadata["arena_blinding"] = {
                **blinding, "blind": True, "judge_profile": judge,
                "judge_in_producers": judge_in_producers,
                "judge_same_model_as_producer": False,
                "judge_same_family_as_producer": False,
            }
        artifact = self.store.record_artifact(
            self.run.id, ArtifactKind.REPORT, str(report), task_id=task_id,
            attempt_id=attempt.id, metadata=metadata)
        self.store.record_verification(
            self.run.id, VerificationKind.POLICY, PASS, task_id=task_id,
            attempt_id=attempt.id, details={"artifact_id": artifact.id})
        self._close(self.store.get_attempt(attempt.id))
        return blinding

    def history(self):
        """Writer succès/échec/neutre, reviewer vrai/faux PASS, trois jugements Arena."""
        good = self.snapshot("writer-good", model_event="model-good", observed=["served-good"])
        self.checks(good, {"functional": PASS, "tests": PASS})
        bad = self.snapshot("writer-bad")
        self.checks(bad, {"functional": FAIL, "tests": PASS})
        unsure = self.snapshot("writer-unsure")
        self.checks(unsure, {"functional": INCONCLUSIVE, "tests": PASS},
                    reasons={"functional": "environment_error"})
        self.review(good, PASS, profile="reviewer-a")
        self.review(bad, PASS, profile="reviewer-b")
        self.judge(["alpha", "beta"])
        self.judge(["gamma", "delta"], blind=False)
        self.judge(["epsilon", "judge-y"], judge="judge-y", judge_in_producers=True)
        self.finish()

    def finish(self):
        self.store.set_run_state(self.run.id, RunState.RUNNING)
        self.store.set_run_state(self.run.id, RunState.FINISHED)

    def fingerprint(self):
        # La base et son journal s'il contient des pages. L'index -shm et un
        # journal vide, que SQLite crée pour tout lecteur, ne sont pas des données.
        return {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                for path in sorted(self.root.glob("potato.db*"))
                if not path.name.endswith("-shm") and path.stat().st_size > 0}

    def backfill(self, **kwargs):
        return backfill_outcomes(self.runtime, sources=[self.source], **kwargs)

    def rows(self):
        path = self.runtime / "governor.db"
        with closing(sqlite3.connect(path)) as connection:
            connection.row_factory = sqlite3.Row
            return [dict(row) for row in connection.execute(
                "SELECT * FROM outcome_observations ORDER BY dedup_key")]

    def compile(self, **kwargs):
        output = self.root / "qualifications.json"
        compile_qualifications(self.runtime, benchmark_root=self.root / "benchmark",
                               output=output, **kwargs)
        return load_qualifications(output), output.read_bytes()


class DryRunTests(BackfillFixture):
    def test_dry_run_writes_nothing_and_counts_everything(self):
        self.history()
        before = self.rows()
        report = self.backfill()
        self.assertEqual(self.rows(), before)
        self.assertEqual(report["mode"], "dry_run")
        self.assertEqual(report["runs_examined"], 1)
        self.assertEqual(report["counts"]["writer"],
                         {"failure": 1, "neutral": 1, "success": 1})
        self.assertEqual(report["counts"]["reviewer"], {"false_accept": 1, "true_accept": 1})
        self.assertEqual(report["counts"]["arena"], {"failure": 1, "neutral": 4, "success": 1})
        self.assertEqual(report["neutral_reasons"], {
            "environment_error": 1, "judge_in_producers": 2, "not_blind": 2})
        self.assertEqual((report["to_create"], report["created"], report["already_present"]),
                         (11, 0, 0))
        text = render_backfill(report)
        self.assertIn("would create: 11", text)
        self.assertIn("reviewer: true_accept=1 false_accept=1", text)

    def test_source_runtime_databases_are_never_modified(self):
        self.history()
        self.store.close()
        before = self.fingerprint()
        self.backfill()
        self.backfill(apply=True)
        self.assertEqual(self.fingerprint(), before)

    def test_no_model_is_called(self):
        self.history()
        forbidden = AssertionError("no process may be launched during a backfill")
        with mock.patch.object(subprocess, "Popen", side_effect=forbidden), \
                mock.patch.object(subprocess, "run", side_effect=forbidden):
            report = self.backfill(apply=True)
        self.assertEqual(report["created"], 11)


class SafetyTests(BackfillFixture):
    def test_unfinished_runs_are_ignored_until_they_conclude(self):
        good = self.snapshot("writer-good")
        self.checks(good, {"functional": PASS, "tests": PASS})
        report = self.backfill(apply=True)
        self.assertEqual((report["created"], report["ignored"]), (0, {"unfinished_run": 1}))
        self.finish()
        self.assertEqual(self.backfill(apply=True)["created"], 1)

    def test_missing_judge_report_is_ignored_not_recorded(self):
        self.judge(["alpha", "beta"])
        for report in self.root.glob("judge-*.json"):
            report.unlink()
        self.finish()
        result = self.backfill(apply=True)
        self.assertEqual(result["created"], 0)
        self.assertEqual(result["ignored"], {"missing_evidence:judge_report_unreadable": 2})


class ApplyTests(BackfillFixture):
    def test_apply_writes_exactly_the_planned_events_then_nothing(self):
        self.history()
        planned = self.backfill()
        first = self.backfill(apply=True)
        self.assertEqual(first["created"], planned["to_create"])
        self.assertEqual(len(self.rows()), planned["to_create"])
        self.assertEqual(first["backfill_outcomes_total"], 11)
        second = self.backfill(apply=True)
        self.assertEqual((second["created"], second["to_create"], second["already_present"]),
                         (0, 0, 11))
        self.assertEqual(len(self.rows()), 11)

    def test_rows_are_backfill_with_historical_time_and_full_source(self):
        self.history()
        self.backfill(apply=True)
        for row in self.rows():
            self.assertEqual(row["backfill"], 1)
            self.assertEqual(row["observed_at"], HISTORY)
            self.assertEqual(row["runtime_db"], str(self.source.resolve()))
            self.assertEqual(row["schema"], "potato.outcome.v1")
            self.assertEqual(row["task_type"], "bugfix.v1")
            self.assertEqual(json.loads(row["context_json"])["backfill_source"]["runtime_db"],
                             str(self.source.resolve()))
        good = [row for row in self.rows()
                if row["profile_id"] == "writer-good" and row["signal"] == WRITER_SIGNAL]
        self.assertEqual((good[0]["model_requested"], good[0]["model_served_json"]),
                         ("model-good", '["served-good"]'))
        self.assertEqual(good[0]["methodology"], "debug-first")

    def test_events_without_model_stay_valid(self):
        self.history()
        self.backfill(apply=True)
        [bad] = [row for row in self.rows()
                 if row["profile_id"] == "writer-bad" and row["signal"] == WRITER_SIGNAL]
        self.assertIsNone(bad["model_served_json"])
        payload, _ = self.compile()
        self.assertTrue(payload["qualifications"])

    def test_arena_rules_survive_the_backfill(self):
        self.history()
        self.backfill(apply=True)
        arena = {row["profile_id"]: (row["result"], row["neutral_reason"])
                 for row in self.rows() if row["signal"] == ARENA_SIGNAL}
        self.assertEqual(sorted(result for result, _ in
                                (arena["alpha"], arena["beta"])), ["failure", "success"])
        # Ancienne Arena sans audit : neutre, jamais succès ni échec.
        self.assertEqual(arena["gamma"], ("neutral", "not_blind"))
        self.assertEqual(arena["delta"], ("neutral", "not_blind"))
        # Juge producteur : neutre.
        self.assertEqual(arena["epsilon"], ("neutral", "judge_in_producers"))

    def test_recent_live_outcomes_are_not_duplicated_or_replaced(self):
        good = self.snapshot("writer-good")
        self.checks(good, {"functional": PASS, "tests": PASS})
        self.assertEqual(capture_run_outcomes(self.store, self.governor, self.run.id), 1)
        bad = self.snapshot("writer-bad")
        self.checks(bad, {"functional": FAIL, "tests": PASS})
        self.finish()
        report = self.backfill(apply=True)
        self.assertEqual((report["already_present"], report["created"]), (1, 1))
        rows = {row["profile_id"]: row for row in self.rows()}
        self.assertEqual(rows["writer-good"]["backfill"], 0)
        self.assertEqual(rows["writer-bad"]["backfill"], 1)


class CompilationTests(BackfillFixture):
    def test_evidence_since_excludes_history_without_losing_it(self):
        self.history()
        self.backfill(apply=True)
        payload, _ = self.compile(evidence_since={"writer-good": EPOCH})
        self.assertGreaterEqual(payload["excluded"]["outcome_before_epoch"], 1)
        self.assertEqual(len(self.rows()), 11)
        self.assertFalse([item for item in payload["qualifications"]
                          if item["profile_id"] == "writer-good"
                          and item["dimension"] == "outcome"])

    def test_compilation_after_backfill_is_deterministic(self):
        self.history()
        self.backfill(apply=True)
        _, first = self.compile()
        self.backfill(apply=True)
        _, second = self.compile()
        self.assertEqual(first, second)


if __name__ == "__main__":
    unittest.main()
