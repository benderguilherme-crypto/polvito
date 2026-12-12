"""Réponse approuvée rendue fidèlement, dans le format exigé (nuit du 2 nov., hors ligne).

Trois défauts reproduits sans appel de modèle :
- une forme demandée (« réponds en JSON avec cause, correctif et risques ») remplaçait le
  contrat du synthétiseur ; la réponse approuvée n'avait plus aucun champ connu de
  l'affichage et disparaissait (APPROVED sans réponse) ;
- un objet JSON exigé n'était ni demandé ni contrôlé hors why/how : une architecture
  pouvait être approuvée dans la forme de son rôle, sans l'objet ;
- des risques au-delà de six, et des lignes au-delà de 80, étaient coupés sans le dire.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import unittest
from types import SimpleNamespace

import program
import session_synthesis

ARCHITECT = ("Conçois l'architecture du cache. Réponds uniquement par un objet JSON de la "
             'forme exacte {"choice": "...", "reason": "..."}.')
FEATURE = ('Ajoute une route /health qui renvoie un objet JSON de la forme '
           '{"status": "ok", "version": "1"}.')


def checks(request, role, payloads=(), methodology="architect"):
    executor = SimpleNamespace(
        _required_format_checks=program.DefaultProgramExecutor._required_format_checks)
    run = SimpleNamespace(spec={"request": request}, id="run")
    multi_agent = {"methodology": methodology, "role": role, "reviewed_task": "synth"}
    return program.DefaultProgramExecutor._explanation_checks(
        executor, None, run, role, multi_agent, list(payloads))


def synthesis(result, role="architecture_synthesizer"):
    return {"role": role, "produced_by_task": "synth", "content": {"result": result}}


class RequestShapedAnswerIsShown(unittest.TestCase):
    def test_requested_fields_are_rendered_not_dropped(self):
        shown = session_synthesis.interpret("causal_synthesizer", {
            "cause": "TTL en secondes lu comme minutes", "correctif": "convertir",
            "risques": ["clients anciens"], "evidence": ["cache.py:12"]})
        self.assertTrue(shown["readable"])
        texts = [(point["label"], point["text"]) for point in shown["points"]]
        self.assertIn(("cause", "TTL en secondes lu comme minutes"), texts)
        self.assertIn(("correctif", "convertir"), texts)
        self.assertEqual(shown["main_label"], "Conclusion")

    def test_an_empty_result_stays_unreadable(self):
        self.assertFalse(session_synthesis.interpret("causal_synthesizer", {})["readable"])


class TruncationIsAnnounced(unittest.TestCase):
    def test_extra_risks_are_counted(self):
        shown = session_synthesis.interpret("how_synthesizer", {
            "summary": "s", "risks": [f"risque {index}" for index in range(1, 10)]})
        risks = [point["text"] for point in shown["points"] if point["text"].startswith(
            ("risque", "(+"))]
        self.assertEqual(risks[-1], "(+3 autre(s) : voir potato report)")
        self.assertEqual(len(risks), 7)


class RequiredFormatBeyondWhyHow(unittest.TestCase):
    def test_the_architecture_synthesizer_is_told_the_required_object(self):
        request, core = checks(ARCHITECT, "architecture_synthesizer")
        self.assertIn('"choice"', request["required_output_format"])
        self.assertEqual(core, [])

    def test_a_role_shaped_answer_is_refused_by_the_core(self):
        _, core = checks(ARCHITECT, "final_verifier", [synthesis(
            {"decision": "cache LRU borné", "rationale": "mémoire"})])
        self.assertEqual([item["id"] for item in core], ["CORE-OUTPUT-FORMAT"])
        self.assertEqual(core[0]["severity"], "blocking")

    def test_the_required_object_in_conclusion_passes_and_is_shown(self):
        result = {"decision": "LRU", "rationale": "mémoire",
                  "conclusion": {"choice": "LRU", "reason": "mémoire bornée"}}
        _, core = checks(ARCHITECT, "final_verifier", [synthesis(result)])
        self.assertEqual(core, [])
        self.assertEqual(session_synthesis.required_answer(ARCHITECT, result),
                         '{"choice": "LRU", "reason": "mémoire bornée"}')

    def test_a_write_citing_a_json_example_is_untouched(self):
        self.assertEqual(checks(FEATURE, "repair_producer", methodology="feature"), ({}, []))
        self.assertEqual(checks(FEATURE, "final_verifier", [
            {"role": "implementer", "produced_by_task": "synth",
             "content": {"result": {"summary": "route ajoutée"}}}],
            methodology="feature"), ({}, []))


if __name__ == "__main__":
    unittest.main()


class ConstraintProvedByIndependentReview(unittest.TestCase):
    """Run 1fe53a81 (nuit du 2 nov.) : code juste (34/34 tests scellés), relecture
    indépendante 21 remplies / 0 non remplie, mais NOT APPROVED sans recours : « sans changer
    les signatures publiques » n'avait aucune preuve automatique et n'était même pas soumise
    au relecteur. Elle l'est désormais ; seule sa citation « remplie » la prouve."""

    CLAUSE = "sans changer les signatures publiques"
    SOURCE = {"mission_prohibitions": {"obligations": [
        {"clause": CLAUSE, "proof": "unverified", "paths": []}]}}

    def test_without_a_review_it_stays_unproven(self):
        self.assertEqual(program.unproven_constraints(self.SOURCE, None), [self.CLAUSE])

    def test_cited_met_by_the_reviewer_it_is_proved(self):
        conformity = {"met": ["Sans changer les signatures publiques : diff sans changement"
                              " de signature"], "unmet": [], "uncertain": []}
        self.assertEqual(program.unproven_constraints(self.SOURCE, conformity), [])

    def test_uncertain_or_unmet_it_stays_unproven(self):
        for status in ("uncertain", "unmet"):
            conformity = {"met": [self.CLAUSE], status: [self.CLAUSE + " ?"]}
            self.assertEqual(program.unproven_constraints(self.SOURCE, conformity),
                             [self.CLAUSE])

    def test_not_cited_it_stays_unproven(self):
        conformity = {"met": ["R1 : montants Decimal"], "unmet": [], "uncertain": []}
        self.assertEqual(program.unproven_constraints(self.SOURCE, conformity), [self.CLAUSE])


class PlainLanguageRequiredFields(unittest.TestCase):
    """Recette finale (3 nov.) : « JSON avec exactement les champs cause, correctif et
    risques », sans gabarit entre accolades, n'était ni demandé ni contrôlé, et « cause »
    était perdu du contrat du livrable."""

    import multi_agent as _multi_agent
    import output_contract as _contract
    ASKED = ("Analyse en lecture seule pourquoi les clients sont débités deux fois. Réponds "
             "uniquement en JSON, avec exactement les champs cause, correctif et risques ; "
             "risques est une liste d'au moins huit risques.")

    def test_the_listed_fields_are_the_required_object(self):
        contract = self._contract.required_json(self.ASKED)
        self.assertEqual(contract["keys"], ["cause", "correctif", "risques"])
        self.assertTrue(contract["only"])
        self.assertEqual(self._multi_agent.requested_output_fields(self.ASKED),
                         ("cause", "correctif", "risques"))
        self.assertEqual(self._contract.required_json(
            "Réponse JSON obligatoire comportant exactement les champs : cause, correctif, "
            "risques.")["keys"], ["cause", "correctif", "risques"])

    def test_vague_wording_is_not_a_format(self):
        for request in ("Réponds en JSON avec les champs habituels.",
                        "Réponds en JSON avec les clés de premier niveau.",
                        "Ajoute un champ email au JSON renvoyé."):
            self.assertIsNone(self._contract.required_json(request), request)

    def test_request_shaped_top_level_answer_passes_and_is_shown_whole(self):
        result = {"cause": "retry sans clé", "correctif": "clé d'idempotence",
                  "risques": [f"r{index}" for index in range(9)], "evidence": ["pay.py:3"]}
        _, core = checks(self.ASKED, "final_verifier", [synthesis(result, "arena_synthesizer")],
                         methodology="arena")
        self.assertEqual(core, [])
        shown = session_synthesis.required_answer(self.ASKED, result)
        self.assertEqual(json.loads(shown), {key: result[key]
                                             for key in ("cause", "correctif", "risques")})

    def test_an_answer_missing_a_field_is_refused(self):
        _, core = checks(self.ASKED, "final_verifier", [synthesis(
            {"cause": "retry", "correctif": "clé"}, "arena_synthesizer")], methodology="arena")
        self.assertEqual([item["id"] for item in core], ["CORE-OUTPUT-FORMAT"])
