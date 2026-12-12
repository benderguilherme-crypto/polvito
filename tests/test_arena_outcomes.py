"""Lot 3 : outcomes des candidats Arena tirés du verdict du juge à l'aveugle.

Les cas de jugement sont construits à la main (preuves figées, rapport réel sur
disque) ; le parcours de bout en bout réutilise l'Arena simulée du Lot 0.
Aucun modèle n'est appelé.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from arena_outcomes import ARENA_SIGNAL, arena_events, arena_judges
from execution_roles import evidence_keys
from governor import ResourceGovernor
from models import (
    Artifact, ArtifactKind, Task, TaskState, Verification, VerificationKind,
    VerificationVerdict,
)
from multi_agent import arena_blinding
from outcomes import extract_run_outcomes
from performance import PerformanceSnapshot
from selection import POLICY_NAMES
from test_outcome_qualification import OutcomeQualificationFixture, profile

NOW = "2026-10-07T00:00:00Z"


class JudgementFixture(unittest.TestCase):
    """Un run Arena figé : candidats, juge, audit d'aveuglement et verdict."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)

    def tearDown(self):
        self.temp_dir.cleanup()

    def build(self, *, verdict="candidate_A", profiles=("alpha", "beta", "gamma"),
              seed="fixed-seed", judge="judge-x", judge_model="model-judge",
              judge_served=("served-judge",), judge_family="family-j",
              audit_overrides=None, accepted=True, result_extra=None, families=None):
        tasks, artifacts = {}, {}
        original = []
        for index, profile_id in enumerate(profiles):
            task_id, artifact_id = f"task-cand-{index}", f"cand-{index}"
            tasks[task_id] = Task(
                task_id, "run-1", f"candidate_{index}", index + 1, TaskState.COMPLETED,
                NOW, NOW, kind="agent_readonly",
                metadata={"multi_agent": {"role": "arena_candidate"}},
            )
            artifacts[artifact_id] = Artifact(
                artifact_id, "run-1", task_id, f"attempt-cand-{index}",
                ArtifactKind.REPORT, f"/dev/null/{artifact_id}", {
                    "sha256": hashlib.sha256(artifact_id.encode()).hexdigest(),
                    "profile_id": profile_id, "model": f"model-{profile_id}",
                    "observed_models": [f"served-{profile_id}"],
                    "family": (families or {}).get(profile_id, f"family-{profile_id}"),
                    "multi_agent_role": "arena_candidate",
                }, NOW,
            )
            original.append(artifact_id)
        blind = arena_blinding(original, seed=seed)
        candidate_meta = [artifacts[item].metadata for item in original]
        audit = {
            **blind,
            "candidate_profiles": {item: artifacts[item].metadata["profile_id"]
                                   for item in original},
            "judge_profile": judge,
            "judge_in_producers": judge in profiles,
            "judge_same_model_as_producer": False,
            "judge_same_family_as_producer": judge_family in {
                meta["family"] for meta in candidate_meta},
            "independent": judge not in profiles,
            "blind": True,
            **(audit_overrides or {}),
        }
        content = json.dumps({"status": "completed", "role": "arena_judge",
                              "result": {"verdict": verdict, **(result_extra or {})}}).encode()
        report = self.root / "judge.json"
        report.write_bytes(content)
        artifacts["judge-report"] = Artifact(
            "judge-report", "run-1", "task-judge", "attempt-judge", ArtifactKind.REPORT,
            str(report), {
                "sha256": hashlib.sha256(content).hexdigest(), "profile_id": judge,
                "model": judge_model, "observed_models": list(judge_served),
                "family": judge_family, "multi_agent_role": "arena_judge",
                "blind_mapping": dict(blind["mapping"]), "arena_blinding": audit,
            }, NOW,
        )
        verifications = [Verification(
            "policy-judge", "run-1", "task-judge", "attempt-judge", VerificationKind.POLICY,
            VerificationVerdict.PASSED if accepted else VerificationVerdict.FAILED,
            {"artifact_id": "judge-report", "business_evidence": False}, NOW,
        )]
        self.blind = blind
        self.evidence = SimpleNamespace(
            artifacts=artifacts, tasks=tasks, verifications=verifications,
            run=SimpleNamespace(id="run-1"), root_run_id="run-1",
            store=SimpleNamespace(database_path="runtime.db"), decision_id="7",
            methodology="arena", task_type="architecture",
        )
        return self.evidence

    def events(self, **kwargs):
        evidence = self.build(**kwargs)
        [judge] = arena_judges(evidence)
        return arena_events(evidence, judge)

    def results(self, events):
        return {event.profile_id: (event.result, event.neutral_reason) for event in events}


class ArenaJudgementTests(JudgementFixture):
    def test_clear_winner_is_success_and_every_compared_loser_failure(self):
        events = self.events(verdict="candidate_B")
        winner = self.evidence.artifacts[self.blind["mapping"]["candidate_B"]].metadata["profile_id"]
        results = self.results(events)
        self.assertEqual(len(events), 3)
        self.assertEqual(results.pop(winner), ("success", None))
        self.assertEqual(set(results.values()), {("failure", None)})
        for event in events:
            self.assertEqual((event.signal, event.role), (ARENA_SIGNAL, "architect_candidate"))
            self.assertEqual(event.context["winner_label"], "candidate_B")
            self.assertEqual(event.context["compared_count"], 3)
            self.assertTrue(event.context["blind"])
            self.assertEqual(event.context["label_seed"], "fixed-seed")
            self.assertEqual(event.context["judge_profile"], "judge-x")
            self.assertEqual(event.context["mapping"], self.blind["mapping"])
            self.assertEqual(event.verification_ids, ("policy-judge",))
            self.assertEqual(event.model_requested, f"model-{event.profile_id}")
            self.assertEqual(event.model_served, (f"served-{event.profile_id}",))

    def test_neutral_verdicts_never_score(self):
        for verdict in ("tie", "insufficient_evidence", "none_admissible"):
            with self.subTest(verdict=verdict):
                events = self.events(verdict=verdict)
                self.assertEqual({event.result for event in events}, {"neutral"})
                self.assertEqual({event.neutral_reason for event in events}, {verdict})

    def test_invalid_verdicts_are_neutral(self):
        for verdict, reason in (("candidate_Z", "invalid_verdict"), (None, "invalid_verdict"),
                                ("alpha", "invalid_verdict")):
            with self.subTest(verdict=verdict):
                events = self.events(verdict=verdict)
                self.assertEqual({(e.result, e.neutral_reason) for e in events},
                                 {("neutral", reason)})

    def test_rejected_judge_output_is_neutral(self):
        events = self.events(accepted=False)
        self.assertEqual({e.neutral_reason for e in events}, {"judge_output_rejected"})

    def test_judge_who_produced_a_candidate_is_neutral(self):
        events = self.events(judge="beta")
        self.assertEqual({e.neutral_reason for e in events}, {"judge_in_producers"})
        # Même si le drapeau enregistré mentait, le recalcul l'attrape.
        events = self.events(judge="beta", audit_overrides={"judge_in_producers": False})
        self.assertEqual({e.neutral_reason for e in events}, {"judge_in_producers"})

    def test_judge_served_by_a_producer_model_is_neutral(self):
        events = self.events(judge_served=("served-alpha",))
        self.assertEqual({e.neutral_reason for e in events}, {"judge_same_model_as_producer"})
        events = self.events(audit_overrides={"judge_same_model_as_producer": True})
        self.assertEqual({e.neutral_reason for e in events}, {"judge_same_model_as_producer"})

    def test_same_family_but_different_model_is_allowed_and_marked(self):
        events = self.events(judge_family="family-shared",
                             families={"alpha": "family-shared"})
        self.assertEqual({e.result for e in events}, {"success", "failure"})
        self.assertTrue(all(e.context["judge_same_family_as_producer"] for e in events))

    def test_shuffled_mapping_remaps_to_the_real_profile_never_the_original_order(self):
        original = ["cand-0", "cand-1", "cand-2"]
        seed = next(f"perm-{n}" for n in range(200)
                    if arena_blinding(original, seed=f"perm-{n}")["presented_order"][0]
                    != "cand-0")
        events = self.events(verdict="candidate_A", seed=seed)
        presented_first = self.blind["presented_order"][0]
        self.assertNotEqual(presented_first, "cand-0")
        winner_profile = self.evidence.artifacts[presented_first].metadata["profile_id"]
        self.assertEqual(self.results(events)[winner_profile], ("success", None))
        # Le premier produit (alpha) a perdu : l'ordre original n'apprend rien.
        self.assertEqual(self.results(events)["alpha"], ("failure", None))
        winner_event = next(e for e in events if e.result == "success")
        self.assertEqual(winner_event.artifact_id, presented_first)
        self.assertEqual(winner_event.context["candidate_label"], "candidate_A")

    def test_single_survivor_is_neutral(self):
        events = self.events(profiles=("alpha",))
        self.assertEqual(self.results(events), {"alpha": ("neutral", "single_survivor")})
        events = self.events(result_extra={"comparison_status": "single_survivor"},
                             verdict="insufficient_evidence")
        self.assertEqual({e.neutral_reason for e in events}, {"single_survivor"})

    def test_invalid_or_tampered_mapping_is_neutral(self):
        events = self.events(audit_overrides={"blind": False})
        self.assertEqual({e.neutral_reason for e in events}, {"invalid_blind_mapping"})
        evidence = self.build()
        judge = evidence.artifacts["judge-report"]
        swapped = dict(judge.metadata["blind_mapping"])
        swapped["candidate_A"], swapped["candidate_B"] = swapped["candidate_B"], swapped["candidate_A"]
        evidence.artifacts["judge-report"] = Artifact(
            judge.id, judge.run_id, judge.task_id, judge.attempt_id, judge.kind,
            judge.location, {**judge.metadata, "blind_mapping": swapped}, judge.created_at)
        events = arena_events(evidence, evidence.artifacts["judge-report"])
        self.assertEqual({e.neutral_reason for e in events}, {"invalid_blind_mapping"})

    def test_tampered_judge_report_is_neutral(self):
        evidence = self.build(verdict="candidate_A")
        Path(evidence.artifacts["judge-report"].location).write_text(
            json.dumps({"result": {"verdict": "candidate_B"}}))
        events = arena_events(evidence, evidence.artifacts["judge-report"])
        self.assertEqual({e.neutral_reason for e in events}, {"judge_report_integrity"})

    def test_duplicate_or_missing_candidate_profiles_are_neutral(self):
        self.assertEqual({e.neutral_reason for e in self.events(profiles=("alpha", "alpha"))},
                         {"duplicate_candidate_profile"})
        self.assertEqual({e.neutral_reason for e in self.events(profiles=("alpha", ""))},
                         {"ambiguous_attribution"})

    def test_dedup_keys_are_stable_and_one_series_per_judgement(self):
        first = [e.dedup_key for e in self.events(verdict="candidate_B")]
        again = [e.dedup_key for e in arena_events(
            self.evidence, self.evidence.artifacts["judge-report"])]
        self.assertEqual(first, again)
        self.assertEqual(len(set(first)), 3)


class ArenaRunCaptureTests(unittest.TestCase):
    """Bout en bout : l'Arena simulée du Lot 0 écrit ses outcomes à sa conclusion."""

    def _run_arena(self, verdict):
        import test_arena_blinding as arena

        case = arena.BlindArenaRunTests("test_the_audit_maps_the_verdict_to_the_real_candidate")
        backend = arena.LeakyBackend(judge_verdict=verdict)
        temporary, _, runtime, store, coordinator, compiled, backend = case._run(
            "arena", "arena with 3 alternatives", topology="arena", fanout=3, backend=backend)
        self.addCleanup(temporary.cleanup)
        self.addCleanup(store.close)
        status = coordinator.start(compiled.program_spec)
        return status, store, ResourceGovernor(runtime)

    def test_real_arena_records_winner_and_losers_through_the_mapping(self):
        status, store, governor = self._run_arena("candidate_B")
        self.assertEqual(status.run.state.value, "finished")
        rows = [row for row in governor.list_outcomes(run_id=status.run.id)
                if row["signal"] == ARENA_SIGNAL]
        judge = next(item for item in store.list_artifacts(status.run.id)
                     if item.metadata.get("multi_agent_role") == "arena_judge")
        winner_artifact = judge.metadata["blind_mapping"]["candidate_B"]
        winner_profile = store.get_artifact(winner_artifact).metadata["profile_id"]
        self.assertEqual(len(rows), 3)
        self.assertEqual({row["profile_id"]: row["result"] for row in rows}[winner_profile],
                         "success")
        self.assertEqual(sorted(row["result"] for row in rows), ["failure", "failure", "success"])
        self.assertTrue(all(row["role"] == "architect_candidate" for row in rows))
        # Reprise / relecture : aucun doublon.
        before = len(governor.list_outcomes())
        self.assertEqual(governor.record_outcomes(extract_run_outcomes(store, status.run.id)), 0)
        self.assertEqual(len(governor.list_outcomes()), before)

    def test_real_tie_records_only_neutrals(self):
        status, store, governor = self._run_arena("tie")
        rows = [row for row in governor.list_outcomes(run_id=status.run.id)
                if row["signal"] == ARENA_SIGNAL]
        self.assertTrue(rows)
        self.assertEqual({(row["result"], row["neutral_reason"]) for row in rows},
                         {("neutral", "tie")})


class ArenaQualificationTests(OutcomeQualificationFixture):
    def arena(self, profile_id, result, *, role="architect_candidate", **kwargs):
        self.outcome(profile_id, result, role=role, signal=ARENA_SIGNAL, **kwargs)

    def test_arena_outcomes_compile_into_outcome_role(self):
        for result in ("success", "success", "failure", "neutral"):
            self.arena("arch-a", result)
        entry = self.entry(self.compile(), "arch-a", "outcome", "architect_candidate")
        self.assertEqual((entry["status"], entry["sample_count"], entry["success_count"],
                          entry["task_failure_count"]), ("measured", 3, 2, 1))
        self.assertEqual(entry["provenance"]["neutral_count"], 1)
        self.assertEqual(entry["provenance"]["by_signal"],
                         {ARENA_SIGNAL: {"success": 2, "failure": 1, "neutral": 1}})

    def test_evidence_since_applies_to_arena_outcomes(self):
        from test_outcome_qualification import EPOCH, OLD

        for _ in range(4):
            self.arena("arch-a", "failure", at=OLD)
        for _ in range(3):
            self.arena("arch-a", "success")
        payload = self.compile(evidence_since={"arch-a": EPOCH})
        entry = self.entry(payload, "arch-a", "outcome", "architect_candidate")
        self.assertEqual((entry["sample_count"], entry["success_count"]), (3, 3))
        self.assertEqual(payload["excluded"]["outcome_before_epoch"], 4)

    def test_arena_outcomes_drive_quality_first_for_architecture(self):
        self.launches("arch-a", 10, role="architect_candidate")
        self.launches("arch-b", 10, role="architect_candidate")
        profiles = [profile("arch-a", declared=0.9), profile("arch-b", declared=0.1)]
        for profile_item in profiles:
            profile_item["options"]["qualifications"]["architecture"] = (
                profile_item["options"]["qualifications"]["writer"])
        before = self.choose(self.compile(), "architecture", profiles)
        self.assertEqual(before.selected, "arch-a")
        for _ in range(18):
            self.arena("arch-b", "success")
            self.arena("arch-a", "failure")
        for _ in range(2):
            self.arena("arch-a", "success")
            self.arena("arch-b", "failure")
        after = self.choose(self.compile(), "architecture", profiles)
        self.assertEqual(after.selected, "arch-b")
        self.assertEqual(after.merits[0].evidence.dimension, "outcome")
        self.assertEqual(after.merits[0].evidence.key, "architect_candidate")

    def test_too_few_arena_outcomes_leave_existing_ranking(self):
        self.launches("arch-a", 10, role="architect_candidate")
        self.launches("arch-b", 10, role="architect_candidate")
        self.arena("arch-b", "success")
        self.arena("arch-a", "failure")
        view = PerformanceSnapshot(self.compile())
        self.assertEqual(view.evidence("arch-a", evidence_keys("architecture")).dimension, "role")

    def test_writer_and_arena_outcomes_cohabit(self):
        self.outcomes("writer-a", success=3)
        self.arena("writer-a", "failure", role="writer")
        self.arena("arch-a", "success")
        payload = self.compile()
        writer = self.entry(payload, "writer-a", "outcome", "writer")
        self.assertEqual((writer["sample_count"], writer["success_count"]), (4, 3))
        self.assertEqual(writer["provenance"]["by_signal"], {
            ARENA_SIGNAL: {"success": 0, "failure": 1, "neutral": 0},
            "writer/official_recipes": {"success": 3, "failure": 0, "neutral": 0},
        })
        self.assertEqual(self.entry(payload, "arch-a", "outcome", "architect_candidate")
                         ["sample_count"], 1)

    def test_arena_outcomes_do_not_change_other_roles_under_any_policy(self):
        self.launches("writer-a", 6)
        self.launches("writer-b", 3)
        profiles = [profile("writer-a", declared=0.2), profile("writer-b", declared=0.8)]
        before = {policy: self.choose(self.compile(), "writer", profiles, policy=policy)
                  for policy in POLICY_NAMES}
        for _ in range(10):
            self.arena("writer-b", "success")
            self.arena("writer-a", "failure")
        after_payload = self.compile()
        for policy in POLICY_NAMES:
            with self.subTest(policy=policy):
                after = self.choose(after_payload, "writer", profiles, policy=policy)
                self.assertEqual(after.ranked, before[policy].ranked)


if __name__ == "__main__":
    unittest.main()
