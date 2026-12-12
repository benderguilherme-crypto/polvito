"""Rédacteur rejeté pour un chemin protégé : une reprise informée, jamais l'écriture.

Reproduction de campaign-2 B1/B2 (H4, 16 oct.) : le rédacteur ajoutait son test dans
`tests/test_more.py`, gelé comme référence d'acceptation (`tests/**`) ; le rejet
`ProtectedPathError` arrêtait le run sans reprise. Aucun modèle réel : agents scriptés.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import subprocess
import unittest
from pathlib import Path

from admission import AdmittedRunner
from catalog import Catalog
from methodology import MethodologyCatalog
from models import AttemptState, RunState, TaskState
from playbooks import compile as compile_methodology
from program import ProgramCoordinator, write_contract
from routing import TaskPlan, TeamPlan
from store import SQLiteStore
from workspace import writable_zone

from tests.test_verification_repair import (
    GOOD, PY, ROOT, ScriptedAgents, VALUE_RECIPE, VerificationRepairTests, git,
)

H4_PROTECTED = ["tests/**", "README.rst"]
H4_SCOPE = ["app.py", "tests/**"]
REFERENCE = "def test_reference():\n    assert True\n"


class ProtectedAgents(ScriptedAgents):
    """Action writer : contenu de `app.py`, ou `("touch", chemin, contenu)` qui écrit
    aussi `app.py = GOOD` et le chemin donné (protégé ou non)."""

    def _start(self, invocation, context):
        prompt = invocation.prompt
        if '"role": "arena_writer"' in prompt or '"role": "verification_repair"' in prompt:
            action = self.writes[0]
            if isinstance(action, tuple):
                self.writes.pop(0)
                phase = "repair" if "verification_repair" in prompt else "writer"
                self.calls.append({"phase": phase, "profile": invocation.profile["id"],
                                   "prompt": prompt, "seen": ""})
                _, path, content = action
                (Path(context.workspace) / "app.py").write_text(GOOD)
                target = Path(context.workspace) / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content)
                return {"status": "completed", "output": f"{phase} done"}
        return super()._start(invocation, context)


class ProtectedPathRepairTests(VerificationRepairTests):
    def setUp(self):
        super().setUp()
        (self.source / "tests").mkdir()
        (self.source / "tests" / "test_ref.py").write_text(REFERENCE)
        (self.source / "README.rst").write_text("readme\n")
        git(self.source, "add", ".")
        git(self.source, "commit", "-q", "-m", "reference")
        self.base = git(self.source, "rev-parse", "HEAD")

    def compile(self, recipes, *, timeout=None):
        plan = TaskPlan(
            task_type="feature", complexity="high", risk="high", topology="arena",
            needs_write=True, playbooks=("feature", "arena"),
            team=TeamPlan(("writer-a", "writer-b"), "writer-a", None, "judge-c"),
            capabilities=("execute_commands", "judge", "read_workspace",
                          "structured_output", "write_code", "write_isolated_workspace"),
            reason="test writer arena",
        )
        spec = compile_methodology(
            "feature", catalog=Catalog(ROOT), methodology_catalog=MethodologyCatalog(ROOT),
            methodology_ids=("feature", "arena"),
            request="Set VALUE to 3 and keep NAME ok",
            repository_path=str(self.source), base_commit=self.base,
            recipes=recipes, change_scope=H4_SCOPE, protected_paths=H4_PROTECTED,
            routing_plan={**plan.as_dict(), "multi_agent_fanout": 2},
            selection_source="natural", profile_id="writer-a",
        ).program_spec
        if timeout is not None:
            for task in spec["tasks"]:
                if task["id"].startswith("repair-") and task["kind"] == "writer":
                    task["timeout_seconds"] = timeout
        return spec

    def run_program(self, writes, recipes=(VALUE_RECIPE,), *, invocations=60, timeout=None,
                    charged=False):
        self.budget(invocations)
        agents = ProtectedAgents(writes, charged=charged)
        store = SQLiteStore(self.runtime / "runtime.db")
        self.addCleanup(store.close)
        status = ProgramCoordinator(
            store, profiles=self.profiles, runtime_root=self.runtime,
            runner_backend=AdmittedRunner(self.runtime, backend=agents),
            catalog=Catalog(ROOT), progress=self.messages.append,
        ).start(self.compile(list(recipes), timeout=timeout))
        return status, store, agents

    def rejections(self, store, run_id):
        return [event for event in store.list_events(run_id)
                if event.event_type == "writer.change_scope_rejected"]

    # ------------------------------------------------------------ contrat connu d'avance

    def test_writer_knows_the_frozen_paths_before_working(self):
        status, _, agents = self.run_program([GOOD])
        self.assertEqual(status.outcome["result"], "approved")
        prompt = agents.phases("writer")[0]["prompt"]
        self.assertIn('"write_contract"', prompt)
        self.assertIn('"protected_paths": ["tests/**", "README.rst"]', prompt)
        self.assertIn("frozen acceptance reference", prompt)
        self.assertNotIn("previous_attempt_rejection", prompt)

    def test_writable_zone_excludes_a_fully_protected_scope(self):
        self.assertEqual(writable_zone(H4_SCOPE, H4_PROTECTED), ["app.py"])
        self.assertEqual(writable_zone(["**"], H4_PROTECTED), ["**"])
        self.assertEqual(writable_zone(["src/**", "tests/new/**"], ["tests/ref/**"]),
                         ["src/**", "tests/new/**"])

    # ------------------------------------------------------------ rejet puis reprise

    def test_protected_change_is_refused_then_one_informed_retry_is_approved(self):
        status, store, agents = self.run_program(
            [("touch", "tests/test_ref.py", "def test_reference():\n    assert False\n"), GOOD])
        self.assertEqual(status.outcome["result"], "approved")
        writers = agents.phases("writer")
        self.assertEqual(len(writers), 2)
        retry = writers[1]["prompt"]
        self.assertIn('"previous_attempt_rejection"', retry)
        self.assertIn('"refused_protected_paths": ["tests/test_ref.py"]', retry)
        (rejected,) = self.rejections(store, status.run.id)
        self.assertEqual(rejected.payload["protected"], ["tests/test_ref.py"])
        self.assertEqual(rejected.payload["error_type"], "ProtectedPathError")
        implement = self.task(store, status.run.id, "implement")
        self.assertEqual([item.state for item in store.list_attempts(implement.id)],
                         [AttemptState.FAILED, AttemptState.COMPLETED])

    def test_new_file_under_the_reference_is_refused_too(self):
        status, store, _ = self.run_program(
            [("touch", "tests/test_new.py", "def test_new():\n    pass\n"), GOOD])
        self.assertEqual(status.outcome["result"], "approved")
        (rejected,) = self.rejections(store, status.run.id)
        self.assertEqual(rejected.payload["protected"], ["tests/test_new.py"])

    def test_second_rejection_is_an_explicit_terminal_refusal(self):
        touch = ("touch", "tests/test_ref.py", "def test_reference():\n    assert False\n")
        status, store, agents = self.run_program([touch, touch, GOOD])
        self.assertNotEqual(status.outcome["result"], "approved")
        self.assertEqual(status.run.state, RunState.BLOCKED)
        self.assertEqual(len(agents.phases("writer")), 2)  # jamais de troisième tentative
        self.assertEqual(agents.writes, [GOOD])
        self.assertEqual(len(self.rejections(store, status.run.id)), 2)
        implement = self.task(store, status.run.id, "implement")
        self.assertEqual(len(store.list_attempts(implement.id)), 2)

    def test_frozen_reference_is_never_written_to_any_artifact(self):
        status, store, _ = self.run_program(
            [("touch", "tests/test_ref.py", "def test_reference():\n    assert False\n"), GOOD])
        snapshot = self.snapshots(store, status.run.id)["implement"]
        files = snapshot.metadata["manifest"].get("files") or snapshot.metadata["manifest"]
        self.assertNotIn("tests/test_ref.py", json.dumps(files))
        self.assertEqual((self.source / "tests" / "test_ref.py").read_text(), REFERENCE)

    def test_retry_is_governed_and_refused_without_budget(self):
        # Candidats 2 + juge 1 + writer 1 + relecture 1 + 1 recette réservée = plafond 6.
        # La reprise du rédacteur passe par le governor seul : au plafond exact, elle prend
        # l'appel de la relecture de conformité, qui ne peut plus partir. Échec fermé :
        # sans relecture, jamais d'approbation.
        touch = ("touch", "tests/test_ref.py", "x = 1\n")
        status, store, agents = self.run_program([touch, GOOD], invocations=6, charged=True)
        self.assertNotEqual(status.outcome["result"], "approved")
        self.assertEqual(agents.phases("conformity"), [])
        self.assertNotEqual(status.outcome["verification"], "passed")

    def test_other_writer_failures_keep_the_common_rule(self):
        status, store, agents = self.run_program(["provider_fail", GOOD])
        self.assertNotEqual(status.outcome["result"], "approved")
        self.assertEqual(len(agents.phases("writer")), 1)
        self.assertEqual(self.rejections(store, status.run.id), [])
        # Arrêt explicite : le travail valide reste, rien n'est livré ni écrit dans le dépôt.
        outcome = status.outcome
        self.assertEqual(outcome["execution"], "blocked")
        # La relecture de conformité, jamais ouverte sans changement vérifié, l'est aussi.
        self.assertIn("required_roles_incomplete:implement,conformity-review",
                      outcome["reasons"])
        self.assertEqual(outcome["candidates"]["completed"], 2)
        states = {item["task"]: item["state"] for item in outcome["roles"]}
        self.assertEqual(states["judge"], "completed")
        self.assertEqual(states["implement"], "blocked")
        self.assertIsNone(outcome["delivery"])
        self.assertEqual(subprocess.run(["git", "status", "--short"], cwd=self.source,
                                        capture_output=True, text=True).stdout, "")

    def test_out_of_scope_change_is_reported_by_cause(self):
        status, store, _ = self.run_program([("touch", "docs/notes.md", "n\n"), GOOD])
        self.assertEqual(status.outcome["result"], "approved")
        (rejected,) = self.rejections(store, status.run.id)
        self.assertEqual(rejected.payload["out_of_scope"], ["docs/notes.md"])
        self.assertEqual(rejected.payload["protected"], [])


class WriteContractUnit(unittest.TestCase):
    def test_contract_lists_scope_reference_and_zone(self):
        run = type("R", (), {"spec": {"change_scope": H4_SCOPE, "protected_paths": H4_PROTECTED}})()
        task = type("T", (), {"metadata": {}})()
        contract = write_contract(run, task)
        self.assertEqual(contract["writable_zone"], ["app.py"])
        self.assertEqual(contract["protected_paths"], H4_PROTECTED)

    def test_fully_protected_scope_says_no_new_file(self):
        run = type("R", (), {"spec": {"change_scope": ["tests/**"], "protected_paths": ["tests/**"]}})()
        contract = write_contract(run, type("T", (), {"metadata": {}})())
        self.assertEqual(contract["writable_zone"], [])
        self.assertTrue(any("No location accepts a new file" in rule for rule in contract["rules"]))


# Les tests hérités de VerificationRepairTests sont rejoués avec le référentiel H4 :
# non-régression de la boucle de réparation quand des chemins sont protégés.
del VerificationRepairTests

if __name__ == "__main__":
    unittest.main()
