"""Décisions de stratégie réellement produites, sans aucun appel de modèle.

Réel (1er nov., batterie de 15 demandes sur l'équipe anthropic + openai) : « aide-moi à
décider », « sur plusieurs jours » et « deux implémentations concurrentes » restaient sans
méthode. Un essai réel (run f8d8e621) a montré qu'avec deux modèles distincts, comparer des
solutions et les vérifier indépendamment est impossible : refus avant tout appel, motivé.
Ces tests figent les décisions, pas la présence des composants.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import unittest
from pathlib import Path

from methodology import MethodologyCatalog
from model_selection import plan_roles, model_identity
from supermode import SuperMode

ROOT = Path(__file__).resolve().parents[1]


def decide(request):
    return SuperMode(MethodologyCatalog(ROOT)).plan(request, selection_source="natural")


def profile(profile_id, model, *, review=True, structured=True, writer=False):
    capabilities = {"read_workspace": "validated",
                    "structured_output": "validated" if structured else "untested",
                    "review": "validated" if review else "untested",
                    "judge": "validated" if review else "untested"}
    capabilities.update({name: "validated" if writer else "rejected"
                         for name in ("write_isolated_workspace", "execute_commands",
                                      "write_code")})
    return {"id": profile_id, "adapter": f"cli-{model}", "model": model,
            "family": f"family-{model}", "auth_ref": f"auth-{profile_id}",
            "capabilities": capabilities,
            "options": {"available": True, "qualifications": {"architecture": 0.9}}}


# L'équipe réelle : un modèle sous deux profils (lecture, rédaction), un second modèle.
TEAM = {"opus": profile("opus", "opus"),
        "opus-writer": profile("opus-writer", "opus", review=False, structured=False,
                               writer=True),
        "sol": profile("sol", "sol", writer=True)}


class ExplicitStrategies(unittest.TestCase):
    def test_a_decision_between_options_is_an_independently_verified_comparison(self):
        decision = decide("Dois-je lancer mon cours en janvier ou en mars ? Aide-moi à décider.")
        self.assertEqual((decision.selected_methodology, decision.state), ("architect", "ready"))
        self.assertFalse(decision.write_intent)

    def test_a_multi_day_project_is_planned_in_verifiable_phases_first(self):
        decision = decide("Construis sur plusieurs jours une plateforme de cours avec paiement.")
        self.assertEqual(decision.selected_methodology, "multi-phase-plan")

    def test_explicitly_competing_approaches_are_an_arena_not_an_ambiguity(self):
        for request in ("Compare trois approches de cache pour l'API et recommande la meilleure.",
                        "Propose deux implémentations concurrentes de g et choisis la meilleure."):
            self.assertEqual(decide(request).selected_methodology, "arena", request)

    def test_web_research_is_never_forced_onto_a_repository_method(self):
        decision = decide("Fais une recherche sur les meilleures pratiques RGPD.")
        self.assertIsNone(decision.selected_methodology)
        self.assertIn(SuperMode.WEB_RESEARCH_REASON, decision.decision_reasons)

    def test_existing_decisions_are_unchanged(self):
        for request, expected in (
                ("Explique comment fonctionne la fonction f dans app.py.", "how"),
                ("Corrige le bug : f renvoie None quand x vaut 0.", "bug-fix"),
                ("Conçois l'architecture d'un service de paiement multi-tenant.", "architect"),
                ("Fais un audit complet du dépôt : sécurité, tests et performance.",
                 "interrogate"),
                ("Améliore ça.", None)):
            self.assertEqual(decide(request).selected_methodology, expected, request)


class TwoModelTeam(unittest.TestCase):
    """Réel (1er nov., run f8d8e621) : deux alternatives d'un même modèle ont convergé,
    le vérificateur indépendant a refusé, 9 appels pour rien. Avec deux modèles distincts,
    comparer des solutions ET les vérifier indépendamment est impossible : refus avant
    tout appel, avec le nombre de modèles et les options réelles."""

    def test_comparisons_need_three_models_and_say_so_before_any_call(self):
        from model_selection import SelectionError

        for methodology, task_type in (("architect", "architecture"),
                                       ("arena", "architecture")):
            with self.assertRaises(SelectionError) as refused:
                plan_roles(list(TEAM), TEAM, task_type=task_type, methodology=methodology)
            self.assertIn("il faut trois modèles distincts, ton pool en a 2",
                          str(refused.exception))

    def test_a_third_distinct_model_makes_the_independent_comparison_possible(self):
        team = {**TEAM, "grok": profile("grok", "grok")}
        plan = plan_roles(list(team), team, task_type="architecture", methodology="architect")
        producers = {model_identity(team[item]) for item in plan.producers}
        self.assertEqual(len(producers), 2)  # deux modèles différents en concurrence
        self.assertNotIn(model_identity(team[plan.verifier]), producers)


class UnconfirmedIdentityIsNotIndependence(unittest.TestCase):
    """Réel (2 nov.) : gpt-6.1-sol (auto-qualifié, « source du modèle servi : aucune »)
    et gpt-5.6-sol passent tous deux par Codex, dont « model: » n'est qu'un écho du
    client. Une arène les faisait proposer l'un contre l'autre, jugés par Opus."""

    def team(self, served):
        sol = profile("sol", "sol", writer=True)
        sol["family"] = "openai"
        sol["options"]["served_identity"] = "unconfirmed"
        newer = profile("auto-sol61", "sol61")
        newer["family"] = "openai"
        newer["options"].update({"auto_qualified": True, "qualifications": {},
                                 "auto_qualification": {"served_identity": served}})
        return {**TEAM, "sol": sol, "auto-sol61": newer}

    def test_two_unconfirmed_models_of_one_provider_never_compete_in_an_arena(self):
        from model_selection import SelectionError

        team = self.team("unconfirmed")
        with self.assertRaises(SelectionError) as refused:
            plan_roles(list(team), team, task_type="architecture", methodology="arena")
        self.assertIn("leur indépendance n'est pas démontrée", str(refused.exception))
        self.assertIn("auto-sol61, sol", str(refused.exception))

    def test_a_provider_confirmed_identity_makes_it_a_distinct_model(self):
        team = self.team("provider_confirmed")
        plan = plan_roles(list(team), team, task_type="architecture", methodology="arena")
        producers = {model_identity(team[item]) for item in plan.producers}
        self.assertEqual(len(producers), len(plan.producers))
        self.assertNotIn(model_identity(team[plan.judge]), producers)


if __name__ == "__main__":
    unittest.main()
