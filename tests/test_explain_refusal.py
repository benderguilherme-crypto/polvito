"""Refus réel de la vérification finale : visible partout, relance seulement demandée,
relecture sans appel, affirmations et citations non étayées signalées."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import unittest

import project_history as history

try:
    import tests.explain_fixtures as fx
    import tests.test_explain_contracts as real
except ImportError:
    import explain_fixtures as fx
    import test_explain_contracts as real

# Verdict réel anonymisé du vérificateur why (F1 bloquant : R100 sans source ; F2 :
# Sources Consulted absent).
REAL_VERDICT = [
    {"id": "F1", "severity": "blocking", "kind": "project_fact",
     "statement": "established_facts[1] : renommage R100 sans modification de logique",
     "problem": "les sources autorisées ne donnent ni similarité ni contenu antérieur"},
    {"id": "F2", "severity": "blocking", "kind": "requirement_unaddressed",
     "statement": "Section « Sources Consulted » absente"},
]
QUESTION = "pourquoi total applique la taxe ?"


class RefusalTests(fx.ExplainFixture, unittest.TestCase):
    def refused_then_session(self):
        session = self.session(launcher=self.launcher(
            synthesis=real.REAL_WHY, verdict="failed", findings=REAL_VERDICT))
        self.ask(session, f"/why {QUESTION}")
        answer = self.ask(session, "oui")
        return session, answer

    def test_refusal_is_shown_as_refused_in_why_recall_and_bro(self):
        session, answer = self.refused_then_session()
        self.assertIn("ANALYSE NON APPROUVÉE (résultat not_approved)", answer)
        self.assertIn("Vérification indépendante de la synthèse : failed", answer)
        recalled = self.ask(session, "/recall taxe")
        self.assertIn("vérifié ✗", recalled)
        self.assertIn("Vérification finale : refusée (not_approved, vérificateur failed)",
                      recalled)
        bro = self.ask(session, "/bro")
        self.assertIn("Résultat : NON APPROUVÉ par la vérification finale", bro)

    def test_reread_never_calls_a_model_and_explicit_relaunch_keeps_the_old_proof(self):
        session, _ = self.refused_then_session()
        runs, estimates = self.run_count(), len(self.estimates)
        again = self.ask(session, f"/why {QUESTION}")
        self.assertIn("Déjà analysé à cette révision", again)
        self.assertIn(f"/why --relancer {QUESTION}", again)
        self.assertIn("ANALYSE NON APPROUVÉE", again)  # relu tel quel, toujours refusé
        self.assertEqual((self.run_count(), len(self.estimates)), (runs, estimates))
        self.ask(session, "/exit")
        session.store.close()
        reopened = self.session()
        self.ask(reopened, "/recall taxe")
        self.ask(reopened, "/bro")
        self.assertEqual((self.run_count(), len(self.estimates), len(self.launches)),
                         (runs, estimates, 1))

        reopened.launcher = self.launcher(synthesis={**fx.WHY_RESULT, "sources_consulted": [
            "git history: billing.py, pricing.py, tax.py"]})
        proposal = self.ask(reopened, f"/why --relancer {QUESTION}")
        self.assertIn("4 invocation(s) de modèle prévue(s) (+ 2 seulement en cas de refus : "
                      "une correction et sa nouvelle vérification)", proposal)  # coût annoncé
        self.assertIn("Je lance ? (oui/non)", proposal)
        self.assertEqual(len(self.launches), 1)  # rien avant le « oui »
        approved = self.ask(reopened, "oui")
        self.assertEqual(len(self.launches), 2)
        self.assertNotIn("NON APPROUVÉE", approved)
        self.assertIn("Sources consultées : git history", approved)
        listed = self.ask(reopened, "/recall taxe")
        self.assertIn("2 travaux correspondent", listed)  # l'ancienne preuve reste
        self.assertIn("vérifié ✗", listed)
        self.assertIn("vérifié ✓", listed)
        latest = self.ask(reopened, f"/why {QUESTION}")
        self.assertIn("Déjà analysé", latest)
        self.assertNotIn("NON APPROUVÉE", latest)  # la plus récente, approuvée
        self.assertEqual(len(self.launches), 2)

    def test_unsupported_claims_and_invalid_citations_stay_flagged_even_if_approved(self):
        invented = {**fx.WHY_RESULT, "established_facts": [
            "billing.py:5 multiplie par 1 + RATE", "billing.py:99 arrondit le total",
            "ghost.py:3 journalise la taxe"], "sources_consulted": ["git history"]}
        session = self.session(launcher=self.launcher(synthesis=invented))
        self.ask(session, f"/why {QUESTION}")
        answer = self.ask(session, "oui")
        self.assertIn("Citations introuvables à cette révision", answer)
        self.assertIn("billing.py:99", answer)
        self.assertIn("ghost.py:3", answer)
        self.assertNotIn("billing.py:5,", answer.split("Citations introuvables")[1])
        self.assertIn("deadbeef12", answer)  # empreinte inventée, toujours signalée
        self.assertEqual(history.invalid_citations(self.repo, self.shas["helpers"],
                                                   ["voir billing.py:5-6"]), [])

    def test_artifact_identifiers_are_not_read_as_commit_hashes(self):
        # Essai réel /teach (run a4a60929) : des UUID d'artefacts cités dans la synthèse
        # étaient découpés en « empreintes introuvables ».
        text = ("Cette synthèse consolide les artefacts `aa101bbb-49d6-4df1-a791-bf76742a4d36`"
                " et `4fbdb367-2a6c-4a5b-b0c6-a6ac508417a9` ; voir aussi deadbeef12.")
        self.assertEqual(history.unknown_commit_refs(self.repo, self.shas["helpers"], [text]),
                         ["deadbeef12"])
        self.assertEqual(history.unknown_commit_refs(
            self.repo, self.shas["helpers"], [f"commit {self.shas['cli'][:10]}"]), [])

    def test_sources_now_carry_the_rename_proof_and_the_chronology(self):
        data = history.dossier(self.repo, "pourquoi total dans billing.py ?")
        rename = next(item for item in data["patches"] if item.get("from") == "pricing.py")
        self.assertIn("similarity index 100%", rename["diff"])
        self.assertIn("rename from pricing.py", rename["diff"])
        added = next(commit for commit in data["commits"] if commit["sha"] == self.shas["cli"])
        self.assertIn({"status": "A", "path": "cli.py"}, added["files"])

    def test_teach_answer_shows_concepts_and_observed_limits_apart(self):
        complete = {**real.REAL_HOW, "key_concepts": ["panier : liste de dict (main.py:4)"],
                    "gotchas": ["une base absente lève KeyError (billing.py:6)"]}
        session = self.session(launcher=self.launcher(synthesis=complete,
                                                      role="how_synthesizer"))
        self.ask(session, "/teach comment total calcule le prix")
        answer = self.ask(session, "oui")
        self.assertIn("Concepts nécessaires : panier : liste de dict", answer)
        self.assertIn("Limite observée dans le code : une base absente", answer)
        self.assertIn("Limite : Une base absente lève KeyError.", answer)  # question ouverte
        request = self.launches[0]["request"]
        self.assertIn("Cite les littéraux du code tels quels", request)


class CorrectionTests(fx.ExplainFixture, unittest.TestCase):
    FIXED = {**fx.WHY_RESULT, "sources_consulted": ["git history: billing.py"]}

    def corrected(self, repair_verdict):
        return self.session(launcher=self.launcher(
            synthesis=real.REAL_WHY, verdict="failed", findings=REAL_VERDICT,
            repair=self.FIXED, repair_verdict=repair_verdict))

    def test_one_correction_approved_keeps_the_first_answer_and_verdict_visible(self):
        session = self.corrected("passed")
        self.ask(session, f"/why {QUESTION}")
        answer = self.ask(session, "oui")
        self.assertIn("Première réponse refusée par la vérification (failed)", answer)
        self.assertIn("Section « Sources Consulted » absente", answer)
        self.assertIn("Correction unique, puis nouvelle vérification : passed", answer)
        self.assertNotIn("NON APPROUVÉE", answer)
        self.assertIn("vérifié ✓", self.ask(session, "/recall taxe"))
        runs, launches = self.run_count(), len(self.launches)
        self.ask(session, "/exit")
        session.store.close()
        reopened = self.session()
        reread = self.ask(reopened, f"/why {QUESTION}")
        self.assertIn("Déjà analysé à cette révision", reread)
        self.assertIn("Correction unique, puis nouvelle vérification : passed", reread)
        self.assertEqual((self.run_count(), len(self.launches)), (runs, launches))

    def test_correction_still_refused_ends_not_approved(self):
        session = self.corrected("failed")
        self.ask(session, f"/why {QUESTION}")
        answer = self.ask(session, "oui")
        self.assertIn("Correction unique, puis nouvelle vérification : failed", answer)
        self.assertIn("ANALYSE NON APPROUVÉE (résultat not_approved)", answer)
        self.assertIn("NON APPROUVÉ par la vérification finale", self.ask(session, "/bro"))

    def test_insufficient_budget_proposes_nothing(self):
        session = self.session()
        session.explain_estimator = lambda *a, **k: {
            "status": "compiled", "planned": 4, "conditional": 2, "model_tasks": 6,
            "work_limit": 5, "run_limit": 6}
        shown = self.ask(session, f"/why {QUESTION}")
        self.assertIn("budget insuffisant : 6 invocation(s) de modèle possibles", shown)
        self.assertNotIn("Je lance ?", shown)
        self.assertIsNone(session.store.get(session.session.id).pending)
        self.assertEqual(self.launches, [])


class RealShapeTests(unittest.TestCase):
    def test_real_structured_items_read_as_text_not_json(self):
        import session_synthesis

        why = session_synthesis.interpret("causal_synthesizer", {
            "conclusion": "c", "sources_consulted": [
                {"category": "git history", "details": "commits 2c1b8a5, 63a8a39",
                 "status": "consulted"},
                {"category": "team chat", "details": "aucun outil disponible",
                 "status": "not consulted"}]})
        how = session_synthesis.interpret("how_synthesizer", {
            "summary": "s", "key_concepts": [
                {"concept": "Panier", "definition": "itérable d'articles",
                 "source": "checkout.py:5"}]})
        texts = [point["text"] for point in why["points"] + how["points"]]
        self.assertIn("[consulted] git history — commits 2c1b8a5, 63a8a39", texts)
        self.assertIn("[not consulted] team chat — aucun outil disponible", texts)
        self.assertIn("Panier — itérable d'articles", texts)
        self.assertFalse([text for text in texts if "{" in text])


if __name__ == "__main__":
    unittest.main()
