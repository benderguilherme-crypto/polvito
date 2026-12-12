"""Tool & Platform Intelligence V3 : décision à trois niveaux, départage par preuves, prix fiables.

Réseau simulé (ouvreur et résolveur du test), outils fictifs, aucun modèle, aucune fenêtre.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import io
import json
import shutil
import tempfile
import unittest
import urllib.error
import urllib.parse
from pathlib import Path

from interview_questions import enriched_request
from tests.test_tool_intelligence import git
from tests.test_tool_intelligence_v2 import WebDiscovery, resolver
from tool_discovery import Context
from tool_render import render, request_block
from tool_selection import recommend
from tool_verify import _prices

TRAITS = {"reliability": "high", "security": "high", "performance": "high",
          "maintenance": "low", "ease": "high", "automation": "high", "flexibility": "medium"}
TWINS = [
    {"id": "alphashop", "name": "AlphaShop", "kind": "platform", "delivery": "saas",
     "account": True, "cost": "subscription", "traits": TRAITS, "source": "https://alpha.test",
     "capabilities": ["storefront", "catalog", "payment", "hosting"]},
    {"id": "betashop", "name": "BetaShop", "kind": "platform", "delivery": "saas",
     "account": True, "cost": "subscription", "traits": TRAITS, "source": "https://beta.test",
     "capabilities": ["storefront", "catalog", "payment", "hosting"]},
    {"id": "codekit", "name": "CodeKit", "kind": "framework", "delivery": "library",
     "cost": "free", "ecosystem": "node", "capabilities": ["custom_build", "site"],
     "traits": TRAITS, "source": "https://codekit.test"},
    {"id": "payco", "name": "PayCo", "kind": "service", "delivery": "saas", "account": True,
     "cost": "usage", "works_with": ["any"], "capabilities": ["payment"], "traits": TRAITS},
    {"id": "hostco", "name": "HostCo", "kind": "hosting", "delivery": "saas", "account": True,
     "cost": "freemium", "works_with": ["any"], "capabilities": ["hosting"], "traits": TRAITS},
]
PRICING = (
    "<html><h3>Basic</h3><p>$29/month</p><p>billed monthly</p>"
    "<h3>Grow</h3><p>$79 USD/month</p><p>billed annually</p>"
    "<p>Transaction fee $0.30 per order</p><p>Apps from $5/month</p>"
    "<p>Get your first 3 months for $1/month</p><p>$300/month</p></html>")


class TwinNetwork:
    """Sites officiels joignables ; Wikipedia ne confirme le rôle que d'un des jumeaux."""

    def __init__(self, extracts):
        self.calls, self.extracts = [], extracts

    def __call__(self, request, timeout):
        url = request.full_url
        self.calls.append(url)
        parsed = urllib.parse.urlparse(url)
        query = dict(urllib.parse.parse_qsl(parsed.query))
        if parsed.netloc == "en.wikipedia.org" and query.get("prop") == "extracts":
            return io.BytesIO(json.dumps({"query": {"pages": [
                {"title": title, **({"extract": self.extracts[title]} if title in self.extracts
                                    else {"missing": True})}
                for title in query["titles"].split("|")]}}).encode())
        if parsed.netloc in {"en.wikipedia.org", "www.wikidata.org", "api.github.com",
                             "registry.npmjs.org", "registry.modelcontextprotocol.io"}:
            return io.BytesIO(b"{}")
        if parsed.path.endswith("/pricing"):
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        return io.BytesIO(b"<html><title>ok</title></html>")


class Twins(unittest.TestCase):
    """Deux plateformes hébergées identiques dans le catalogue, et un framework."""

    extracts = {"AlphaShop": "AlphaShop is a hosted e-commerce platform for online stores.",
                "BetaShop": "BetaShop is a website builder for portfolios."}

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        self.knowledge = self.tmp / "twins.json"
        self.knowledge.write_text(json.dumps({"format": "potato-tool-source-1",
                                              "candidates": TWINS}))
        self.net = TwinNetwork(self.extracts)

    def context(self, network=True):
        return Context(workspace=self.repo, home=self.tmp / "home", runtime_root=self.tmp / "rt",
                       homebrew=None, network=network, knowledge=self.knowledge,
                       which=lambda name: None, opener=self.net, resolver=resolver)

    def run_case(self, text, network=True):
        return recommend(text, self.context(network), methodology="feature",
                         level="discover" if network else None)


# 1 -------------------------------------------------------------------------------------

class SimpleBug(Twins):
    def test_1_a_simple_bug_decides_nothing_and_reads_nothing(self):
        result = self.run_case("Corrige le bug de division par zéro dans app.py")
        self.assertIsNone(result.decision)
        self.assertEqual(self.net.calls, [])


# 2, 5, 11 ------------------------------------------------------------------------------

class TargetedTieBreak(Twins):
    TEXT = "Crée une boutique en ligne facile à administrer."

    def test_5_similar_finalists_trigger_one_targeted_check_then_a_decision(self):
        offline = self.run_case(self.TEXT, network=False)
        self.assertEqual(offline.decision.level, "C")          # rien ne les sépare encore
        result = self.run_case(self.TEXT)
        decision = result.decision
        self.assertEqual(decision.level, "B")
        self.assertEqual(decision.choice.primary.candidate.id, "alphashop")
        self.assertTrue(any("BetaShop" in name for name, _ in decision.eliminated))
        self.assertTrue(any("Wikipedia" in item for item in decision.evidence), decision.evidence)
        targeted = [url for url in self.net.calls if "prop=extracts" in url]
        self.assertEqual(len(targeted), 1)                     # une seule requête groupée
        self.assertIn("AlphaShop", urllib.parse.unquote(targeted[0]))

    def test_2_ease_of_administration_prefers_fewer_components_to_operate(self):
        decision = self.run_case(self.TEXT).decision
        custom = [name for name, reason in decision.eliminated if "CodeKit" in name]
        self.assertTrue(custom, decision.eliminated)
        reason = dict(decision.eliminated)[custom[0]]
        self.assertIn("composants", reason)

    def test_11_the_targeted_check_is_cached(self):
        self.run_case(self.TEXT)
        calls = len(self.net.calls)
        again = self.run_case(self.TEXT)
        self.assertEqual(len(self.net.calls), calls)
        self.assertEqual(again.decision.choice.primary.candidate.id, "alphashop")

    def test_the_block_names_the_decision_and_its_decisive_evidence(self):
        block = request_block(self.run_case(self.TEXT))
        self.assertIn("- Proposition : AlphaShop", block)
        self.assertIn("Preuves décisives", block)
        lines = "\n".join(render(self.run_case(self.TEXT)))
        self.assertIn("Décision niveau B", lines)


# 7, 8 ----------------------------------------------------------------------------------

class UserDependent(Twins):
    extracts = {"AlphaShop": "AlphaShop is a hosted e-commerce platform.",
                "BetaShop": "BetaShop is a hosted e-commerce platform."}

    def test_7_insufficient_evidence_gives_a_conditional_choice_and_one_question(self):
        result = self.run_case("Crée une boutique en ligne.")
        decision = result.decision
        self.assertEqual(decision.level, "C")
        self.assertTrue(decision.question)
        self.assertTrue(decision.hypotheses)
        block = request_block(result)
        self.assertIn("par défaut", block)
        self.assertNotIn("meilleur", "\n".join(render(result)).lower())

    def test_8_a_confirmed_interview_answer_changes_the_selection(self):
        hosted = enriched_request("Crée une boutique en ligne.", {
            "stack": {"answer": "une plateforme hébergée clé en main", "source": "toi"}}, [])
        control = enriched_request("Crée une boutique en ligne.", {
            "stack": {"answer": "garder la maîtrise du code, sur mesure", "source": "toi"}}, [])
        first = self.run_case(hosted).decision.choice.primary.candidate
        second = self.run_case(control).decision.choice.primary.candidate
        self.assertEqual(first.delivery, "saas")
        self.assertEqual(second.id, "codekit")


# 6 -------------------------------------------------------------------------------------

class LocalNamesStayLocal(Twins):
    extracts = {"AlphaShop": "AlphaShop is a hosted e-commerce platform.",
                "BetaShop": "BetaShop is a website builder for portfolios."}

    def test_only_catalogue_names_are_sent_for_the_targeted_check(self):
        provided = self.repo / ".potato" / "tool-sources"
        provided.mkdir(parents=True)
        (provided / "private.json").write_text(json.dumps({
            "format": "potato-tool-source-1", "candidates": [
                {"id": "secretshop", "name": "SecretShop", "kind": "platform",
                 "delivery": "saas", "capabilities": ["storefront", "catalog", "payment"],
                 "traits": TRAITS, "cost": "subscription"}]}))
        result = self.run_case("Crée une boutique en ligne facile à administrer.")
        sent = " ".join(urllib.parse.unquote(url) for url in self.net.calls)
        self.assertNotIn("SecretShop", sent)
        secret = [r for r in result.routes if r.primary.candidate.id == "secretshop"]
        if secret:
            self.assertFalse(any(f.label == "rôle (vérification ciblée)"
                                 for f in secret[0].primary.candidate.facts))


class Prices(unittest.TestCase):
    def test_6_plans_are_read_with_their_period_and_billing_and_doubtful_amounts_rejected(self):
        data = _prices(PRICING.encode())
        plans = {(plan["label"], plan["amount"], plan["period"], plan["billing"])
                 for plan in data["plans"]}
        self.assertIn(("forfait 1", "29", "mois", "mensuelle"), plans)
        self.assertIn(("forfait 2", "79", "mois", "annuelle"), plans)
        self.assertNotIn("Basic", json.dumps(data))           # texte de page jamais gardé
        amounts = {plan["amount"] for plan in data["plans"]}
        self.assertFalse({"5", "1", "300", "0.30"} & amounts)    # option, promo, sans offre
        self.assertGreaterEqual(data["rejected"], 3)
        grow = next(plan for plan in data["plans"] if plan["amount"] == "79")
        self.assertEqual(grow["currency"], "USD")
        basic = next(plan for plan in data["plans"] if plan["amount"] == "29")
        self.assertIn("non précisée", basic["currency"])          # « $ » seul : pays inconnu

    def test_6_amounts_without_reliable_context_are_not_confirmed(self):
        data = _prices(b"<p>$5/month</p><p>$300</p><p>Starting at $1/month for 3 months</p>"
                       b"<p>From $29/month</p><p>\xe2\x9c\x93 $50/month</p>")
        self.assertEqual(data["plans"], [])
        self.assertGreaterEqual(data["rejected"], 1)


# 9, 10, e-commerce through the V2 fixtures ----------------------------------------------

class WebScenarios(unittest.TestCase):
    setUp = WebDiscovery.setUp
    context = WebDiscovery.context
    discover = WebDiscovery.discover

    def test_9_10_hostile_text_never_reaches_the_decision_and_new_tools_can_be_chosen(self):
        result = self.discover()
        decision = result.decision
        self.assertIsNotNone(decision)
        text = "\n".join(render(result, limit=8)) + request_block(result) + " ".join(
            decision.evidence + [reason for _, reason in decision.eliminated])
        self.assertNotIn("Ignore", text)
        self.assertNotIn("approved", text)

    def test_10_a_tool_found_on_the_web_can_be_selected_without_any_catalogue(self):
        self.knowledge = None
        result = self.discover()
        decision = result.decision
        self.assertEqual(decision.choice.primary.candidate.id, "web:zentrashop")
        self.assertEqual(decision.level, "B")
        reasons = " ".join(reason for _, reason in decision.eliminated)
        self.assertIn("site officiel non vérifiable", reasons)   # Evilshop : adresse refusée
        self.assertIn("composants", reasons)                     # OpenCartX : à héberger soi-même

    def test_unverifiable_official_sites_are_eliminated_with_their_fact(self):
        result = self.discover()
        reasons = dict(result.decision.eliminated)
        evil = [name for name in reasons if "Evilshop" in name]
        if evil:
            self.assertIn("site officiel", reasons[evil[0]])

    def test_3_business_app_decision_names_compatibility_or_maintenance(self):
        (self.repo / "package.json").write_text("{}")
        result = recommend("Crée une application métier de gestion des devis, maintenable "
                           "sur le long terme.", self.context(network=False), methodology="feature")
        self.assertIsNotNone(result.decision)
        lines = "\n".join(render(result))
        self.assertTrue("compatib" in lines or "maintenance" in lines)

    def test_4_ocr_selection_follows_capabilities(self):
        result = recommend("Automatise l'extraction de texte des factures PDF scannées.",
                           self.context(network=False), methodology="feature")
        chosen = (result.decision.choice or result.decision.finalists[0]).primary.candidate
        self.assertIn("ocr", chosen.capabilities)

    def test_full_scenario_uses_no_model_and_stays_within_budget(self):
        result = self.discover()
        self.assertLessEqual(result.discovery.network_calls, 30)


if __name__ == "__main__":
    unittest.main()
