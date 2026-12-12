"""Potato Session : livraisons masquées par un run sans écriture, histoire réécrite, base exacte."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import potato
from program import ProgramCoordinator
from session import PotatoSession

try:  # modules importés, pas leurs classes : unittest ne relance pas leurs tests ici
    import tests.test_session_integration as integration
except ImportError:
    import test_session_integration as integration

POOL, git, PROPOSAL = integration.POOL, integration.git, integration.PROPOSAL


class LineageHarness(integration.Harness):
    """Session dont la lignée contient plusieurs runs, le plus récent en dernier."""

    def follow_up_after(self, *run_ids):
        session = PotatoSession(
            self.repo, self.root, models=POOL, out=self.output.append,
            launcher=lambda **kwargs: self.launches.append(kwargs),
            control=lambda command, run_id: None, narrator_factory=lambda pool: None)
        self.addCleanup(session.store.close)
        parent = None
        for run_id in run_ids:
            launch = session.store.record_launch(session.session.id, parent_run_id=parent,
                                                 user_message="x", request=run_id,
                                                 methodology="feature")
            session.store.bind_run(launch, run_id)
            session.store.set_outcome(launch, "finished")
            parent = run_id
        session.store.set_last_run(session.session.id, run_ids[-1])
        session.session = session.store.get(session.session.id)
        start = len(self.output)
        with mock.patch.object(potato, "load_project_verification", return_value={}):
            session.handle(integration.FOLLOW_UP)
        return "\n".join(self.output[start:])

    def apply(self, run_id):
        return ProgramCoordinator(self.store, runtime_root=self.root).deliver(run_id)


class HiddenDeliveryTests(LineageHarness):
    def test_1_refused_b_does_not_hide_a_after_a_reset_before_a(self):
        before_a = self.helper.base
        run_a = self.helper.make_run({"app/a.py": b"A = 1\n"})
        self.assertEqual(self.apply(run_a)["status"], "applied")
        self.helper.base = self.commit("app/a.py", message="integrate A")
        run_b = self.helper.make_run({"app/b.py": b"B = 1\n"})
        (self.repo / "README.md").write_bytes(b"concurrent\n")
        self.commit("README.md", message="concurrent")
        refused = self.apply(run_b)
        self.assertEqual((refused["status"], refused["reason"]),
                         ("human_required", "target_base_changed"))
        git(self.repo, "reset", "-q", "--hard", before_a)
        answer = self.follow_up_after(run_a, run_b)
        self.assertIn(f"La livraison du run {run_a[:8]}", answer)
        self.assertIn("absents du commit : app/a.py", answer)
        self.assertEqual(self.launches, [])

    def test_2_late_application_of_a_after_b_without_delivery_is_seen(self):
        run_a = self.helper.make_run({"app/a.py": b"A = 1\n"})  # approuvé, pas livré
        run_b = self.helper.make_run({"app/b.py": b"B = 1\n"})  # jamais livré
        self.assertEqual(self.apply(run_a)["status"], "applied")  # application tardive
        answer = self.follow_up_after(run_a, run_b)
        self.assertIn("absents du commit : app/a.py", answer)
        self.assertEqual(self.launches, [])

    def test_late_a_is_seen_even_when_b_was_delivered_and_integrated(self):
        run_a = self.helper.make_run({"app/a.py": b"A = 1\n"})
        run_b = self.helper.make_run({"app/b.py": b"B = 1\n"})
        self.assertEqual(self.apply(run_b)["status"], "applied")
        self.assertEqual(self.apply(run_a)["status"], "applied")
        self.commit("app/b.py", message="integrate B only")
        answer = self.follow_up_after(run_a, run_b)
        self.assertIn(f"La livraison du run {run_a[:8]}", answer)
        self.assertEqual(self.launches, [])

    def test_integrated_a_with_later_retouches_is_allowed_after_a_refused_b(self):
        run_a = self.helper.make_run({"app/a.py": b"A = 1\n"})
        self.apply(run_a)
        self.helper.base = self.commit("app/a.py", message="integrate A")
        run_b = self.helper.make_run({"app/b.py": b"B = 1\n"})
        (self.repo / "app" / "a.py").write_bytes(b"A = 2  # retouche\n")
        self.commit("app/a.py", message="retouch A")
        self.assertEqual(self.apply(run_b)["status"], "human_required")  # base bougée
        self.assertIn(PROPOSAL, self.follow_up_after(run_a, run_b))


class RewrittenHistoryTests(LineageHarness):
    def test_m1_deletion_is_never_found_in_a_commit_older_than_the_base(self):
        git(self.repo, "rm", "-q", "app/obsolete.py")
        old = self.commit(message="old: obsolete.py absent")
        (self.repo / "app" / "obsolete.py").write_bytes(b"OLD = True\n")
        self.helper.base = self.commit("app/obsolete.py", message="base: obsolete.py back")
        run = self.helper.make_run({"app/obsolete.py": None})
        self.assertEqual(self.apply(run)["status"], "applied")
        git(self.repo, "reset", "-q", "--hard", old)  # même état, mais avant la base
        answer = self.follow_up_after(run)
        self.assertIn("L'histoire du dépôt a été réécrite", answer)
        self.assertIn("/new", answer)
        self.assertEqual(self.launches, [])

    def test_rewritten_history_still_containing_the_delivery_is_not_a_block(self):
        # S1 (contrat V2) : ce cas était un faux blocage « histoire réécrite ».
        run = self.helper.make_run({"app/a.py": b"A = 1\n"})
        self.apply(run)
        self.commit("app/a.py", message="integrate")
        self.assertIn(PROPOSAL, self.follow_up_after(run))
        git(self.repo, "checkout", "-q", "--orphan", "rewritten")
        self.commit(".", message="rewritten root")  # même contenu, histoire sans la base
        self.assertIn(PROPOSAL, self.follow_up_after(run))

    def test_rewritten_history_without_the_delivery_explains_and_offers_new(self):
        run = self.helper.make_run({"app/a.py": b"A = 1\n"})
        self.apply(run)
        self.commit("app/a.py", message="integrate")
        git(self.repo, "checkout", "-q", "--orphan", "rewritten")
        (self.repo / "app" / "a.py").write_bytes(b"A = 0  # sans la livraison\n")
        self.commit(".", message="rewritten root")
        answer = self.follow_up_after(run)
        self.assertIn("L'histoire du dépôt a été réécrite", answer)
        self.assertIn("/new", answer)
        self.assertEqual(self.launches, [])


class ExpectedBaseFormatTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.repo = Path(self.temporary.name).resolve()
        git(self.repo, "init", "-q")
        (self.repo / "a.txt").write_text("a\n")
        git(self.repo, "add", "a.txt")
        git(self.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "a")
        git(self.repo, "tag", "v1")
        self.head = git(self.repo, "rev-parse", "HEAD")

    def tearDown(self):
        self.temporary.cleanup()

    def refused(self, value):
        with mock.patch.object(potato, "_prepare_models",
                               side_effect=AssertionError("model choice reached")), \
                self.assertRaises(SystemExit) as stop:
            potato.run_named_methodology_command("feature", [
                "x", "--workspace", str(self.repo), "--models", POOL, "--expected-base", value])
        return stop.exception.code

    def test_m2_moving_names_and_abbreviations_are_refused_before_models(self):
        branch = git(self.repo, "rev-parse", "--abbrev-ref", "HEAD")
        tree = git(self.repo, "rev-parse", "HEAD^{tree}")
        for value in ("HEAD", branch, "v1", self.head[:12], self.head.upper(), tree):
            self.assertEqual(self.refused(value), 3, value)

    def test_m2_full_commit_id_is_accepted(self):
        self.assertEqual(potato._require_expected_base(self.repo, self.head), self.head)

    def test_m2_sha256_repositories_use_their_own_width(self):
        other = Path(self.temporary.name) / "sha256"
        made = subprocess.run(["git", "init", "-q", "--object-format=sha256", str(other)],
                              capture_output=True)
        if made.returncode != 0:
            self.skipTest("git sans support SHA-256")
        (other / "a.txt").write_text("a\n")
        git(other, "add", "a.txt")
        git(other, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "a")
        head = git(other, "rev-parse", "HEAD")
        self.assertEqual(len(head), 64)
        self.assertEqual(potato._require_expected_base(other, head), head)
        with self.assertRaises(SystemExit):
            potato._require_expected_base(other, head[:40])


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
