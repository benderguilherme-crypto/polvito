"""Potato Session : le commit de départ d'un run de suite contient la livraison précédente."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import os
import subprocess
import unittest
from unittest import mock

import potato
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


class DeliveryInHeadTests(base.SessionFixture, unittest.TestCase):
    """Livraison du fixture : deux fichiers créés, appliqués, non suivis."""

    def follow_up(self, session):
        with mock.patch.object(potato, "load_project_verification", return_value={}):
            return self.ask(session, FOLLOW_UP)

    def test_1_created_only_delivery_left_untracked_blocks(self):
        session = self.bound_session(models=POOL)
        answer = self.follow_up(session)
        self.assertIn("absents du commit : app/engine.py, tests/test_engine.py", answer)
        self.assertNotIn("Je lance ?", answer)
        self.assertEqual(self.launches, [])

    def test_3_4_fully_committed_delivery_allows_the_launch(self):
        # Fichiers non suivis préexistants, sans rapport avec la livraison : tolérés.
        untracked = git(self.repo, "status", "--porcelain", "--untracked-files=all")
        self.assertIn("?? notes.txt", untracked)
        self.assertIn("?? .serena/cache", untracked)
        self.commit_delivery()
        session = self.bound_session(models=POOL)
        self.assertIn("Je lance ? (oui/non)", self.follow_up(session))
        with mock.patch.object(potato, "load_project_verification", return_value={}):
            self.ask(session, "oui")
        self.assertEqual(len(self.launches), 1)

    def test_5_altered_committed_content_blocks(self):
        (self.repo / "app" / "engine.py").write_bytes(b"RULES = ()\n")
        self.commit_delivery()
        answer = self.follow_up(self.bound_session(models=POOL))
        self.assertIn("contenu différent de la livraison vérifiée : app/engine.py", answer)
        self.assertEqual(self.launches, [])

    def test_5_missing_artifact_evidence_blocks_explicitly(self):
        self.commit_delivery()
        self.helper.frozen.package_path.unlink()
        answer = self.follow_up(self.bound_session(models=POOL))
        self.assertIn("Impossible de vérifier la livraison du run", answer)
        self.assertIn("/new", answer)
        self.assertIn("artefact vérifié illisible", answer)
        self.assertEqual(self.launches, [])

    def test_5_delivery_event_without_files_blocks(self):
        self.commit_delivery()
        self.store.append_event(self.run_id, "delivery.applied", {"files": {}})
        answer = self.follow_up(self.bound_session(models=POOL))
        self.assertIn("ne désigne pas l'artefact vérifié", answer)
        self.assertEqual(self.launches, [])

    def test_5_interrupted_delivery_blocks(self):
        self.commit_delivery()
        self.store.append_event(self.run_id, "delivery.apply_started", {})
        answer = self.follow_up(self.bound_session(models=POOL))
        self.assertIn("écrite en partie (apply_interrupted", answer)
        self.assertIn("/new", answer)
        self.assertEqual(self.launches, [])

    def test_5_unexpected_verification_error_blocks(self):
        self.commit_delivery()
        with mock.patch("session_delivery._tree", side_effect=OSError("git absent")):
            answer = self.follow_up(self.bound_session(models=POOL))
        self.assertIn("Impossible de vérifier", answer)
        self.assertIn("git absent", answer)
        self.assertEqual(self.launches, [])

    def test_6_change_between_proposal_and_confirmation_is_rechecked(self):
        self.commit_delivery()
        session = self.bound_session(models=POOL)
        self.assertIn("Je lance ? (oui/non)", self.follow_up(session))
        # Entre la proposition et le « oui », le fichier livré quitte le commit.
        git(self.repo, "rm", "-q", "--cached", "tests/test_engine.py")
        git(self.repo, "commit", "-q", "--amend", "--no-edit")
        with mock.patch.object(potato, "load_project_verification", return_value={}):
            answer = self.ask(session, "oui")
        self.assertIn("absents du commit : tests/test_engine.py", answer)
        self.assertEqual(self.launches, [])

    def test_delivery_is_checked_even_after_a_readonly_run(self):
        session = self.bound_session(models=POOL)
        launch = session.store.record_launch(session.session.id, parent_run_id=None,
                                             user_message="x", request="x",
                                             methodology="feature")
        session.store.bind_run(launch, self.run_id)
        readonly = self.store.create_program_run({
            "workflow": "program.v2c", "request": "explique", "repository_path": str(self.repo),
            "methodology_binding": {"execution_role": "readonly"},
            "tasks": [{"id": "x", "kind": "review", "objective": "x", "depends_on": [],
                       "required": True}]}, {})
        session.store.set_last_run(session.session.id, readonly.id)
        session.session = session.store.get(session.session.id)
        self.assertIn("absents du commit", self.follow_up(session))
        self.assertEqual(self.launches, [])


class MixedDeliveryFixture:
    """Livraison mixte : un fichier créé, un modifié, un supprimé, un script créé."""

    def setUp(self):
        self.helper = fixtures.VerifiedDeliveryTests(
            "test_check_only_writes_nothing_and_records_nothing")
        self.helper.setUp()
        self.repo, self.root, self.store = self.helper.repo, self.helper.root, self.helper.store
        self.run_id = self.helper.make_run()  # app/tw/one.py, app/existing.py, -obsolete, bin/run.sh
        coordinator = ProgramCoordinator(self.store, runtime_root=self.root)
        self.assertEqual(coordinator.deliver(self.run_id)["status"], "applied")
        self.output, self.launches = [], []

    def tearDown(self):
        self.helper.tearDown()

    def session(self):
        session = PotatoSession(
            self.repo, self.root, models=POOL, out=self.output.append,
            launcher=lambda **kwargs: self.launches.append(kwargs),
            control=lambda command, run_id: None, narrator_factory=lambda pool: None)
        self.addCleanup(session.store.close)
        session.store.set_last_run(session.session.id, self.run_id)
        session.session = session.store.get(session.session.id)
        return session

    def follow_up(self):
        start = len(self.output)
        with mock.patch.object(potato, "load_project_verification", return_value={}):
            self.session().handle(FOLLOW_UP)
        return "\n".join(self.output[start:])


class MixedDeliveryTests(MixedDeliveryFixture, unittest.TestCase):
    def test_2_partially_committed_delivery_blocks_with_its_paths(self):
        git(self.repo, "add", "app/existing.py", "app/obsolete.py", "bin/run.sh")
        git(self.repo, "commit", "-qm", "partial")
        answer = self.follow_up()
        self.assertIn("absents du commit : app/tw/one.py", answer)
        self.assertNotIn("bin/run.sh", answer)
        self.assertEqual(self.launches, [])

    def test_uncommitted_deletion_blocks(self):
        git(self.repo, "add", "app/tw/one.py", "app/existing.py", "bin/run.sh")
        git(self.repo, "commit", "-qm", "without the deletion")
        git(self.repo, "checkout", "--", "app/obsolete.py")  # arbre propre, suppression perdue
        answer = self.follow_up()
        self.assertIn("suppressions non commitées : app/obsolete.py", answer)
        self.assertEqual(self.launches, [])

    def test_mixed_delivery_fully_committed_is_accepted(self):
        git(self.repo, "add", "-A", "app", "bin")
        git(self.repo, "commit", "-qm", "delivered")
        self.assertIn("Je lance ? (oui/non)", self.follow_up())

    def test_existing_dirty_tree_check_still_runs_first(self):
        answer = self.follow_up()  # modification et suppression suivies, non commitées
        self.assertIn("modifications non commitées", answer)
        self.assertNotIn("absents du commit", answer)
        self.assertEqual(self.launches, [])


class RewrittenHistoryTests(MixedDeliveryFixture, unittest.TestCase):
    """S1 : base de la livraison sortie de l'histoire (squash-merge, rebase, amend).

    Avant correction, tout run de suite était bloqué (« l'histoire a été réécrite »)
    même quand HEAD contient exactement la livraison."""

    def delivered(self, *amend):
        git(self.repo, "add", "-A", "app", "bin")
        git(self.repo, "commit", "-q", *amend, "-m", "delivered")

    def assert_launch_offered(self):
        answer = self.follow_up()
        self.assertIn("Je lance ? (oui/non)", answer)
        self.assertNotIn("réécrite", answer)

    def assert_blocked(self):
        answer = self.follow_up()
        self.assertIn("n'est plus dans l'histoire", answer)
        self.assertNotIn("Je lance ?", answer)
        self.assertEqual(self.launches, [])

    def test_base_amended_with_the_delivery_is_integrated(self):
        self.delivered("--amend")
        self.assertNotEqual(git(self.repo, "rev-parse", "HEAD"), self.helper.base)
        self.assert_launch_offered()

    def test_squashed_history_containing_the_delivery_is_integrated(self):
        self.delivered()
        git(self.repo, "checkout", "-q", "--orphan", "squashed")
        git(self.repo, "commit", "-qm", "squash-merge")
        self.assert_launch_offered()

    def test_another_branch_without_the_delivery_still_blocks(self):
        self.delivered()
        git(self.repo, "checkout", "-q", "-b", "other", self.helper.base)
        git(self.repo, "commit", "-q", "--amend", "--allow-empty", "-m", "rewritten base")
        self.assert_blocked()

    def test_a_commit_dated_before_the_delivery_is_never_its_integration(self):
        git(self.repo, "add", "-A", "app", "bin")
        env = {**os.environ, "GIT_COMMITTER_DATE": "2001-01-01T00:00:00Z"}
        subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "--amend", "-m", "old"],
                       check=True, capture_output=True, env=env)
        self.assert_blocked()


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
