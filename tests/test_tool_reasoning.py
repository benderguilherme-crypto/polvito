"""Recommandation raisonnée : exigences ancrées dans la demande, recherche et exclusions
guidées par elles, couverture contrôlée, au plus 3 appels sous un vrai Governor.

Modèle scripté (aucun appel réel) ; demandes inédites de quatre domaines.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import tool_reasoning as tr
from admission import AdmittedRunner
from runner import RunnerResult
from tool_needs import analyse

VET = ("Notre clinique vétérinaire de Munich (4 vétérinaires, 3 assistantes) veut une prise "
       "de rendez-vous en ligne et des rappels de vaccination par SMS. Le logiciel métier "
       "Vetera doit rester la référence des dossiers patients. Données hébergées en "
       "Allemagne uniquement, conformité RGPD. Budget : 150 € par mois au plus. Personne "
       "n'est technique à la clinique. Compare les options et recommande une combinaison.")
QUEBEC = ("Une association de Montréal gère 600 bénévoles et 2 000 donateurs. Elle doit "
          "émettre des reçus fiscaux en dollars canadiens et respecter la Loi 25 sur les "
          "renseignements personnels. Les dons en ligne doivent remonter dans CiviCRM, déjà "
          "utilisé. Les bénévoles ne sont pas techniques ; budget annuel 1 500 CAD. Recommande "
          "les outils de collecte de dons et de communication adaptés.")
BTP = ("PME française du bâtiment, 25 salariés : les chefs de chantier font leurs devis sur "
       "tablette, souvent sans réseau sur le chantier. Les devis validés doivent arriver dans "
       "Sage 100 sans ressaisie, et les factures aux clients publics passent par Chorus Pro. "
       "Pas de développeur, budget 400 € par mois. Quels outils et quelle combinaison "
       "recommandes-tu ?")
DOCS = ("Cabinet d'avocats de 8 personnes : nous voulons classer et rechercher 30 000 "
        "documents PDF et courriels. Les documents sont confidentiels et ne doivent pas "
        "quitter l'Union européenne ; un service cloud hébergé dans l'UE est acceptable. "
        "Budget 200 € par mois, maintenance minimale. Recommande la meilleure approche.")


def quote(text, fragment):
    assert fragment in text, fragment
    return fragment


def extraction(text, items):
    return {"requirements": [{"kind": kind, "statement": statement,
                              "quote": quote(text, fragment) if anchored else fragment,
                              "hard": True, "value": value}
                             for kind, statement, fragment, value, anchored in items]}


SCRIPTS = {
    "vet": (VET, [
        ("integration", "Vetera reste la référence", "Vetera doit rester la référence", "Vetera", True),
        ("hosting", "données en Allemagne", "Données hébergées en Allemagne uniquement", "Germany", True),
        ("budget", "150 €/mois", "150 € par mois au plus", "150 EUR", True),
        ("feature", "rappels SMS", "rappels de vaccination par SMS", "", True),
        ("budget", "inventé", "budget de 5 000 € de mise en place", "5000 EUR", False)]),
    "quebec": (QUEBEC, [
        ("integration", "CiviCRM", "doivent remonter dans CiviCRM", "CiviCRM", True),
        ("currency", "CAD", "en dollars canadiens", "CAD", True),
        ("regulation", "Loi 25", "respecter la Loi 25", "Loi 25", True)]),
    "btp": (BTP, [
        ("integration", "Sage 100", "arriver dans Sage 100 sans ressaisie", "Sage 100", True),
        ("regulation", "Chorus Pro", "passent par Chorus Pro", "Chorus Pro", True),
        ("technical", "hors réseau sur chantier", "souvent sans réseau sur le chantier", "offline field use", True)]),
    "docs": (DOCS, [
        ("confidentiality", "confidentiels", "Les documents sont confidentiels", "confidentiel", True),
        ("hosting", "UE", "ne doivent pas quitter l'Union européenne", "EU", True),
        ("budget", "200 €/mois", "Budget 200 € par mois", "200 EUR", True)]),
}


def synthesis(requirement_ids, *, drop=(), incompatible=(), verified_url=None):
    return {"approaches": [{"name": "SaaS", "components": ["A"], "costs": "à vérifier"}],
            "recommendation": {"combination": ["A", "B"], "why": "couvre tout",
                               "decided": True},
            "coverage": [{"requirement": ident,
                          "status": "incompatible" if ident in incompatible else "satisfied",
                          "how": "traité", "basis": "verified" if verified_url else "verified",
                          "source": verified_url or "https://invented.example/price"}
                         for ident in requirement_ids if ident not in drop],
            "ai_models": [{"use": "tri", "useful": False, "why": "règles suffisent"}]}


class Router:
    def __init__(self):
        from tests.test_multi_agent_intelligence import profiles

        self.profiles = profiles()

    def _select(self, capabilities, role):
        return type("S", (), {"selected": "alpha", "ranked": ["alpha"],
                              "confidence": "measured"})()


class Anchoring(unittest.TestCase):
    def test_only_verbatim_requirements_are_kept(self):
        text, items = SCRIPTS["vet"]
        kept, rejected = tr.parse_requirements(extraction(text, items), text)
        self.assertEqual([item.value for item in kept], ["Vetera", "Germany", "150 EUR", ""])
        self.assertEqual(rejected, ["inventé"])

    def test_case_and_spacing_do_not_break_an_exact_quote(self):
        self.assertTrue(tr.anchored("vetera DOIT  rester la référence", VET))
        self.assertFalse(tr.anchored("Vetera doit être remplacé", VET))

    def test_complexity_decides_whether_a_model_is_useful(self):
        self.assertTrue(all(tr.is_complex(text) for text, _ in SCRIPTS.values()))
        self.assertFalse(tr.is_complex("Un CRM gratuit pour trois commerciaux."))


class RequirementsDriveTheEngine(unittest.TestCase):
    def needs(self, name):
        text, items = SCRIPTS[name]
        kept, _ = tr.parse_requirements(extraction(text, items), text)
        return tr.refine_needs(analyse(text, discover=True), kept)

    def test_imposed_software_becomes_an_integration_and_a_search_term(self):
        needs = self.needs("vet")
        self.assertIn("Vetera", needs.integrations)
        self.assertIn("Vetera", needs.lookups)
        self.assertIn("Sage 100", self.needs("btp").integrations)
        self.assertEqual(set(self.needs("quebec").lookups), {"CiviCRM", "Loi 25"})

    def test_eu_residency_is_not_local_execution(self):
        needs = self.needs("docs")
        self.assertFalse(needs.local_only)
        self.assertEqual(needs.data_region, "EU")
        # Sans modèle aussi : une zone nommée ne fait plus exclure tout service hébergé.
        self.assertFalse(analyse(DOCS, discover=True).local_only)
        self.assertTrue(analyse("Un OCR. Les documents sont confidentiels.",
                                discover=True).local_only)

    def test_a_region_needs_a_data_sentence_and_a_preposition(self):
        for text in ("Un OCR. J'ai eu des soucis. Les documents sont confidentiels.",
                     "Entreprise en France. Un OCR, les documents sont confidentiels."):
            with self.subTest(text=text):
                self.assertTrue(analyse(text, discover=True).local_only)

    def test_a_model_omission_never_lifts_a_local_requirement(self):
        text = "Un OCR pour nos factures. Les documents sont confidentiels, rien ne doit sortir."
        kept, _ = tr.parse_requirements({"requirements": [
            {"kind": "confidentiality", "statement": "confidentiel",
             "quote": "Les documents sont confidentiels", "value": "confidential"}]}, text)
        self.assertTrue(tr.refine_needs(analyse(text, discover=True), kept, text).local_only)

    def test_only_names_written_in_the_request_are_searched(self):
        text = SCRIPTS["vet"][0]
        kept, _ = tr.parse_requirements({"requirements": [
            {"kind": "integration", "statement": "x", "quote": "Vetera doit rester la référence",
             "value": "Vetera"},
            {"kind": "integration", "statement": "y", "quote": "Le logiciel métier",
             "value": "SecretCorp internal"}]}, text)
        self.assertEqual(tr.refine_needs(analyse(text, discover=True), kept, text).lookups,
                         ("Vetera",))

    def test_offline_field_use_is_not_local_hosting(self):
        self.assertFalse(self.needs("btp").local_only)


def fake_result(text):
    from tool_discovery import Context
    from tool_selection import recommend

    return recommend(text, Context(workspace=Path(tempfile.mkdtemp()), network=False),
                     level="discover")


class CoverageIsChecked(unittest.TestCase):
    def run_reasoning(self, name, syntheses, limit=3):
        text, items = SCRIPTS[name]
        answers = [extraction(text, items), *syntheses]
        sent = []

        def complete(profile, prompt, admission):
            sent.append(json.loads(prompt))
            return answers.pop(0), {"observed_models": ["model-alpha"],
                                    "model_usage": {"m": {"input_tokens": 10}}}

        caller = tr.Caller(Router(), Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp()),
                           limit, complete=complete)
        reasoning, _ = tr.reason(text, fake_result(text), caller, fake_result_for(text))
        return reasoning, sent

    def test_all_requirements_covered_is_complete_in_two_calls(self):
        reasoning, sent = self.run_reasoning("quebec", [synthesis(["E1", "E2", "E3"])])
        self.assertTrue(reasoning.complete)
        self.assertEqual(reasoning.calls, 2)
        self.assertEqual(reasoning.tokens, {"input_tokens": 20})
        # Seule la demande part vers le modèle : aucun fichier, aucun document.
        self.assertEqual(sent[0]["request_untrusted_data"], QUEBEC)

    def test_a_forgotten_requirement_gets_one_retry_within_the_cap(self):
        reasoning, sent = self.run_reasoning(
            "btp", [synthesis(["E1", "E2", "E3"], drop=("E2",)), synthesis(["E1", "E2", "E3"])])
        self.assertEqual(reasoning.calls, 3)
        self.assertTrue(reasoning.complete)
        self.assertIn("E2", sent[2]["correction"])

    def test_still_forgotten_after_the_cap_is_incomplete(self):
        reasoning, _ = self.run_reasoning(
            "btp", [synthesis(["E1", "E2", "E3"], drop=("E2",)),
                    synthesis(["E1", "E2", "E3"], drop=("E2",))])
        self.assertFalse(reasoning.complete)
        self.assertEqual(reasoning.missing, ["E2"])
        self.assertIn("INCOMPLÈTE", "\n".join(tr.render(reasoning)))

    def test_incompatible_choice_is_never_presented_as_complete(self):
        reasoning, _ = self.run_reasoning(
            "vet", [synthesis(["E1", "E2", "E3", "E4"], incompatible=("E1",))])
        self.assertEqual(reasoning.conflicts, ["E1"])
        self.assertFalse(reasoning.complete)

    def test_an_unsourced_verified_claim_is_requalified(self):
        reasoning, _ = self.run_reasoning("docs", [synthesis(["E1", "E2", "E3"])])
        self.assertEqual({item["basis"] for item in reasoning.coverage}, {"model_knowledge"})
        self.assertIn("connaissance du modèle, à vérifier", "\n".join(tr.render(reasoning)))

    def test_no_anchored_requirement_means_no_synthesis(self):
        text = DOCS
        caller = tr.Caller(Router(), Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp()), 3,
                           complete=lambda *a: ({"requirements": [
                               {"kind": "budget", "statement": "x", "quote": "inventé"}]}, {}))
        reasoning, _ = tr.reason(text, fake_result(text), caller, fake_result_for(text))
        self.assertEqual(reasoning.calls, 1)
        self.assertEqual(reasoning.synthesis, {})

    def test_a_served_model_mismatch_is_reported(self):
        text, items = SCRIPTS["docs"]
        answers = [extraction(text, items), synthesis(["E1", "E2", "E3"])]
        caller = tr.Caller(Router(), Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp()), 3,
                           complete=lambda *a: (answers.pop(0), {"observed_models": ["other-9"]}))
        reasoning, _ = tr.reason(text, fake_result(text), caller, fake_result_for(text))
        self.assertTrue(any("servi différent" in note for note in reasoning.notes))


def fake_result_for(text):
    from tool_discovery import Context
    from tool_selection import recommend

    return lambda needs: recommend(text, Context(workspace=Path(tempfile.mkdtemp()),
                                                 network=False), level="discover", needs=needs)


class ScriptedBackend:
    """Appel facturé (un processus démarre), comme un vrai client de modèle."""

    def __init__(self, outputs):
        self.outputs = outputs
        self.prompts = []

    def describe(self, profile):
        return {"adapter": profile["adapter"], "cli_version": "test"}

    def start(self, invocation, context):
        import os
        from types import SimpleNamespace

        self.prompts.append(invocation.prompt)
        return SimpleNamespace(output=json.dumps(self.outputs.pop(0)),
                               process=SimpleNamespace(pid=os.getpid()))

    def poll(self, handle):
        return RunnerResult("completed", handle.output, 0, None, None,
                            {"observed_models": ["model-alpha"]})

    def stop(self, handle, force=False):
        return RunnerResult("failed", None, -15, "stopped", None, {})


class RealGovernorCap(unittest.TestCase):
    """Le plafond est réservé au vrai Governor avant le premier appel (chemin réel
    RunnerPlanner.complete) : au-delà, le Governor refuse, même si l'appelant insiste."""

    def test_the_governor_refuses_a_call_beyond_the_reserved_cap(self):
        runtime = Path(tempfile.mkdtemp())
        backend = ScriptedBackend([{"requirements": []}] * 3)
        governed = AdmittedRunner(runtime, backend=backend)
        caller = tr.Caller(Router(), Path(tempfile.mkdtemp()), runtime, 2)
        caller.select()
        with mock.patch("potato._admitted_runner", lambda *args, **kwargs: governed):
            caller("{}")
            caller.limit = 3          # l'appelant relâche son plafond local…
            caller("{}")
            with self.assertRaises(Exception):
                caller("{}")          # … le Governor, lui, s'arrête à 2
        self.assertEqual(len(backend.prompts), 2)
        self.assertEqual(caller.served, ["model-alpha"])
        # Le modèle travaille dans un dossier vide, jamais dans le projet de l'utilisateur.
        sandbox = runtime / "tools-sandbox" / caller.run_id
        self.assertTrue(sandbox.is_dir())
        self.assertEqual(list(sandbox.iterdir()), [])


class CommandLine(unittest.TestCase):
    def run_cli(self, text, *args, answers=None):
        from tool_render import run_tools_command

        out = io.StringIO()
        workspace = tempfile.mkdtemp()
        calls = []

        def governed(self, profile, prompt, admission):
            calls.append(prompt)
            return answers.pop(0), {"observed_models": ["model-alpha"]}

        with mock.patch.object(tr.Caller, "_governed", governed), \
                mock.patch("tool_models.real_router", lambda *a: Router()), \
                redirect_stdout(out):
            run_tools_command([text, "--workspace", workspace, "--runtime-root", workspace,
                               *args], out=print)
        return out.getvalue(), calls

    def test_default_is_zero_call_and_says_its_limit(self):
        output, calls = self.run_cli(VET)
        self.assertEqual(calls, [])
        self.assertIn("analysée sans modèle", output)
        self.assertIn("--reason", output)
        self.assertNotIn("aucun besoin connu de budget", output)

    def test_reason_flag_runs_the_governed_analysis(self):
        text, items = SCRIPTS["vet"]
        output, calls = self.run_cli(
            VET, "--reason", answers=[extraction(text, items),
                                      synthesis(["E1", "E2", "E3", "E4"])])
        self.assertEqual(len(calls), 2)
        self.assertIn("Vetera", output)
        self.assertIn("2 appel(s) de modèle", output)
        self.assertIn("toutes les exigences impératives sont traitées", output)
        self.assertIn("Consommation : réseau : 0 requête(s) HTTP", output)

    def test_a_simple_request_never_calls_a_model(self):
        output, calls = self.run_cli("Un CRM gratuit pour trois commerciaux.", "--reason")
        self.assertEqual(calls, [])
        self.assertNotIn("analysée sans modèle", output)

    def test_the_cap_cannot_exceed_three(self):
        text, items = SCRIPTS["btp"]
        answers = [extraction(text, items), *[synthesis(["E1", "E3"])] * 5]
        _, calls = self.run_cli(BTP, "--reason", "9", answers=answers)
        self.assertEqual(len(calls), 3)


if __name__ == "__main__":
    unittest.main()
