"""Contrat de l'utilisateur préservé jusqu'à l'approbation (mesure du 29 oct.).

Trois échecs réels de Potato face à un modèle seul, rejoués hors ligne :
- format exigé perdu : réponse juste en prose quand la demande exigeait un objet JSON
  (run 550c8b4f) ;
- changement écrit vérifié seulement par les tests de son rédacteur (runs 332fb1f6,
  2ffa4607) : une relecture indépendante le confronte désormais à la demande d'origine
  et dit ce qui reste incertain ;
- plan des rôles présentant comme un classement ce qui reposait sur des notes déclarées.
Les tests cachés du banc ne sont jamais utilisés.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import unittest

import explanation_checks
import output_contract
from model_selection import _evidence_basis
from models import RunState, TaskState

try:
    import tests.test_verification_repair as bench
except ImportError:
    import test_verification_repair as bench

GOOD = bench.GOOD

T1_REQUEST = (
    "Reprise après sinistre d'un primaire PostgreSQL. […] Réponds uniquement par un objet "
    "JSON, sans texte autour, de la forme exacte : {\"rto_minutes\": nombre, "
    "\"max_data_loss_seconds\": nombre, \"compliant_options\": [\"R…\"]}")
# Conclusion réellement rendue par la synthèse vérifiée du run 550c8b4f (extrait).
T1_PROSE = ("Calcul théorique, non exécuté: restoring the latest completed backup takes 20 "
            "minutes, […] producing an RTO of 32.4166666667 minutes. […] Only R3 and R5 "
            "[…] satisfy both objectives.")


class OutputFormatTests(unittest.TestCase):
    def test_the_required_json_shape_is_read_from_the_request_only_when_explicit(self):
        contract = output_contract.required_json(T1_REQUEST)
        self.assertEqual(contract["keys"],
                         ["rto_minutes", "max_data_loss_seconds", "compliant_options"])
        self.assertTrue(contract["only"])
        self.assertIsNone(output_contract.required_json("Explique le paiement en JSON."))
        self.assertIsNone(output_contract.required_json('Corrige {"a": 1} dans config.py'))

    def test_a_nested_template_requires_its_top_level_keys_only(self):
        contract = output_contract.required_json(
            'Réponds uniquement en JSON : {"table": {"x": {"a": "…"}, "y": {}}, "total": 0}')
        self.assertEqual(contract["keys"], ["table", "total"])
        self.assertEqual(output_contract.missing(
            contract, '{"table": {"x": {"a": 1}}, "total": 3}'), [])

    def test_a_right_answer_in_prose_is_refused_then_the_required_object_passes(self):
        refused = explanation_checks.output_format_findings({"conclusion": T1_PROSE},
                                                             T1_REQUEST)
        self.assertEqual([item["id"] for item in refused], ["CORE-OUTPUT-FORMAT"])
        self.assertEqual(refused[0]["severity"], "blocking")
        review = {"verdict": "passed", "findings": []}
        self.assertTrue(explanation_checks.merge_into_review(review, refused))
        self.assertEqual(review["verdict"], "failed")  # jamais APPROVED hors contrat
        partial = '{"rto_minutes": 32.42, "compliant_options": ["R3", "R5"]}'
        self.assertIn("max_data_loss_seconds", explanation_checks.output_format_findings(
            {"conclusion": partial}, T1_REQUEST)[0]["impact"])
        right = ('{"rto_minutes": 32.42, "max_data_loss_seconds": 19.2, '
                 '"compliant_options": ["R3", "R5"]}')
        self.assertEqual(explanation_checks.output_format_findings(
            {"conclusion": right}, T1_REQUEST), [])

    def test_the_parent_context_of_a_follow_up_never_sets_the_format(self):
        from session_context import child_request

        follow_up = child_request("Explique encore le calcul du RTO.", "parent", {
            "request": T1_REQUEST, "state": "finished", "result": "approved",
            "writer": False})
        self.assertIsNone(output_contract.required_json(follow_up))


class ConformityReviewTests(unittest.TestCase):
    """Arène d'écriture réelle (coordinateur, governor, vérifications), agents scriptés."""

    # Outils du banc des réparations, sans rejouer ses tests.
    setUp, tearDown = bench.VerificationRepairTests.setUp, bench.VerificationRepairTests.tearDown
    budget, compile = bench.VerificationRepairTests.budget, bench.VerificationRepairTests.compile
    run_program = bench.VerificationRepairTests.run_program

    def test_the_change_is_reviewed_against_the_original_request_after_green_checks(self):
        status, store, agents = self.run_program([GOOD])
        self.assertEqual(status.outcome["result"], "approved")
        review = agents.phases("conformity")
        self.assertEqual(len(review), 1)
        prompt = review[0]["prompt"]
        self.assertIn("Set VALUE to 3 and keep NAME ok", prompt)  # la demande d'origine
        self.assertIn("written_change", prompt)
        self.assertIn("+VALUE = 3", prompt)  # le diff, pas la description du rédacteur
        self.assertEqual(review[0]["profile"], "judge-c")  # hors de la production
        self.assertEqual(status.outcome["conformity"]["met"], ["VALUE is 3"])

    def test_an_unmet_requirement_is_never_approved_even_if_the_review_says_passed(self):
        self.budget(60)
        status, store, agents = self.run_scripted(
            [GOOD], {"verdict": "passed", "findings": [], "evidence": [],
                     "requirements": [
                         {"requirement": "VALUE is 3", "status": "met", "evidence": "app.py:1"},
                         {"requirement": "parse_records raises ValueError", "status": "unmet",
                          "evidence": "csv.Error is raised"}],
                     "uncertain": []})
        self.assertEqual(status.outcome["verification"], "failed")
        self.assertNotEqual(status.outcome["result"], "approved")
        self.assertEqual(status.outcome["conformity"]["unmet"],
                         ["parse_records raises ValueError"])

    def test_an_empty_review_is_no_proof_of_conformity(self):
        status, _store, _agents = self.run_scripted(
            [GOOD], {"verdict": "passed", "findings": [], "evidence": [],
                     "requirements": [], "uncertain": []})
        self.assertNotEqual(status.outcome["result"], "approved")

    def test_uncertain_choices_stay_visible_next_to_the_approval(self):
        status, _store, _agents = self.run_scripted(
            [GOOD], {"verdict": "passed", "findings": [], "evidence": [],
                     "requirements": [
                         {"requirement": "VALUE is 3", "status": "met", "evidence": "app.py:1"},
                         {"requirement": "error type on bad input", "status": "uncertain",
                          "evidence": "unstated; ValueError chosen"}],
                     "uncertain": ["dependency parameter name is not stated"]})
        self.assertEqual(status.outcome["result"], "approved")
        self.assertEqual(status.outcome["conformity"]["uncertain"], [
            "error type on bad input", "dependency parameter name is not stated"])
        import potato

        shown = "\n".join(potato._outcome_lines(status.outcome))
        self.assertIn("conformity: 1 requirement(s) met, 0 unmet, 2 uncertain", shown)
        self.assertIn("uncertain (not verified): error type on bad input", shown)

    def test_open_points_written_as_objects_are_kept_without_deciding(self):
        # Forme réelle (2 nov., run 77e8940c) : 13 points en objets, perdus, « 0 uncertain ».
        status, _store, _agents = self.run_scripted(
            [GOOD], {"verdict": "passed", "findings": [], "evidence": [],
                     "requirements": [
                         {"requirement": "VALUE is 3", "status": "met", "evidence": "app.py:1"}],
                     "uncertain": [{"item": "Priority of refusals",
                                    "detail": "Spec does not order overlapping reasons."}]})
        self.assertEqual(status.outcome["result"], "approved")
        conformity = status.outcome["conformity"]
        self.assertEqual(conformity["uncertain"], [])  # aucune décision ne change
        self.assertEqual(conformity["open_points"],
                         ["Priority of refusals — Spec does not order overlapping reasons."])
        import potato

        shown = "\n".join(potato._outcome_lines(status.outcome))
        self.assertIn("1 open point(s) noted by the reviewer (not verified", shown)

    def test_a_repaired_change_is_the_one_reviewed(self):
        status, store, agents = self.run_program(["VALUE = 2\nNAME = 'ok'\n", GOOD])
        self.assertEqual(status.outcome["result"], "approved")
        prompt = agents.phases("conformity")[0]["prompt"]
        self.assertIn("+VALUE = 3", prompt)
        self.assertNotIn("+VALUE = 2", prompt)  # la version remplacée n'est pas relue

    def test_red_checks_never_open_the_review(self):
        status, store, agents = self.run_program(["VALUE = 2\nNAME = 'ok'\n"] * 4)
        self.assertEqual(agents.phases("conformity"), [])
        self.assertEqual(store.get_task_by_step(status.run.id, "conformity-review").state,
                         TaskState.SKIPPED)
        self.assertNotEqual(status.outcome["result"], "approved")

    def run_scripted(self, writes, conformity):
        from admission import AdmittedRunner
        from catalog import Catalog
        from program import ProgramCoordinator
        from store import SQLiteStore

        ROOT, VALUE_RECIPE, ScriptedAgents = bench.ROOT, bench.VALUE_RECIPE, bench.ScriptedAgents
        self.budget(60)
        agents = ScriptedAgents(writes)
        agents.conformity = conformity
        store = SQLiteStore(self.runtime / "runtime.db")
        self.addCleanup(store.close)
        status = ProgramCoordinator(
            store, profiles=self.profiles, runtime_root=self.runtime,
            runner_backend=AdmittedRunner(self.runtime, backend=agents),
            catalog=Catalog(ROOT),
        ).start(self.compile([VALUE_RECIPE]))
        self.assertIn(status.run.state, {RunState.FINISHED, RunState.BLOCKED})
        return status, store, agents


class SelectionBasisTests(unittest.TestCase):
    def test_declared_notes_are_never_presented_as_measures(self):
        lines = _evidence_basis([
            {"role": "bug_fix", "confidence": "insufficient_data"},
            {"role": "feature", "confidence": "insufficient_data"},
            {"role": "judge", "confidence": "measured"}], "bug-fix", "claude-default")
        self.assertIn("notes déclarées à la main (router.json), qui ne sont PAS des mesures",
                      lines[0])
        self.assertIn("bug_fix, feature", lines[0])
        self.assertEqual(lines[1], "Mesuré : judge (preuves de performance enregistrées).")
        self.assertIn("Prudence : claude-default relit le changement livré", lines[2])
        self.assertEqual(_evidence_basis([{"role": "judge", "confidence": "measured"}],
                                         "how", None),
                         ("Mesuré : judge (preuves de performance enregistrées).",))

    def test_two_profiles_of_one_model_never_count_as_independent(self):
        from model_selection import model_identity

        writer = {"id": "claude-writer", "adapter": "claude", "model": "claude-opus-5-5",
                  "family": "anthropic"}
        reader = {**writer, "id": "claude-default"}
        self.assertEqual(model_identity(writer), model_identity(reader))


if __name__ == "__main__":
    unittest.main()
