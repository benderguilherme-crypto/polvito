"""Lot A : les réserves des enquêteurs survivent jusqu'à la réponse, ou la réponse est refusée.

Formes réelles (essai du 12 oct 2026, anonymisées) :
- why : raison « plausible » expliquant la décision 63a8a39 (2026-01-02) par checkout.py,
  apparu le 2026-01-04 ; l'enquêteur « history » l'avait signalé ;
- how : « print affiche 9.0 » présenté comme observé ; l'explorateur l'avait qualifié de
  calcul non exécuté.
Les contrôles portent sur les demandes réellement transmises et les états enregistrés.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import unittest

from models import RunState
from project_history import FIELD

try:
    import tests.test_multi_agent_intelligence as mai
except ImportError:
    import test_multi_agent_intelligence as mai

DECISION = "63a8a3983f85351d5c9f54c442cc872d202975a1"
LATER = "21764e6ae424f269ae91cde260975b490c9d6e0e"
SOURCES = {
    "revision": LATER,
    "commits": [{"sha": DECISION, "date": "2026-01-02T10:00:00-03:00"},
                {"sha": LATER, "date": "2026-01-04T10:00:00-03:00"}],
    "file_timeline": {
        "pricing.py": {"added_sha": "2c1b8a59c113bd9244591f72c124d43ac6c582a8",
                       "added_date": "2026-01-01T10:00:00-03:00"},
        "checkout.py": {"added_sha": LATER, "added_date": "2026-01-04T10:00:00-03:00"}},
}
HISTORY_INVESTIGATOR = {
    "facts": ["63a8a39 ajoute la remise dans price.py (2026-01-02)."],
    "hypotheses": [], "historical_reasons": ["[Direct, déclaration de l'auteur] marketing."],
    "plausible_reasons": ["[Inferred] unit_price était le seul point de calcul au 2026-01-02 ; "
                          "checkout.py n'apparaît que le 2026-01-04."],
    "unknowns": ["Aucune trace indépendante de la réunion."], "evidence": ["git"],
}
ANACHRONISTIC = {
    "plausible_reasons": [{"reason": "Placée dans unit_price pour un traitement uniforme du "
                                     "panier.", "explains_commit": DECISION,
                           "basis": ["pricing.py:4-7", "checkout.py:4-5"],
                           "kind": "deduction"}],
}
FIXED = {
    "plausible_reasons": [{"reason": "unit_price était le seul point de calcul existant à "
                                     "cette date.", "explains_commit": DECISION,
                           "basis": ["pricing.py:4-7"], "kind": "deduction"}],
}
WHY_BASE = {"established_facts": ["pricing.py:5-7 applique la remise."],
            "proven_historical_reasons": [{"reason": "Le message du commit affirme une demande "
                                                     "marketing.", "explains_commit": DECISION,
                                           "basis": [f"commit {DECISION}"],
                                           "kind": "attributed_statement"}],
            "hypotheses": [], "plausible_reasons": [], "unknowns": ["Aucune trace de la réunion."],
            "evidence": ["pricing.py:5-7"], "conclusion": "Remise de 10 % pour les fidèles.",
            "sources_consulted": ["git history: 4 commits"]}
HOW_EXECUTED = {"summary": "Le checkout additionne les prix unitaires.",
                "flow": [{"step": 4, "operation": "round(9.0, 2) conserve 9.0, que print "
                                                  "affiche 9.0.", "basis": "executed"}]}
HOW_THEORETICAL = {"summary": "Le checkout additionne les prix unitaires.",
                   "flow": [{"step": 4, "operation": "Calcul théorique, non exécuté : "
                                                     "round(9.0, 2) donne 9.0.",
                             "basis": "computed_by_reading"}]}
HOW_BASE = {"architecture": [], "contracts": [], "evidence": ["checkout.py:5"],
            "unknowns": [], "key_concepts": ["panier : liste d'articles (checkout.py:5)"]}


class Scripted(mai.MultiAgentBackend):
    """Rôles scénarisés : synthèse, puis l'unique correction ; le reste par défaut."""

    def __init__(self, outputs):
        super().__init__()
        self.outputs = outputs

    def start(self, invocation, context):
        request = self._request(invocation.prompt)
        role = request["role"]
        if role not in self.outputs:
            return super().start(invocation, context)
        self.calls.append({"role": role, "request": request, "prompt": invocation.prompt,
                           "profile": invocation.profile["id"]})
        payload = dict(self.outputs[role])
        destination = payload.pop("drop_all", None) or "unknowns"
        if "reservations_carried" not in payload:
            payload["reservations_carried"] = [
                {"id": item["id"], "kept_in": destination, "reason": "kept"}
                for item in request.get("upstream_reservations_untrusted_data", [])]
        return {"output": json.dumps(payload)}


class LotATests(unittest.TestCase):
    _compiled = mai.MultiAgentIntelligenceTests._compiled
    _run = mai.MultiAgentIntelligenceTests._run

    def execute(self, method, outputs, sources=None, budget=None):
        temporary, _, _, store, coordinator, compiled, backend = self._run(
            method, f"{method} question about this system", fanout=2,
            backend=Scripted(outputs), budget=budget)
        spec = dict(compiled.program_spec)
        if sources is not None:
            spec[FIELD] = sources
        with temporary, store:
            status = coordinator.start(spec)
            outcome = coordinator.outcome(status.run.id)
            events = [event.event_type for event in store.list_events(status.run.id)]
            reviews = [item.verdict.value for item in store.list_verifications(status.run.id)
                       if item.kind.value == "review"]
        return status, outcome, events, reviews, backend

    def requests(self, backend, role):
        return [call["request"] for call in backend.calls if call["role"] == role]

    def test_anachronism_is_refused_then_one_correction_is_approved(self):
        status, outcome, events, reviews, backend = self.execute("why", {
            "investigator": HISTORY_INVESTIGATOR,
            "causal_synthesizer": {**WHY_BASE, **ANACHRONISTIC},
            "repair_producer": {**WHY_BASE, **FIXED}}, sources=SOURCES)
        verifiers = self.requests(backend, "final_verifier")
        first = verifiers[0]["core_findings"]
        self.assertTrue(any(item["id"].startswith("CORE-CHRONOLOGY") for item in first))
        self.assertIn("checkout.py", json.dumps(first, ensure_ascii=False))
        self.assertIn("verification.core_findings_override", events)  # passed renversé
        repair = self.requests(backend, "repair_producer")
        self.assertEqual(len(repair), 1)  # une seule correction
        self.assertIn("CORE-CHRONOLOGY", json.dumps(repair[0], ensure_ascii=False))
        self.assertEqual(repair[0][FIELD]["file_timeline"]["checkout.py"]["added_sha"], LATER)
        self.assertEqual(reviews, ["failed", "passed"])  # premier verdict conservé
        self.assertEqual((status.run.state, outcome["result"]),
                         (RunState.FINISHED, "approved"))
        # La synthèse a reçu les réserves de l'enquêteur, identifiées.
        reserved = self.requests(backend, "causal_synthesizer")[0][
            "upstream_reservations_untrusted_data"]
        self.assertTrue(any("checkout.py n'apparaît que" in item["text"] for item in reserved))

    def test_second_refusal_ends_not_approved_without_another_attempt(self):
        status, outcome, _, reviews, backend = self.execute("why", {
            "investigator": HISTORY_INVESTIGATOR,
            "causal_synthesizer": {**WHY_BASE, **ANACHRONISTIC},
            "repair_producer": {**WHY_BASE, **ANACHRONISTIC}}, sources=SOURCES)
        self.assertEqual(len(self.requests(backend, "repair_producer")), 1)
        self.assertEqual(reviews, ["failed", "failed"])
        self.assertEqual(outcome["result"], "not_approved")
        self.assertNotEqual(status.run.state, RunState.FINISHED)

    def test_theoretical_value_presented_as_executed_is_refused(self):
        _, outcome, _, reviews, backend = self.execute("how", {
            "how_synthesizer": {**HOW_BASE, **HOW_EXECUTED},
            "repair_producer": {**HOW_BASE, **HOW_THEORETICAL}})
        first = self.requests(backend, "final_verifier")[0]["core_findings"]
        self.assertTrue(any(item["id"].startswith("CORE-EXECUTION") for item in first))
        self.assertEqual(reviews, ["failed", "passed"])
        self.assertEqual(outcome["result"], "approved")
        rules = " ".join(self.requests(backend, "how_synthesizer")[0]["rules"])
        self.assertIn("calcul théorique, non exécuté", rules)
        self.assertIn("evidence[].literal is an exact quote", rules)
        # La correction reçoit le contrat de la synthèse qu'elle corrige.
        repair = " ".join(self.requests(backend, "repair_producer")[0]["rules"])
        self.assertIn("execution_ref", repair)
        self.assertIn("key_concepts", repair)

    def test_wording_hint_reaches_the_verifier_without_overturning_its_verdict(self):
        wording = {"summary": "Le checkout additionne les prix unitaires.",
                   # Négation que la liste de mots ne reconnaît pas : indice, pas refus.
                   "flow": [{"step": 5, "operation": "La sortie de print, jamais observée "
                             "ici, serait 9.0."}]}
        _, outcome, events, reviews, backend = self.execute("how", {
            "how_synthesizer": {**HOW_BASE, **wording}})
        verifier = self.requests(backend, "final_verifier")[0]
        self.assertFalse([item for item in verifier.get("core_findings", [])
                          if item["severity"] == "blocking"])
        self.assertIn("CORE-EXECUTION-WORDING", " ".join(verifier["rules"]))
        self.assertNotIn("verification.core_findings_override", events)
        self.assertEqual((reviews, outcome["result"]), (["passed"], "approved"))

    def test_reservation_lost_in_synthesis_is_a_blocking_core_finding(self):
        _, outcome, _, _, backend = self.execute("why", {
            "investigator": HISTORY_INVESTIGATOR,
            "causal_synthesizer": {**WHY_BASE, "reservations_carried": []},
            "repair_producer": {**WHY_BASE, "reservations_carried": []}})
        found = self.requests(backend, "final_verifier")[0]["core_findings"]
        self.assertTrue(found)
        self.assertTrue(all(item["id"].startswith("CORE-RESERVATION") for item in found))
        self.assertEqual(outcome["result"], "not_approved")

    def test_reservation_kept_in_several_answer_fields_is_kept(self):
        """Forme réelle du 13 oct. (/how lié à une PR) : « kept_in »: "gotchas, unknowns".
        La réserve était conservée ; le noyau la déclarait perdue, sans recours."""
        import explanation_checks as checks

        expected = [{"id": "R4", "task": "explore-flow", "field": "unknowns", "index": 0,
                     "text": "Je n'ai rien exécuté."}]
        for kept_in in ("gotchas, unknowns", "gotchas; unknowns", ["gotchas", "unknowns"]):
            with self.subTest(kept_in=kept_in):
                self.assertEqual(checks.lost_reservations(
                    {"reservations_carried": [{"id": "R4", "kept_in": kept_in,
                                               "reason": "cas limites non exécutés"}]},
                    expected), [])
        for kept_in in ("unknowns, established_facts", "rejected, unknowns",
                        "gotchas, nowhere", ", ", []):
            with self.subTest(kept_in=kept_in):
                found = checks.lost_reservations(
                    {"reservations_carried": [{"id": "R4", "kept_in": kept_in,
                                               "reason": "x"}]}, expected)
                self.assertEqual([item["id"] for item in found], ["CORE-RESERVATION-R4"])

    def test_reservation_kept_at_a_cited_item_is_kept_only_if_the_item_exists(self):
        """Forme réelle du 28 oct. (conversation, how) : « kept_in »: "unknowns[U1]".
        La réserve était conservée à cet élément ; le noyau la déclarait perdue."""
        import explanation_checks as checks

        expected = [{"id": "R1", "task": "explore-architecture", "field": "unknowns",
                     "index": 0, "text": "Aucune preuve de concurrence."}]
        answer = {"unknowns": [{"id": "U1", "text": "Concurrence ?"}, "volume ?"],
                  "established_facts": ["un fait"]}

        def lost(kept_in):
            return checks.lost_reservations({**answer, "reservations_carried": [
                {"id": "R1", "kept_in": kept_in, "reason": "gardée"}]}, expected)

        for kept_in in ("unknowns[U1]", "unknowns[U1], unknowns[1]", "tradeoffs.gotchas[2]"):
            with self.subTest(kept_in=kept_in):
                self.assertEqual(lost(kept_in), [])
        # Élément inventé, ou hypothèse devenue fait : toujours perdue.
        for kept_in in ("unknowns[U9]", "unknowns[7]", "established_facts[0]",
                        "missing[U1]"):
            with self.subTest(kept_in=kept_in):
                self.assertEqual([item["id"] for item in lost(kept_in)],
                                 ["CORE-RESERVATION-R1"])

    def test_hypothesis_promoted_to_fact_is_not_kept(self):
        promoted = dict(WHY_BASE)  # chaque réserve « conservée »… en fait établi
        _, outcome, _, _, backend = self.execute("why", {
            "investigator": HISTORY_INVESTIGATOR,
            "causal_synthesizer": {**promoted, "drop_all": "established_facts"},
            "repair_producer": {**promoted, "drop_all": "established_facts"}})
        found = self.requests(backend, "final_verifier")[0]["core_findings"]
        self.assertTrue(any("plausible_reasons" in item["statement"] for item in found))
        self.assertEqual(outcome["result"], "not_approved")

    def test_envelope_counts_the_correction_before_any_call(self):
        temporary, _, _, store, _, compiled, _ = self._run("why", "why question", fanout=2)
        with temporary, store:
            tasks = compiled.program_spec["tasks"]
        conditional = [task["id"] for task in tasks if isinstance(task.get("activation"), dict)]
        self.assertEqual(conditional, ["candidate-repair", "final-verification-repair"])


class ExecutionClaimTests(unittest.TestCase):
    """Une exécution affirmée se prouve par une référence ; le vocabulaire n'est qu'un indice.

    Formes réelles du 12 oct : négations sans « pas » (« aucune sortie réelle n'a été
    observée »), puis « rien n'a été exécuté » dans le résumé de la correction — deux
    refus de /teach venus d'une liste de négations françaises.
    """

    def blocking(self, found):
        return [item for item in found if item["severity"] == "blocking"]

    def test_negations_and_theoretical_values_never_block_in_any_language(self):
        import explanation_checks as checks

        for sentence in (
                "Calcul théorique : aucune sortie réelle n’a été observée dans cette "
                "investigation.",
                "Par calcul déduit du code, rien n’a été exécuté et aucune sortie réelle n’est "
                "affirmée.",
                "Nothing was executed; no output was observed.",
                "Nenhuma saída foi observada: o valor 9.0 foi calculado lendo o código.",
                "Ninguna salida fue observada; el valor se dedujo leyendo el código.",
                "print recevrait 9.0 si le programme était exécuté.",
                "Le test n'a pas été lancé ; 9.0 est la valeur attendue par l'assertion."):
            with self.subTest(sentence=sentence):
                self.assertEqual(self.blocking(
                    checks.execution_claims({"summary": sentence}, set())), [])

    def test_wording_alone_is_a_hint_for_the_verifier_never_a_core_verdict(self):
        import explanation_checks as checks

        for sentence in ("round(9.0, 2) conserve 9.0, que print affiche 9.0.",
                         "Le test réussi confirme 9.0.", "main.py a affiché 9.0."):
            with self.subTest(sentence=sentence):
                found = checks.execution_claims({"flow": [{"explanation": sentence}]}, set())
                self.assertEqual([item["severity"] for item in found], ["observation"])
                self.assertTrue(found[0]["id"].startswith("CORE-EXECUTION-WORDING"))

    def test_declared_basis_decides_not_the_words(self):
        import explanation_checks as checks

        theoretical = {"flow": [{"explanation": "print affiche 9.0.",
                                 "basis": "computed_by_reading"}]}
        # Base théorique : jamais bloquant, mais l'indice reste remis au vérificateur.
        self.assertEqual([item["severity"] for item in
                          checks.execution_claims(theoretical, set())], ["observation"])
        for basis in ("executed", "Observed", "ran", "measured", "run output"):
            with self.subTest(basis=basis):
                claimed = {"flow": [{"explanation": "Valeur : 9.0.", "basis": basis}]}
                self.assertEqual([item["severity"] for item in
                                  checks.execution_claims(claimed, set())], ["blocking"])

    def test_execution_ref_must_name_a_command_of_this_run(self):
        import explanation_checks as checks

        cited = {"evidence": [{"supports": "9.0 affiché", "basis": "executed",
                               "execution_ref": "verif-1"}]}
        self.assertEqual(checks.execution_claims(cited, {"verif-1"}), [])
        invented = checks.execution_claims(cited, {"verif-2"})
        self.assertEqual([item["severity"] for item in invented], ["blocking"])
        self.assertIn("verif-1", invented[0]["statement"])
        self.assertEqual(len(self.blocking(checks.execution_claims(cited, set()))), 1)


class QuoteTests(unittest.TestCase):
    LINE = ["from pricing import unit_price", "", "",
            "def total(cart):", "    return round(sum(unit_price(item) for item in cart), 2)"]

    def read(self, path):
        return self.LINE if path == "checkout.py" else None

    def check(self, text):
        import explanation_checks as checks

        return checks.quote_mismatches({"flow": [text]}, self.read)

    def test_elided_form_claimed_as_exact_is_blocking(self):
        found = self.check("checkout.py:5 écrit exactement `round(sum(...), 2)`.")
        self.assertEqual([item["severity"] for item in found], ["blocking"])

    def test_real_false_exact_quote_from_the_correction_is_blocking(self):
        import explanation_checks as checks

        # Correction réelle du 12 oct (reservations_carried[].reason).
        result = {"reservations_carried": [{"id": "R6", "kept_in": "contracts", "reason":
                  "R6 : « `checkout.py:5` écrit exactement `round(sum(...), 2)` »."}]}
        found = checks.quote_mismatches(result, self.read)
        self.assertEqual([(item["severity"], "round(sum(...), 2)" in item["statement"])
                          for item in found], [("blocking", True)])

    def test_a_location_between_backticks_is_not_a_quote(self):
        self.assertEqual(self.check("Voir `checkout.py:4-5` et `pricing.py:5`, cité dans "
                                    "checkout.py:5."), [])

    def test_exactness_claimed_just_before_the_quote_is_blocking(self):
        found = self.check("Code exact de checkout.py:5. `round(sum(...), 2)`.")
        self.assertEqual([item["severity"] for item in found], ["blocking"])

    def test_elided_form_as_description_is_only_an_observation(self):
        found = self.check("À checkout.py:5, `round(sum(...), 2)` entoure la somme.")
        self.assertEqual([item["severity"] for item in found], ["observation"])

    def test_verbatim_quote_passes(self):
        self.assertEqual(self.check(
            "checkout.py:5 écrit exactement `round(sum(unit_price(item) for item in cart), "
            "2)`."), [])

    def test_structured_literal_is_checked_without_any_trigger_word(self):
        import explanation_checks as checks

        exact = {"evidence": [{"literal": "def total(cart):\n    return round(sum(unit_price("
                               "item) for item in cart), 2)", "location": "checkout.py:4-5"}]}
        self.assertEqual(checks.literal_mismatches(exact, self.read), [])
        elided = {"evidence": [{"literal": "return round(sum(...), 2)",
                                "location": "checkout.py:5"}]}
        found = checks.literal_mismatches(elided, self.read)
        self.assertEqual([item["severity"] for item in found], ["blocking"])
        # Forme réelle du 12 oct (essai A) : path + lines, sans « location ».
        split = {"evidence": [{"path": "checkout.py", "lines": "4-5", "claim": "total",
                               "literal": "def total(cart):\n    return round(sum(unit_price("
                                          "item) for item in cart), 2)"},
                              {"path": "checkout.py", "line": 5,
                               "literal": "    return round(sum(unit_price(item) for item in "
                                          "cart), 2)"}]}
        self.assertEqual(checks.literal_mismatches(split, self.read), [])
        wrong = {"evidence": [{"path": "checkout.py", "lines": [5], "literal": "qty * price"}]}
        self.assertEqual([item["severity"] for item in
                          checks.literal_mismatches(wrong, self.read)], ["blocking"])
        nowhere = {"evidence": [{"literal": "x = 1", "location": "absent.py:1"}]}
        self.assertEqual([item["severity"] for item in
                          checks.literal_mismatches(nowhere, self.read)], ["blocking"])


class CitationReadingTests(unittest.TestCase):
    """Un seul point de lecture des citations et de `basis` ; une forme non comprise est
    une erreur de contrat explicite, jamais une citation ou une exécution « fausse ».
    Les extraits viennent des sorties réelles conservées (essais du 12 oct)."""

    PRICING = ["from tax import TAX_RATE", "", "", "def line_total(item):",
               '    return item["qty"] * item["price"]', "", "",
               "def total_with_tax(cart):",
               "    subtotal = sum(line_total(item) for item in cart)",
               "    return round(subtotal * (1 + TAX_RATE), 2)"]

    def read(self, path):
        return self.PRICING if path == "pricing.py" else None

    def ids(self, found):
        return [(item["id"].rsplit("-", 1)[0], item["severity"]) for item in found]

    def test_every_real_citation_form_reads_to_the_same_location(self):
        import explanation_checks as checks

        literal = 'def line_total(item):\n    return item["qty"] * item["price"]'
        for form in ({"location": "pricing.py:4-5"},           # synthèse lot A
                     {"path": "pricing.py", "lines": "4-5"},   # essai A, synthèse
                     {"anchor": "pricing.py:4-5", "path": "pricing.py", "lines": "4-5"},
                     {"path": "pricing.py:4-5"},
                     {"path": "pricing.py", "lines": [4, 5]},
                     {"location": ["pricing.py:4-5"]}):
            with self.subTest(form=form):
                self.assertEqual(checks.citation_locations(form)[1], None)
                self.assertEqual(checks.literal_mismatches(
                    {"evidence": [{**form, "literal": literal}]}, self.read), [])

    def test_hidden_directory_paths_are_read_like_any_other(self):
        import explanation_checks as checks

        # Forme réelle du 13 oct. (lot 2, run fe2f4ab0) : citation exacte refusée comme
        # « forme non reconnue » parce que le chemin commence par un point.
        workflow = ["on: [push]", "jobs:", "  t:", "    steps:",
                    "      - run: python -m unittest -v"]
        literal = {"literal": "      - run: python -m unittest -v",
                   "location": ".github/workflows/ci.yml:5-5"}
        read = {".github/workflows/ci.yml": workflow}.get
        self.assertEqual(checks.citation_locations(literal),
                         ([(".github/workflows/ci.yml", 5, 5)], None))
        self.assertEqual(checks.literal_mismatches({"evidence": [literal]}, read), [])
        self.assertEqual(checks._locations("../secret.py:1 .potato/verification.json:2"),
                         [(".potato/verification.json", 2, 2)])

    def test_unknown_form_is_a_contract_error_not_a_false_citation(self):
        import explanation_checks as checks

        for form in ({"file": "pricing.py", "start_line": 4}, {"path": "pricing.py"},
                     {"path": "pricing.py", "lines": "L4"}, {"location": "pricing.py"}):
            with self.subTest(form=form):
                found = checks.literal_mismatches(
                    {"evidence": [{**form, "literal": "def line_total(item):"}]}, self.read)
                self.assertEqual(self.ids(found), [("CORE-CONTRACT-CITATION", "blocking")])
                self.assertIn("pas un constat de citation fausse", found[0]["statement"])

    def test_real_errors_stay_refused(self):
        import explanation_checks as checks

        # Abrégé dans une citation exacte, fichier absent : citations démontrées fausses.
        for item in ({"path": "pricing.py", "lines": "5", "literal": "qty * price"},
                     {"location": "absent.py:1", "literal": "x = 1"}):
            with self.subTest(item=item):
                self.assertEqual(self.ids(checks.literal_mismatches({"evidence": [item]},
                                                                    self.read)),
                                 [("CORE-LITERAL", "blocking")])
        # Prose « exacte » abrégée : toujours bloquante.
        found = checks.quote_mismatches(
            {"summary": "pricing.py:10 écrit exactement `round(..., 2)`."}, self.read)
        self.assertEqual([item["severity"] for item in found], ["blocking"])

    def test_a_short_code_span_does_not_shift_quote_pairing(self):
        import explanation_checks as checks

        # Correction réelle (essai lot B) : l'appariement décalé prenait
        # « , tandis que … littéralement » pour un extrait faux et exact.
        lines = ["def line_value(item):", '    return item["qty"] * item["price"]', "", "",
                 "def stock_value(items):", "    return sum(line_value(item) for item in items)"]
        summary = ("stock.py:6 applique `line_value` aux éléments et les agrège avec `sum`, "
                   'tandis que stock.py:2 calcule littéralement `item["qty"] * item["price"]`.')
        self.assertEqual(checks.quote_mismatches(
            {"summary": summary}, lambda path: lines if path == "stock.py" else None), [])

    def test_basis_is_read_once_prose_is_a_contract_error(self):
        import explanation_checks as checks

        # unknowns[].basis réel (essai lot A) : une justification, pas une exécution.
        prose = {"unknowns": [{"question": "La validation est-elle faite en amont ?",
                               "basis": "Aucune validation n’est visible dans "
                                        "`checkout.py:4-5` ou `pricing.py:4-7`."}]}
        found = checks.execution_claims(prose, set())
        self.assertEqual(self.ids(found), [("CORE-CONTRACT-BASIS", "blocking")])
        self.assertIn("pas un constat d'exécution", found[0]["statement"])
        for basis, expected in (("computed_by_reading", []), ("Calcul théorique", []),
                                (["pricing.py:5", "a1b2c3d"], []),
                                ("pricing.py:4-5, a1b2c3d", []),
                                ("executed", [("CORE-EXECUTION-REF", "blocking")])):
            with self.subTest(basis=basis):
                record = {"flow": [{"explanation": "Valeur : 13.8.", "basis": basis}]}
                self.assertEqual(self.ids(checks.execution_claims(record, set())), expected)
        self.assertEqual(checks.basis_status("Calcul théorique"), "not_executed")


if __name__ == "__main__":
    unittest.main()
