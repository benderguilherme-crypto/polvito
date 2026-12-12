"""Sélection intelligente de bout en bout, hors ligne, avec les vrais composants.

Résultat noté (BenchmarkHarness) → registre d'invalidations → compilation de
plusieurs campagnes → instantané candidat → sélection, pour Solo, Arena,
Architect, Interrogate et Swarm. Lecture calibrée en mode expérimental
explicite ; la lecture opérationnelle reste celle d'avant. Aucun appel de modèle.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import potato
from benchmark import BenchmarkHarness, SystemOutput, get_case
from benchmark_cases_v2 import ARCHITECTURE_V2
from model_selection import plan_roles
from performance import PerformanceSnapshot
from qualification import compile_qualifications, load_qualifications
from routing import IntelligenceRouter
from selection import calibrated_policy, select_profile_for_role
from execution_roles import evidence_keys

from test_absolute_evidence_priority import bench
from test_selection_calibration import profile, snapshot

CALIBRATED = calibrated_policy("quality_first")
CASES = [get_case(item["id"]) for item in ARCHITECTURE_V2]
DECLARED = {"claude": 1.0, "codex": 0.85, "grok": 0.75}


def inventory():
    """Codex seul qualifié pour écrire ; Claude porte la meilleure note déclarée."""
    return {name: {**profile(name, writer=name == "codex", quals={
        "architecture": value, "review": value, "judge": value, "synthesis": value}), "id": name}
        for name, value in DECLARED.items()}


class Scripted:
    def __init__(self, system, passes):
        self.system, self.passes = system, list(passes)

    def run(self, case, fixture, runtime_root, system):
        good = self.passes.pop(0)
        answer = case.rubric["passing_example"] if good else {"wrong": True}
        return SystemOutput("completed", final_output=json.dumps(answer), audit={
            "profile_id": system, "provider": system, "agents_launched": [system],
            "model_requested": f"model-{system}"})


class MeasuredLoop(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="potato-integration-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def campaign(self, name, plan):
        root = self.root / name
        harness = BenchmarkHarness(root, adapters={
            system: Scripted(system, passes) for system, passes in plan.items()})
        ids = {}
        for system, passes in plan.items():
            ids[system] = [item.result_id for item in
                           (harness.run(case, system)[0] for case in CASES[:len(passes)])]
        return harness, ids

    def candidate(self, *roots):
        output = self.root / "candidate.json"
        compile_qualifications(self.root / "runtime", benchmark_root=list(roots), output=output)
        return load_qualifications(output), PerformanceSnapshot.load(output)

    def decide(self, view, role="architecture", policy=CALIBRATED):
        return select_profile_for_role(
            inventory(), role=role, required_capabilities={"read_workspace"},
            evidence_keys=evidence_keys(role), declared_key=role, snapshot=view, policy=policy,
            count=3)

    def test_verified_results_to_candidate_to_selection_without_invalidated_results(self):
        first, ids = self.campaign("first", {"codex": [True] * 9, "grok": [True] * 8 + [False],
                                            "claude": [False] * 9})
        second, _ = self.campaign("second", {"claude": [True] * 8 + [False]})
        for result_id in ids["claude"]:
            first.invalidate(result_id, reason="protocol defect")
        before = (first.root / "results.jsonl").read_bytes()
        payload, view = self.candidate(first.root, second.root)
        self.assertEqual((first.root / "results.jsonl").read_bytes(), before)  # rien de réécrit
        self.assertEqual(payload["excluded"]["invalidated"], 9)
        self.assertEqual(payload["sources"]["benchmark_invalidations"]["record_count"], 9)
        counts = {item["profile_id"]: (item["success_count"], item["sample_count"])
                  for item in payload["qualifications"]}
        self.assertEqual(counts, {"codex": (9, 9), "grok": (8, 9), "claude": (8, 9)})
        decision = self.decide(view)
        basis = decision.order_basis
        # Égalité honnête : aucune séparation, l'ordre est un départage nommé.
        self.assertFalse(decision.leader_separated)
        self.assertEqual(basis["rule"], "tie_break")
        self.assertIsNotNone(basis["decided_by"])
        self.assertIn("not a ranking", " ".join(decision.rationale))

    def test_a_new_invalidation_or_result_makes_the_active_snapshot_stale(self):
        from qualification import snapshot_freshness

        first, ids = self.campaign("first", {"codex": [True] * 3})
        active = self.root / "active.json"
        compile_qualifications(self.root / "runtime", benchmark_root=first.root, output=active)
        self.assertFalse(snapshot_freshness(active, self.root / "runtime",
                                            benchmark_root=first.root)["stale"])
        first.invalidate(ids["codex"][0], reason="test")
        report = snapshot_freshness(active, self.root / "runtime", benchmark_root=first.root,
                                    candidate_output=self.root / "fresh.json")
        self.assertTrue(report["stale"])
        self.assertNotEqual(report["active_digest"], report["candidate_digest"])
        with self.assertRaises(Exception):
            snapshot_freshness(active, self.root / "runtime", benchmark_root=first.root,
                               candidate_output=active)  # jamais l'actif

    def test_discriminating_evidence_changes_the_calibrated_choice(self):
        tie = snapshot(bench("codex", "architecture", 8, 9), bench("claude", "architecture", 8, 9),
                       bench("grok", "architecture", 8, 9))
        self.assertEqual(self.decide(tie).order_basis["rule"], "tie_break")
        separated = snapshot(bench("codex", "architecture", 3, 10), bench("claude", "architecture", 3, 10),
                             bench("grok", "architecture", 10, 10))
        decision = self.decide(separated)
        self.assertEqual(decision.ranked[0], "grok")  # la preuve passe devant la note déclarée
        self.assertTrue(decision.leader_separated)
        self.assertEqual(decision.order_basis["rule"], "separated")


class TieBreakPolicy(unittest.TestCase):
    def decide(self, view, profiles):
        return select_profile_for_role(
            profiles, role="architecture", required_capabilities={"read_workspace"},
            evidence_keys=evidence_keys("architecture"), declared_key="architecture",
            snapshot=view, policy=CALIBRATED, count=len(profiles))

    def test_known_cost_beats_declared_notes_and_unknown_cost_is_never_zero(self):
        profiles = inventory()
        profiles["codex"]["options"]["cost_per_invocation"] = 0.5
        profiles["grok"]["options"]["cost_per_invocation"] = 0.2
        view = snapshot(*(bench(name, "architecture", 8, 9) for name in profiles))
        decision = self.decide(view, profiles)
        # Coûts connus d'abord (grok 0,2 < codex 0,5), coût inconnu (claude) ensuite.
        self.assertEqual(decision.ranked, ("grok", "codex", "claude"))
        self.assertEqual(decision.order_basis["decided_by"], "known_cost")

    def test_declared_notes_are_only_the_last_resort(self):
        decision = self.decide(snapshot(*(bench(name, "architecture", 8, 9) for name in DECLARED)),
                               inventory())
        self.assertEqual(decision.ranked, ("claude", "codex", "grok"))
        self.assertEqual(decision.order_basis["decided_by"], "declared_qualification")

    def test_the_operational_tie_break_is_unchanged(self):
        profiles = inventory()
        profiles["grok"]["options"]["cost_per_invocation"] = 0.2
        view = snapshot(*(bench(name, "architecture", 8, 9) for name in profiles))
        active = select_profile_for_role(
            profiles, role="architecture", required_capabilities={"read_workspace"},
            evidence_keys=evidence_keys("architecture"), declared_key="architecture",
            snapshot=view, policy="quality_first", count=3)
        self.assertIsNone(active.order_basis)
        self.assertIsNone(active.leader_separated)


class MethodsShareTheSelector(unittest.TestCase):
    VIEW = snapshot(bench("grok", "architecture", 10, 10), bench("codex", "architecture", 3, 10),
                    bench("claude", "architecture", 3, 10))

    def test_arena_architect_interrogate_how_why_read_the_measures(self):
        for methodology in ("arena", "architect", "interrogate", "how", "why"):
            plan = plan_roles(list(DECLARED), inventory(), task_type="architecture",
                              methodology=methodology, snapshot=self.VIEW, policy=CALIBRATED)
            self.assertIn("grok", plan.producers, methodology)

    def test_solo_and_arena_teams_read_the_measures(self):
        router = IntelligenceRouter(inventory(), snapshot=self.VIEW, selection_policy=CALIBRATED)
        for topology in ("solo", "arena"):
            team = router._select_team({"task_type": "architecture", "topology": topology,
                                        "needs_write": False, "complexity": "high", "risk": "medium",
                                        "reason": "test"})
            self.assertEqual(team.candidates[0], "grok", topology)

    def units(self, write=False):
        return [{"id": axis, "objective": f"axe {axis}", "required_capabilities": ["read_workspace"],
                 "preferred_profile": None, "write": write, "wave": 1, "required": False}
                for axis in ("alpha", "beta")]

    def test_swarm_specialists_read_measures_only_in_the_calibrated_reading(self):
        calibrated = IntelligenceRouter(inventory(), snapshot=self.VIEW, selection_policy=CALIBRATED)
        plan = calibrated.plan_specialists("req", workspace=".", units=self.units(),
                                           methodology="figure-it-out", task_type="architecture")
        self.assertEqual({unit.preferred_profile for unit in plan.units}, {"grok"})
        # Opérationnel inchangé : la clé reste l'axe ; ces mesures ne changent rien.
        chosen = []
        for view in (self.VIEW, PerformanceSnapshot.empty()):
            plan = IntelligenceRouter(inventory(), snapshot=view).plan_specialists(
                "req", workspace=".", units=self.units(), methodology="figure-it-out",
                task_type="architecture")
            chosen.append({unit.id: unit.preferred_profile for unit in plan.units})
        self.assertEqual(chosen[0], chosen[1])

    def test_an_unqualified_writer_is_never_promoted_by_its_score(self):
        view = snapshot(bench("claude", "architecture", 10, 10), bench("codex", "architecture", 0, 10))
        router = IntelligenceRouter(inventory(), snapshot=view, selection_policy=CALIBRATED)
        writer = router._swarm_ranked({"read_workspace", "write_isolated_workspace", "execute_commands",
                                       "write_code"}, "alpha", write=True, task_type="architecture")
        self.assertEqual([item["id"] for item in writer], ["codex"])


class RunPinsItsSnapshot(unittest.TestCase):
    def test_one_snapshot_per_run_even_if_the_file_changes(self):
        loads = []

        def load():
            loads.append(object())
            return loads[-1]

        @potato._pins_snapshot
        def run(request):
            # Plusieurs étapes du même run relisent la vue : toujours la même.
            return [potato._performance_snapshot() for _ in range(3)]

        with mock.patch.object(potato, "_load_performance_snapshot", load):
            seen = run("req")
            again = run("req")
        self.assertIs(getattr(potato._run_with_pool, "__wrapped__", None) is not None, True)
        self.assertEqual(len(set(map(id, seen))), 1)
        self.assertIsNot(seen[0], again[0])  # le run suivant recharge
        self.assertEqual(len(loads), 2)
        self.assertIsNone(potato._RUN_SNAPSHOT)


if __name__ == "__main__":
    unittest.main()
