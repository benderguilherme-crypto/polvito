"""Lot 4 (19 oct.) : boucle d'apprentissage fermée, promotion toujours explicite.

Écarts initiaux : le juge n'était jamais mesuré (seuls les candidats Arena étaient
crédités), et l'instantané de mesures ne se préparait qu'à la main. Désormais :

* une grille indépendante qui note les candidats comparés note aussi le CHOIX du
  juge (bon choix, mauvais choix, refus juste ou injuste) ; approuver un candidat
  juste quand tous le sont ne prouve rien ; les cas non concluants restent neutres ;
* l'outcome va au profil du juge, sous le rôle `judge`, avec modèle demandé et servi ;
* après des résultats vérifiés, un candidat est compilé, comparé à l'actif (mesures
  et décisions), avec la commande de promotion et celle du retour ; l'actif ne
  change jamais sans `potato qualification promote`.

Aucun appel de modèle.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import runner
from arena_outcomes import arena_judges
from governor import ResourceGovernor
from graded_outcomes import GRID_SIGNAL, grid_events, judge_choice_events
from model_selection import plan_roles
from performance import PerformanceSnapshot
from qualification import (_canonical, _outcome_qualifications, compile_qualifications,
                           promote_candidate, rollback_promotion)
from snapshot_candidate import prepare_candidate, render_report
from test_arena_outcomes import JudgementFixture
from test_closure_gaps import grade_of
from test_outcomes import OutcomeFixture

GRADE = {"schema": "potato.independent_grade.v1", "grid_id": "grid-J",
         "grid_sha256": "a" * 64, "grader": "deterministic", "artifacts": []}


class JudgeChoiceTests(JudgementFixture):
    def judge(self, verdict, grades, **options):
        evidence = self.build(verdict=verdict, **options)
        evidence.requested_model = lambda attempt, kind, profile, metadata: metadata.get("model")
        [judge] = arena_judges(evidence)
        label_of = {artifact: label for label, artifact in self.blind["mapping"].items()}
        graded = {}
        for index, mark in enumerate(grades):
            if mark is not None:
                artifact = evidence.artifacts[f"cand-{index}"]
                graded[artifact.id] = (artifact.metadata["sha256"], mark)
        self.labels = {f"cand-{index}": label_of[f"cand-{index}"] for index in range(len(grades))}
        return judge_choice_events(evidence, GRADE, judge, graded)

    def label(self, index):
        return self.blind["mapping"] and next(
            label for label, artifact in self.blind["mapping"].items()
            if artifact == f"cand-{index}")

    def result(self, chosen, grades, **options):
        self.build()  # fixe self.blind pour retrouver l'étiquette du candidat choisi
        verdict = chosen if chosen in ("tie", "insufficient_evidence", "none_admissible") \
            else self.label(chosen)
        event, problem = self.judge(verdict, grades, **options)
        return (None, problem) if event is None else (event.result, event.neutral_reason)

    def test_choosing_the_correct_candidate_against_a_wrong_one_is_a_success(self):
        self.assertEqual(self.result(0, ["PASS", "FAIL", "FAIL"]), ("success", None))

    def test_preferring_a_wrong_candidate_to_a_correct_one_is_a_failure(self):
        self.assertEqual(self.result(1, ["PASS", "FAIL", "FAIL"]), ("failure", None))

    def test_approving_a_correct_candidate_when_all_are_correct_proves_nothing(self):
        self.assertEqual(self.result(0, ["PASS", "PASS", "PASS"]),
                         ("neutral", "judge_no_discrimination"))

    def test_refusals_are_measured_too(self):
        # Tous faux : la décision n'est pas distinguable (règle du 19 oct.), neutre.
        self.assertEqual(self.result("none_admissible", ["FAIL", "FAIL", "FAIL"]),
                         ("neutral", "judge_all_failing"))
        self.assertEqual(self.result("none_admissible", ["FAIL", "PASS", "FAIL"]),
                         ("failure", None))
        self.assertEqual(self.result("none_admissible", ["FAIL", None, "FAIL"]),
                         ("neutral", "judge_others_not_graded"))

    def test_choosing_among_only_wrong_candidates_is_neutral(self):
        self.assertEqual(self.result(2, ["FAIL", "FAIL", "FAIL"]),
                         ("neutral", "judge_all_failing"))
        self.assertEqual(self.result(2, ["FAIL", None, "FAIL"]),
                         ("neutral", "judge_others_not_graded"))

    def test_inconclusive_cases_stay_neutral_with_their_reason(self):
        self.assertEqual(self.result("tie", ["PASS", "FAIL", "FAIL"]),
                         ("neutral", "judge_tie"))
        self.assertEqual(self.result("insufficient_evidence", ["PASS", "FAIL", "FAIL"]),
                         ("neutral", "judge_insufficient_evidence"))
        self.assertEqual(self.result(0, [None, "FAIL", "FAIL"]),
                         ("neutral", "judge_winner_not_graded"))
        self.assertEqual(self.result(0, ["PASS", "NOT_EVALUABLE", "FAIL"]), ("success", None))

    def test_errors_are_recorded_but_never_a_correctness_sample(self):
        self.assertEqual(self.result(0, ["PASS", "FAIL", "FAIL"], accepted=False),
                         ("neutral", "judgement_unusable:judge_output_rejected"))
        self.assertEqual(self.result(0, ["PASS", "FAIL", "FAIL"], judge="alpha"),
                         ("neutral", "judgement_unusable:judge_in_producers"))

    def test_no_graded_candidate_means_no_judge_measure(self):
        self.assertEqual(self.result(0, [None, None, None]), (None, None))

    def test_the_outcome_goes_to_the_judge_profile_role_and_models(self):
        self.build()
        event, _ = self.judge(self.label(0), ["PASS", "FAIL", "FAIL"])
        self.assertEqual((event.signal, event.role, event.profile_id),
                         (GRID_SIGNAL, "judge", "judge-x"))
        self.assertEqual((event.model_requested, event.model_served),
                         ("model-judge", ("served-judge",)))
        self.assertEqual(event.task_type, "architecture")
        self.assertEqual(sorted(event.context["candidate_grades"].values()),
                         ["FAIL", "FAIL", "PASS"])

    def test_a_judge_served_by_another_model_is_credited_to_nobody(self):
        self.build()
        evidence_options = {"judge_served": ("served-judge",)}
        evidence = self.build(verdict=self.label(0), **evidence_options)
        evidence.requested_model = lambda *args: None
        [judge] = arena_judges(evidence)
        judge.metadata["served_identity"] = "mismatch"
        graded = {f"cand-{index}": (evidence.artifacts[f"cand-{index}"].metadata["sha256"],
                                    mark) for index, mark in enumerate(["PASS", "FAIL"])}
        event, _ = judge_choice_events(evidence, GRADE, judge, graded)
        self.assertEqual((event.result, event.neutral_reason),
                         ("neutral", "served_model_mismatch"))

    def test_judge_outcomes_compile_to_an_outcome_judge_measure(self):
        rows = []
        for index in range(3):
            self.build(seed=f"seed-{index}")
            event, _ = self.judge(self.label(0), ["PASS", "FAIL", "FAIL"],
                                  seed=f"seed-{index}")
            rows.append({**event.as_row(), "dedup_key": f"{event.dedup_key}-{index}"})
        keys = {(entry["profile_id"], entry["dimension"], entry["key"], entry["status"],
                 entry["success_count"])
                for entry in _outcome_qualifications(rows, min_samples=3)}
        self.assertIn(("judge-x", "outcome", "judge", "measured", 3), keys)
        self.assertIn(("judge-x", "outcome", "judge/architecture", "measured", 3), keys)


def judge_snapshot(**trials):
    return PerformanceSnapshot({"min_samples": 3, "qualifications": [
        {"profile_id": profile_id, "dimension": "outcome", "key": "judge",
         "status": "measured", "sample_count": attempts, "success_count": successes,
         "task_failure_count": attempts - successes,
         "success_rate": successes / attempts, "mean_duration_seconds": None}
        for profile_id, (successes, attempts) in trials.items()]})


class MeasuredJudgeSelectionTests(unittest.TestCase):
    POOL = ["claude-default", "claude-fable-5-1", "codex-default", "grok-default"]

    def plan(self, snapshot):
        return plan_roles(self.POOL, json.loads(json.dumps(runner.CONFIG["profiles"])),
                          task_type="bug_fix", methodology="bug-fix", snapshot=snapshot)

    def test_a_separated_judge_measure_decides_the_judge(self):
        result = self.plan(judge_snapshot(**{"claude-fable-5-1": (19, 20),
                                             "claude-default": (6, 20)}))
        self.assertEqual(result.judge, "claude-fable-5-1")
        judge = next(item for item in result.decisions if item["role"] == "judge")
        self.assertEqual(judge["confidence"], "measured")

    def test_indistinguishable_measures_fall_back_without_inventing_a_winner(self):
        result = self.plan(judge_snapshot(**{"claude-fable-5-1": (3, 3),
                                             "claude-default": (3, 3)}))
        # Aucune séparation : le classement du juge garde le départage existant
        # (notes déclarées, Opus d'abord) ; les deux affectations ont alors le même
        # total, et l'ordre d'avant (producteurs d'abord) départage.
        judge = next(item for item in result.decisions if item["role"] == "judge")
        self.assertEqual(judge["ranked"][:2], ["claude-default", "claude-fable-5-1"])
        self.assertIn(result.judge, ("claude-default", "claude-fable-5-1"))
        self.assertNotIn(result.judge, result.producers)

    def test_insufficient_measures_change_nothing(self):
        self.assertEqual(self.plan(judge_snapshot()).judge,
                         self.plan(PerformanceSnapshot.empty()).judge)


class CandidatePreparationTests(OutcomeFixture):
    def setUp(self):
        super().setUp()
        self.runtime = self.root / "runtime"
        self.active = self.root / "qualifications.json"
        self.profiles = {"synth-a": {"model": "model-s", "options": {}}}

    def record(self, mark="PASS", author="synth-a", model="model-s"):
        artifact = self.snapshot(author, extra={"multi_agent_role": "architecture_synthesizer",
                                                "model": model})
        events, _ = grid_events(self.store, self.run.id, grade_of((artifact, mark)))
        self.assertGreater(self.governor.record_outcomes(events), 0)

    def prepare(self, **options):
        return prepare_candidate(self.active, self.runtime, profiles=self.profiles, **options)

    def sha(self, path):
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()

    def test_a_candidate_is_prepared_compared_promoted_and_rolled_back(self):
        self.record()
        compile_qualifications(self.runtime, output=self.active, min_samples=3)
        before = self.sha(self.active)
        self.record()
        report = self.prepare()
        # L'actif n'a pas bougé ; le candidat est gardé avec son rapport.
        self.assertEqual(self.sha(self.active), before)
        self.assertTrue(report["promotable"], report["refusal_reasons"])
        self.assertEqual(report["candidate_sha256"], self.sha(report["candidate_path"]))
        self.assertIn(report["candidate_sha256"], report["promote_command"])
        self.assertIn(before, report["rollback_command"])
        self.assertTrue(Path(report["report_path"]).is_file())
        change = next(item for item in report["measure_changes"]
                      if item["measure"] == "outcome/synthesizer")
        self.assertEqual((change["active"]["sample_count"], change["candidate"]["sample_count"]),
                         (1, 2))
        self.assertTrue(any("Promotion (explicite)" in line for line in render_report(report)))
        history = self.runtime / "qualification-history"
        promote_candidate(report["candidate_path"], report["candidate_sha256"], self.active,
                          self.runtime, history_root=history, profiles=self.profiles)
        self.assertEqual(self.sha(self.active), report["candidate_sha256"])
        rollback_promotion(before, self.active, history_root=history)
        self.assertEqual(self.sha(self.active), before)

    def test_no_new_evidence_keeps_no_candidate(self):
        self.record()
        compile_qualifications(self.runtime, output=self.active, min_samples=3)
        report = self.prepare()
        self.assertEqual(report["refusal_reasons"], ["no_new_evidence"])
        self.assertIsNone(report["candidate_path"])
        self.assertEqual(list((self.runtime / "snapshot-candidates").iterdir()), [])

    def test_a_candidate_mixing_model_versions_is_refused(self):
        self.record(model="model-s")
        self.profiles = {"synth-a": {"model": "model-s-2", "options": {}}}
        report = self.prepare()
        self.assertFalse(report["promotable"])
        self.assertIn("version_conflicts", report["refusal_reasons"])
        self.assertIsNone(report["promote_command"])

    def test_a_candidate_losing_an_active_source_is_refused(self):
        self.record()
        compile_qualifications(self.runtime, output=self.active, min_samples=3)
        payload = json.loads(self.active.read_text())
        payload["sources"]["benchmark_results"] = {"digest": "b" * 64, "record_count": 2}
        # Ancien instantané (sans empreintes) qui comptait deux résultats de benchmark.
        payload.pop("source_members", None)
        payload.pop("origin", None)
        self.active.write_bytes(_canonical(payload) + b"\n")
        self.record()
        report = self.prepare()
        self.assertFalse(report["promotable"])
        self.assertIn("evidence_records_lost:benchmark_results(2→0)", report["refusal_reasons"])

    def test_decisions_are_compared_role_by_role(self):
        self.record()
        report = self.prepare()
        roles = {row["role"] for row in report["decision_changes"]}
        self.assertTrue({"judge", "review", "bug_fix", "bug_fix:writer"} <= roles)


if __name__ == "__main__":
    unittest.main()
