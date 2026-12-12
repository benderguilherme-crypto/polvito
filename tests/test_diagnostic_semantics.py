"""`successful_diagnostic` dit qu'on a trouvé, pas qu'on a conclu.

Une conclusion autoritative qui dit honnêtement « la cause n'est pas établie »
remplissait toutes les conditions de forme — vérifiée par une review
indépendante, non contestée, appuyée sur des preuves — et devenait un
`successful_diagnostic`. Le mot portait alors sur le fait d'avoir conclu, pas sur
le fait d'avoir trouvé quelque chose.

Le signal qui manquait existait déjà : `global_hypotheses`, que la synthèse
produit depuis le contrat épistémique. Une hypothèse `supported` appuyée par des
preuves est une cause établie ; aucune ne l'est sans cela. Rien n'est cherché
dans la prose d'une conclusion.

Ce qui a été appris en route reste appris : faits vérifiés, hypothèses réfutées
globalement et patterns de vérification sont promus indépendamment.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import tempfile
import unittest
from pathlib import Path

from memory import (
    KNOWN_REGRESSION, MemoryScope, REFUTED_HYPOTHESIS, SUCCESSFUL_DIAGNOSTIC,
    VERIFICATION_PATTERN, VERIFIED_FINDING,
)
from memory_promotion import (
    CAUSE_ESTABLISHED, CAUSE_NOT_ESTABLISHED, CAUSE_UNKNOWN, CAUSE_UNRESOLVED,
    COMPETING_PLAUSIBLE_CAUSES, COMPETING_SUPPORTED_CAUSES,
    CONCLUSION_CONTESTED, CONCLUSION_NOT_VERIFIED, LOCAL_ONLY_REFUTATION,
    STALE_LINEAGE, MissionEvidence, StageEvidence, causal_status,
    eligible_entries,
)
from memory_store import MemoryStore

CAUSE = "the claim is not atomic, so two workers win the same job"
FACT = "mark_claimed writes without comparing the current state"
EVIDENCE = ["job_worker.py:48"]


def hypothesis(statement, status, *, evidence_for=(), evidence_against=()):
    return {"hypothesis": statement, "status": status,
            "mechanism": "how it would produce the symptom",
            "evidence_for": list(evidence_for),
            "evidence_against": list(evidence_against), "remaining_gap": ""}


def synthesis(conclusion=CAUSE, *, hypotheses=None, verified=True,
              contested=False, refs=EVIDENCE, facts=(), legacy=False):
    """Conclusion de synthèse, telle que `_stage_synthesis` la rend."""
    payload = {
        "conclusion": conclusion, "verified": verified, "contested": contested,
        "evidence_refs": list(refs), "artifact_ids": (),
        "established_facts": list(facts), "required_questions": [],
    }
    if not legacy:
        payload["global_hypotheses"] = list(
            hypotheses if hypotheses is not None
            else [hypothesis(CAUSE, "supported", evidence_for=EVIDENCE)]
        )
    return payload


def stage(**overrides):
    base = dict(
        stage_id="explore", verdict="succeeded", run_id="run-1",
        methodology="why", mandatory_verification=False,
        conclusion={"execution": "finished",
                    "result": {"status": "verified", "why": []}},
        findings={}, artifacts=(), verifications=(), errors=(), synthesis={},
    )
    base.update(overrides)
    return StageEvidence(**base)


class Fixture(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.scope = MemoryScope("repo-1", str(self.root))

    def evidence(self, *stages, state="done"):
        return MissionEvidence(
            mission_id="mission-1", objective="why is a job executed twice",
            task_type="investigation", scope=self.scope, base_commit="c0ffee",
            state=state, stages=tuple(stages),
            known_paths=("job_worker.py", "job_store.py"),
        )

    def kinds(self, outcome):
        return {item.kind for item in outcome.entries}

    def reasons(self, outcome):
        return [item["why"] for item in outcome.rejected]


# ── A à G : quand un diagnostic est réellement un diagnostic ────────────────


class DiagnosticIsPromotedOnlyWhenEstablished(Fixture):

    def test_a_an_established_cause_with_evidence_and_review_is_promoted(self):
        outcome = eligible_entries(self.evidence(stage(synthesis=synthesis())))
        self.assertIn(SUCCESSFUL_DIAGNOSTIC, self.kinds(outcome))
        diagnostic = next(item for item in outcome.entries
                          if item.kind == SUCCESSFUL_DIAGNOSTIC)
        self.assertEqual(diagnostic.statement, CAUSE)
        self.assertEqual(diagnostic.tags["causal_status"], CAUSE_ESTABLISHED)

    def test_b_an_unresolved_cause_is_never_a_successful_diagnostic(self):
        outcome = eligible_entries(self.evidence(stage(synthesis=synthesis(
            conclusion="the cause is not established",
            hypotheses=[hypothesis("the store duplicates rows", "refuted",
                                   evidence_against=["job_store.py:20"])],
        ))))
        self.assertNotIn(SUCCESSFUL_DIAGNOSTIC, self.kinds(outcome))
        self.assertIn(CAUSE_NOT_ESTABLISHED, self.reasons(outcome))

    def test_c_a_support_without_evidence_establishes_nothing(self):
        outcome = eligible_entries(self.evidence(stage(synthesis=synthesis(
            hypotheses=[hypothesis(CAUSE, "supported", evidence_for=[])],
        ))))
        self.assertNotIn(SUCCESSFUL_DIAGNOSTIC, self.kinds(outcome))
        self.assertIn(CAUSE_NOT_ESTABLISHED, self.reasons(outcome))

    def test_d_two_causes_still_plausible_promote_no_diagnostic(self):
        outcome = eligible_entries(self.evidence(stage(synthesis=synthesis(
            hypotheses=[hypothesis("the claim races", "unresolved"),
                        hypothesis("the store duplicates", "unresolved")],
        ))))
        self.assertNotIn(SUCCESSFUL_DIAGNOSTIC, self.kinds(outcome))
        self.assertIn(COMPETING_PLAUSIBLE_CAUSES, self.reasons(outcome))

    def test_d_two_supported_causes_are_not_one_diagnosis(self):
        """Deux mécanismes déclarés chacun la cause, sans réconciliation."""
        outcome = eligible_entries(self.evidence(stage(synthesis=synthesis(
            hypotheses=[hypothesis("the claim races", "supported",
                                   evidence_for=["job_worker.py:48"]),
                        hypothesis("the store duplicates", "supported",
                                   evidence_for=["job_store.py:20"])],
        ))))
        self.assertNotIn(SUCCESSFUL_DIAGNOSTIC, self.kinds(outcome))
        self.assertIn(COMPETING_SUPPORTED_CAUSES, self.reasons(outcome))

    def test_e_a_blocking_contradiction_stops_the_diagnostic(self):
        outcome = eligible_entries(self.evidence(stage(
            synthesis=synthesis(contested=True),
        )))
        self.assertNotIn(SUCCESSFUL_DIAGNOSTIC, self.kinds(outcome))
        self.assertIn(CONCLUSION_CONTESTED, self.reasons(outcome))

    def test_f_an_established_cause_whose_review_failed_is_not_promoted(self):
        outcome = eligible_entries(self.evidence(stage(
            synthesis=synthesis(verified=False),
        )))
        self.assertNotIn(SUCCESSFUL_DIAGNOSTIC, self.kinds(outcome))
        self.assertIn(CONCLUSION_NOT_VERIFIED, self.reasons(outcome))

    def test_g_an_established_cause_on_a_stale_artifact_is_not_promoted(self):
        outcome = eligible_entries(self.evidence(stage(
            artifacts=({"id": "a", "stale": True, "authoritative": True},),
            synthesis=synthesis(),
        )))
        self.assertEqual(outcome.entries, ())
        self.assertIn(STALE_LINEAGE, self.reasons(outcome))

    def test_g_a_conclusion_whose_evidence_is_not_fresh_is_not_verified(self):
        """La fraîcheur entre dans `verified`, calculé avant la promotion."""
        outcome = eligible_entries(self.evidence(stage(
            synthesis=synthesis(verified=False),
        )))
        self.assertNotIn(SUCCESSFUL_DIAGNOSTIC, self.kinds(outcome))

    def test_a_conclusion_without_evidence_refs_is_not_promoted(self):
        outcome = eligible_entries(self.evidence(stage(
            synthesis=synthesis(refs=[]),
        )))
        self.assertNotIn(SUCCESSFUL_DIAGNOSTIC, self.kinds(outcome))


# ── H, I : les apprentissages partiels ne se perdent pas ───────────────────


class PartialLearningsSurvive(Fixture):

    def test_h_a_globally_refuted_hypothesis_is_still_promoted(self):
        refuted = "the store duplicates rows on its own"
        outcome = eligible_entries(self.evidence(stage(
            findings={"ruled_out": [{"specialist_id": "persistence",
                                     "hypothesis": refuted,
                                     "evidence": ["job_store.py:20"]}]},
            synthesis=synthesis(
                conclusion="the cause is not established",
                hypotheses=[hypothesis(refuted, "refuted",
                                       evidence_against=["job_store.py:20"])],
            ),
        )))
        self.assertIn(REFUTED_HYPOTHESIS, self.kinds(outcome))
        self.assertNotIn(SUCCESSFUL_DIAGNOSTIC, self.kinds(outcome))

    def test_i_a_verified_local_finding_is_still_promoted(self):
        outcome = eligible_entries(self.evidence(stage(
            findings={"established": [{"finding": FACT, "evidence": EVIDENCE,
                                       "specialists": ["concurrency"]}]},
            synthesis=synthesis(
                conclusion="the cause is not established",
                hypotheses=[hypothesis("x", "unresolved")],
            ),
        )))
        self.assertIn(VERIFIED_FINDING, self.kinds(outcome))
        self.assertNotIn(SUCCESSFUL_DIAGNOSTIC, self.kinds(outcome))

    def test_the_facts_an_unresolved_conclusion_establishes_are_kept(self):
        """Ne pas trouver la cause n'efface pas ce qu'on a vérifié en route."""
        outcome = eligible_entries(self.evidence(stage(synthesis=synthesis(
            conclusion="the cause is not established",
            hypotheses=[hypothesis("x", "unresolved")], facts=[FACT],
        ))))
        self.assertNotIn(SUCCESSFUL_DIAGNOSTIC, self.kinds(outcome))
        self.assertIn(FACT, [item.statement for item in outcome.entries])

    def test_a_verification_pattern_is_still_promoted(self):
        outcome = eligible_entries(self.evidence(stage(
            verifications=({"kind": "command", "verdict": "passed",
                            "applicable": True, "check": "pytest",
                            "required": True, "id": "v1"},),
            synthesis=synthesis(conclusion="the cause is not established",
                                hypotheses=[hypothesis("x", "unresolved")]),
        )))
        self.assertIn(VERIFICATION_PATTERN, self.kinds(outcome))
        self.assertNotIn(SUCCESSFUL_DIAGNOSTIC, self.kinds(outcome))

    def test_a_known_regression_is_still_promoted(self):
        outcome = eligible_entries(self.evidence(stage(
            verifications=({"kind": "command", "verdict": "passed",
                            "applicable": True, "check": "reproduce",
                            "required": True, "id": "v1"},),
            synthesis=synthesis(conclusion="the cause is not established",
                                hypotheses=[hypothesis("x", "unresolved")]),
        )))
        self.assertIn(KNOWN_REGRESSION, self.kinds(outcome))

    def test_a_local_refutation_alone_is_still_refused(self):
        """Le contrat épistémique n'est pas touché par ce lot."""
        outcome = eligible_entries(self.evidence(stage(findings={
            "ruled_out": [{"specialist_id": "persistence", "hypothesis": "x",
                           "evidence": ["job_store.py:20"]}],
        })))
        self.assertIn(LOCAL_ONLY_REFUTATION, self.reasons(outcome))


# ── J, K : les deux replays ─────────────────────────────────────────────────


class ReplayTests(Fixture):

    def test_j_the_observed_case_promotes_no_successful_diagnostic(self):
        """Le cas exact qui a révélé le défaut, dans sa forme d'origine."""
        refuted = ["the database drops the inserted row",
                   "two workers interleave on the same batch",
                   "the remote service returns fewer rows"]
        outcome = eligible_entries(self.evidence(stage(
            findings={"ruled_out": [
                {"specialist_id": name, "hypothesis": item,
                 "evidence": ["orders_store.py:5"]}
                for name, item in zip(("persistence", "concurrency",
                                       "external_api"), refuted)
            ]},
            synthesis=synthesis(
                conclusion="the cause is not established",
                hypotheses=[hypothesis(item, "refuted",
                                       evidence_against=["orders_store.py:5"])
                            for item in refuted],
            ),
        )))
        self.assertNotIn(SUCCESSFUL_DIAGNOSTIC, self.kinds(outcome))
        self.assertIn(CAUSE_NOT_ESTABLISHED, self.reasons(outcome))
        # Les trois réfutations globales, elles, sont bien gardées.
        self.assertEqual(
            sorted(item.statement for item in outcome.entries
                   if item.kind == REFUTED_HYPOTHESIS),
            sorted(refuted),
        )

    def test_k_a_legitimate_historical_diagnostic_is_unchanged(self):
        """Une synthèse d'avant ce signal garde exactement son comportement."""
        outcome = eligible_entries(self.evidence(stage(
            synthesis=synthesis(legacy=True, facts=[FACT]),
        )))
        self.assertIn(SUCCESSFUL_DIAGNOSTIC, self.kinds(outcome))
        diagnostic = next(item for item in outcome.entries
                          if item.kind == SUCCESSFUL_DIAGNOSTIC)
        self.assertEqual(diagnostic.tags["causal_status"], CAUSE_UNKNOWN)

    def test_a_missing_signal_is_not_read_as_an_answer(self):
        self.assertEqual(causal_status({}), (CAUSE_UNKNOWN, None))
        self.assertEqual(causal_status({"global_hypotheses": []}),
                         (CAUSE_UNKNOWN, None))
        self.assertEqual(causal_status({"global_hypotheses": "nonsense"}),
                         (CAUSE_UNKNOWN, None))

    def test_the_status_is_never_read_from_the_conclusion_prose(self):
        """La prose ne décide rien : seul le statut structuré compte."""
        established = synthesis(
            conclusion="the cause is not established, we found nothing at all",
            hypotheses=[hypothesis(CAUSE, "supported", evidence_for=EVIDENCE)],
        )
        self.assertEqual(causal_status(established)[0], CAUSE_ESTABLISHED)
        unresolved = synthesis(
            conclusion="the root cause is fully proven beyond any doubt",
            hypotheses=[hypothesis("x", "unresolved")],
        )
        self.assertEqual(causal_status(unresolved)[0], CAUSE_UNRESOLVED)


# ── L, M, N : promotion, vues produit, adaptive ─────────────────────────────


class StorageAndViewTests(Fixture):

    def test_l_promotion_stays_idempotent(self):
        outcome = eligible_entries(self.evidence(stage(synthesis=synthesis())))
        with MemoryStore(self.root / "memory.db") as store:
            first = store.promote(outcome.entries)
            self.assertEqual(len(first), len(outcome.entries))
            stored = store.promoted_for("mission-1")
            # Rejouer la même promotion n'ajoute rien et ne duplique rien :
            # c'est ce qu'une reprise après crash refait sans dommage.
            self.assertEqual(store.promote(outcome.entries), [])
            self.assertEqual([item.memory_id for item in store.promoted_for("mission-1")],
                             [item.memory_id for item in stored])
            self.assertEqual(store.provider_calls, 0)

    def test_l_a_withheld_diagnostic_stores_nothing_extra(self):
        outcome = eligible_entries(self.evidence(stage(synthesis=synthesis(
            conclusion="the cause is not established",
            hypotheses=[hypothesis("x", "unresolved")], facts=[FACT],
        ))))
        with MemoryStore(self.root / "memory.db") as store:
            store.promote(outcome.entries)
            stored = store.promoted_for("mission-1")
            self.assertNotIn(SUCCESSFUL_DIAGNOSTIC,
                             {item.kind for item in stored})
            self.assertIn(VERIFIED_FINDING, {item.kind for item in stored})

    def test_m_the_product_view_names_the_causal_status(self):
        from inspection import _epistemic
        from render import _epistemic_block

        view = _epistemic({}, synthesis(
            conclusion="the cause is not established",
            hypotheses=[hypothesis("x", "unresolved")],
        ))
        self.assertEqual(view["global"]["causal_status"], CAUSE_UNRESOLVED)
        self.assertEqual(view["global"]["causal_status_why"],
                         CAUSE_NOT_ESTABLISHED)
        rendered = "\n".join(_epistemic_block([{"stage_id": "explore",
                                                "report_version": "v2", **view}]))
        self.assertIn("cause=unresolved", rendered)
        self.assertIn("no diagnostic:", rendered)

    def test_m_an_established_cause_shows_no_refusal(self):
        from inspection import _epistemic
        from render import _epistemic_block

        view = _epistemic({}, synthesis())
        self.assertEqual(view["global"]["causal_status"], CAUSE_ESTABLISHED)
        self.assertIsNone(view["global"]["causal_status_why"])
        rendered = "\n".join(_epistemic_block([{"stage_id": "explore",
                                                "report_version": "v2", **view}]))
        self.assertIn("cause=established", rendered)
        self.assertNotIn("no diagnostic:", rendered)

    def test_m_memory_views_read_a_promoted_diagnostic(self):
        from memory import evaluate_validity
        from views import build_memory_entry_view

        outcome = eligible_entries(self.evidence(stage(synthesis=synthesis())))
        diagnostic = next(item for item in outcome.entries
                          if item.kind == SUCCESSFUL_DIAGNOSTIC)
        view = build_memory_entry_view(diagnostic, "active")
        self.assertEqual(view["kind"], SUCCESSFUL_DIAGNOSTIC)
        self.assertEqual(view["statement"], CAUSE)
        self.assertTrue(view["authoritative"])

    def test_n_adaptive_stays_off(self):
        from mission import AdaptiveEnvelope, compose_stages

        self.assertFalse(AdaptiveEnvelope().enabled)
        stages = compose_stages("investigation", "why", "o", write_intent=False)
        self.assertNotIn("adapt", [item.id for item in stages])

    def test_no_promotion_decision_can_call_a_provider(self):
        outcome = eligible_entries(self.evidence(stage(synthesis=synthesis())))
        self.assertEqual(outcome.provider_calls, 0)
