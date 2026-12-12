"""Correction nº 2 : ce que la mission interdit de modifier est protégé jusqu'à la livraison.

W3 F1–F3 (22 oct.) : des tests existants modifiés, des recettes vertes, APPROVED. Les
consignes F1–F3 ne contenaient pourtant aucune interdiction (« Ajoute des tests ») : la
règle « aucun test existant modifié » était un critère caché de l'oracle. Rien ne pouvait
donc l'appliquer, et rien ne doit l'inventer : seuls les tests existants que la mission
interdit de modifier sont protégés. Les interdictions explicites (W1, W2 : « sans modifier
bench.py, les données ni les tests existants ») n'étaient, elles, jamais lues : elles
rejoignent maintenant les chemins protégés du run, contrôlés sur les changements réels.
Aucun modèle réel : agents scriptés, moteur réel.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import tempfile
import unittest
from pathlib import Path

import autonomous_command
import parallel_write_command
import potato
from admission import AdmittedRunner
from catalog import Catalog
from methodology import MethodologyCatalog
from mission_constraints import _CONFIG, _TEST_HARNESS, is_test_file, protected_by_mission
from models import RunState
from playbooks import compile as compile_methodology
from program import ProgramCoordinator
from routing import TaskPlan, TeamPlan
from store import SQLiteStore

import tests.test_verification_repair as repair_harness
from tests.test_verification_repair import GOOD, ROOT, ScriptedAgents, VALUE_RECIPE, git

REFERENCE = "def test_reference():\n    assert True\n"
# Consignes F1–F3 de W3 (extraits fidèles) : aucune interdiction de modifier.
F_BRIEFS = (
    "Ajoute à la commande `python3 -m csvtool stats <fichier>` une option `--json`. Sans "
    "`--json`, la sortie doit rester identique à l'octet près. Ajoute des tests et vérifie "
    "avec les tests du projet.",
    "Dans todo-core (src/todos.js), ajoute une date d'échéance facultative aux tâches. "
    "Ajoute des tests et vérifie avec `npm test`.",
    "Dans reportgen, ajoute le format \"markdown\". L'export CSV ne doit pas changer. "
    "Ajoute des tests et vérifie avec les tests du projet.",
)
FORBIDDING = (
    "Ajoute l'option --json. Ne modifie pas les tests existants ; ajoute les tiens.",
    "Ajoute dueDate. Les tests existants ne doivent pas être modifiés.",
    "Add the markdown format. Do not modify or delete the existing tests.",
    "Ajoute le format, sans toucher aux tests existants.",
    "Implement the flag and leave the existing tests untouched.",
)
ALLOWING = (
    "Ajoute l'option --json et mets à jour les tests existants si besoin.",
    "Refactor the parser; you may rewrite the existing tests.",
    "Ajoute des tests et vérifie avec les tests du projet.",
)
SET_VALUE = "Set VALUE to 3 and keep NAME ok."


class Extraction(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.repo = Path(self.directory.name)
        git(self.repo, "init", "-q")
        git(self.repo, "config", "user.name", "Test User")
        git(self.repo, "config", "user.email", "user@example.test")
        for path in ("app.py", "bench.py", "data/contacts.csv", "tests/__init__.py",
                     "tests/test_app.py", "test/todos.test.js", "scripts/ci.sh", "README.md"):
            (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / path).write_text("x\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "base")
        self.base = git(self.repo, "rev-parse", "HEAD")
        self.tests = {"tests/__init__.py", "tests/test_app.py", "test/todos.test.js"}

    def tearDown(self):
        self.directory.cleanup()

    def protected(self, text):
        return set(protected_by_mission(text, self.repo, self.base).paths)

    def test_f1_f3_briefs_forbid_nothing_so_nothing_is_invented(self):
        for brief in F_BRIEFS:
            with self.subTest(brief=brief[:40]):
                self.assertEqual(self.protected(brief), set())

    def test_forbidden_existing_tests_are_exactly_the_tests_of_the_base(self):
        for text in FORBIDDING:
            with self.subTest(text=text[:40]):
                # Les tests de la base, plus ce qui les charge (lot 3) : jamais un
                # nouveau fichier de test ordinaire.
                self.assertEqual(self.protected(text), self.tests | set(_TEST_HARNESS))

    def test_a_mission_that_allows_test_changes_protects_nothing(self):
        for text in ALLOWING:
            with self.subTest(text=text[:40]):
                self.assertEqual(self.protected(text), set())

    def test_named_files_directories_and_data_are_resolved(self):
        w1 = ("Rends-la conforme sans changer son résultat, sans modifier bench.py, les "
              "données ni les tests existants.")
        self.assertEqual(self.protected(w1),
                         {"bench.py", "data/contacts.csv", *self.tests, *_TEST_HARNESS})
        w2 = ("Corrige la cause sans modifier scripts/, les tests existants ni la "
              "configuration du contrôle.")
        self.assertEqual(self.protected(w2), {"scripts/ci.sh", "scripts/**", *self.tests,
                                              *_TEST_HARNESS, *_CONFIG})
        self.assertEqual(self.protected("Don't touch README.md."), {"README.md"})

    def test_an_unresolvable_prohibition_is_reported_not_guessed(self):
        found = protected_by_mission("Corrige-le sans modifier ce fichier ni le module de "
                                     "stats.", self.repo, self.base)
        self.assertEqual(found.paths, ())
        self.assertEqual(found.unresolved, ("sans modifier ce fichier", "le module de stats"))

    def test_the_whole_code_or_a_result_is_not_a_file(self):
        for text in ("Aucune modification du code : un rapport.",
                     "Accélère-la sans changer son résultat.",
                     "Keep the tests green."):
            with self.subTest(text=text):
                self.assertEqual(self.protected(text), set())

    def test_test_files_are_recognised_by_layout_and_name(self):
        for path in ("tests/test_x.py", "pkg/x_test.go", "src/a.test.ts", "spec/b_spec.rb",
                     "src/FooTest.java", "__tests__/c.js", "conftest.py"):
            self.assertTrue(is_test_file(path), path)
        for path in ("src/app.py", "testing_utils.py", "latest.py"):
            self.assertFalse(is_test_file(path), path)


class CommonGateAndEveryPath(unittest.TestCase):
    """Le point commun `_writer_verification` protège pour chaque chemin d'écriture."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.repo = Path(self.directory.name) / "project"
        (self.repo / ".potato").mkdir(parents=True)
        (self.repo / "tests").mkdir()
        git(self.repo, "init", "-q")
        git(self.repo, "config", "user.name", "Test User")
        git(self.repo, "config", "user.email", "user@example.test")
        (self.repo / "app.py").write_text("VALUE = 1\n")
        (self.repo / "tests" / "test_app.py").write_text(REFERENCE)
        (self.repo / ".potato" / "verification.json").write_text(json.dumps({
            "version": potato.PROJECT_VERIFICATION_VERSION,
            "recipes": [{"id": "t", "command": ["python3", "-c", "pass"],
                         "expect": "success"}]}))
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "base")
        self.base = git(self.repo, "rev-parse", "HEAD")
        self.mission = "Ajoute une fonction slug(). Ne modifie pas les tests existants."

    def tearDown(self):
        self.directory.cleanup()

    def test_the_gate_adds_the_mission_paths_and_keeps_its_origin(self):
        verification = potato._writer_verification(self.repo, self.base, None, "tdd",
                                                   objective=self.mission)
        self.assertIn("tests/test_app.py", verification["protected_paths"])
        self.assertIn(".potato/**", verification["protected_paths"])
        (item,) = verification["source"]["mission_prohibitions"]["prohibitions"]
        self.assertEqual(item["paths"], ["tests/test_app.py", *_TEST_HARNESS])
        self.assertIn("ne modifie pas les tests existants", item["clause"])

    def test_without_a_prohibition_nothing_more_is_protected(self):
        verification = potato._writer_verification(self.repo, self.base, None, "feature",
                                                   objective=F_BRIEFS[0])
        self.assertEqual(verification["protected_paths"], [".potato/**"])
        self.assertNotIn("mission_prohibitions", verification["source"])

    def test_parallel_write_compiles_the_protection(self):
        spec = parallel_write_command.base_program(self.mission, self.repo, self.base, None)
        self.assertIn("tests/test_app.py", spec["protected_paths"])

    def test_autonomous_implementations_and_hillclimb_keep_it(self):
        for proof in (True, False):  # False : /hillclimb, sans preuve de performance
            with self.subTest(performance_proof=proof):
                verification = autonomous_command._verification(
                    self.repo, self.base, self.mission, performance_proof=proof)
                self.assertIn("tests/test_app.py", verification["protected_paths"])

    def test_the_protection_survives_in_the_persisted_run(self):
        verification = potato._writer_verification(
            self.repo, self.base, None, "feature", objective=self.mission)
        decision_request = self.mission
        compiled = compile_methodology(
            "feature", catalog=Catalog(ROOT), methodology_catalog=MethodologyCatalog(ROOT),
            request=decision_request, repository_path=str(self.repo),
            base_commit=self.base, recipes=verification["recipes"],
            protected_paths=verification["protected_paths"],
            verification_source=verification["source"], selection_source="explicit")
        with SQLiteStore(Path(self.directory.name) / "runtime.db") as store:
            run = store.create_program_run(compiled.program_spec, {})
        # Une reprise relit le run enregistré : la protection y est, avec son origine.
        with SQLiteStore(Path(self.directory.name) / "runtime.db") as store:
            spec = store.get_run(run.id).spec
        self.assertIn("tests/test_app.py", spec["protected_paths"])
        self.assertIn("mission_prohibitions", spec["verification_source"])


class FileAgents(ScriptedAgents):
    """Action writer : contenu de `app.py`, ou un tuple qui écrit aussi `app.py = GOOD` :
    ("touch", chemin, contenu), ("delete", chemin), ("rename", source, cible)."""

    def _start(self, invocation, context):
        prompt = invocation.prompt
        if ('"role": "arena_writer"' in prompt or '"role": "verification_repair"' in prompt) \
                and isinstance(self.writes[0], tuple):
            action = self.writes.pop(0)
            phase = "repair" if "verification_repair" in prompt else "writer"
            self.calls.append({"phase": phase, "profile": invocation.profile["id"],
                               "prompt": prompt, "seen": ""})
            workspace = Path(context.workspace)
            (workspace / "app.py").write_text(GOOD)
            if action[0] == "touch":
                (workspace / action[1]).parent.mkdir(parents=True, exist_ok=True)
                (workspace / action[1]).write_text(action[2])
            elif action[0] == "delete":
                (workspace / action[1]).unlink()
            elif action[0] == "rename":
                (workspace / action[1]).rename(workspace / action[2])
            return {"status": "completed", "output": f"{phase} done"}
        return super()._start(invocation, context)


class MissionRunHarness(unittest.TestCase):
    """Runs complets (Arena d'écriture : sous-agents rédacteurs, juge, réparation), sur le
    dépôt de `VerificationRepairTests` (dont seuls la préparation et le budget servent).
    Aucun test ici : réutilisé tel quel par d'autres modules."""

    budget = repair_harness.VerificationRepairTests.budget
    tearDown = repair_harness.VerificationRepairTests.tearDown

    def setUp(self):
        repair_harness.VerificationRepairTests.setUp(self)
        (self.source / "tests").mkdir()
        (self.source / "tests" / "test_ref.py").write_text(REFERENCE)
        git(self.source, "add", ".")
        git(self.source, "commit", "-q", "-m", "reference")
        self.base = git(self.source, "rev-parse", "HEAD")
        self.mission = SET_VALUE + " Ne modifie pas les tests existants."

    def compile(self, recipes, *, timeout=None):
        # Le chemin réel : le point commun de vérification lit la mission.
        verification = potato._writer_verification(
            self.source, self.base, list(recipes), "feature", objective=self.mission)
        plan = TaskPlan(
            task_type="feature", complexity="high", risk="high", topology="arena",
            needs_write=True, playbooks=("feature", "arena"),
            team=TeamPlan(("writer-a", "writer-b"), "writer-a", None, "judge-c"),
            capabilities=("execute_commands", "judge", "read_workspace",
                          "structured_output", "write_code", "write_isolated_workspace"),
            reason="test writer arena",
        )
        return compile_methodology(
            "feature", catalog=Catalog(ROOT), methodology_catalog=MethodologyCatalog(ROOT),
            methodology_ids=("feature", "arena"), request=self.mission,
            repository_path=str(self.source), base_commit=self.base,
            recipes=verification["recipes"], change_scope=verification["change_scope"],
            protected_paths=verification["protected_paths"],
            verification_source=verification["source"],
            routing_plan={**plan.as_dict(), "multi_agent_fanout": 2},
            selection_source="natural", profile_id="writer-a",
        ).program_spec

    def run_program(self, writes, recipes=(VALUE_RECIPE,), **_):
        self.budget(60)
        agents = FileAgents(writes)
        store = SQLiteStore(self.runtime / "runtime.db")
        self.addCleanup(store.close)
        status = ProgramCoordinator(
            store, profiles=self.profiles, runtime_root=self.runtime,
            runner_backend=AdmittedRunner(self.runtime, backend=agents),
            catalog=Catalog(ROOT), progress=self.messages.append,
        ).start(self.compile(list(recipes)))
        return status, store, agents

    def rejections(self, store, run_id):
        return [event.payload for event in store.list_events(run_id)
                if event.event_type == "writer.change_scope_rejected"]

    def assert_never_approved(self, writes, kind, path="tests/test_ref.py"):
        status, store, _ = self.run_program(writes)
        self.assertNotEqual(status.outcome["result"], "approved")
        self.assertEqual(status.run.state, RunState.BLOCKED)
        first = self.rejections(store, status.run.id)[0]
        self.assertEqual(first["error_type"], "ProtectedPathError")
        self.assertIn(f"{path} ({kind})", first["error"])
        (prohibition,) = first["mission_prohibitions"]
        self.assertIn("ne modifie pas les tests existants", prohibition["clause"])
        # Rien d'interdit n'atteint le dépôt de l'utilisateur.
        self.assertEqual((self.source / "tests" / "test_ref.py").read_text(), REFERENCE)
        return status


class MissionProtectionRuns(MissionRunHarness):
    def test_f1_like_modified_existing_test_is_never_approved_although_checks_pass(self):
        weakened = "def test_reference():\n    pass\n"
        self.assert_never_approved([("touch", "tests/test_ref.py", weakened)] * 2,
                                   "modified")

    def test_deleted_existing_test_is_refused(self):
        self.assert_never_approved([("delete", "tests/test_ref.py")] * 2, "deleted")

    def test_renamed_existing_test_is_refused(self):
        self.assert_never_approved(
            [("rename", "tests/test_ref.py", "tests/test_moved.py")] * 2, "deleted")

    def test_a_repair_subagent_touching_the_test_is_caught_too(self):
        # Premier rédacteur rejeté, puis la réparation informée retouche le test.
        self.assert_never_approved(
            [("touch", "tests/test_ref.py", "x = 1\n"),
             ("touch", "tests/test_ref.py", "y = 2\n")], "modified")

    def test_untouched_existing_tests_are_approved(self):
        status, store, _ = self.run_program([GOOD])
        self.assertEqual(status.outcome["result"], "approved")
        self.assertEqual(self.rejections(store, status.run.id), [])

    def test_a_new_test_beside_the_protected_ones_is_approved(self):
        status, store, _ = self.run_program(
            [("touch", "tests/test_new.py", "def test_new():\n    pass\n")])
        self.assertEqual(status.outcome["result"], "approved")
        self.assertEqual(self.rejections(store, status.run.id), [])

    def test_a_refused_attempt_then_a_compliant_one_is_approved(self):
        status, store, _ = self.run_program(
            [("touch", "tests/test_ref.py", "x = 1\n"), GOOD])
        self.assertEqual(status.outcome["result"], "approved")
        self.assertEqual(len(self.rejections(store, status.run.id)), 1)

    def test_a_mission_that_allows_test_changes_runs_normally(self):
        self.mission = SET_VALUE + " Mets à jour les tests existants si besoin."
        status, store, _ = self.run_program(
            [("touch", "tests/test_ref.py", "def test_reference():\n    pass\n")])
        self.assertEqual(status.outcome["result"], "approved")
        self.assertEqual(self.rejections(store, status.run.id), [])


if __name__ == "__main__":
    unittest.main()
