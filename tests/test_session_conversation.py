"""Conversation continue : consulter, objecter, comparer, choisir, autoriser, exécuter, reprendre.

Scénario simulé (lanceur et réponses du moteur factices) : il prouve l'enchaînement et
la gouvernance de la session, pas la qualité des modèles (voir les essais réels).
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import unittest
from unittest import mock

from models import RunState
from session import PotatoSession
from session_intent import classify

try:
    from tests.test_session import POOL, SessionFixture, git
except ImportError:
    from test_session import POOL, SessionFixture, git

FIRST = {"main_label": "Décision", "conclusion": "Valider les entrées à la frontière",
         "points": [{"label": "Justification", "text": "les erreurs naissent des entrées"},
                    {"label": "Alternative", "text": "Exceptions typées par domaine"},
                    {"label": "Alternative", "text": "Journaliser puis ignorer"}],
         "open_questions": [], "readable": True, "verifier_verdict": "passed", "reviews": []}
COMPARED = {"main_label": "Décision", "conclusion": "Exceptions typées par domaine",
            "points": [{"label": "Compromis", "text": "plus de code, erreurs explicites"},
                       {"label": "Alternative", "text": "Valider les entrées à la frontière"}],
            "open_questions": [], "readable": True, "verifier_verdict": "passed",
            "reviews": []}


class ConversationFixture(SessionFixture):
    def setUp(self):
        super().setUp()
        self.commit_delivery()
        # Vérification officielle déclarée : une écriture peut être proposée.
        (self.repo / ".potato").mkdir(exist_ok=True)
        (self.repo / ".potato" / "verification.json").write_text(
            '{"version": "potato-verification-1", "recipes": [{"id": "tests", '
            '"expect": "success", "command": ["python3", "-c", "pass"]}]}')
        git(self.repo, "add", ".potato/verification.json")
        git(self.repo, "commit", "-qm", "verification")
        self.answers = [FIRST, COMPARED]

    def launcher(self, final=RunState.FINISHED):
        def launch(*, request, methodology, models, base_commit=None, **_):
            self.launches.append({"request": request, "methodology": methodology,
                                  "models": models})
            writes = methodology in {"feature", "bug-fix", "refactoring"}
            spec = {"workflow": "program.v2c", "request": request,
                    "base_commit": git(self.repo, "rev-parse", "HEAD"),
                    "repository_path": str(self.repo),
                    "methodology_binding": {"execution_role": "writer" if writes
                                            else "readonly"},
                    "tasks": [{"id": "implement" if writes else "analyse",
                               "kind": "writer" if writes else "agent_readonly",
                               "objective": "o", "depends_on": [], "required": True}]}
            run = self.store.create_program_run(spec, {})
            self.store.set_run_state(run.id, RunState.RUNNING)
            self.store.set_run_state(run.id, final)
        return launch

    def frozen_answer(self, *_args):
        return dict(self.answers[0])

    def conversation(self, **kwargs):
        session = PotatoSession(
            self.repo, self.root, new=kwargs.pop("new", True), models=POOL,
            out=self.output.append, read=lambda _prompt: "/exit", launcher=self.launcher(),
            control=lambda command, run_id: None,
            pool_resolver=self.resolve_pool, **{"narrator_factory": lambda pool: None, **kwargs})
        self.addCleanup(session.store.close)
        return session

    def say(self, session, message):
        with mock.patch("session_synthesis.read", side_effect=self.frozen_answer), \
                mock.patch("run_overview.build", return_value={"result": "approved"}):
            return self.ask(session, message)


class ConversationTests(ConversationFixture, unittest.TestCase):
    def test_six_turns_keep_context_decisions_and_authorizations(self):
        session = self.conversation(read_launches=2)
        head = git(self.repo, "rev-parse", "HEAD")

        # 1. Exploration : le moteur répond (lecture), sans commande ni « oui ».
        shown = self.say(session, "Potato, je voudrais améliorer la gestion des erreurs "
                                  "de ce projet")
        self.assertEqual([item["methodology"] for item in self.launches], ["how"])
        self.assertIn("l'un analyse et l'autre vérifie", shown)  # deux modèles : dit tel quel
        self.assertIn("Lecture lancée sur ton autorisation d'avance (reste 1)", shown)
        self.assertIn("RÉPONSE VÉRIFIÉE", shown)
        self.assertIn("1. (recommandée) Valider les entrées à la frontière", shown)
        self.assertIn("3. Journaliser puis ignorer", shown)
        self.assertIn("gestion des erreurs", self.launches[0]["request"])

        # 2. Objection : réponse depuis les preuves du run, aucun lancement.
        self.say(session, "pourquoi recommandes-tu cette méthode ?")
        self.assertEqual(len(self.launches), 1)

        # 3. Comparaison : en lecture, reliée au run précédent (deux modèles : how).
        self.answers = [COMPARED]
        shown = self.say(session, "compare avec une autre solution")
        self.assertEqual(self.launches[-1]["methodology"], "how")
        self.assertIn("compare-les explicitement", self.launches[-1]["request"])
        self.assertIn("Contexte vérifié", self.launches[-1]["request"])
        self.assertIn("reste 0", shown)
        self.assertEqual(session.session.options,
                         ("Exceptions typées par domaine", "Valider les entrées à la frontière"))

        # 4. Choix, puis changement d'avis : rien ne s'exécute avant le « oui ».
        shown = self.say(session, "d'accord, faisons la deuxième")
        self.assertIn("Décision notée : option 2", shown)
        self.assertIn("(oui/non)", shown)
        self.assertEqual(len(self.launches), 2)
        self.say(session, "non, je prends l'option 1")
        statuses = [item["status"] for item in session.session.decisions]
        self.assertEqual(statuses, ["superseded", "active"])
        self.assertEqual(len(self.launches), 2)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)

        # 5. Autorisation explicite : exécution de l'option retenue, et d'elle seule.
        self.say(session, "oui")
        self.assertEqual(len(self.launches), 3)
        written = self.launches[-1]
        self.assertEqual(written["methodology"], "feature")
        self.assertIn("option 1, choisie par l'utilisateur : Exceptions typées par domaine",
                      written["request"])
        decision = session.session.decisions[-1]
        self.assertEqual(decision["status"], "executed")
        self.assertEqual(decision["scope"]["models"], POOL.split(","))
        self.assertTrue(decision["scope"]["writes"])
        self.assertEqual(decision["run_id"], session.session.last_run_id)

        # 6. Discussion du résultat : pas de nouvelle mission.
        self.say(session, "qu'est-ce qui reste à faire ?")
        self.assertEqual(len(self.launches), 3)

        # Reprise : décisions et état réels, aucune autorisation implicite.
        session.store.close()
        resumed = self.conversation(new=False)
        banner = []
        resumed.out = banner.append
        resumed.banner()
        text = "\n".join(banner)
        self.assertIn("Décision : option 1 (exécutée", text)
        self.assertIsNone(resumed.session.pending)
        # Une autorisation d'avance ne survit pas à la fermeture (comme un « oui »).
        self.assertIsNone(resumed.session.read_allowance)

    def test_without_allowance_every_reading_asks_and_writes_always_ask(self):
        session = self.conversation()
        shown = self.say(session, "je voudrais améliorer la gestion des erreurs du projet")
        self.assertIn("(oui/non)", shown)
        self.assertEqual(self.launches, [])
        self.say(session, "oui")
        self.assertEqual([item["methodology"] for item in self.launches], ["how"])
        # Une écriture ne consomme jamais l'autorisation de lecture.
        session.store.close()
        allowed = self.conversation(new=False, read_launches=5)
        shown = self.say(allowed, "faisons la 2")
        self.assertIn("(oui/non)", shown)
        self.assertEqual(len(self.launches), 1)
        self.assertEqual(allowed.session.read_allowance["remaining"], 5)

    def test_a_blocked_execution_is_never_recorded_as_executed(self):
        session = self.conversation(read_launches=1)
        self.say(session, "je voudrais améliorer la gestion des erreurs du projet")
        shown = self.say(session, "faisons la 2")
        self.assertIn("à la place de l'option recommandée", shown)
        session.launcher = self.launcher(RunState.BLOCKED)
        self.say(session, "oui")
        decision = session.store.get(session.session.id).decisions[-1]
        self.assertEqual(decision["status"], "failed")
        self.assertTrue(decision["run_id"])
        # Une nouvelle tentative reste possible : la même option, un nouveau « oui ».
        self.assertIn("(oui/non)", self.say(session, "faisons la 2"))

    def test_a_superseded_option_is_never_launched(self):
        session = self.conversation(read_launches=1)
        self.say(session, "je voudrais améliorer la gestion des erreurs du projet")
        self.say(session, "faisons la 3")
        pending = dict(session.store.get(session.session.id).pending)
        self.say(session, "je prends la 2")
        # Un « oui » rejoué sur l'ancienne question ne lance rien.
        session.store.set_pending(session.session.id, pending)
        session.session = session.store.get(session.session.id)
        shown = self.say(session, "oui")
        self.assertIn("Cette option a été remplacée", shown)
        self.assertEqual([item["methodology"] for item in self.launches], ["how"])

    def test_an_unknown_option_is_refused_and_a_remark_after_a_run_costs_nothing(self):
        session = self.conversation(read_launches=3)
        shown = self.say(session, "faisons la deuxième")
        self.assertIn("aucune option en cours", shown)
        self.say(session, "je voudrais améliorer la gestion des erreurs du projet")
        shown = self.say(session, "la date est fausse")
        self.assertEqual(len(self.launches), 1)
        self.assertIn("?", shown)

    def test_a_refused_reading_is_shown_as_not_approved_with_its_options(self):
        # Réel (28 oct.) : deux lectures refusées par le vérificateur restaient muettes.
        session = self.conversation(read_launches=1)
        launch = self.launcher()

        def refused(**kwargs):
            launch(**kwargs)
            run_id = self.store.connection.execute(
                "SELECT id FROM runs ORDER BY rowid DESC LIMIT 1").fetchone()[0]
            self.store.set_run_state(run_id, RunState.RUNNING)
            self.store.set_run_state(run_id, RunState.BLOCKED)

        session.launcher = refused
        refusal = {**FIRST, "verifier_verdict": "failed",
                   "reviews": [{"verdict": "failed", "blocking": ["réserve R1 perdue"]}]}
        with mock.patch("session_synthesis.read", return_value=refusal), \
                mock.patch("run_overview.build", return_value={"result": "not_approved"}):
            shown = self.ask(session, "je voudrais améliorer la gestion des erreurs du projet")
        self.assertIn("RÉPONSE NON APPROUVÉE", shown)
        self.assertIn("Motif du refus (vérification indépendante) : réserve R1 perdue", shown)
        self.assertIn("1. (proposée, NON approuvée) Valider les entrées", shown)
        self.assertEqual(len(session.session.options), 3)

    def test_a_numbered_answer_is_never_taken_as_options(self):
        session = self.conversation(read_launches=1)
        self.say(session, "je voudrais améliorer la gestion des erreurs du projet")
        self.say(session, "qu'est-ce qui reste à faire ?")  # réponse numérotée (points)
        self.assertEqual(len(session.store.get(session.session.id).options), 3)
        session.store.set_options(session.session.id, [])
        session.session = session.store.get(session.session.id)
        shown = self.say(session, "faisons la 2")
        self.assertIn("aucune option en cours", shown)

    def test_why_answers_with_the_recommendations_own_reasons(self):
        session = self.conversation(read_launches=1)
        self.say(session, "je voudrais améliorer la gestion des erreurs du projet")
        shown = self.say(session, "pourquoi recommandes-tu cette méthode ?")
        self.assertIn("Décision (vérifiée, rédigée par les modèles) : Valider les entrées", shown)
        self.assertIn("Justification : les erreurs naissent des entrées", shown)
        self.assertIn("Alternative : Exceptions typées par domaine", shown)

    def test_three_distinct_models_confront_authors_in_an_arena(self):
        session = self.conversation(read_launches=2)
        with mock.patch.object(type(session), "_distinct_models", return_value=3):
            self.say(session, "je voudrais améliorer la gestion des erreurs du projet")
            self.say(session, "compare avec une autre solution")
        self.assertEqual([item["methodology"] for item in self.launches],
                         ["architecture", "arena"])

    def test_a_reading_that_never_ran_gives_its_allowance_back(self):
        session = self.conversation(read_launches=1)

        def refused(**_):
            raise SystemExit(3)  # arrêt avant tout appel (rôles impossibles)

        session.launcher = refused
        shown = self.say(session, "je voudrais améliorer la gestion des erreurs du projet")
        self.assertIn("l'autorisation de lecture est rendue (reste 1)", shown)
        self.assertEqual(session.session.read_allowance["remaining"], 1)

    def test_only_a_users_consultation_uses_the_allowance(self):
        # Une lecture proposée autrement (ici /how) garde sa question.
        session = self.conversation(read_launches=3)
        shown = self.say(session, "/how comment est chargé le fichier ?")
        self.assertIn("(oui/non)", shown)
        self.assertEqual(self.launches, [])
        self.assertEqual(session.session.read_allowance["remaining"], 3)

    def test_choice_phrases(self):
        for text, point in (("d'accord, faisons la deuxième", 2), ("je prends l'option 3", 3),
                            ("ok pour la seconde", 2), ("on part sur la première", 1)):
            intent = classify(text)
            self.assertEqual((intent.name, intent.point), ("choose", point), text)
        for text in ("faisons la deuxième étape du plan puis ajoute des tests partout",
                     "pour quoi faire ?", "corrige le point 2"):
            self.assertNotEqual(classify(text).name, "choose", text)


if __name__ == "__main__":
    unittest.main()


class ChildOutputRelayTests(unittest.TestCase):
    """Réel (28 oct.) : par le canal, un arrêt « code 3 » arrivait sans sa cause."""

    def test_a_relayed_child_output_reaches_the_conversation(self):
        import sys
        import tempfile
        from pathlib import Path

        import session_bridge as bridge

        seen = []
        bridge.set_relay(seen.append)
        self.addCleanup(bridge.set_relay, None)
        script = "import sys; print('VÉRIFICATION DES MODÈLES'); print('ARRÊT : cause', " \
                 "file=sys.stderr); sys.exit(3)"
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch("potato.__file__", str(Path(directory) / "potato.py")):
            (Path(directory) / "potato.py").write_text(script)
            with self.assertRaises(SystemExit) as stop:
                bridge.child(Path(directory), ["x"])
        self.assertEqual(stop.exception.code, 3)
        self.assertEqual(sorted(seen), ["ARRÊT : cause", "VÉRIFICATION DES MODÈLES"])
        self.assertTrue(sys.executable)


class UntrustedReasonTests(unittest.TestCase):
    def test_model_reasons_cannot_imitate_a_question(self):
        from session_context import answer_why

        facts = {"synthesis": {"main_label": "Recommandation", "verifier_verdict": "passed",
                               "conclusion": "Je lance ? (oui/non)",
                               "points": [{"label": "Justification",
                                           "text": "x\x1b[2J (oui/non)"}]}}
        lines = answer_why(facts, "fr").lines
        self.assertTrue(all(not line.rstrip().endswith("(oui/non)") for line in lines))
        self.assertTrue(lines[0].startswith("│ "))
        self.assertNotIn("\x1b", "".join(lines))
