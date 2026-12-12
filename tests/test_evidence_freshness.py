"""I2, partie hors ligne : fraîcheur des mesures, datées par la naissance de leur preuve.

Une observation garde sa date d'origine, son origine, son rôle et son type de tâche.
Une observation ancienne ne devient jamais une preuve actuelle parce qu'elle a été
relue, rattrapée ou notée plus tard. La fenêtre écarte du calcul sans rien effacer ;
sans fenêtre déclarée, rien n'est écarté. Politique et seuils inchangés.
Profils fictifs, aucun appel de modèle.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import hashlib
import json
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

import governor as governor_module

from qualification import (QualificationError, compile_qualifications, load_qualifications,
                           promote_candidate, snapshot_freshness)

try:
    from tests.test_outcome_qualification import WRITER, OutcomeQualificationFixture, profile
except ImportError:
    from test_outcome_qualification import WRITER, OutcomeQualificationFixture, profile

GRID = "grid/independent"
AS_OF = "2026-10-18T00:00:00Z"
RECENT = "2026-10-10T00:00:00.000000Z"
OLD = "2026-08-01T00:00:00.000000Z"
TODAY = "2026-10-17T12:00:00.000000Z"


class FreshnessTests(OutcomeQualificationFixture):
    def runtime_db(self, artifacts):
        """Base runtime minimale : la date de naissance des artefacts mesurés."""
        path = Path(self.temp_dir.name) / "runtime.db"
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute("CREATE TABLE IF NOT EXISTS artifacts "
                               "(id TEXT PRIMARY KEY, created_at TEXT)")
            connection.executemany("INSERT INTO artifacts VALUES (?, ?)", artifacts.items())
        return str(path)

    def graded(self, profile_id, result, artifact, runtime_db, *, at=TODAY):
        """Note de grille enregistrée aujourd'hui pour un artefact plus ancien."""
        self.counter += 1
        row = {"dedup_key": hashlib.sha256(f"g{self.counter}".encode()).hexdigest(),
               "runtime_db": runtime_db, "run_id": f"run-{self.counter}",
               "root_run_id": f"run-{self.counter}", "artifact_id": artifact,
               "artifact_sha256": None, "verification_ids": [], "profile_id": profile_id,
               "role": "writer", "signal": GRID, "result": result, "neutral_reason": None,
               "task_type": "bugfix.v1", "methodology": "debug-first", "context": {}}
        with mock.patch.object(governor_module, "_now", return_value=at):
            self.assertEqual(self.governor.record_outcomes([row]), 1)

    def writer(self, payload, profile_id, key="writer"):
        return self.entry(payload, profile_id, "outcome", key)

    def test_without_a_window_nothing_is_excluded_and_dates_are_shown(self):
        self.outcomes("p1", success=3, at=OLD)
        self.outcomes("p1", success=1, at=RECENT)
        payload = self.compile()
        self.assertNotIn("freshness", payload)
        entry = self.writer(payload, "p1")
        self.assertEqual(entry["sample_count"], 4)
        self.assertEqual(entry["provenance"]["evidence_window"], {
            "oldest": "2026-08-01T00:00:00+00:00", "newest": "2026-10-10T00:00:00+00:00",
            "bases": {"recorded": 4}})

    def test_old_evidence_leaves_the_computation_but_stays_recorded(self):
        self.outcomes("p1", success=3, at=OLD)
        self.outcomes("p1", success=3, failure=1, at=RECENT)
        before = self.raw_rows()
        payload = self.compile(max_evidence_age_days=30, as_of=AS_OF)
        entry = self.writer(payload, "p1")
        self.assertEqual((entry["sample_count"], entry["success_count"]), (4, 3))
        self.assertEqual(payload["freshness"]["excluded_stale_count"], 3)
        self.assertEqual(payload["freshness"]["max_age_days"], 30)
        self.assertEqual(payload["sources"]["outcome_observations"]["record_count"], 7)
        self.assertEqual(self.raw_rows(), before)  # rien d'effacé ni de réécrit

    def test_a_grade_recorded_today_for_old_work_is_not_current_evidence(self):
        runtime_db = self.runtime_db({"old-work": "2026-08-02T10:00:00.000000Z",
                                      "new-work": "2026-10-12T10:00:00.000000Z"})
        for index in range(3):
            self.graded("p1", "success", "old-work", runtime_db)
        self.graded("p1", "success", "new-work", runtime_db)
        payload = self.compile(max_evidence_age_days=30, as_of=AS_OF)
        entry = self.writer(payload, "p1")
        self.assertEqual(entry["sample_count"], 1)
        self.assertEqual(entry["provenance"]["evidence_window"]["bases"], {"artifact": 1})
        self.assertEqual(payload["freshness"]["excluded_stale_count"], 3)

    def test_a_grade_whose_origin_cannot_be_read_is_undated(self):
        self.graded("p1", "success", "lost-work", str(Path(self.temp_dir.name) / "gone.db"))
        self.assertEqual(self.writer(self.compile(), "p1")["sample_count"], 1)
        payload = self.compile(max_evidence_age_days=30, as_of=AS_OF)
        self.assertIsNone(self.writer(payload, "p1"))
        self.assertEqual(payload["freshness"]["excluded_undated_count"], 1)

    def test_a_backfill_keeps_its_historical_time(self):
        row = {"dedup_key": "b" * 64, "runtime_db": "potato.db", "run_id": "old-run",
               "root_run_id": "old-run", "artifact_id": "old-artifact", "artifact_sha256": None,
               "verification_ids": [], "profile_id": "p1", "role": "writer", "signal": WRITER,
               "result": "success", "neutral_reason": None, "task_type": "bugfix.v1",
               "methodology": "debug-first", "context": {}, "backfill": True}
        self.governor.record_backfill_outcomes([(row, OLD)])
        payload = self.compile(max_evidence_age_days=30, as_of=AS_OF)
        self.assertIsNone(self.writer(payload, "p1"))
        self.assertEqual(payload["freshness"]["excluded_stale_count"], 1)
        bases = self.writer(self.compile(), "p1")["provenance"]["evidence_window"]["bases"]
        self.assertEqual(bases, {"historical": 1})

    def test_two_models_of_one_provider_keep_separate_dated_measures(self):
        self.outcomes("anthropic-opus", success=3, at=RECENT)
        self.outcomes("anthropic-sonnet", success=3, at=OLD)
        self.outcomes("anthropic-sonnet", failure=3, at=RECENT)
        payload = self.compile(max_evidence_age_days=30, as_of=AS_OF)
        opus, sonnet = (self.writer(payload, name)
                        for name in ("anthropic-opus", "anthropic-sonnet"))
        self.assertEqual((opus["sample_count"], opus["success_count"]), (3, 3))
        self.assertEqual((sonnet["sample_count"], sonnet["success_count"]), (3, 0))
        profiles = [profile("anthropic-opus"), profile("anthropic-sonnet")]
        self.assertEqual(self.choose(payload, "writer", profiles).ranked[0], "anthropic-opus")

    def test_status_turns_stale_when_evidence_ages_out(self):
        self.outcomes("p1", success=3, at="2026-09-01T00:00:00.000000Z")
        active = Path(self.temp_dir.name) / "active.json"
        compile_qualifications(self.root, benchmark_root=self.benchmark, output=active,
                               max_evidence_age_days=30, as_of="2026-09-05T00:00:00Z")
        report = snapshot_freshness(active, self.root, benchmark_root=self.benchmark,
                                    max_evidence_age_days=30)
        self.assertTrue(report["stale"])
        self.assertTrue(report["freshness_changed"])
        self.assertEqual(report["source_changes"], [])

    def test_promotion_replays_the_same_window_and_refuses_another(self):
        self.outcomes("p1", success=3, at=RECENT)
        candidate = Path(self.temp_dir.name) / "candidate.json"
        compile_qualifications(self.root, benchmark_root=self.benchmark, output=candidate,
                               max_evidence_age_days=30, as_of=AS_OF)
        digest = hashlib.sha256(candidate.read_bytes()).hexdigest()
        active = Path(self.temp_dir.name) / "active.json"
        history = Path(self.temp_dir.name) / "history"
        with self.assertRaisesRegex(QualificationError, "freshness window"):
            promote_candidate(candidate, digest, active, self.root, history_root=history,
                              benchmark_root=self.benchmark, max_evidence_age_days=60)
        self.assertFalse(active.exists())
        record = promote_candidate(candidate, digest, active, self.root, history_root=history,
                                   benchmark_root=self.benchmark, max_evidence_age_days=30)
        self.assertEqual(record["freshness"]["as_of"], "2026-10-18T00:00:00+00:00")
        self.assertEqual(load_qualifications(active), load_qualifications(candidate))

    def test_window_must_be_a_positive_integer(self):
        for value in (0, -1, "30", 2.5, True):
            with self.subTest(value=value), self.assertRaises(QualificationError):
                self.compile(max_evidence_age_days=value)


if __name__ == "__main__":
    unittest.main()
