"""Régressions de l'essai réel du 11 octobre : synthèses, état des missions, livraison, reprise.

Les résultats de synthèse sont anonymisés mais gardent les schémas réellement
produits par chaque rôle (relevés sur 25 artefacts réels), variantes comprises :
how sans `summary`, why sans `conclusion`, architecture à la forme de la requête.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import io
import sys
import unittest
from pathlib import Path
from unittest import mock

import session_bridge
import session_context as context
import session_synthesis

try:  # module importé, pas ses classes : unittest ne relance pas ses tests ici
    import tests.test_session_methods as methods_tests
except ImportError:
    import test_session_methods as methods_tests

POOL = methods_tests.POOL

# (méthode, rôle, résultat au schéma réel, lignes attendues dans « résume »)
CASES = {
    "how": ("how", "how_synthesizer", methods_tests.HOW_RESULT, (
        "Explication : Le module compare chaque paire de documents.",
        "Déroulé : [1] evaluate() parcourt les règles",
        "Composant : app/engine.py — comparaison")),
    "how-sans-summary": ("how", "how_synthesizer", {
        "flow": ["lecture puis tri"], "invariants": ["la liste reste triée"],
        "evidence": [{"artifact_id": "a1", "claim": "tri stable", "lines": "4"}],
        "unknowns": ["taille maximale inconnue"]}, (
        "Déroulé : lecture puis tri", "Invariant : la liste reste triée")),
    "why": ("why", "causal_synthesizer", {
        "conclusion": "La limite vient d'une contrainte d'affichage.",
        "established_facts": ["la limite vaut 60"], "evidence": [{"claim": "c", "source": "s"}],
        "hypotheses": ["choix arbitraire"], "plausible_reasons": ["largeur d'écran"],
        "proven_historical_reasons": ["ajoutée avec le premier test"],
        "unknowns": ["aucun ticket lié"]}, (
        "Conclusion : La limite vient d'une contrainte d'affichage.",
        "Fait établi : la limite vaut 60",
        "Raison historique prouvée : ajoutée avec le premier test")),
    "why-sans-conclusion": ("why", "causal_synthesizer", {
        "established_facts": ["la limite vaut 60"], "evidence": [],
        "inferences": ["la limite protège l'affichage"], "unknowns": []}, (
        "Fait établi : la limite vaut 60", "Inférence : la limite protège l'affichage")),
    "architecture": ("architecture", "architecture_synthesizer", {
        "decision": "Séparer la lecture et l'écriture.", "rationale": "Moins de verrous.",
        "tradeoffs": ["un module de plus"], "evidence": ["store.py écrit seul"]}, (
        "Décision : Séparer la lecture et l'écriture.", "Justification : Moins de verrous.",
        "Compromis : un module de plus")),
    "architecture-forme-longue": ("architecture", "architecture_synthesizer", {
        "decision": "Garder un seul écrivain.", "constraints": ["un seul processus"],
        "alternatives": [{"name": "deux écrivains", "assessment": "conflits"}],
        "trade_offs": ["débit limité"], "assumptions": ["charge faible"], "evidence": [],
        "obligation_coverage": [], "open_questions": ["charge réelle ?"]}, (
        "Décision : Garder un seul écrivain.", "Alternative : deux écrivains — conflits")),
    "arena": ("arena", "arena_synthesizer", {
        "decision": "Retenir l'approche bornée.", "source_candidate_ids": ["c1"],
        "selected_elements": [{"element": "cache borné", "source_artifact_id": "c1"}],
        "constraints": [], "alternatives": [{"name": "cache libre", "assessment": "fuite",
                                             "shape": "s", "operations": [], "recovery": "r",
                                             "interface_depth": "d"}],
        "trade_offs": ["éviction"], "assumptions": [], "evidence": [],
        "open_questions": ["taille idéale ?"]}, (
        "Décision : Retenir l'approche bornée.", "Élément retenu : cache borné",
        "Alternative : cache libre — fuite")),
    "review": ("review", "review_reconciler", {
        "verdict": "changes_requested",
        "findings": [{"id": "F1", "severity": "high", "claim": "le verrou n'est pas libéré",
                      "category": "bug", "raised_by": ["r1"], "resolution": "confirmé",
                      "source_anchors": [], "distinct_evidence_preserved": True,
                      "reconciler_verification": "relu"}],
        "contradictions": [{"id": "C1", "topic": "durée", "nature": "n", "positions": []}],
        "resolutions": [{"contradiction": "C1", "resolution": "mesurer"}],
        "unresolved": [{"item": "performance", "reason": "non mesurée"}],
        "reviewer_findings": []}, (
        "Verdict : changes_requested",
        "Constat : [high] le verrou n'est pas libéré — confirmé")),
}


class SynthesisReplayTests(methods_tests.MethodFixture, unittest.TestCase):
    def summary_of(self, method, role, result):
        session = self.launched_session(
            self.readonly_launch(methodology=method, synthesis=result, role=role), new=True)
        # Une question distincte par cas : la même question à la même révision serait
        # relue depuis le run précédent (/why), sans nouvelle analyse.
        self.ask(session, f"/{method} question sur le moteur ({role}, {sorted(result or ())})")
        self.ask(session, "oui")
        return session, self.ask(session, "résume en 12 lignes")

    def test_every_real_schema_is_shown(self):
        for name, (method, role, result, expected) in CASES.items():
            with self.subTest(case=name):
                session, summary = self.summary_of(method, role, result)
                for line in expected:
                    self.assertIn(line, summary)
                self.assertNotIn("absente", summary)
                self.assertNotIn("sans champ lisible", summary)

    def test_open_questions_and_contradictions_come_from_the_schema(self):
        expected = {"how": "Question ouverte : Aucun test ne couvre une liste vide.",
                    "architecture-forme-longue": "Question ouverte : charge réelle ?",
                    "arena": "Question ouverte : taille idéale ?",
                    "review": "Question ouverte : performance — non mesurée"}
        for name, line in expected.items():
            method, role, result, _ = CASES[name]
            with self.subTest(case=name):
                session, _ = self.summary_of(method, role, result)
                answer = self.ask(session, "quelles questions restent ouvertes ?")
                self.assertIn(line, answer)
                if name == "review":
                    self.assertIn("contradictions non résolues", answer)

    def test_absent_synthesis_stays_absent_and_empty_one_is_not_silenced(self):
        _, absent = self.summary_of("how", "how_synthesizer", None)
        self.assertIn("Synthèse : absente des preuves de ce run (how)", absent)
        _, empty = self.summary_of("how", "how_synthesizer", {"evidence": []})
        self.assertIn("Synthèse présente (how_synthesizer) mais sans champ lisible", empty)
        self.assertNotIn("absente", empty)

    def test_last_synthesis_and_verifier_verdict_are_read(self):
        reading = session_synthesis.interpret("review_reconciler", CASES["review"][2])
        self.assertEqual((reading["main_label"], reading["conclusion"]),
                         ("Verdict", "changes_requested"))
        self.assertTrue(reading["contested"])
        self.assertEqual(reading["open_questions"], ["performance — non mesurée"])


class DeliveryWordingTests(methods_tests.MethodFixture, unittest.TestCase):
    def test_applied_delivery_is_in_the_repository(self):
        session = self.bound_session()
        answer = self.ask(session, "montre-moi les fichiers modifiés")
        self.assertIn("Livraison appliquée dans le dépôt", answer)

    def test_verified_change_not_delivered_is_never_presented_as_written(self):
        undelivered = self.helper.make_run({"app/extra.py": b"VALUE = 1\n"})
        session = self.session(models=POOL)
        session.store.set_last_run(session.session.id, undelivered)
        session.session = session.store.get(session.session.id)
        for question in ("montre-moi les fichiers modifiés", "résume"):
            answer = self.ask(session, question).lower()
            self.assertIn("aucune livraison dans le dépôt (not_applied) : le changement "
                          "vérifié existe seulement dans un clone isolé", answer)
            self.assertNotIn("écrits dans le dépôt", answer)
        request = context.child_request("suite", undelivered, session._facts(undelivered))
        self.assertIn("Fichiers du changement vérifié, non livrés", request)
        self.assertNotIn("Fichiers livrés", request)

    def test_every_delivery_state_has_its_own_wording(self):
        cases = {
            ("applied", True, "approved"): "livraison appliquée dans le dépôt",
            ("already_applied", True, "approved"): "livraison appliquée dans le dépôt",
            ("not_applied", True, "approved"): "seulement dans un clone isolé",
            ("human_required", True, "approved"): "rien n'est confirmé dans le dépôt",
            ("not_applied", True, "rejected"): "aucune livraison dans le dépôt (not_applied)",
            (None, False, "approved"): "aucune livraison (lecture seule)",
        }
        for (status, writer, result), expected in cases.items():
            with self.subTest(status=status, writer=writer, result=result):
                text = context.delivery_text(
                    {"delivery": status, "writer": writer, "result": result}, "fr")
                self.assertIn(expected, text)
                if status not in {"applied", "already_applied"}:
                    self.assertNotIn("appliquée", text)


class MissionStateTests(methods_tests.MethodFixture, unittest.TestCase):
    def test_mission_awaiting_approval_is_not_shown_as_working(self):
        self.commit_delivery()
        session = self.launched_session(self.mission_launch(awaiting=True))
        self.ask(session, "/mission ajoute un export CSV au moteur")
        self.ask(session, "oui")
        mission = session.store.get(session.session.id).last_run_id
        summary = self.ask(session, "résume")
        self.assertIn("NEEDS_APPROVAL (delivery_not_ready)", summary)
        self.assertIn("understand [figure-it-out] succeeded", summary)
        self.assertIn("main [feature] awaiting approval", summary)
        self.assertIn("repair [feature] pending", summary)
        self.assertNotIn("running", summary)
        self.assertIn(f"Action suivante (humain) : a human decides to integrate the verified "
                      f"change → potato resume {mission}", summary)
        self.assertIn("seulement dans un clone isolé", summary)
        resume = self.ask(session, "/resume")
        self.assertIn(f"potato resume {mission}", resume)
        self.assertNotIn("--approve", resume)


class FlushTests(unittest.TestCase):
    def test_session_output_is_flushed_before_the_child_starts(self):
        events = []
        stdout = mock.Mock(wraps=io.StringIO())
        stdout.flush.side_effect = lambda: events.append("flush")

        def popen(*_args, **_kwargs):
            events.append("child")
            process = mock.Mock()
            process.wait.return_value = 0
            return process

        with mock.patch.object(sys, "stdout", stdout), \
                mock.patch.object(session_bridge.subprocess, "Popen", side_effect=popen):
            session_bridge.child(Path("/tmp"), ["status", "x"])
        self.assertEqual(events[:2], ["flush", "child"])


def setUpModule():
    methods_tests.setUpModule()


def tearDownModule():
    methods_tests.tearDownModule()


if __name__ == "__main__":
    unittest.main()
