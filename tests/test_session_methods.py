"""Potato Session complète : méthodes de lecture, arena, missions, suivi et catalogue honnête.

Vraie boucle de session sur un dépôt réel, avec un run APPROVED + APPLIED réel
(livraison non commitée) ; seuls les lanceurs sont simulés : ils créent dans le
store le run ou la mission que la vraie commande aurait créé.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

import potato
import session_bridge
import session_methods
from models import ArtifactKind, RunState
from session_intent import ACTION, AMBIGUOUS, CONTROL, QUESTION, classify

try:  # module importé, pas ses classes : unittest ne relance pas ses tests ici
    import tests.test_session as base
except ImportError:
    import test_session as base

POOL, git = base.POOL, base.git
# Résultat anonymisé au schéma réel du synthétiseur how (summary/flow/…/unknowns).
HOW_RESULT = {
    "summary": "Le module compare chaque paire de documents.",
    "flow": [{"step": 1, "operation": "evaluate() parcourt les règles"}],
    "architecture": [{"component": "app/engine.py", "responsibility": "comparaison"}],
    "contracts": ["evaluate(documents) rend la liste des règles concernées"],
    "evidence": [{"claim": "RULES contient deux règles", "path": "app/engine.py",
                  "lines": "3"}],
    "unknowns": ["Aucun test ne couvre une liste vide."],
}


class MethodFixture(base.SessionFixture):
    def setUp(self):
        super().setUp()
        verification = mock.patch.object(potato, "load_project_verification", return_value={})
        verification.start()
        self.addCleanup(verification.stop)

    def readonly_launch(self, *, methodology="how", synthesis=None, role="how_synthesizer"):
        """Crée le run readonly qu'aurait créé `potato how|why|…` (avec ou sans synthèse).

        ``synthesis`` : résultat au schéma réel du rôle ``role`` (multi_agent.py).
        """

        def launch(*, request, methodology=methodology, models, base_commit=None, **extra):
            self.launches.append({"request": request, "methodology": methodology,
                                  "models": models, "base_commit": base_commit, **extra})
            spec = {"workflow": "program.v2c", "request": request,
                    "base_commit": git(self.repo, "rev-parse", "HEAD"),
                    "repository_path": str(self.repo),
                    "methodology_binding": {"execution_role": "readonly"},
                    "decision_plan": {"selected_methodology": methodology},
                    "tasks": [{"id": "explore", "kind": "agent_readonly", "objective": "o",
                               "depends_on": [], "required": True}]}
            run = self.store.create_program_run(spec, {})
            if synthesis is not None:
                task = self.store.list_tasks(run.id)[0]
                attempt = self.store.create_attempt(task.id)
                path = Path(self.root) / f"synthesis-{run.id}.json"
                path.write_text(json.dumps({"role": role, "result": synthesis}))
                self.store.record_artifact(run.id, ArtifactKind.REPORT, str(path),
                                           task_id=task.id, attempt_id=attempt.id)
            self.store.set_run_state(run.id, RunState.RUNNING)
            self.store.set_run_state(run.id, RunState.FINISHED)
            return 0
        return launch

    def mission_launch(self, *, state="done", stage_run=True, awaiting=False):
        """Crée la mission (plan compilé réel, runs d'étapes) qu'aurait créée `potato run`.

        ``awaiting`` : l'étape principale a produit un changement vérifié, non livré,
        et la mission attend la décision humaine (NEEDS_APPROVAL, delivery_not_ready).
        """

        from methodology import METHODOLOGY_TASK_TYPES
        from mission import MissionBudget, compile_mission

        def launch(*, request, methodology, models, base_commit=None, **extra):
            self.launches.append({"request": request, "methodology": methodology,
                                  "models": models, "base_commit": base_commit, **extra})
            mission_id = str(uuid.uuid4())
            plan = compile_mission(
                mission_id=mission_id, objective=request, workspace=str(self.repo),
                base_commit=git(self.repo, "rev-parse", "HEAD"),
                task_type=METHODOLOGY_TASK_TYPES["feature"], methodology="feature",
                write_intent=True, budget=MissionBudget(total_invocations=10,
                                                        verification_reserve=2),
                permissions=["read_workspace", "write_isolated_workspace",
                             "execute_commands", "write_code"])
            self.store.create_mission(mission_id, request, plan.as_dict(), plan.digest,
                                      [stage.id for stage in plan.stages])
            if stage_run:
                self.readonly_launch(synthesis=HOW_RESULT)(request="étape understand",
                                                           models=models)
                self.launches.pop()
                run_id = self.store.connection.execute(
                    "SELECT id FROM runs ORDER BY created_at DESC LIMIT 1").fetchone()[0]
                self.store.bind_mission_stage_run(mission_id, "understand", run_id)
                self.store.set_mission_stage_state(mission_id, "understand", "succeeded")
            if awaiting:
                # Changement vérifié dans un clone, jamais livré : le vrai état d'attente.
                writer = self.helper.make_run({"app/extra.py": b"VALUE = 1\n"})
                self.store.bind_mission_stage_run(mission_id, "main", writer)
                self.store.set_mission_stage_state(mission_id, "main", "running", {
                    "stage_id": "main", "run_id": writer, "verdict": "pending_approval",
                    "succeeded": False, "invocations": 2, "profiles": []})
                self.store.set_mission_state(mission_id, "needs_approval", {
                    "status": "needs_approval", "cause": "delivery_not_ready",
                    "detail": {"stage_id": "main",
                               "missing_action": "a human decides to integrate the "
                                                 "verified change",
                               "why_potato_stops": "Potato never integrates on its own"}})
            else:
                self.store.set_mission_state(mission_id, state,
                                             {"status": state, "cause": None})
            return 0
        return launch

    def launched_session(self, launcher, *, bound=True, **kwargs):
        """Session au pool explicite ; liée par défaut au run livré (non commité) du fixture."""

        session = self.session(models=POOL, launcher=launcher, **kwargs)
        if bound:
            session.store.set_last_run(session.session.id, self.run_id)
            session.session = session.store.get(session.session.id)
        return session

    def missions(self):
        connection = sqlite3.connect(self.root / "runtime.db")
        try:
            return connection.execute("SELECT COUNT(*) FROM missions").fetchone()[0]
        finally:
            connection.close()


class ReadMethodTests(MethodFixture, unittest.TestCase):
    def test_how_is_confirmed_then_launched_readonly_without_a_pinned_base(self):
        session = self.launched_session(self.readonly_launch())
        proposal = self.ask(session, "/how comment fonctionne le moteur de comparaison ?")
        self.assertIn("Je lance un run how", proposal)
        self.assertIn("Lecture seule : aucun fichier ne sera modifié", proposal)
        self.assertEqual(self.launches, [])
        before = self.repo_state()
        done = self.ask(session, "oui")
        self.assertEqual(len(self.launches), 1)
        launch = self.launches[0]
        self.assertEqual((launch["methodology"], launch["models"], launch["base_commit"]),
                         ("how", POOL, None))
        self.assertIn("comment fonctionne le moteur", launch["request"])
        self.assertIn(f"suite du run {self.run_id}", launch["request"])  # contexte vérifié
        self.assertIn("(how) : finished", done)
        self.assertNotIn("Commit", done)  # une lecture ne propose jamais de commit
        self.assertEqual(self.repo_state(), before)
        last = session.store.get(session.session.id).last_run_id
        self.assertNotEqual(last, self.run_id)
        self.assertEqual(session.store.runs(session.session.id)[-1].parent_run_id, self.run_id)

    def test_uncommitted_delivery_does_not_block_a_read_but_is_announced(self):
        # Le fixture laisse la livraison APPLIED non commitée : une écriture bloque…
        session = self.launched_session(self.readonly_launch())
        blocked = self.ask(session, "/feature ajoute un export CSV")
        self.assertIn("absents du commit", blocked)
        self.assertNotIn("Je lance ?", blocked)
        # … une lecture part, en disant ce qu'elle ne verra pas.
        (self.repo / "README.md").write_text("modifié localement\n")
        proposal = self.ask(session, "/why pourquoi le moteur compare par paires ?")
        # /why lit d'abord l'histoire épinglée au HEAD, puis annonce l'analyse et son coût.
        self.assertIn("Analyse /why par modèles (méthode why, lecture seule", proposal)
        self.assertIn("non commitées non prises en compte : README.md", proposal)
        self.assertIn("non commitées ne seront pas lues", proposal)
        self.ask(session, "oui")
        self.assertEqual(self.launches[0]["methodology"], "why")

    def test_every_read_method_maps_to_its_real_command(self):
        cases = {"/architecture découpe le moteur en modules": "architecture",
                 "/review relis le changement du moteur": "review",
                 "/arena compare deux approches pour le cache": "arena",
                 "analyse comment fonctionne le cache": "how",
                 "cherche pourquoi le test échoue": "why",
                 "propose une architecture pour les exports": "architecture",
                 "fais une revue du changement de cache": "review",
                 "compare deux approches pour le cache": "arena"}
        for message, method in cases.items():
            with self.subTest(message=message):
                self.launches.clear()
                session = self.launched_session(self.readonly_launch(methodology=method),
                                                new=True)
                self.assertIn("Je lance ? (oui/non)", self.ask(session, message))
                self.ask(session, "oui")
                self.assertEqual(self.launches[0]["methodology"], method)
                # /why épingle la révision de ses sources : HEAD imposé au run.
                expected = git(self.repo, "rev-parse", "HEAD") if method == "why" else None
                self.assertEqual(self.launches[0]["base_commit"], expected)

    def test_bridge_builds_the_real_child_commands_with_runtime_and_pool(self):
        expected = {"how": "how", "why": "why", "architecture": "architecture",
                    "review": "review", "arena": "arena", "mission": "run", "feature": "feature"}
        for method, command in expected.items():
            with self.subTest(method=method), \
                    mock.patch("session_bridge.subprocess.Popen") as popen:
                popen.return_value.wait.return_value = 0
                session_bridge.launch(self.repo, self.root, request="x", methodology=method,
                                      models=POOL, base_commit=None)
                argv = popen.call_args.args[0]
                self.assertEqual(argv[2], command)
                self.assertEqual(argv[argv.index("--models") + 1], POOL)
                self.assertEqual(argv[argv.index("--runtime-root") + 1], str(self.root))
                self.assertEqual(argv[argv.index("--workspace") + 1], str(self.repo))
                self.assertNotIn("--expected-base", argv)
        with mock.patch("session_bridge.subprocess.Popen") as popen:
            popen.return_value.wait.return_value = 0
            session_bridge.launch(self.repo, self.root, request="o", methodology="mission",
                                  models=POOL, base_commit="a" * 40, budget=6)
            argv = popen.call_args.args[0]
        self.assertEqual(argv[argv.index("--expected-base") + 1], "a" * 40)
        self.assertEqual(argv[argv.index("--budget") + 1], "6")
        # Plafond de l'utilisateur : transmis à une lecture aussi, avec le run connu
        # d'avance (la session relit sa dépense au governor) ; jamais à une mission.
        with mock.patch("session_bridge.subprocess.Popen") as popen:
            popen.return_value.wait.return_value = 0
            session_bridge.launch(self.repo, self.root, request="x", methodology="how",
                                  models=POOL, budget=3, run_id="run-3")
            argv = popen.call_args.args[0]
        self.assertEqual(argv[argv.index("--budget") + 1], "3")
        self.assertEqual(argv[argv.index("--run-id") + 1], "run-3")
        with self.assertRaises(RuntimeError):
            session_bridge.launch(self.repo, self.root, request="o", methodology="mission",
                                  models=POOL, budget=3, run_id="run-4")

    def test_questions_after_a_read_use_its_evidence_and_never_launch(self):
        session = self.launched_session(self.readonly_launch(synthesis=HOW_RESULT))
        self.ask(session, "/how comment fonctionne le moteur ?")
        self.ask(session, "oui")
        runs, launches = self.run_count(), len(self.launches)
        summary = self.ask(session, "résume-moi ça")
        self.assertIn("Explication : Le module compare chaque paire de documents.", summary)
        self.assertIn("Déroulé : [1] evaluate() parcourt les règles", summary)
        files = self.ask(session, "montre-moi les fichiers modifiés")
        self.assertIn("lecture seule", files)
        why = self.ask(session, "explique pourquoi tu conclus ça")
        self.assertNotIn("Je lance", why)
        self.assertEqual((self.run_count(), len(self.launches)), (runs, launches))
        self.assertIsNone(session.store.get(session.session.id).pending)

    def test_missing_evidence_is_announced_as_missing(self):
        session = self.launched_session(self.readonly_launch(synthesis=None))
        self.ask(session, "/why pourquoi deux règles ?")
        self.ask(session, "oui")
        summary = self.ask(session, "résume")
        self.assertIn("Synthèse : absente des preuves de ce run (why)", summary)
        decisions = self.ask(session, "pourquoi tu as choisi ça ?")
        self.assertIn("Aucune raison de décision n'est enregistrée", decisions)
        self.assertIn("/how <question>", decisions)

    def test_question_without_any_run_points_to_the_methods(self):
        session = self.launched_session(self.readonly_launch(), new=True, bound=False)
        answer = self.ask(session, "comment fonctionne le cache ?")
        self.assertIn("Aucun run dans cette session", answer)
        self.assertIn("/how <question>", answer)
        self.assertEqual(self.launches, [])

    def test_a_study_request_proposes_a_readonly_consultation_and_one_question(self):
        # Conversation (28 oct.) : l'utilisateur ne choisit plus une méthode interne ;
        # Potato propose une consultation en lecture seule, qui attend son « oui ».
        session = self.launched_session(self.readonly_launch())
        answer = self.ask(session, "analyse le module de cache")
        self.assertIn("Je consulte les modèles autorisés, en lecture seule", answer)
        self.assertIn("Lecture seule : aucun fichier ne sera modifié.", answer)
        self.assertEqual(answer.count("(oui/non)"), 1)
        self.assertEqual(self.launches, [])
        self.assertIn("Usage : /how <demande>", self.ask(session, "/how"))

    def test_refusing_the_confirmation_launches_nothing(self):
        session = self.launched_session(self.readonly_launch())
        self.ask(session, "/how comment fonctionne le moteur ?")
        self.assertIn("rien n'est lancé", self.ask(session, "non"))
        self.assertEqual(self.launches, [])

    def test_pool_is_kept_and_asked_only_once(self):
        session = self.session(launcher=self.readonly_launch())  # aucun pool explicite
        self.ask(session, "/how comment fonctionne le moteur ?")
        self.ask(session, "oui")
        self.ask(session, "/why pourquoi deux règles ?")
        self.ask(session, "oui")
        self.assertEqual(self.pool_requests, 1)
        self.assertEqual({item["models"] for item in self.launches}, {POOL})

    def test_reopened_session_keeps_the_read_run_and_its_lineage(self):
        session = self.launched_session(self.readonly_launch())
        self.ask(session, "/how comment fonctionne le moteur ?")
        self.ask(session, "oui")
        last = session.store.get(session.session.id).last_run_id
        session.store.mark_exited(session.session.id)
        reopened = self.session()
        self.assertTrue(reopened.resumed)
        self.assertEqual(reopened.session.last_run_id, last)
        self.assertEqual(reopened.session.pool, tuple(POOL.split(",")))
        listing = self.ask(reopened, "/runs")
        self.assertIn("[how] finished", listing)
        self.assertNotIn("non reli ", listing)


class WriterGuardTests(MethodFixture, unittest.TestCase):
    def test_arena_that_writes_goes_through_the_write_controls(self):
        session = self.launched_session(self.readonly_launch(methodology="arena"))
        blocked = self.ask(session, "/arena ajoute un export CSV au moteur")
        self.assertIn("absents du commit", blocked)
        self.commit_delivery()
        proposal = self.ask(session, "/arena ajoute un export CSV au moteur")
        self.assertIn("Je lance un run arena (méthodologie feature)", proposal)
        self.assertIn("Il pourra modifier le dépôt", proposal)
        head = git(self.repo, "rev-parse", "HEAD")
        self.ask(session, "oui")
        self.assertEqual(self.launches[0]["base_commit"], head)

    def test_write_is_rechecked_after_yes(self):
        self.commit_delivery()
        session = self.launched_session(self.fake_launch())
        self.assertIn("Je lance ?", self.ask(session, "/feature ajoute un export CSV"))
        (self.repo / "app" / "engine.py").write_text("# modifié entre-temps\n")
        refused = self.ask(session, "oui")
        self.assertIn("modifications non commitées (app/engine.py)", refused)  # chemin entier
        self.assertEqual(self.launches, [])

    def test_a_decision_that_changed_since_the_confirmation_launches_nothing(self):
        self.commit_delivery()
        session = self.launched_session(self.readonly_launch())
        self.ask(session, "/how comment fonctionne le moteur ?")
        real = session_methods.preview

        def now_writes(method, request):
            seen = real(method, request)
            return session_methods.Preview(seen.method, "feature", True, True)

        with mock.patch.object(session_methods, "preview", side_effect=now_writes):
            answer = self.ask(session, "oui")
        self.assertIn("La décision de Polvito a changé", answer)
        self.assertEqual(self.launches, [])

    def test_missing_engine_and_ambiguity_are_refused_before_any_launch(self):
        session = self.launched_session(self.mission_launch())
        redirected = self.ask(session, "/mission diagnostique la lenteur de cette requête SQL")
        self.assertIn("/perf-issue --budget N", redirected)  # commande dédiée, pas un lancement
        missing = self.ask(session, "/mission ouvre une pull request")
        self.assertIn("opening-a-pr", missing)
        self.assertIn("moteur d'exécution manque", missing)
        unclear = self.ask(session, "/mission la date est fausse")
        self.assertIn("ne sait pas quelle méthode", unclear)
        self.assertIsNone(session.store.get(session.session.id).pending)
        self.assertEqual((self.launches, self.missions()), ([], 0))


class MissionTests(MethodFixture, unittest.TestCase):
    def test_mission_is_confirmed_pinned_bound_and_followed(self):
        self.commit_delivery()
        session = self.launched_session(self.mission_launch())
        proposal = self.ask(session, "/mission --budget 6 ajoute un export CSV au moteur")
        self.assertIn("Je lance une mission (potato run, méthode retenue : feature, budget 6",
                      proposal)
        self.assertIn("l'intégration au dépôt reste ta décision", proposal)
        head = git(self.repo, "rev-parse", "HEAD")
        done = self.ask(session, "oui")
        launch = self.launches[0]
        self.assertEqual((launch["methodology"], launch["base_commit"], launch["budget"]),
                         ("mission", head, 6))
        self.assertEqual(launch["request"], "ajoute un export CSV au moteur")  # objectif tel quel
        self.assertIn("mission:done", done)
        self.assertNotIn("Commit", done)
        mission = session.store.get(session.session.id).last_run_id
        self.assertTrue(session_bridge.is_mission(self.root / "runtime.db", mission))

        summary = self.ask(session, "résume")
        self.assertIn("Mission : ajoute un export CSV au moteur — DONE.", summary)
        self.assertIn("understand [figure-it-out] succeeded", summary)  # plan compilé réel
        self.assertIn("Preuves détaillées : étape understand", summary)
        self.assertIn("Explication : Le module compare chaque paire de documents.", summary)
        files = self.ask(session, "montre-moi les fichiers modifiés")
        self.assertIn("Mission : ajoute un export CSV", files)
        self.assertIn("lecture seule", files)

        self.controls.clear()
        self.ask(session, "/report")
        stage_run = session_bridge.mission_stage_runs(self.root / "runtime.db", mission)[0]
        self.assertEqual(self.controls, [("status", mission), ("report", stage_run)])
        self.assertIn("[mission] mission:done", self.ask(session, "/runs"))
        self.assertIn("Rien à reprendre", self.ask(session, "/resume"))

    def test_mission_in_the_lineage_never_breaks_write_or_commit_controls(self):
        self.commit_delivery()
        session = self.launched_session(self.mission_launch())
        self.ask(session, "/mission ajoute un export CSV au moteur")
        self.ask(session, "oui")
        self.assertIn("Je lance ?", self.ask(session, "/feature ajoute un export JSON"))
        self.ask(session, "non")
        answer = self.ask(session, "/commit")
        self.assertNotIn("illisible", answer)
        self.assertNotIn("Traceback", answer)

    def test_writing_mission_is_blocked_by_an_unintegrated_delivery(self):
        session = self.launched_session(self.mission_launch())
        blocked = self.ask(session, "/mission ajoute un export CSV au moteur")
        self.assertIn("absents du commit", blocked)
        self.assertEqual(self.launches, [])

    def test_reading_mission_starts_on_a_dirty_repo_without_pinning(self):
        session = self.launched_session(self.mission_launch())
        proposal = self.ask(session, "lance une mission : explique comment marche le moteur")
        self.assertIn("méthode retenue : how", proposal)
        self.assertIn("Lecture seule", proposal)
        self.ask(session, "oui")
        self.assertIsNone(self.launches[0]["base_commit"])

    def test_active_mission_can_be_resumed_and_a_crash_is_rebound(self):
        self.commit_delivery()
        session = self.launched_session(self.mission_launch(state="running"))
        self.ask(session, "/mission ajoute un export CSV au moteur")
        self.ask(session, "oui")
        mission = session.store.get(session.session.id).last_run_id
        self.controls.clear()
        self.ask(session, "/resume")
        self.assertEqual(self.controls, [("resume", mission)])
        # Crash pendant un lancement : la mission créée est retrouvée à la réouverture.
        crashed = self.launched_session(self.mission_launch(), new=True)
        launch_id = crashed.store.record_launch(
            crashed.session.id, parent_run_id=None, user_message="objectif",
            request="objectif repris", methodology="mission")
        self.mission_launch()(request="objectif repris", methodology="mission", models=POOL)
        crashed.store.mark_exited(crashed.session.id)
        reopened = self.session()
        bound = [item for item in reopened.store.runs(reopened.session.id)
                 if item.launch_id == launch_id][0]
        self.assertTrue(session_bridge.is_mission(self.root / "runtime.db", bound.run_id))
        self.assertEqual(reopened.session.last_run_id, bound.run_id)


class EntryPointTests(unittest.TestCase):
    def test_messages_are_routed_without_a_model(self):
        cases = {
            "analyse comment fonctionne le cache": (ACTION, "how"),
            "peux-tu analyser comment marche le parseur ?": (ACTION, "how"),
            "cherche pourquoi le test échoue": (ACTION, "why"),
            "propose une architecture pour les exports": (ACTION, "architecture"),
            "fais une revue du changement de cache": (ACTION, "review"),
            "compare deux approches pour le cache": (ACTION, "arena"),
            "lance une mission : ajoute un export CSV": (ACTION, "mission"),
            "analyse le module de cache": (AMBIGUOUS, "which_method"),
            "analyse comment": (AMBIGUOUS, "too_short"),
            "/how comment marche X": (CONTROL, "how"),
            "/run ajoute X": (CONTROL, "run"),
            # Les questions sur le dernier résultat restent des questions.
            "comment créer un export ?": (QUESTION, "general"),
            "explique pourquoi corriger ça": (QUESTION, "why"),
            "pourquoi tu as choisi cette architecture ?": (QUESTION, "why"),
            "explique comment tu as fait": (QUESTION, "general"),
        }
        for message, expected in cases.items():
            with self.subTest(message=message):
                intent = classify(message)
                self.assertEqual((intent.kind, intent.name), expected)

    def test_how_and_why_are_named_commands_on_the_governed_path(self):
        for command in ("how", "why"):
            with self.subTest(command=command), \
                    mock.patch.object(potato, "_run_with_pool") as run:
                potato.run_named_methodology_command(command, [
                    "q", "--workspace", ".", "--models", POOL])
            self.assertEqual(run.call_args.kwargs["methodology_override"], command)

    def test_mission_refuses_a_moved_base_before_any_model_call(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory) / "repo"
            repo.mkdir()
            git(repo, "init", "-q")
            git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q",
                "--allow-empty", "-m", "a")
            stale = git(repo, "rev-parse", "HEAD")
            git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q",
                "--allow-empty", "-m", "b")
            with mock.patch.object(potato, "_select_verify_and_plan",
                                   side_effect=AssertionError("model choice reached")), \
                    mock.patch.object(potato, "_open_memory",
                                      side_effect=AssertionError("memory reached")), \
                    self.assertRaises(SystemExit) as stop:
                potato.run_mission_command([
                    "ajoute un export CSV", "--workspace", str(repo), "--models", POOL,
                    "--runtime-root", str(Path(directory) / "runtime"),
                    "--expected-base", stale])
        self.assertEqual(stop.exception.code, 3)

    def test_catalog_marks_missing_engines_as_blocked(self):
        from methodology import MethodologyCatalog
        from phase4 import parity_matrix
        from supermode import SuperMode

        catalog = MethodologyCatalog(potato.ROOT)
        parity = {row["playbook"]: row["status"] for row in parity_matrix(catalog)}
        # Mode autonome, hillclimb et perf-issue : un moteur, par leur commande dédiée
        # seulement (contrat ou protocole confirmé avant tout).
        for name in ("hillclimb", "perf-issue", "autonomous-run"):
            with self.subTest(name=name):
                self.assertEqual(parity[name], "executable_via_dedicated_command")
                self.assertEqual(catalog.resolve(name).execution_mode,
                                 "program_workflow_external_capability")
        self.assertEqual(SuperMode(catalog).plan(
            "diagnostique la lenteur de cette requête SQL").runtime_status,
                         "executable_but_blocked_without_capability")
        text = session_methods.help_text()
        self.assertIn("opening-a-pr (moteur absent ; usage couvert par /publish)", text)
        self.assertIn("babysit (moteur absent ; usage couvert par /watch (surveillance continue", text)
        self.assertIn("shipping (moteur absent ; usage couvert par /merge, une PR à la fois, dans l'ordre de /stack)", text)
        self.assertIn("visual-parity (moteur absent)", text)
        for name in ("hillclimb", "perf-issue", "autonomous-run"):
            self.assertNotIn(f"{name} (moteur absent)", text)
        for command in ("/benchmark", "/perf-issue --budget N", "/hillclimb --budget N"):
            self.assertIn(command, text)
        self.assertNotIn("autonomous-run (moteur absent)", text)
        self.assertIn("/autonomous-run --budget N", text)
        for command in ("/how", "/why", "/architecture", "/review", "/arena", "/mission",
                        "/feature", "/bug-fix", "/refactoring"):
            self.assertIn(command, text)


def setUpModule():
    # Le vrai cache Codex de Potato n'est jamais lu : la découverte hors ligne
    # voit ici un cache absent (chemin impossible à créer), sous-processus compris.
    # Le runtime réel (~/.potato-runtime) n'est jamais lu ni écrit non plus.
    global _CODEX_CACHE_ISOLATION, _RUNTIME
    _RUNTIME = tempfile.TemporaryDirectory()
    _CODEX_CACHE_ISOLATION = mock.patch.dict(
        "os.environ", {"POTATO_CODEX_MODELS_CACHE": "/dev/null.potato-tests-absent",
                       "POTATO_RUNTIME_ROOT": _RUNTIME.name})
    _CODEX_CACHE_ISOLATION.start()


def tearDownModule():
    _CODEX_CACHE_ISOLATION.stop()
    _RUNTIME.cleanup()


if __name__ == "__main__":
    unittest.main()
