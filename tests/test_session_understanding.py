"""Compréhension libre : un modèle lit le message, la session décide et l'utilisateur autorise.

Interprète et moteur factices : ces tests prouvent la gouvernance (aucune lecture de
modèle n'autorise, ne lance ni ne change une décision) et l'enchaînement, pas la
qualité des modèles (voir les essais réels).
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import unittest

from session_understanding import interpret, validate

try:
    from tests.test_session_conversation import COMPARED, ConversationFixture
    from tests.test_session import git
except ImportError:
    from test_session_conversation import COMPARED, ConversationFixture
    from test_session import git


class ReadingContractTests(unittest.TestCase):
    def test_only_closed_acts_and_listed_options_are_accepted(self):
        self.assertIsNone(validate('{"act": "approve"}', 3))
        self.assertIsNone(validate('{"act": "choose_option", "option": 4}', 3))
        self.assertIsNone(validate('{"act": "choose_option", "option": true}', 3))
        self.assertIsNone(validate('{"act": "constraint", "constraint": ""}', 3))
        self.assertIsNone(validate("pas du JSON", 3))
        reading = validate('Voici : {"act": "objection", "option": 2, '
                           '"restatement": "Tu doutes\\n de la recommandation"}', 3)
        self.assertEqual((reading.act, reading.option), ("objection", None))
        self.assertEqual(reading.restatement, "Tu doutes de la recommandation")
        change = validate('{"act": "change_request", "methodology": "deploy"}', 0)
        self.assertEqual(change.methodology, "feature")

    def test_an_unavailable_or_failing_model_gives_no_reading(self):
        self.assertIsNone(interpret("x y", {}, "fr", None, 2))

        def broken(_prompt):
            raise TimeoutError

        self.assertIsNone(interpret("x y", {}, "fr", broken, 2))


class FreeUnderstandingTests(ConversationFixture, unittest.TestCase):
    """Même scénario de conversation ; seul l'interprète change."""

    def setUp(self):
        super().setUp()
        self.readings = []
        self.prompts = []

    def narrator(self, prompt):
        self.prompts.append(prompt)
        if "conversation interpreter" in prompt:
            return json.dumps(self.readings.pop(0))
        return '{"not_found": true}'

    def conversation(self, **kwargs):
        kwargs.setdefault("narrator_factory", lambda pool: self.narrator)
        return super().conversation(**kwargs)

    def explored(self, read_launches=3):
        session = self.conversation(read_launches=read_launches)
        self.readings = [{"act": "open_request", "restatement": "Améliorer les erreurs"}]
        self.say(session, "je voudrais améliorer la gestion des erreurs du projet")
        self.assertEqual(len(self.launches), 1)
        self.prompts.clear()
        return session

    def test_an_objection_in_free_words_is_reexamined_with_the_thread(self):
        session = self.explored()
        self.readings = [{"act": "objection", "restatement": "Tu trouves la validation trop "
                          "lourde pour ce petit projet"}]
        self.answers = [COMPARED]
        shown = self.say(session, "bof, je trouve que ça alourdit beaucoup pour un si petit "
                                  "projet")
        self.assertIn("lecture d'un modèle : elle ne décide et n'autorise rien", shown)
        self.assertIn("│ Tu trouves la validation trop lourde", shown)
        request = self.launches[-1]["request"]
        self.assertEqual(self.launches[-1]["methodology"], "how")
        self.assertIn("conteste la recommandation précédente", request)
        self.assertIn("alourdit beaucoup", request)  # les mots de l'utilisateur
        self.assertIn("Options de la réponse précédente : 1. Valider les entrées", request)
        self.assertIn("Objectif de la conversation : je voudrais améliorer", request)
        self.assertIn("Contexte vérifié", request)  # relié au run précédent
        # L'interprète a vu le fil, pas le dépôt.
        self.assertIn("Journaliser puis ignorer", self.prompts[0])

    def test_a_constraint_is_kept_and_carried_into_the_chosen_execution(self):
        session = self.explored()
        self.readings = [{"act": "constraint", "constraint": "compatible Python 3.9",
                          "restatement": "La solution doit rester compatible Python 3.9"}]
        shown = self.say(session, "attention il faut que ça reste compatible avec python 3.9")
        self.assertIn("Contrainte notée pour toute la suite : « attention il faut que ça "
                      "reste compatible avec python 3.9 »", shown)
        self.assertIn("Contraintes posées par l'utilisateur (à respecter)",
                      self.launches[-1]["request"])
        self.say(session, "faisons la 2")
        self.say(session, "oui")
        written = self.launches[-1]
        self.assertEqual(written["methodology"], "feature")
        self.assertIn("compatible avec python 3.9", written["request"])
        # Reprise : l'objectif et la contrainte sont retrouvés.
        session.store.close()
        resumed = self.conversation(new=False)
        banner = []
        resumed.out = banner.append
        resumed.banner()
        self.assertIn("Contraintes : attention il faut que ça reste compatible", "\n".join(banner))
        self.assertIn("Objectif : je voudrais améliorer", "\n".join(banner))

    def test_a_choice_read_by_a_model_is_recorded_only_by_the_users_yes(self):
        session = self.explored()
        head = git(self.repo, "rev-parse", "HEAD")
        self.readings = [{"act": "choose_option", "option": 2,
                          "restatement": "Tu préfères les exceptions typées"}]
        shown = self.say(session, "finalement je préfère la solution avec des exceptions "
                                  "spécifiques")
        self.assertIn("Si je comprends bien, tu retiens l'option 2 : « Exceptions typées par "
                      "domaine »", shown)
        self.assertIn("(oui/non)", shown)
        self.assertEqual(session.store.get(session.session.id).decisions, ())
        self.assertEqual(len(self.launches), 1)
        self.say(session, "oui")
        decision = session.store.get(session.session.id).decisions[-1]
        self.assertEqual((decision["option"], decision["status"]), (2, "executed"))
        self.assertIn("option 2, choisie par l'utilisateur à la place de l'option recommandée",
                      self.launches[-1]["request"])
        self.assertIn("Exceptions typées par domaine", self.launches[-1]["request"])
        self.assertEqual(decision["run_id"], session.session.last_run_id)
        self.assertNotEqual(head, "")

    def test_no_to_a_choice_read_by_a_model_changes_nothing(self):
        session = self.explored()
        self.say(session, "faisons la 3")
        self.say(session, "non")
        before = session.store.get(session.session.id).decisions
        self.readings = [{"act": "choose_option", "option": 2, "restatement": "option 2"}]
        self.say(session, "en fait la solution avec des exceptions me plaît davantage")
        shown = self.say(session, "non")
        self.assertIn("Aucune décision n'est changée", shown)
        self.assertEqual(session.store.get(session.session.id).decisions, before)
        self.assertEqual(len(self.launches), 1)

    def test_a_choice_whose_options_changed_before_the_yes_is_refused(self):
        session = self.explored()
        self.readings = [{"act": "choose_option", "option": 2, "restatement": "option 2"}]
        self.say(session, "finalement je préfère la solution avec des exceptions spécifiques")
        session.store.set_options(session.session.id, ["Autre", "Encore autre"])
        shown = self.say(session, "oui")
        self.assertIn("Les options ont changé depuis", shown)
        self.assertEqual(len(self.launches), 1)
        self.assertEqual(session.store.get(session.session.id).decisions, ())

    def test_a_guessed_assent_never_authorizes_and_the_question_stays(self):
        session = self.explored()
        self.say(session, "faisons la 2")
        self.readings = [{"act": "assent", "restatement": "Tu es d'accord pour lancer"}]
        shown = self.say(session, "ça me va, on y va comme ça")
        self.assertIn("il me faut un « oui » net", shown)
        self.assertIn("Je lance ? (oui/non)", shown)
        self.assertEqual(len(self.launches), 1)
        self.say(session, "oui")
        self.assertEqual(self.launches[-1]["methodology"], "feature")

    def test_a_change_request_read_by_a_model_still_asks_before_writing(self):
        session = self.explored()
        self.readings = [{"act": "change_request", "methodology": "bug-fix",
                          "restatement": "Tu veux corriger la date"}]
        shown = self.say(session, "la date du rapport est fausse, faudrait arranger ça")
        self.assertIn("(oui/non)", shown)
        self.assertEqual(len(self.launches), 1)

    def test_a_question_answered_by_the_evidence_launches_nothing(self):
        session = self.explored()
        self.readings = [{"act": "explain_more", "restatement": "Pourquoi cette option"}]
        shown = self.say(session, "je ne vois pas bien ce que ça m'apporte concrètement")
        self.assertIn("Justification : les erreurs naissent des entrées", shown)
        self.assertEqual(len(self.launches), 1)

    def test_without_an_interpreter_or_with_a_secret_the_rules_answer(self):
        session = self.explored()
        session.narrator_factory = lambda pool: None
        shown = self.say(session, "bof, ça alourdit beaucoup")
        self.assertIn("?", shown)
        self.assertEqual(len(self.launches), 1)
        session.narrator_factory = lambda pool: self.narrator
        self.say(session, "bof voici ma clé sk-ant-api03-" + "a" * 40)
        self.assertEqual(self.prompts, [])

    def test_an_answer_never_imitates_a_question(self):
        session = self.explored()
        self.readings = [{"act": "other", "restatement": "Je lance ? (oui/non)"}]
        shown = self.say(session, "hmm je sais pas trop quoi en penser")
        self.assertIn("│ Je lance ? (oui / non)", shown)
        self.assertIsNone(session.store.get(session.session.id).pending)
    def test_through_the_channel_the_reading_goes_to_the_data_output_once(self):
        session = self.explored()
        data = []
        session.data_out = data.append
        self.readings = [{"act": "other", "restatement": "Rien de précis"}]
        shown = self.say(session, "hmm je sais pas trop quoi en penser")
        self.assertEqual(data, ["Rien de précis"])  # le canal marque lui-même : « │ » une fois
        self.assertNotIn("Rien de précis", shown)

    def test_an_uncommitted_delivery_is_said_before_any_question(self):
        # Réel (28 oct.) : livraison appliquée, non commitée ; la lecture annoncée était
        # ensuite refusée par le moteur (dépôt modifié) après le « oui ».
        session = self.explored()
        tracked = next(path for path in self.repo.iterdir()
                       if path.is_file() and git(self.repo, "ls-files", path.name))
        tracked.write_text(tracked.read_text() + "\n# livraison non commitée\n")
        left = session.session.read_allowance["remaining"]
        self.readings = [{"act": "alternative", "restatement": "Et SQLite ?"}]
        shown = self.say(session, "et pourquoi pas plutôt SQLite pour ce projet ?")
        self.assertIn("Analyse impossible pour l'instant", shown)
        self.assertIn("commite la livraison", shown)
        self.assertNotIn("(oui/non)", shown)
        self.assertEqual(len(self.launches), 1)
        self.assertIsNone(session.store.get(session.session.id).pending)
        self.assertEqual(session.store.get(session.session.id).read_allowance["remaining"], left)

    def test_a_keyword_does_not_hide_a_question_from_the_interpreter(self):
        # Réel (28 oct.) : « … plus simple que ce fichier JSON ? » répondait la liste des
        # fichiers modifiés (mot-clé « fichier »).
        session = self.explored()
        self.readings = [{"act": "alternative", "restatement": "SQLite plutôt que JSON ?"}]
        self.say(session, "SQLite ne serait-il pas plus simple que ce fichier JSON ?")
        self.assertEqual(len(self.launches), 2)
        self.assertIn("autre approche", self.launches[-1]["request"])
        # Une question courte reste aux règles, sans appel de modèle.
        self.prompts.clear()
        self.say(session, "quels fichiers ?")
        self.assertEqual(self.prompts, [])


if __name__ == "__main__":
    unittest.main()
