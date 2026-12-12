"""Commit de livraison : hooks refusés, courses, configurations refusées, pannes et reprise.

Vrais dépôts et runtimes temporaires, vraie boucle de session, aucun modèle. Chaque
cas vérifie l'état réel (fichiers, index, drapeaux, HEAD), pas seulement le message.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import sqlite3
import subprocess
import unittest
from unittest import mock

import session_commit
import session_commit_git
from session_commit_fixtures import DELIVERED, CommitFixture, git

NOTHING = "Rien n'a été commité."
README = "readme\n"  # contenu commité, aucun travail personnel en cours


class HookFixture(CommitFixture):
    """Dépôt sans travail personnel en cours, où l'on pose des hooks de commit."""

    def setUp(self):
        super().setUp()
        import shutil
        (self.repo / "notes.txt").unlink()
        shutil.rmtree(self.repo / ".serena")

    def commit(self):
        self.delivered_session("non")
        self.output.clear()
        self.index_before = self.index()
        _, text = self.talk("/commit", "oui")
        return text

    def assert_untouched(self, text):
        self.assertIn(NOTHING, text)
        self.assertEqual(self.head(), self.helper.base)
        self.assertEqual(self.index(), self.index_before)
        self.assertEqual((self.repo / "README.md").read_text(), README)


class HookTests(HookFixture):
    """Un hook actif tournerait sur du code écrit par un modèle : refus avant exécution."""

    def assert_refused_without_running(self, text, marker, names):
        self.assertIn(f"ce dépôt a des hooks actifs ({names})", text)
        self.assertIn("Polvito n'exécute aucun hook dans ce cas", text)
        self.assertNotIn("Je commite cette livraison", text)  # refusé dès la proposition
        self.assertFalse(marker.exists(), "un hook a été exécuté")
        self.assert_untouched(text)

    def test_every_applicable_hook_is_refused_before_running(self):
        marker = self.repo.parent / "hook-ran"
        for name in session_commit.HOOKS:
            self.hook(name, f"echo {name} >> '{marker}'\nexit 0\n")
        text = self.commit()
        self.assert_refused_without_running(
            text, marker, "commit-msg, post-commit, pre-commit, prepare-commit-msg")

    def test_a_post_commit_hook_alone_is_refused(self):
        marker = self.repo.parent / "hook-ran"
        self.hook("post-commit", f"touch '{marker}'\n")
        text = self.commit()
        self.assert_refused_without_running(text, marker, "post-commit")

    def test_hooks_of_a_custom_hooks_path_are_refused(self):
        marker = self.repo.parent / "hook-ran"
        self.hook("pre-commit", f"touch '{marker}'\n", self.repo / "custom-hooks")
        git(self.repo, "add", "custom-hooks")
        git(self.repo, "commit", "-q", "--no-verify", "-m", "hooks")
        git(self.repo, "config", "core.hooksPath", "custom-hooks")
        self.helper.base = self.head()
        text = self.commit()
        self.assert_refused_without_running(text, marker, "pre-commit")

    def test_hooks_fired_by_internal_git_commands_are_refused(self):
        # read-tree/update-index déclenchent post-index-change, update-ref
        # reference-transaction : ils tourneraient aussi sur la livraison.
        marker = self.repo.parent / "hook-ran"
        self.delivered_session("non")  # hooks posés après la livraison : seul /commit compte
        for name in ("post-index-change", "reference-transaction"):
            self.hook(name, f"echo {name} >> '{marker}'\n")
        self.output.clear()
        self.index_before = self.index()
        _, text = self.talk("/commit", "oui")
        self.assert_refused_without_running(
            text, marker, "post-index-change, reference-transaction")

    def test_fsmonitor_command_is_refused_before_running(self):
        marker = self.repo.parent / "hook-ran"
        monitor = self.hook("monitor", f"touch '{marker}'\n", self.repo.parent / "bin")
        self.delivered_session("non")
        self.output.clear()
        self.index_before = self.index()  # lu avant : la commande du test lancerait fsmonitor
        git(self.repo, "config", "core.fsmonitor", str(monitor))
        _, text = self.talk("/commit", "oui")
        self.assertIn("core.fsmonitor lance une commande", text)
        self.assertIn(NOTHING, text)
        self.assertFalse(marker.exists())
        git(self.repo, "config", "--unset", "core.fsmonitor")
        self.assert_untouched(text)

    def test_a_non_executable_hook_file_is_ignored_as_git_does(self):
        marker = self.repo.parent / "hook-ran"
        self.hook("pre-commit", f"touch '{marker}'\n").chmod(0o644)
        text = self.commit()
        self.assertIn("Commit ", text)
        self.assertNotIn(NOTHING, text)
        self.assertEqual(self.changes(), DELIVERED)
        self.assertFalse(marker.exists())

    def test_required_signature_is_honoured_not_skipped(self):
        git(self.repo, "config", "commit.gpgSign", "true")
        git(self.repo, "config", "gpg.program", "false")
        text = self.commit()
        self.assertIn("commit-tree a échoué", text)
        self.assert_untouched(text)


class ConfigTests(CommitFixture):
    def proposed(self):
        self.delivered_session("non")
        self.output.clear()

    def test_sparse_checkout_is_refused_before_any_mutation(self):
        self.proposed()
        git(self.repo, "config", "core.sparseCheckout", "true")
        index = git(self.repo, "ls-files", "-s", "-v")
        _, text = self.talk("/commit")
        self.assertIn("sparse-checkout", text)
        self.assertIn(NOTHING, text)
        self.assertEqual((self.head(), git(self.repo, "ls-files", "-s", "-v")),
                         (self.helper.base, index))

    def test_delivered_paths_with_index_flags_are_refused_and_flags_kept(self):
        self.proposed()
        git(self.repo, "update-index", "--skip-worktree", "app/existing.py")
        git(self.repo, "update-index", "--assume-unchanged", "app/obsolete.py")
        flags = git(self.repo, "ls-files", "-v", "app/existing.py", "app/obsolete.py")
        _, text = self.talk("/commit", "oui")
        self.assertIn("app/existing.py (skip-worktree)", text)
        self.assertIn("app/obsolete.py (assume-unchanged)", text)
        self.assertEqual(self.head(), self.helper.base)
        self.assertEqual(git(self.repo, "ls-files", "-v", "app/existing.py", "app/obsolete.py"),
                         flags)

    def test_flag_on_another_path_is_preserved_by_the_commit(self):
        self.proposed()
        git(self.repo, "update-index", "--assume-unchanged", "README.md")
        self.talk("/commit", "oui")
        self.assertEqual(self.changes(), DELIVERED)
        self.assertEqual(git(self.repo, "ls-files", "-v", "README.md"), "h README.md")

    def test_sha256_repository_is_refused_before_any_mutation(self):
        repo = self.repo.parent / "sha256"
        subprocess.run(["git", "init", "-q", "--object-format=sha256", str(repo)], check=True)
        git(repo, "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-q",
            "--allow-empty", "-m", "root")
        before = (git(repo, "rev-parse", "HEAD"), git(repo, "status", "--porcelain"))
        with self.assertRaises(session_commit.CommitRefused) as refused:
            session_commit._repository(repo.resolve())
        self.assertIn("SHA-256", refused.exception.lines[0])
        self.assertEqual((git(repo, "rev-parse", "HEAD"), git(repo, "status", "--porcelain")),
                         before)


class RaceTests(HookFixture):
    def proposed(self):
        self.delivered_session("non")
        self.output.clear()

    def test_index_lock_taken_just_before_the_commit_refuses_cleanly(self):
        self.proposed()
        clean = session_commit_git._clean_message
        lock = self.repo / ".git" / "index.lock"

        def then_lock(*args, **kwargs):
            message = clean(*args, **kwargs)
            lock.write_text("someone else\n")
            return message

        with mock.patch.object(session_commit_git, "_clean_message", then_lock):
            _, text = self.talk("/commit", "oui")
        self.assertIn("L'index Git est verrouillé", text)
        self.assertIn(NOTHING, text)
        self.assertEqual(self.head(), self.helper.base)
        self.assertEqual(lock.read_text(), "someone else\n")  # jamais le verrou d'un autre

    def test_branch_moving_at_the_last_moment_adds_nothing_to_it(self):
        self.proposed()
        journal = session_commit_git._write_journal
        moved = {}

        def race(database, commit, plan, state):
            journal(database, commit, plan, state)
            if state == "created":
                # Un `git commit` concurrent est bloqué par le verrou de l'index…
                blocked = subprocess.run(["git", "-C", str(self.repo), "commit", "-q",
                                          "--allow-empty", "-m", "x"], capture_output=True)
                moved["blocked"] = blocked.returncode != 0
                # …mais un outil qui écrit seulement la référence peut encore la déplacer.
                other = git(self.repo, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "race")
                git(self.repo, "update-ref", "refs/heads/master", other)
                moved["head"] = other

        index = self.index()
        with mock.patch.object(session_commit_git, "_write_journal", race):
            _, text = self.talk("/commit", "oui")
        self.assertTrue(moved["blocked"])
        self.assertIn("ne lui a pas été ajouté", text)
        self.assertNotIn(NOTHING, text)  # un objet commit a été créé : on le dit autrement
        self.assertEqual(self.head(), moved["head"])
        self.assertEqual(self.index(), index)


class CrashTests(CommitFixture):
    def table(self, query):
        connection = sqlite3.connect(self.root / "runtime.db")
        try:
            return connection.execute(query).fetchall()
        finally:
            connection.close()

    def broken_index_commit(self):
        self.delivered_session("non")
        self.output.clear()
        with mock.patch.object(session_commit_git, "_write_index",
                               side_effect=OSError("disque plein")):
            _, text = self.talk("/commit", "oui")
        return text

    def test_index_failure_reports_the_commit_then_resume_aligns_without_duplicate(self):
        text = self.broken_index_commit()
        commit = self.head()
        self.assertIn(f"Commit {commit} créé sur master, mais l'index n'a pas pu être aligné",
                      text)
        self.assertIn("Polvito alignera l'index", text)
        self.assertNotIn("git reset", text)
        self.assertNotIn(NOTHING, text)
        self.assertFalse((self.repo / ".git" / "index.lock").exists())
        count = self.commit_count()
        self.output.clear()
        _, resumed = self.talk("/commit")
        self.assertIn(f"Commit de livraison {commit[:12]} retrouvé", resumed)
        self.assertIn("Index aligné sur ce commit pour : app/existing.py", resumed)
        self.assertIn("déjà intégrée dans le commit", resumed)
        self.assertEqual(self.commit_count(), count)
        self.assertEqual(git(self.repo, "status", "--porcelain", "--", *DELIVERED), "")

    def test_resume_preserves_a_path_restaged_after_the_incident(self):
        self.broken_index_commit()
        commit = self.head()
        source = self.repo.parent / "partial.txt"
        source.write_text("VALUE = 2  # indexé seulement\n")
        blob = git(self.repo, "hash-object", "-w", str(source))
        git(self.repo, "update-index", "--cacheinfo", f"100644,{blob},app/existing.py")
        self.output.clear()
        _, text = self.talk("/status")
        self.assertIn("Laissé(s) tel(s) quel(s) dans l'index : app/existing.py", text)
        self.assertIn("git diff --cached -- app/existing.py", text)
        self.assertNotIn("git reset", text)
        self.assertEqual(git(self.repo, "ls-files", "-s", "app/existing.py").split()[1], blob)
        self.assertEqual(git(self.repo, "status", "--porcelain", "--", "app/tw/one.py",
                             "bin/run.sh", "app/obsolete.py"), "")
        self.assertEqual(self.head(), commit)

    def test_object_prepared_but_never_added_records_no_integration(self):
        self.delivered_session("non")
        self.output.clear()
        journal = session_commit_git._write_journal

        def crash(database, commit, plan, state):
            journal(database, commit, plan, state)
            if state == "created":
                raise RuntimeError("tué avant update-ref")

        with mock.patch.object(session_commit_git, "_write_journal", crash):
            _, text = self.talk("/commit", "oui")
        self.assertIn("Aucun commit de livraison n'a été retrouvé sur la branche", text)
        self.assertEqual(self.head(), self.helper.base)
        self.assertEqual(self.table("SELECT state FROM potato_delivery_commits"),
                         [("abandoned",)])
        self.assertEqual(self.table("SELECT * FROM potato_delivery_integrations"), [])
        self.output.clear()
        self.talk("/commit", "oui")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD^"), self.helper.base)
        self.assertEqual(self.changes(), DELIVERED)

    def test_crash_between_branch_and_journal_is_recovered_and_aligned(self):
        self.delivered_session("non")
        self.output.clear()
        journal = session_commit_git._write_journal

        def crash(database, commit, plan, state):
            if state == "branch_updated":
                raise RuntimeError("processus tué")
            journal(database, commit, plan, state)

        with mock.patch.object(session_commit_git, "_write_journal", crash):
            _, text = self.talk("/commit", "oui")
        commit = self.head()
        self.assertIn("Commit interrompu par une erreur", text)
        self.assertIn(f"Commit de livraison {commit[:12]} retrouvé", text)
        self.assertNotIn(NOTHING, text)
        self.assertEqual(self.table("SELECT commit_sha, state FROM potato_delivery_commits"),
                         [(commit, "recorded")])
        self.assertEqual(git(self.repo, "status", "--porcelain", "--", *DELIVERED), "")
        count = self.commit_count()
        self.output.clear()
        _, again = self.talk("/commit")
        self.assertIn("déjà intégrée", again)
        self.assertEqual(self.commit_count(), count)


if __name__ == "__main__":
    unittest.main()
