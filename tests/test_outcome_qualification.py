"""Lot 2 : les outcomes objectifs deviennent la qualité mesurée lue par la sélection.

Chaîne réelle : governor.db (outcome_observations) → compile_qualifications →
load_qualifications → PerformanceSnapshot → select_profile_for_role.
Profils fictifs uniquement.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import hashlib
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

import governor as governor_module
from execution_roles import evidence_keys
from governor import ResourceGovernor
from performance import PerformanceSnapshot
from qualification import compile_qualifications, load_qualifications, render_qualifications
from selection import POLICY_NAMES, select_profile_for_role

WRITER = "writer/official_recipes"
OLD = "2026-01-01T00:00:00.000000Z"
EPOCH = "2026-06-01T00:00:00Z"
NEW = "2026-09-01T00:00:00.000000Z"


def profile(profile_id, *, declared=0.5):
    return {
        "id": profile_id, "adapter": f"adapter-{profile_id}", "model": f"model-{profile_id}",
        "family": f"family-{profile_id}", "auth_ref": f"auth-{profile_id}",
        "options": {"available": True,
                    "qualifications": {"writer": declared, "reviewer": declared}},
        "capabilities": {"read_workspace": "validated", "review": "validated"},
    }


class OutcomeQualificationFixture(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name) / "runtime"
        self.governor = ResourceGovernor(self.root)
        self.output = Path(self.temp_dir.name) / "qualifications.json"
        self.benchmark = Path(self.temp_dir.name) / "benchmark"
        self.counter = 0

    def tearDown(self):
        self.temp_dir.cleanup()

    def outcome(self, profile_id, result, *, role="writer", signal=WRITER, at=NEW,
                task_type="bugfix.v1", methodology="debug-first"):
        self.counter += 1
        row = {
            "dedup_key": hashlib.sha256(f"k{self.counter}".encode()).hexdigest(),
            "runtime_db": "potato.db", "run_id": f"run-{self.counter}",
            "root_run_id": f"run-{self.counter}", "artifact_id": f"artifact-{self.counter}",
            "artifact_sha256": "a" * 64, "verification_ids": [f"v-{self.counter}"],
            "profile_id": profile_id, "role": role, "signal": signal, "result": result,
            "neutral_reason": "inconclusive" if result == "neutral" else None,
            "task_type": task_type, "methodology": methodology, "context": {},
        }
        with mock.patch.object(governor_module, "_now", return_value=at):
            self.assertEqual(self.governor.record_outcomes([row]), 1)

    def outcomes(self, profile_id, *, success=0, failure=0, neutral=0, **kwargs):
        for result, count in (("success", success), ("failure", failure), ("neutral", neutral)):
            for _ in range(count):
                self.outcome(profile_id, result, **kwargs)

    def launches(self, profile_id, count, *, role="writer"):
        for _ in range(count):
            self.governor.observe_provider(f"provider-{profile_id}", f"{profile_id}:access", {
                "profile_id": profile_id, "role": role, "technical_status": "completed",
                "error_code": None, "exit_code": 0, "duration_seconds": 1.0,
            })

    def compile(self, **kwargs):
        compile_qualifications(self.root, benchmark_root=self.benchmark,
                               output=self.output, **kwargs)
        return load_qualifications(self.output)

    def entry(self, payload, profile_id, dimension, key):
        found = [item for item in payload["qualifications"]
                 if (item["profile_id"], item["dimension"], item["key"])
                 == (profile_id, dimension, key)]
        return found[0] if found else None

    def choose(self, payload, role, profiles, *, policy="quality_first", keys=None):
        inventory = {item["id"]: item for item in profiles}
        return select_profile_for_role(
            inventory, role=role, required_capabilities={"read_workspace"},
            evidence_keys=evidence_keys(role) if keys is None else keys,
            declared_key=role, snapshot=PerformanceSnapshot(payload),
            policy=policy, count=len(inventory),
        )

    def raw_rows(self):
        with closing(sqlite3.connect(self.governor.database_path)) as connection:
            return connection.execute(
                "SELECT * FROM outcome_observations ORDER BY outcome_id").fetchall()


class CompilationTests(OutcomeQualificationFixture):
    def test_three_writer_successes_become_measured(self):
        self.outcomes("writer-a", success=3)
        entry = self.entry(self.compile(), "writer-a", "outcome", "writer")
        self.assertEqual(entry["status"], "measured")
        self.assertEqual((entry["sample_count"], entry["success_count"],
                          entry["task_failure_count"]), (3, 3, 0))
        self.assertEqual(entry["success_rate"], 1.0)
        self.assertEqual(len(entry["provenance"]["dedup_keys"]), 3)
        self.assertEqual(entry["provenance"]["by_task_type"],
                         {"bugfix.v1": {"success": 3, "failure": 0, "neutral": 0}})
        self.assertEqual(entry["provenance"]["by_methodology"],
                         {"debug-first": {"success": 3, "failure": 0, "neutral": 0}})

    def test_two_successes_stay_insufficient(self):
        self.outcomes("writer-a", success=2)
        entry = self.entry(self.compile(), "writer-a", "outcome", "writer")
        self.assertEqual(entry["status"], "insufficient_data")

    def test_writer_failure_really_lowers_quality(self):
        self.outcomes("writer-a", success=3)
        before = PerformanceSnapshot(self.compile()).evidence(
            "writer-a", evidence_keys("writer"))
        self.outcome("writer-a", "failure")
        after = PerformanceSnapshot(self.compile()).evidence(
            "writer-a", evidence_keys("writer"))
        self.assertEqual((before.dimension, before.quality), ("outcome", 1.0))
        self.assertEqual((after.dimension, after.quality), ("outcome", 0.75))

    def test_neutral_never_enters_the_counts(self):
        self.outcomes("writer-a", success=3, neutral=5)
        entry = self.entry(self.compile(), "writer-a", "outcome", "writer")
        self.assertEqual((entry["sample_count"], entry["success_count"]), (3, 3))
        self.assertEqual(entry["provenance"]["record_count"], 8)
        self.assertEqual(entry["provenance"]["neutral_count"], 5)
        self.assertEqual(entry["provenance"]["neutral_reasons"], {"inconclusive": 5})

    def test_only_neutrals_is_never_a_measure(self):
        self.outcomes("writer-a", neutral=6)
        entry = self.entry(self.compile(), "writer-a", "outcome", "writer")
        self.assertEqual((entry["sample_count"], entry["status"]), (0, "insufficient_data"))
        self.assertIsNone(PerformanceSnapshot(self.compile()).evidence(
            "writer-a", evidence_keys("writer")).quality)

    def test_evidence_since_excludes_older_outcomes(self):
        self.outcomes("writer-a", failure=4, at=OLD)
        self.outcomes("writer-a", success=3, at=NEW)
        self.outcomes("writer-b", failure=2, at=OLD)
        payload = self.compile(evidence_since={"writer-a": EPOCH})
        entry = self.entry(payload, "writer-a", "outcome", "writer")
        self.assertEqual((entry["sample_count"], entry["success_count"]), (3, 3))
        self.assertEqual(entry["evidence_since"], EPOCH)
        self.assertEqual(payload["excluded"]["outcome_before_epoch"], 4)
        [epoch] = payload["epochs"]
        self.assertEqual((epoch["excluded_outcome_count"], epoch["kept_outcome_count"]), (4, 3))
        # Un profil sans époque garde tout son historique.
        self.assertEqual(self.entry(payload, "writer-b", "outcome", "writer")["sample_count"], 2)

    def test_false_accept_is_compiled_and_read_by_selection(self):
        signal = {"failure": "control/false_accept", "success": "control/true_accept"}
        for result, count in (("failure", 3), ("success", 1)):
            for _ in range(count):
                self.outcome("reviewer-a", result, role="reviewer", signal=signal[result])
        payload = self.compile()
        entry = self.entry(payload, "reviewer-a", "control", "false_accept")
        self.assertEqual((entry["false_accept_count"], entry["true_accept_count"],
                          entry["sample_count"], entry["status"]), (3, 1, 4, "measured"))
        self.assertEqual(PerformanceSnapshot(payload).false_accept_rate("reviewer-a"), 0.75)
        # Les contrôles ne deviennent jamais un outcome/<rôle>.
        self.assertIsNone(self.entry(payload, "reviewer-a", "outcome", "reviewer"))
        decision = self.choose(payload, "reviewer", [profile("reviewer-a")])
        self.assertEqual(decision.merits[0].as_dict()["false_accept_rate"], 0.75)

    def test_unattributed_outcomes_are_counted_not_scored(self):
        self.outcomes("writer-a", success=3)
        self.outcome(None, "neutral")
        payload = self.compile()
        self.assertEqual(payload["excluded"]["outcome_unattributed"], 1)
        self.assertEqual(payload["sources"]["outcome_observations"]["record_count"], 4)

    def test_recompilation_is_deterministic_and_raw_events_untouched(self):
        self.outcomes("writer-a", success=3, failure=1, neutral=2)
        self.outcomes("reviewer-a", success=3, role="reviewer", signal="control/true_accept")
        rows = self.raw_rows()
        self.compile()
        first = self.output.read_bytes()
        self.compile()
        self.assertEqual(first, self.output.read_bytes())
        self.assertEqual(rows, self.raw_rows())
        payload = load_qualifications(self.output)
        rendered = render_qualifications(payload, file_digest="0" * 64)
        self.assertIn("outcome/writer: measured samples=4 success=3 task_failures=1 neutral=2",
                      rendered)
        self.assertIn("control/false_accept: measured samples=3 false_accepts=0", rendered)

    def test_no_outcome_keeps_the_artifact_byte_for_byte(self):
        self.launches("writer-a", 4)
        legacy = Path(self.temp_dir.name) / "legacy"
        legacy.mkdir()
        shutil.copy(self.governor.database_path, legacy / "governor.db")
        with closing(sqlite3.connect(legacy / "governor.db")) as connection:
            for name in ("outcome_observations_no_duplicate", "outcome_observations_no_update",
                         "outcome_observations_no_delete"):
                connection.execute(f"DROP TRIGGER {name}")
            connection.execute("DROP TABLE outcome_observations")
            connection.commit()
        self.compile()
        with_empty_table = self.output.read_bytes()
        compile_qualifications(legacy, benchmark_root=self.benchmark, output=self.output)
        self.assertEqual(with_empty_table, self.output.read_bytes())
        self.assertNotIn(b"outcome", with_empty_table)


class SelectionTests(OutcomeQualificationFixture):
    def test_measured_outcome_takes_priority_over_technical_completion(self):
        # Les deux terminent toujours techniquement ; seul l'un réussit les recettes.
        self.launches("writer-a", 10)
        self.launches("writer-b", 10)
        self.outcomes("writer-a", success=1, failure=9)
        self.outcomes("writer-b", success=9, failure=1)
        payload = self.compile()
        view = PerformanceSnapshot(payload)
        self.assertEqual(view.evidence("writer-a", evidence_keys("writer")).dimension, "outcome")
        decision = self.choose(payload, "writer",
                               [profile("writer-a", declared=0.9), profile("writer-b", declared=0.1)])
        self.assertEqual(decision.selected, "writer-b")
        self.assertEqual(decision.confidence, "measured")
        self.assertEqual(decision.merits[0].evidence.dimension, "outcome")

    def test_before_outcomes_the_same_case_ties_and_falls_on_declared(self):
        self.launches("writer-a", 10)
        self.launches("writer-b", 10)
        decision = self.choose(self.compile(), "writer",
                               [profile("writer-a", declared=0.9), profile("writer-b", declared=0.1)])
        self.assertEqual(decision.selected, "writer-a")
        self.assertEqual(decision.merits[0].evidence.dimension, "role")

    def test_insufficient_outcome_leaves_technical_fallback(self):
        self.launches("writer-a", 5)
        self.outcomes("writer-a", success=1, failure=1)
        view = PerformanceSnapshot(self.compile())
        evidence = view.evidence("writer-a", evidence_keys("writer"))
        self.assertEqual((evidence.dimension, evidence.status), ("role", "measured"))

    def test_insufficient_outcome_does_not_replace_weak_technical_evidence(self):
        self.launches("writer-a", 2)
        self.outcomes("writer-a", success=1)
        evidence = PerformanceSnapshot(self.compile()).evidence(
            "writer-a", evidence_keys("writer"))
        self.assertEqual((evidence.dimension, evidence.status), ("role", "insufficient_data"))

    def test_quality_first_prefers_better_objective_quality(self):
        self.outcomes("writer-a", success=4, failure=16)
        self.outcomes("writer-b", success=18, failure=2)
        decision = self.choose(self.compile(), "writer",
                               [profile("writer-a", declared=1.0), profile("writer-b", declared=0.0)])
        self.assertEqual(decision.ranked, ("writer-b", "writer-a"))
        self.assertIn("evidence=writer", decision.rationale[-1])

    def test_small_indistinguishable_outcomes_keep_existing_tiering(self):
        # 3/3 contre 2/3 : Wilson ne sépare pas, le déclaratif départage comme avant.
        self.outcomes("writer-a", success=2, failure=1)
        self.outcomes("writer-b", success=3)
        decision = self.choose(self.compile(), "writer",
                               [profile("writer-a", declared=0.9), profile("writer-b", declared=0.1)])
        self.assertEqual(decision.selected, "writer-a")

    def test_bug_fix_task_type_reads_writer_outcomes_first(self):
        keys = evidence_keys("bug_fix")
        first_other = next(index for index, item in enumerate(keys) if item[0] != "outcome")
        self.assertIn(("outcome", "writer"), keys[:first_other])
        self.assertLess(keys.index(("outcome", "writer")), keys.index(("benchmark_category", "bug")))
        self.assertEqual(evidence_keys("writer")[0], ("outcome", "writer"))

    def test_without_outcomes_every_policy_ranks_exactly_as_before(self):
        self.launches("writer-a", 6)
        self.launches("writer-b", 3)
        self.launches("writer-c", 1)
        payload = self.compile()
        profiles = [profile("writer-a", declared=0.2), profile("writer-b", declared=0.8),
                    profile("writer-c", declared=0.5)]
        legacy_keys = tuple(item for item in evidence_keys("writer") if item[0] != "outcome")
        for policy in POLICY_NAMES:
            with self.subTest(policy=policy):
                now = self.choose(payload, "writer", profiles, policy=policy)
                before = self.choose(payload, "writer", profiles, policy=policy, keys=legacy_keys)
                self.assertEqual(now.ranked, before.ranked)
                self.assertEqual([item.as_dict() for item in now.merits],
                                 [item.as_dict() for item in before.merits])


if __name__ == "__main__":
    unittest.main()
