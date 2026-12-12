"""D3 (19 oct.) : une identité servie non confirmée n'influence aucune mesure de qualité.

Run réel p2-v03 : `gpt-5.6-luna` (chemin de qualification Codex, aucun modèle servi
rapporté : « unconfirmed ») a perdu l'Arena et cette défaite relative a été comptée.
L'autorisation d'exécuter (contrôle accepté par décision de l'opérateur) n'est pas une
confirmation. Désormais :
* à la création : candidat non confirmé → son résultat est neutre, les autres comptent ;
  juge non confirmé → toute la comparaison est neutre ; rédacteur, relecteur, note de
  grille et choix du juge non confirmés → neutres ;
* à la compilation : un résultat déjà enregistré dont l'artefact est non confirmé (ou
  contredit) reste dans la source mais sort du calcul (`excluded`), sans rien effacer ;
* « declared » et « confirmed » restent comptés ; « mismatch » garde sa règle.
Aucun appel de modèle.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import tempfile
import unittest
from pathlib import Path

from arena_outcomes import arena_events, arena_judges
from graded_outcomes import judge_choice_events
from models import VerificationVerdict
from outcomes import (SERVED_IDENTITY_UNCONFIRMED, SERVED_MODEL_MISMATCH, WRITER_SIGNAL,
                      OutcomeEvent, unverified_identity)
from performance import PerformanceSnapshot
from qualification import compile_qualifications
from test_arena_outcomes import JudgementFixture
from test_judge_learning_loop import GRADE
from test_outcomes import OutcomeFixture


class RuleTests(unittest.TestCase):
    def test_only_unconfirmed_and_mismatch_forbid_imputation(self):
        self.assertEqual(unverified_identity({"served_identity": "unconfirmed"}),
                         SERVED_IDENTITY_UNCONFIRMED)
        self.assertEqual(unverified_identity({"served_identity": "mismatch"}),
                         SERVED_MODEL_MISMATCH)
        for status in ("declared", "confirmed", None):
            self.assertIsNone(unverified_identity({"served_identity": status}))


class ArenaTests(JudgementFixture):
    def judged(self, identities, verdict="candidate_A"):
        evidence = self.build(verdict=verdict)
        for artifact, status in identities.items():
            evidence.artifacts[artifact].metadata["served_identity"] = status
        [judge] = arena_judges(evidence)
        return {event.artifact_id: (event.result, event.neutral_reason)
                for event in arena_events(evidence, judge)}

    def label_of(self, artifact):
        return next(label for label, item in self.blind["mapping"].items() if item == artifact)

    def test_an_unconfirmed_loser_is_neutral_and_the_others_still_count(self):
        # Écart initial : la défaite de « cand-2 » (non confirmé) était une failure.
        self.build()
        winner = self.label_of("cand-0")
        events = self.judged({"cand-0": "declared", "cand-1": "declared",
                              "cand-2": "unconfirmed"}, verdict=winner)
        self.assertEqual(events["cand-2"], ("neutral", SERVED_IDENTITY_UNCONFIRMED))
        self.assertEqual(events["cand-0"], ("success", None))
        self.assertEqual(events["cand-1"], ("failure", None))

    def test_an_unconfirmed_winner_gains_nothing(self):
        self.build()
        events = self.judged({"cand-0": "unconfirmed"}, verdict=self.label_of("cand-0"))
        self.assertEqual(events["cand-0"], ("neutral", SERVED_IDENTITY_UNCONFIRMED))

    def test_an_unconfirmed_judge_voids_the_whole_comparison(self):
        events = self.judged({"judge-report": "unconfirmed"})
        self.assertEqual(set(events.values()), {("neutral", SERVED_IDENTITY_UNCONFIRMED)})

    def test_a_substituted_candidate_keeps_voiding_everything(self):
        events = self.judged({"cand-1": "mismatch"})
        self.assertEqual(set(events.values()), {("neutral", SERVED_MODEL_MISMATCH)})

    def test_an_unconfirmed_judge_choice_is_not_measured(self):
        evidence = self.build(verdict="candidate_A")
        evidence.requested_model = lambda attempt, kind, profile, metadata: metadata.get("model")
        [judge] = arena_judges(evidence)
        judge.metadata["served_identity"] = "unconfirmed"
        graded = {f"cand-{index}": (evidence.artifacts[f"cand-{index}"].metadata["sha256"], mark)
                  for index, mark in enumerate(["PASS", "FAIL", "FAIL"])}
        event, _ = judge_choice_events(evidence, GRADE, judge, graded)
        self.assertEqual((event.result, event.neutral_reason),
                         ("neutral", SERVED_IDENTITY_UNCONFIRMED))


class WriterTests(OutcomeFixture):
    def test_an_unconfirmed_writer_is_kept_but_not_credited(self):
        artifact = self.snapshot("auto-luna", observed=[], extra={"served_identity": "unconfirmed"})
        self.checks(artifact, {"functional": VerificationVerdict.PASSED,
                               "tests": VerificationVerdict.PASSED})
        [event] = self.events(WRITER_SIGNAL)
        self.assertEqual((event.profile_id, event.result, event.neutral_reason),
                         ("auto-luna", "neutral", SERVED_IDENTITY_UNCONFIRMED))

    def test_a_declared_writer_is_still_measured(self):
        artifact = self.snapshot("codex-default", observed=["gpt-5.6-sol"],
                                 extra={"served_identity": "declared"})
        self.checks(artifact, {"functional": VerificationVerdict.PASSED,
                               "tests": VerificationVerdict.PASSED})
        [event] = self.events(WRITER_SIGNAL)
        self.assertEqual(event.result, "success")


class HistoryTests(OutcomeFixture):
    """Résultats enregistrés AVANT la règle : jamais effacés, jamais comptés."""

    def legacy_failure(self, artifact, dedup):
        return OutcomeEvent(
            dedup_key=dedup, signal="arena_comparison", result="failure",
            role="architect_candidate", profile_id="auto-luna",
            runtime_db=self.store.database_path, run_id=self.run.id,
            root_run_id=self.run.id, task_id=artifact.task_id, attempt_id=artifact.attempt_id,
            artifact_id=artifact.id, artifact_sha256=artifact.metadata["sha256"],
            verification_ids=(), decision_id=None, model_requested="gpt-5.6-luna",
            model_served=None, methodology="bug-fix", task_type="bug_fix")

    def test_a_recorded_unconfirmed_result_stays_in_the_source_but_out_of_the_measure(self):
        runtime = Path(self.root) / "runtime"
        unconfirmed = self.snapshot("auto-luna", observed=[],
                                    extra={"served_identity": "unconfirmed"})
        declared = self.snapshot("auto-luna", observed=["gpt-5.6-luna"],
                                 extra={"served_identity": "declared"})
        self.assertEqual(self.governor.record_outcomes([
            self.legacy_failure(unconfirmed, "legacy-1"),
            self.legacy_failure(declared, "legacy-2")]), 2)
        with tempfile.TemporaryDirectory() as scratch:
            payload = compile_qualifications(runtime, output=Path(scratch) / "q.json",
                                             min_samples=1)
        self.assertEqual(payload["sources"]["outcome_observations"]["record_count"], 2)
        self.assertEqual(payload["excluded"]["outcome_identity_unconfirmed"], 1)
        entry = next(item for item in payload["qualifications"]
                     if item["profile_id"] == "auto-luna" and item["key"] == "architect_candidate")
        self.assertEqual((entry["sample_count"], entry["task_failure_count"]), (1, 1))
        # La mesure lue par la sélection ne voit que l'échantillon d'identité établie.
        evidence = PerformanceSnapshot(payload).evidence(
            "auto-luna", (("outcome", "architect_candidate"),))
        self.assertEqual(evidence.sample_count, 1)


if __name__ == "__main__":
    unittest.main()
