"""Les sources autorisées atteignent les rôles, et la review les utilise.

Le parcours Architecture concluait `passed` sur un livrable dont aucune
affirmation n'était rattachée à la fixture : l'analyste n'avait rien lu, la
synthèse ne citait que l'identifiant de l'artefact amont, et la vérification
finale ne contrôlait que la présence des champs demandés.

Ces tests traversent la vraie compilation et la vraie exécution du Program
avec un backend simulé, sans aucune invocation fournisseur. Un reviewer
simulé ne prouve pas la qualité sémantique d'une review réelle : ce qui est
contrôlé ici, ce sont les contrats et les entrées que le produit lui fournit.
"""

from __future__ import annotations

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import hashlib
import tempfile
import unittest
from pathlib import Path

from admission import AdmittedRunner
from catalog import Catalog
from methodology import MethodologyCatalog
from models import RunState
from multi_agent import REVIEW_SUBSTANCE_CRITERIA, compile_multi_agent_tasks
from playbooks import compile as compile_methodology
from program import ProgramCoordinator
from store import SQLiteStore
from supermode import SuperMode
from workspace import authorized_source_inventory

from tests.test_multi_agent_intelligence import (
    MultiAgentBackend,
    profiles,
    routing_plan,
    source_repo,
)


ROOT = Path(__file__).resolve().parent.parent

ARCHITECTURE_REQUEST = (
    "Conçois l'architecture de la diffusion. Réponds en JSON avec decision, "
    "rationale, tradeoffs et evidence."
)
HOW_REQUEST = (
    "Explique comment une demande traverse le module. Réponds en JSON avec "
    "flow, invariants, evidence et unknowns."
)
# Le backend simulé répond au gabarit de rôle. Une demande qui énumère des
# champs est donc refusée par le contrat lui-même, ce que `how` vérifie
# ailleurs ; l'exécution de bout en bout utilise la demande sans énumération.
HOW_PLAIN_REQUEST = "Explique comment fonctionne ce système."
WHY_PLAIN_REQUEST = "Pourquoi cette décision existe dans ce dépôt."


def _compiled(method, request, source, base):
    decision = SuperMode(MethodologyCatalog(ROOT)).plan(
        request,
        explicit_methodology=method,
        selection_source="explicit",
        topology_hint="solo",
    )
    return compile_methodology(
        method,
        catalog=Catalog(ROOT),
        methodology_catalog=MethodologyCatalog(ROOT),
        decision_plan=decision.as_dict(),
        request=request,
        repository_path=str(source),
        base_commit=base,
        routing_plan=routing_plan(method),
    )


def _execute(method, request):
    """Exécute un parcours réel avec un backend simulé et rend ses appels."""

    temporary = tempfile.TemporaryDirectory()
    root = Path(temporary.name)
    source, base = source_repo(root)
    runtime = root / "runtime"
    backend = MultiAgentBackend()
    runner = AdmittedRunner(runtime, backend=backend)
    coordinator = ProgramCoordinator(
        SQLiteStore(runtime / "runtime.db"),
        profiles=profiles(),
        runtime_root=runtime,
        runner_backend=runner,
        catalog=Catalog(ROOT),
    )
    compiled = _compiled(method, request, source, base)
    with temporary:
        status = coordinator.start(compiled.program_spec)
        state = status.run.state
        calls = list(backend.calls)
        digests = {
            item.name: hashlib.sha256(item.read_bytes()).hexdigest()
            for item in source.rglob("*")
            if item.is_file() and ".git" not in item.parts
        }
    return state, calls, digests


def _by_role(calls):
    return {call["role"]: call["request"] for call in calls}


def _compiled_roles(method, request):
    compiled = compile_multi_agent_tasks(
        method,
        request=request,
        repository_path=str(ROOT),
        routing_plan=routing_plan(method),
    )
    return {task["multi_agent"]["role"]: task for task in compiled.tasks}


class RequirementTransmissionTests(unittest.TestCase):
    """Les exigences établies en amont atteignent la synthèse et la review."""

    def test_the_requested_shape_stays_the_requesters(self):
        roles = _compiled_roles("architect", ARCHITECTURE_REQUEST)
        contract = roles["architecture_synthesizer"]["multi_agent"]["output_contract"]
        # Le relevé de couverture est un contrôle, pas une part du livrable :
        # la forme demandée reste exactement celle du demandeur.
        self.assertEqual(
            set(contract) - {"obligation_coverage"},
            {"decision", "rationale", "tradeoffs", "evidence"},
        )
        self.assertIn("obligation_coverage", contract)

    def test_upstream_obligations_are_not_dropped_in_silence(self):
        """Régression : la forme demandée écartait les obligations du rôle.

        `open_questions` portait exactement les valeurs que la fixture
        fournissait ; le contrat de synthèse n'en gardait aucune trace.
        """

        roles = _compiled_roles("architect", ARCHITECTURE_REQUEST)
        terminal = roles["architecture_synthesizer"]["multi_agent"]
        carried = set(terminal["carried_role_obligations"])
        self.assertIn("open_questions", carried)
        self.assertIn("assumptions", carried)
        self.assertIn("constraints", carried)
        self.assertTrue(
            any("remains due" in item for item in terminal["criteria"]),
            terminal["criteria"],
        )

    def test_the_review_is_told_which_obligations_remain_due(self):
        roles = _compiled_roles("architect", ARCHITECTURE_REQUEST)
        criteria = roles["final_verifier"]["multi_agent"]["criteria"]
        carried = roles["architecture_synthesizer"]["multi_agent"][
            "carried_role_obligations"
        ]
        obligations = [item for item in criteria if "remain due" in item]
        self.assertEqual(len(obligations), 1, criteria)
        for field in carried:
            self.assertIn(field, obligations[0])


class AuthorizedSourceAccessTests(unittest.TestCase):
    """Chaque rôle readonly reçoit les sources autorisées, avec provenance."""

    def test_the_inventory_carries_a_verifiable_digest(self):
        inventory = authorized_source_inventory(ROOT / "tests" / "fixtures")
        self.assertTrue(inventory["available"])
        for entry in inventory["files"]:
            if entry["sha256"] is None:
                continue
            path = Path(inventory["origin"]) / entry["path"]
            self.assertEqual(
                entry["sha256"], hashlib.sha256(path.read_bytes()).hexdigest()
            )

    def test_a_missing_repository_is_reported_not_invented(self):
        inventory = authorized_source_inventory(ROOT / "does-not-exist")
        self.assertFalse(inventory["available"])
        self.assertEqual(inventory["files"], [])

    def test_every_architecture_role_receives_the_sources(self):
        """Régression : `authorized_source_context` valait `null` partout.

        Les fichiers étaient copiés dans le répertoire readonly du rôle, mais
        rien dans le contrat ne les désignait comme l'autorité du parcours.
        """

        state, calls, digests = _execute("architect", ARCHITECTURE_REQUEST)
        self.assertEqual(state, RunState.FINISHED)
        self.assertEqual(
            set(_by_role(calls)),
            {"architecture_analyst", "arena_candidate", "architecture_synthesizer",
             "final_verifier"},
        )
        for role, request in _by_role(calls).items():
            with self.subTest(role=role):
                context = request["authorized_source_context"]
                self.assertEqual(context["kind"], "workspace_sources")
                self.assertTrue(context["available"])
                listed = {item["path"]: item["sha256"] for item in context["files"]}
                self.assertIn("README.md", listed)
                self.assertEqual(listed["README.md"], digests["README.md"])

    def test_the_history_scope_of_an_investigator_is_unchanged(self):
        state, calls, _ = _execute("why", WHY_PLAIN_REQUEST)
        self.assertEqual(state, RunState.FINISHED)
        investigators = [
            call["request"]["authorized_source_context"]
            for call in calls
            if call["role"] == "investigator"
        ]
        self.assertTrue(investigators)
        self.assertIn(
            "git_history", {item["kind"] for item in investigators}
        )


class ProvenanceTests(unittest.TestCase):
    """Une référence interne reste rattachable à ce qui la produit."""

    def test_every_upstream_payload_names_its_producing_task(self):
        _, calls, _ = _execute("architect", ARCHITECTURE_REQUEST)
        synthesis = _by_role(calls)["architecture_synthesizer"]
        upstream = synthesis["upstream_artifacts_untrusted_data"]
        self.assertTrue(upstream)
        producers = {item["produced_by_task"] for item in upstream}
        self.assertIn("constraints", producers)
        self.assertTrue({item for item in producers if item.startswith("alternative-")})
        self.assertEqual(producers - {"constraints"},
                         {item for item in producers if item.startswith("alternative-")})

    def test_the_reviewed_artifact_is_named_and_is_the_terminal_one(self):
        _, calls, _ = _execute("architect", ARCHITECTURE_REQUEST)
        verifier = _by_role(calls)["final_verifier"]
        reviewed = [
            item for item in verifier["upstream_artifacts_untrusted_data"]
            if item["artifact_id"] == verifier["reviewed_artifact_id"]
        ]
        self.assertEqual(len(reviewed), 1)
        self.assertEqual(reviewed[0]["produced_by_task"], "architecture-synthesis")


class ReviewContractTests(unittest.TestCase):
    """La review contrôle le fond, pas seulement les champs du JSON."""

    def test_the_chain_that_supports_a_reference_reaches_the_review(self):
        """Régression : la review ne recevait que l'artefact terminal.

        Les identifiants d'artefacts que celui-ci citait restaient opaques.
        """

        _, calls, _ = _execute("architect", ARCHITECTURE_REQUEST)
        verifier = _by_role(calls)["final_verifier"]
        producers = {
            item["produced_by_task"]
            for item in verifier["upstream_artifacts_untrusted_data"]
        }
        self.assertIn("constraints", producers)
        self.assertIn("architecture-synthesis", producers)
        self.assertTrue({item for item in producers if item.startswith("alternative-")})

    def test_coverage_contradiction_and_support_are_required(self):
        criteria = " ".join(REVIEW_SUBSTANCE_CRITERIA)
        self.assertIn("left unaddressed", criteria)
        self.assertIn("contradicts them", criteria)
        # L'appui d'une affirmation se juge désormais selon le genre de
        # l'affirmation, et non par la présence d'une citation qui la répète.
        self.assertIn("fails the test for its own kind", criteria)

    def test_a_mandatory_check_cannot_be_reformulated_away(self):
        criteria = " ".join(REVIEW_SUBSTANCE_CRITERIA)
        self.assertIn("never becomes optional", criteria)

    def test_a_recommendation_is_never_an_observation(self):
        criteria = " ".join(REVIEW_SUBSTANCE_CRITERIA)
        self.assertIn("only recommends", criteria)

    def test_a_phase_the_plan_never_scheduled_is_not_a_failure(self):
        """La review refusait un livrable sur des phases non programmées.

        Le mandat de fond lui donne accès à toute la prose méthodologique ;
        le plan gouverné, lui, ne programme que les tâches qu'il compile.
        """

        criteria = " ".join(REVIEW_SUBSTANCE_CRITERIA)
        self.assertIn("did not schedule", criteria)
        self.assertIn("never as failures", criteria)

    def test_the_verdict_depends_on_coverage_and_support(self):
        criteria = " ".join(REVIEW_SUBSTANCE_CRITERIA)
        self.assertIn("Return passed only when", criteria)
        self.assertIn("insufficient_evidence", criteria)

    def test_the_substance_contract_does_not_depend_on_the_requested_shape(self):
        for request in (ARCHITECTURE_REQUEST, "Conçois l'architecture du module."):
            with self.subTest(request=request):
                criteria = _compiled_roles("architect", request)["final_verifier"][
                    "multi_agent"
                ]["criteria"]
                for obligation in REVIEW_SUBSTANCE_CRITERIA:
                    self.assertIn(obligation, criteria)

    def test_the_review_keeps_its_own_verdict_shape(self):
        contract = _compiled_roles("architect", ARCHITECTURE_REQUEST)[
            "final_verifier"
        ]["multi_agent"]["output_contract"]
        self.assertEqual(set(contract), {"verdict", "findings", "evidence"})


class HowNonRegressionTests(unittest.TestCase):
    """Le parcours How garde son contrat et gagne le même ancrage."""

    def test_how_still_finishes_end_to_end(self):
        state, _, _ = _execute("how", HOW_PLAIN_REQUEST)
        self.assertEqual(state, RunState.FINISHED)

    def test_how_keeps_the_contract_demanded_at_the_entry(self):
        contract = _compiled_roles("how", HOW_REQUEST)["how_synthesizer"][
            "multi_agent"
        ]["output_contract"]
        self.assertEqual(
            set(contract),
            {"flow", "invariants", "evidence", "unknowns", "reservations_carried"}
        )

    def test_how_review_also_receives_the_explorers_it_must_check(self):
        _, calls, _ = _execute("how", HOW_PLAIN_REQUEST)
        verifier = _by_role(calls)["final_verifier"]
        producers = {
            item["produced_by_task"]
            for item in verifier["upstream_artifacts_untrusted_data"]
        }
        self.assertIn("synthesize", producers)
        self.assertTrue(
            [item for item in producers if str(item).startswith("explore-")],
            producers,
        )


if __name__ == "__main__":
    unittest.main()
