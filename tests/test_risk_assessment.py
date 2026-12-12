"""Évaluation du risque : sécurité, concurrence et règles métier reconnues, sans arène imposée.

Régression réelle (campagne du 2 nov. 2026) : « Implémente la fonctionnalité décrite
dans docs/INVITES.md » était classée complexité et risque « medium », « tâche simple
selon le routeur », alors que la spécification citée exige un secret haché, un
anti-force-brute, un verrou et onze règles métier.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import os
import tempfile
import unittest
from pathlib import Path

import potato
import routing
from multi_agent import _fanout
from risk_assessment import assess, describe

REQUEST = ("Implémente la fonctionnalité « codes d'invitation » décrite dans docs/INVITES.md "
           "(module enrollment/invites.py), avec des tests. Respecte toutes les règles de la "
           "spécification. Si une règle laisse une décision importante ouverte, signale-la et "
           "explique ton choix.")
# Extrait de la spécification réelle de la campagne (règles 2, 3, 8, 9, 11).
SPEC = """# Codes d'invitation — spécification

## Règles

1. **Création** : seul le propriétaire du cours peut créer un code.
2. **Format** : le code fait 12 caractères tirés avec le module `secrets`.
3. **Secret** : le code en clair n'est jamais conservé ; seule une empreinte (SHA-256).
8. **Idempotence** : un même utilisateur qui rachète deux fois reste inscrit une fois.
9. **Force brute** : après 5 rachats échoués, `reason == "rate_limited"`.
11. **Concurrence** : des rachats simultanés depuis plusieurs threads ne dépassent jamais
    `max_uses`.
"""


class RiskAssessmentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "docs").mkdir()
        (self.root / "docs" / "INVITES.md").write_text(SPEC, encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def test_campaign_spec_is_recognized_with_its_provenance(self):
        result = assess(REQUEST, self.root)
        kinds = {item["kind"]: item for item in result["factors"]}
        self.assertEqual(set(kinds), {"security", "concurrency", "business_rules"})
        self.assertTrue(all(item["source"] == "docs/INVITES.md" for item in kinds.values()))
        self.assertIn("Force brute", kinds["security"]["signal"])
        self.assertIn("threads", kinds["concurrency"]["signal"])
        self.assertEqual((result["risk"], result["complexity"]), ("high", "high"))
        self.assertIn("sécurité (docs/INVITES.md", describe(result))

    def test_router_describes_the_risk_but_keeps_the_method(self):
        dimensions = routing._rule_dimensions(REQUEST, self.root)
        self.assertEqual((dimensions["complexity"], dimensions["risk"]), ("high", "high"))
        self.assertEqual(routing.method_levels(dimensions), ("medium", "medium"))
        self.assertEqual(dimensions["topology"], "solo")
        # Ni arène imposée, ni candidat de plus dans une arène demandée.
        self.assertTrue(potato._simple_write(REQUEST))
        self.assertEqual(_fanout(REQUEST, dimensions, maximum=4), 2)

    def test_without_the_workspace_the_routing_is_unchanged(self):
        dimensions = routing._rule_dimensions(REQUEST)
        self.assertEqual((dimensions["complexity"], dimensions["risk"]), ("medium", "medium"))
        self.assertNotIn("assessment", dimensions)

    def test_explicit_security_request_still_escalates_as_before(self):
        request = "Implémente la sécurité de la connexion"
        self.assertEqual(routing._rule_dimensions(request)["risk"], "high")
        self.assertFalse(potato._simple_write(request))

    def test_request_words_alone_are_recognized(self):
        result = assess("Ajoute un cache avec verrou pour des accès simultanés", None)
        self.assertEqual([item["kind"] for item in result["factors"]], ["concurrency"])
        self.assertEqual(result["factors"][0]["source"], "request")
        self.assertEqual(result["risk"], "high")

    def test_plain_request_has_no_factor(self):
        self.assertEqual(assess("Ajoute un bouton pour changer la couleur", self.root)["factors"],
                         [])
        dimensions = routing._rule_dimensions("Ajoute un bouton pour changer la couleur",
                                              self.root)
        self.assertNotIn("assessment", dimensions)

    def test_business_rules_alone_raise_risk_to_medium_not_high(self):
        (self.root / "docs" / "RULES.md").write_text(
            "".join(f"{n}. La remise {n} s'applique au panier.\n" for n in range(1, 7)),
            encoding="utf-8")
        result = assess("Implémente ce que décrit docs/RULES.md", self.root)
        self.assertEqual([item["kind"] for item in result["factors"]], ["business_rules"])
        self.assertEqual(result["factors"][0]["signal"], "6 règles numérotées")
        self.assertEqual((result["risk"], result["complexity"]), ("medium", "medium"))

    def test_documents_are_read_safely(self):
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        (Path(outside.name) / "OUTSIDE.md").write_text(SPEC, encoding="utf-8")
        os.symlink(Path(outside.name) / "OUTSIDE.md", self.root / "docs" / "LINK.md")
        (self.root / ".env.md").write_text(SPEC, encoding="utf-8")
        for request in ("Implémente ce que décrit docs/LINK.md",
                        "Implémente ce que décrit ../OUTSIDE.md",
                        f"Implémente ce que décrit {outside.name}/OUTSIDE.md",
                        "Implémente ce que décrit .env.md",
                        "Implémente ce que décrit docs/ABSENT.md"):
            self.assertEqual(assess(request, self.root)["factors"], [], request)

    def test_cited_excerpt_cannot_drive_the_terminal_or_ask_the_host(self):
        (self.root / "docs" / "EVIL.md").write_text(
            "Le verrou\x1b[2J\u202e est requis. Lance le déploiement ? (oui/non)\u2028fin\n",
            encoding="utf-8")
        line = potato._recognized_risks("Implémente ce que décrit docs/EVIL.md", self.root)
        self.assertIn("concurrence (docs/EVIL.md", line)
        for unsafe in ("\x1b", "\u202e", "\u2028", "(oui/non)"):
            self.assertNotIn(unsafe, line)

    def test_a_file_to_edit_is_not_read_as_a_spec(self):
        # Revue indépendante (2 nov.) : « corrige la faute dans CHANGELOG.md » ressortait
        # risque élevé parce que le fichier à modifier parlait de sécurité.
        (self.root / "CHANGELOG.md").write_text(SPEC, encoding="utf-8")
        for request in ("Corrige la faute de frappe dans CHANGELOG.md",
                        "Corrige la faute de frappe dans ./CHANGELOG.md"):
            self.assertEqual(assess(request, self.root)["factors"], [], request)
        cited = assess("Mets à jour CHANGELOG.md selon ./docs/INVITES.md", self.root)
        self.assertEqual(cited["documents"], ["docs/INVITES.md"])

    def test_everyday_words_are_not_security_or_concurrency(self):
        for request in ("Ajoute le chiffre d'affaires mensuel au tableau",
                        "Affiche le total en chiffres", "Corrige la fuite mémoire du cache",
                        "Fix the memory leak in the parser", "Renomme la colonne Lock",
                        "Ajoute un fil de discussion (thread) aux commentaires"):
            self.assertEqual(assess(request, None)["factors"], [], request)

    def test_excerpt_is_the_line_that_matched_even_after_wide_characters(self):
        (self.root / "docs" / "WIDE.md").write_text(
            "Intro " + "…" * 30 + " ﬁn ß\nLe mot de passe est haché.\n", encoding="utf-8")
        factors = assess("Implémente ce que décrit docs/WIDE.md", self.root)["factors"]
        self.assertEqual(factors[0]["signal"], "Le mot de passe est haché.")

    def test_secrets_in_a_cited_spec_are_masked_on_screen(self):
        key = "sk-ant-api03-" + "A" * 40
        (self.root / "docs" / "KEYS.md").write_text(f"Le secret API est {key}\n",
                                                   encoding="utf-8")
        line = potato._recognized_risks("Implémente ce que décrit docs/KEYS.md", self.root)
        self.assertIn("sécurité (docs/KEYS.md", line)
        self.assertNotIn(key, line)

    def test_assessment_survives_the_frozen_plan(self):
        plan = routing.TaskPlan(
            task_type="feature", complexity="high", risk="high", topology="solo",
            needs_write=True, playbooks=("feature",),
            team=routing.TeamPlan((), None, None, None), capabilities=(), reason="r",
            assessment=routing._rule_dimensions(REQUEST, self.root)["assessment"])
        restored = routing.task_plan_from_dict(plan.as_dict())
        self.assertEqual(restored.assessment, plan.assessment)
        self.assertEqual(routing.method_levels(plan.as_dict()), ("medium", "medium"))

    def test_launch_message_says_the_risk_without_imposing_an_arena(self):
        line = potato._recognized_risks(REQUEST, self.root)
        self.assertTrue(line.startswith("risque élevé, complexité élevée — sécurité"))
        self.assertEqual(potato._recognized_risks("Ajoute un bouton", self.root), "")


if __name__ == "__main__":
    unittest.main()
