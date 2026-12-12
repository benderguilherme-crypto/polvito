"""Clôture du moteur (15 oct. 2026), sans aucun appel de modèle :

* boucle d'apprentissage complète, hors ligne : outcome noté par une grille
  indépendante → mesure compilée → candidat → promotion gouvernée → la sélection
  suivante change, et seulement quand la preuve sépare les profils ;
* `swarm-write prepare` lit le sélecteur dans la lecture demandée pour ce plan ;
* une branche conditionnelle non lancée s'affiche « skipped », pas « failed ».
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import contextlib
import hashlib
import io
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace

import parallel_write_command as pwc
import potato
from execution_roles import evidence_keys
from graded_outcomes import grid_events
from parallel_write import ParallelWriteRefused
from performance import PerformanceSnapshot
from program import Frontier
from qualification import compile_qualifications, promote_candidate
from selection import calibrated_policy, select_profile_for_role
from test_closure_gaps import grade_of
from test_outcomes import OutcomeFixture
from test_selection_calibration import profile

POLICY = calibrated_policy("quality_first", scope="run")
# Notes déclarées volontairement inverses de la future preuve.
INVENTORY = {"weak": profile("weak", quals={"synthesis": 1.0}),
             "strong": profile("strong", quals={"synthesis": 0.5})}


def synthesis_choice(snapshot):
    return select_profile_for_role(
        INVENTORY, role="synthesis", required_capabilities={"read_workspace"},
        evidence_keys=evidence_keys("synthesis"), declared_key="synthesis",
        snapshot=snapshot, policy=POLICY, count=2)


class LearningLoop(OutcomeFixture):
    def graded(self, author, mark, count):
        for _ in range(count):
            artifact = self.snapshot(author, extra={"multi_agent_role": "architecture_synthesizer"})
            events, _ = grid_events(self.store, self.run.id, grade_of((artifact, mark)))
            self.governor.record_outcomes(events)

    def test_verified_results_change_the_next_selection_only_through_promotion(self):
        bench = self.root / "bench"
        bench.mkdir()
        (bench / "results.jsonl").write_text("")
        active = self.root / "active.json"
        compile_qualifications(self.root / "runtime", benchmark_root=bench, output=active)
        before = synthesis_choice(PerformanceSnapshot.load(active))
        self.assertEqual(before.ranked[0], "weak")  # aucune preuve : note déclarée
        self.assertEqual(before.as_dict()["order_basis"]["rule"], "unmeasured")

        self.graded("strong", "PASS", 10)
        self.graded("weak", "FAIL", 10)
        candidate = self.root / "candidate.json"
        compile_qualifications(self.root / "runtime", benchmark_root=bench, output=candidate)
        # Le candidat existe, mais rien ne change tant qu'il n'est pas promu.
        self.assertEqual(synthesis_choice(PerformanceSnapshot.load(active)).ranked[0], "weak")
        sha = hashlib.sha256(candidate.read_bytes()).hexdigest()
        promote_candidate(candidate, sha, active, self.root / "runtime",
                          history_root=self.root / "history", benchmark_root=bench)
        after = synthesis_choice(PerformanceSnapshot.load(active))
        self.assertEqual(after.ranked[0], "strong")
        self.assertTrue(after.leader_separated)
        self.assertEqual(after.as_dict()["order_basis"]["rule"], "separated")

    def test_too_few_graded_results_stay_a_declared_tie_break(self):
        bench = self.root / "bench"
        bench.mkdir()
        (bench / "results.jsonl").write_text("")
        self.graded("strong", "PASS", 3)
        self.graded("weak", "FAIL", 3)
        candidate = self.root / "candidate.json"
        compile_qualifications(self.root / "runtime", benchmark_root=bench, output=candidate)
        decision = synthesis_choice(PerformanceSnapshot.load(candidate))
        self.assertFalse(decision.leader_separated)  # 3/3 contre 0/3 : pas une hiérarchie


class SwarmWriteReading(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        (root / "runtime").mkdir()
        (root / "bench").mkdir()
        (root / "bench" / "results.jsonl").write_text("")
        self.snapshot = root / "frozen.json"
        compile_qualifications(root / "runtime", benchmark_root=root / "bench",
                               output=self.snapshot)
        self.sha = hashlib.sha256(self.snapshot.read_bytes()).hexdigest()
        self.isolated = root / "trial-runtime"

    def tearDown(self):
        self.temp.cleanup()

    def args(self, sha=None, reading="calibrated"):
        return Namespace(selection_reading=reading, selection_snapshot=str(self.snapshot),
                         selection_snapshot_sha256=sha or self.sha,
                         runtime_root=str(self.isolated))

    def test_the_requested_reading_applies_to_the_preparation_only(self):
        with pwc._selection_reading(potato, self.args()):
            policy = potato._engine_inputs()["policy"]
            self.assertTrue(policy.calibrated)
            self.assertEqual(policy.scope, "run")
            self.assertEqual(potato._performance_snapshot().id,
                             PerformanceSnapshot.load(self.snapshot).id)
        self.assertIsNone(potato._SELECTION_TRIAL)
        self.assertFalse(potato._engine_inputs()["policy"].calibrated)

    def test_without_options_nothing_changes_and_a_wrong_snapshot_is_refused(self):
        empty = Namespace(selection_reading=None, selection_snapshot=None,
                          selection_snapshot_sha256=None, runtime_root=None)
        with pwc._selection_reading(potato, empty):
            self.assertIsNone(potato._SELECTION_TRIAL)
        with self.assertRaises(ParallelWriteRefused):
            with pwc._selection_reading(potato, self.args(sha="0" * 64)):
                pass
        self.assertIsNone(potato._SELECTION_TRIAL)


class SkippedBranches(unittest.TestCase):
    def test_a_closed_conditional_branch_is_shown_as_skipped(self):
        frontier = Frontier(runnable=(), running=(), blocked=(), completed=("verify",),
                            ready_to_integrate=(), failed_incomplete=("repair", "broken"),
                            skipped=("repair",))
        status = SimpleNamespace(
            run=SimpleNamespace(id="r", state=SimpleNamespace(value="finished"),
                                spec={"tasks": [{"id": "verify"}, {"id": "repair"},
                                                {"id": "broken"}]}),
            frontier=frontier, last_events=(), outcome=None)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            potato._print_program_status(status)
        text = output.getvalue()
        self.assertIn("– skipped  repair", text)
        self.assertIn("✗ failed  broken", text)
        self.assertNotIn("✗ failed  repair", text)


if __name__ == "__main__":
    unittest.main()
