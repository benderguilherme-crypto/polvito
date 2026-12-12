"""Producteur, relecteur et réparateur jugent sous la même règle.

Une affirmation ne tient pas d'une seule façon. Un fait du projet demande une
source ; une propriété technique externe déterminante demande une source
technique, une expérience ou une hypothèse qualifiée ; une déduction se juge
sur ses prémisses et son raisonnement ; une recommandation sur la satisfaction
des exigences, sa justification et ses compromis.

Ces tests prouvent le contrat transmis et son enchaînement. Ils ne prouvent
aucun jugement sémantique : seul un relecteur réel peut en répondre.
"""

from __future__ import annotations

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import hashlib
import tempfile
import unittest
from pathlib import Path

from multi_agent import (
    CLAIM_TAXONOMY,
    REPAIR_PRODUCER_CRITERIA,
    REPAIR_REVIEW_ID,
    REPAIR_TASK_ID,
    REVIEW_SUBSTANCE_CRITERIA,
    compile_multi_agent_tasks,
)
from workspace import authorized_source_inventory

from tests.test_multi_agent_intelligence import routing_plan


ROOT = Path(__file__).resolve().parent.parent

REQUEST = (
    "Conçois l'architecture du stockage et choisis entre trois options. "
    "Réponds en JSON avec decision, rationale, tradeoffs et evidence."
)

PRODUCING_ROLES = {
    "architecture_analyst",
    "architecture_synthesizer",
    "repair_producer",
}


def _roles():
    compiled = compile_multi_agent_tasks(
        "architect", request=REQUEST, repository_path=str(ROOT),
        routing_plan=routing_plan("architect"),
    )
    return {task["multi_agent"]["role"]: task for task in compiled.tasks}


class SharedContractTests(unittest.TestCase):
    """La même distinction atteint les trois rôles, pas seulement la review."""

    def test_every_producing_role_receives_the_taxonomy(self):
        roles = _roles()
        for role in PRODUCING_ROLES:
            with self.subTest(role=role):
                criteria = roles[role]["multi_agent"]["criteria"]
                for rule in CLAIM_TAXONOMY:
                    self.assertIn(rule, criteria)

    def test_the_reviewer_receives_the_same_taxonomy(self):
        criteria = _roles()["final_verifier"]["multi_agent"]["criteria"]
        for rule in CLAIM_TAXONOMY:
            self.assertIn(rule, criteria)
        for rule in CLAIM_TAXONOMY:
            self.assertIn(rule, REVIEW_SUBSTANCE_CRITERIA)

    def test_the_repairer_is_judged_by_the_rule_it_writes_under(self):
        roles = _roles()
        repairer = roles["repair_producer"]["multi_agent"]["criteria"]
        for rule in REPAIR_PRODUCER_CRITERIA:
            self.assertIn(rule, repairer)
        shared = set(repairer) & set(
            roles["final_verifier"]["multi_agent"]["criteria"]
        )
        self.assertEqual(shared, set(CLAIM_TAXONOMY))


class TaxonomyContentTests(unittest.TestCase):
    """Chaque genre d'affirmation a son propre test, écrit une seule fois."""

    TEXT = " ".join(CLAIM_TAXONOMY)

    def test_a_project_fact_still_requires_a_source(self):
        self.assertIn("PROJECT FACTS", self.TEXT)
        self.assertIn("authorized source or an applicable observation", self.TEXT)

    def test_a_determinative_technical_property_must_be_established(self):
        self.assertIn("EXTERNAL TECHNICAL PROPERTIES", self.TEXT)
        self.assertIn("authorized technical source", self.TEXT)
        self.assertIn("explicitly qualified assumption", self.TEXT)

    def test_a_deduction_is_judged_on_its_reasoning_not_on_a_citation(self):
        self.assertIn("DEDUCTIONS", self.TEXT)
        self.assertIn(
            "Do not require a source that already contains the conclusion",
            self.TEXT,
        )

    def test_a_recommendation_needs_no_source_that_already_recommends_it(self):
        self.assertIn("RECOMMENDATIONS", self.TEXT)
        self.assertIn(
            "Do not require that a source already recommends this solution",
            self.TEXT,
        )

    def test_the_label_recommendation_never_rescues_a_false_property(self):
        self.assertIn(
            "never rescues a false technical property", self.TEXT
        )

    def test_a_decision_may_carry_its_remaining_validations(self):
        self.assertIn("DELIVERABLE SCOPE", self.TEXT)
        self.assertIn("carried as a condition to validate", self.TEXT)
        self.assertIn(
            "never proof of production behaviour", self.TEXT
        )


class InitialObligationsTests(unittest.TestCase):
    """Corriger le seuil n'a supprimé aucune obligation existante."""

    def test_the_carried_obligations_survive_next_to_the_taxonomy(self):
        terminal = _roles()["architecture_synthesizer"]["multi_agent"]
        self.assertIn("open_questions", terminal["carried_role_obligations"])
        criteria = terminal["criteria"]
        self.assertTrue(
            [item for item in criteria if "remains due" in item], criteria
        )
        for rule in CLAIM_TAXONOMY:
            self.assertIn(rule, criteria)

    def test_the_structured_finding_contract_is_unchanged(self):
        """La recevabilité d'un constat tient à sa substance, et à rien
        d'autre. Le lien vers une obligation est une métadonnée ajoutée après
        coup, jamais une condition d'existence du constat."""

        roles = _roles()
        for identifier in ("final_verifier",):
            contract = roles[identifier]["multi_agent"]["finding_contract"]
            self.assertEqual(contract["blocking_severity"], "blocking")
            self.assertEqual(
                contract["blocking_fields"],
                ["obligation", "contested", "reference", "impact", "resolution"],
            )

    def test_the_repair_limit_is_unchanged(self):
        compiled = compile_multi_agent_tasks(
            "architect", request=REQUEST, repository_path=str(ROOT),
            routing_plan=routing_plan("architect"),
        )
        self.assertEqual(
            compiled.topology["repair_continuation"]["maximum_repairs"], 1
        )
        identifiers = [task["id"] for task in compiled.tasks]
        self.assertEqual(identifiers.count(REPAIR_TASK_ID), 1)
        self.assertEqual(identifiers.count(REPAIR_REVIEW_ID), 1)
        # constraints + deux alternatives + synthèse + review + réparation + review finale
        self.assertEqual(len(compiled.tasks), 7)


class AuthorizedTechnicalSourceTests(unittest.TestCase):
    """Une documentation de référence est une source autorisée identifiée."""

    def test_a_documentation_file_is_listed_with_its_digest(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "README.md").write_text("constraint\n", encoding="utf-8")
            docs = root / "docs"
            docs.mkdir()
            excerpt = "Quoted excerpt from the reference documentation.\n"
            (docs / "engine-reference.md").write_text(excerpt, encoding="utf-8")
            inventory = authorized_source_inventory(root)
        listed = {item["path"]: item["sha256"] for item in inventory["files"]}
        self.assertIn("docs/engine-reference.md", listed)
        self.assertEqual(
            listed["docs/engine-reference.md"],
            hashlib.sha256(excerpt.encode()).hexdigest(),
        )

    def test_the_note_tells_the_role_these_files_are_the_authority(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "README.md").write_text("x\n", encoding="utf-8")
            inventory = authorized_source_inventory(root)
        self.assertIn("authorized sources of this run", inventory["note"])


if __name__ == "__main__":
    unittest.main()
