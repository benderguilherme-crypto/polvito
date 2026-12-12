import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit
import io
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest import mock

import potato
from admission import AdmittedRunner
from catalog import Catalog
from catalog_checks import check_catalog
from models import RunState, VerificationKind
from playbooks import PLAYBOOK_BINDINGS, PlaybookCompileError, compile as compile_playbook
from prompt_builder import PROMPT_SOURCE_PATHS, prompt_entry_id
from program import ProgramCoordinator
from runner import RunnerResult
from store import SQLiteStore


ROOT = Path(__file__).resolve().parent.parent


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True,
        capture_output=True, text=True,
    ).stdout.strip()


class LocalWriter:
    def __init__(self):
        self.reservation_ids = []

    def describe(self, profile):
        return {"adapter": profile["adapter"], "cli_version": "local"}

    def start(self, invocation, context):
        self.reservation_ids.append(context.admission_token.reservation_id)
        target = context.workspace / "bug.py"
        target.write_text("print('FIXED')\n")
        return "writer"

    def poll(self, handle):
        return RunnerResult("completed", "patched", 0, None, None, {})

    def stop(self, handle, force=False):
        return RunnerResult("failed", None, -15, "stopped", None, {})


def _carried(prompt):
    """Le faux producteur reporte chaque réserve amont reçue (contrat why/how)."""

    raw = prompt.split("REFERENCE REQUEST\n", 1)[1].split("\n\nMETHODOLOGY BINDING", 1)[0]
    return [{"id": item["id"], "kept_in": "unknowns", "reason": "kept as stated"}
            for item in json.loads(raw).get("upstream_reservations_untrusted_data", [])]


class LocalReader(LocalWriter):
    def start(self, invocation, context):
        self.reservation_ids.append(context.admission_token.reservation_id)
        prompt = invocation.prompt
        if '"role": "final_verifier"' in prompt:
            output = {"verdict": "passed", "findings": [], "evidence": ["artifact"]}
        elif '"role": "causal_synthesizer"' in prompt:
            output = {
                "established_facts": ["fact"], "hypotheses": [],
                "proven_historical_reasons": [], "plausible_reasons": [],
                "unknowns": [], "evidence": ["bug.py"], "conclusion": "because",
                "sources_consulted": ["code: bug.py"],
                "reservations_carried": _carried(prompt),
            }
        else:
            output = {
                "facts": ["fact"], "hypotheses": [], "historical_reasons": [],
                "plausible_reasons": [], "unknowns": [], "evidence": ["bug.py"],
            }
        return json.dumps(output)

    def poll(self, handle):
        return RunnerResult("completed", handle, 0, None, None, {})


def invoke_cli(*arguments):
    with mock.patch.object(sys, "argv", ["potato", *arguments]):
        potato.main()


def local_profile():
    return {
        "id": "local-writer", "adapter": "codex", "model": "local",
        "family": "test", "auth_ref": "local", "options": {},
        "capabilities": {
            "read_workspace": "validated",
            "write_isolated_workspace": "validated",
            "execute_commands": "validated", "write_code": "validated",
            "structured_output": "validated", "review": "validated",
            "judge": "validated",
        },
    }


def source_repo(root):
    source = root / "source"
    source.mkdir()
    git(source, "init", "-q")
    git(source, "config", "user.name", "Test User")
    git(source, "config", "user.email", "user@example.test")
    (source / "bug.py").write_text("raise SystemExit('BUG')\n")
    git(source, "add", "bug.py")
    git(source, "commit", "-q", "-m", "base")
    return source, git(source, "rev-parse", "HEAD")


class PlaybookTests(unittest.TestCase):
    def test_all_initial_methodology_compiles_without_execution(self):
        catalog = Catalog(ROOT)
        check_catalog(catalog)
        with mock.patch("subprocess.Popen", side_effect=AssertionError("compiler launched a process")):
            for name in PLAYBOOK_BINDINGS:
                with self.subTest(name=name):
                    recipes = ([{"id": "check", "command": ["python", "-V"],
                                 "expect": "success"}]
                               if name in {"bug-fix-causal-diagnosis", "tdd", "feature", "refactoring"}
                               else [])
                    compiled = compile_playbook(
                        name, catalog=catalog, request="Fix the observed behaviour",
                        repository_path="/tmp/example", base_commit="abc", recipes=recipes,
                    )
                    self.assertEqual(compiled.program_spec["workflow"], "program.v2c")
                    self.assertEqual(set(compiled.catalog_binding),
                                     set(PLAYBOOK_BINDINGS[name]) |
                                     {prompt_entry_id(path) for path in PROMPT_SOURCE_PATHS})
            pinned = compile_playbook(
                "feature", catalog=catalog, request="Implement a feature",
                repository_path="/tmp/example", base_commit="abc",
                recipes=[{"id": "check", "command": ["python", "-V"], "expect": "success"}],
                operator_pin="local-writer",
            )
            self.assertEqual(pinned.program_spec["operator_pin"], "local-writer")
            self.assertEqual(pinned.program_spec["tasks"][0]["profile"], "local-writer")

    def test_compiled_bug_fix_runs_through_existing_program_and_real_local_check(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            source.mkdir()
            git(source, "init", "-q")
            git(source, "config", "user.name", "Test User")
            git(source, "config", "user.email", "user@example.test")
            (source / "bug.py").write_text("raise SystemExit('BUG')\n")
            git(source, "add", "bug.py")
            git(source, "commit", "-q", "-m", "base")
            base = git(source, "rev-parse", "HEAD")
            catalog = Catalog(ROOT)
            compiled = compile_playbook(
                "bug-fix-causal-diagnosis", catalog=catalog,
                request="Fix bug.py so the command succeeds",
                repository_path=str(source), base_commit=base,
                change_scope=["bug.py"], profile_id="local-writer",
                recipes=[{
                    "id": "functional", "command": [sys.executable, "bug.py"],
                    "expect": "success", "required_output": "FIXED",
                }],
            )
            profile = {
                "id": "local-writer", "adapter": "codex", "model": "local",
                "family": "test", "auth_ref": "local", "options": {},
                "capabilities": {
                    "read_workspace": "validated",
                    "write_isolated_workspace": "validated",
                    "execute_commands": "validated", "write_code": "validated",
                },
            }
            runtime = root / "runtime"
            runtime.mkdir()
            with SQLiteStore(runtime / "store.db") as store:
                status = ProgramCoordinator(
                    store, runtime_root=runtime,
                    profiles={profile["id"]: profile},
                    runner_backend=AdmittedRunner(runtime, backend=LocalWriter()),
                    catalog=catalog,
                ).start(compiled.program_spec)
                self.assertEqual(status.run.state, RunState.FINISHED)
                self.assertEqual(sum(
                    item.kind is VerificationKind.COMMAND
                    for item in store.list_verifications(status.run.id)
                ), 1)
                self.assertEqual(store.get_run(status.run.id).spec["catalog_binding"],
                                 compiled.catalog_binding)
            self.assertEqual(git(source, "status", "--porcelain"), "")

    def test_cli_run_compiles_executes_and_remains_visible_to_runtime(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, base = source_repo(root)
            runtime = root / "runtime"
            recipes = root / "recipes.json"
            recipes.write_text(json.dumps([{
                "id": "functional", "command": [sys.executable, "bug.py"],
                "expect": "success", "required_output": "FIXED",
            }]))
            backend = LocalWriter()
            profile = local_profile()
            # Le compte rendu narré est un appel hors budget du run (scope adhoc) :
            # ce test ne compte que les réservations du run lui-même.
            with mock.patch.object(potato, "_active_profiles", return_value={profile["id"]: profile}), \
                 mock.patch.object(potato, "_report_profile", return_value=None), \
                 mock.patch.object(potato, "_admitted_runner",
                                   side_effect=lambda path: AdmittedRunner(path, backend=backend)):
                with redirect_stdout(output := io.StringIO()):
                    invoke_cli(
                        "playbook", "run", "bug-fix-causal-diagnosis",
                        "--request", "Fix bug.py so the command succeeds",
                        "--repository-path", str(source), "--base-commit", base,
                        "--recipes-file", str(recipes), "--profile", profile["id"],
                        "--operator-pin", profile["id"], "--runtime-root", str(runtime),
                    )
                run_id = next(line[4:] for line in output.getvalue().splitlines()
                              if line.startswith("id: "))
                with redirect_stdout(status_output := io.StringIO()):
                    invoke_cli("status", run_id, "--runtime-root", str(runtime))
            self.assertIn("RUN\n", output.getvalue())
            self.assertIn(f"id: {run_id}", status_output.getvalue())
            self.assertIn("state: finished", status_output.getvalue())
            with SQLiteStore(runtime / "runtime.db") as store:
                run = store.get_run(run_id)
                self.assertEqual(run.state, RunState.FINISHED)
                self.assertEqual(run.spec["playbook"], "bug-fix-causal-diagnosis")
                self.assertEqual(run.spec["operator_pin"], profile["id"])
                self.assertEqual(run.spec["tasks"][0]["profile"], profile["id"])
                self.assertTrue(run.spec["catalog_binding"])
                self.assertEqual(sum(
                    item.kind is VerificationKind.COMMAND
                    for item in store.list_verifications(run_id)
                ), 1)
            with closing(sqlite3.connect(runtime / "governor.db")) as connection:
                reservations = connection.execute(
                    "SELECT id, root_run_id FROM reservations WHERE root_run_id=?", (run_id,)
                ).fetchall()
            self.assertTrue(backend.reservation_ids)
            self.assertTrue(set(backend.reservation_ids) <= {row[0] for row in reservations})
            self.assertTrue(all(row[1] == run_id for row in reservations))
            # Run APPROVED : le correctif vérifié est appliqué au dépôt, non indexé.
            self.assertEqual(git(source, "status", "--porcelain"), "M bug.py")
            self.assertEqual(git(source, "diff", "--cached", "--name-only"), "")
            self.assertIn("delivery: APPLIED", output.getvalue())
            self.assertIn("FINAL REPORT", output.getvalue())
            with SQLiteStore(runtime / "runtime.db") as store:
                self.assertEqual(
                    [event.event_type for event in store.list_events(run_id)
                     if event.event_type.startswith("delivery.")],
                    ["delivery.apply_started", "delivery.applied"],
                )

    def test_cli_list_and_compile_do_not_launch_processes(self):
        with mock.patch("subprocess.Popen", side_effect=AssertionError("provider launched")):
            with redirect_stdout(list_output := io.StringIO()):
                invoke_cli("playbook", "list")
            with redirect_stdout(compile_output := io.StringIO()):
                invoke_cli(
                    "playbook", "compile", "why", "--request", "Analyse the design",
                    "--repository-path", "/tmp/example", "--base-commit", "abc",
                )
        self.assertIn("why", json.loads(list_output.getvalue()))
        self.assertEqual(json.loads(compile_output.getvalue())["playbook"], "why")

    def test_cli_compile_reads_the_project_verification_by_default(self):
        # 27 oct. : sans --base-commit le CLI refusait ; le fichier du projet passé en
        # --recipes-file plantait (liste attendue).
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            git(repo, "init", "-q", "-b", "main")
            git(repo, "config", "user.name", "Test User")
            git(repo, "config", "user.email", "user@example.test")
            (repo / ".potato").mkdir()
            verification = repo / ".potato" / "verification.json"
            verification.write_text(json.dumps({"version": "potato-verification-1", "recipes": [
                {"id": "project-tests", "command": ["python3", "-V"], "expect": "success"}]}))
            (repo / "app.py").write_text("x = 1\n")
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "base")
            for extra in ((), ("--recipes-file", str(verification))):
                with self.subTest(extra=extra), \
                        redirect_stdout(output := io.StringIO()):
                    invoke_cli("playbook", "compile", "bug-fix", "--request", "Fix x",
                               "--repository-path", str(repo), *extra)
                self.assertIn("project-tests", output.getvalue())

    def test_cli_run_readonly_why_needs_no_recipes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, base = source_repo(root)
            runtime = root / "runtime"
            backend = LocalReader()
            profile = local_profile()
            # Deux modèles distincts : la vérification indépendante est obligatoire.
            second = {**local_profile(), "id": "local-second", "model": "second",
                      "family": "other", "auth_ref": "second"}
            active = {profile["id"]: profile, second["id"]: second}
            from model_probe import ProbeResult

            def probe(profile_, **_):
                return ProbeResult(profile_["id"], "codex", str(profile_["model"]), (), True, "ok")

            with mock.patch.object(potato, "_active_profiles", return_value=active), \
                 mock.patch("model_selection.probe_profile", probe), \
                 mock.patch.object(potato, "_admitted_runner",
                                   side_effect=lambda path: AdmittedRunner(path, backend=backend)):
                with redirect_stdout(output := io.StringIO()):
                    invoke_cli(
                        "playbook", "run", "why", "--request", "Analyse the design",
                        "--repository-path", str(source), "--base-commit", base,
                        "--runtime-root", str(runtime),
                        "--models", "local-writer,local-second",
                    )
            run_id = next(line[4:] for line in output.getvalue().splitlines()
                          if line.startswith("id: "))
            with SQLiteStore(runtime / "runtime.db") as store:
                run = store.get_run(run_id)
            self.assertEqual(run.state, RunState.FINISHED)
            self.assertEqual(run.spec["tasks"][0]["kind"], "agent_readonly")
            self.assertTrue(backend.reservation_ids)

    def test_cli_run_writer_without_recipes_fails_before_admission(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / "runtime"
            with mock.patch.object(potato, "_admitted_runner",
                                   side_effect=AssertionError("admission started")):
                with self.assertRaises(PlaybookCompileError):
                    invoke_cli(
                        "playbook", "run", "tdd", "--request", "Fix the behaviour",
                        "--repository-path", str(root), "--base-commit", "abc",
                        "--runtime-root", str(runtime),
                    )
            self.assertFalse((runtime / "runtime.db").exists())
            self.assertFalse((runtime / "governor.db").exists())
