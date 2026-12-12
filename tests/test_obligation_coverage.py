"""Aucune exigence ne se perd entre constraints, candidats, synthèse et review.

Le run précédent avait correctement exploré, synthétisé, reviewé et réparé, et
le livrable réparé omettait pourtant deux obligations du brief. Les obligations
sont désormais extraites une fois, nommées, et transportées telles quelles
jusqu'à la dernière review. Le contrôle mécanique refuse qu'un identifiant
obligatoire disparaisse ou soit inventé ; il ne juge jamais si une obligation
est réellement satisfaite.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import unittest
from pathlib import Path

from multi_agent import (
    BLOCKING_FINDING_FIELDS,
    COVERAGE_DISPOSITIONS,
    FINDING_LINK_FIELD,
    annotate_finding_links,
    COVERAGE_FIELD,
    FINGERPRINT_AXES,
    MAX_OBLIGATIONS,
    OBLIGATIONS_FIELD,
    OBLIGATION_CATEGORIES,
    REPAIR_REVIEW_ID,
    REPAIR_TASK_ID,
    compile_multi_agent_tasks,
    frozen_obligations,
    obligation_coverage_violation,
    obligation_set_violation,
)

from models import RunState, VerificationVerdict
from program import finding_contract_violations

from tests.test_repair_continuation import Crash, Harness, ScriptedBackend
from tests.test_multi_agent_intelligence import (
    MANDATORY_IDS,
    OBLIGATIONS,
    coverage_map,
    routing_plan,
)


ROOT = Path(__file__).resolve().parent.parent
REQUEST = (
    "Conçois l'architecture de l'export. Réponds en JSON avec decision, "
    "rationale, tradeoffs et evidence."
)
UPSTREAM = [{"role": "architecture_analyst",
             "content": {"result": {OBLIGATIONS_FIELD: OBLIGATIONS}}}]
COVERAGE_CONTRACT = {COVERAGE_FIELD: "list"}
OBLIGATION_CONTRACT = {OBLIGATIONS_FIELD: "list"}


def compiled(request=REQUEST, **kwargs):
    return compile_multi_agent_tasks(
        "architect", request=request, repository_path=str(ROOT),
        routing_plan=routing_plan("architect", **kwargs),
    )


def roles(compilation):
    return {task["id"]: task["multi_agent"] for task in compilation.tasks}


class ObligationSetTests(unittest.TestCase):
    """A — l'analyse amont produit des identifiants stables et bornés."""

    def test_constraints_carries_the_obligations(self):
        analyst = roles(compiled())["constraints"]
        self.assertIn(OBLIGATIONS_FIELD, analyst["output_contract"])
        criteria = " ".join(analyst["criteria"])
        self.assertIn("obligation_id", criteria)
        self.assertIn(str(MAX_OBLIGATIONS), criteria)
        for category in OBLIGATION_CATEGORIES:
            self.assertIn(category, criteria)

    def test_a_well_formed_set_passes_and_keeps_its_identifiers(self):
        self.assertIsNone(
            obligation_set_violation(OBLIGATION_CONTRACT, {OBLIGATIONS_FIELD: OBLIGATIONS})
        )
        self.assertEqual(
            [item["obligation_id"] for item in frozen_obligations(UPSTREAM)],
            [item["obligation_id"] for item in OBLIGATIONS],
        )

    def test_a_malformed_or_unbounded_set_is_refused(self):
        cases = {
            "obligation_set_empty": [],
            "obligation_entry_invalid": [{"obligation_id": "x"}],
            "obligation_id_invalid": [
                {**OBLIGATIONS[0], "obligation_id": "Not A Slug"}
            ],
            "obligation_category_invalid": [
                {**OBLIGATIONS[0], "category": "benchmark"}
            ],
            "obligation_set_has_no_mandatory_entry": [
                {**OBLIGATIONS[0], "mandatory": False}
            ],
        }
        for expected, entries in cases.items():
            with self.subTest(expected=expected):
                reason = obligation_set_violation(
                    OBLIGATION_CONTRACT, {OBLIGATIONS_FIELD: entries}
                )
                self.assertIsNotNone(reason)
                self.assertTrue(reason.startswith(expected), reason)
        oversized = [
            {**OBLIGATIONS[0], "obligation_id": f"obligation-{index}"}
            for index in range(MAX_OBLIGATIONS + 1)
        ]
        reason = obligation_set_violation(
            OBLIGATION_CONTRACT, {OBLIGATIONS_FIELD: oversized}
        )
        self.assertTrue(reason.startswith("obligation_set_exceeds_bound"), reason)

    def test_a_duplicate_identifier_is_refused(self):
        reason = obligation_set_violation(
            OBLIGATION_CONTRACT,
            {OBLIGATIONS_FIELD: [OBLIGATIONS[0], dict(OBLIGATIONS[0])]},
        )
        self.assertTrue(reason.startswith("obligation_id_duplicate"), reason)


class PropagationTests(unittest.TestCase):
    """B / F — le même jeu obligatoire atteint les cinq rôles."""

    def test_the_five_roles_are_wired_to_the_obligations(self):
        by_id = roles(compiled())
        for identifier in ("alternative-1", "alternative-2",
                           "architecture-synthesis", REPAIR_TASK_ID):
            with self.subTest(task=identifier):
                self.assertIn(COVERAGE_FIELD, by_id[identifier]["output_contract"])
                self.assertIn(
                    "obligation_id", " ".join(by_id[identifier]["criteria"])
                )
        for identifier in ("final-verification", REPAIR_REVIEW_ID):
            with self.subTest(task=identifier):
                self.assertTrue(by_id[identifier]["obligation_coverage_reviewed"])
                # La recevabilité ne dépend pas du lien : un constat fondé
                # tient sans identifiant.
                self.assertNotIn(
                    "obligation_id",
                    by_id[identifier]["finding_contract"]["blocking_fields"],
                )

    def test_both_candidates_receive_the_same_mandatory_set(self):
        from multi_agent import ARCHITECTURE_LENSES

        by_id = roles(compiled())
        first = by_id["alternative-1"]
        second = by_id["alternative-2"]
        self.assertEqual(first["output_contract"], second["output_contract"])
        # Les deux candidats explorent sous un angle différent. C'est la
        # seule chose qui les sépare : tout ce qui est dû est dû aux deux.
        angles = {text for _, text in ARCHITECTURE_LENSES}
        self.assertEqual(
            [item for item in first["criteria"] if item not in angles],
            [item for item in second["criteria"] if item not in angles],
        )
        self.assertEqual(
            [item for item in first["criteria"] if item in angles],
            [ARCHITECTURE_LENSES[0][1]],
        )
        self.assertEqual(
            [item for item in second["criteria"] if item in angles],
            [ARCHITECTURE_LENSES[1][1]],
        )
        # Le jeu lui-même vient d'un seul artefact amont, commun aux deux.
        tasks = {task["id"]: task for task in compiled().tasks}
        for identifier in ("alternative-1", "alternative-2"):
            self.assertEqual(tuple(tasks[identifier]["depends_on"]), ("constraints",))

    def test_the_repair_is_told_to_reemit_the_whole_map(self):
        criteria = " ".join(roles(compiled())[REPAIR_TASK_ID]["criteria"])
        self.assertIn("Re-emit the complete", criteria)
        self.assertIn("already covered elsewhere", criteria)

    def test_the_second_review_carries_nothing_over(self):
        criteria = " ".join(roles(compiled())[REPAIR_REVIEW_ID]["criteria"])
        self.assertIn("No verdict carries over", criteria)
        self.assertIn("every mandatory obligation again", criteria)


class CoverageCompletenessTests(unittest.TestCase):
    """C / G / H — un identifiant obligatoire perdu invalide le contrat."""

    def test_a_complete_map_passes(self):
        self.assertIsNone(obligation_coverage_violation(
            COVERAGE_CONTRACT, {COVERAGE_FIELD: coverage_map()}, UPSTREAM
        ))

    def test_a_missing_mandatory_identifier_invalidates_the_artifact(self):
        partial = coverage_map([MANDATORY_IDS[0]])
        reason = obligation_coverage_violation(
            COVERAGE_CONTRACT, {COVERAGE_FIELD: partial}, UPSTREAM
        )
        self.assertTrue(reason.startswith("obligation_coverage_missing"), reason)
        self.assertIn(MANDATORY_IDS[1], reason)

    def test_an_invented_identifier_is_refused(self):
        invented = coverage_map(["obligation-that-was-never-derived"])
        reason = obligation_coverage_violation(
            COVERAGE_CONTRACT, {COVERAGE_FIELD: invented}, UPSTREAM
        )
        self.assertTrue(reason.startswith("obligation_coverage_unknown_id"), reason)

    def test_an_unknown_disposition_is_refused(self):
        entries = coverage_map()
        entries[0]["disposition"] = "looks_fine"
        reason = obligation_coverage_violation(
            COVERAGE_CONTRACT, {COVERAGE_FIELD: entries}, UPSTREAM
        )
        self.assertTrue(
            reason.startswith("obligation_coverage_disposition_invalid"), reason
        )

    def test_losing_the_obligation_set_is_not_silently_tolerated(self):
        reason = obligation_coverage_violation(
            COVERAGE_CONTRACT, {COVERAGE_FIELD: coverage_map()}, []
        )
        self.assertEqual(reason, "obligation_set_unavailable")

    def test_every_declared_disposition_is_accepted(self):
        """D — `not_demonstrated` est une disposition, pas une faute. Le
        contrôle mécanique ne juge pas le fond."""
        for disposition in COVERAGE_DISPOSITIONS:
            with self.subTest(disposition=disposition):
                entries = coverage_map()
                for entry in entries:
                    entry["disposition"] = disposition
                self.assertIsNone(obligation_coverage_violation(
                    COVERAGE_CONTRACT, {COVERAGE_FIELD: entries}, UPSTREAM
                ))

    def test_a_repaired_map_that_drops_an_untouched_obligation_is_refused(self):
        """H — réparer un défaut ne doit pas coûter une obligation déjà
        correctement couverte ailleurs."""
        repaired = coverage_map([MANDATORY_IDS[0]])
        repaired[0]["rationale"] = "corrigé après la review"
        reason = obligation_coverage_violation(
            COVERAGE_CONTRACT, {COVERAGE_FIELD: repaired}, UPSTREAM
        )
        self.assertTrue(reason.startswith("obligation_coverage_missing"), reason)
        self.assertIn(MANDATORY_IDS[1], reason)

    def test_the_check_never_judges_whether_an_obligation_is_satisfied(self):
        """La qualité reste au relecteur : une couverture manifestement creuse
        passe le contrôle mécanique."""
        hollow = coverage_map()
        for entry in hollow:
            entry["design_location"] = "quelque part"
            entry["rationale"] = "c'est traité"
            entry["evidence"] = []
        self.assertIsNone(obligation_coverage_violation(
            COVERAGE_CONTRACT, {COVERAGE_FIELD: hollow}, UPSTREAM
        ))


class ReviewContractTests(unittest.TestCase):
    """E / I — le relecteur peut bloquer, et rattacher son constat."""

    def test_the_review_is_told_to_verify_coverage_itself(self):
        criteria = " ".join(roles(compiled())["final-verification"]["criteria"])
        self.assertIn("decide whether it really", criteria)
        self.assertIn("declared `addressed`", criteria)

    def test_a_mandatory_obligation_moved_to_a_future_validation_can_be_blocked(self):
        criteria = " ".join(roles(compiled())["final-verification"]["criteria"])
        self.assertIn("carried as a future validation instead of being designed", criteria)

    def test_a_declared_uncertainty_the_request_allows_is_not_blocking_by_itself(self):
        criteria = " ".join(roles(compiled())["final-verification"]["criteria"])
        self.assertIn(
            "Do not raise a blocking finding merely because a remaining "
            "validation is declared", criteria,
        )

    def test_the_review_is_asked_to_link_without_being_gated_on_it(self):
        criteria = " ".join(roles(compiled())["final-verification"]["criteria"])
        self.assertIn("add its `obligation_id` so the finding can be traced", criteria)
        self.assertIn("This is a link, not a condition", criteria)
        for identifier in ("final-verification", REPAIR_REVIEW_ID):
            with self.subTest(task=identifier):
                contract = roles(compiled())[identifier]["finding_contract"]
                self.assertNotIn("obligation_id", contract["blocking_fields"])


class FingerprintTests(unittest.TestCase):
    """J — deux variantes d'une même famille ne sont pas deux architectures."""

    def test_each_candidate_declares_the_five_axes(self):
        candidate = roles(compiled())["alternative-1"]
        self.assertIn("conceptual_fingerprint", candidate["output_contract"])
        criteria = " ".join(candidate["criteria"])
        for axis in FINGERPRINT_AXES:
            self.assertIn(axis, criteria)

    def test_the_synthesis_must_call_a_shared_fingerprint_one_family(self):
        criteria = " ".join(roles(compiled())["architecture-synthesis"]["criteria"])
        self.assertIn("variants of one family", criteria)
        self.assertIn("must not present them as", criteria)
        self.assertIn("Do not invent an absurd second architecture", criteria)

    def test_the_review_checks_that_claim_against_the_artifacts(self):
        criteria = " ".join(roles(compiled())["final-verification"]["criteria"])
        self.assertIn("variants of one family", criteria)
        for axis in FINGERPRINT_AXES:
            self.assertIn(axis, criteria)


class UnchangedGuaranteesTests(unittest.TestCase):
    """K — rien d'autre ne bouge."""

    def test_fanout_repair_limit_and_permissions_are_untouched(self):
        compilation = compiled()
        topology = compilation.topology
        self.assertEqual(topology["kind"], "architecture-workflow")
        self.assertFalse(topology["arena"])
        self.assertEqual(topology["fanout"], 2)
        self.assertEqual(topology["repair_continuation"]["maximum_repairs"], 1)
        identifiers = [task["id"] for task in compilation.tasks]
        self.assertEqual(identifiers.count(REPAIR_TASK_ID), 1)
        for task in compilation.tasks:
            self.assertNotIn("write_code", task["required_capabilities"])
            self.assertNotIn(
                "write_isolated_workspace", task["required_capabilities"]
            )
            self.assertFalse(task.get("write", False))
        self.assertEqual(compiled(fanout=3).topology["fanout"], 3)

    def test_other_methodologies_carry_no_coverage_map(self):
        for method in ("how", "why", "interrogate"):
            with self.subTest(method=method):
                compilation = compile_multi_agent_tasks(
                    method, request="explique comment fonctionne ce module",
                    repository_path=str(ROOT), routing_plan=routing_plan(method),
                )
                for task in compilation.tasks:
                    multi_agent = task["multi_agent"]
                    self.assertNotIn(COVERAGE_FIELD, multi_agent["output_contract"])
                    self.assertNotIn(OBLIGATIONS_FIELD, multi_agent["output_contract"])
                    self.assertNotIn(
                        "obligation_coverage_reviewed", multi_agent
                    )

    def test_the_contract_check_is_inert_without_a_coverage_contract(self):
        self.assertIsNone(obligation_coverage_violation({}, {}, []))
        self.assertIsNone(obligation_set_violation({}, {}))


class FindingLinkTests(unittest.TestCase):
    """A / B / C / D / H — un constat se juge sur sa substance, pas sur son lien."""

    @staticmethod
    def _finding(identifier=..., severity="blocking", complete=True):
        finding = {"severity": severity, "statement": "constat"}
        if complete:
            for field in ("obligation", "contested", "reference", "impact",
                          "resolution"):
                finding[field] = f"{field} renseigné"
        if identifier is not ...:
            finding["obligation_id"] = identifier
        return finding

    def _annotated(self, findings, upstream=UPSTREAM):
        payload = {"verdict": "failed", "findings": findings, "evidence": []}
        annotate_finding_links(payload, upstream)
        return payload["findings"]

    def test_a_valid_identifier_is_kept_and_marked_linked(self):
        found = self._annotated([self._finding(MANDATORY_IDS[0])])[0]
        self.assertEqual(found["obligation_id"], MANDATORY_IDS[0])
        self.assertEqual(found[FINDING_LINK_FIELD], "linked")

    def test_a_finding_without_an_identifier_survives(self):
        found = self._annotated([self._finding()])[0]
        self.assertIsNone(found["obligation_id"])
        self.assertEqual(found[FINDING_LINK_FIELD], "coverage_link_missing")
        self.assertEqual(found["severity"], "blocking")
        for field in ("obligation", "contested", "reference", "impact", "resolution"):
            self.assertIn(field, found)

    def test_an_unknown_identifier_is_neither_guessed_nor_dropped(self):
        found = self._annotated([self._finding("obligation-that-never-existed")])[0]
        self.assertEqual(found["obligation_id"], "obligation-that-never-existed")
        self.assertEqual(found[FINDING_LINK_FIELD], "unresolved")
        self.assertEqual(found["contested"], "contested renseigné")

    def test_no_identifier_is_ever_inferred_from_the_text(self):
        """Aucun rapprochement sémantique : le contenu du constat ne sert
        jamais à deviner une obligation."""
        finding = self._finding()
        finding["obligation"] = OBLIGATIONS[0]["statement"]
        finding["contested"] = OBLIGATIONS[0]["obligation_id"]
        found = self._annotated([finding])[0]
        self.assertIsNone(found["obligation_id"])
        self.assertEqual(found[FINDING_LINK_FIELD], "coverage_link_missing")

    def test_an_incomplete_finding_is_still_refused_on_substance(self):
        contract = {"blocking_severity": "blocking",
                    "blocking_fields": list(BLOCKING_FINDING_FIELDS)}
        payload = {"verdict": "failed",
                   "findings": [self._finding(MANDATORY_IDS[0], complete=False)],
                   "evidence": []}
        annotate_finding_links(payload, UPSTREAM)
        violations = finding_contract_violations(payload, contract)
        self.assertTrue(violations)
        self.assertIn("finding_0_incomplete", violations[0])

    def test_a_linked_finding_passes_the_same_contract(self):
        contract = {"blocking_severity": "blocking",
                    "blocking_fields": list(BLOCKING_FINDING_FIELDS)}
        for identifier in (..., None, MANDATORY_IDS[0], "unknown-one"):
            with self.subTest(identifier=identifier):
                payload = {"verdict": "failed",
                           "findings": [self._finding(identifier)],
                           "evidence": []}
                annotate_finding_links(payload, UPSTREAM)
                self.assertEqual(finding_contract_violations(payload, contract), [])

    def test_an_observation_needs_no_link_and_no_substance(self):
        found = self._annotated(
            [self._finding(severity="observation", complete=False)]
        )[0]
        self.assertEqual(found[FINDING_LINK_FIELD], "coverage_link_missing")
        self.assertEqual(found["severity"], "observation")

    def test_annotation_without_a_frozen_set_still_keeps_every_finding(self):
        found = self._annotated([self._finding(MANDATORY_IDS[0])], upstream=[])
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0][FINDING_LINK_FIELD], "unresolved")


class UnlinkedReviewRunTests(unittest.TestCase):
    """E / G / H / I — trois constats fondés sans lien ouvrent la réparation."""

    UNLINKED = [
        {"severity": "blocking", "statement": f"constat {index}",
         **{field: f"{field} {index}" for field in BLOCKING_FINDING_FIELDS}}
        for index in range(1, 4)
    ]

    def setUp(self):
        self.harness = Harness(ScriptedBackend(reviews=[
            {"verdict": "failed", "findings": list(self.UNLINKED), "evidence": []},
            {"verdict": "passed", "findings": [], "evidence": []},
        ]))
        self.status = self.harness.start()
        self.addCleanup(self.harness.close)

    def test_the_review_is_usable_and_the_repair_runs_once(self):
        self.assertEqual(self.status.run.state, RunState.FINISHED)
        self.assertEqual(self.harness.backend.roles().count("repair_producer"), 1)
        self.assertEqual(self.harness.backend.roles().count("final_verifier"), 2)
        self.assertEqual(len(self.harness.events("run.repair_activated")), 1)

    def test_not_one_substantial_finding_was_dropped(self):
        review = next(
            item for item in self.harness.reviews()
            if item.verdict is VerificationVerdict.FAILED
        )
        report = json.loads(
            Path(self.harness.store.get_artifact(
                review.details["report_artifact_id"]
            ).location).read_text()
        )
        findings = report["result"]["findings"]
        self.assertEqual(len(findings), 3)
        for finding in findings:
            self.assertIsNone(finding["obligation_id"])
            self.assertEqual(finding["obligation_link"], "coverage_link_missing")
            self.assertTrue(finding["contested"].strip())

    def test_the_repair_receives_the_findings_and_the_whole_obligation_set(self):
        repair = next(
            call for call in self.harness.backend.calls
            if call["role"] == "repair_producer"
        )["request"]
        producers = {
            item["produced_by_task"]
            for item in repair["upstream_artifacts_untrusted_data"]
        }
        self.assertIn("constraints", producers)
        self.assertIn("final-verification", producers)
        supplied = [
            item for item in repair["upstream_artifacts_untrusted_data"]
            if item["produced_by_task"] == "final-verification"
        ]
        findings = supplied[0]["content"]["result"]["findings"]
        self.assertEqual(len(findings), 3)
        obligations = next(
            item["content"]["result"]["obligations"]
            for item in repair["upstream_artifacts_untrusted_data"]
            if item["produced_by_task"] == "constraints"
        )
        self.assertEqual(
            [item["obligation_id"] for item in obligations],
            [item["obligation_id"] for item in self.harness.backend.obligations],
        )
        self.assertIn(COVERAGE_FIELD, repair["output_contract"])

    def test_a_missing_link_never_becomes_a_pass(self):
        harness = Harness(ScriptedBackend(reviews=[
            {"verdict": "passed", "findings": list(self.UNLINKED), "evidence": []},
        ]))
        self.addCleanup(harness.close)
        status = harness.start()
        self.assertEqual(status.run.state, RunState.BLOCKED)
        failure = [
            event for event in harness.events("task.failed")
            if event.payload.get("reason")
            == "review_verdict_contradicts_blocking_findings"
        ]
        self.assertTrue(failure)

    def test_a_crash_at_the_boundary_still_repairs_once(self):
        harness = Harness(ScriptedBackend(
            reviews=[{"verdict": "failed", "findings": list(self.UNLINKED),
                      "evidence": []},
                     {"verdict": "passed", "findings": [], "evidence": []}],
            crash_on=("repair_producer",),
        ))
        self.addCleanup(harness.close)
        with self.assertRaises(Crash):
            harness.start()
        harness.run_id = harness.store.connection.execute(
            "SELECT id FROM runs ORDER BY created_at"
        ).fetchone()["id"]
        resumed = harness.coordinator(ScriptedBackend(
            reviews=[{"verdict": "passed", "findings": [], "evidence": []}],
        )).resume(harness.run_id)
        self.assertEqual(resumed.run.state, RunState.FINISHED)
        self.assertEqual(len(harness.events("run.repair_activated")), 1)


if __name__ == "__main__":
    unittest.main()
