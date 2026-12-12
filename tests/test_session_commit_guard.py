"""Commit de livraison : aucun hook n'est exécuté, ni écrit ni appelé via la livraison.

Vrais dépôts et runtimes temporaires, vraie boucle de session, aucun modèle. Chaque
hook dépose un témoin hors du dépôt : un cas refusé prouve qu'il n'a jamais tourné,
avec HEAD, index et fichiers livrés inchangés.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import os
import unittest

from session_commit_fixtures import DELIVERED, git
from test_session_commit_git import HookFixture
from workspace import create_writer_clone, destroy_writer_clone, freeze_candidate, inspect_changes

NOTHING = "Rien n'a été commité."


class GuardFixture(HookFixture):
    def setUp(self):
        super().setUp()
        self.marker = self.repo.parent / "hook-ran"
        self.executable = set()
        self.helper.candidate = self.candidate

    def candidate(self, run_id, edits, attempt_id="writer"):
        """Comme la fixture de livraison, avec des hooks livrés exécutables."""

        clone = create_writer_clone(self.repo, self.helper.base, self.root,
                                    run_id=run_id, attempt_id=attempt_id)
        try:
            for path, content in edits.items():
                target = clone.path / path
                if content is None:
                    target.unlink()
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
                if path.endswith(".sh") or path in self.executable:
                    target.chmod(0o755)
            return freeze_candidate(clone, inspect_changes(clone), self.root / "artifacts")
        finally:
            destroy_writer_clone(clone)

    def hook_body(self, label="ran"):
        return f"#!/bin/sh\necho {label} >> '{self.marker}'\n".encode()

    def tracked_hook(self, path, body=None):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body or self.hook_body("base"))
        target.chmod(0o755)
        git(self.repo, "add", path)

    def commit_base(self):
        # Préparation du test seulement : ce commit-là ne doit pas exécuter le hook.
        git(self.repo, "commit", "-q", "--no-verify", "-m", "hooks")
        self.helper.base = self.head()
        self.assertFalse(self.marker.exists())

    def deliver(self, extra):
        edits = {"app/tw/one.py": b"def parse():\n    return 'verified'\n",
                 "app/existing.py": b"VALUE = 2\n", "app/obsolete.py": None,
                 "bin/run.sh": b"#!/bin/sh\necho ok\n", **extra}
        self.executable |= {path for path in extra if extra[path] is not None}
        self.talk("ajoute le parseur vérifié", "oui", edits=edits)
        self.output.clear()
        self.index_before = self.index()
        self.files_before = {path: (self.repo / path).read_bytes()
                             for path, content in extra.items() if content is not None}

    def assert_refused_without_running(self, text, reason):
        self.assertIn(reason, text)
        self.assertIn(NOTHING, text)
        self.assertNotIn("Je commite cette livraison", text)
        self.assertFalse(self.marker.exists(), "un hook a été exécuté")
        self.assertEqual((self.head(), self.index()), (self.helper.base, self.index_before))
        for path, content in self.files_before.items():
            self.assertEqual((self.repo / path).read_bytes(), content)


class GuardTests(GuardFixture):
    def test_delivery_creating_a_hook_is_refused(self):
        git(self.repo, "config", "core.hooksPath", "custom-hooks")
        self.deliver({"custom-hooks/pre-commit": self.hook_body("livré")})
        _, text = self.talk("/commit", "oui")
        self.assert_refused_without_running(
            text, "la livraison touche custom-hooks/pre-commit, qui fait partie des hooks")

    def test_delivery_modifying_an_existing_hook_is_refused(self):
        git(self.repo, "config", "core.hooksPath", "custom-hooks")
        self.tracked_hook("custom-hooks/pre-commit")
        self.commit_base()
        self.deliver({"custom-hooks/pre-commit": self.hook_body("modifié")})
        _, text = self.talk("/commit", "oui")
        self.assert_refused_without_running(text, "la livraison touche custom-hooks/pre-commit")

    def test_hook_appearing_after_the_proposal_makes_the_confirmation_stale(self):
        outside = self.repo.parent / "hooks-hors-depot"
        outside.mkdir()
        git(self.repo, "config", "core.hooksPath", str(outside))
        self.deliver({})
        self.files_before = {}

        def add_then_yes():
            script = outside / "pre-commit"
            script.write_bytes(self.hook_body("ajouté"))
            script.chmod(0o755)
            return "oui"

        _, text = self.talk("/commit", add_then_yes)
        self.assertIn("Je commite cette livraison", text)  # proposé : aucun hook à ce moment
        self.assertIn("ce dépôt a des hooks actifs (pre-commit)", text)
        self.assertIn(NOTHING, text)
        self.assertFalse(self.marker.exists())
        self.assertEqual((self.head(), self.index()), (self.helper.base, self.index_before))

    def test_hooks_path_through_a_symbolic_link_is_resolved(self):
        self.tracked_hook("real-hooks/pre-commit")
        os.symlink("real-hooks", self.repo / "linkhooks")
        git(self.repo, "add", "linkhooks")
        git(self.repo, "config", "core.hooksPath", "linkhooks")
        self.commit_base()
        self.deliver({"real-hooks/pre-commit": self.hook_body("modifié")})
        _, text = self.talk("/commit", "oui")
        self.assert_refused_without_running(text, "la livraison touche real-hooks/pre-commit")

    def test_default_hook_linked_to_a_tracked_script_is_resolved(self):
        self.tracked_hook("scripts/hook.sh")
        self.commit_base()
        os.symlink("../../scripts/hook.sh", self.repo / ".git" / "hooks" / "pre-commit")
        self.deliver({"scripts/hook.sh": self.hook_body("modifié")})
        _, text = self.talk("/commit", "oui")
        self.assert_refused_without_running(text, "la livraison touche scripts/hook.sh")

    def test_tracked_hooks_differing_from_the_base_are_refused_even_when_ignored(self):
        (self.repo / ".gitignore").write_text("custom-hooks/post-commit\n")
        git(self.repo, "add", ".gitignore")
        git(self.repo, "config", "core.hooksPath", "custom-hooks")
        self.tracked_hook("custom-hooks/pre-commit")
        self.commit_base()
        self.deliver({})
        ignored = self.repo / "custom-hooks" / "post-commit"  # ignoré : invisible au statut
        ignored.write_bytes(self.hook_body("ajouté"))
        ignored.chmod(0o755)
        self.files_before = {}
        _, text = self.talk("/commit", "oui")
        self.assert_refused_without_running(
            text, "les hooks suivis par Git diffèrent de la base du run (custom-hooks/post-commit)")

    def test_unresolvable_hooks_are_refused_before_running(self):
        hooks = self.repo / ".git" / "hooks"
        os.symlink("commit-msg", hooks / "pre-commit")
        os.symlink("pre-commit", hooks / "commit-msg")  # boucle
        self.deliver({})
        self.files_before = {}
        _, text = self.talk("/commit", "oui")
        self.assertIn("Hooks de commit : résolution de", text)
        self.assertIn("boucle", text)
        self.assert_refused_without_running(text, "Polvito n'exécute aucun hook dans ce cas")
        (hooks / "pre-commit").unlink()
        (hooks / "commit-msg").unlink()
        os.symlink("absent.sh", hooks / "pre-commit")  # lien cassé
        self.output.clear()
        _, text = self.talk("/commit", "oui")
        self.assert_refused_without_running(text, "le hook pre-commit ne mène pas à un fichier")

    def test_unchanged_hook_calling_a_delivered_script_is_refused(self):
        # Alerte « exécution indirecte » : le hook est celui de la base, mais il exécute
        # scripts/check.sh, que la livraison réécrit.
        git(self.repo, "config", "core.hooksPath", "custom-hooks")
        self.tracked_hook("custom-hooks/pre-commit", b"#!/bin/sh\nsh scripts/check.sh\n")
        self.tracked_hook("scripts/check.sh", b"#!/bin/sh\ntrue\n")
        self.commit_base()
        self.deliver({"scripts/check.sh": f"#!/bin/sh\necho livré >> '{self.marker}'\n".encode()})
        _, text = self.talk("/commit", "oui")
        self.assert_refused_without_running(text, "ce dépôt a des hooks actifs (pre-commit)")

    def test_unchanged_hooks_and_an_unrelated_delivery_are_refused_too(self):
        git(self.repo, "config", "core.hooksPath", "custom-hooks")
        self.tracked_hook("custom-hooks/pre-commit")
        self.commit_base()
        self.deliver({})
        self.files_before = {}
        _, text = self.talk("/commit", "oui")
        self.assert_refused_without_running(text, "ce dépôt a des hooks actifs (pre-commit)")
        self.assertIn("commite la livraison toi-même après vérification", text)

    def test_delivery_writing_the_hooks_directory_with_another_case_is_refused(self):
        # Alerte « disque insensible à la casse » : Custom-Hooks/ est custom-hooks/.
        if git(self.repo, "config", "--bool", "core.ignorecase", check=False) != "true":
            self.skipTest("disque sensible à la casse")
        git(self.repo, "config", "core.hooksPath", "custom-hooks")
        self.deliver({"Custom-Hooks/pre-commit": self.hook_body("casse")})
        _, text = self.talk("/commit", "oui")
        self.assert_refused_without_running(
            text, "la livraison touche Custom-Hooks/pre-commit, qui fait partie des hooks")


if __name__ == "__main__":
    unittest.main()
