"""Le rôle d'exécution vient du programme compilé et survit jusqu'à la mesure."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

import execution_roles
from catalog import Catalog
from methodology import MethodologyCatalog
from playbooks import compile as compile_methodology
from qualification import compile_qualifications
from supermode import SuperMode

ROOT = Path(__file__).resolve().parent.parent


def _workspace(directory):
    workspace = Path(directory) / "repo"
    workspace.mkdir()
    (workspace / "module.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
    subprocess.run(["git", "add", "-A"], cwd=workspace, check=True)
    subprocess.run(
        ["git", "-c", "user.email=a@b", "-c", "user.name=t", "commit", "-q", "-m", "x"],
        cwd=workspace, check=True,
    )
    return workspace


def _compiled(method, request, workspace):
    catalogue = MethodologyCatalog(ROOT)
    decision = SuperMode(catalogue).plan(
        request, explicit_methodology=method, selection_source="explicit"
    )
    writing = catalogue.resolve(method).execution_role == "writer"
    base = subprocess.run(
        ["git", "-C", str(workspace), "rev-parse", "HEAD"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    return compile_methodology(
        method, catalog=Catalog(ROOT), methodology_catalog=catalogue,
        decision_plan=decision.as_dict(), request=request,
        repository_path=str(workspace), base_commit=base,
        recipes=[{"id": "t", "command": ["true"], "expect": "success",
                  "required": True}] if writing else [],
        selection_source="explicit",
    )


def _roles(spec):
    return {
        task["id"]: execution_roles.resolve_role(task, task["kind"])
        for task in spec["tasks"]
    }


class CompiledContractRoleTests(unittest.TestCase):
    """Chaque tâche modèle compilée porte un rôle canonique, pas `worker`."""

    def test_architecture_program_names_every_execution_role(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = _workspace(directory)
            spec = _compiled(
                "architect", "compare deux approches d'architecture pour ce module",
                workspace,
            ).program_spec
        roles = _roles(spec)
        self.assertEqual(roles["constraints"], execution_roles.INVESTIGATOR)
        self.assertEqual(roles["alternative-1"], execution_roles.ARCHITECT_CANDIDATE)
        self.assertEqual(roles["alternative-2"], execution_roles.ARCHITECT_CANDIDATE)
        self.assertEqual(roles["architecture-synthesis"], execution_roles.SYNTHESIZER)
        self.assertEqual(roles["final-verification"], execution_roles.REVIEWER)
        self.assertEqual(roles["candidate-repair"], execution_roles.REPAIR_PRODUCER)
        self.assertNotIn(execution_roles.UNCLASSIFIED, set(roles.values()))

    def test_arena_program_names_a_judge(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = _workspace(directory)
            spec = _compiled(
                "arena", "compare deux approches contestées pour cette architecture",
                workspace,
            ).program_spec
        self.assertIn(execution_roles.JUDGE, set(_roles(spec).values()))
        self.assertIn(execution_roles.ARCHITECT_CANDIDATE, set(_roles(spec).values()))

    def test_investigation_program_names_explorers_and_a_synthesizer(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = _workspace(directory)
            spec = _compiled("how", "comment fonctionne ce module", workspace).program_spec
        values = set(_roles(spec).values())
        self.assertIn(execution_roles.EXPLORER, values)
        self.assertIn(execution_roles.SYNTHESIZER, values)

    def test_writing_program_names_a_writer(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = _workspace(directory)
            spec = _compiled("bug-fix", "corrige ce bug de cache", workspace).program_spec
        roles = _roles(spec)
        self.assertEqual(roles["implement"], execution_roles.WRITER)

    def test_every_compiled_role_stays_inside_the_closed_vocabulary(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = _workspace(directory)
            for method, request in (
                ("architect", "compare deux approches d'architecture pour ce module"),
                ("why", "pourquoi ce module échoue"),
                ("interrogate", "review ce changement"),
            ):
                spec = _compiled(method, request, workspace).program_spec
                for role in _roles(spec).values():
                    execution_roles.validate_role(role)


class RolePersistenceTests(unittest.TestCase):
    """Le rôle survit à la sérialisation, donc à un crash et à une reprise."""

    def test_recovery_reads_back_the_same_role(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = _workspace(directory)
            spec = _compiled(
                "architect", "compare deux approches d'architecture pour ce module",
                workspace,
            ).program_spec
        before = _roles(spec)
        restored = json.loads(json.dumps(spec))
        self.assertEqual(_roles(restored), before)
        # Une tâche compilée avant l'existence du champ reste traduisible.
        legacy = json.loads(json.dumps(spec))
        for task in legacy["tasks"]:
            if isinstance(task.get("multi_agent"), dict):
                task["multi_agent"].pop("execution_role", None)
        self.assertEqual(_roles(legacy), before)

    def test_quota_role_stays_coarse_so_control_capacity_is_preserved(self):
        self.assertEqual(execution_roles.quota_role(execution_roles.JUDGE), "judge")
        self.assertEqual(execution_roles.quota_role(execution_roles.REVIEWER), "reviewer")
        self.assertEqual(
            execution_roles.quota_role(execution_roles.SYNTHESIZER), "synthesizer"
        )
        for role in (execution_roles.WRITER, execution_roles.EXPLORER,
                     execution_roles.REPAIR_PRODUCER,
                     execution_roles.ARCHITECT_CANDIDATE):
            self.assertEqual(execution_roles.quota_role(role), "worker")

    def test_an_unknown_role_is_refused_rather_than_invented(self):
        with self.assertRaises(execution_roles.ExecutionRoleError):
            execution_roles.validate_role("architecte_en_chef")


class MeasurementSegmentationTests(unittest.TestCase):
    """Le compilateur de mesures segmente réellement les nouvelles observations."""

    @staticmethod
    def _observations(root, rows):
        path = Path(root) / "governor.db"
        connection = sqlite3.connect(path)
        connection.execute(
            "CREATE TABLE provider_observations (id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " provider_id TEXT, access_binding_id TEXT, observation_json TEXT,"
            " observed_at TEXT)"
        )
        for row in rows:
            connection.execute(
                "INSERT INTO provider_observations"
                " (provider_id,access_binding_id,observation_json,observed_at)"
                " VALUES (?,?,?,?)",
                ("provider-one", "binding-one", json.dumps(row), "2026-01-01T00:00:00Z"),
            )
        connection.commit()
        connection.close()

    @staticmethod
    def _observation(role, status="completed", error=None):
        row = {
            "profile_id": "profile-one", "technical_status": status,
            "error_code": error, "exit_code": 0 if status == "completed" else 7,
            "duration_seconds": 1.0,
        }
        if role is not None:
            row["role"] = role
        return row

    def test_new_observations_split_by_role_and_history_stays_apart(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._observations(root, [
                *[self._observation(execution_roles.REVIEWER) for _ in range(4)],
                *[self._observation(execution_roles.WRITER, "failed", "process_exit_1")
                  for _ in range(3)],
                # Observations historiques, sans rôle : elles ne bougent pas.
                *[self._observation(None) for _ in range(3)],
            ])
            payload = compile_qualifications(root, output=root / "out.json")
        by_key = {
            row["key"]: row for row in payload["qualifications"]
            if row["dimension"] == "role"
        }
        self.assertEqual(sorted(by_key), ["agent", "reviewer", "writer"])
        self.assertEqual(by_key["reviewer"]["success_rate"], 1.0)
        self.assertEqual(by_key["writer"]["success_rate"], 0.0)
        # Un échec de lancement reste de l'infrastructure, jamais une note.
        self.assertEqual(by_key["writer"]["task_failure_count"], 0)
        self.assertEqual(by_key["writer"]["infra_failure_count"], 3)

    def test_role_measurements_reach_the_selector(self):
        from performance import PerformanceSnapshot

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._observations(root, [
                self._observation(execution_roles.REVIEWER) for _ in range(5)
            ])
            payload = compile_qualifications(root, output=root / "out.json")
        snapshot = PerformanceSnapshot(payload)
        evidence = snapshot.evidence(
            "profile-one", ((("role"), execution_roles.REVIEWER),)
        )
        self.assertIsNotNone(evidence)
        self.assertEqual(evidence.status, "measured")
        self.assertEqual(evidence.sample_count, 5)


class RoleVocabularyPurityTests(unittest.TestCase):
    FORBIDDEN = ("claude", "codex", "grok", "openai", "anthropic", "xai", "cursor",
                 "gpt", "gemini", "deepseek", "llama", "mistral")

    def test_the_role_vocabulary_names_no_provider(self):
        text = (ROOT / "execution_roles.py").read_text(encoding="utf-8").lower()
        for marker in self.FORBIDDEN:
            self.assertNotIn(marker, text)


if __name__ == "__main__":
    unittest.main()
