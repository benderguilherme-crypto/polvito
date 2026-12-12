"""D2 (19 oct.) : aucune promotion sur un ensemble de preuves silencieusement incomplet.

Run réel p2-v03 : le candidat compilé depuis le runtime isolé avait 5 observations
fournisseurs au lieu de 158 et 5 résultats au lieu de 10 ; seule la source tombée à zéro
(benchmark) avait été signalée. Les sources sont des comptes BRUTS : une exclusion
légitime (époque, fraîcheur) ne retire rien d'une source, elle est comptée à part. Toute
disparition est donc refusée ; avec les empreintes par enregistrement, la preuve est
exacte et un autre runtime qui contient tout l'actif reste acceptable. Aucun appel.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import hashlib
import json
import shutil
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from governor import ResourceGovernor
from graded_outcomes import grid_events
from qualification import (QualificationError, _canonical, compile_qualifications,
                           evidence_integrity, integrity_reasons, load_qualifications,
                           promote_candidate, rollback_promotion)
from snapshot_candidate import prepare_candidate
from test_closure_gaps import grade_of
from test_outcomes import OutcomeFixture


def legacy(payload):
    """Instantané d'avant les empreintes par enregistrement."""
    return {key: value for key, value in payload.items() if key != "source_members"}


def source(count, tag):
    return {"record_count": count, "digest": hashlib.sha256(f"{tag}{count}".encode()).hexdigest()}


class IntegrityFixture(OutcomeFixture):
    def setUp(self):
        super().setUp()
        self.runtime = self.root / "runtime"
        self.active = self.root / "qualifications.json"
        self.profiles = {"synth-a": {"model": "model-s", "options": {}}}

    def record(self, count=1):
        for _ in range(count):
            artifact = self.snapshot("synth-a", extra={
                "multi_agent_role": "architecture_synthesizer", "model": "model-s"})
            events, _ = grid_events(self.store, self.run.id, grade_of((artifact, "PASS")))
            self.assertGreater(self.governor.record_outcomes(events), 0)

    def compile(self, runtime=None, output=None, **options):
        return compile_qualifications(runtime or self.runtime, output=output or self.active,
                                      min_samples=3, **options)

    def sha(self, path):
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()

    def drop_outcomes(self, runtime, keep):
        """Perte simulée dans une COPIE : la table est en ajout seul, son garde-fou est
        retiré de la copie seulement pour fabriquer la disparition."""
        with sqlite3.connect(runtime / "governor.db") as connection:
            for (name,) in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'trigger' "
                    "AND tbl_name = 'outcome_observations'").fetchall():
                connection.execute(f'DROP TRIGGER "{name}"')
            rows = [row[0] for row in connection.execute(
                "SELECT rowid FROM outcome_observations ORDER BY rowid")]
            connection.executemany("DELETE FROM outcome_observations WHERE rowid = ?",
                                   [(row,) for row in rows[keep:]])


class RealRunShapeTests(IntegrityFixture):
    def test_every_lost_source_of_the_p2_v03_shape_is_reported(self):
        # Écart initial : seule « benchmark_results » (2 → 0) était signalée.
        active = {"sources": {"benchmark_results": source(2, "b"),
                              "outcome_observations": source(10, "o"),
                              "provider_observations": source(158, "p")}}
        candidate = {"sources": {"benchmark_results": source(0, "b"),
                                 "outcome_observations": source(5, "o"),
                                 "provider_observations": source(5, "p")}}
        report = evidence_integrity(active, candidate)
        self.assertFalse(report["ok"])
        self.assertEqual(integrity_reasons(report), [
            "evidence_records_lost:benchmark_results(2→0)",
            "evidence_records_lost:outcome_observations(10→5)",
            "evidence_records_lost:provider_observations(158→5)"])

    def test_same_count_with_other_content_is_a_replacement(self):
        active = {"sources": {"outcome_observations": source(4, "x")}}
        candidate = {"sources": {"outcome_observations": source(4, "y")}}
        self.assertEqual(integrity_reasons(evidence_integrity(active, candidate)),
                         ["evidence_records_replaced:outcome_observations(4→4)"])


class ExactIntegrityTests(IntegrityFixture):
    def test_growth_of_the_same_runtime_is_accepted(self):
        self.record(2)
        active = self.compile()
        self.record()
        candidate = self.compile(output=self.root / "candidate.json")
        report = evidence_integrity(active, candidate)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["notes"], [])

    def test_a_partial_loss_is_proven_record_by_record(self):
        self.record(3)
        active = self.compile()
        copy = self.root / "copy"
        shutil.copytree(self.runtime, copy)
        self.drop_outcomes(copy, keep=1)
        candidate = self.compile(copy, self.root / "candidate.json")
        [refusal] = evidence_integrity(active, candidate)["refusals"]
        self.assertEqual((refusal["source"], refusal["problem"], refusal["lost"],
                          refusal["verified"]),
                         ("outcome_observations", "records_lost", 2, True))

    def test_a_complete_loss_is_refused(self):
        self.record(2)
        active = self.compile()
        empty = self.root / "empty"
        empty.mkdir()
        candidate = self.compile(empty, self.root / "candidate.json")
        reasons = integrity_reasons(evidence_integrity(active, candidate))
        self.assertIn("evidence_records_lost:outcome_observations(2→0)", reasons)

    def test_another_runtime_holding_every_active_record_is_accepted(self):
        self.record(2)
        active = self.compile()
        copy = self.root / "copy"
        shutil.copytree(self.runtime, copy)
        candidate = self.compile(copy, self.root / "candidate.json")
        report = evidence_integrity(active, candidate)
        self.assertTrue(report["ok"], report)
        self.assertEqual(candidate, active)  # mêmes preuves, même instantané

    def test_a_disjoint_runtime_with_more_records_is_refused(self):
        self.record(1)
        active = self.compile()
        other = self.root / "other"
        self.governor = ResourceGovernor(other)
        self.record(3)
        candidate = self.compile(other, self.root / "candidate.json")
        report = evidence_integrity(active, candidate)
        self.assertEqual([(item["problem"], item["verified"]) for item in report["refusals"]],
                         [("records_lost", True)])

    def test_legitimate_epoch_and_freshness_filters_lose_nothing(self):
        self.record(3)
        active = self.compile()
        future = datetime(2100, 1, 1, tzinfo=UTC).isoformat()
        filtered = self.compile(output=self.root / "candidate.json",
                                evidence_since={"synth-a": future}, max_evidence_age_days=1,
                                as_of=future)
        self.assertGreater(filtered["excluded"]["outcome_before_epoch"], 0)
        self.assertTrue(evidence_integrity(active, filtered)["ok"])

    def test_without_fingerprints_a_disjoint_bigger_runtime_is_only_noted(self):
        # Limite connue d'un ancien instantané : sans empreintes, seule une baisse de
        # compte ou un remplacement à compte égal est prouvable ; c'est dit.
        self.record(2)
        active = legacy(self.compile())
        self.record(1)
        candidate = legacy(self.compile(output=self.root / "candidate.json"))
        report = evidence_integrity(active, candidate)
        self.assertTrue(report["ok"])
        self.assertIn("fingerprints missing", report["notes"][0])

    def test_tampered_fingerprints_are_refused_at_load(self):
        self.record(1)
        payload = self.compile()
        payload["source_members"]["outcome_observations"] = ["0" * 64]
        self.active.write_bytes(_canonical(payload) + b"\n")
        with self.assertRaises(QualificationError):
            load_qualifications(self.active)


class PromotionTests(IntegrityFixture):
    def test_promotion_refuses_a_lossy_candidate_and_keeps_the_active(self):
        self.record(3)
        self.compile()
        before = self.sha(self.active)
        copy = self.root / "copy"
        shutil.copytree(self.runtime, copy)
        self.drop_outcomes(copy, keep=1)
        candidate = self.root / "candidate.json"
        self.compile(copy, candidate)
        with self.assertRaisesRegex(QualificationError, "loses evidence"):
            promote_candidate(candidate, self.sha(candidate), self.active, copy,
                              history_root=self.root / "history", profiles=self.profiles)
        self.assertEqual(self.sha(self.active), before)

    def test_a_complete_candidate_still_promotes_and_rolls_back(self):
        self.record(1)
        self.compile()
        before = self.sha(self.active)
        self.record()
        candidate = self.root / "candidate.json"
        self.compile(output=candidate)
        history = self.root / "history"
        promote_candidate(candidate, self.sha(candidate), self.active, self.runtime,
                          history_root=history, profiles=self.profiles)
        rollback_promotion(before, self.active, history_root=history)
        self.assertEqual(self.sha(self.active), before)

    def test_the_prepared_candidate_reports_every_loss(self):
        self.record(3)
        self.compile()
        copy = self.root / "copy"
        shutil.copytree(self.runtime, copy)
        self.drop_outcomes(copy, keep=1)
        self.record()  # nouvelle preuve dans l'actif : le candidat de « copy » reste périmé
        report = prepare_candidate(self.active, copy, profiles=self.profiles)
        self.assertFalse(report["promotable"])
        self.assertIn("evidence_records_lost:outcome_observations(3→1)",
                      report["refusal_reasons"])
        self.assertIsNone(report["promote_command"])
        self.assertTrue(json.loads(Path(report["report_path"]).read_text())
                        ["evidence_integrity"]["refusals"])
