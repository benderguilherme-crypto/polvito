"""Plafond d'appels dit dans la conversation : annoncé, transmis, compté, jamais relevé.

Lanceur factice, mais governor réel : chaque lancement admet son run au plafond reçu,
facture ses contrôles de connexion puis ses appels, et s'arrête au refus du governor.
La session relit cette dépense au governor (comme en réel, via l'identifiant transmis).
"""

from __future__ import annotations

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import unittest

from governor import BudgetRefused, ResourceGovernor
from models import RunState

try:
    from tests.test_call_budget import spend
    from tests.test_session_conversation import COMPARED, ConversationFixture
    from tests.test_session import git
except ImportError:
    from test_call_budget import spend
    from test_session_conversation import COMPARED, ConversationFixture
    from test_session import git

OPENING = "je voudrais améliorer la gestion des erreurs du projet"


def envelope(budget, *, planned=4, conditional=2, holds=0, checks=2):
    """Pré-vol d'un « how » à deux modèles (réel, essai-orca) sous ce plafond."""
    return {"status": "compiled", "model_tasks": planned + conditional, "planned": planned,
            "conditional": conditional, "holds": holds, "droppable_repair": conditional,
            "connection_checks": checks, "run_limit": budget, "authorized": budget,
            "work_limit": budget - holds - checks}


class SessionBudgetTests(ConversationFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.answers = [COMPARED]
        self.billed = []      # appels facturés par lancement
        self.refusals = []    # refus du governor pendant un lancement
        self.prompts = []
        self.readings = []
        self.estimates = []
        self.work = 4          # appels de travail tentés par run (hors connexions)

    def narrator(self, prompt):
        self.prompts.append(prompt)
        if "conversation interpreter" in prompt:
            return json.dumps(self.readings.pop(0))
        return '{"not_found": true}'

    def estimate(self, command, request, *, budget, **_):
        self.estimates.append(budget)
        return envelope(budget)

    def launcher(self, final=RunState.FINISHED):
        def launch(*, request, methodology, models, base_commit=None, budget=None,
                   run_id=None, **_):
            self.launches.append({"request": request, "methodology": methodology,
                                  "budget": budget, "run_id": run_id})
            governor = ResourceGovernor(self.root)
            connections = f"{run_id}:connections"
            governor.admit_run(connections, [], invocation_limit=budget)
            spend(governor, connections, 2)
            governor.admit_run(run_id, [], invocation_limit=budget - 2)
            done = 0
            for _ in range(self.work):
                try:
                    spend(governor, run_id, 1)
                    done += 1
                except BudgetRefused as refusal:
                    self.refusals.append(str(refusal))
                    break
            self.billed.append(2 + done)
            spec = {"workflow": "program.v2c", "request": request,
                    "base_commit": git(self.repo, "rev-parse", "HEAD"),
                    "repository_path": str(self.repo),
                    "methodology_binding": {"execution_role": "readonly"},
                    "tasks": [{"id": "analyse", "kind": "agent_readonly", "objective": "o",
                               "depends_on": [], "required": True}]}
            run = self.store.create_program_run(spec, {}, run_id=run_id)
            self.store.set_run_state(run.id, RunState.RUNNING)
            self.store.set_run_state(run.id, final)
        return launch

    def conversation(self, **kwargs):
        kwargs.setdefault("narrator_factory", lambda pool: self.narrator)
        session = super().conversation(**kwargs)
        session.budget_estimator = self.estimate
        return session

    def test_a_full_journey_under_a_cap_of_six_never_spends_a_seventh_call(self):
        session = self.conversation()
        shown = self.say(session, "Tu as 6 appels au maximum, connexions comprises.")
        self.assertIn("Plafond noté : 6 appel(s) au maximum", shown)
        self.assertEqual(session.session.call_budget, {"limit": 6, "own": 0, "runs": []})

        # Exploration : le coût est dit avant le « oui », réparation non financée comprise.
        shown = self.say(session, OPENING)
        self.assertEqual(self.prompts, [])  # sous plafond, les règles suffisent : 0 appel
        self.assertIn("Plafond : 6 appel(s) restant(s) sur 6 ; ce lancement en engage 6 "
                      "(2 contrôle(s) de connexion, 4 appel(s) de modèle, 0 commande(s) de "
                      "vérification), au plus 6.", shown)
        self.assertIn("la réparation prévue en cas de refus du vérificateur (2 appels) ne "
                      "tient pas sous ce plafond", shown)
        self.assertIn("dis « budget 8 »", shown)
        self.assertIn("(oui/non)", shown)
        self.assertEqual(self.launches, [])
        self.say(session, "oui")
        self.assertEqual(len(self.launches), 1)
        launched = self.launches[0]
        self.assertEqual(launched["budget"], 6)  # jamais 47 ni 48
        self.assertEqual(ResourceGovernor(self.root).invocation_limit(launched["run_id"]), 4)
        self.assertEqual(self.billed, [6])
        self.assertEqual(session._calls_left(), 0)

        # Objection une fois le plafond atteint : aucun modèle ne lit, rien ne part.
        self.readings = [{"act": "objection", "restatement": "trop lourd"}]
        shown = self.say(session, "bof, ça alourdit beaucoup pour un si petit projet")
        self.assertEqual(self.prompts, [])
        self.assertEqual(len(self.launches), 1)
        self.assertNotIn("(oui/non)", shown)

        # Nouvelle autorisation : un relèvement est une question, et son « oui » seul
        # rouvre des appels (le total reste compté : 6 déjà dépensés sur 14).
        shown = self.say(session, "budget 14")
        self.assertIn("relever le plafond de 6 à 14 appels au total", shown)
        self.assertIn("(oui/non)", shown)
        self.assertEqual(session._calls_left(), 0)
        shown = self.say(session, "oui")
        self.assertIn("il en reste 8", shown)
        self.answers = [COMPARED]
        shown = self.say(session, "compare avec une autre solution")
        self.assertIn("ce lancement en engage 6", shown)
        self.assertIn("au plus 8", shown)
        self.say(session, "oui")
        self.assertEqual(self.launches[-1]["budget"], 8)
        self.assertEqual(sum(self.billed), 12)  # 6 + 6 : chacun sous son autorisation
        self.assertLessEqual(self.billed[-1], 8)

    def test_an_insufficient_cap_is_said_before_any_question_and_nothing_starts(self):
        session = self.conversation()
        self.say(session, "budget 5")
        shown = self.say(session, OPENING)
        self.assertIn("Ce lancement ne tient pas dans ton plafond (5 appel(s) restant(s) sur 5)",
                      shown)
        self.assertIn("au moins 6 appels (4 de modèle, 2 contrôle(s) de connexion",
                      shown)
        self.assertIn("dis « budget 6 »", shown)
        self.assertNotIn("(oui/non)", shown)
        self.assertIsNone(session.store.get(session.session.id).pending)
        self.assertEqual(self.launches, [])

    def test_a_refusal_unrelated_to_the_cap_is_not_called_a_budget_problem(self):
        session = self.conversation()
        self.say(session, "budget 12")
        session.budget_estimator = lambda *args, **kwargs: {
            "status": "refused", "code": "mission_prohibition_unresolved",
            "reason": "the mission forbids changing « x » but Potato cannot tell which files"}
        shown = self.say(session, OPENING)
        self.assertIn("Ce lancement serait refusé avant tout appel", shown)
        self.assertNotIn("ne tient pas dans ton plafond", shown)
        self.assertNotIn("(oui/non)", shown)
        self.assertEqual(self.launches, [])

    def test_the_governor_stops_a_run_at_the_transmitted_cap(self):
        # Le moteur tenterait plus (réparation, reprise) : le governor refuse au plafond.
        self.work = 9
        session = self.conversation()
        self.say(session, "pas plus de 6 appels")
        self.say(session, OPENING)
        self.say(session, "oui")
        self.assertEqual(self.billed, [6])
        self.assertEqual(len(self.refusals), 1)
        self.assertEqual(session._calls_left(), 0)

    def test_the_sessions_own_calls_are_counted_before_they_leave(self):
        # Lecture d'un message, réponse rédigée : un appel chacune, compté avant de partir.
        session = self.conversation()
        self.say(session, "budget 1")
        narrator = session._narrator(None)
        narrator("une lecture")
        self.assertEqual(len(self.prompts), 1)
        self.assertEqual(session.session.call_budget["own"], 1)
        self.assertEqual(session._calls_left(), 0)
        self.assertIsNone(session._narrator(None))  # plafond atteint : les règles répondent
        with self.assertRaises(RuntimeError):
            narrator("une lecture de trop")  # même un narrateur déjà obtenu s'arrête
        self.assertEqual(len(self.prompts), 1)

    def test_an_open_run_keeps_its_whole_share_until_it_is_closed(self):
        session = self.conversation()
        session.launcher = self.launcher(final=RunState.BLOCKED)
        self.say(session, "budget 10")
        self.say(session, OPENING)
        self.say(session, "oui")
        # 6 facturés, mais le run reste reprenable : sa limite entière reste engagée.
        self.assertEqual(self.billed, [6])
        self.assertEqual(session._calls_left(), 10 - 2 - 8)

    def test_modes_that_do_not_carry_the_cap_are_refused_under_it(self):
        session = self.conversation()
        self.say(session, "budget 6")
        shown = self.say(session, "/mission refonte complète du projet")
        self.assertIn("ne s'exécute pas encore sous ton plafond d'appels", shown)
        shown = self.say(session, "/swarm --write --budget 6 deux modules")
        self.assertIn("ne s'exécute pas encore sous ton plafond d'appels", shown)
        before = self.store.create_program_run(
            {"workflow": "program.v2c", "request": "r", "repository_path": str(self.repo),
             "base_commit": git(self.repo, "rev-parse", "HEAD"),
             "tasks": [{"id": "analyse", "kind": "agent_readonly", "objective": "o",
                        "depends_on": [], "required": True}]}, {})
        controls = []
        session.control = lambda command, run_id: controls.append((command, run_id))
        session._run_control("resume", before.id)
        self.assertEqual(controls, [])
        self.assertEqual(self.launches, [])

    def test_the_cap_is_removed_only_by_the_users_yes(self):
        session = self.conversation()
        self.say(session, "budget 6")
        shown = self.say(session, "budget libre")
        self.assertIn("Tu veux retirer le plafond d'appels ?", shown)
        self.assertIsNotNone(session.store.get(session.session.id).call_budget)
        self.say(session, "non")
        self.assertEqual(session.store.get(session.session.id).call_budget["limit"], 6)
        self.say(session, "budget libre")
        shown = self.say(session, "oui")
        self.assertIn("Plafond d'appels retiré", shown)
        self.assertIsNone(session.store.get(session.session.id).call_budget)

    def test_restating_a_lower_cap_never_reopens_spent_calls(self):
        # Sécurité (canal : c'est l'hôte qui écrit) : redire un plafond plus bas après
        # épuisement ne remet jamais le compteur à zéro ; un relèvement attend un « oui »,
        # que le canal n'accepte qu'avec le code personnel de l'utilisateur.
        session = self.conversation()
        self.say(session, "budget 6")
        self.say(session, OPENING)
        self.say(session, "oui")
        self.assertEqual(session._calls_left(), 0)
        self.say(session, "budget 2")
        self.assertEqual(session._calls_left(), 0)
        shown = self.say(session, "budget 50")
        self.assertEqual(session.store.get(session.session.id).pending["kind"],
                         "confirm_call_budget")
        from session_channel import FREE_ANSWER_KINDS
        self.assertNotIn("confirm_call_budget", FREE_ANSWER_KINDS)  # « oui » = code exigé
        self.assertEqual(session._calls_left(), 0)
        self.say(session, "compare avec une autre solution")  # la question tombe
        self.assertEqual(session.store.get(session.session.id).call_budget["limit"], 2)
        self.assertEqual(len(self.launches), 1)


if __name__ == "__main__":
    unittest.main()
