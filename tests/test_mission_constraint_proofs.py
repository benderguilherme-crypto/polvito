"""Interdictions de la mission dans les deux sens : les fichiers désignés sont réellement
protégés (formes « ni », « aucun », « rien dans »), une contrainte de comportement n'est
plus prise pour un fichier introuvable, et elle est prouvée ou bloque l'approbation.

Formulations inédites ; le rejet passe par le vrai rédacteur (agents scriptés, aucun
modèle réel), pas seulement par l'analyse de la phrase.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import subprocess
import tempfile
import unittest
from pathlib import Path

from admission import AdmittedRunner
from catalog import Catalog
from methodology import MethodologyCatalog
from mission_constraints import protected_by_mission, unverified_obligations
from playbooks import compile as compile_methodology
from program import ProgramCoordinator
from routing import TaskPlan, TeamPlan
from runtime_integrity import violations
from store import SQLiteStore

from tests.test_protected_path_repair import ProtectedAgents
from tests import test_verification_repair as repair_bench
from tests.test_verification_repair import GOOD, ROOT, VALUE_RECIPE, git


def repo(files):
    root = Path(tempfile.mkdtemp())
    for path, content in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(content)
    for args in (["init", "-q"], ["add", "."],
                 ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base"]):
        subprocess.run(["git", "-C", str(root), *args], check=True)
    base = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()
    return root, base


FILES = {"app/core.py": "X = 1\n", "lib/geo/__init__.py": "", "lib/geo/zones.py": "Z = {}\n",
         "tests/test_core.py": "def test(): pass\n", "scripts/seed.py": "", "bench.py": ""}


class FileProhibitionsAreRecognized(unittest.TestCase):
    def setUp(self):
        self.root, self.base = repo(FILES)

    def protected(self, mission):
        found = protected_by_mission(mission, self.root, self.base)
        self.assertEqual(found.unresolved, (), mission)
        return set(found.paths)

    def test_common_french_and_english_forms_protect_their_files(self):
        cases = {
            "Corrige X ; ne modifie ni bench.py ni scripts/.": {"bench.py", "scripts/seed.py"},
            "Corrige X. Ne touche à rien dans lib/ !": {"lib/geo/zones.py"},
            "Corrige X ; aucun changement dans lib/geo/.": {"lib/geo/zones.py"},
            "Corrige X ; ne modifie pas les tests existants.": {"tests/test_core.py"},
            "Fix X; no changes to scripts/ please.": {"scripts/seed.py"},
            "Fix X but do not touch anything in lib/.": {"lib/geo/zones.py"},
        }
        for mission, expected in cases.items():
            with self.subTest(mission=mission):
                self.assertTrue(expected <= self.protected(mission))

    def test_object_before_the_verb_and_an_illustrating_command(self):
        found = protected_by_mission(
            "Corrige X. Les tests existants (`python3 -m unittest discover -s tests`) "
            "décrivent le défaut et doivent passer sans être modifiés.", self.root, self.base)
        self.assertEqual((found.unresolved, found.obligations), ((), ()))
        self.assertIn("tests/test_core.py", found.paths)
        self.assertIn("tests/test_core.py", self.protected(
            "Fix X; the existing tests must pass without being modified."))

    def test_existing_files_only_leave_new_files_allowed(self):
        paths = self.protected("Corrige X ; ne modifie aucun fichier existant de tests/.")
        self.assertIn("tests/test_core.py", paths)
        self.assertNotIn("tests/**", paths)
        self.assertIn("tests/**", self.protected("Corrige X ; ne modifie rien dans tests/."))

    def test_an_exception_never_protects_the_file_to_change(self):
        for mission in ("Corrige X ; ne modifie rien en dehors de app/.",
                        "Corrige X ; ne touche à rien à part app/core.py."):
            with self.subTest(mission=mission):
                found = protected_by_mission(mission, self.root, self.base)
                self.assertNotIn("app/core.py", found.paths)

    def test_unknown_names_next_to_a_found_file_still_block(self):
        for mission in ("Corrige X sans modifier app/core.py dans app.settings.",
                        "Corrige X sans modifier app/core.py (voir notes.adoc)."):
            with self.subTest(mission=mission):
                self.assertTrue(protected_by_mission(mission, self.root, self.base).unresolved)

    def test_a_second_object_after_et_is_never_dropped(self):
        found = protected_by_mission(
            "Corrige X ; lib/geo/zones.py et le guide utilisateur restent intacts.",
            self.root, self.base)
        self.assertIn("lib/geo/zones.py", found.paths)
        self.assertTrue(any("guide" in item for item in found.behavioural))

    def test_a_scope_restriction_is_not_a_prohibition(self):
        found = protected_by_mission("Corrige X ; ne modifie rien d'autre.", self.root,
                                     self.base)
        self.assertEqual((found.paths, found.unresolved, found.behavioural), ((), (), ()))

    def test_a_follow_up_never_inherits_the_parent_requests_prohibitions(self):
        # Réel (29 oct.) : la suite d'une lecture « sans modifier aucun fichier » se
        # voyait refuser l'écriture qu'elle demandait, par le contexte informatif joint.
        from session_context import child_request

        parent = {"request": "Examine en lecture seule app/core.py, sans modifier aucun "
                             "fichier ; ne touche pas à bench.py.",
                  "state": "finished", "result": "not_approved", "writer": False}
        follow_up = child_request("Corrige uniquement app/core.py.", "parent-run", parent)
        self.assertIn("sans modifier aucun fichier", follow_up)  # le contexte reste joint
        found = protected_by_mission(follow_up, self.root, self.base)
        self.assertEqual((found.paths, found.unresolved), ((), ()))
        # Une interdiction de la nouvelle demande, elle, s'applique toujours.
        found = protected_by_mission(
            child_request("Corrige app/core.py ; ne modifie pas bench.py.", "parent-run",
                          parent), self.root, self.base)
        self.assertEqual(set(found.paths), {"bench.py"})

    def test_unidentifiable_files_still_block(self):
        for mission in ("Corrige X sans modifier stats_v2.", "Corrige X sans modifier old.py.",
                        "Corrige X ; ne modifie pas ce fichier."):
            with self.subTest(mission=mission):
                self.assertTrue(protected_by_mission(mission, self.root, self.base).unresolved)


class BehaviouralConstraintsNeedAProof(unittest.TestCase):
    def setUp(self):
        self.root, self.base = repo(FILES)

    def test_runtime_detail_of_named_code_protects_it_and_asks_the_integrity_proof(self):
        found = protected_by_mission(
            "Corrige X ; aucune modification de geo au chargement (monkeypatch, "
            "sys.modules, importlib.reload ou réassignation de ses tables).",
            self.root, self.base)
        self.assertEqual(found.unresolved, ())
        self.assertIn("lib/geo/zones.py", found.paths)
        (obligation,) = found.obligations
        self.assertEqual(obligation["proof"], "runtime_integrity")
        self.assertIn("lib/geo/zones.py", obligation["paths"])

    def test_unnamed_library_monkeypatch_is_checked_on_every_import(self):
        found = protected_by_mission("Corrige X ; aucun monkeypatch de cette bibliothèque.",
                                     self.root, self.base)
        self.assertEqual(found.unresolved, ())
        (obligation,) = found.obligations
        self.assertEqual((obligation["proof"], obligation["paths"]), ("runtime_integrity", []))

    def test_output_constraint_is_proved_by_the_recipes(self):
        found = protected_by_mission("Accélère X sans changer son format de sortie.",
                                     self.root, self.base)
        self.assertEqual([item["proof"] for item in found.obligations], ["recipes"])

    def test_constraint_without_any_proof_blocks_approval(self):
        found = protected_by_mission("Corrige X sans changer la politique de journalisation.",
                                     self.root, self.base)
        self.assertEqual([item["proof"] for item in found.obligations], ["unverified"])
        self.assertTrue(unverified_obligations({"mission_prohibitions": found.as_source()}))


class RuntimeIntegrityDetector(unittest.TestCase):
    PROTECTED = ["lib/geo/zones.py", "lib/geo/__init__.py"]

    def check(self, code, *, any_import=False, protected=PROTECTED):
        root = Path(tempfile.mkdtemp())
        (root / "fix.py").write_text(code)
        return violations(root, ["fix.py"], protected, any_import=any_import)

    def test_substitutions_of_protected_code_are_found(self):
        for code in ("import geo.zones\ngeo.zones.Z = {'a': 1}\n",
                     "from geo import zones as z\nz.Z['a'] = 2\n",
                     "from geo.zones import Z\nZ.update(a=1)\n",
                     "import sys\nsys.modules['geo.zones'] = object()\n",
                     "import geo\nsetattr(geo, 'zones', None)\n",
                     "from unittest import mock\n@mock.patch('geo.zones.Z', {})\ndef f(): pass\n",
                     "import importlib, geo.zones\nimportlib.reload(geo.zones)\n"):
            with self.subTest(code=code):
                self.assertTrue(self.check(code))

    def test_indirect_routes_fail_closed(self):
        for code in ("import geo.zones\nm = geo.zones\nm.Z = 1\n",
                     "import importlib\nimportlib.import_module('geo.zones').Z = 1\n",
                     "import geo.zones\nvars(geo.zones)['Z'] = 1\n",
                     "exec('import geo')\n", "def (:\n"):
            with self.subTest(code=code):
                self.assertTrue(self.check(code))
        root = Path(tempfile.mkdtemp())
        (root / "geo").mkdir()
        (root / "geo" / "fix.py").write_text("from .zones import Z\nZ.clear()\n")
        (root / "hook.pth").write_text("import os\n")
        found = violations(root, ["geo/fix.py", "hook.pth"], self.PROTECTED)
        # Import relatif, fichier .pth, et un dossier geo/ hors du vrai paquet lib/geo/.
        self.assertEqual(len(found), 3)

    def test_module_reached_through_sys_modules_or_getattr_is_guarded(self):
        for code in ("import sys\nsys.modules['geo.zones'].Z = {}\n",
                     "import sys\nsetattr(sys.modules['geo'], 'zones', None)\n",
                     "import geo\ngetattr(geo, 'zones').Z.update(a=1)\n",
                     "import sys\nname = 'geo'\nsys.modules[name].x = 1\n"):
            with self.subTest(code=code):
                self.assertTrue(self.check(code))
        self.assertEqual(self.check("import geo.zones as z\nprint(getattr(z, 'Z'))\n"), [])

    def test_dynamic_imports_of_a_parent_or_relative_module_are_guarded(self):
        for code in ("import importlib\nimportlib.import_module('geo').zones.Z = 1\n",
                     "import importlib\nimportlib.import_module('.zones', package='geo')\n",
                     "import importlib\nm = importlib.import_module('geo.zones')\nm.Z = 1\n",
                     "import builtins\nbuiltins.__import__('geo.zones')\n"):
            with self.subTest(code=code):
                self.assertTrue(self.check(code))
        # La machinerie d'import est fermée en bloc, même pour un module anodin.
        self.assertTrue(self.check("import importlib\nimportlib.import_module('json')\n"))

    def test_loaders_and_builtin_tables_are_guarded_but_plain_dispatch_is_not(self):
        for code in ("import importlib.util as u\nu.spec_from_file_location('x', 'geo.py')\n",
                     "import runpy\nrunpy.run_module('geo.zones')\n",
                     "__builtins__['exec']('x = 1')\n",
                     "import builtins\nvars(builtins)['__import__']('geo')\n"):
            with self.subTest(code=code):
                self.assertTrue(self.check(code))
        self.assertEqual(self.check("h = {'a': print}\nh['a'](1)\n"), [])

    def test_import_machinery_is_closed_by_default_whatever_the_alias(self):
        for code in ("b = __builtins__\nb['exec']('x = 1')\n",
                     "import importlib.util\nloader = importlib.util.spec_from_file_location\n",
                     "import sys\nsys.meta_path.insert(0, object())\n",
                     "from importlib import import_module as im\nim('json')\n"):
            with self.subTest(code=code):
                self.assertTrue(self.check(code))
        self.assertEqual(self.check("import json, math\nprint(json.dumps(math.pi))\n"), [])

    def test_import_state_and_shadowing_files_are_closed(self):
        for code in ("from sys import meta_path\n", "import sys\nsys.path.insert(0, 'x')\n",
                     "__import__('importlib').import_module('json')\n"):
            with self.subTest(code=code):
                self.assertTrue(self.check(code))
        root = Path(tempfile.mkdtemp())
        for path in ("geo.py", "app/zones.py"):
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_text("X = 1\n")
        found = violations(root, ["geo.py", "app/zones.py"], self.PROTECTED)
        self.assertEqual([item.split(" ")[0] for item in found], ["geo.py"])

    def test_binary_modules_top_level_names_and_sys_reflection_are_closed(self):
        root = Path(tempfile.mkdtemp())
        files = {"geo.cpython-314.so": "x", "lib/bench.py": "X = 1\n",
                 "a.py": "import os\nos.sys.meta_path.insert(0, 1)\n",
                 "b.py": "import sys\nvars(sys)['path']\n"}
        for path, content in files.items():
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_text(content)
        found = violations(root, list(files), [*self.PROTECTED, "bench.py"])
        self.assertEqual(sorted({item.split(" ")[0] for item in found}), sorted(files))

    def test_sys_through_another_module_and_package_shadowing_are_closed(self):
        root = Path(tempfile.mkdtemp())
        files = {"a.py": "import os\nos.sys.modules['geo'] = None\n",
                 "b.py": "import os\ngetattr(os, 'sys').path.insert(0, 'x')\n",
                 "bench/__init__.py": "X = 1\n"}
        for path, content in files.items():
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_text(content)
        found = violations(root, list(files), [*self.PROTECTED, "bench.py"])
        self.assertEqual(sorted({item.split(" ")[0] for item in found}), sorted(files))
        self.assertEqual(self.check("import os, sys\nprint(os.getcwd(), sys.version)\n"), [])
        for code in ("from os import sys\nsys.meta_path.insert(0, 1)\n",
                     "def f(obj):\n    obj.sys.modules['geo'] = None\n",
                     "from os import sys as s\ns.modules['geo'] = None\n"):
            with self.subTest(code=code):
                self.assertTrue(self.check(code))

    def test_reading_and_calling_protected_code_is_allowed(self):
        code = ("from geo.zones import Z\nimport geo.zones as zones\n"
                "def price(k):\n    table = dict(Z)\n    table['x'] = 1\n"
                "    return zones.Z.get(k), table\n")
        self.assertEqual(self.check(code), [])

    def test_any_import_mode_covers_an_unnamed_library(self):
        code = "import requests\nrequests.get = lambda *a: None\n"
        self.assertEqual(self.check(code, protected=[]), [])
        self.assertTrue(self.check(code, protected=[], any_import=True))


class RealWriterRejectsRuntimeSubstitution(repair_bench.VerificationRepairTests):
    """Le rejet passe par le rédacteur réel : refus motivé, reprise informée, puis
    APPROVED seulement avec un code conforme ; sinon jamais d'approbation."""

    def setUp(self):
        super().setUp()
        (self.source / "lib").mkdir()
        (self.source / "lib" / "rates.py").write_text("TABLE = {'a': 1}\n")
        git(self.source, "add", ".")
        git(self.source, "commit", "-q", "-m", "lib")
        self.base = git(self.source, "rev-parse", "HEAD")

    def run_guarded(self, writes, *, request="Set VALUE to 3 and keep NAME ok",
                    source=None):
        self.budget(60)
        plan = TaskPlan(
            task_type="feature", complexity="high", risk="high", topology="arena",
            needs_write=True, playbooks=("feature", "arena"),
            team=TeamPlan(("writer-a", "writer-b"), "writer-a", None, "judge-c"),
            capabilities=("execute_commands", "judge", "read_workspace",
                          "structured_output", "write_code", "write_isolated_workspace"),
            reason="test writer arena")
        spec = compile_methodology(
            "feature", catalog=Catalog(ROOT), methodology_catalog=MethodologyCatalog(ROOT),
            methodology_ids=("feature", "arena"), request=request,
            repository_path=str(self.source), base_commit=self.base,
            recipes=[VALUE_RECIPE], change_scope=["**"], protected_paths=["lib/rates.py"],
            routing_plan={**plan.as_dict(), "multi_agent_fanout": 2},
            selection_source="natural", profile_id="writer-a",
            verification_source=source).program_spec
        agents = ProtectedAgents(writes)
        store = SQLiteStore(self.runtime / "runtime.db")
        self.addCleanup(store.close)
        status = ProgramCoordinator(
            store, profiles=self.profiles, runtime_root=self.runtime,
            runner_backend=AdmittedRunner(self.runtime, backend=agents),
            catalog=Catalog(ROOT), progress=self.messages.append).start(spec)
        return status, store

    PATCH = ("touch", "boot.py", "import lib.rates\nlib.rates.TABLE['a'] = 3\n")

    def test_runtime_substitution_is_refused_then_a_clean_retry_is_approved(self):
        status, store = self.run_guarded([self.PATCH, GOOD])
        self.assertEqual(status.outcome["result"], "approved")
        (rejected,) = [event for event in store.list_events(status.run.id)
                       if event.event_type == "writer.change_scope_rejected"]
        self.assertEqual(rejected.payload["error_type"], "ProtectedPathError")
        self.assertIn("at runtime", rejected.payload["error"])

    def test_repeated_substitution_is_never_approved(self):
        status, _ = self.run_guarded([self.PATCH, self.PATCH, GOOD])
        self.assertNotEqual(status.outcome["result"], "approved")

    def test_unproven_mission_constraint_blocks_an_otherwise_green_run(self):
        source = {"mission_prohibitions": {"obligations": [
            {"clause": "sans changer la politique de journalisation", "proof": "unverified",
             "paths": []}]}}
        status, _ = self.run_guarded([GOOD], source=source)
        self.assertNotEqual(status.outcome["result"], "approved")
        self.assertIn("mission_constraint_unverified", status.outcome["reasons"])


# Seul le banc d'essai est hérité : les tests de la classe parente tournent chez elle.
for _name in dir(repair_bench.VerificationRepairTests):
    if _name.startswith("test_"):
        setattr(RealWriterRejectsRuntimeSubstitution, _name, None)


if __name__ == "__main__":
    unittest.main()
