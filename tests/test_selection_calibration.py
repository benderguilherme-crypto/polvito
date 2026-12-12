"""Lecture calibrée des preuves (shadow) : bonnes preuves, bonne statistique.

Profils fictifs uniquement, aucun appel de modèle. La lecture calibrée n'est
jamais la décision opérationnelle par défaut : ces tests vérifient aussi que
le classement actif reste exactement celui d'avant.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import unittest

from arena_outcomes import ARENA_SIGNAL
from execution_roles import evidence_keys
from model_selection import plan_roles, shadow_role_plan
from performance import RELATIVE_SIGNALS, PerformanceSnapshot, distinguishable
from qualification import QualificationError, snapshot_freshness
from selection import (
    POLICIES, calibrated_policy, proven_below_floor, select_profile_for_role,
)
from test_outcome_qualification import OutcomeQualificationFixture

ARENA = "arena_comparison"
RECIPES = "writer/official_recipes"
WRITE = ("write_isolated_workspace", "execute_commands", "write_code")


def outcome(profile_id, key, *, wins=0, losses=0, passed=0, failed=0, neutral=0,
            min_samples=3):
    """Entrée compilée d'un outcome, ventilée par signal comme la compilation."""
    successes, failures = wins + passed, losses + failed
    by_signal = {}
    if wins or losses or neutral:
        by_signal[ARENA] = {"success": wins, "failure": losses, "neutral": neutral}
    if passed or failed:
        by_signal[RECIPES] = {"success": passed, "failure": failed, "neutral": 0}
    scored = successes + failures
    return {
        "profile_id": profile_id, "provider_id": None, "dimension": "outcome", "key": key,
        "sample_count": scored, "success_count": successes,
        "task_failure_count": failures, "infra_failure_count": 0,
        "success_rate": round(successes / scored, 6) if scored else 0,
        "mean_duration_seconds": None,
        "status": "measured" if scored >= min_samples else "insufficient_data",
        "provenance": {"record_count": scored + neutral, "digest": "d" * 64,
                       "neutral_count": neutral, "by_signal": by_signal},
    }


def snapshot(*entries):
    return PerformanceSnapshot({"qualifications": list(entries), "min_samples": 3})


def profile(profile_id, *, quals=None, writer=False):
    capabilities = {"read_workspace": "validated", "structured_output": "validated",
                    "review": "validated", "judge": "validated"}
    capabilities.update({name: "validated" if writer else "rejected" for name in WRITE})
    return {"id": profile_id, "adapter": f"adapter-{profile_id}",
            "model": f"model-{profile_id}", "family": f"family-{profile_id}",
            "auth_ref": f"auth-{profile_id}", "capabilities": capabilities,
            "options": {"available": True, "qualifications": dict(quals or {})}}


def choose(view, profiles, role, *, policy, task_type=None, evidence_role=None):
    inventory = {item["id"]: item for item in profiles}
    return select_profile_for_role(
        inventory, role=role, required_capabilities={"read_workspace"},
        evidence_keys=evidence_keys(role, task_type=task_type, role=evidence_role),
        declared_key=role, snapshot=view, policy=policy, count=len(inventory),
    )


CALIBRATED = calibrated_policy("quality_first")


class StatisticsTests(unittest.TestCase):
    def test_relative_signal_is_the_arena_signal(self):
        self.assertEqual(RELATIVE_SIGNALS, frozenset({ARENA_SIGNAL}))

    def test_three_trials_do_not_separate_but_large_series_do(self):
        # Le test z affirme une hiérarchie sur 3/3 contre 0/3 ; le test exact non.
        self.assertTrue(distinguishable((3, 3), (0, 3), 0.95))
        self.assertFalse(distinguishable((3, 3), (0, 3), 0.95, exact_small_samples=True))
        self.assertFalse(distinguishable((2, 3), (0, 3), 0.95, exact_small_samples=True))
        self.assertTrue(distinguishable((10, 10), (0, 10), 0.95, exact_small_samples=True))
        self.assertTrue(distinguishable((9, 10), (1, 10), 0.95, exact_small_samples=True))
        # Grands effectifs : identique au test z historique.
        self.assertEqual(distinguishable((60, 100), (45, 100), 0.95),
                         distinguishable((60, 100), (45, 100), 0.95, exact_small_samples=True))

    def test_old_snapshot_without_breakdown_reads_as_absolute(self):
        entry = outcome("a", "writer", passed=3)
        del entry["provenance"]["by_signal"]
        found = snapshot(entry).evidence("a", (("outcome", "writer"),))
        self.assertEqual((found.relative_successes, found.relative_attempts), (0, 0))
        self.assertEqual(found.absolute_trial, (3, 3))


class EvidenceByRoleTests(unittest.TestCase):
    def pool(self):
        # Le déclaratif préfère « b » partout : seule une preuve lue au bon
        # endroit peut faire passer « a » devant.
        quals = {"feature": 0.2, "bug_fix": 0.2, "judge": 0.5, "synthesis": 0.5}
        return {
            "a": profile("a", quals=quals),
            "b": profile("b", quals={**quals, "feature": 1.0, "bug_fix": 1.0}),
            "j": profile("j", quals={**quals, "judge": 1.0}),
            "w1": profile("w1", writer=True, quals={**quals, "feature": 1.0, "bug_fix": 0.1}),
            "w2": profile("w2", writer=True, quals={**quals, "feature": 0.1, "bug_fix": 1.0}),
        }

    def test_writer_method_producers_read_architect_candidate_evidence(self):
        view = snapshot(
            outcome("a", "architect_candidate/feature", wins=10),
            outcome("b", "architect_candidate/feature", losses=10),
        )
        common = dict(task_type="feature", methodology="feature", snapshot=view)
        active = plan_roles(["a", "b", "j", "w1"], self.pool(), **common)
        shadow = plan_roles(["a", "b", "j", "w1"], self.pool(), policy=CALIBRATED, **common)
        # Avant : la clé « feature » ne lit aucun outcome d'architect_candidate.
        self.assertNotEqual(active.producers[0], "a")
        self.assertEqual(shadow.producers[0], "a")

    def test_writer_reads_writer_evidence_on_the_run_task_type(self):
        pool = self.pool()
        common = dict(task_type="bug_fix", methodology="bug-fix", snapshot=snapshot())
        active = plan_roles(["a", "b", "w1", "w2"], pool, **common)
        shadow = plan_roles(["a", "b", "w1", "w2"], pool, policy=CALIBRATED, **common)
        # Sans mesure, le rédacteur d'un bug-fix est départagé sur « bug_fix »,
        # plus sur « feature ».
        self.assertEqual(active.synthesizer, "w1")
        self.assertEqual(shadow.synthesizer, "w2")
        measured = snapshot(outcome("w1", "writer/bug_fix", passed=10),
                            outcome("w2", "writer/bug_fix", passed=1, failed=9))
        common["snapshot"] = measured
        self.assertEqual(plan_roles(["a", "b", "w1", "w2"], pool, policy=CALIBRATED,
                                    **common).synthesizer, "w1")

    def test_the_selected_evidence_key_names_role_and_task_type(self):
        view = snapshot(outcome("a", "architect_candidate/feature", wins=3),
                        outcome("a", "writer/feature", passed=3))
        decision = choose(view, [profile("a"), profile("b")], "feature", policy=CALIBRATED,
                          task_type="feature", evidence_role="architect_candidate")
        merit = next(item for item in decision.merits if item.profile_id == "a")
        self.assertEqual(merit.evidence.key, "architect_candidate/feature")


class ArenaIsRelativeTests(unittest.TestCase):
    def setUp(self):
        self.profiles = [profile("winner", quals={"architecture": 0.1}),
                         profile("loser", quals={"architecture": 1.0}),
                         profile("silent", quals={"architecture": 0.5})]
        self.view = snapshot(
            outcome("winner", "architect_candidate", wins=3),
            outcome("loser", "architect_candidate", losses=3),
        )

    def test_zero_of_three_in_arena_is_not_incapacity(self):
        legacy = choose(self.view, self.profiles, "architecture", policy="quality_first")
        shadow = choose(self.view, self.profiles, "architecture", policy=CALIBRATED)
        # Avant : trois défaites relatives plaçaient « loser » derrière un profil
        # jamais mesuré, comme une incapacité.
        self.assertEqual(legacy.ranked[-1], "loser")
        loser = next(item for item in shadow.merits if item.profile_id == "loser")
        self.assertEqual(loser.evidence.absolute_trial, (0, 0))
        self.assertFalse(proven_below_floor(loser, CALIBRATED))
        self.assertNotEqual(shadow.ranked[-1], "loser")
        # 3/3 contre 0/3 n'est pas significatif : pas de supériorité affirmée.
        self.assertFalse(shadow.leader_separated)
        self.assertEqual(shadow.ranked[:2], ("loser", "winner"))

    def test_only_absolute_evidence_can_prove_incapacity(self):
        view = snapshot(outcome("winner", "architect_candidate", wins=3),
                        outcome("loser", "architect_candidate", passed=0, failed=10))
        shadow = choose(view, self.profiles, "architecture", policy=CALIBRATED)
        loser = next(item for item in shadow.merits if item.profile_id == "loser")
        self.assertTrue(proven_below_floor(loser, CALIBRATED))
        self.assertEqual(shadow.ranked[-1], "loser")
        # Trois échecs absolus seulement : la borne haute (≈ 0,56) reste au-dessus
        # du plancher, ce n'est pas encore une preuve.
        few = snapshot(outcome("loser", "architect_candidate", failed=3))
        merit = choose(few, self.profiles, "architecture", policy=CALIBRATED).merits
        self.assertFalse(proven_below_floor(
            next(item for item in merit if item.profile_id == "loser"), CALIBRATED))

    def test_three_candidate_arena_par_rate_is_never_under_the_floor(self):
        # À trois candidats, une victoire sur trois est la moyenne attendue : le
        # plancher absolu de 0,5 ne s'applique pas à ce taux relatif.
        profiles = [profile(name, quals={"architecture": declared})
                    for name, declared in (("p1", 0.2), ("p2", 0.6), ("p3", 1.0))]
        view = snapshot(*(outcome(name, "architect_candidate", wins=1, losses=2)
                          for name in ("p1", "p2", "p3")))
        legacy = choose(view, profiles, "architecture", policy="quality_first")
        shadow = choose(view, profiles, "architecture", policy=CALIBRATED)
        self.assertTrue(all(not proven_below_floor(item, CALIBRATED)
                            for item in shadow.merits))
        self.assertEqual(shadow.ranked, ("p3", "p2", "p1"))  # déclaratif : aucun écart prouvé
        self.assertFalse(shadow.leader_separated)
        self.assertEqual(legacy.ranked, shadow.ranked)
        # Les mêmes 10 victoires sur 10 en Arena, face à un profil jamais mesuré,
        # ne « démontrent » rien contre le plancher absolu.
        alone = snapshot(outcome("p1", "architect_candidate", wins=10))
        decision = choose(alone, profiles[:2], "architecture", policy=CALIBRATED)
        self.assertEqual(decision.ranked[0], "p1")
        self.assertFalse(decision.leader_separated)
        recipes = snapshot(outcome("p1", "architect_candidate", passed=10))
        self.assertTrue(choose(recipes, profiles[:2], "architecture",
                               policy=CALIBRATED).leader_separated)

    def test_neutral_comparisons_are_not_defeats(self):
        view = snapshot(outcome("loser", "architect_candidate", wins=1, losses=2, neutral=6))
        found = view.evidence("loser", (("outcome", "architect_candidate"),))
        self.assertEqual((found.successes, found.task_failures), (1, 2))
        self.assertEqual((found.relative_successes, found.relative_attempts), (1, 3))


class CertaintyTests(unittest.TestCase):
    def setUp(self):
        self.profiles = [profile("a", quals={"writer": 0.1}),
                         profile("b", quals={"writer": 1.0})]

    def test_reliable_discriminating_measures_change_the_ranking(self):
        view = snapshot(outcome("a", "writer", passed=9, failed=1),
                        outcome("b", "writer", passed=6, failed=4))
        # Dans le même palier (9/10 contre 6/10 n'est pas séparé), le déclaratif
        # départage : « b » reste devant.
        tie = choose(view, self.profiles, "writer", policy=CALIBRATED)
        self.assertEqual(tie.selected, "b")
        self.assertFalse(tie.leader_separated)
        strong = snapshot(outcome("a", "writer", passed=10),
                          outcome("b", "writer", passed=2, failed=8))
        decision = choose(strong, self.profiles, "writer", policy=CALIBRATED)
        self.assertEqual(decision.selected, "a")
        self.assertTrue(decision.leader_separated)
        self.assertIn("leader statistically separated from runner-up",
                      " ".join(decision.rationale))

    def test_insufficient_evidence_claims_no_superiority(self):
        view = snapshot(outcome("a", "writer", passed=2, failed=1),
                        outcome("b", "writer", passed=1, failed=2))
        decision = choose(view, self.profiles, "writer", policy=CALIBRATED)
        self.assertFalse(decision.leader_separated)
        self.assertIn("NOT statistically separated", " ".join(decision.rationale))
        unmeasured = choose(snapshot(), self.profiles, "writer", policy=CALIBRATED)
        self.assertFalse(unmeasured.leader_separated)
        # Contre un profil sans mesure, 3/3 ne démontre pas une qualité.
        alone = choose(snapshot(outcome("a", "writer", passed=3)), self.profiles,
                       "writer", policy=CALIBRATED)
        self.assertFalse(alone.leader_separated)

    def test_technical_completion_never_claims_superiority(self):
        # `role/…` compte des lancements terminés, pas un travail vérifié.
        completed = dict(outcome("a", "writer", passed=10), dimension="role")
        decision = choose(snapshot(completed), self.profiles, "writer", policy=CALIBRATED)
        self.assertEqual(decision.merits[0].evidence.dimension, "role")
        self.assertFalse(decision.leader_separated)

    def test_operational_reading_never_turns_completion_into_a_measured_leader(self):
        # H2 (campagne 2) : investigator 5/5 lancements terminés affiché « measured,
        # leader quality=1.0 » sans aucune preuve de justesse.
        completed = dict(outcome("a", "investigator", passed=5), dimension="role")
        decision = choose(snapshot(completed), self.profiles, "investigator",
                          policy="quality_first")
        self.assertFalse(any("merit ranked on measured evidence" in line
                             for line in decision.rationale))
        self.assertTrue(any(line.startswith("ranked on measured task completion, NOT a "
                                            "verified quality") for line in decision.rationale))

    def test_the_operational_reading_is_unchanged(self):
        view = snapshot(outcome("a", "writer", passed=2, failed=1),
                        outcome("b", "writer", losses=3))
        decision = choose(view, self.profiles, "writer", policy="quality_first")
        self.assertIsNone(decision.leader_separated)
        self.assertNotIn("leader_separated", decision.as_dict())
        self.assertFalse(any("calibrated" in line for line in decision.rationale))
        self.assertFalse(POLICIES["quality_first"].calibrated)


class ShadowPlanTests(unittest.TestCase):
    def test_shadow_reports_both_plans_and_applies_nothing(self):
        pool = EvidenceByRoleTests().pool()
        view = snapshot(outcome("a", "architect_candidate/feature", wins=10),
                        outcome("b", "architect_candidate/feature", losses=10))
        report = shadow_role_plan(["a", "b", "j", "w1"], pool, task_type="feature",
                                  methodology="feature", snapshot=view)
        active = plan_roles(["a", "b", "j", "w1"], pool, task_type="feature",
                            methodology="feature", snapshot=view)
        self.assertFalse(report["applied"])
        self.assertEqual(report["active"], active.as_assignment())
        self.assertIn("producers", report["changed_roles"])


class NeutralCompilationTests(OutcomeQualificationFixture):
    def test_neutral_observations_never_become_failures(self):
        self.outcomes("cand", success=1, failure=2, neutral=5, role="architect_candidate",
                      signal=ARENA)
        self.outcomes("only-neutral", neutral=6, role="architect_candidate", signal=ARENA)
        payload = self.compile()
        entry = self.entry(payload, "cand", "outcome", "architect_candidate")
        self.assertEqual((entry["success_count"], entry["task_failure_count"]), (1, 2))
        self.assertEqual(entry["provenance"]["neutral_count"], 5)
        silent = self.entry(payload, "only-neutral", "outcome", "architect_candidate")
        self.assertEqual((silent["sample_count"], silent["status"]), (0, "insufficient_data"))
        view = PerformanceSnapshot(payload)
        found = view.evidence("cand", (("outcome", "architect_candidate"),))
        self.assertEqual((found.relative_successes, found.relative_attempts), (1, 3))
        decision = choose(view, [profile("cand"), profile("only-neutral")],
                          "architecture", policy=CALIBRATED)
        # Six neutres ne font pas un profil mesuré, encore moins un profil condamné.
        merit = next(item for item in decision.merits if item.profile_id == "only-neutral")
        self.assertFalse(merit.sufficient)
        self.assertFalse(proven_below_floor(merit, CALIBRATED))


class FreshnessTests(OutcomeQualificationFixture):
    def test_stale_snapshot_is_detected_without_touching_it(self):
        self.outcomes("writer-a", success=3)
        self.compile()
        before = self.output.read_bytes()
        fresh = snapshot_freshness(self.output, self.root, benchmark_root=self.benchmark)
        self.assertFalse(fresh["stale"])
        self.outcomes("writer-a", failure=2)
        stale = snapshot_freshness(self.output, self.root, benchmark_root=self.benchmark)
        self.assertTrue(stale["stale"])
        self.assertEqual(stale["source_changes"], [{
            "source": "outcome_observations", "active_records": 3, "current_records": 5,
        }])
        # L'instantané actif, donc le classement actif, n'a pas bougé.
        self.assertEqual(self.output.read_bytes(), before)

    def test_controlled_refresh_writes_a_candidate_never_the_active_file(self):
        self.outcomes("writer-a", success=3)
        self.compile()
        self.outcomes("writer-a", success=1)
        candidate = self.output.with_name("candidate.json")
        report = snapshot_freshness(self.output, self.root, benchmark_root=self.benchmark,
                                    candidate_output=candidate)
        self.assertTrue(candidate.is_file())
        self.assertEqual(PerformanceSnapshot.load(candidate).entry(
            "writer-a", "outcome", "writer")["success_count"], 4)
        self.assertEqual(report["candidate_output"], str(candidate))
        with self.assertRaises(QualificationError):
            snapshot_freshness(self.output, self.root, benchmark_root=self.benchmark,
                               candidate_output=self.output)


if __name__ == "__main__":
    unittest.main()
