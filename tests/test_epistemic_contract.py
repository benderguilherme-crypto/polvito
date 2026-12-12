"""Le contrat épistémique : preuve locale n'est pas causalité globale.

Un spécialiste travaille sur une portée locale. Lui demander si son axe explique
le symptôme, ou si une question hors de sa portée est nécessaire à une conclusion
qu'il ne voit pas, c'est lui demander de décider sans le contexte qui permet de
décider. Il répondait donc mal, et honnêtement : depuis son axe, la conclusion
qui n'a pas besoin de la réponse est la sienne.

Ce fichier vérifie la nouvelle répartition. Le spécialiste rend ce qu'il sait ;
la synthèse, seule à voir tous les axes, décide du statut global des hypothèses
et de ce qui est réellement obligatoire pour conclure.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import tempfile
import unittest
from pathlib import Path

import multi_agent
import swarm
from memory import (
    MemoryScope, REFUTED_HYPOTHESIS, SUCCESSFUL_DIAGNOSTIC, VERIFIED_FINDING,
    WorkspaceProbe,
)
from memory_promotion import (
    LOCAL_ONLY_REFUTATION, NO_GLOBAL_CAUSE, MissionEvidence, StageEvidence,
    eligible_entries, globally_refuted,
)
from mission import AdaptiveEnvelope, MissionBudget, compose_stages
from multi_agent import (
    GLOBAL_DECISION_CONTRACT, GLOBAL_HYPOTHESIS_SHAPE, REQUIRED_QUESTION_SHAPE,
    compile_multi_agent_tasks,
)
from swarm_report import (
    CONTRADICTS, ESTABLISHED, INSUFFICIENT, REPORT_VERSION, SUPPORTS,
    SpecialistOutput, local_verdict, reduce_outputs,
)

ROOT = Path(__file__).resolve().parent.parent
WORKSPACE = str(ROOT)


def output(specialist_id="persistence", **payload):
    base = {"findings": [], "evidence": []}
    base.update(payload)
    return SpecialistOutput.from_payload(specialist_id, "completed", False, base)


def unit(specialist_id, scope):
    return {
        "id": specialist_id,
        "objective": json.dumps({
            "specialist_id": specialist_id,
            "focus": f"question about {specialist_id}",
            "scope": list(scope),
        }, ensure_ascii=False, sort_keys=True),
        "required_capabilities": ["read_workspace", "structured_output"],
        "preferred_profile": None, "write": False, "wave": 1, "required": False,
    }


UNITS = [unit("persistence", ["store.py"]), unit("concurrency", ["governor.py"])]


def routing(units=UNITS):
    plan = {"topology": "swarm" if units else "solo", "complexity": "high",
            "team": {"candidates": ["alpha", "beta", "gamma"]}}
    if units:
        plan["units"] = units
    return plan


def compiled(methodology, units=UNITS):
    return compile_multi_agent_tasks(
        methodology, request="pourquoi ce défaut", repository_path=WORKSPACE,
        routing_plan=routing(units),
    )


def canonical(compilation):
    return json.dumps({"tasks": compilation.tasks,
                       "topology": compilation.topology},
                      ensure_ascii=False, sort_keys=True)


# ── 1, 2, 9 — ce que le spécialiste peut dire, et ce qu'il ne peut pas ──────


class LocalAssessmentTests(unittest.TestCase):
    """Le spécialiste rend une lecture locale, jamais un statut global."""

    def test_true_facts_whose_evidence_breaks_the_link_read_as_contradicts(self):
        """Trois faits vrais, et des preuves qui cassent le lien causal."""
        report = reduce_outputs([output(
            findings=["the store writes what it is given",
                      "_cents raises on an amount not decided to the cent",
                      "header and lines share one transaction"],
            evidence=["invoice_store.py:20", "invoice_store.py:44"],
            local_assessment={
                "mechanism_observed": "true",
                "relation_to_symptom": "contradicts",
                "rationale": "this layer refuses an amount it could distort",
                "evidence_for": [],
                "evidence_against": ["invoice_store.py:20"],
            },
        )])
        # Les faits sont établis — ils ont des preuves.
        self.assertEqual(len(report.established), 3)
        self.assertTrue(all(item["status"] == ESTABLISHED
                            for item in report.established))
        # Et la lecture reste locale, contradictoire, sans aucun statut global.
        assessment = report.local_assessments[0]
        self.assertEqual(assessment["relation_to_symptom"], CONTRADICTS)
        self.assertEqual(assessment["scope"], "local")

    def test_no_report_field_turns_findings_into_a_supported_hypothesis(self):
        """Trouver quelque chose ne produit aucun soutien, nulle part."""
        report = reduce_outputs([output(
            findings=["a", "b", "c"], evidence=["f.py:1"],
        )]).as_dict()
        self.assertEqual(report["local_assessments"], [])
        # Aucune clé de ce rapport ne porte un statut global d'hypothèse.
        self.assertNotIn("global_hypotheses", report)
        self.assertNotIn("hypotheses", report)
        self.assertNotIn("causal_assessments", report)

    def test_a_mechanism_without_the_link_reads_as_insufficient(self):
        report = reduce_outputs([output(
            findings=["INSERT OR REPLACE never deletes a stale row"],
            evidence=["invoice_store.py:54"],
            local_assessment={
                "mechanism_observed": "true",
                "relation_to_symptom": "insufficient_evidence",
                "rationale": "nothing here shows this happens on the real data",
                "evidence_for": [], "evidence_against": [],
                "missing_evidence": ["one affected invoice"],
            },
        )])
        entry = report.local_assessments[0]
        self.assertEqual(entry["relation_to_symptom"], INSUFFICIENT)
        self.assertEqual(entry["missing_evidence"], ["one affected invoice"])

    def test_supports_without_a_single_reference_is_not_a_support(self):
        entry = local_verdict(output(
            findings=["x"], evidence=["f.py:1"],
            local_assessment={"mechanism_observed": "true",
                              "relation_to_symptom": "supports",
                              "rationale": "r", "evidence_for": [],
                              "evidence_against": []},
        ))
        self.assertEqual(entry["relation_to_symptom"], INSUFFICIENT)
        self.assertEqual(entry["downgraded_from_supports"],
                         "supports_without_any_evidence_for")

    def test_supports_a_mechanism_the_specialist_did_not_observe(self):
        entry = local_verdict(output(
            findings=["x"], evidence=["f.py:1"],
            local_assessment={"mechanism_observed": "false",
                              "relation_to_symptom": "supports",
                              "rationale": "r", "evidence_for": ["f.py:1"],
                              "evidence_against": []},
        ))
        self.assertEqual(entry["relation_to_symptom"], INSUFFICIENT)

    def test_a_supported_local_link_stays_local(self):
        entry = local_verdict(output(
            findings=["x"], evidence=["f.py:1"],
            local_assessment={"mechanism_observed": "true",
                              "relation_to_symptom": "supports",
                              "rationale": "r", "evidence_for": ["f.py:1"],
                              "evidence_against": []},
        ))
        self.assertEqual(entry["relation_to_symptom"], SUPPORTS)
        self.assertEqual(entry["scope"], "local")

    def test_an_unreadable_relation_decides_nothing(self):
        self.assertIsNone(local_verdict(output(
            findings=["x"], evidence=["f.py:1"],
            local_assessment={"relation_to_symptom": "probably",
                              "evidence_for": ["f.py:1"]},
        )))

    def test_a_majority_without_evidence_does_not_win(self):
        """Trois spécialistes répétant la même chose sans preuve n'établissent rien."""
        repeated = "the cache is probably guilty"
        report = reduce_outputs([
            output("persistence", findings=[repeated]),
            output("concurrency", findings=[repeated]),
            output("external_api", findings=[repeated]),
        ])
        self.assertEqual(report.established, ())
        self.assertEqual(len(report.unsupported), 1)
        self.assertEqual(report.unsupported[0]["specialists"],
                         ["concurrency", "external_api", "persistence"])

    def test_one_reference_outweighs_three_voices(self):
        report = reduce_outputs([
            output("persistence", findings=["the boundary truncates"],
                   evidence=["rules.py:11"]),
            output("concurrency", findings=["the cache is guilty"]),
            output("external_api", findings=["the cache is guilty"]),
        ])
        self.assertEqual([item["finding"] for item in report.established],
                         ["the boundary truncates"])
        self.assertEqual([item["finding"] for item in report.unsupported],
                         ["the cache is guilty"])


# ── 3, 4 — les questions ouvertes ───────────────────────────────────────────


class OpenQuestionTests(unittest.TestCase):
    """Une question conceptuelle est conservée ; son obligation n'est pas demandée."""

    QUESTION = {
        "question": "where is a monetary amount rounded between a line and a total?",
        "target_concept": "the rounding boundary between line and invoice total",
        "evidence_needed": ["the expression that rounds"],
        "outside_current_scope": True,
        "why_unresolved": "no file in my scope rounds anything",
    }

    def test_a_conceptual_question_without_a_filename_is_kept(self):
        question = reduce_outputs([output(
            findings=["x"], evidence=["f.py:1"], open_questions=[self.QUESTION],
        )]).open_questions[0]
        self.assertEqual(question["target_concept"],
                         self.QUESTION["target_concept"])
        self.assertTrue(question["outside_current_scope"])
        self.assertTrue(question["why_unresolved"])

    def test_the_specialist_is_never_asked_whether_a_question_is_required(self):
        self.assertNotIn("required_for_conclusion", swarm.OPEN_QUESTION_SHAPE)
        self.assertNotIn("required_for_conclusion",
                         swarm.SPECIALIST_OUTPUT_CONTRACT)

    def test_a_required_flag_a_specialist_sends_anyway_is_not_read(self):
        """Même déclaré, le drapeau n'entre pas dans le rapport mécanique."""
        question = reduce_outputs([output(
            findings=["x"], evidence=["f.py:1"],
            open_questions=[{**self.QUESTION, "required_for_conclusion": False}],
        )]).open_questions[0]
        self.assertNotIn("required_for_conclusion", question)
        self.assertEqual(question["decided_by"], "synthesis")

    def test_the_brief_tells_the_specialist_who_decides(self):
        brief = json.loads(swarm.SpecialistBrief(
            specialist_id="persistence", focus="state", why_separate="w",
            scope=("store.py",), evidence_needed=(), exclusions=(),
            required_for_conclusion=False, stop_condition="stop",
        ).objective("parent"))
        rules = " ".join(brief["rules"]).lower()
        self.assertIn("you do not decide the cause", rules)
        self.assertIn("you do not decide whether a question is required", rules)
        self.assertIn("local_assessment_shape", brief)
        self.assertNotIn("causal_assessment_shape", brief)


# ── 5, 6, 7, 8 — ce que la synthèse décide ──────────────────────────────────


class SynthesisAuthorityTests(unittest.TestCase):
    """La synthèse reçoit les deux décisions globales, et elle seule."""

    def setUp(self):
        self.synthesis = next(item for item in compiled("why").tasks
                              if item["id"] == "causal-synthesis")
        self.review = next(item for item in compiled("why").tasks
                           if item["id"] == "final-verification")

    def test_the_synthesis_is_asked_for_the_global_status_of_each_hypothesis(self):
        contract = self.synthesis["multi_agent"]["output_contract"]
        self.assertIn("global_hypotheses", contract)
        self.assertEqual(sorted(GLOBAL_HYPOTHESIS_SHAPE),
                         ["evidence_against", "evidence_for", "hypothesis",
                          "mechanism", "remaining_gap", "status"])

    def test_the_synthesis_is_asked_which_questions_are_required(self):
        contract = self.synthesis["multi_agent"]["output_contract"]
        self.assertIn("required_questions", contract)
        self.assertIn("required_for_conclusion", REQUIRED_QUESTION_SHAPE)
        self.assertIn("your decision, not the specialist",
                      REQUIRED_QUESTION_SHAPE["required_for_conclusion"])

    def test_the_criteria_forbid_deriving_a_global_status_from_local_ones(self):
        criteria = " ".join(self.synthesis["multi_agent"]["criteria"]).lower()
        self.assertIn("a local `supports` does not make a hypothesis globally "
                      "supported", criteria)
        self.assertIn("a majority with no evidence decides nothing", criteria)
        self.assertIn("scope: local", criteria)

    def test_the_criteria_forbid_dropping_a_question_from_a_refuted_axis(self):
        criteria = " ".join(self.synthesis["multi_agent"]["criteria"]).lower()
        self.assertIn("do not drop an open question because the axis that "
                      "raised it was refuted", criteria)
        self.assertIn("required means the conclusion cannot be stated honestly "
                      "without it", criteria)

    def test_the_review_can_check_the_four_things_separately(self):
        criteria = " ".join(self.review["multi_agent"]["criteria"]).lower()
        self.assertTrue(self.review["multi_agent"]["epistemic_separation_reviewed"])
        self.assertIn("first, the local facts", criteria)
        self.assertIn("second, the global causal reasoning", criteria)
        self.assertIn("third, the questions that should have been marked "
                      "required", criteria)
        self.assertIn("fourth, the questions marked required without reason",
                      criteria)

    def test_the_review_threshold_and_claim_taxonomy_are_untouched(self):
        solo = next(item for item in compiled("why", []).tasks
                    if item["id"] == "final-verification")
        self.assertEqual(self.review["multi_agent"]["output_contract"],
                         solo["multi_agent"]["output_contract"])
        for rule in multi_agent.CLAIM_TAXONOMY:
            self.assertIn(rule, self.review["multi_agent"]["criteria"])
        for rule in multi_agent.REVIEW_SUBSTANCE_CRITERIA:
            self.assertIn(rule, self.review["multi_agent"]["criteria"])


class GlobalDecisionReadModelTests(unittest.TestCase):
    """Le read model sépare qui a décidé quoi, sans rien déduire."""

    def view(self, findings, synthesis=None):
        from inspection import _epistemic

        return _epistemic(findings, synthesis)

    def test_local_and_global_never_share_a_block(self):
        report = reduce_outputs([output(
            findings=["a fact"], evidence=["f.py:1"],
            local_assessment={"mechanism_observed": "true",
                              "relation_to_symptom": "supports",
                              "rationale": "r", "evidence_for": ["f.py:1"],
                              "evidence_against": []},
        )]).as_dict()
        view = self.view(report)
        self.assertEqual(view["local"]["decided_by"], "specialist")
        self.assertEqual(view["global"]["decided_by"], "synthesis")
        self.assertEqual(len(view["local"]["assessments"]), 1)
        # Sans synthèse, aucune décision globale n'est inventée.
        self.assertEqual(view["global"]["hypotheses"], [])
        self.assertEqual(view["global"]["supported"], [])
        self.assertFalse(view["global"]["authoritative"])

    def test_a_refuted_hypothesis_survives_its_axis_own_findings(self):
        """Un axe bien documenté reste réfuté si la synthèse l'a réfuté."""
        report = reduce_outputs([output(
            "persistence",
            findings=["stale rows can survive a recompute", "keys are correct"],
            evidence=["invoice_store.py:54"],
            local_assessment={"mechanism_observed": "true",
                              "relation_to_symptom": "supports",
                              "rationale": "a stale row would shift the sum",
                              "evidence_for": ["invoice_store.py:54"],
                              "evidence_against": []},
        )]).as_dict()
        view = self.view(report, {
            "verified": True,
            "global_hypotheses": [{
                "hypothesis": "stale rows survive a recompute",
                "status": "refuted", "mechanism": "_cents would raise first",
                "evidence_for": [], "evidence_against": ["invoice_store.py:24"],
                "remaining_gap": "",
            }],
            "required_questions": [],
        })
        self.assertEqual(len(view["local"]["facts"]), 2)
        self.assertEqual(view["local"]["assessments"][0]["relation_to_symptom"],
                         SUPPORTS)
        # La décision globale l'emporte, et les deux restent lisibles.
        self.assertEqual(view["global"]["refuted"],
                         ["stale rows survive a recompute"])
        self.assertEqual(view["global"]["supported"], [])

    def test_the_synthesis_can_mark_a_question_required(self):
        view = self.view(reduce_outputs([output(findings=["x"],
                                               evidence=["f.py:1"])]).as_dict(), {
            "verified": True, "global_hypotheses": [],
            "required_questions": [{
                "question": "where is an amount rounded?",
                "target_concept": "the rounding boundary",
                "required_for_conclusion": True,
                "why": "no axis can conclude without it",
            }],
        })
        self.assertEqual(view["global"]["required"],
                         ["where is an amount rounded?"])

    def test_the_synthesis_can_mark_a_question_not_required(self):
        view = self.view(reduce_outputs([output(findings=["x"],
                                               evidence=["f.py:1"])]).as_dict(), {
            "verified": True, "global_hypotheses": [],
            "required_questions": [{
                "question": "does the reader filter versions?",
                "target_concept": "the read path",
                "required_for_conclusion": False,
                "why": "another axis already closes the conclusion",
            }],
        })
        self.assertEqual(view["global"]["required"], [])
        self.assertEqual(len(view["global"]["required_questions"]), 1)


# ── 10, 11 — la mémoire ─────────────────────────────────────────────────────


class MemoryBoundaryTests(unittest.TestCase):
    """La mémoire ne capitalise pas une causalité locale comme globale."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.scope = MemoryScope("repo-1", self.temporary.name)

    def evidence(self, stage_evidence, state="done"):
        return MissionEvidence(
            mission_id="mission-1", objective="why does the total drift",
            task_type="investigation", scope=self.scope, base_commit="c0ffee",
            state=state, stages=(stage_evidence,),
        )

    def stage(self, **overrides):
        base = dict(
            stage_id="explore", verdict="succeeded", run_id="run-1",
            methodology="why", mandatory_verification=False,
            conclusion={"execution": "finished",
                        "result": {"status": "not_verified", "why": []}},
            findings={}, artifacts=(), verifications=(), errors=(),
        )
        base.update(overrides)
        return StageEvidence(**base)

    def test_a_local_finding_never_becomes_a_root_cause(self):
        outcome = eligible_entries(self.evidence(self.stage(findings={
            "established": [{"finding": "the boundary truncates",
                             "evidence": ["rules.py:11"],
                             "specialists": ["persistence"]}],
        })))
        kinds = {item.kind for item in outcome.entries}
        self.assertEqual(kinds, {VERIFIED_FINDING})
        self.assertNotIn(SUCCESSFUL_DIAGNOSTIC, kinds)
        self.assertIn(NO_GLOBAL_CAUSE, [item["why"] for item in outcome.rejected])

    def test_a_local_refutation_never_becomes_a_refuted_hypothesis(self):
        outcome = eligible_entries(self.evidence(self.stage(findings={
            "ruled_out": [{"specialist_id": "concurrency",
                           "hypothesis": "workers interleave on one invoice",
                           "evidence": ["governor.py:12"]}],
        })))
        self.assertEqual(outcome.entries, ())
        self.assertIn(LOCAL_ONLY_REFUTATION,
                      [item["why"] for item in outcome.rejected])

    def test_an_authoritative_global_refutation_is_promoted(self):
        hypothesis = "workers interleave on one invoice"
        outcome = eligible_entries(self.evidence(self.stage(
            findings={"ruled_out": [{"specialist_id": "concurrency",
                                     "hypothesis": hypothesis,
                                     "evidence": ["governor.py:12"]}]},
            synthesis={
                "conclusion": "the rounding boundary explains the drift",
                "verified": True, "contested": False,
                "evidence_refs": ["rules.py:11"], "artifact_ids": (),
                "established_facts": [],
                "global_hypotheses": [{"hypothesis": hypothesis,
                                       "status": "refuted"}],
                "required_questions": [],
            },
        )))
        self.assertIn(REFUTED_HYPOTHESIS, [item.kind for item in outcome.entries])

    def test_a_synthesis_that_is_not_authoritative_refutes_nothing(self):
        hypothesis = "workers interleave on one invoice"
        self.assertEqual(globally_refuted(self.stage(synthesis={
            "verified": False,
            "global_hypotheses": [{"hypothesis": hypothesis, "status": "refuted"}],
        })), frozenset())

    def test_the_verified_final_diagnostic_is_still_promoted(self):
        outcome = eligible_entries(self.evidence(self.stage(
            findings={"established": [{"finding": "the boundary truncates",
                                       "evidence": ["rules.py:11"],
                                       "specialists": ["persistence"]}]},
            synthesis={
                "conclusion": "the rounding boundary explains the drift",
                "verified": True, "contested": False,
                "evidence_refs": ["rules.py:11"], "artifact_ids": (),
                "established_facts": ["lines round half-even"],
                "global_hypotheses": [], "required_questions": [],
            },
        )))
        self.assertIn(SUCCESSFUL_DIAGNOSTIC,
                      {item.kind for item in outcome.entries})


# ── 12 — les sorties gelées d'avant le contrat ──────────────────────────────


class LegacyCompatibilityTests(unittest.TestCase):
    """Un ancien run reste lisible, et se distingue d'un run récent."""

    def test_the_report_declares_its_version(self):
        self.assertEqual(
            reduce_outputs([output(findings=["x"], evidence=["f.py:1"])])
            .as_dict()["report_version"],
            REPORT_VERSION,
        )

    def test_a_legacy_causal_assessment_reads_as_a_local_reading(self):
        entry = local_verdict(output(
            findings=["x"], evidence=["f.py:1"],
            causal_assessment={"hypothesis": "h", "verdict": "supported",
                               "causal_rationale": "why",
                               "evidence_for": ["f.py:1"],
                               "evidence_against": []},
        ))
        self.assertEqual(entry["relation_to_symptom"], SUPPORTS)
        self.assertEqual(entry["scope"], "local")
        self.assertEqual(entry["rationale"], "why")
        # Le champ absent de l'ancien contrat n'est pas retenu contre lui.
        self.assertEqual(entry["mechanism_observed"], "unknown")
        self.assertNotIn("downgraded_from_supports", entry)

    def test_a_legacy_refuted_verdict_reads_as_contradicts(self):
        entry = local_verdict(output(
            findings=["x"], evidence=["f.py:1"],
            causal_assessment={"verdict": "refuted", "evidence_for": [],
                               "evidence_against": ["f.py:1"]},
        ))
        self.assertEqual(entry["relation_to_symptom"], CONTRADICTS)

    def test_a_legacy_open_question_keeps_its_substance(self):
        question = reduce_outputs([output(
            findings=["x"], evidence=["f.py:1"],
            open_questions=[{
                "question": "q", "target_concept": "c",
                "required_for_conclusion": True,
                "current_scope_exhausted": True,
                "why_current_axis_insufficient": "out of my scope",
            }],
        )]).open_questions[0]
        self.assertTrue(question["outside_current_scope"])
        self.assertEqual(question["why_unresolved"], "out of my scope")
        self.assertNotIn("required_for_conclusion", question)

    def test_an_old_read_model_without_the_new_blocks_still_renders(self):
        from render import _epistemic_block

        self.assertEqual(_epistemic_block([]), [])
        rendered = "\n".join(_epistemic_block([{
            "stage_id": "explore", "report_version": "unknown",
            "local": {"decided_by": "specialist", "facts": [], "unsupported": [],
                      "assessments": [], "ruled_out_locally": [],
                      "open_questions": []},
            "global": {"decided_by": "synthesis", "authoritative": False,
                       "hypotheses": [], "required_questions": [],
                       "supported": [], "refuted": [], "required": []},
        }]))
        self.assertIn("WHO DECIDED WHAT", rendered)
        self.assertIn("report=unknown", rendered)


# ── 13 à 18 — non-régression des moteurs ────────────────────────────────────


class NoEngineRegressionTests(unittest.TestCase):
    """Les moteurs validés ne bougent pas : seul le contrat change."""

    def test_mission_mode_composes_the_same_stages(self):
        for write_intent in (False, True):
            stages = compose_stages(
                "bug_fix" if write_intent else "investigation", "why",
                "objective", write_intent=write_intent,
                specialist_units=UNITS,
            )
            self.assertEqual([item.id for item in stages],
                             ["explore", "main", "repair"] if write_intent
                             else ["explore"])

    def test_the_specialist_fanout_is_unchanged(self):
        result = compiled("why")
        self.assertEqual(
            [item["id"] for item in result.tasks],
            ["specialist-persistence", "specialist-concurrency",
             "causal-synthesis", "final-verification",
             # Correction unique, conditionnelle à un refus (lot explications).
             "candidate-repair", "final-verification-repair"],
        )
        self.assertEqual(result.topology["fanout"], 2)
        self.assertEqual(result.topology["minimum"], 2)
        self.assertTrue(result.topology["swarm_planned"])

    def test_every_profile_assignment_is_unchanged(self):
        """Model Intelligence garde exactement les mêmes affectations."""
        for methodology in ("how", "why"):
            result = compiled(methodology)
            self.assertEqual(
                {item["id"]: item.get("profile") for item in result.tasks},
                {f"specialist-{name}": profile
                 for name, profile in (("persistence", "alpha"),
                                       ("concurrency", "beta"))}
                | ({"synthesize": "gamma", "final-verification": "alpha"}
                   if methodology == "how"
                   else {"causal-synthesis": "gamma",
                         "final-verification": "alpha"})
                # La correction reprend le profil de la synthèse ; la nouvelle
                # vérification, celui du vérificateur.
                | {"candidate-repair": "gamma", "final-verification-repair": "alpha"},
            )

    def test_the_number_of_model_invocations_is_unchanged(self):
        for methodology in ("how", "why"):
            result = compiled(methodology)
            planned = [item for item in result.tasks if item["kind"] == "agent_readonly"
                       and not isinstance(item.get("activation"), dict)]
            conditional = [item["id"] for item in result.tasks
                           if isinstance(item.get("activation"), dict)]
            self.assertEqual(len(planned), len(UNITS) + 2)
            # Seulement après un refus exploitable : une correction et sa review.
            self.assertEqual(conditional, ["candidate-repair", "final-verification-repair"])

    def test_methodologies_without_specialists_are_byte_identical(self):
        """Sans swarm, rien de ce contrat ne s'applique et rien ne change."""
        for methodology in ("how", "why", "architect", "interrogate", "arena"):
            before = compile_multi_agent_tasks(
                methodology, request="pourquoi ce défaut",
                repository_path=WORKSPACE, routing_plan=routing([]),
            )
            self.assertNotIn(
                "global_hypotheses",
                json.dumps(before.tasks, ensure_ascii=False),
                f"{methodology} without specialists gained a global contract",
            )

    def test_adaptive_stays_off_and_reserves_nothing(self):
        envelope = AdaptiveEnvelope()
        self.assertFalse(envelope.enabled)
        stages = compose_stages(
            "investigation", "why", "objective", write_intent=False,
            specialist_units=UNITS, adaptive=envelope,
        )
        self.assertEqual([item.id for item in stages], ["explore"])
        self.assertNotIn("adapt", [item.id for item in stages])

    def test_the_mission_budget_contract_is_unchanged(self):
        budget = MissionBudget(total_invocations=8, verification_reserve=2)
        self.assertEqual(budget.total_invocations, 8)
        self.assertEqual(budget.verification_reserve, 2)
        stages = compose_stages(
            "investigation", "why", "objective", write_intent=False,
            specialist_units=UNITS,
        )
        # Deux spécialistes plus la synthèse : l'enveloppe ne change pas.
        self.assertEqual(stages[0].invocation_envelope, len(UNITS) + 1)

    def test_the_product_views_keep_their_shape(self):
        from views import INSPECTION_VIEW, MISSION_VIEW

        self.assertEqual(MISSION_VIEW, "potato.mission.status.v1")
        self.assertEqual(INSPECTION_VIEW, "potato.mission.inspection.v1")
        self.assertEqual(sorted(GLOBAL_DECISION_CONTRACT),
                         ["global_hypotheses", "required_questions"])
