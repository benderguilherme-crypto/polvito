"""Commit vérifié d'une livraison depuis `potato session` : conversation et contrôles.

Vrais dépôts et runtimes temporaires, vraie boucle de session, aucun modèle.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import os
import unittest

from session_commit_fixtures import DELIVERED, CommitFixture, git
from session_store import SessionStore

NOTHING = "Rien n'a été commité."
PROPOSAL = "Je commite cette livraison ? (oui/non)"


class ConversationTests(CommitFixture):
    def test_run_yes_never_commits_and_the_commit_holds_only_the_delivery(self):
        seen = {}

        def other_work_then_no():
            seen["head"] = self.head()
            (self.repo / "README.md").write_text("staged by the operator\n")
            git(self.repo, "add", "README.md")
            (self.repo / "tests" / "conftest.py").write_text("# unstaged edit\n")
            (self.repo / "scratch.txt").write_text("untracked\n")
            return "non"

        session, text = self.delivered_session(other_work_then_no, "/commit", "oui")
        self.assertEqual(seen["head"], self.helper.base)  # le « oui » du run n'a rien commité
        self.assertEqual(text.count(PROPOSAL), 2)
        self.assertEqual(self.changes(), DELIVERED)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD^"), self.helper.base)
        self.assertEqual(git(self.repo, "diff", "--cached", "--name-only"), "README.md")
        self.assertEqual(git(self.repo, "diff", "--name-only"), "tests/conftest.py")
        self.assertIn("?? scratch.txt", git(self.repo, "status", "--porcelain"))
        status = git(self.repo, "status", "--porcelain", "--", *DELIVERED)
        self.assertEqual(status, "")
        commit = self.head()
        self.assertIn(f"Commit {commit[:12]} créé sur", text)
        with SessionStore(self.root / "runtime.db") as store:
            turns = store.recent_turns(session.session.id, limit=50)
        self.assertTrue(any(turn["intent"] == "commit" and commit[:12] in turn["text"]
                            for turn in turns))

    def test_no_keeps_the_files_then_slash_commit_with_a_chosen_message(self):
        checks = {}

        def after_no():
            checks["head"] = self.head()
            checks["status"] = git(self.repo, "status", "--porcelain", "--", *DELIVERED)
            return "où en est-on ?"

        session, text = self.delivered_session("non", after_no, '/commit "feat: parseur maison"',
                                               "oui")
        self.assertEqual(checks["head"], self.helper.base)
        self.assertTrue(checks["status"])  # fichiers livrés toujours là, non commités
        self.assertEqual(text.count(PROPOSAL), 2)  # automatique, puis /commit ; jamais répété
        self.assertIn("les fichiers livrés restent en place", text)
        self.assertEqual(git(self.repo, "log", "-1", "--format=%B"), "feat: parseur maison")
        self.assertEqual(self.changes(), DELIVERED)

    def test_natural_phrase_uses_the_same_checks_and_confirmation(self):
        _, text = self.delivered_session("non", "commite la livraison", "oui")
        self.assertEqual(text.count(PROPOSAL), 2)
        self.assertEqual(self.changes(), DELIVERED)
        self.assertTrue(git(self.repo, "log", "-1", "--format=%s").startswith("feat: ajoute"))

    def test_next_request_is_blocked_before_and_unblocked_after_the_commit(self):
        session, _ = self.delivered_session("non")
        self.output.clear()
        self.assertFalse(session._ready_to_write("feature"))  # livraison non commitée
        session.handle("/commit")
        session.handle("oui")
        self.assertEqual(self.changes(), DELIVERED)
        self.assertTrue(session._ready_to_write("feature"))

    def test_pending_commit_confirmation_dies_with_the_terminal(self):
        session = self.session()
        session.handle("ajoute le parseur vérifié")
        session.handle("oui")
        self.assertIn(PROPOSAL, "\n".join(self.output))
        session.store.connection.execute(  # le terminal meurt sans /exit
            "UPDATE potato_sessions SET owner_json = NULL WHERE id = ?", (session.session.id,))
        reopened = self.session()
        self.assertIn("confirmation en attente", " ".join(reopened.notices))
        reopened.handle("oui")
        self.assertEqual(self.head(), self.helper.base)

    def test_unsafe_message_text_is_refused_and_rendering_stays_inert(self):
        _, text = self.delivered_session("non", '/commit "feat: \x1b]0;pwn\x07"')
        self.assertIn("caractères de contrôle", text)
        self.assertNotIn("\x1b", text)
        self.assertEqual(self.head(), self.helper.base)


class RefusalTests(CommitFixture):
    def refused(self, *answers, reason):
        index = self.index()
        _, text = self.talk(*answers)
        self.assertIn(reason, text)
        self.assertIn(NOTHING, text)
        self.assertEqual(self.head(), self.helper.base if not self.moved else self.moved)
        self.assertEqual(self.index(), index)
        return text

    def setUp(self):
        super().setUp()
        self.moved = None

    def deliver(self):
        self.delivered_session("non")
        self.output.clear()

    def test_without_delivery(self):
        self.refused("/commit", reason="Aucune livraison appliquée")

    def test_partial_delivery(self):
        self.deliver()
        from verified_delivery import STARTED
        self.store.append_event(self.runs[-1], STARTED, {})
        self.refused("/commit", reason="écrite en partie")

    def test_already_integrated(self):
        self.deliver()
        git(self.repo, "add", "-A", "--", *DELIVERED)
        git(self.repo, "commit", "-qm", "by hand")
        self.moved = self.head()
        self.refused("/commit", reason="déjà intégrée dans le commit")

    def test_squashed_history_containing_the_delivery_is_already_integrated(self):
        # S1 : la base a quitté l'histoire, mais un commit postérieur contient la livraison.
        self.deliver()
        git(self.repo, "add", "-A", "--", *DELIVERED)
        tree = git(self.repo, "write-tree")
        root = git(self.repo, "commit-tree", tree, "-m", "squash-merge")
        git(self.repo, "update-ref", "refs/heads/master", root)
        git(self.repo, "reset", "-q")
        self.moved = self.head()
        self.refused("/commit", reason="déjà intégrée dans le commit")

    def test_retouched_mode_changed_or_resurrected_files(self):
        self.deliver()
        cases = (("app/tw/one.py", lambda path: path.write_text("edited\n"), "contenu modifié"),
                 ("bin/run.sh", lambda path: path.chmod(0o644), "mode modifié"),
                 ("app/obsolete.py", lambda path: path.write_text("back\n"), "présent à nouveau"))
        for name, change, reason in cases:
            with self.subTest(name=name):
                target = self.repo / name
                saved = (target.read_bytes(), target.stat().st_mode) if target.exists() else None
                change(target)
                self.output.clear()
                self.refused("/commit", reason=reason)
                if saved is None:
                    target.unlink()
                else:
                    target.write_bytes(saved[0])
                    os.chmod(target, saved[1])

    def blob(self, text):
        source = self.repo.parent / "blob.txt"
        source.write_text(text)
        return git(self.repo, "hash-object", "-w", str(source))

    def test_delivered_path_staged_with_other_content(self):
        self.deliver()
        # Fichier sur le disque intact ; seul l'index porte un autre contenu.
        git(self.repo, "update-index", "--cacheinfo",
            f"100644,{self.blob('VALUE = 99')},app/existing.py")
        text = self.refused("/commit", reason="indexés avec un autre contenu")
        self.assertIn("app/existing.py", text)

    def test_index_conflict_detached_head_operation_lock_and_identity(self):
        self.deliver()
        oid = self.blob("conflict")
        import subprocess
        subprocess.run(["git", "-C", str(self.repo), "update-index", "--index-info"],
                       input="".join(f"100644 {oid} {stage}\tconflict.txt\n"
                                     for stage in (1, 2, 3)).encode(), check=True)
        self.refused("/commit", reason="conflits non résolus")
        git(self.repo, "rm", "-q", "--cached", "conflict.txt", check=False)
        self.output.clear()
        git(self.repo, "checkout", "-q", "--detach")
        self.refused("/commit", reason="HEAD est détaché")
        git(self.repo, "checkout", "-q", "-")
        for marker, reason in (("MERGE_HEAD", "merge"), ("index.lock", "index.lock")):
            with self.subTest(marker=marker):
                path = self.repo / ".git" / marker
                path.write_text(self.head() + "\n")
                self.output.clear()
                self.refused("/commit", reason=reason)
                path.unlink()
        git(self.repo, "config", "--unset", "user.email")
        self.output.clear()
        self.refused("/commit", reason="Identité Git manquante (user.email)")


class HeadTests(CommitFixture):
    def test_head_advanced_without_touching_delivered_paths_is_allowed_and_said(self):
        self.delivered_session("non")
        (self.repo / "README.md").write_text("later\n")
        git(self.repo, "add", "README.md")
        git(self.repo, "commit", "-qm", "unrelated")
        advanced = self.head()
        self.output.clear()
        _, text = self.talk("/commit", "oui")
        self.assertIn("HEAD a avancé depuis la base du run", text)
        self.assertIn("pas sur", text)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD^"), advanced)
        self.assertEqual(self.changes(), DELIVERED)

    def test_intermediate_commit_on_a_delivered_path_is_refused(self):
        self.delivered_session("non")
        source = self.repo.parent / "blob.txt"
        source.write_text("VALUE = 3\n")
        blob = git(self.repo, "hash-object", "-w", str(source))
        git(self.repo, "update-index", "--cacheinfo", f"100644,{blob},app/existing.py")
        git(self.repo, "commit", "-qm", "touches a delivered path")
        moved = self.head()
        self.output.clear()
        _, text = self.talk("/commit")
        self.assertIn("des commits ont modifié des chemins livrés : app/existing.py", text)
        self.assertEqual(self.head(), moved)

    def test_rewritten_history_is_refused(self):
        self.delivered_session("non")
        tree = git(self.repo, "rev-parse", "HEAD^{tree}")
        root = git(self.repo, "commit-tree", tree, "-m", "rewritten root")
        git(self.repo, "update-ref", "refs/heads/master", root)
        self.output.clear()
        _, text = self.talk("/commit")
        self.assertIn("l'histoire a été réécrite", text)
        self.assertEqual(self.head(), root)

    def test_changes_after_the_proposal_make_the_confirmation_stale(self):
        changes = {
            "index": lambda: git(self.repo, "add", "notes.txt"),
            "HEAD": lambda: git(self.repo, "commit", "-q", "--allow-empty", "-m", "moved"),
            "fichier": lambda: self.repo.joinpath("app/tw/one.py").write_text("late\n"),
        }
        for label, change in changes.items():
            with self.subTest(label=label):
                self.setUp()
                before = {}

                def change_then_yes():
                    change()
                    before["head"] = self.head()
                    return "oui"

                _, text = self.delivered_session(change_then_yes)
                self.assertIn(NOTHING, text)
                self.assertEqual(self.head(), before["head"])
                self.assertTrue("confirmation est périmée" in text
                                or "ne correspondent plus" in text)


if __name__ == "__main__":
    unittest.main()
