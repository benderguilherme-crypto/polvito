"""Régressions des audits réels : sources et répartition, sans appel fournisseur."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from admission import AdmittedRunner
from catalog import Catalog
from model_selection import SelectionError, parse_selection, plan_roles, resolve_selection
from program import ProgramCoordinator
from store import SQLiteStore
from task_selection import plan_task_profiles
from tests.test_allowed_pool import profile
from tests.test_multi_agent_intelligence import profiles
from tests.test_source_authority import SeeingBackend, git, init_repo
from tests.test_source_fidelity import _compiled, HOW_PLAIN_REQUEST, ROOT
from workspace import (
    WorkspaceError, authorized_source_inventory, freeze_sources,
    frozen_sources_problem, git_history_context, materialize_commit,
)


class AuditSourcesTests(unittest.TestCase):
    def test_empty_commit_with_local_files_is_not_a_usable_source(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source"
            source.mkdir()
            git(source, "init", "-q")
            git(source, "-c", "user.name=Test User", "-c", "user.email=test@example.test",
                "commit", "--allow-empty", "-qm", "initial")
            base = git(source, "rev-parse", "HEAD")
            (source / "app.py").write_text("LOCAL_ONLY = True\n")
            (source / ".env").write_text("TOKEN=never-authorized\n")
            inventory = authorized_source_inventory(source, source_commit=base)
            self.assertEqual(inventory["files"], [])
            self.assertFalse(inventory["available"])
            history = git_history_context(source, base)
            self.assertFalse(history["available"])
            self.assertTrue(history["error"])
            runtime = Path(directory) / "runtime"
            runtime.mkdir()
            backend = SeeingBackend()
            compiled = _compiled("how", HOW_PLAIN_REQUEST, source, base)
            with SQLiteStore(runtime / "runtime.db") as store:
                coordinator = ProgramCoordinator(
                    store, profiles=profiles(), runtime_root=runtime,
                    runner_backend=AdmittedRunner(runtime, backend=backend), catalog=Catalog(ROOT),
                )
                with self.assertRaisesRegex(WorkspaceError, "authorized_sources_empty"):
                    coordinator.start(compiled.program_spec)
                self.assertEqual(backend.calls, [])
            self.assertEqual((source / "app.py").read_text(), "LOCAL_ONLY = True\n")

    def test_every_role_receives_exact_bytes_from_a_linked_worktree_with_spaces(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, base = init_repo(root, secrets=True)
            worktree = root / "linked workspace with spaces"
            git(source, "worktree", "add", "--detach", str(worktree), base)
            (worktree / "local.txt").write_text("NOT AUTHORIZED")
            backend = SeeingBackend()
            runtime = root / "runtime"
            runtime.mkdir()
            compiled = _compiled("how", HOW_PLAIN_REQUEST, worktree, base)
            with SQLiteStore(runtime / "runtime.db") as store:
                status = ProgramCoordinator(
                    store, profiles=profiles(), runtime_root=runtime,
                    runner_backend=AdmittedRunner(runtime, backend=backend), catalog=Catalog(ROOT),
                ).start(compiled.program_spec)
                self.assertEqual(status.run.state.value, "finished")
            self.assertGreaterEqual(len(backend.calls), 3)
            for call, view in zip(backend.calls, backend.views, strict=True):
                context = call["request"]["authorized_source_context"]
                self.assertTrue(context["available"])
                self.assertNotIn("live_origin", context)
                self.assertNotIn(str(worktree), str(context))
                self.assertIn("never permission to read another directory", call["prompt"])
                self.assertTrue(context["git_history"]["content"])
                self.assertEqual({entry["path"] for entry in context["files"]}, set(view))
                for entry in context["files"]:
                    self.assertEqual(entry["sha256"], hashlib.sha256(view[entry["path"]]).hexdigest())
                self.assertEqual(view["app.py"], b"VALUE = 1\n")
                self.assertNotIn("local.txt", view)
                self.assertNotIn(".env", view)

    def test_incomplete_blob_transfer_fails_instead_of_creating_a_partial_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, base = init_repo(root)
            with mock.patch("workspace._read_blobs", return_value=iter(())):
                with self.assertRaises(ValueError):
                    materialize_commit(source, base, root / "view")

    def test_a_changed_freeze_is_refused_without_live_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, base = init_repo(root)
            record = freeze_sources(source, root / "runtime", freeze_id="audit", source_commit=base)
            (Path(record["path"]) / "app.py").write_text("CHANGED")
            self.assertEqual(frozen_sources_problem(record), "frozen_sources_changed")
            self.assertEqual((source / "app.py").read_text(), "VALUE = 1\n")


class IndividualModelTests(unittest.TestCase):
    def test_any_positive_number_of_individual_models_can_be_authorized(self):
        inventory = {f"future-{i}": profile(f"vendor-{i}", adapter="future-adapter")
                     for i in range(12)}
        for count in (1, 2, 5, 12):
            chosen = list(inventory)[:count]
            self.assertEqual(parse_selection(",".join(chosen), inventory), chosen)
        with self.assertRaises(SelectionError):
            parse_selection("", inventory)
        with self.assertRaises(SelectionError):
            parse_selection("future-0,future-0", inventory)

    def test_menu_selects_one_model_without_authorizing_its_provider_siblings(self):
        inventory = {"first": profile("same-vendor"), "second": profile("same-vendor")}
        self.assertEqual(resolve_selection(None, inventory, interactive=True,
                                          read=lambda _: "2", write=lambda _: None), ["second"])

    def test_one_model_can_execute_a_task_but_cannot_verify_itself(self):
        inventory = {"only": profile("future")}
        tasks = [{"id": "analyse", "kind": "agent_readonly"}]
        assignment, _ = plan_task_profiles(tasks, ["only"], inventory, task_type="investigation")
        self.assertEqual(assignment, {"analyse": "only"})
        tasks.append({"id": "verify", "kind": "review", "depends_on": ["analyse"]})
        with self.assertRaises(SelectionError):
            plan_task_profiles(tasks, ["only"], inventory, task_type="investigation")

    def test_incompatible_profiles_are_not_used_or_granted_capabilities(self):
        inventory = {f"p{i}": profile(f"future-{i}") for i in range(4)}
        inventory["p3"]["capabilities"]["structured_output"] = "untested"
        inventory["p2"]["capabilities"]["read_workspace"] = "rejected"
        for legacy_flag in (True, False):
            plan = plan_roles(list(inventory), inventory, task_type="architecture",
                              methodology="how", drop_roleless=legacy_flag)
            self.assertEqual(set(plan.used), {"p0", "p1"})
            self.assertEqual(set(plan.allowed), set(inventory))
            self.assertNotEqual(plan.synthesizer, plan.verifier)
            self.assertEqual(len(plan.trace["excluded_from_method"]), 2)
        self.assertEqual(inventory["p3"]["capabilities"]["structured_output"], "untested")

    def test_tasks_filter_capabilities_even_for_a_pinned_profile(self):
        inventory = {"usable": profile("future"), "unqualified": profile("future")}
        inventory["unqualified"]["capabilities"]["read_workspace"] = "untested"
        tasks = [{"id": "read", "kind": "agent_readonly"}]
        assignment, _ = plan_task_profiles(tasks, list(inventory), inventory, task_type="investigation")
        self.assertEqual(assignment, {"read": "usable"})
        tasks[0]["profile"] = "unqualified"
        with self.assertRaises(SelectionError):
            plan_task_profiles(tasks, list(inventory), inventory, task_type="investigation")

    def test_writer_without_structured_output_can_only_receive_the_writer_role(self):
        inventory = {"reader-a": profile("future-a"), "reader-b": profile("future-b"),
                     "reader-c": profile("future-d"),
                     "writer": profile("future-c", write=True)}
        inventory["writer"]["capabilities"]["structured_output"] = "untested"
        plan = plan_roles(list(inventory), inventory, task_type="bug_fix", methodology="bug-fix")
        self.assertEqual(plan.synthesizer, "writer")
        self.assertNotIn("writer", plan.producers)
        self.assertNotEqual(plan.judge, "writer")
        self.assertEqual(inventory["writer"]["capabilities"]["structured_output"], "untested")


if __name__ == "__main__":
    unittest.main()
