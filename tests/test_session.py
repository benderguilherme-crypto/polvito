"""Potato Session : conversation durable, réponses fondées sur les preuves, actions reliées."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import io
import json
import sqlite3
import subprocess
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import potato
from final_report import build_final_report, collect_evidence
from final_report_render import keep_report
from models import ArtifactKind, RunState
from program import ProgramCoordinator
from session import PotatoSession
from session_store import SessionStore, scrub
from verification_runtimes import project_identity

try:  # module importé, pas sa classe : unittest ne relance pas ses tests ici
    import tests.test_verified_delivery as fixtures
except ImportError:
    import test_verified_delivery as fixtures

ENGINE = b'''"""Moteur de comparaison des documents."""

RULES = ("booking", "seal")


def evaluate(documents):
    """Compare chaque paire de documents, sans verdict global."""
    return [rule for rule in RULES if rule in documents]
'''
TESTS = b'''def test_booking_mismatch_is_reported():
    assert True
'''
POOL = "claude-default,codex-default"


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


class SessionFixture:
    """Run APPROVED et APPLIED réel dans un dépôt temporaire, puis outillage de session."""

    def setUp(self):
        self.helper = fixtures.VerifiedDeliveryTests(
            "test_check_only_writes_nothing_and_records_nothing")
        self.helper.setUp()
        self.store = self.helper.store
        self.repo, self.root = self.helper.repo, self.helper.root
        self.run_id = self.helper.make_run({"app/engine.py": ENGINE,
                                            "tests/test_engine.py": TESTS})
        coordinator = ProgramCoordinator(self.store, runtime_root=self.root)
        self.assertEqual(coordinator.deliver(self.run_id)["status"], "applied")
        evidence = collect_evidence(self.store, self.run_id, coordinator.outcome(self.run_id))
        keep_report(self.store, build_final_report(evidence))
        self.output, self.launches, self.controls = [], [], []
        self.pool_requests = 0

    def tearDown(self):
        self.helper.tearDown()

    # --- outillage ---------------------------------------------------------------

    def fake_launch(self, *, state=RunState.FINISHED, interrupt=False):
        def launch(*, request, methodology, models, base_commit=None):
            self.launches.append({"request": request, "methodology": methodology,
                                  "models": models, "base_commit": base_commit})
            spec = {"workflow": "program.v2c", "request": request,
                    "base_commit": git(self.repo, "rev-parse", "HEAD"),
                    "repository_path": str(self.repo), "change_scope": ["**"],
                    # Ce que le gel de spec du vrai programme établit (rappel /recall).
                    "project_identity": project_identity(self.repo),
                    "methodology_binding": {"execution_role": "writer"},
                    "tasks": [{"id": "implement", "kind": "writer", "objective": "w",
                               "depends_on": [], "required": True}]}
            run = self.store.create_program_run(spec, {})
            self.store.set_run_state(run.id, RunState.RUNNING)
            if state is not RunState.RUNNING:
                self.store.set_run_state(run.id, state)
            if interrupt:
                raise KeyboardInterrupt
        return launch

    def resolve_pool(self):
        self.pool_requests += 1
        return ["claude-default", "codex-default"], "providers_interactive"

    def session(self, *, new=False, models=None, launcher=None, narrator=None, out=None):
        session = PotatoSession(
            self.repo, self.root, new=new, models=models,
            out=out or self.output.append, read=lambda _prompt: "/exit",
            launcher=launcher or self.fake_launch(),
            control=lambda command, run_id: self.controls.append((command, run_id)),
            narrator_factory=lambda pool: narrator, pool_resolver=self.resolve_pool,
        )
        self.addCleanup(session.store.close)
        return session

    def bound_session(self, **kwargs):
        """Session dont le dernier run est le run APPROVED et APPLIED du fixture."""

        session = self.session(**kwargs)
        session.store.set_last_run(session.session.id, self.run_id)
        session.session = session.store.get(session.session.id)
        return session

    def ask(self, session, message):
        start = len(self.output)
        session.handle(message)
        return "\n".join(self.output[start:])

    def repo_state(self):
        return (git(self.repo, "rev-parse", "HEAD"),
                git(self.repo, "status", "--porcelain", "--untracked-files=all"),
                self.helper.snapshot()[0])

    def run_count(self):
        connection = sqlite3.connect(self.root / "runtime.db")
        try:
            return connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
        finally:
            connection.close()

    def commit_delivery(self):
        git(self.repo, "add", "app/engine.py", "tests/test_engine.py")
        git(self.repo, "commit", "-qm", "delivered")

class SessionTests(SessionFixture, unittest.TestCase):
    def test_01_session_is_created_and_durable(self):
        session = self.session()
        self.assertFalse(session.resumed)
        with SessionStore(self.root / "runtime.db") as store:
            self.assertEqual(store.latest_for(self.repo).id, session.session.id)
        self.assertEqual(session.session.workspace, str(self.repo))

    # 2, 15 ------------------------------------------------------------------------

    def test_02_15_questions_never_write_or_launch(self):
        session = self.bound_session(narrator=None)
        before, runs = self.repo_state(), self.run_count()
        for message in ("résume-moi ça", "pourquoi ce choix ?", "quelles règles restent "
                        "undefined ?", "montre-moi les fichiers modifiés",
                        "explique le fonctionnement interne", "quels tests ?"):
            self.ask(session, message)
        self.assertEqual(self.repo_state(), before)
        self.assertEqual(self.run_count(), runs)
        self.assertEqual(self.launches, [])

    # 3 ----------------------------------------------------------------------------

    def test_03_summary_comes_from_evidence(self):
        answer = self.ask(self.bound_session(), "résume-moi ça en 3 lignes")
        lines = [line for line in answer.splitlines() if line[:1].isdigit()]
        self.assertEqual(len(lines), 3)
        self.assertIn("APPROVED", answer)
        self.assertIn("applied", answer)
        self.assertIn("app/engine.py", answer)

    # 4 ----------------------------------------------------------------------------

    def test_04_why_cites_recorded_decisions(self):
        spec = {"workflow": "program.v2c", "request": "construis le moteur",
                "repository_path": str(self.repo),
                "decision_plan": {"selected_methodology": "feature",
                                  "decision_reasons": ["operator explicitly selected arena"],
                                  "rejected_alternatives": ["refactoring: no existing code"],
                                  "topology_requested": "arena"},
                "tasks": [{"id": "judge", "kind": "review", "objective": "j",
                           "depends_on": [], "required": True}]}
        run = self.store.create_program_run(spec, {})
        report = self.root / "judge.json"
        report.write_text(json.dumps({"role": "arena_judge", "result": {
            "verdict": "candidate_B", "reasons": ["candidate_B covers all six pairings"]}}))
        self.store.record_artifact(run.id, ArtifactKind.REPORT, str(report), metadata={})
        session = self.session()
        session.store.set_last_run(session.session.id, run.id)
        answer = self.ask(session, "pourquoi tu as choisi cette architecture ?")
        self.assertIn("operator explicitly selected arena", answer)
        self.assertIn("candidate_B", answer)
        self.assertIn("covers all six pairings", answer)
        self.assertIn("refactoring: no existing code", answer)

    # 5, 6 -------------------------------------------------------------------------

    def test_05_06_fix_point_two_creates_a_linked_child_run(self):
        self.commit_delivery()
        session = self.bound_session(models=POOL)
        self.ask(session, "montre-moi les fichiers modifiés")
        with mock.patch.object(potato, "load_project_verification", return_value={}):
            question = self.ask(session, "corrige uniquement le point 2")
            self.assertEqual(self.launches, [])  # rien sans « oui » explicite
            self.assertIn("Je lance ? (oui/non)", question)
            self.ask(session, "oui")
        self.assertEqual(len(self.launches), 1)
        launch = self.launches[0]
        self.assertEqual(launch["methodology"], "bug-fix")
        self.assertIn("point 2 : « créé : tests/test_engine.py »", launch["request"])
        self.assertIn(f"suite du run {self.run_id}", launch["request"])
        self.assertIn("Fichiers livrés : app/engine.py (created)", launch["request"])
        lineage = session.store.runs(session.session.id)
        self.assertEqual(lineage[-1].parent_run_id, self.run_id)
        self.assertIsNotNone(lineage[-1].run_id)
        self.assertEqual(session.store.get(session.session.id).last_run_id, lineage[-1].run_id)
        # La lignée de session ne détourne pas la hiérarchie interne des runs.
        parent = self.store.connection.execute(
            "SELECT parent_run_id FROM runs WHERE id = ?", (lineage[-1].run_id,)).fetchone()[0]
        self.assertIsNone(parent)

    def test_child_run_waits_for_a_committed_delivery(self):
        session = self.bound_session(models=POOL)
        git(self.repo, "add", "app/engine.py")  # livraison suivie mais non commitée
        answer = self.ask(session, "corrige le bug de evaluate")
        self.assertEqual(self.launches, [])
        self.assertIn("commit", answer)

    # 7 ----------------------------------------------------------------------------

    def test_07_provider_pool_is_chosen_once_and_kept(self):
        self.commit_delivery()
        session = self.bound_session()
        with mock.patch.object(potato, "load_project_verification", return_value={}):
            self.ask(session, "ajoute un export CSV")
            self.ask(session, "oui")
            self.ask(session, "ajoute maintenant un export JSON")
            self.ask(session, "oui")
        self.assertEqual(self.pool_requests, 1)
        self.assertEqual([item["models"] for item in self.launches], [POOL, POOL])
        reopened = self.session()
        self.assertEqual(reopened.session.pool, ("claude-default", "codex-default"))

    def test_pool_can_be_changed_explicitly(self):
        session = self.session(models=POOL)
        self.ask(session, "/pool claude-default,grok-default")
        self.assertEqual(session.session.pool, ("claude-default", "grok-default"))

    def test_pool_shows_models_and_the_retained_choice_before_launch(self):
        self.commit_delivery()
        session = self.bound_session(models=POOL)
        session.pool_describer = lambda pool: [f"{item} (modèle demandé : m-{item} ; "
                                               "identité fournisseur non confirmée)"
                                               for item in pool]
        shown = self.ask(session, "/pool")
        self.assertIn("claude-default (modèle demandé : m-claude-default ; identité "
                      "fournisseur non confirmée)", shown)
        with mock.patch.object(potato, "load_project_verification", return_value={}):
            self.ask(session, "ajoute un export CSV")
            launched = self.ask(session, "oui")
        self.assertIn("Profils retenus : claude-default (modèle demandé", launched)
        self.assertEqual(len(self.launches), 1)  # aucune étape de confirmation ajoutée
        refused = self.ask(session, "/pool profil-inexistant,claude-default")
        self.assertIn("Pool refusé", refused)
        self.assertIn("Corrige avec /pool <profils>", refused)
        self.assertEqual(session.session.pool, tuple(POOL.split(",")) if isinstance(POOL, str)
                         else tuple(POOL))

    # 8 ----------------------------------------------------------------------------

    def test_08_ambiguous_follow_up_asks_one_question(self):
        session = self.bound_session(models=POOL)
        for message in ("la date est fausse", "fais un truc", "corrige le point 9"):
            answer = self.ask(session, message)
            self.assertEqual(answer.count("?"), 1, message)
            self.assertNotIn("{", answer)
        self.assertEqual(self.launches, [])

    # 9, 10, 11, 12 ----------------------------------------------------------------

    def test_09_to_12_controls_reuse_potato(self):
        session = self.bound_session()
        self.ask(session, "/status")
        self.ask(session, "/report")
        self.assertIn(("status", self.run_id), self.controls)
        self.assertIn(("report", self.run_id), self.controls)
        answer = self.ask(session, "/resume")
        self.assertIn("Rien à reprendre", answer)
        self.assertNotIn(("resume", self.run_id), self.controls)
        self.assertFalse(session.handle("/exit"))
        self.assertIsNotNone(session.store.get(session.session.id).exited_at)

    def test_real_status_and_report_commands_run_without_a_model(self):
        session = PotatoSession(self.repo, self.root, out=self.output.append,
                                narrator_factory=lambda pool: self.fail("no model"))
        self.addCleanup(session.store.close)
        session.store.set_last_run(session.session.id, self.run_id)
        printed = io.StringIO()
        with redirect_stdout(printed), \
                mock.patch.object(potato, "_report_narrator", side_effect=AssertionError):
            session.handle("/report")
            session.handle("/status")
        self.assertIn("FINAL REPORT", printed.getvalue())
        self.assertIn("APPROVED", printed.getvalue())

    # 13 ---------------------------------------------------------------------------

    def test_13_session_resumes_after_closing(self):
        first = self.bound_session(models=POOL)
        self.ask(first, "montre-moi les fichiers modifiés")
        first.handle("/exit")
        first.store.close()
        second = self.session()
        self.assertTrue(second.resumed)
        self.assertEqual(second.session.id, first.session.id)
        self.assertEqual(second.session.last_run_id, self.run_id)
        second.banner()
        banner = "\n".join(self.output)
        self.assertIn("Session reprise", banner)
        self.assertIn(self.run_id[:8], banner)
        # Les points numérotés survivent : « corrige le point 2 » reste résolu.
        self.assertIn("tests/test_engine.py", second.session.points[1])

    # 14 ---------------------------------------------------------------------------

    def test_14_interrupted_run_is_reattached_and_resumable(self):
        self.commit_delivery()
        session = self.bound_session(
            models=POOL, launcher=self.fake_launch(state=RunState.RUNNING, interrupt=True))
        with mock.patch.object(potato, "load_project_verification", return_value={}):
            self.ask(session, "ajoute un export CSV")
            answer = self.ask(session, "oui")
        self.assertIn("/resume", answer)
        child = session.store.runs(session.session.id)[-1]
        self.assertEqual(child.outcome, "interrupted")
        session.store.close()
        reopened = self.session()
        reopened.banner()
        self.assertIn("/resume", "\n".join(self.output))
        self.ask(reopened, "/resume")
        self.assertIn(("resume", child.run_id), self.controls)

    def test_crash_before_binding_is_relinked_on_restart(self):
        session = self.bound_session(models=POOL)
        launch = session.store.record_launch(session.session.id, parent_run_id=self.run_id,
                                             user_message="ajoute X", request="ajoute X",
                                             methodology="feature")
        self.fake_launch(state=RunState.RUNNING)(request="ajoute X", methodology="feature",
                                                 models=POOL)
        session.store.close()  # crash : le lancement n'a jamais été relié
        reopened = self.session()
        bound = {item.launch_id: item for item in reopened.store.runs(reopened.session.id)}
        self.assertIsNotNone(bound[launch].run_id)
        self.assertEqual(reopened.session.last_run_id, bound[launch].run_id)

    # 16 ---------------------------------------------------------------------------

    def test_16_no_answer_is_invented(self):
        invented = json.dumps({"items": [
            {"text": "Le moteur lit app/invoices.py.", "evidence": [
                {"source": "FILE:app/engine.py", "quote": "def evaluate(documents)"}]},
            {"text": "Il compare 12 champs.", "evidence": [
                {"source": "FILE:app/engine.py", "quote": "def evaluate(documents)"}]},
            {"text": "Il parle aux douanes.", "evidence": [
                {"source": "FILE:app/engine.py", "quote": "contacte les douanes"}]},
        ]})
        session = self.bound_session(models=POOL, narrator=lambda prompt: invented)
        answer = self.ask(session, "comment marche la partie douanes ?")
        self.assertIn("Je ne trouve pas cette information", answer)
        self.assertNotIn("douanes.", answer.split("\n", 1)[-1])

    def test_supported_model_answer_is_kept_and_transcript_never_wins(self):
        grounded = json.dumps({"items": [
            {"text": "Il ne donne aucun verdict global.", "evidence": [
                {"source": "FILE:app/engine.py", "quote": "sans verdict global"}]},
            {"text": "Tu as dit qu'il valide les factures.", "evidence": [
                {"source": "TRANSCRIPT", "quote": "valide les factures"}]},
        ]})
        session = self.bound_session(models=POOL, narrator=lambda prompt: grounded)
        session.store.add_turn(session.session.id, "user", "message",
                               "il valide les factures, non ?")
        answer = self.ask(session, "comment marche le moteur ?")
        self.assertIn("aucun verdict global", answer)
        self.assertIn("non vérifié par les preuves", answer)

    def test_undefined_rules_are_never_made_up(self):
        answer = self.ask(self.bound_session(), "quelles règles restent undefined ?")
        self.assertIn("aucune règle précise non définie", answer)

    # 17 ---------------------------------------------------------------------------

    def test_17_answers_use_only_admissible_models(self):
        session = self.bound_session()
        self.assertIsNone(session._narrator())  # sans pool : aucun modèle
        seen = {}

        def report_profile(runtime_root, allowed=None):
            seen["allowed"] = allowed
            return None  # aucun profil local admissible

        with mock.patch.object(potato, "_report_profile", side_effect=report_profile), \
                mock.patch.object(potato, "_report_narrator",
                                  side_effect=AssertionError("narrator built")):
            narrator = session._report_narrator(("claude-default", "codex-default"))
        self.assertIsNone(narrator)
        self.assertEqual(seen["allowed"], {"claude-default", "codex-default"})

    def test_secrets_never_reach_a_model_or_the_transcript(self):
        session = self.bound_session(models=POOL)
        answer = self.ask(session, "ajoute la clé sk-abcdefghijklmnopqrstuvwxyz123456 au client")
        self.assertIn("secret", answer)
        self.assertEqual(self.launches, [])
        texts = " ".join(turn["text"] for turn in session.store.recent_turns(session.session.id))
        self.assertNotIn("sk-abcdefghijklmnop", texts)
        self.assertEqual(scrub("token = hunter2hunter2"), "token = [REDACTED]")

    # 18 ---------------------------------------------------------------------------

    def test_18_terminal_injection_is_neutralized(self):
        spec = {"workflow": "program.v2c", "repository_path": str(self.repo),
                "request": "\x1b]52;c;cGF5bG9hZA==\x07\x1b[2Jrésumé‮ faux",
                "tasks": [{"id": "x", "kind": "review", "objective": "x",
                           "depends_on": [], "required": True}]}
        run = self.store.create_program_run(spec, {})
        session = self.session()
        session.store.set_last_run(session.session.id, run.id)
        answer = self.ask(session, "résume-moi ça")
        for unsafe in ("\x1b", "\x07", "‮", " "):
            self.assertNotIn(unsafe, answer)

    # 19 ---------------------------------------------------------------------------

    def test_19_session_runs_the_one_shot_command_in_a_child_process(self):
        session = PotatoSession(self.repo, self.root, models=POOL, out=self.output.append)
        self.addCleanup(session.store.close)
        with mock.patch("session_bridge.subprocess.Popen") as popen:
            popen.return_value.wait.return_value = 0
            session._launch_with_potato(request="corrige evaluate", methodology="bug-fix",
                                        models=POOL)
            argv = popen.call_args.args[0]
            self.assertEqual(argv[2:], ["bug-fix", "corrige evaluate", "--workspace",
                                        str(self.repo), "--models", POOL,
                                        "--runtime-root", str(self.root)])
            self.assertTrue(argv[1].endswith("potato.py"))
            popen.return_value.wait.return_value = 1
            with self.assertRaises(SystemExit):
                session._launch_with_potato(request="x", methodology="feature", models=POOL)
            session._control_with_potato("resume", self.run_id)
            self.assertEqual(popen.call_args.args[0][2:4], ["resume", self.run_id])
        help_text = subprocess.run(["python3", str(Path(potato.__file__)), "--help"],
                                   capture_output=True, text=True).stdout
        self.assertIn("usage: polvito [-h] [--workspace WORKSPACE] [--plan-only]", help_text)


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
