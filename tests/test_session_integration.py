"""Potato Session : la dernière livraison est intégrée dans l'histoire du commit de départ."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import os
import sqlite3
import tempfile
import unittest
from unittest import mock

import potato
import session_bridge
from methodology import MethodologyCatalog
from program import ProgramCoordinator
from session import PotatoSession

try:  # modules importés, pas leurs classes : unittest ne relance pas leurs tests ici
    import tests.test_session as base
    import tests.test_verified_delivery as fixtures
except ImportError:
    import test_session as base
    import test_verified_delivery as fixtures

POOL, git = base.POOL, base.git
FOLLOW_UP = "ajoute un export CSV"
PROPOSAL = "Je lance ? (oui/non)"


class Harness(unittest.TestCase):
    """Dépôt réel, run APPROVED réel, livraison réelle, session réelle (lanceur factice)."""

    edits = None
    attributes = None

    def setUp(self):
        self.helper = fixtures.VerifiedDeliveryTests(
            "test_check_only_writes_nothing_and_records_nothing")
        self.helper.setUp()
        self.repo, self.root, self.store = self.helper.repo, self.helper.root, self.helper.store
        if self.attributes:
            (self.repo / ".gitattributes").write_bytes(self.attributes)
            git(self.repo, "add", ".gitattributes")
            git(self.repo, "commit", "-qm", "attributes")
            self.helper.base = git(self.repo, "rev-parse", "HEAD")
        self.output, self.launches = [], []

    def tearDown(self):
        self.helper.tearDown()

    def deliver(self, edits=None):
        self.run_id = self.helper.make_run(edits if edits is not None else self.edits)
        result = ProgramCoordinator(self.store, runtime_root=self.root).deliver(self.run_id)
        return result["status"]

    def commit(self, *paths, message="commit"):
        git(self.repo, "add", "-A", "--", *paths)
        git(self.repo, "commit", "-qm", message)
        return git(self.repo, "rev-parse", "HEAD")

    def follow_up(self, *, confirm=False):
        session = PotatoSession(
            self.repo, self.root, models=POOL, out=self.output.append,
            launcher=lambda **kwargs: self.launches.append(kwargs),
            control=lambda command, run_id: None, narrator_factory=lambda pool: None)
        self.addCleanup(session.store.close)
        session.store.set_last_run(session.session.id, self.run_id)
        session.session = session.store.get(session.session.id)
        start = len(self.output)
        with mock.patch.object(potato, "load_project_verification", return_value={}):
            session.handle(FOLLOW_UP)
            if confirm:
                session.handle("oui")
        self.session = session
        return "\n".join(self.output[start:])

    def proof(self):
        connection = sqlite3.connect(self.root / "runtime.db")
        try:
            return connection.execute(
                "SELECT artifact_id, integration_commit FROM potato_delivery_integrations "
                "WHERE run_id = ?", (self.run_id,)).fetchone()
        except sqlite3.OperationalError:  # table créée au premier contrôle seulement
            return None
        finally:
            connection.close()


class IntegrationTests(Harness):
    edits = {"app/engine.py": b"RULES = ('booking',)\n", "tests/test_engine.py": b"x = 1\n"}

    def test_h2_retouch_committed_after_the_delivery_is_allowed(self):
        self.assertEqual(self.deliver(), "applied")
        delivered = self.commit("app/engine.py", "tests/test_engine.py", message="delivery")
        (self.repo / "app" / "engine.py").write_bytes(b"RULES = ('booking', 'seal')\n")
        self.commit("app/engine.py", message="retouch")
        self.assertIn(PROPOSAL, self.follow_up())
        self.assertEqual(self.proof()[1], delivered)

    def test_h2_delivery_and_retouch_committed_before_the_first_check(self):
        self.deliver()
        delivered = self.commit("app/engine.py", "tests/test_engine.py", message="delivery")
        (self.repo / "tests" / "test_engine.py").write_bytes(b"x = 2\n")
        self.commit("tests/test_engine.py", message="retouch")
        self.assertIsNone(self.proof())  # aucune preuve mémorisée avant ce contrôle
        self.assertIn(PROPOSAL, self.follow_up())
        self.assertEqual(self.proof()[1], delivered)

    def test_h2_delivery_squashed_with_a_retouch_cannot_be_proven(self):
        self.deliver()
        (self.repo / "app" / "engine.py").write_bytes(b"RULES = ()\n")
        self.commit("app/engine.py", "tests/test_engine.py", message="squashed")
        answer = self.follow_up()
        self.assertIn("contenu différent de la livraison vérifiée : app/engine.py", answer)
        self.assertIn("/new", answer)
        self.assertEqual(self.launches, [])

    def test_h2_remembered_proof_is_dropped_when_its_commit_leaves_the_history(self):
        self.deliver()
        self.commit("app/engine.py", "tests/test_engine.py", message="delivery")
        self.assertIn(PROPOSAL, self.follow_up())
        git(self.repo, "reset", "-q", "--hard", self.helper.base)  # livraison retirée
        answer = self.follow_up()
        self.assertIn("absents du commit : app/engine.py, tests/test_engine.py", answer)
        self.assertEqual(self.launches, [])

    def test_h2_remembered_proof_is_bound_to_the_artifact(self):
        self.deliver()
        delivered = self.commit("app/engine.py", "tests/test_engine.py", message="delivery")
        connection = sqlite3.connect(self.root / "runtime.db")
        connection.executescript(
            "CREATE TABLE IF NOT EXISTS potato_delivery_integrations (run_id TEXT, workspace "
            "TEXT, artifact_id TEXT, artifact_sha256 TEXT, integration_commit TEXT, "
            "recorded_at TEXT, PRIMARY KEY (run_id, workspace));")
        connection.execute("INSERT INTO potato_delivery_integrations VALUES (?, ?, 'other', "
                           "'x', ?, 'now')", (self.run_id, str(self.repo), self.helper.base))
        connection.commit()
        connection.close()
        self.assertIn(PROPOSAL, self.follow_up())  # preuve étrangère ignorée, recherche refaite
        self.assertEqual(self.proof()[1], delivered)
        self.assertNotEqual(self.proof()[0], "other")

    def test_m1_checked_base_is_handed_to_the_launch(self):
        self.deliver()
        head = self.commit("app/engine.py", "tests/test_engine.py", message="delivery")
        self.follow_up(confirm=True)
        self.assertEqual(self.launches[0]["base_commit"], head)

    def test_l5_blocking_is_kept_in_the_transcript(self):
        self.deliver()
        self.follow_up()
        texts = [turn["text"] for turn in self.session.store.recent_turns(self.session.session.id)]
        self.assertTrue(any("absents du commit" in text for text in texts))


class RefusalTests(Harness):
    edits = {"app/engine.py": b"RULES = ()\n"}

    def test_h1_refusal_without_writing_does_not_condemn_the_session(self):
        self.run_id = self.helper.make_run(self.edits)
        (self.repo / "README.md").write_bytes(b"moved\n")
        self.commit("README.md", message="concurrent commit")  # la base du run a bougé
        result = ProgramCoordinator(self.store, runtime_root=self.root).deliver(self.run_id)
        self.assertEqual((result["status"], result["reason"]),
                         ("human_required", "target_base_changed"))
        self.assertFalse((self.repo / "app" / "engine.py").exists())  # rien d'écrit
        self.assertIn(PROPOSAL, self.follow_up())

    def test_h1_partial_write_stays_blocked_with_a_way_out(self):
        self.run_id = self.helper.make_run(self.edits)
        self.store.append_event(self.run_id, "delivery.human_required",
                                {"reason": "post_write_error", "detail": "disk full"})
        answer = self.follow_up()
        self.assertIn("écrite en partie (human_required : post_write_error)", answer)
        self.assertIn("git status", answer)
        self.assertIn("/new", answer)
        self.assertEqual(self.launches, [])

    def test_h1_refusal_after_a_successful_delivery_keeps_the_applied_evidence(self):
        self.deliver()
        self.commit("app/engine.py", message="delivery")
        self.store.append_event(self.run_id, "delivery.human_required",
                                {"reason": "applied_files_changed_since"})
        self.assertIn(PROPOSAL, self.follow_up())

    def test_l1_unreadable_run_blocks(self):
        self.deliver()
        self.commit("app/engine.py", message="delivery")
        with mock.patch.object(type(self.store), "get_run", side_effect=RuntimeError("corrupt")):
            answer = self.follow_up()
        self.assertIn("illisible", answer)
        self.assertEqual(self.launches, [])

    def test_l2_delivery_must_name_the_verified_artifact_and_digest(self):
        self.deliver()
        self.commit("app/engine.py", message="delivery")
        events = [event for event in self.store.list_events(self.run_id)
                  if event.event_type == "delivery.applied"]
        payload = dict(events[-1].payload, artifact_sha256="0" * 64)
        self.store.append_event(self.run_id, "delivery.applied", payload)
        answer = self.follow_up()
        self.assertIn("l'empreinte de l'artefact livré diffère", answer)
        self.assertEqual(self.launches, [])


class CrlfTests(Harness):
    attributes = b"*.txt eol=crlf\n"

    def test_h3_line_ending_conversion_is_not_a_difference(self):
        self.deliver({"app/notes.txt": b"a\nb\n"})
        self.assertIn(b"\r\n", (self.repo / "app" / "notes.txt").read_bytes())  # disque : CRLF
        self.commit("app/notes.txt", message="delivery")  # blob : LF
        self.assertIn(PROPOSAL, self.follow_up())


class ModeTests(Harness):
    def test_m2_lost_executable_bit_blocks(self):
        self.deliver()  # mixte : créé, modifié, supprimé, bin/run.sh exécutable
        git(self.repo, "add", "-A", "app", "bin")
        git(self.repo, "update-index", "--chmod=-x", "bin/run.sh")
        git(self.repo, "commit", "-qm", "delivery without the executable bit")
        git(self.repo, "checkout", "--", "bin/run.sh")
        git(self.repo, "config", "core.fileMode", "false")  # arbre propre malgré le mode disque
        answer = self.follow_up()
        self.assertIn("mode différent (bit exécutable) : bin/run.sh", answer)
        self.assertEqual(self.launches, [])

    def test_m2_mixed_delivery_with_modes_is_accepted(self):
        self.deliver()
        self.commit("app", "bin", message="delivery")
        self.assertIn(PROPOSAL, self.follow_up())


class ExpectedBaseTests(unittest.TestCase):
    """M1 : le run part du commit contrôlé, ou ne part pas."""

    def setUp(self):
        self.helper = fixtures.VerifiedDeliveryTests(
            "test_check_only_writes_nothing_and_records_nothing")
        self.helper.setUp()
        self.repo = self.helper.repo

    def tearDown(self):
        self.helper.tearDown()

    def test_child_refuses_a_moved_head_before_any_model_call(self):
        stale = self.helper.base
        (self.repo / "README.md").write_bytes(b"moved\n")
        git(self.repo, "commit", "-qam", "moved")
        with mock.patch.object(potato, "_prepare_models",
                               side_effect=AssertionError("model choice reached")), \
                self.assertRaises(SystemExit) as stop:
            potato.run_named_methodology_command("feature", [
                "x", "--workspace", str(self.repo), "--models", POOL,
                "--expected-base", stale])
        self.assertEqual(stop.exception.code, 3)

    def test_checked_base_is_used_without_reading_head_again(self):
        head = self.helper.base
        with tempfile.TemporaryDirectory() as runtime, \
                mock.patch.dict(os.environ, {"POTATO_RUNTIME_ROOT": runtime}), \
                mock.patch.object(potato, "_prepare_models", return_value=None), \
                mock.patch.object(potato, "_deferred_pool", return_value=None), \
                mock.patch.object(potato, "run_natural_request") as natural:
            potato.run_named_methodology_command("feature", [
                "x", "--workspace", str(self.repo), "--models", POOL, "--expected-base", head])
        self.assertEqual(natural.call_args.kwargs["base_commit"], head)

    def test_execution_uses_the_given_base(self):
        captured = {}

        def compile_stub(*_args, **kwargs):
            captured.update(kwargs)
            raise StopIteration

        real_run = potato.subprocess.run

        def no_head(command, *args, **kwargs):
            if "rev-parse" in command and "HEAD" in command:
                raise AssertionError("HEAD read again")
            return real_run(command, *args, **kwargs)

        decision = mock.Mock(selected_methodology="how", selection_source="natural")
        decision.as_dict.return_value = {}
        plan = mock.Mock()
        plan.as_dict.return_value = {}
        with mock.patch("playbooks.compile", side_effect=compile_stub), \
                mock.patch.object(potato.subprocess, "run", side_effect=no_head), \
                self.assertRaises(StopIteration):
            potato._execute_compiled_plan(
                "q", decision, plan, self.repo, self.helper.root,
                MethodologyCatalog(potato.ROOT), base_commit="c0ffee")
        self.assertEqual(captured["base_commit"], "c0ffee")

    def test_session_launch_pins_the_base_on_the_child_command(self):
        with mock.patch("session_bridge.subprocess.Popen") as popen:
            popen.return_value.wait.return_value = 0
            session_bridge.launch(self.repo, self.helper.root, request="x",
                                  methodology="feature", models=POOL, base_commit="abc123")
        argv = popen.call_args.args[0]
        self.assertEqual(argv[argv.index("--expected-base") + 1], "abc123")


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
