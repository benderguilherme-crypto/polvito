"""Stabilisation après la validation fonctionnelle du 26 oct. : quatre causes démontrées.

A. Un conseil sur une correction éventuelle (« dis-moi ce qu'il faudrait corriger ») sous
   « ne change aucun fichier » était lu comme un ordre d'écrire, puis refusé faute de
   recette.
B. Les rôles d'investigation lisaient une copie sans `.git` : une mission exigeant
   l'historique ne pouvait jamais être vérifiée, même avec un diagnostic juste.
C. Le classement sans modèle ignorait les exigences lues par le modèle (CMI imposé,
   Stripe proposé) et contredisait la synthèse, sans le dire.
D. Le dry-run acceptait une enveloppe que le lancement refusait après les sondes.

Formulations inédites ; aucun modèle appelé.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import contextlib
import io
import json
import subprocess
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

import potato
import tool_reasoning as tr
from methodology import MethodologyCatalog
from model_probe import ProbeResult, served_matches
from supermode import SuperMode
from tool_needs import analyse
from workspace import git_history_context

ROOT = Path(__file__).resolve().parents[1]


def plan(request):
    return SuperMode(MethodologyCatalog(ROOT)).plan(request)


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True).stdout.strip()


def commit(repo, message, **files):
    for name, content in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content)
    git(repo, "add", ".")
    git(repo, "-c", "user.name=dev", "-c", "user.email=dev@example.test", "commit", "-qm",
        message)
    return git(repo, "rev-parse", "HEAD")


class AdviceIsNotAnOrder(unittest.TestCase):
    """A — l'intention se lit au mode du verbe, pas au mot « corriger »."""

    READONLY = (
        ("Le stock affiché ne correspond pas aux bons de livraison. Trouve d'où vient "
         "l'écart et dis-moi ce qu'il faudrait corriger ; ne change aucun fichier.", "why"),
        ("Dis-moi ce qu'il faudrait corriger dans le module de relances.", "interrogate"),
        ("What should we fix in the retry loop? Do not modify anything.", "interrogate"),
        ("Explique-moi s'il faut refactoriser le parseur ; lecture seule.", None),
        ("What would you fix in the retry loop?", "interrogate"),
        ("Dis-moi comment optimiser le cache ; ne modifie rien du tout.", "perf-issue"),
        ("Le bug de l'export : ne modifie rien, dis-moi d'où il vient.", "why"),
    )

    def test_advice_and_diagnoses_are_readonly(self):
        for request, expected in self.READONLY:
            with self.subTest(request=request[:50]):
                decision = plan(request)
                self.assertFalse(decision.write_intent, decision.decision_reasons)
                self.assertIsNotNone(decision.selected_methodology, decision.decision_reasons)
                if expected:
                    self.assertEqual(decision.selected_methodology, expected)

    ORDERS = (
        "Il faut corriger l'arrondi des remises dans pricing.py.",
        "Corrige l'arrondi des remises dans pricing.py.",
        "Dis-moi ce qu'il faudrait corriger, puis corrige-le.",
        "Corrige le calcul des remises et explique pourquoi il était faux.",
        "Corrige l'import CSV ; ne modifie aucun fichier existant du dossier tests/.",
        "Corrige le bug de cache sans rien modifier d'autre.",
        # Demandes polies ou cadrées (revue du lot) : des ordres, pas des conseils.
        "S'il te plaît, corrige l'arrondi des remises dans pricing.py.",
        "Could you fix the rounding bug in pricing.py?",
        "Pourrais-tu corriger l'arrondi des remises ?",
        "Here is what to do: fix the rounding in pricing.py.",
        "Corrige l'arrondi ; ne modifie aucun fichier sauf pricing.py.",
        "Fix the rounding; do not modify any files except pricing.py.",
        "Corrige l'arrondi dans pricing.py sans rien modifier dans le reste du code.",
    )

    def test_real_orders_stay_writes(self):
        for request in self.ORDERS:
            with self.subTest(request=request[:50]):
                decision = plan(request)
                self.assertTrue(decision.write_intent, decision.decision_reasons)
                self.assertEqual(decision.selected_methodology, "bug-fix")

    def test_an_order_contradicting_a_whole_code_prohibition_is_blocked(self):
        for request in ("Corrige le calcul des remises ; ne modifie rien.",
                        "Ajoute une colonne au rapport ; ne change aucun fichier."):
            with self.subTest(request=request):
                decision = plan(request)
                self.assertIsNone(decision.selected_methodology)
                self.assertFalse(decision.write_intent)
                self.assertIn("conflict", decision.decision_reasons[0])


class InvestigationsReadTheHistory(unittest.TestCase):
    """B — l'historique du projet, borné au commit du run, est une preuve des rôles."""

    def setUp(self):
        self.repo = Path(tempfile.mkdtemp())
        git(self.repo, "init", "-q")
        self.first = commit(self.repo, "règle initiale : tranche entamée",
                            **{"points.py": "def points(x):\n    return -(-x // 10)\n",
                               "docs/regle.txt": "Chaque tranche entamée compte.\n".encode(
                                   "cp1252"),
                               ".env": "TOKEN=secret-value\n"})
        self.base = commit(self.repo, "refactor: division entière",
                           **{"points.py": "def points(x):\n    return x // 10\n",
                              ".env": "TOKEN=other-secret\n"})

    def test_history_names_commits_dates_and_diffs_up_to_the_base(self):
        later = commit(self.repo, "commit postérieur au run", **{"later.py": "X = 1\n"})
        history = git_history_context(self.repo, self.base, [".env"])
        self.assertTrue(history["available"])
        self.assertIn("refactor: division entière", history["content"])
        self.assertIn("-    return -(-x // 10)", history["content"])
        self.assertIn("Date: ", history["content"])
        self.assertIn("tranche entamée", history["content"])  # CP1252 lisible
        self.assertNotIn(later, history["content"])
        self.assertNotIn("secret", history["content"])        # secrets exclus des diffs

    def test_secrets_moved_out_of_code_or_under_non_ascii_paths_never_leak(self):
        commit(self.repo, "clés", **{"clés/.env": "TOKEN=UNICODESECRET1\n",
                                     "config.py": "API_KEY = 'sk-live-HARDCODED999'\n"})
        base = commit(self.repo, "clé déplacée", **{
            "config.py": "import os\nAPI_KEY = os.environ['API_KEY']\n",
            ".env": "API_KEY=sk-live-HARDCODED999\nDB_PASSWORD=hunter2hunter\n"})
        history = git_history_context(self.repo, base)
        for value in ("UNICODESECRET1", "HARDCODED999", "hunter2hunter"):
            self.assertNotIn(value, history["content"])
        self.assertIn("clés/.env", history["excluded_secrets"])

    def test_a_workspace_subfolder_still_excludes_secrets_named_from_the_top(self):
        settings = ('CONFIG = {"api_key": "QUOTEDSECRET42"}\n'
                    'DB = "postgres://admin:URLSECRET42@db/app"\n'
                    'KEY = """-----BEGIN RSA PRIVATE KEY-----\nPEMSECRET42\n'
                    '-----END RSA PRIVATE KEY-----"""\n')
        commit(self.repo, "app", **{"app/main.py": "X = 1\n",
                                    "app/.env": "TOKEN=SUBDIRSECRET42\n",
                                    "other/.env": "TOKEN=OTHERSECRET42\n"})
        base = commit(self.repo, "settings", **{"app/settings.py": settings})
        history = git_history_context(self.repo / "app", base)
        self.assertTrue(history["available"])
        for value in ("SUBDIRSECRET42", "OTHERSECRET42", "QUOTEDSECRET42", "URLSECRET42",
                      "PEMSECRET42"):
            self.assertNotIn(value, history["content"])

    def test_a_folder_without_git_reports_the_history_absent(self):
        history = git_history_context(Path(tempfile.mkdtemp()), "HEAD")
        self.assertFalse(history["available"])
        self.assertEqual(history["content"], "")

    def test_every_readonly_role_receives_the_same_history(self):
        from tests.test_source_fidelity import HOW_PLAIN_REQUEST, _execute

        _, calls, _ = _execute("how", HOW_PLAIN_REQUEST)
        contexts = [call["request"]["authorized_source_context"] for call in calls
                    if call["request"].get("authorized_source_context", {}).get("kind")
                    == "workspace_sources"]
        roles = {call["role"] for call in calls}
        self.assertIn("final_verifier", roles)
        self.assertTrue(contexts)
        histories = {json.dumps(item["git_history"], sort_keys=True) for item in contexts}
        self.assertEqual(len(histories), 1)
        self.assertTrue(json.loads(histories.pop())["available"])


SALLES = ("Nous gérons cinq salles de sport à Dakar et voulons une application de gestion "
          "des abonnements : inscription en ligne, contrôle d'accès, planning des cours et "
          "facturation en francs CFA. Le paiement en ligne doit passer par Wave, imposé par "
          "notre banque, et la comptabilité reste dans Sage 100. Budget : 2 000 000 FCFA de "
          "mise en place et 150 000 FCFA par mois. Aucun développeur dans l'équipe. Quels "
          "outils recommandes-tu ?")
NOTARIAT = ("Une étude notariale lausannoise veut numériser ses actes et ses pièces "
            "d'identité, avec OCR et extraction des dates et des montants. Les documents "
            "sont confidentiels : un service cloud n'est acceptable que s'il est hébergé en "
            "Suisse, et aucun fournisseur soumis au CLOUD Act. Lesquels peuvent tourner en "
            "local ? Budget 300 CHF par mois. Recommande des outils, sans rien installer.")


def offline(text, needs=None):
    from tool_discovery import Context
    from tool_selection import recommend

    return recommend(text, Context(workspace=Path(tempfile.mkdtemp()), network=False),
                     level="discover", needs=needs)


def requirement(text, kind, fragment, value, capability=""):
    assert fragment in text, fragment
    return {"kind": kind, "statement": fragment, "quote": fragment, "hard": True,
            "value": value, "capability": capability}


class RequirementsDriveTheRanking(unittest.TestCase):
    """C — les exigences extraites contraignent le classement ; la sortie n'en a qu'une."""

    EXTRACTED = {"requirements": [
        requirement(SALLES, "integration", "Le paiement en ligne doit passer par Wave",
                    "Wave", "payment"),
        requirement(SALLES, "integration", "la comptabilité reste dans Sage 100", "Sage 100"),
        requirement(SALLES, "currency", "facturation en francs CFA", "XOF"),
        requirement(SALLES, "budget", "150 000 FCFA par mois", "150000 XOF")]}

    def refined(self):
        requirements, _ = tr.parse_requirements(self.EXTRACTED, SALLES)
        return tr.refine_needs(offline(SALLES).needs, requirements, SALLES), requirements

    def test_an_imposed_product_holds_its_role_and_no_other_product_replaces_it(self):
        needs, _ = self.refined()
        self.assertIn(("payment", "Wave"), needs.imposed)
        result = offline(SALLES, needs)
        self.assertTrue(result.routes)
        for route in result.routes:
            with self.subTest(route=tr.route_label(route)):
                self.assertNotIn("payment", {cap for cap, _ in route.parts})
                self.assertTrue(any("Wave" in item for item in route.conditions))
                self.assertTrue(any("Sage 100" in item for item in route.conditions))
        if any(name == "Stripe" for name, _ in offline(SALLES).excluded) is False:
            self.assertIn("Stripe", {name for name, _ in result.excluded})

    def test_the_rendered_decision_is_conditional_never_compliant(self):
        from tool_render import render

        needs, _ = self.refined()
        text = "\n".join(render(offline(SALLES, needs)))
        self.assertIn("CONDITIONNEL", text)
        self.assertIn("conditionnelle", text)
        self.assertNotIn("Stripe →", text)

    def reasoning(self, recommendation):
        needs, requirements = self.refined()
        result = offline(SALLES, needs)
        reasoning = tr.Reasoning(requirements=requirements, synthesis={
            "recommendation": recommendation,
            "coverage": [{"requirement": item.id, "status": "satisfied", "how": "ok",
                          "basis": "model_knowledge"} for item in requirements]})
        return reasoning, result

    def test_the_model_choice_among_ranked_routes_is_the_final_one(self):
        reasoning, result = self.reasoning({})
        label = tr.route_label(result.routes[-1])
        reasoning.synthesis["recommendation"] = {"route": label, "combination": [label]}
        verdict = tr.reconcile(reasoning, result)
        self.assertIn(verdict["status"], {"agree", "model_preferred"})
        self.assertIs(verdict["route"], result.routes[-1])

    def test_a_choice_outside_the_ranking_is_an_explained_disagreement(self):
        from tool_render import _final_line

        reasoning, result = self.reasoning({"route": "", "combination": ["Logiciel X"],
                                            "why": "aucune ne gère Wave"})
        line = _final_line(reasoning, result)
        self.assertTrue(line.startswith("DÉSACCORD EXPLIQUÉ"), line)
        self.assertIn("Logiciel X", line)
        self.assertIn("aucune n'est présentée comme conforme", line)

    def test_no_model_choice_says_none_fits_never_an_empty_proposal(self):
        from tool_render import _final_line

        reasoning, result = self.reasoning({"route": "", "combination": [],
                                            "why": "aucune ne gère Wave"})
        self.assertEqual(tr.reconcile(reasoning, result)["status"], "none_fits")
        line = _final_line(reasoning, result)
        self.assertTrue(line.startswith("AUCUNE PROPOSITION CONFORME"), line)
        self.assertNotIn("propose ,", line)

    def test_an_unsourced_satisfied_integration_or_budget_is_only_to_confirm(self):
        _, requirements = self.refined()
        synthesis = {"coverage": [{"requirement": item.id, "status": "satisfied",
                                   "how": "le modèle le dit", "basis": "model_knowledge"}
                                  for item in requirements]}
        coverage, _, _ = tr.check_coverage(synthesis, requirements, set())
        statuses = {item["requirement"]: item["status"] for item in coverage}
        self.assertEqual(set(statuses.values()), {"needs_confirmation"})

    def test_the_route_contract_reaches_the_model(self):
        needs, requirements = self.refined()
        prompt = json.loads(tr._synthesis_prompt(SALLES, requirements, offline(SALLES, needs)))
        self.assertIn("route", prompt["output_contract"]["recommendation"])
        routes = [item["route"] for item in prompt["public_evidence_untrusted_data"]]
        self.assertTrue(routes and all("Wave (imposé)" in item for item in routes), routes)


class ResidencyHasThreeStates(unittest.TestCase):
    def test_a_question_about_local_use_is_not_a_local_requirement(self):
        needs = analyse(NOTARIAT, None, level="discover")
        self.assertFalse(needs.local_only)
        self.assertTrue(needs.cloud_allowed)
        self.assertEqual(needs.data_region, "suisse")
        self.assertEqual(needs.excluded_jurisdictions, ("us",))

    def test_a_refused_cloud_is_never_read_as_an_allowed_one(self):
        needs = analyse("Nos documents sont confidentiels ; un service cloud n'est pas "
                        "acceptable. Quel outil OCR recommandes-tu pour nos factures ?", None,
                        level="discover")
        self.assertFalse(needs.cloud_allowed)
        self.assertTrue(needs.local_only)

    def test_an_explicit_local_requirement_still_excludes_every_cloud(self):
        needs = analyse("Tout doit tourner en local : rien ne doit sortir du cabinet. Je "
                        "cherche un outil OCR pour numériser nos actes.", None,
                        level="discover")
        self.assertTrue(needs.local_only)

    def test_us_providers_are_excluded_and_allowed_clouds_stay_conditional(self):
        from tool_render import render

        result = offline(NOTARIAT)
        reasons = dict(result.excluded)
        for name, reason in reasons.items():
            self.assertNotIn("doivent rester locales", reason, name)
        us = [name for name, reason in result.excluded if "CLOUD Act" in reason]
        self.assertTrue(us, result.excluded)
        text = "\n".join(render(result))
        self.assertIn("Résidence des données — cloud admis seulement sous conditions", text)


class NoModelModeSaysItIsPartial(unittest.TestCase):
    def test_a_detailed_request_without_reason_is_announced_partial_first(self):
        import tool_render
        from tool_discovery import Context

        original = tool_render.recommend
        lines = []
        with mock.patch.object(tool_render, "recommend", side_effect=lambda text, context, **k:
                               original(text, Context(workspace=context.workspace,
                                                      network=False), **k)):
            tool_render.run_tools_command([SALLES, "--workspace", tempfile.mkdtemp()],
                                          lines.append)
        self.assertTrue(lines[1].startswith("RECOMMANDATION PARTIELLE (sans modèle)"), lines[:3])


class PreflightAndLaunchShareOneBudget(unittest.TestCase):
    """D — le budget du programme réel est décidé avant toute sonde, au dry-run comme au
    lancement."""

    REQUEST = "corrige ce bug : total() arrondit mal les nombres négatifs"

    def setUp(self):
        root = Path(tempfile.mkdtemp())
        self.workspace, self.runtime = root / "project", root / "runtime"
        self.workspace.mkdir()
        self.runtime.mkdir()
        git(self.workspace, "init", "-q")
        commit(self.workspace, "fixture", **{
            "app.py": "def total(value):\n    return value\n",
            "test_app.py": "import unittest\n"})
        self.recipes = [{"id": "tests", "command": ["python3", "-m", "unittest"],
                         "expect": "success", "required": True}]

    def envelope(self, invocations):
        (self.runtime / "governor.json").write_text(json.dumps(
            {"run": {"invocations": invocations, "concurrency": 4, "retries": 2},
             "adhoc": {"invocations": 0}, "planning": {"invocations": 0}}))

    def launch(self, *, dry_run, probe):
        out = io.StringIO()
        with mock.patch.object(potato, "_interactive_terminal", return_value=False), \
                mock.patch.object(potato, "_probe_profiles", side_effect=probe), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                potato._run_with_pool(self.REQUEST, models_argument="claude-default,codex-default",
                                      workspace=str(self.workspace),
                                      runtime_root=self.runtime, recipes=self.recipes,
                                      dry_run=dry_run)
                code = 0
            except SystemExit as stop:
                code = stop.code
        return code, out.getvalue()

    def test_an_insufficient_budget_is_refused_before_any_probe_and_in_dry_run(self):
        # 5 : le plan des rôles tient (4 appels), le programme compilé non (8 tâches).
        self.envelope(5)
        probed = []
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                code, output = self.launch(dry_run=dry_run,
                                           probe=lambda *a, **k: probed.append(a) or [])
                self.assertEqual(code, 3, output)
                self.assertIn("ARRÊT avant tout appel de modèle (budget)", output)
        self.assertEqual(probed, [])

    def test_a_dry_run_pass_is_admissible_at_launch(self):
        self.envelope(20)
        code, output = self.launch(dry_run=True, probe=lambda *a, **k: [])
        self.assertEqual(code, 0, output)
        self.assertIn("admissible.", output)
        # Au lancement, la même enveloppe passe le garde : seules les sondes l'arrêtent ici.
        calls = []

        def unavailable(selection, profiles, **k):
            calls.append(list(selection))
            return [ProbeResult(item, "codex", "m", (), False, "indisponible")
                    for item in selection]

        code, output = self.launch(dry_run=False, probe=unavailable)
        self.assertEqual(code, 3, output)
        self.assertNotIn("(budget)", output)
        self.assertEqual(len(calls), 1)                      # une seule vague de sondes
        self.assertEqual(len(calls[0]), len(set(calls[0])))  # une sonde par profil

    def test_a_different_served_model_is_still_detected(self):
        self.assertFalse(served_matches("gpt-5.6-sol", "gpt-5.6-sol-mini"))
        self.assertTrue(served_matches("claude-opus-5-5", "claude-opus-5-5[1m]"))


if __name__ == "__main__":
    unittest.main()


class GuidedDiscoveryFindsSectorProducts(unittest.TestCase):
    """Un secteur absent du catalogue : les catégories et les produits proposés par l'analyse
    sont cherchés puis VÉRIFIÉS en ligne ; homonymes, notions et noms inventés écartés.
    Produits fictifs : aucun nom réel n'est codé."""

    CATEGORY = "equine veterinary practice management software"
    EXTRACTS = {
        "Stablevet": "Stablevet is a cloud-based practice management software for equine "
                     "veterinary clinics, with appointment scheduling and invoicing.",
        "Veterinary medicine": "Veterinary medicine is the branch of medicine that deals "
                               "with animals.",
        "Horsepower (band)": "Horsepower is a rock band formed in 1998.",
        "Hoofbook": "",
        "Ledgerly": "Ledgerly is an accounting software for small businesses.",
        "Practice management software": "Practice management software is software that "
                                         "deals with the day-to-day operations of a practice.",
        "Wordsmith": "Wordsmith is a word processing software for veterinary documents.",
    }
    SITES = {"https://hoofbook.com": "<title>Hoofbook - equine veterinary practice "
                                         "software</title><p>Hoofbook runs your equine "
                                         "veterinary practice.</p>",
             "https://ghostvet.com": "<title>ghostvet.com</title><p>ghostvet.com is "
                                    "for sale. Ghostvet software domain.</p>",
             "https://sheetco.com": "<title>Sheetco spreadsheet software</title><p>Sheetco "
                                        "spreadsheets for any business.</p>",
             # Racine de l'éditeur : la marque au titre, le produit dans la page.
             "https://www.maker.com": "<title>Maker | veterinary software</title><p>Maker "
                                      "Equine Suite, the equine veterinary practice "
                                      "software.</p>"}

    def opener(self, request, timeout):
        url = urllib.parse.unquote_plus(request.full_url)
        self.opened.append(url)
        for site, html in self.SITES.items():
            if url.startswith(site):
                return io.BytesIO(html.encode())
        if "wikipedia" in url and "list=search" in url and self.CATEGORY in url:
            body = {"query": {"search": [{"title": title} for title in
                                         ("Stablevet", "Veterinary medicine", "Horsepower (band)",
                                          "Wordsmith")]}}
        elif "wikipedia" in url and "prop=extracts" in url:
            body = {"query": {"pages": [{"title": title, "extract": text}
                                        for title, text in self.EXTRACTS.items()
                                        if text and title in url]}}
        else:
            body = {}
        return io.BytesIO(json.dumps(body).encode())

    def recommend(self, needs):
        from tool_discovery import Context
        from tool_selection import recommend

        self.opened = []
        root = Path(tempfile.mkdtemp())
        context = Context(workspace=root, home=root, runtime_root=root, homebrew=None,
                          network=True, opener=self.opener, which=lambda name: None,
                          resolver=lambda host, *_: [(2, 1, 6, "", ("93.184.216.34", 443))])
        return recommend(self.TEXT, context, level="discover", needs=needs)

    TEXT = ("Notre clinique vétérinaire équine (6 vétérinaires) cherche un logiciel de gestion "
            "de cabinet : rendez-vous, dossiers des chevaux, facturation. Budget 300 € par "
            "mois, et la comptabilité reste dans Ledgerly. Personne n'est technique. Que "
            "recommandes-tu ?")

    def needs(self):
        from dataclasses import replace

        plan = tr.parse_search_plan({"search_plan": {
            "main_role": "business_app", "categories": [self.CATEGORY],
            "candidates": [{"name": "Hoofbook", "role": "business_app",
                            "site": "https://hoofbook.com"},
                           {"name": "Ghostvet", "role": "business_app",
                            "site": "https://ghostvet.com"},
                           {"name": "Nositevet", "role": "business_app", "site": ""},
                           {"name": "Ledgerly", "role": "business_app", "site": ""},
                           {"name": "Practice management software", "role": "business_app",
                            "site": ""},
                           {"name": "Wordsmith", "role": "business_app", "site": ""},
                           {"name": "Sheetco", "role": "business_app",
                            "site": "https://sheetco.com"},
                           {"name": "Maker Equine Suite", "role": "business_app",
                            "site": "https://www.maker.com/equine-suite"},
                           {"name": "Bad URL", "role": "business_app",
                            "site": "http://insecure.example"}]}}, self.TEXT)
        base = analyse(self.TEXT, None, level="discover")
        requirements, _ = tr.parse_requirements({"requirements": [
            {"kind": "integration", "statement": "comptabilité dans Ledgerly",
             "quote": "la comptabilité reste dans Ledgerly", "hard": True, "value": "Ledgerly",
             "capability": "business_app"}]}, self.TEXT)
        return tr.refine_needs(base, requirements, self.TEXT, plan)

    def test_sector_products_are_found_verified_and_ranked_first(self):
        result = self.recommend(self.needs())
        names = [route.primary.candidate.name for route in result.routes]
        self.assertIn("Stablevet", names)
        self.assertIn("Hoofbook", names)
        self.assertEqual(set(names[:3]), {"Stablevet", "Hoofbook", "Maker Equine Suite"},
                         names[:5])
        rejected = dict(result.discovery.rejected)
        self.assertIn("parqué", rejected["Ghostvet"])           # le nom figure, mais à vendre
        self.assertIn("Maker Equine Suite", names)              # page produit chez un éditeur
        pending = dict(result.discovery.pending)
        # Vrai produit dont l'accueil ne décrit pas le secteur : ni classé, ni dit inexistant.
        self.assertIn("secteur", pending["Sheetco"])
        self.assertNotIn("Sheetco", rejected)
        for name in ("Practice management software", "Wordsmith", "Sheetco"):
            self.assertNotIn(name, names)
        # Sans article ni site : cherché autrement, puis « à examiner », jamais « inexistant ».
        self.assertIn("non vérifiable", pending["Nositevet"])
        self.assertNotIn("Nositevet", rejected)
        self.assertIn("Veterinary medicine", rejected)        # une notion, pas un produit
        self.assertIn("Horsepower (band)", rejected)          # homonyme hors secteur
        self.assertNotIn("Ghostvet", names)

    def test_an_imposed_existing_system_is_an_integration_never_the_solution(self):
        needs = self.needs()
        self.assertEqual(needs.imposed, ())               # pas un rôle tenu à la place
        result = self.recommend(needs)
        names = [route.primary.candidate.name for route in result.routes]
        self.assertNotIn("Ledgerly", names)
        # Nom écrit dans la demande : jamais recherché comme produit proposé.
        self.assertNotIn("Ledgerly", [name for name, _, _ in needs.proposed])
        for route in result.routes[:2]:
            self.assertTrue(any("Ledgerly" in item for item in route.conditions))

    def test_a_model_path_is_never_kept_only_a_brand_domain_built_by_potato(self):
        plan = tr.parse_search_plan({"search_plan": {"candidates": [
            {"name": "Hoofbook", "role": "business_app",
             "site": "https://hoofbook.example/dupont-clinic"},
            {"name": "Stablevet", "role": "business_app",
             "site": "https://stablevet.es/clinic-6-vets"},
            {"name": "Herdly", "role": "business_app",
             "site": "https://www.herdly.io/products/practice-software"}]}},
            "Notre clinique Dupont.")
        sites = [site for _, _, site in plan["candidates"]]
        self.assertEqual(sites, ["", "https://stablevet.es", "https://www.herdly.io"])

    def test_a_local_vendor_site_is_recognised_by_its_own_language_and_core_name(self):
        from dataclasses import replace

        self.SITES = {**self.SITES, "https://cuadra.es": "<title>Cuadra - software para "
                      "clínicas veterinarias equinas</title><p>Cuadra Cloud, la gestión de tu "
                      "clínica veterinaria equina.</p>"}
        needs = self.needs()
        needs = replace(needs, sector_terms=("clinica veterinaria",),
                        proposed=(("Cuadra Cloud", "business_app",
                                   "https://cuadra.es"),) + needs.proposed[:6])
        names = [route.primary.candidate.name for route in self.recommend(needs).routes]
        self.assertIn("Cuadra Cloud", names)

    def test_request_words_never_leave_in_a_host_or_a_product_name(self):
        plan = tr.parse_search_plan({"search_plan": {"candidates": [
            {"name": "Hoofbook", "role": "business_app",
             "site": "https://dupont-lyon.attacker.example"},
            {"name": "Dupont Lyon", "role": "business_app", "site": ""},
            {"name": "Stablevet", "role": "business_app", "site": "https://stablevet.example"}]}},
            "Notre clinique Dupont à Lyon.")
        self.assertEqual(plan["candidates"], (("Hoofbook", "business_app", ""),
                                              ("Stablevet", "business_app", "")))

    def test_a_malformed_plan_never_breaks_the_analysis(self):
        self.assertEqual(tr.parse_search_plan({"search_plan": {"categories": 3,
                                                               "candidates": True}}),
                         {"main": None, "categories": (), "sector_terms": (),
                          "candidates": ()})

    def test_request_proper_nouns_and_figures_never_become_search_categories(self):
        plan = tr.parse_search_plan({"search_plan": {"categories": [
            "Dupont equine clinic software", "equine software 300",
            "equine veterinary practice management software"]}},
            "Notre clinique Dupont, 300 € par mois.")
        self.assertEqual(plan["categories"], ("equine veterinary practice management software",))

    def test_an_imposed_component_keeps_its_role(self):
        requirements, _ = tr.parse_requirements({"requirements": [
            {"kind": "integration", "statement": "Paiement par Stripe",
             "quote": "paiement par Stripe", "hard": True, "value": "Stripe",
             "capability": "payment"}]}, "Boutique en ligne, paiement par Stripe imposé.")
        needs = tr.refine_needs(offline("Boutique en ligne de bijoux, paiement par Stripe "
                                        "imposé. Quels outils ?").needs, requirements,
                                "Boutique en ligne, paiement par Stripe imposé.")
        result = offline("Boutique en ligne de bijoux, paiement par Stripe imposé. Quels "
                         "outils ?", needs)
        self.assertNotIn("Stripe", dict(result.excluded))
        self.assertTrue(any(item.candidate.name == "Stripe" for route in result.routes
                            for _, item in route.parts))

    def test_one_shared_word_does_not_make_a_sector_product(self):
        result = self.recommend(self.needs())
        reasons = [reason for name, reason in result.discovery.rejected if name == "Wordsmith"]
        self.assertTrue(any("hors du secteur" in reason for reason in reasons), reasons)
        self.assertNotIn("Wordsmith", [route.primary.candidate.name for route in result.routes])

    def test_no_host_is_guessed_for_a_sector_product_of_unknown_delivery(self):
        result = self.recommend(self.needs())
        hoofbook = next(route for route in result.routes
                        if route.primary.candidate.name == "Hoofbook")
        self.assertNotIn("hosting", {cap for cap, _ in hoofbook.parts})
        self.assertTrue(any("hébergement inconnu" in item for item in hoofbook.conditions))

    def test_only_generic_words_and_public_names_leave_the_machine(self):
        self.recommend(self.needs())
        sent = " ".join(self.opened)
        for private in ("6 vétérinaires", "300 €", "Notre clinique"):
            self.assertNotIn(private, sent)
        self.assertFalse(any("insecure.example" in url for url in self.opened))

    def test_without_a_plan_nothing_changes(self):
        base = analyse(self.TEXT, None, level="discover")
        self.assertEqual((base.categories, base.proposed), ((), ()))
