"""Invariants issus de la validation réelle bug-cursor-ties (16/09/2026).

Deux défauts y ont été isolés, sans qu'aucun test ne les couvre :

1. le prompt WRITER annonçait le dépôt SOURCE (lecture seule) alors que
   l'agent tournait dans le clone isolé inscriptible. Codex a suivi le
   prompt, constaté que la cible était en lecture seule et n'a rien écrit :
   patch vide, exit technique 0, aucune erreur visible ;
2. la réponse finale du runner n'était persistée nulle part sur le chemin
   writer — stdout et stderr l'étaient, `final_output` restait None.

Aucun provider réel n'est lancé ici : le runner bas niveau est factice.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from prompt_builder import WriterPrompt, announced_workspace, build_prompt, build_selected_prompt, build_writer_prompt
from runner import RunnerResult
from runtime import WriterRuntime, WriterWorkspaceMismatchError
from store import SQLiteStore


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


class RunnerEspion:
    """Runner bas niveau factice : enregistre ce que le writer reçoit."""

    def __init__(self, *, final_output="REPONSE FINALE DU WRITER",
                 stdout="ligne stdout", stderr="ligne stderr", write=True):
        self.final_output = final_output
        self.stdout = stdout
        self.stderr = stderr
        self.write = write
        self.prompt = None
        self.workdir = None
        self.permissions = None

    def describe(self, profile):
        return {"adapter": profile["adapter"]}

    def start(self, invocation, execution_context):
        self.prompt = invocation.prompt
        self.workdir = Path(execution_context.workspace)
        self.permissions = set(execution_context.permissions)
        if self.write:
            (self.workdir / "app.py").write_text("print('patched')\n")
        return object()

    def poll(self, handle):
        return RunnerResult("completed", self.final_output, 0, None, None,
                            {"stdout": self.stdout, "stderr": self.stderr})

    def stop(self, handle):
        return self.poll(handle)


class WriterWorkspaceAlignmentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / "source"
        self.source.mkdir()
        git(self.source, "init", "-q")
        git(self.source, "config", "user.name", "Test User")
        git(self.source, "config", "user.email", "user@example.test")
        (self.source / "app.py").write_text("print('base')\n")
        git(self.source, "add", "app.py")
        git(self.source, "commit", "-q", "-m", "initial")
        self.base_commit = git(self.source, "rev-parse", "HEAD")
        self.source_digest = (self.source / "app.py").read_text()
        self.store = SQLiteStore(self.root / "runtime.db")
        self.run = self.store.create_run({"request": "write"}, {})
        self.task = self.store.list_tasks(self.run.id)[1]
        self.profile = {
            "id": "codex-writer", "adapter": "codex", "model": "fake",
            "family": "openai", "auth_ref": "test", "options": {},
            "capabilities": {
                "read_workspace": "validated",
                "write_isolated_workspace": "validated",
                "execute_commands": "validated",
                "structured_output": "untested", "write_code": "validated",
                "review": "untested", "judge": "untested"},
        }

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def _runtime(self, espion):
        return WriterRuntime(
            store=self.store, profiles={self.profile["id"]: self.profile},
            runtime_root=self.root / "potato", runner_backend=espion,
            poll_interval=0, stop_confirmation_timeout=0.1)

    def _prompt_depuis_le_clone(self, clone: Path) -> WriterPrompt:
        return build_writer_prompt(
            request=json.dumps({"request": "repare la pagination"}),
            workspace=clone, task_type="bug_fix", topology="solo",
            phase="writer", playbooks=())

    # ------------------------------------------------ 1. alignement writer

    def test_le_prompt_annonce_le_clone_writer_et_pas_la_source(self):
        espion = RunnerEspion()
        outcome = self._runtime(espion).run_writer(
            run_id=self.run.id, task_id=self.task.id,
            profile_id=self.profile["id"],
            prompt=self._prompt_depuis_le_clone,
            source_repo=self.source, base_commit=self.base_commit,
            change_scope=["**"], timeout_seconds=5)

        annonce = announced_workspace(espion.prompt)
        self.assertIsNotNone(annonce)
        # (1) prompt == clone writer effectif, et surtout PAS la source
        self.assertEqual(Path(annonce).resolve(), espion.workdir.resolve())
        self.assertNotEqual(Path(annonce).resolve(), self.source.resolve())
        # (2) cwd/workdir du process == ce même clone
        self.assertFalse(espion.workdir.exists())  # supprimé après gel des preuves
        # (3) la racine inscriptible couvre ce clone
        self.assertIn("write_isolated_workspace", espion.permissions)
        self.assertEqual(espion.workdir.parent.name, self.run.id)
        # (4) le freeze inspecte le MÊME clone : le patch en sort
        artifact = self.store.get_artifact(outcome.artifact.id)
        self.assertEqual(artifact.metadata["manifest"]["modified"], ["app.py"])
        # (5) la source d'origine n'a pas bougé
        self.assertEqual((self.source / "app.py").read_text(),
                         self.source_digest)
        self.assertEqual(git(self.source, "status", "--short"), "")

    def test_writer_prompt_conserve_exactement_le_texte_existant(self):
        clone = self.root / "clone-annonce"
        structured = self._prompt_depuis_le_clone(clone)
        legacy_text = build_selected_prompt(
            request=json.dumps({"request": "repare la pagination"}),
            workspace=str(clone), task_type="bug_fix", topology="solo",
            phase="writer", playbooks=())
        self.assertEqual(structured.text, legacy_text)
        self.assertEqual(structured.declared_workspace, clone)

    def test_un_prompt_qui_annonce_la_source_est_refuse_avant_tout_lancement(self):
        """Le défaut exact de bug-cursor-ties ne peut plus atteindre l'agent."""
        espion = RunnerEspion()
        prompt_desaligne = build_selected_prompt(
            request="{}", workspace=str(self.source), task_type="bug_fix",
            topology="solo", phase="writer", playbooks=())

        with self.assertRaises(WriterWorkspaceMismatchError):
            self._runtime(espion).run_writer(
                run_id=self.run.id, task_id=self.task.id,
                profile_id=self.profile["id"],
                prompt=WriterPrompt(prompt_desaligne, self.source),
                source_repo=self.source, base_commit=self.base_commit,
                change_scope=["**"], timeout_seconds=5)

        self.assertIsNone(espion.prompt)      # aucun lancement

    def test_texte_et_declaration_structuree_incoherents_sont_refuses(self):
        espion = RunnerEspion()
        mauvais_texte = build_selected_prompt(
            request="{}", workspace=str(self.source), task_type="bug_fix",
            topology="solo", phase="writer", playbooks=())
        with self.assertRaises(WriterWorkspaceMismatchError):
            self._runtime(espion).run_writer(
                run_id=self.run.id, task_id=self.task.id,
                profile_id=self.profile["id"],
                prompt=lambda clone: WriterPrompt(mauvais_texte, clone),
                source_repo=self.source, base_commit=self.base_commit,
                change_scope=["**"], timeout_seconds=5)
        self.assertIsNone(espion.prompt)

    def test_workspace_heading_in_custom_prompt_cannot_contradict_clone(self):
        espion = RunnerEspion()
        with self.assertRaises(WriterWorkspaceMismatchError):
            self._runtime(espion).run_writer(
                run_id=self.run.id, task_id=self.task.id,
                profile_id=self.profile["id"],
                prompt=lambda clone: WriterPrompt("WORKSPACE\n" + str(self.source) + "\n", clone),
                source_repo=self.source, base_commit=self.base_commit,
                change_scope=["**"], timeout_seconds=5)
        self.assertIsNone(espion.prompt)

    def test_prompt_texte_brut_reste_compatible_sans_declaration(self):
        espion = RunnerEspion()
        outcome = self._runtime(espion).run_writer(
            run_id=self.run.id, task_id=self.task.id,
            profile_id=self.profile["id"], prompt="Corrige app.py",
            source_repo=self.source, base_commit=self.base_commit,
            change_scope=["**"], timeout_seconds=5)
        self.assertEqual(espion.prompt, "Corrige app.py")
        self.assertEqual(outcome.artifact.metadata["manifest"]["modified"], ["app.py"])

    def test_program_writer_keeps_objective_and_declares_actual_clone(self):
        from program import DefaultProgramExecutor
        run = self.store.create_program_run({
            "workflow": "program.v2c", "request": "write", "repository_path": str(self.source),
            "base_commit": self.base_commit, "change_scope": ["**"],
            "tasks": [{"id": "writer-a", "kind": "writer", "objective": "Patch app.py exactly",
                       "depends_on": [], "required": True}],
        }, {})
        task = self.store.get_task_by_step(run.id, "writer-a")
        attempt = self.store.create_attempt(task.id)
        clone = self.root / "actual-program-clone"
        captured = {}

        def fake_run_writer(_runtime, **kwargs):
            captured.update(kwargs)
            captured["structured"] = kwargs["prompt"](clone)
            return SimpleNamespace(artifact=SimpleNamespace(id="fake-artifact"))

        executor = DefaultProgramExecutor(self.root / "runtime.db", profiles={self.profile["id"]: self.profile},
                                          runtime_root=self.root / "program-runtime")
        with mock.patch.object(executor, "_bound_input_identities", return_value=[]), \
             mock.patch("runtime.WriterRuntime.run_writer", fake_run_writer):
            result = executor._writer(self.store, run, task, attempt)
        self.assertEqual(result.artifact_ids, ("fake-artifact",))
        self.assertIsInstance(captured["structured"], WriterPrompt)
        self.assertEqual(captured["structured"].text, "Patch app.py exactly")
        self.assertEqual(captured["structured"].declared_workspace, clone)

    def test_legacy_writer_all_live_roles_announce_and_freeze_actual_clone(self):
        import potato
        import runtime
        (self.source / "app.py").chmod(0o444)
        seen = []
        original_prompt = WriterPrompt

        class CapturedPrompt(original_prompt):
            def __post_init__(self):
                super().__post_init__()
                seen.append(self)

        for role in ("feature", "bug-fix", "refactoring", "hardest-tasks"):
            with self.subTest(role=role):
                self.assertEqual(potato.CONFIG["capabilities"][role], "write_workspace")
                self.assertIn("codex", potato.CONFIG["roles"][role])
                espion = RunnerEspion()

                class LocalRuntime(runtime.WriterRuntime):
                    def __init__(self, **kwargs):
                        kwargs.pop("runner_backend", None)
                        super().__init__(**kwargs, runner_backend=espion, poll_interval=0)

                with mock.patch.object(potato, "_profile_for_agent", return_value=self.profile), \
                     mock.patch.object(potato, "_runtime_root", return_value=self.root / f"legacy-{role}"), \
                     mock.patch("runtime.WriterRuntime", LocalRuntime), \
                     mock.patch("prompt_builder.WriterPrompt", CapturedPrompt):
                    agent, code, output, error = potato._run_legacy_isolated_writer(
                        "codex", potato.LegacyWriterRequest(role, "legacy request"), self.source)
                self.assertEqual((agent, code), ("codex", 0), error)
                self.assertIn("frozen_artifact=", output)
                structured = seen[-1]
                self.assertEqual(structured.text, build_prompt(role, "legacy request", str(espion.workdir)))
                self.assertEqual(Path(announced_workspace(espion.prompt)).resolve(), espion.workdir.resolve())
                self.assertEqual(structured.declared_workspace.resolve(), espion.workdir.resolve())
                self.assertNotEqual(espion.workdir.resolve(), self.source.resolve())
                self.assertIn("write_isolated_workspace", espion.permissions)
                with SQLiteStore(next((self.root / f"legacy-{role}" / "legacy" / "runs").glob("*.db"))) as store:
                    run_id = store.connection.execute("SELECT id FROM runs").fetchone()["id"]
                    candidate = next(artifact for artifact in store.list_artifacts(run_id)
                                     if artifact.metadata.get("role") == "candidate")
                    self.assertEqual(candidate.metadata["manifest"]["modified"], ["app.py"])
                    self.assertEqual(Path(candidate.location).parent.name, espion.workdir.name)
                    self.assertEqual(Path(candidate.location).parent.parent.name,
                                     espion.workdir.parent.name)
                    self.assertTrue(Path(candidate.location).is_file())
        self.assertEqual((self.source / "app.py").read_text(), self.source_digest)
        self.assertEqual(git(self.source, "status", "--short"), "")

    def test_legacy_source_text_with_clone_declaration_is_rejected_before_runner(self):
        espion = RunnerEspion()
        source_prompt = build_prompt("bug-fix", "legacy request", str(self.source))
        with self.assertRaises(WriterWorkspaceMismatchError):
            self._runtime(espion).run_writer(
                run_id=self.run.id, task_id=self.task.id,
                profile_id=self.profile["id"],
                prompt=lambda clone: WriterPrompt(source_prompt, clone),
                source_repo=self.source, base_commit=self.base_commit,
                change_scope=["**"], timeout_seconds=5)
        self.assertIsNone(espion.prompt)

    # ------------------------------------------------- 3. final_output

    def test_stdout_stderr_et_final_output_sont_persistes_separement(self):
        espion = RunnerEspion(final_output="REPONSE FINALE DISTINCTE",
                              stdout="STDOUT BRUT", stderr="STDERR BRUT")
        outcome = self._runtime(espion).run_writer(
            run_id=self.run.id, task_id=self.task.id,
            profile_id=self.profile["id"],
            prompt=self._prompt_depuis_le_clone,
            source_repo=self.source, base_commit=self.base_commit,
            change_scope=["**"], timeout_seconds=5)
        artifact_id = outcome.artifact.id
        self.store.close()

        # Relecture après fermeture/réouverture : la preuve est sur disque.
        with SQLiteStore(self.root / "runtime.db") as relu:
            metadata = relu.get_artifact(artifact_id).metadata
        self.assertEqual(metadata["final_output"], "REPONSE FINALE DISTINCTE")
        self.assertEqual(metadata["exit_code"], 0)
        self.assertEqual(metadata["technical_status"], "completed")
        self.store = SQLiteStore(self.root / "runtime.db")

    def test_writer_artifact_final_output_redacts_known_secret(self):
        secret = "fake-artifact-token-123456"
        espion = RunnerEspion(final_output=f"done {secret}")
        with mock.patch.dict(os.environ, {"POTATO_TEST_SECRET": secret}):
            outcome = self._runtime(espion).run_writer(
                run_id=self.run.id, task_id=self.task.id,
                profile_id=self.profile["id"], prompt=self._prompt_depuis_le_clone,
                source_repo=self.source, base_commit=self.base_commit,
                change_scope=["**"], timeout_seconds=5)
        self.assertEqual(self.store.get_artifact(outcome.artifact.id).metadata["final_output"],
                         "done [REDACTED]")

    def test_final_output_absent_est_represente_explicitement(self):
        """Si le runner n'expose aucune réponse finale, on l'enregistre tel
        quel — jamais une valeur fabriquée depuis stdout."""
        espion = RunnerEspion(final_output=None, stdout="STDOUT SEUL")
        outcome = self._runtime(espion).run_writer(
            run_id=self.run.id, task_id=self.task.id,
            profile_id=self.profile["id"],
            prompt=self._prompt_depuis_le_clone,
            source_repo=self.source, base_commit=self.base_commit,
            change_scope=["**"], timeout_seconds=5)
        metadata = self.store.get_artifact(outcome.artifact.id).metadata
        self.assertIn("final_output", metadata)
        self.assertIsNone(metadata["final_output"])
        self.assertNotEqual(metadata["final_output"], "STDOUT SEUL")


class ReadonlyNonRegressionTests(unittest.TestCase):
    """Une tâche readonly garde son snapshot readonly et aucun droit
    d'écriture — le correctif writer ne doit rien y changer."""

    def test_le_readonly_annonce_son_snapshot_et_jamais_la_source(self):
        import routing
        from routing import IntelligenceExecutor, IntelligenceRouter

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        source = root / "source"
        source.mkdir()
        git(source, "init", "-q")
        git(source, "config", "user.name", "Test User")
        git(source, "config", "user.email", "user@example.test")
        (source / "app.py").write_text("print('base')\n")
        git(source, "add", "app.py")
        git(source, "commit", "-q", "-m", "initial")

        vus = {}

        class BackendEspion:
            def execute(self, profile, prompt, workspace, **kwargs):
                vus["prompt"] = prompt
                vus["workspace"] = Path(workspace)
                return RunnerResult("completed", "lecture", 0, None, None, {})

        profiles = {
            "codex-default": {
                "id": "codex-default", "adapter": "codex", "model": "fake",
                "family": "openai", "auth_ref": "test", "options": {},
                "capabilities": {
                    "read_workspace": "validated",
                    "write_isolated_workspace": "validated",
                    "execute_commands": "validated",
                    "structured_output": "validated",
                    "write_code": "validated", "review": "validated",
                    "judge": "validated"},
            }
        }
        plan = IntelligenceRouter(profiles).plan(
            "Analyse le comportement de la pagination et explique-le.",
            workspace=source)
        self.assertEqual(plan.execution_status, "supported")
        self.assertFalse(plan.needs_write)

        executor = IntelligenceExecutor(
            profiles, agent_backend=BackendEspion(),
            runtime_root=root / "runtime")
        executor.execute(plan, "Analyse la pagination.", source)

        annonce = announced_workspace(vus["prompt"])
        self.assertIsNotNone(annonce)
        # Le readonly garde son snapshot : ni la source, ni un clone writer.
        self.assertNotEqual(Path(annonce).resolve(), source.resolve())
        self.assertEqual(Path(annonce).resolve(), vus["workspace"].resolve())
        self.assertFalse(plan.needs_write)
        self.assertNotIn("write_code", plan.capabilities)
        self.assertNotIn("write_isolated_workspace", plan.capabilities)


if __name__ == "__main__":
    unittest.main()
