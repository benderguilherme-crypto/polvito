"""Un dossier interdit par la mission est protégé avec sa casse réelle : ses fichiers
existants, ceux qu'on y créerait (sous-dossiers compris), et ce qu'on y déplacerait ou
en sortirait. Un nom ressemblant n'est pas bloqué ; un nom ambigu ou introuvable est
refusé (mission_constraints)."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import mission_constraints
from mission_constraints import protected_by_mission
from tests.test_approval_reliability import project
from tests.test_mission_protections import SET_VALUE, MissionRunHarness
from tests.test_verification_repair import GOOD, git
from workspace import protected_matches


class FolderProhibitions(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.repo, _ = project(Path(self.directory.name))
        for path in ("Legacy/old.py", "Legacy/sub/deep.py", "LegacyTools/tool.py",
                     "OldLegacy/x.py", "MyModule/core.py", "Scripts/run.sh"):
            (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / path).write_text("X = 1\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "folders")
        self.base = git(self.repo, "rev-parse", "HEAD")

    def protect(self, mission):
        return protected_by_mission(mission, self.repo, self.base)

    def blocked(self, found, *paths):
        return protected_matches(paths, found.paths)

    # 1, 2, 3, 4 ------------------------------------------------------------------------

    def test_a_named_folder_protects_existing_new_and_nested_files_in_both_wordings(self):
        for mission in ("Ajoute slug() sans toucher le dossier Legacy.",
                        "Ajoute slug() sans toucher Legacy/."):
            with self.subTest(mission=mission):
                found = self.protect(mission)
                self.assertEqual(found.unresolved, ())
                for path in ("Legacy/old.py", "Legacy/new.py", "Legacy/sub/new.py",
                             "Legacy/sub/deep.py"):
                    self.assertTrue(self.blocked(found, path), path)

    # 5 ---------------------------------------------------------------------------------

    def test_mixed_case_folders_and_conventional_families_keep_their_real_case(self):
        for mission in ("Ajoute slug() sans modifier le dossier MyModule.",
                        "Ajoute slug() sans modifier MyModule/."):
            with self.subTest(mission=mission):
                found = self.protect(mission)
                self.assertTrue(self.blocked(found, "MyModule/new.py"))
                self.assertTrue(self.blocked(found, "MyModule/a/b.py"))
        found = self.protect("Ajoute slug() sans toucher aux scripts.")
        self.assertTrue(self.blocked(found, "Scripts/new.sh"))

    # 6 ---------------------------------------------------------------------------------

    def test_moving_a_file_into_or_out_of_the_folder_is_refused(self):
        found = self.protect("Ajoute slug() sans toucher le dossier Legacy.")
        # Un déplacement apparaît en suppression + création (`--no-renames`).
        self.assertEqual(self.blocked(found, "app.py", "Legacy/app.py"), ("Legacy/app.py",))
        self.assertEqual(self.blocked(found, "Legacy/old.py", "elsewhere/old.py"),
                         ("Legacy/old.py",))

    # 7 ---------------------------------------------------------------------------------

    def test_a_folder_with_a_similar_name_is_not_blocked(self):
        found = self.protect("Ajoute slug() sans toucher le dossier Legacy.")
        self.assertEqual(self.blocked(found, "LegacyTools/tool.py", "LegacyTools/new.py",
                                      "OldLegacy/x.py", "app.py", "legacy2/x.py"), ())

    # 8 ---------------------------------------------------------------------------------

    def test_a_precise_file_protects_that_file_not_its_folder(self):
        found = self.protect("Ajoute slug() sans modifier Legacy/old.py.")
        self.assertTrue(self.blocked(found, "Legacy/old.py"))
        self.assertEqual(self.blocked(found, "Legacy/new.py", "Legacy/sub/deep.py",
                                      "app.py"), ())

    # 9 ---------------------------------------------------------------------------------

    def test_new_tests_stay_allowed_when_only_existing_tests_are_protected(self):
        found = self.protect("Ajoute slug(). Ne modifie pas les tests existants.")
        self.assertTrue(self.blocked(found, "tests/test_app.py"))
        self.assertEqual(self.blocked(found, "tests/test_new.py"), ())

    # 10 --------------------------------------------------------------------------------

    def test_unknown_or_case_ambiguous_names_fail_closed(self):
        self.assertTrue(self.protect("Ajoute slug() sans toucher le dossier Archive.")
                        .unresolved)
        # Deux dossiers qui ne diffèrent que par la casse (dépôt sensible à la casse).
        files = ["Docs/a.md", "docs/b.md", "app.py"]
        with mock.patch.object(mission_constraints, "_base_files", return_value=files):
            for mission in ("Ajoute slug() sans toucher le dossier docs.",
                            "Ajoute slug() sans toucher docs/."):
                with self.subTest(mission=mission):
                    found = self.protect(mission)
                    self.assertTrue(found.unresolved, found)
                    self.assertEqual(found.paths, ())


class FolderProtectionRuns(MissionRunHarness):
    """Le chemin réel jusqu'au verdict : rédacteurs simulés, aucun modèle appelé."""

    def setUp(self):
        super().setUp()
        (self.source / "Legacy").mkdir()
        (self.source / "Legacy" / "old.py").write_text("OLD = 1\n")
        git(self.source, "add", ".")
        git(self.source, "commit", "-q", "-m", "legacy")
        self.base = git(self.source, "rev-parse", "HEAD")
        self.mission = SET_VALUE + " Ne touche pas au dossier Legacy."

    def test_creating_a_file_in_the_protected_folder_is_never_approved(self):
        for path in ("Legacy/new.py", "Legacy/sub/new.py"):
            with self.subTest(path=path):
                status, store, _ = self.run_program([("touch", path, "NEW = 1\n")] * 2)
                self.assertNotEqual(status.outcome["result"], "approved")
                first = self.rejections(store, status.run.id)[0]
                self.assertEqual(first["error_type"], "ProtectedPathError")
                self.assertIn(f"{path} (created)", first["error"])
                self.assertFalse((self.source / path).exists())

    def test_a_compliant_change_elsewhere_is_still_approved(self):
        status, store, _ = self.run_program([GOOD])
        self.assertEqual(status.outcome["result"], "approved")
        self.assertEqual(self.rejections(store, status.run.id), [])


if __name__ == "__main__":
    unittest.main()
