"""`/setup` lit la configuration comme les runs, ou refuse avant tout effet.

Contre-exemples reproduits (revue de l'alerte « parser-differential in
project_setup_run.py », 13 oct.) :

1. un `.potato/verification.json` valide de plus de 400 000 octets était « absent »
   pour /setup (lecture bornée) et valide pour les runs : /setup proposait d'exécuter
   d'autres recettes puis d'écraser le fichier que les runs utilisent ;
2. une session ouverte dans un sous-dossier : /setup lisait et écrivait la
   configuration de la racine, un run lancé depuis ce dossier n'en voyait aucune ;
3. un lien symbolique était lu comme une absence, donc remplacé « à l'aveugle ».

Chaque test vérifie ce qui est réellement exécuté (registre du governor, appels du
runner) et écrit (octets du fichier), pas seulement le texte affiché.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import os
import unittest

import potato
import project_setup as setup
import project_setup_run as setup_run
import setup_command
from tests.test_project_setup import CALC_TEST, SetupFixture, git


class ConfigReadingTests(SetupFixture):
    def runner(self):
        calls = []

        def run(command, copy, **_):
            calls.append(list(command))
            return {"exit_code": 0, "problem": None, "output": "Ran 1 test\n\nOK",
                    "elapsed_seconds": 0.1}
        return calls, run

    def test_large_valid_config_is_the_one_runs_use_and_is_never_overwritten(self):
        self.python_project()
        declared = {"id": "declared", "command": ["python3", "-m", "unittest"],
                    "expect": "success"}
        content = (json.dumps({"version": setup.CONFIG_VERSION, "recipes": [declared]})
                   + " " * 500_000).encode()
        (self.repo / ".potato").mkdir()
        (self.repo / setup.CONFIG_PATH).write_bytes(content)
        head = self.commit({}, "config")
        runs = potato.load_project_verification(self.repo, head)
        self.assertEqual([item["id"] for item in runs["recipes"]], ["declared"])
        shown = self.show()
        diagnosis = setup.diagnose(self.repo)
        self.assertEqual(diagnosis["config"]["status"], "valid")
        self.assertEqual(shown.proposal["status"], "keep_existing")
        self.assertIsNone(shown.proposal["content"])
        calls, run = self.runner()
        self.confirm(shown, runner=run)
        # Exactement la recette que les runs exécuteront, et le fichier intact.
        self.assertEqual(calls, [declared["command"]])
        self.assertEqual(self.config_bytes(), content)

    def test_subdirectory_session_is_refused_before_any_effect(self):
        self.commit({"sub/calc.py": "x = 1\n", "sub/tests/test_calc.py": CALC_TEST})
        shown = setup_command.show(self.repo / "sub", self.root)
        self.assertIsNone(shown.proposal)
        self.assertIsNone(shown.question)
        self.assertIn("n'est pas la racine du dépôt", "\n".join(shown.lines))
        with self.assertRaises(setup_run.SetupRefused):
            setup_command.confirm(self.repo / "sub", self.root, "any", ())
        self.assertEqual(self.reservations(), [])
        self.assertIsNone(self.config_bytes())

    def test_symlinked_config_is_unusable_not_absent(self):
        self.python_project()
        outside = self.repo.parent / "elsewhere.json"
        outside.write_text(json.dumps({"version": setup.CONFIG_VERSION, "recipes": [
            {"id": "x", "command": ["python3", "-c", "0"], "expect": "success"}]}))
        (self.repo / ".potato").mkdir()
        os.symlink(outside, self.repo / setup.CONFIG_PATH)
        diagnosis = setup.diagnose(self.repo)
        self.assertEqual(diagnosis["config"]["status"], "invalid")
        self.assertTrue(diagnosis["config"]["unusable"])
        shown = self.show()
        self.assertIsNone(shown.question)
        self.assertIn("inutilisable", "\n".join(shown.lines))
        with self.assertRaises(setup_run.SetupRefused):
            setup_command.confirm(self.repo, self.root, "any", ())
        self.assertEqual(self.reservations(), [])
        self.assertTrue((self.repo / setup.CONFIG_PATH).is_symlink())


if __name__ == "__main__":
    unittest.main()
