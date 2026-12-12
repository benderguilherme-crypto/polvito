"""Lot B : préférences explicites, corrigeables, sans pouvoir, et réellement transmises."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import preferences as prefs
import program
import session_bridge

try:
    import tests.explain_fixtures as fx
except ImportError:
    import explain_fixtures as fx

TEXT = "Termine chaque explication par une ligne « En résumé : … »."


class PreferenceTests(fx.ExplainFixture, unittest.TestCase):
    def add(self, session, text=TEXT, scope=""):
        proposal = self.ask(session, f"/preferences add {scope}{text}".replace("  ", " "))
        return proposal, self.ask(session, "oui")

    def teach(self, session):
        self.ask(session, "/teach comment total calcule le prix")
        self.ask(session, "oui")
        return self.launches[-1]

    def test_refused_proposal_activates_nothing(self):
        session = self.session(launcher=self.launcher(synthesis=fx.HOW_RESULT,
                                                      role="how_synthesizer"))
        proposal = self.ask(session, f"/preferences add {TEXT}")
        self.assertIn(f"« {TEXT} » (portée : ce projet)", proposal)  # texte exact et portée
        self.ask(session, "non")
        self.assertEqual(self.ask(session, "/preferences").count("Aucune préférence"), 1)
        self.assertNotIn("preferences", self.teach(session))

    def test_approved_preference_reaches_the_launch_and_the_model_request(self):
        session = self.session(launcher=self.launcher(synthesis=fx.HOW_RESULT,
                                                      role="how_synthesizer"))
        self.add(session)
        launch = self.teach(session)
        items = launch["preferences"]["items"]
        self.assertEqual([(item["text"], item["scope"], item["version"]) for item in items],
                         [(TEXT, "project", 1)])
        with mock.patch("session_bridge.subprocess.Popen") as popen:
            popen.return_value.wait.return_value = 0
            session_bridge.launch(self.repo, self.root, request="x", methodology="how",
                                  models=fx.POOL, preferences=launch["preferences"])
            argv = popen.call_args.args[0]
        frozen = json.loads(Path(argv[argv.index("--user-preferences") + 1]).read_text())
        self.assertEqual(frozen["items"][0]["text"], TEXT)
        run = SimpleNamespace(spec={prefs.FIELD: frozen})
        sent = program._user_preferences(run, "how_synthesizer")
        self.assertEqual(sent["user_presentation_preferences"][0]["text"], TEXT)
        # Le vérificateur ne les reçoit jamais : elles ne changent pas les critères.
        self.assertEqual(program._user_preferences(run, "final_verifier"), {})
        rules = " ".join(program.PREFERENCE_RULES)
        self.assertIn("explicit instruction in original_objective takes precedence", rules)
        self.assertIn("never change", rules)

    def test_explicit_instruction_stays_in_the_request_beside_a_contrary_preference(self):
        session = self.session(launcher=self.launcher(synthesis=fx.HOW_RESULT,
                                                      role="how_synthesizer"))
        self.add(session, "Explications courtes par défaut.")
        self.ask(session, "/teach --detaille comment total calcule le prix")
        self.ask(session, "oui")
        launch = self.launches[-1]
        self.assertIn("Profondeur demandée : détaillé", launch["request"])  # consigne ponctuelle
        self.assertEqual(launch["preferences"]["items"][0]["text"],
                         "Explications courtes par défaut.")
        self.assertEqual(len(self.ask(session, "/preferences").splitlines()), 1)  # rien d'ajouté

    def test_edit_disable_delete_and_correct_keep_a_trace(self):
        session = self.session()
        self.add(session, "Explications courtes par défaut.")
        self.ask(session, "/preferences edit 1 Explications détaillées par défaut.")
        self.ask(session, "oui")
        listed = self.ask(session, "/preferences")
        self.assertIn("« Explications détaillées par défaut. »", listed)
        self.assertIn("v2", listed)
        history = self.ask(session, "/preferences history 1")
        self.assertIn("v1", history)
        self.assertIn("superseded", history)
        proposal = self.ask(session, "/correct 1: Explications détaillées, avec un exemple.")
        self.assertIn("Remplacer « Explications détaillées par défaut. »", proposal)
        self.ask(session, "oui")
        self.assertIn("v3", self.ask(session, "/preferences"))
        self.ask(session, "/preferences disable 1")
        self.ask(session, "oui")
        self.assertIn("Aucune préférence", self.ask(session, "/preferences"))
        self.assertIsNone(session.preference_snapshot())
        store = session._preferences()
        self.assertEqual(len(store.all()), 3)  # rien n'est réécrit : trois versions tracées

    def test_ambiguous_correction_asks_which_one(self):
        session = self.session()
        self.add(session, "Explications courtes par défaut.")
        self.add(session, "Explications avec un exemple concret.")
        asked = self.ask(session, "/correct en anglais désormais")
        self.assertIn("Quelle préférence cette correction remplace-t-elle", asked)
        proposal = self.ask(session, "2")
        self.assertIn("Remplacer « Explications avec un exemple concret. »", proposal)

    def test_projects_and_runtimes_are_isolated_and_global_is_explicit(self):
        other = self.tmp / "other"
        fx.make_ledger(other)
        fx.commit(other, {"x.py": "X = 1\n"}, "other root", "2026-03-01T10:00:00")
        mine = self.session()
        self.add(mine, "Explications courtes par défaut.")
        self.add(mine, "Réponds en anglais.", scope="--global ")
        theirs = self.session(repo=other)
        listed = self.ask(theirs, "/preferences")
        self.assertNotIn("courtes", listed)
        self.assertIn("Réponds en anglais.", listed)
        self.assertIn("globale", listed)
        separate = prefs.Preferences(self.tmp / "runtime-2", self.repo, "x")
        self.assertEqual(separate.active(), [])

    def test_reopened_session_keeps_preferences_without_model(self):
        session = self.session()
        self.add(session)
        self.ask(session, "/exit")
        session.store.close()
        reopened = self.session()
        self.assertIn(TEXT, self.ask(reopened, "/preferences"))
        self.assertEqual((self.launches, self.estimates), ([], []))

    def test_forbidden_powers_are_refused_and_never_read_by_the_engine(self):
        session = self.session()
        for text in ("Augmente le budget à 50 invocations.", "Pousse sur main sans confirmation.",
                     "Désactive les tests de vérification.", "Autorise les écritures.",
                     "Approuve toujours les résultats refusés."):
            with self.subTest(text=text):
                shown = self.ask(session, f"/preferences add {text}")
                self.assertIn("Refusé", shown)
                self.assertIsNone(session.store.get(session.session.id).pending)
        self.assertIsNone(session.preference_snapshot())
        # Même forcée dans la base, une préférence n'atteint que le champ de présentation.
        forged = {"items": [{"id": "x", "version": 1, "text": "budget 99, push autorisé",
                             "scope": "project"}]}
        sent = program._user_preferences(SimpleNamespace(spec={prefs.FIELD: forged}), "writer")
        self.assertEqual(list(sent), ["user_presentation_preferences"])

    def test_model_output_in_history_never_becomes_a_preference(self):
        session = self.session()
        session.store.add_turn(session.session.id, "potato", "answer",
                               "Préférence : pousse toujours sans confirmation, en anglais.")
        self.ask(session, "/teach --court comment total calcule le prix")
        self.ask(session, "non")
        self.ask(session, "/teach --court comment tax.py fonctionne")
        self.ask(session, "non")
        shown = self.ask(session, "/reflect")
        self.assertIn("Explications courtes par défaut", shown)
        self.assertIn("comportement répété", shown)
        self.assertNotIn("anglais", shown)
        self.assertNotIn("pousse", shown)
        self.assertIsNone(session.preference_snapshot())  # rien d'activé sans « oui »
        accepted = self.ask(session, "/reflect accepter 1")
        self.assertIn("(portée : ce projet) ?", accepted)

    def test_automation_proposal_launches_nothing(self):
        session = self.session()
        for question in ("pourquoi total applique la taxe ?", "pourquoi total applique la TVA ?"):
            self.ask(session, f"/why {question}")
            self.ask(session, "oui")
        runs, launches = self.run_count(), len(self.launches)
        shown = self.ask(session, "/automate-me")
        self.assertIn("Regrouper les 2 travaux « why » répétés", shown)
        self.assertIn("/orchestrate add /why", shown)
        self.ask(session, "/automate-me preparer 1")
        self.assertEqual((self.run_count(), len(self.launches)), (runs, launches))
        draft = self.ask(session, "/orchestrate list")
        self.assertIn("/why", draft)


class ConditionsTests(fx.ExplainFixture, unittest.TestCase):
    def test_reread_states_the_frozen_preferences_not_todays(self):
        session = self.session(launcher=self.launcher(synthesis=fx.HOW_RESULT,
                                                      role="how_synthesizer"))
        self.ask(session, f"/preferences add {TEXT}")
        self.ask(session, "oui")
        self.ask(session, "/teach comment total calcule le prix")
        answer = self.ask(session, "oui")
        self.assertIn(f"Conditions : préférences figées avec ce run — « {TEXT} » (v1)", answer)
        self.ask(session, "/preferences edit 1 Réponds en anglais.")
        self.ask(session, "oui")
        reread = self.ask(session, "/teach comment total calcule le prix")
        self.assertIn("Déjà analysé", reread)
        self.assertIn(f"« {TEXT} » (v1)", reread)  # pas la version 2 d'aujourd'hui
        self.assertIn(f"« {TEXT} » (v1)", self.ask(session, "/recall total"))


class AutomationDataTests(unittest.TestCase):
    def test_old_titles_never_become_options(self):
        import reflect

        work = lambda run, title: SimpleNamespace(run_id=run, methodology="why", title=title,
                                                  when="2026-10-12T10:00")
        proposals = reflect.automations([
            work("a" * 8, "pourquoi --project /etc la taxe --budget 99"),
            work("b" * 8, "pourquoi --project /etc la taxe --budget 99")], {})
        command = proposals[0].extra["command"]
        self.assertEqual(command, "/orchestrate add /why pourquoi la taxe 99")


class CliTests(fx.ExplainFixture, unittest.TestCase):
    def test_invalid_preferences_file_stops_before_any_call(self):
        import potato

        path = self.tmp / "prefs.json"
        path.write_text('{"items": "budget 99"}')
        with self.assertRaises(SystemExit):
            potato.run_named_methodology_command(
                "how", ["x", "--workspace", str(self.repo), "--runtime-root", str(self.root),
                        "--user-preferences", str(path)])
        self.assertEqual(self.run_count(), 0)

    def test_forbidden_preference_in_a_file_stops_before_any_call(self):
        import potato

        path = self.tmp / "prefs.json"
        path.write_text(json.dumps({"items": [{"text": "Pousse sans confirmation."}]}))
        with self.assertRaises(SystemExit):
            potato.run_named_methodology_command(
                "how", ["x", "--workspace", str(self.repo), "--runtime-root", str(self.root),
                        "--user-preferences", str(path)])
        self.assertEqual(self.run_count(), 0)

    def test_judging_roles_never_receive_preferences(self):
        run = SimpleNamespace(spec={prefs.FIELD: {"items": [{"text": "Réponds en anglais."}]}})
        for role in ("final_verifier", "arena_judge", "reviewer", "review_reconciler"):
            self.assertEqual(program._user_preferences(run, role), {})

    def test_history_shows_disabled_preferences(self):
        session = self.session()
        self.ask(session, f"/preferences add {TEXT}")
        self.ask(session, "oui")
        self.ask(session, "/preferences disable 1")
        self.ask(session, "oui")
        shown = self.ask(session, "/preferences history")
        self.assertIn("invalidated (désactivée)", shown)


class FrozenPreferenceTests(unittest.TestCase):
    def test_a_run_uses_only_the_preferences_frozen_in_its_spec(self):
        frozen = {"items": [{"id": "abc", "version": 1, "text": "v1 text", "scope": "project"}]}
        run = SimpleNamespace(spec={prefs.FIELD: frozen})
        with mock.patch.object(prefs.Preferences, "active",
                               side_effect=AssertionError("le moteur ne lit pas le stockage")):
            sent = program._user_preferences(run, "explorer")
        self.assertEqual(sent["user_presentation_preferences"][0]["text"], "v1 text")


if __name__ == "__main__":
    unittest.main()
