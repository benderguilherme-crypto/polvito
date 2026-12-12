"""Potato Session : non-régression des constats de review et classement des messages."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import os
import unittest
from unittest import mock

import potato
import session_bridge
import session_context
from process_identity import process_started_payload
from session_intent import ACTION, AMBIGUOUS, CONTROL, QUESTION, classify
from session_store import contains_secret, find_launched_run

try:  # module importé, pas ses classes : unittest ne relance pas ses tests ici
    import tests.test_session as base
except ImportError:
    import test_session as base

POOL = base.POOL
git = base.git


class SessionReviewTests(base.SessionFixture, unittest.TestCase):
    def test_conversational_write_verbs_never_launch(self):
        session = self.bound_session(models=POOL)
        with mock.patch.object(potato, "load_project_verification", return_value={}):
            for message in ("write me a summary of the run", "écris-moi un résumé",
                            "corrige-moi si je me trompe", "supprime le point 2 de ta liste",
                            "change les modèles pour claude", "fix", "update me on the status"):
                self.ask(session, message)
                self.ask(session, "non")
        self.assertEqual(self.launches, [])

    def test_conversational_ambiguity_can_still_be_confirmed(self):
        self.commit_delivery()
        session = self.bound_session(models=POOL)
        with mock.patch.object(potato, "load_project_verification", return_value={}):
            answer = self.ask(session, "ajoute un rapport PDF au module export")
            self.assertIn("Je ne modifie rien sans ton accord", answer)
            self.ask(session, "oui")
        self.assertEqual([item["methodology"] for item in self.launches], ["feature"])

    def test_refused_launch_is_never_rebound_and_session_still_opens(self):
        session = self.bound_session(models=POOL)
        refused = session.store.record_launch(session.session.id, parent_run_id=None,
                                              user_message="ajoute X", request="ajoute X",
                                              methodology="feature")
        session.store.set_outcome(refused, "stopped:2")
        retried = session.store.record_launch(session.session.id, parent_run_id=None,
                                              user_message="ajoute X", request="ajoute X",
                                              methodology="feature")
        self.fake_launch()(request="ajoute X", methodology="feature", models=POOL)
        session._bind_unbound_launches()
        session.store.close()
        reopened = self.session()  # ne lève plus « UNIQUE constraint failed »
        runs = {item.launch_id: item for item in reopened.store.runs(reopened.session.id)}
        self.assertIsNone(runs[refused].run_id)
        self.assertIsNotNone(runs[retried].run_id)

    def test_pending_with_secret_like_text_stays_readable(self):
        session = self.session()
        session.store.set_pending(session.session.id, {
            "kind": "confirm_action", "methodology": "feature",
            "message": "Rotate the secret: abc" + "x" * 5000 + ' set password=x"'})
        pending = session.store.get(session.session.id).pending
        self.assertEqual(pending["kind"], "confirm_action")
        self.assertNotIn("password=x", pending["message"])
        session.store.connection.execute(
            "UPDATE potato_sessions SET pending_json = '{broken' WHERE id = ?",
            (session.session.id,))
        self.assertIsNone(session.store.get(session.session.id).pending)

    def test_stale_confirmation_is_dropped_when_the_session_reopens(self):
        session = self.bound_session(models=POOL)
        session.store.set_pending(session.session.id, {
            "kind": "confirm_action", "message": "ajoute X", "methodology": "feature"})
        session.store.close()  # terminal fermé pendant l'attente du « oui »
        reopened = self.session()
        reopened.banner()
        self.ask(reopened, "oui")
        self.assertEqual(self.launches, [])
        self.assertIn("confirmation en attente", "\n".join(self.output))

    def test_second_live_terminal_gets_its_own_session(self):
        first = self.session()
        first.store.claim(first.session.id, process_started_payload(os.getppid()))
        second = self.session()
        self.assertNotEqual(second.session.id, first.session.id)
        self.assertIn("autre terminal", " ".join(second.notices))
        first.store.claim(first.session.id, {"pid": 999999, "boot_id": "x",
                                             "process_start_id": "y"})
        self.assertEqual(self.session().session.id, first.session.id)  # PID mort : repris

    def test_words_never_resume_a_run_without_confirmation(self):
        session = self.bound_session()
        self.store.connection.execute("UPDATE runs SET state = 'running' WHERE id = ?",
                                      (self.run_id,))
        for message in ("continue", "reprends", "la suite"):
            self.assertIn("(oui/non)", self.ask(session, message))
            self.ask(session, "non")
        self.assertEqual(self.controls, [])
        self.ask(session, "resume")  # « résume » sans accent : un résumé, jamais une reprise
        self.assertEqual(self.controls, [])
        self.ask(session, "reprends")
        self.ask(session, "oui")
        self.ask(session, "/resume")
        self.assertEqual(self.controls, [("resume", self.run_id), ("resume", self.run_id)])

    def blocked_readonly_run(self, *, failed):
        """Run en lecture seule bloqué : refus définitif (failed) ou tâche encore à jouer."""

        from models import AttemptState, RunState, TaskState

        spec = {"workflow": "program.v2c", "request": "comment checkout calcule",
                "base_commit": git(self.repo, "rev-parse", "HEAD"),
                "repository_path": str(self.repo),
                "tasks": [{"id": "final-verification", "kind": "review", "objective": "v",
                           "depends_on": [], "required": True}]}
        run = self.store.create_program_run(spec, {})
        task = self.store.get_task_by_step(run.id, "final-verification")
        if failed:
            attempt = self.store.create_attempt(task.id)
            self.store.set_attempt_state(attempt.id, AttemptState.RUNNING)
            self.store.set_attempt_state(attempt.id, AttemptState.FAILED)
            self.store.set_task_state(task.id, TaskState.BLOCKED)
        self.store.set_run_state(run.id, RunState.RUNNING)
        self.store.set_run_state(run.id, RunState.BLOCKED)
        return run.id

    def test_refused_readonly_run_is_not_offered_to_resume(self):
        terminal = self.blocked_readonly_run(failed=True)
        self.assertEqual(session_bridge.resume_kind(self.root / "runtime.db", terminal),
                         "terminal")
        session = self.session()
        session.store.set_last_run(session.session.id, terminal)
        session.store.close()
        reopened = self.session()
        self.output.clear()
        reopened.banner()
        banner = "\n".join(self.output)
        self.assertIn("/resume ne le relancera pas", banner)
        self.assertNotIn("Tape /resume", banner)
        self.assertIn("/resume ne le relancera pas", self.ask(reopened, "/resume"))
        self.assertEqual(self.controls, [])

    def test_blocked_run_with_work_left_is_still_resumable(self):
        pending = self.blocked_readonly_run(failed=False)
        self.assertEqual(session_bridge.resume_kind(self.root / "runtime.db", pending),
                         "resumable")
        session = self.session()
        session.store.set_last_run(session.session.id, pending)
        session.session = session.store.get(session.session.id)
        self.ask(session, "/resume")
        self.assertEqual(self.controls, [("resume", pending)])

    def test_dossier_keeps_recent_transcript_and_full_sources(self):
        facts = session_context.gather(self.root, self.run_id)
        facts["added"]["app/engine.py"] = "a" * 9000
        turns = [{"role": "user", "text": f"message {index} " + "x" * 600}
                 for index in range(12)]
        dossier = session_context.sources(facts, turns)
        self.assertEqual(len(dossier["FILE:app/engine.py"]), 9000)
        self.assertIn("message 11", dossier["TRANSCRIPT"])

    def test_child_is_stopped_on_a_second_ctrl_c(self):
        process = mock.Mock()
        process.wait.side_effect = [KeyboardInterrupt, KeyboardInterrupt, 0]
        process.poll.return_value = None
        with mock.patch("session_bridge.subprocess.Popen", return_value=process), \
                self.assertRaises(KeyboardInterrupt):
            session_bridge.child(self.root, ["feature", "x"])
        process.terminate.assert_called_once()

    def test_answer_model_is_limited_to_the_run_selection(self):
        with mock.patch.object(potato, "_run_selection", return_value=["codex-default"]):
            allowed = session_bridge.admitted_for_run(
                self.root / "runtime.db", self.run_id, ("claude-default", "codex-default"))
        self.assertEqual(allowed, ("codex-default",))
        self.assertEqual(session_bridge.admitted_for_run(self.root / "runtime.db", None, ()), ())

    def test_question_with_a_secret_is_not_sent_to_a_model(self):
        session = self.bound_session(models=POOL,
                                     narrator=lambda prompt: self.fail("model called"))
        answer = self.ask(session, "comment marche ghp_abcdefghijklmnopqrstuvwxyz0123 ?")
        self.assertIn("Je ne trouve pas", answer)

    def test_long_message_is_not_mistaken_for_a_secret(self):
        self.assertFalse(contains_secret("ajoute " + "un champ " * 900))

    def test_launch_is_linked_only_to_its_own_run(self):
        since = "2000-01-01T00:00:00.000000Z"
        self.fake_launch()(request="ajoute  un\n export", methodology="feature", models=POOL)
        database = self.root / "runtime.db"
        found = find_launched_run(database, workspace=str(self.repo),
                                  request="ajoute un export", since=since)
        self.assertIsNotNone(found)
        self.assertIsNone(find_launched_run(database, workspace=str(self.root),
                                            request="ajoute un export", since=since))
        self.assertIsNone(find_launched_run(database, workspace=str(self.repo),
                                            request="ajoute un export", since=since,
                                            known={found}))

    def test_points_reset_when_a_new_run_starts(self):
        self.commit_delivery()
        session = self.bound_session(models=POOL)
        self.ask(session, "montre-moi les fichiers modifiés")
        with mock.patch.object(potato, "load_project_verification", return_value={}):
            self.ask(session, "ajoute un export CSV")
            self.ask(session, "oui")
        self.assertEqual(session.store.get(session.session.id).points, ())

    def test_confirmed_long_request_is_never_truncated(self):
        session = self.session()
        message = "ajoute " + "un champ " * 900
        session.store.set_pending(session.session.id, {
            "kind": "confirm_action", "message": message, "methodology": "feature"})
        self.assertEqual(session.store.get(session.session.id).pending["message"], message)

    def test_real_requests_with_report_words_offer_a_confirmed_run(self):
        self.commit_delivery()
        session = self.bound_session(models=POOL)
        with mock.patch.object(potato, "load_project_verification", return_value={}):
            answer = self.ask(session, "crée la page de rapport mensuel")
            self.assertIn("Je lance ? (oui/non)", answer)
            self.ask(session, "oui")
        self.assertEqual(len(self.launches), 1)

    def test_conversational_ambiguity_on_a_blocked_repo_asks_to_reformulate(self):
        session = self.bound_session(models=POOL)  # pas de vérification déclarée
        answer = self.ask(session, "ajoute des détails")
        self.assertIn("commence par le verbe", answer)
        self.assertNotIn("Je lance", answer)

    def test_new_session_is_claimed_by_this_terminal(self):
        session = self.session()
        self.ask(session, "/new")
        owner = session.store.get(session.session.id).owner
        self.assertEqual(owner["pid"], os.getpid())

    def test_points_survive_a_refused_launch(self):
        self.commit_delivery()
        session = self.bound_session(models=POOL)
        self.ask(session, "montre-moi les fichiers modifiés")

        def refuse(**_kwargs):
            raise SystemExit(3)

        session.launcher = refuse
        with mock.patch.object(potato, "load_project_verification", return_value={}):
            self.ask(session, "ajoute un export CSV")
            self.ask(session, "oui")
        self.assertEqual(len(session.store.get(session.session.id).points), 3)


class IntentTests(unittest.TestCase):
    def test_messages_are_routed_without_a_model(self):
        cases = {
            "construis un module de parsing de dates": (ACTION, "feature"),
            "corrige uniquement le point 2": (ACTION, "bug-fix"),
            "peux-tu corriger le point 3 ?": (ACTION, "bug-fix"),
            "refactorise le parseur": (ACTION, "refactoring"),
            "résume-moi ça en 5 lignes": (QUESTION, "summary"),
            "résume": (QUESTION, "summary"),
            "pourquoi tu as choisi cette architecture ?": (QUESTION, "why"),
            "quelles règles restent undefined ?": (QUESTION, "undefined"),
            "montre-moi les fichiers modifiés": (QUESTION, "files"),
            "où en est-on ?": (CONTROL, "status"),
            "continue": (CONTROL, "continue"),
            "montre le rapport": (CONTROL, "report"),
            "quitte": (CONTROL, "exit"),
            "/runs": (CONTROL, "runs"),
            "la date est fausse": (AMBIGUOUS, "unclassified"),
        }
        for message, expected in cases.items():
            intent = classify(message)
            self.assertEqual((intent.kind, intent.name), expected, message)
        self.assertEqual(classify("corrige le point 2").point, 2)
        self.assertEqual(classify("résume en 5 lignes").lines, 5)

    def test_a_question_is_never_an_action(self):
        for message in ("pourquoi as-tu ajouté ce test ?", "qu'as-tu modifié ?",
                        "explique pourquoi corriger ça", "comment créer un export ?"):
            self.assertEqual(classify(message).kind, QUESTION, message)


def setUpModule():
    # Le vrai cache Codex de Potato n'est jamais lu : la découverte hors ligne
    # voit ici un cache absent (chemin impossible à créer), sous-processus compris.
    from unittest import mock
    global _CODEX_CACHE_ISOLATION
    _CODEX_CACHE_ISOLATION = mock.patch.dict(
        "os.environ", {"POTATO_CODEX_MODELS_CACHE": "/dev/null.potato-tests-absent"})
    _CODEX_CACHE_ISOLATION.start()


def tearDownModule():
    _CODEX_CACHE_ISOLATION.stop()


if __name__ == "__main__":
    unittest.main()
