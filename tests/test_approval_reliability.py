"""Lot 3 après W3 : APPROVED n'est jamais donné sur une contrainte connue, violée ou non
vérifiable.

1. Une interdiction qui désigne des fichiers non identifiables (« ce fichier », « le
   module de stats ») n'est plus ignorée : l'écriture est refusée avant tout appel, sur
   chaque chemin. Une contrainte de comportement (« sans changer son résultat ») est
   rapportée : seule la vérification officielle en juge.
2. Avec les tests existants protégés, ce qui les charge ou les configure l'est aussi :
   un `conftest.py` ajouté, un `pytest.ini`, la section pytest d'un `pyproject.toml`
   contourneraient l'interdiction sans toucher un test. Un test nouveau reste permis.
3. Contrôle final indépendant, au même endroit que les preuves obligatoires : aucun
   candidat figé ou intégré ne touche un chemin protégé, même si un chemin d'écriture
   oubliait le contrôle du rédacteur ; une preuve de performance rouge bloque aussi.
Aucun modèle réel : agents scriptés, moteur réel.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import autonomous_command
import orchestration
import parallel_write_command
import potato
import runtime
from autonomous import AutonomousRefused
from methodology import MethodologyCatalog
import mission_constraints
from mission_constraints import protected_by_mission
from models import ArtifactKind, RunState
from program import ProgramCoordinator
from supermode import SuperMode

from tests.test_mission_protections import REFERENCE, MissionRunHarness
from tests.test_verification_repair import GOOD, PY, ROOT, VALUE_RECIPE, git

VAGUE = "Ajoute une fonction slug() sans modifier ce fichier ni le module de stats."
PERF_FAIL = {"id": "perf", "command": [PY, "-c", "raise SystemExit(1)"],
             "expect": "success", "proves": "performance"}
PERF_PASS = {**PERF_FAIL, "command": [PY, "-c", "pass"]}


def project(root):
    repo = root / "project"
    (repo / ".potato").mkdir(parents=True)
    (repo / "tests").mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.name", "Test User")
    git(repo, "config", "user.email", "user@example.test")
    (repo / "app.py").write_text("VALUE = 1\n")
    (repo / "tests" / "test_app.py").write_text(REFERENCE)
    (repo / ".potato" / "verification.json").write_text(json.dumps({
        "version": potato.PROJECT_VERIFICATION_VERSION,
        "recipes": [{"id": "t", "command": ["python3", "-c", "pass"], "expect": "success"}]}))
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "base")
    return repo, git(repo, "rev-parse", "HEAD")


class UnresolvedProhibitionsAreNeverIgnored(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.repo, self.base = project(Path(self.directory.name))

    def tearDown(self):
        self.directory.cleanup()

    def test_the_common_gate_refuses_the_write(self):
        refused = potato._writer_verification(self.repo, self.base, None, "feature",
                                              objective=VAGUE)
        self.assertEqual(refused["code"], "mission_prohibition_unresolved")
        self.assertIn("« le module de stats »", refused["detail"])
        self.assertIn("« sans modifier ce fichier »", refused["detail"])

    def test_every_writing_path_refuses_before_any_model_call(self):
        decision = SuperMode(MethodologyCatalog(ROOT)).plan(
            VAGUE, explicit_methodology="feature", selection_source="explicit")
        with redirect_stdout(io.StringIO()):
            natural = potato._execute_compiled_plan(
                VAGUE, decision, None, self.repo, self.repo / "unused-runtime",
                MethodologyCatalog(ROOT))
        self.assertEqual(natural["code"], "mission_prohibition_unresolved")
        self.assertFalse((self.repo / "unused-runtime").exists())
        with self.assertRaises(parallel_write_command.ParallelWriteRefused) as swarm:
            parallel_write_command.base_program(VAGUE, self.repo, self.base, None)
        self.assertEqual(swarm.exception.code, "mission_prohibition_unresolved")
        for proof in (True, False):  # autonome / implémentations, puis /hillclimb
            with self.subTest(performance_proof=proof):
                with self.assertRaises(AutonomousRefused) as refused:
                    autonomous_command._verification(self.repo, self.base, VAGUE,
                                                     performance_proof=proof)
                self.assertEqual(refused.exception.code, "mission_prohibition_unresolved")
        plan = orchestration.prepare([{"method": "feature", "request": VAGUE}],
                                     plan_id="p", workspace=self.repo, pool=["local"],
                                     cap=10, parallel=1)
        self.assertTrue(any("module de stats" in item for item in plan.reasons))

    def test_a_behavioural_constraint_is_reported_not_refused(self):
        mission = "Accélère slug() sans changer son résultat ; vérifie avec les tests."
        found = protected_by_mission(mission, self.repo, self.base)
        self.assertEqual(found.unresolved, ())
        self.assertTrue(any("son resultat" in item for item in found.behavioural))
        verification = potato._writer_verification(
            self.repo, self.base, [VALUE_RECIPE, PERF_PASS], "bug-fix", objective=mission)
        self.assertNotIn("status", verification)
        output = io.StringIO()
        with redirect_stdout(output):
            potato._print_mission_prohibitions(verification["source"])
        self.assertIn("seule la vérification officielle", output.getvalue())

    def test_bare_names_resolve_and_unknown_identifiers_fail_closed(self):
        found = protected_by_mission("Ajoute slug() sans modifier tests ni app.",
                                     self.repo, self.base)
        self.assertIn("app.py", found.paths)
        found = protected_by_mission("Ajoute slug() sans toucher stats_v2.",
                                     self.repo, self.base)
        self.assertEqual(found.unresolved, ("sans toucher stats_v2",))
        found = protected_by_mission("Ajoute slug() sans modifier tests/test_app.py.",
                                     self.repo, self.base)
        # Le chemin lu n'étend pas la protection à tout le dossier `tests` ; ce qui
        # charge ou configure les tests est protégé avec lui.
        self.assertEqual(found.paths, ("tests/test_app.py", *mission_constraints._TEST_HARNESS))

    def test_families_resolve_instead_of_refusing(self):
        for mission in ("Corrige-le sans modifier la configuration du contrôle.",
                        "Fix it without touching the CI or the dependencies.",
                        "Ajoute la colonne sans toucher aux migrations."):
            with self.subTest(mission=mission):
                found = protected_by_mission(mission, self.repo, self.base)
                self.assertEqual(found.unresolved, ())
                self.assertTrue(found.paths)


class IndirectChangesAroundProtectedTests(MissionRunHarness):
    def add_base(self, path, content):
        (self.source / path).parent.mkdir(parents=True, exist_ok=True)
        (self.source / path).write_text(content)
        git(self.source, "add", ".")
        git(self.source, "commit", "-q", "-m", f"add {path}")
        self.base = git(self.source, "rev-parse", "HEAD")

    def test_an_added_conftest_is_refused(self):
        self.assert_never_approved(
            [("touch", "tests/conftest.py", "collect_ignore = ['test_ref.py']\n")] * 2,
            "created", path="tests/conftest.py")

    def test_an_added_pytest_ini_is_refused(self):
        self.assert_never_approved([("touch", "pytest.ini", "[pytest]\naddopts = -k no\n")] * 2,
                                   "created", path="pytest.ini")

    def test_pyproject_configuring_pytest_is_protected(self):
        self.add_base("pyproject.toml", "[project]\nname = 'x'\n[tool.pytest.ini_options]\n")
        self.assert_never_approved(
            [("touch", "pyproject.toml", "[project]\nname = 'x'\n")] * 2,
            "modified", path="pyproject.toml")

    def test_a_test_section_added_to_a_mixed_file_is_refused(self):
        # Revue de sécurité : la base ne configurait pas pytest, le candidat l'ajoute.
        self.add_base("pyproject.toml", "[project]\nname = 'x'\n")
        self.assert_never_approved(
            [("touch", "pyproject.toml",
              "[project]\nname = 'x'\n[tool.pytest.ini_options]\naddopts = '-k no'\n")] * 2,
            "modified", path="pyproject.toml")

    def test_every_pytest_configuration_name_is_refused(self):
        for name in (".pytest.ini", "pytest.toml"):
            with self.subTest(name=name):
                self.assert_never_approved([("touch", name, "[pytest]\n")] * 2, "created",
                                           path=name)
                self.tearDown()
                self.setUp()

    def test_a_new_test_file_is_still_allowed(self):
        status, store, _ = self.run_program(
            [("touch", "tests/test_slug.py", "def test_slug():\n    pass\n")])
        self.assertEqual(status.outcome["result"], "approved")


class FinalApprovalCheck(MissionRunHarness):
    def test_a_writing_path_that_forgot_the_check_is_still_never_approved(self):
        # Le contrôle du rédacteur neutralisé : la vérification restaure les chemins
        # protégés et passe au vert, mais le contrôle final lit le candidat figé.
        with mock.patch.object(runtime, "validate_protected_paths", lambda *_: None):
            status, store, _ = self.run_program(
                [("touch", "tests/test_ref.py", "def test_reference():\n    pass\n")])
        self.assertNotEqual(status.outcome["result"], "approved")
        self.assertEqual(status.run.state, RunState.BLOCKED)
        reasons = [event.payload["reasons"] for event in store.list_events(status.run.id)
                   if event.event_type == "run.not_ready"]
        self.assertIn("protected_path_changed:tests/test_ref.py (modified)", reasons[-1])
        self.assertEqual((self.source / "tests" / "test_ref.py").read_text(), REFERENCE)

    def test_an_integrated_candidate_is_checked_too(self):
        store = SimpleNamespace(list_artifacts=lambda run_id: [
            SimpleNamespace(kind=ArtifactKind.SOURCE_SNAPSHOT, metadata={
                "role": "integrated_candidate",
                "manifest": {"created": ["tests/conftest.py"], "modified": ["app.py"],
                             "deleted": ["tests/test_ref.py"]}}),
            SimpleNamespace(kind=ArtifactKind.REPORT, metadata={})])
        coordinator = ProgramCoordinator.__new__(ProgramCoordinator)
        coordinator.store = store
        run = SimpleNamespace(id="r", spec={"protected_paths": ["tests/test_ref.py",
                                                               "conftest.py"]})
        self.assertEqual(coordinator._protection_reasons(run), (
            "protected_path_changed:tests/conftest.py (created)",
            "protected_path_changed:tests/test_ref.py (deleted)"))

    def test_a_red_performance_proof_blocks_approval(self):
        self.mission = "Speed up the VALUE computation. Ne modifie pas les tests existants."
        status, _, _ = self.run_program([GOOD], recipes=(VALUE_RECIPE, PERF_FAIL))
        self.assertNotEqual(status.outcome["result"], "approved")

    def test_a_green_performance_proof_with_untouched_tests_is_approved(self):
        self.mission = "Speed up the VALUE computation. Ne modifie pas les tests existants."
        status, _, _ = self.run_program([GOOD], recipes=(VALUE_RECIPE, PERF_PASS))
        self.assertEqual(status.outcome["result"], "approved")


if __name__ == "__main__":
    unittest.main()
