"""Mémoire de performance hiérarchique : profil + rôle + type de tâche.

Chaîne réelle : governor.db → compile_qualifications → load_qualifications →
PerformanceSnapshot → select_profile_for_role. Hiérarchie lue par la
sélection : outcome/<rôle>/<task_type>, puis outcome/<rôle>, puis les replis
existants. Profils fictifs uniquement.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import hashlib
import unittest
from unittest import mock

import governor as governor_module
from execution_roles import evidence_keys
from methodology import canonical_task_type
from model_selection import _role_rankings
from performance import PerformanceSnapshot
from selection import POLICY_NAMES
from test_outcome_qualification import (
    EPOCH, NEW, OLD, WRITER, OutcomeQualificationFixture, profile,
)


def writer_keys(task_type):
    return evidence_keys(task_type, task_type=task_type, role="writer")


class TaskTypeOutcomeFixture(OutcomeQualificationFixture):
    def typed(self, profile_id, task_type, *, success=0, failure=0, neutral=0,
              at=NEW, model="model-a", methodology=None):
        for result, count in (("success", success), ("failure", failure), ("neutral", neutral)):
            for _ in range(count):
                self.counter += 1
                row = {
                    "dedup_key": hashlib.sha256(f"t{self.counter}".encode()).hexdigest(),
                    "runtime_db": "potato.db", "run_id": f"run-{self.counter}",
                    "root_run_id": f"run-{self.counter}",
                    "artifact_id": f"artifact-{self.counter}", "artifact_sha256": "a" * 64,
                    "verification_ids": [f"v-{self.counter}"],
                    "profile_id": profile_id, "role": "writer", "signal": WRITER,
                    "result": result,
                    "neutral_reason": "inconclusive" if result == "neutral" else None,
                    "task_type": task_type, "methodology": methodology or "debug-first",
                    "model_requested": model, "model_served": [f"{model}-served"],
                    "context": {},
                }
                with mock.patch.object(governor_module, "_now", return_value=at):
                    self.assertEqual(self.governor.record_outcomes([row]), 1)


class CompilationTests(TaskTypeOutcomeFixture):
    def test_specific_entries_sit_beside_the_general_one(self):
        self.typed("writer-a", "bug_fix", success=3)
        self.typed("writer-a", "feature", failure=4)
        payload = self.compile()
        general = self.entry(payload, "writer-a", "outcome", "writer")
        bug_fix = self.entry(payload, "writer-a", "outcome", "writer/bug_fix")
        feature = self.entry(payload, "writer-a", "outcome", "writer/feature")
        self.assertEqual((general["sample_count"], general["success_count"]), (7, 3))
        self.assertEqual((bug_fix["status"], bug_fix["sample_count"],
                          bug_fix["success_count"]), ("measured", 3, 3))
        self.assertEqual((feature["status"], feature["sample_count"],
                          feature["success_count"]), ("measured", 4, 0))
        self.assertEqual(bug_fix["provenance"]["parent_key"], "writer")
        self.assertEqual(bug_fix["provenance"]["task_type"], "bug_fix")

    def test_specific_views_partition_the_general_without_double_counting(self):
        self.typed("writer-a", "bug_fix", success=2, failure=1, neutral=1)
        self.typed("writer-a", "feature", success=1, failure=3)
        payload = self.compile()
        general = self.entry(payload, "writer-a", "outcome", "writer")
        specific = [self.entry(payload, "writer-a", "outcome", key)
                    for key in ("writer/bug_fix", "writer/feature")]
        self.assertEqual(general["sample_count"], sum(item["sample_count"] for item in specific))
        self.assertEqual(general["success_count"],
                         sum(item["success_count"] for item in specific))
        self.assertEqual(sorted(general["provenance"]["dedup_keys"]), sorted(
            key for item in specific for key in item["provenance"]["dedup_keys"]))
        # La source n'est comptée qu'une fois : 8 événements bruts, pas 16.
        self.assertEqual(payload["sources"]["outcome_observations"]["record_count"], 8)
        self.assertEqual(len(self.raw_rows()), 8)
        # Et la sélection lit une seule mesure, jamais leur somme.
        evidence = PerformanceSnapshot(payload).evidence("writer-a", writer_keys("feature"))
        self.assertEqual((evidence.key, evidence.sample_count), ("writer/feature", 4))

    def test_neutral_does_not_count_in_specific_measure(self):
        self.typed("writer-a", "bug_fix", success=2, neutral=5)
        entry = self.entry(self.compile(), "writer-a", "outcome", "writer/bug_fix")
        self.assertEqual((entry["status"], entry["sample_count"]), ("insufficient_data", 2))
        self.assertEqual(entry["provenance"]["neutral_count"], 5)
        self.assertEqual(entry["provenance"]["record_count"], 7)

    def test_evidence_since_applies_to_specific_measures(self):
        self.typed("writer-a", "bug_fix", failure=6, at=OLD)
        self.typed("writer-a", "bug_fix", success=3)
        payload = self.compile(evidence_since={"writer-a": EPOCH})
        entry = self.entry(payload, "writer-a", "outcome", "writer/bug_fix")
        self.assertEqual((entry["sample_count"], entry["success_count"]), (3, 3))
        self.assertEqual(entry["evidence_since"], EPOCH)
        self.assertEqual(payload["excluded"]["outcome_before_epoch"], 6)

    def test_model_versions_are_kept_in_provenance_only(self):
        self.typed("writer-a", "bug_fix", success=2, model="model-v1")
        self.typed("writer-a", "bug_fix", failure=1, model="model-v2")
        payload = self.compile()
        entry = self.entry(payload, "writer-a", "outcome", "writer/bug_fix")
        self.assertEqual(entry["provenance"]["by_model_requested"], {
            "model-v1": {"success": 2, "failure": 0, "neutral": 0},
            "model-v2": {"success": 0, "failure": 1, "neutral": 0},
        })
        self.assertEqual(entry["provenance"]["models_served"],
                         ["model-v1-served", "model-v2-served"])
        # Pas de quatrième axe : aucune clé de qualification par modèle.
        self.assertFalse([item for item in payload["qualifications"]
                          if "model-v1" in item["key"]])

    def test_unreadable_model_metadata_does_not_block_compilation(self):
        self.typed("writer-a", "bug_fix", success=3)
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(self.governor.database_path)) as connection:
            connection.execute("DROP TRIGGER outcome_observations_no_update")
            connection.execute("UPDATE outcome_observations SET model_served_json='{bad'")
            connection.commit()
        entry = self.entry(self.compile(), "writer-a", "outcome", "writer/bug_fix")
        self.assertEqual(entry["sample_count"], 3)
        self.assertEqual(entry["provenance"]["models_served"], [])

    def test_task_types_are_normalized_without_guessing(self):
        self.typed("writer-a", "bugfix.v1", success=1)
        self.typed("writer-a", "program.v2c", success=1, methodology="feature")
        self.typed("writer-a", "program.v2c", success=1, methodology="debug-first")
        payload = self.compile()
        self.assertEqual(self.entry(payload, "writer-a", "outcome",
                                    "writer/bug_fix")["sample_count"], 1)
        self.assertEqual(self.entry(payload, "writer-a", "outcome",
                                    "writer/feature")["sample_count"], 1)
        # Le troisième reste inconnu : il ne compte que dans la mesure générale.
        self.assertEqual(self.entry(payload, "writer-a", "outcome", "writer")["sample_count"], 3)
        self.assertIsNone(canonical_task_type("program.v2c", "debug-first"))

    def test_compilation_is_deterministic(self):
        self.typed("writer-a", "feature", success=2, failure=1)
        self.typed("writer-b", "bug_fix", success=1, neutral=1)
        self.typed("writer-a", "bug_fix", failure=2)
        self.compile()
        first = self.output.read_bytes()
        self.compile()
        self.assertEqual(first, self.output.read_bytes())
        keys = [(item["profile_id"], item["dimension"], item["key"])
                for item in self.compile()["qualifications"]]
        self.assertEqual(keys, sorted(keys))


class LookupTests(TaskTypeOutcomeFixture):
    def test_lookup_order_is_specific_then_general_then_existing(self):
        keys = writer_keys("bug_fix")
        self.assertEqual(keys[:2], (("outcome", "writer/bug_fix"), ("outcome", "writer")))
        self.assertLess(keys.index(("outcome", "writer")), keys.index(("role", "writer")))
        # Sans task_type, rien ne change.
        self.assertEqual(evidence_keys("bug_fix", task_type=None), evidence_keys("bug_fix"))
        architecture = evidence_keys("architecture", task_type="architecture")
        self.assertEqual(architecture.index(("outcome", "architect_candidate/architecture")) + 1,
                         architecture.index(("outcome", "architect_candidate")))

    def test_secondary_role_type_never_precedes_primary_role(self):
        keys = evidence_keys("investigation", task_type="investigation")
        self.assertLess(keys.index(("outcome", "investigator")),
                        keys.index(("outcome", "explorer/investigation")))
        self.assertLess(keys.index(("outcome", "investigator/investigation")),
                        keys.index(("outcome", "investigator")))

    def test_measured_bug_fix_is_used_before_general_writer(self):
        self.typed("writer-a", "bug_fix", success=3)
        self.typed("writer-a", "feature", failure=5)
        evidence = PerformanceSnapshot(self.compile()).evidence("writer-a", writer_keys("bug_fix"))
        self.assertEqual((evidence.key, evidence.successes, evidence.task_failures),
                         ("writer/bug_fix", 3, 0))

    def test_feature_has_an_independent_measure(self):
        self.typed("writer-a", "bug_fix", success=3)
        self.typed("writer-a", "feature", failure=5)
        evidence = PerformanceSnapshot(self.compile()).evidence("writer-a", writer_keys("feature"))
        self.assertEqual((evidence.key, evidence.successes, evidence.task_failures),
                         ("writer/feature", 0, 5))

    def test_insufficient_specific_falls_back_to_general_writer(self):
        self.typed("writer-a", "bug_fix", failure=2)
        self.typed("writer-a", "feature", success=6)
        evidence = PerformanceSnapshot(self.compile()).evidence("writer-a", writer_keys("bug_fix"))
        self.assertEqual((evidence.dimension, evidence.key, evidence.status),
                         ("outcome", "writer", "measured"))

    def test_absent_specific_falls_back_to_general_writer(self):
        self.typed("writer-a", "feature", success=4)
        evidence = PerformanceSnapshot(self.compile()).evidence(
            "writer-a", writer_keys("refactoring"))
        self.assertEqual((evidence.key, evidence.status), ("writer", "measured"))

    def test_insufficient_specific_never_overrides_established_general(self):
        # 2 échecs bug_fix (insuffisant) contre 18/20 en général : le général décide.
        self.typed("writer-a", "bug_fix", failure=2)
        self.typed("writer-a", "feature", success=18)
        self.typed("writer-b", "feature", success=10, failure=10)
        decision = self.choose(self.compile(), "bug_fix",
                               [profile("writer-a", declared=0.0),
                                profile("writer-b", declared=1.0)],
                               keys=writer_keys("bug_fix"))
        self.assertEqual(decision.selected, "writer-a")
        self.assertEqual(decision.merits[0].evidence.key, "writer")


class SelectionTests(TaskTypeOutcomeFixture):
    def specialists(self):
        # writer-a excelle en bug_fix et peine en feature ; writer-b l'inverse.
        self.typed("writer-a", "bug_fix", success=18, failure=2)
        self.typed("writer-a", "feature", success=2, failure=18)
        self.typed("writer-b", "bug_fix", success=2, failure=18)
        self.typed("writer-b", "feature", success=18, failure=2)
        return [profile("writer-a", declared=0.5), profile("writer-b", declared=0.5)]

    def test_same_profile_better_at_bug_fix_worse_at_feature(self):
        self.specialists()
        view = PerformanceSnapshot(self.compile())
        bug_fix = view.evidence("writer-a", writer_keys("bug_fix"))
        feature = view.evidence("writer-a", writer_keys("feature"))
        self.assertGreater(bug_fix.quality, 0.85)
        self.assertLess(feature.quality, 0.15)
        # En général, les deux profils sont à égalité (20/40).
        general = view.evidence("writer-a", (("outcome", "writer"),))
        self.assertEqual(general.quality, 0.5)

    def test_quality_first_switches_profile_with_task_type(self):
        profiles = self.specialists()
        payload = self.compile()
        bug_fix = self.choose(payload, "bug_fix", profiles, keys=writer_keys("bug_fix"))
        feature = self.choose(payload, "feature", profiles, keys=writer_keys("feature"))
        self.assertEqual(bug_fix.selected, "writer-a")
        self.assertEqual(feature.selected, "writer-b")
        self.assertIn("evidence=writer/bug_fix", bug_fix.rationale[-1])
        self.assertIn("evidence=writer/feature", feature.rationale[-1])

    def test_role_plan_writer_follows_task_type(self):
        # Chemin réel du rédacteur des parcours d'écriture (plan_roles).
        profiles = {item["id"]: item for item in self.specialists()}
        snapshot = PerformanceSnapshot(self.compile())
        chosen = {}
        for task_type in ("bug_fix", "feature"):
            ranked = _role_rankings(sorted(profiles), profiles, snapshot=snapshot,
                                    policy="quality_first", base=(), task_type=task_type)
            chosen[task_type] = ranked("feature", (), role="writer")[0]
        self.assertEqual(chosen, {"bug_fix": "writer-a", "feature": "writer-b"})

    def test_without_outcomes_every_policy_ranks_exactly_as_before(self):
        self.launches("writer-a", 6)
        self.launches("writer-b", 3)
        self.launches("writer-c", 1)
        payload = self.compile()
        profiles = [profile("writer-a", declared=0.2), profile("writer-b", declared=0.8),
                    profile("writer-c", declared=0.5)]
        for policy in POLICY_NAMES:
            for task_type in ("bug_fix", "feature"):
                with self.subTest(policy=policy, task_type=task_type):
                    now = self.choose(payload, task_type, profiles, policy=policy,
                                      keys=evidence_keys(task_type, task_type=task_type))
                    before = self.choose(payload, task_type, profiles, policy=policy,
                                         keys=evidence_keys(task_type))
                    self.assertEqual(now.ranked, before.ranked)
                    self.assertEqual([item.as_dict() for item in now.merits],
                                     [item.as_dict() for item in before.merits])

    def test_other_policies_only_move_through_this_evidence(self):
        profiles = self.specialists()
        payload = self.compile()
        for policy in POLICY_NAMES:
            with self.subTest(policy=policy):
                # Sans task_type, la lecture reste exactement l'ancienne.
                legacy = self.choose(payload, "writer", profiles, policy=policy,
                                     keys=evidence_keys("writer"))
                untyped = self.choose(payload, "writer", profiles, policy=policy,
                                      keys=evidence_keys("writer", task_type=None))
                self.assertEqual(legacy.ranked, untyped.ranked)
                self.assertEqual(legacy.merits[0].evidence.key, "writer")
                # Avec task_type, seule la preuve change : elle devient spécifique.
                typed = self.choose(payload, "writer", profiles, policy=policy,
                                    keys=writer_keys("bug_fix"))
                self.assertEqual({item.evidence.key for item in typed.merits},
                                 {"writer/bug_fix"})


if __name__ == "__main__":
    unittest.main()
