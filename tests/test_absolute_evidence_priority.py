"""Lecture calibrée : une preuve absolue n'est plus masquée par des comparaisons Arena.

Défaut démontré le 14 oct 2026 (instantané candidat de mesure du 14 oct 2026) :
`PerformanceSnapshot.evidence` rendait la première mesure suffisante de la chaîne
de pertinence, même faite seulement de comparaisons relatives. Un benchmark noté
9/10 contre 3/10 n'était alors jamais lu. Profils fictifs, aucun appel de modèle.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import io
import json
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

import potato
from model_selection import shadow_role_plan
from performance import VERIFIED_QUALITY_DIMENSIONS
from selection import proven_below_floor

from test_selection_calibration import CALIBRATED, choose, outcome, profile, snapshot


def bench(profile_id, key, passed, attempts):
    """Entrée compilée d'une catégorie de benchmark noté (preuve absolue)."""
    return {
        "profile_id": profile_id, "provider_id": None,
        "dimension": "benchmark_category", "key": key,
        "sample_count": attempts, "success_count": passed,
        "task_failure_count": attempts - passed, "infra_failure_count": 0,
        "success_rate": round(passed / attempts, 6), "mean_duration_seconds": None,
        "status": "measured" if attempts >= 3 else "insufficient_data",
        "provenance": {"case_ids": [f"c{i}" for i in range(attempts)],
                       "result_ids": [f"{profile_id}-{i}" for i in range(attempts)]},
    }


def completion(profile_id, key, passed, attempts):
    """Complétion technique d'un rôle : un lancement terminé, pas une qualité."""
    return {**bench(profile_id, key, passed, attempts), "dimension": "role",
            "provenance": {"record_count": attempts, "digest": "e" * 64}}


PROFILES = [profile("codex"), profile("claude"), profile("grok")]
# Comparaisons Arena réelles du candidat (codex 0/4, les deux autres 2/4).
ARENA = (outcome("codex", "architect_candidate", losses=4),
         outcome("claude", "architect_candidate", wins=2, losses=2),
         outcome("grok", "architect_candidate", wins=2, losses=2))


def leader(view, policy=CALIBRATED, role="architecture", task_type=None):
    return choose(view, PROFILES, role, policy=policy, task_type=task_type)


def used(decision, profile_id):
    merit = next(item for item in decision.merits if item.profile_id == profile_id)
    return merit.evidence.dimension, merit.evidence.key


class AbsoluteBeforeRelativeTests(unittest.TestCase):
    def test_a_separated_benchmark_is_read_and_decides(self):
        view = snapshot(*ARENA, bench("codex", "architecture", 9, 10),
                        bench("claude", "architecture", 3, 10),
                        bench("grok", "architecture", 3, 10))
        decision = leader(view)
        self.assertEqual(decision.ranked[0], "codex")
        self.assertTrue(decision.leader_separated)
        for name in ("codex", "claude", "grok"):
            self.assertEqual(used(decision, name), ("benchmark_category", "architecture"))

    def test_a_close_benchmark_invents_no_superiority(self):
        view = snapshot(*ARENA, bench("codex", "architecture", 5, 10),
                        bench("claude", "architecture", 4, 10),
                        bench("grok", "architecture", 4, 10))
        decision = leader(view)
        self.assertFalse(decision.leader_separated)
        self.assertEqual(used(decision, "codex"), ("benchmark_category", "architecture"))

    def test_arena_alone_stays_relative_and_never_an_incapacity(self):
        decision = leader(snapshot(*ARENA))
        self.assertEqual(used(decision, "codex"), ("outcome", "architect_candidate"))
        codex = next(item for item in decision.merits if item.profile_id == "codex")
        self.assertFalse(proven_below_floor(codex, CALIBRATED))
        self.assertFalse(decision.leader_separated)

    def test_an_absolute_outcome_keeps_its_priority_over_a_benchmark(self):
        view = snapshot(outcome("codex", "architect_candidate", passed=4),
                        bench("codex", "architecture", 1, 10))
        self.assertEqual(used(leader(view), "codex"), ("outcome", "architect_candidate"))

    def test_a_mixed_outcome_is_not_skipped(self):
        # Une part absolue existe : la mesure n'est pas « seulement relative ».
        view = snapshot(outcome("codex", "architect_candidate", wins=2, passed=2),
                        bench("codex", "architecture", 9, 10))
        self.assertEqual(used(leader(view), "codex"), ("outcome", "architect_candidate"))

    def test_role_completion_never_passes_in_front(self):
        view = snapshot(*ARENA, completion("codex", "architect_candidate", 10, 10))
        self.assertEqual(used(leader(view), "codex"), ("outcome", "architect_candidate"))
        self.assertNotIn("role", VERIFIED_QUALITY_DIMENSIONS)

    def test_a_benchmark_of_another_category_does_not_contaminate(self):
        view = snapshot(*ARENA, bench("codex", "review", 10, 10))
        self.assertEqual(used(leader(view), "codex"), ("outcome", "architect_candidate"))

    def test_another_task_type_does_not_contaminate(self):
        view = snapshot(outcome("codex", "architect_candidate/feature", losses=3),
                        outcome("codex", "architect_candidate/bug_fix", passed=5))
        decision = leader(view, task_type="feature")
        self.assertEqual(used(decision, "codex"),
                         ("outcome", "architect_candidate/feature"))

    def test_the_operational_reading_is_unchanged(self):
        view = snapshot(*ARENA, bench("codex", "architecture", 9, 10),
                        bench("claude", "architecture", 3, 10),
                        bench("grok", "architecture", 3, 10))
        decision = leader(view, policy="quality_first")
        self.assertEqual(used(decision, "codex"), ("outcome", "architect_candidate"))
        self.assertEqual(decision.ranked[-1], "codex")
        self.assertIsNone(decision.leader_separated)


class ShadowCoverageTests(unittest.TestCase):
    POOL = {"w": profile("w", writer=True), "r1": profile("r1"), "r2": profile("r2")}

    def test_swarm_shadow_respects_writer_qualifications(self):
        report = shadow_role_plan(["w", "r1", "r2"], self.POOL, task_type="feature",
                                  methodology="swarm", snapshot=snapshot())
        self.assertFalse(report["applied"])
        self.assertEqual(report["roles"], ["writers", "readers"])
        self.assertEqual(report["active"]["writers"], ["w"])
        self.assertEqual(report["shadow"]["writers"], ["w"])
        self.assertEqual(sorted(report["active"]["readers"]), ["r1", "r2", "w"])
        self.assertIn("aucune mesure de rôle", report["note"])

    def test_writer_is_compared_and_evidence_is_reported(self):
        report = shadow_role_plan(["w", "r1", "r2"], self.POOL, task_type="feature",
                                  methodology="feature", snapshot=snapshot())
        self.assertIn("writer", report["roles"])
        self.assertEqual(report["active"]["writer"], "w")
        self.assertTrue(report["decisions"]["active"])
        self.assertTrue(all("evidence" in item for item in report["decisions"]["shadow"]))

    def test_an_unknown_path_is_refused_without_a_traceback(self):
        argv = ["potato", "selection", "shadow", "--pool", "claude-default,codex-default",
                "--methodology", "inconnue", "--task-type", "x"]
        errors = io.StringIO()
        with mock.patch.object(sys, "argv", argv), redirect_stdout(io.StringIO()), \
                redirect_stderr(errors), self.assertRaises(SystemExit) as stop:
            potato.main()
        self.assertEqual(stop.exception.code, 2)
        self.assertIn("SHADOW refusé", errors.getvalue())
        self.assertNotIn("Traceback", errors.getvalue())

    def test_the_json_report_stays_serialisable(self):
        report = shadow_role_plan(["w", "r1", "r2"], self.POOL, task_type="feature",
                                  methodology="swarm", snapshot=snapshot())
        json.dumps(report, ensure_ascii=False, sort_keys=True)


if __name__ == "__main__":
    unittest.main()
