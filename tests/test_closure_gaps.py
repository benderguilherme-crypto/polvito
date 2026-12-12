"""Écarts fonctionnels fermés au 15 oct. 2026 : qualité par rôle (grille indépendante),
rédacteurs Swarm classés par le sélecteur commun, actualisation gouvernée des mesures.
Aucun appel de modèle.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

import parallel_write as pw
from graded_outcomes import GRID_SIGNAL, GradeError, grid_events, load_grade
from models import VerificationVerdict
from outcomes import FALSE_ACCEPT_SIGNAL, TRUE_ACCEPT_SIGNAL
from qualification import (QualificationError, _outcome_qualifications, compile_qualifications,
                           promote_candidate, version_conflicts)
from selection import calibrated_policy
from test_outcomes import OutcomeFixture
from test_selection_calibration import outcome, profile, snapshot

GRID_SHA = "a" * 64


def grade_of(*items, grader="deterministic"):
    return {"schema": "potato.independent_grade.v1", "grid_id": "grid-T", "grid_sha256": GRID_SHA,
            "grader": grader, "artifacts": [
                {"artifact_id": artifact.id, "artifact_sha256": artifact.metadata["sha256"],
                 "grade": mark} for artifact, mark in items]}


class GridOutcomes(OutcomeFixture):
    def synthesis(self, author="synth-a"):
        return self.snapshot(author, extra={"multi_agent_role": "architecture_synthesizer"})

    def events(self, grade):
        found, skipped = grid_events(self.store, self.run.id, grade)
        return [(item.signal, item.role, item.profile_id, item.result) for item in found], skipped

    def test_the_synthesizer_is_judged_on_its_own_artifact(self):
        for mark, result in (("PASS", "success"), ("FAIL", "failure"), ("NEUTRAL", "neutral")):
            with self.subTest(mark=mark):
                artifact = self.synthesis()
                found, _ = self.events(grade_of((artifact, mark)))
                self.assertEqual(found, [(GRID_SIGNAL, "synthesizer", "synth-a", result)])

    def test_a_global_ready_credits_nobody_else(self):
        candidate = self.snapshot("cand-b", extra={"multi_agent_role": "arena_candidate"})
        artifact = self.synthesis()
        found, _ = self.events(grade_of((artifact, "PASS")))
        self.assertNotIn("cand-b", [item[2] for item in found])
        self.assertEqual(len(found), 1)
        self.assertTrue(candidate.id)

    def test_the_reviewer_is_judged_on_the_correctness_of_its_verdict(self):
        cases = {
            (VerificationVerdict.PASSED, "FAIL"): [(GRID_SIGNAL, "failure"),
                                                   (FALSE_ACCEPT_SIGNAL, "failure")],
            (VerificationVerdict.PASSED, "PASS"): [(GRID_SIGNAL, "success"),
                                                   (TRUE_ACCEPT_SIGNAL, "success")],
            (VerificationVerdict.FAILED, "FAIL"): [(GRID_SIGNAL, "success")],
            # Une grille partielle ne réfute pas un rejet : neutre, jamais un échec.
            (VerificationVerdict.FAILED, "PASS"): [(GRID_SIGNAL, "neutral")],
        }
        for (verdict, mark), expected in cases.items():
            with self.subTest(verdict=verdict, mark=mark):
                artifact = self.synthesis()
                review = self.review(artifact, verdict, profile=f"rev-{mark}-{verdict.value}")
                found, _ = self.events(grade_of((artifact, mark)))
                mine = [(signal, result) for signal, role, who, result in found
                        if who == f"rev-{mark}-{verdict.value}"]
                self.assertEqual(mine, expected)
                self.assertTrue(review.id)

    def test_unattributable_artifacts_stay_unmeasured(self):
        artifact = self.synthesis()
        unknown = self.snapshot("x", extra={"multi_agent_role": "something_else"})
        grade = grade_of((artifact, "PASS"), (unknown, "PASS"))
        grade["artifacts"][0]["artifact_sha256"] = "b" * 64
        found, skipped = self.events(grade)
        self.assertEqual(found, [])
        self.assertEqual(sorted(item["reason"] for item in skipped),
                         ["artifact_sha256_mismatch", "unknown_execution_role"])

    def test_a_model_graded_grid_is_refused(self):
        path = Path(self.temp_dir.name) / "grade.json"
        path.write_text(json.dumps(grade_of((self.synthesis(), "PASS"), grader="model")))
        with self.assertRaises(GradeError):
            load_grade(path)

    def test_recording_is_idempotent_and_compiles_to_role_measures(self):
        artifact = self.synthesis()
        self.review(artifact, VerificationVerdict.PASSED, profile="rev-a")
        grade = grade_of((artifact, "PASS"))
        found, _ = grid_events(self.store, self.run.id, grade)
        self.assertEqual(self.governor.record_outcomes(found), 3)
        again, _ = grid_events(self.store, self.run.id, grade)
        self.assertEqual(self.governor.record_outcomes(again), 0)
        rows = [{**item.as_row(), "dedup_key": item.dedup_key} for item in found]
        keys = {(entry["profile_id"], entry["dimension"], entry["key"], entry["status"])
                for entry in _outcome_qualifications(rows, min_samples=3)}
        self.assertIn(("synth-a", "outcome", "synthesizer", "insufficient_data"), keys)
        self.assertIn(("rev-a", "outcome", "reviewer", "insufficient_data"), keys)
        self.assertIn(("rev-a", "control", "false_accept", "insufficient_data"), keys)


class SwarmWriters(unittest.TestCase):
    POOL = ["w-one", "w-two", "reader"]

    def profiles(self):
        return {"w-one": profile("w-one", writer=True), "w-two": profile("w-two", writer=True),
                "reader": profile("reader", quals={"feature": 1.0})}

    def test_without_engine_the_pool_order_is_kept(self):
        self.assertEqual(pw.rank_writers(self.POOL, self.profiles()), (["w-one", "w-two"], None))

    def test_two_qualified_writers_are_ranked_by_measured_writer_outcomes(self):
        view = snapshot(outcome("w-one", "writer/feature", passed=1, failed=9),
                        outcome("w-two", "writer/feature", passed=10),
                        outcome("reader", "writer/feature", passed=10))
        ranked, decision = pw.rank_writers(self.POOL, self.profiles(), snapshot=view,
                                           policy=calibrated_policy("quality_first", scope="run"))
        self.assertEqual(ranked, ["w-two", "w-one"])
        self.assertEqual(decision["role"], "feature")
        # Les mesures ne donnent jamais la permission d'écrire.
        self.assertNotIn("reader", ranked)
        self.assertEqual(pw.assign_writers([pw.Unit("a", "", ()), pw.Unit("b", "", ()),
                                            pw.Unit("c", "", ())], ranked)[0].writer, "w-two")

    def test_codex_alone_stays_the_only_real_writer(self):
        profiles = self.profiles()
        profiles["w-two"]["capabilities"]["write_isolated_workspace"] = "rejected"
        ranked, _ = pw.rank_writers(self.POOL, profiles, snapshot=snapshot(), policy="quality_first")
        self.assertEqual(ranked, ["w-one"])


def measure(profile_id, models):
    return {"profile_id": profile_id, "dimension": "outcome", "key": "writer",
            "provenance": {"by_model_requested": {item: {"success": 1} for item in models}}}


class GovernedRefresh(unittest.TestCase):
    def test_version_mixes_and_outdated_models_are_reported(self):
        payload = {"qualifications": [measure("p", ["m1", "m2"]), measure("q", ["m1"]),
                                      measure("r", ["m1", "unknown"])]}
        reasons = {(item["profile_id"], item["reason"]) for item in version_conflicts(
            payload, {"q": {"model": "m2"}, "r": {"model": "m1"}})}
        self.assertIn(("p", "several_models_in_one_measure"), reasons)
        self.assertIn(("q", "measured_model_is_not_the_current_model"), reasons)
        self.assertNotIn("r", {item[0] for item in reasons})

    def test_promotion_is_explicit_reproducible_and_reversible(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "runtime").mkdir()
            bench = root / "bench"
            bench.mkdir()
            (bench / "results.jsonl").write_text("")
            active = root / "active.json"
            compile_qualifications(root / "runtime", benchmark_root=bench, output=active)
            before = active.read_bytes()
            candidate = root / "candidate.json"
            compile_qualifications(root / "runtime", benchmark_root=bench, output=candidate)
            sha = hashlib.sha256(candidate.read_bytes()).hexdigest()
            history = root / "history"
            with self.assertRaises(QualificationError):
                promote_candidate(candidate, "0" * 64, active, root / "runtime",
                                  history_root=history, benchmark_root=bench)
            tampered = root / "tampered.json"
            data = json.loads(candidate.read_text())
            data["min_samples"] = 5
            tampered.write_text(json.dumps(data))
            with self.assertRaises(QualificationError):
                promote_candidate(tampered, hashlib.sha256(tampered.read_bytes()).hexdigest(),
                                  active, root / "runtime", history_root=history,
                                  benchmark_root=bench)
            self.assertEqual(active.read_bytes(), before)  # refus : rien n'a changé
            record = promote_candidate(candidate, sha, active, root / "runtime",
                                       history_root=history, benchmark_root=bench)
            self.assertEqual(hashlib.sha256(active.read_bytes()).hexdigest(), sha)
            self.assertEqual(record["previous_sha256"], hashlib.sha256(before).hexdigest())
            kept = [item for item in history.iterdir() if item.name.endswith(".json")]
            self.assertEqual([item.read_bytes() for item in kept], [before])
            self.assertEqual(len((history / "promotions.jsonl").read_text().splitlines()), 1)


if __name__ == "__main__":
    unittest.main()
