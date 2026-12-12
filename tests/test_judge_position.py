"""S5 : biais de position A/B du juge, relu dans les observations, sans rien écrire.

Règle figée du contrat V2 : test binomial exact bilatéral contre 1/2, seuil 0,05.
Aucun appel de modèle ; bases governor temporaires.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import contextlib
import hashlib
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import potato
from governor import ResourceGovernor
from judge_position import binomial_two_sided, judge_positions, render


def runtime(root, judgments):
    """Base governor réelle avec, par jugement, les deux observations du candidat."""
    governor = ResourceGovernor(root)
    with sqlite3.connect(governor.database_path) as connection:
        for index, (run, judge, winner, count, neutral) in enumerate(judgments):
            for label in ("candidate_A", "candidate_B"):
                result = "neutral" if neutral else ("success" if label == winner else "failure")
                context = {"candidate_label": label, "winner_label": winner,
                           "compared_count": count, "judge_report_artifact_id": judge}
                connection.execute(
                    "INSERT INTO outcome_observations (outcome_id, dedup_key, schema, "
                    "observed_at, runtime_db, run_id, root_run_id, artifact_id, "
                    "verification_ids_json, role, signal, result, neutral_reason, context_json) "
                    "VALUES (?, ?, 'potato.outcome.v1', '2026-10-18T00:00:00Z', 'r.db', ?, ?, "
                    "?, '[]', 'arena_candidate', 'arena_comparison', ?, ?, ?)",
                    (f"{run}-{judge}-{label}", f"{run}-{judge}-{label}", run, run,
                     f"art-{index}-{label}", result, neutral, json.dumps(context)))
    return governor.database_path


class BinomialTests(unittest.TestCase):
    def test_exact_two_sided_values(self):
        self.assertAlmostEqual(binomial_two_sided(12, 18), 0.2379, places=4)
        self.assertAlmostEqual(binomial_two_sided(9, 14), 0.4240, places=4)
        self.assertAlmostEqual(binomial_two_sided(9, 10), 0.0215, places=4)
        self.assertAlmostEqual(binomial_two_sided(1, 10), 0.0215, places=4)
        self.assertEqual(binomial_two_sided(5, 10), 1.0)
        self.assertEqual(binomial_two_sided(0, 0), 1.0)


class JudgePositionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_counts_each_decisive_two_candidate_judgment_once(self):
        first = runtime(self.root / "a", [
            ("r1", "j1", "candidate_A", 2, None), ("r2", "j2", "candidate_B", 2, None),
            ("r3", "j3", "candidate_A", 2, "tie"),               # neutre : ignoré
            ("r4", "j4", "candidate_A", 3, None)])               # trois candidats : ignoré
        copy = runtime(self.root / "b", [("r1", "j1", "candidate_A", 2, None)])  # même jugement
        report = judge_positions([first, copy, self.root / "absent" / "governor.db"])
        self.assertEqual((report["judgments"], report["candidate_A"], report["candidate_B"]),
                         (2, 1, 1))
        self.assertFalse(report["significant"])
        self.assertEqual(len(report["sources"]), 2)

    def test_a_demonstrated_bias_is_reported_as_significant(self):
        database = runtime(self.root / "a", [
            (f"r{i}", f"j{i}", "candidate_A" if i < 9 else "candidate_B", 2, None)
            for i in range(10)])
        report = judge_positions([database])
        self.assertTrue(report["significant"])
        self.assertIn("SIGNIFICATIF", "\n".join(render(report)))

    def test_reading_writes_nothing(self):
        # Base et journal WAL intacts ; « -shm » n'est que l'index mémoire de SQLite.
        database = runtime(self.root / "a", [("r1", "j1", "candidate_A", 2, None)])

        def digests():
            return {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                    for path in database.parent.iterdir() if not path.name.endswith("-shm")}

        before = digests()
        judge_positions([database])
        self.assertEqual(digests(), before)

    def test_the_cli_shows_the_indicator(self):
        runtime(self.root / "a", [("r1", "j1", "candidate_A", 2, None),
                                  ("r2", "j2", "candidate_A", 2, None)])
        output = io.StringIO()
        argv = ["potato", "outcomes", "judge-position", "--runtime-root", str(self.root / "a")]
        with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(output):
            potato.run_outcomes_command(argv[2:])
        text = output.getvalue()
        self.assertIn("2 jugements décisifs à deux candidats, A 2 / B 0", text)
        self.assertIn("p = 0.500", text)
        self.assertIn("aucun biais de position démontré", text)

    def test_no_judgment_says_so(self):
        self.assertIn("aucun jugement", render(judge_positions([]))[0])


if __name__ == "__main__":
    unittest.main()
