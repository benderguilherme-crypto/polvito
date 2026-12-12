"""Preuves du transfert local : octets effectivement observés par chaque rôle."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from admission import AdmittedRunner
from catalog import Catalog
from local_sources import import_local_sources
from model_selection import plan_roles, SelectionError
from program import ProgramCoordinator, ProgramDefinitionError
from store import SQLiteStore
from tests.test_allowed_pool import profile
from tests.test_multi_agent_intelligence import profiles
from tests.test_multi_agent_intelligence import routing_plan
from tests.test_source_authority import SeeingBackend, git, init_repo, tree
from tests.test_source_fidelity import _compiled, HOW_PLAIN_REQUEST, ROOT
from workspace import WorkspaceError
from workspace import validate_source_repo


class LocalDeliveryTests(unittest.TestCase):
    def test_cli_imports_authorized_local_files_before_planning(self):
        import potato
        from local_sources import ACTIVE_PROVENANCE

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, _ = init_repo(root)
            (source / "draft.py").write_text("DRAFT = True\n")
            received = []

            def plan(request, **options):
                view = Path(options["workspace"])
                self.assertNotEqual(view, source)
                self.assertEqual(tree(view), {"draft.py": b"DRAFT = True\n"})
                self.assertEqual(ACTIVE_PROVENANCE.get()["mode"], "local")
                received.append(view)

            with mock.patch.object(potato, "_prepare_models", return_value=None), \
                    mock.patch.object(potato, "_deferred_pool", return_value=None), \
                    mock.patch.object(potato, "_offline_model_discovery"), \
                    mock.patch.object(potato, "run_natural_request", side_effect=plan):
                potato._run_with_pool(
                    HOW_PLAIN_REQUEST, models_argument=None, workspace=str(source),
                    runtime_root=root / "runtime", recipes=None, dry_run=False,
                    methodology_override="how", source_mode="local", source_paths=["draft.py"])
            self.assertEqual(len(received), 1)
            self.assertIsNone(ACTIVE_PROVENANCE.get())

    def test_git_attributes_cannot_transform_the_authorized_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, _ = init_repo(root)
            (source / ".gitattributes").write_text("*.py text\n")
            (source / "app.py").write_bytes(b"VALUE = 8\r\n")
            imported, commit, proof = import_local_sources(source, root / "runtime",
                                                           paths=["."], consent=True)
            validate_source_repo(imported, commit)
            self.assertEqual((imported / "app.py").read_bytes(), b"VALUE = 8\r\n")
            self.assertEqual(git(imported, "show", f"{commit}:app.py"), "VALUE = 8")
            entry = next(item for item in proof["files"] if item["path"] == "app.py")
            self.assertEqual(entry["sha256"], hashlib.sha256(b"VALUE = 8\r\n").hexdigest())

    def test_empty_commit_and_linked_worktree_deliver_untracked_sources_to_every_role(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            original = root / "main repo with spaces"
            original.mkdir()
            git(original, "init", "-q")
            git(original, "-c", "user.name=Test User", "-c", "user.email=test@example.test",
                "commit", "--allow-empty", "-qm", "initial")
            base = git(original, "rev-parse", "HEAD")
            source = root / "linked worktree with spaces"
            git(original, "worktree", "add", "--detach", str(source), base)
            (source / "app.py").write_bytes(b"VALUE = 42\n")
            (source / "lib").mkdir()
            (source / "lib" / "util.py").write_bytes(b"def f(): return 42\n")
            (source / ".env").write_text("TOKEN=do-not-send-me")
            (source / "private.txt").write_text("OUTSIDE AUTHORIZED SCOPE")
            before = tree(source)
            backend = SeeingBackend()
            runtime = root / "runtime"
            runtime.mkdir()
            spec = _compiled("how", HOW_PLAIN_REQUEST, source, base).program_spec
            spec["source_policy"] = {"mode": "local", "consent": True,
                                     "paths": ["app.py", "lib"]}
            with SQLiteStore(runtime / "runtime.db") as store:
                status = ProgramCoordinator(
                    store, profiles=profiles(), runtime_root=runtime,
                    runner_backend=AdmittedRunner(runtime, backend=backend), catalog=Catalog(ROOT),
                ).start(spec)
                self.assertEqual(status.run.state.value, "finished")
                proof = status.run.spec["source_provenance"]
            self.assertGreaterEqual(len(backend.views), 3)
            for call, view in zip(backend.calls, backend.views, strict=True):
                self.assertEqual(view, {"app.py": b"VALUE = 42\n",
                                        "lib/util.py": b"def f(): return 42\n"})
                context = call["request"]["authorized_source_context"]
                self.assertEqual(context["source_mode"], "local")
                self.assertEqual(context["original_base_commit"], base)
                self.assertFalse(context["git_history"]["available"])
                self.assertNotIn(str(source), str(context))
                for entry in context["files"]:
                    self.assertEqual(entry["sha256"], hashlib.sha256(view[entry["path"]]).hexdigest())
            self.assertEqual(len(proof["files"]), 2)
            self.assertEqual(tree(source), before)
            self.assertEqual(git(source, "rev-parse", "HEAD"), base)

    def test_modified_deleted_untracked_ignored_and_secrets_have_explicit_outcomes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, base = init_repo(root)
            (source / "app.py").write_bytes(b"VALUE = 99\n")
            # Suppression dans le dépôt de test uniquement, pour reproduire une suppression locale.
            (source / "lib" / "util.py").unlink()
            (source / "new.py").write_bytes(b"NEW = True\n")
            (source / ".env").write_text("PASSWORD=never-send-this")
            (source / "settings.py").write_text("api_key = 'sk-sensitive-sentinel-123456'")
            (source / ".gitignore").write_text("ignored.txt\n")
            (source / "ignored.txt").write_text("SHOULD STAY PRIVATE")
            imported, commit, proof = import_local_sources(
                source, root / "runtime", paths=["."], consent=True)
            view = tree(imported)
            self.assertEqual(view["app.py"], b"VALUE = 99\n")
            self.assertEqual(view["new.py"], b"NEW = True\n")
            for path in (".env", "settings.py", "ignored.txt", "lib/util.py"):
                self.assertNotIn(path, view)
            self.assertIn("settings.py", {item["path"] for item in proof["excluded"]})
            self.assertNotEqual(commit, base)
            self.assertEqual(git(source, "rev-parse", "HEAD"), base)
            self.assertIn("VALUE = 1", proof["git_history"]["content"])

    def test_consent_scope_and_symlinks_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, _ = init_repo(root)
            for paths, consent in ((["."], False), ([], True), (["../"], True),
                                   ([str(source)], True), ([".env"], True)):
                with self.subTest(paths=paths, consent=consent), self.assertRaises(WorkspaceError):
                    import_local_sources(source, root / "runtime", paths=paths, consent=consent)
            (source / "escape.py").symlink_to(root / "outside")
            (root / "outside").write_text("PRIVATE")
            with self.assertRaisesRegex(WorkspaceError, "unsafe"):
                import_local_sources(source, root / "runtime", paths=["escape.py"], consent=True)


class IndependentModelsTests(unittest.TestCase):
    def test_planning_compilation_and_execution_agree_for_two_to_six_models(self):
        for count in range(2, 7):
            with self.subTest(count=count), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                source, base = init_repo(root)
                inventory = {f"m{i}": {**profile(f"future-{i}"), "id": f"m{i}"}
                             for i in range(count)}
                inventory["incompatible"] = {**profile("bad"), "id": "incompatible"}
                inventory["incompatible"]["capabilities"]["structured_output"] = "untested"
                roles = plan_roles(list(inventory), inventory, task_type="investigation", methodology="how")
                routed = routing_plan("how")
                routed["role_assignment"] = roles.as_assignment()
                with mock.patch("tests.test_source_fidelity.routing_plan", return_value=routed):
                    spec = _compiled("how", HOW_PLAIN_REQUEST, source, base).program_spec
                backend = SeeingBackend()
                runtime = root / "runtime"
                runtime.mkdir()
                with SQLiteStore(runtime / "runtime.db") as store:
                    result = ProgramCoordinator(
                        store, profiles=inventory, runtime_root=runtime,
                        runner_backend=AdmittedRunner(runtime, backend=backend), catalog=Catalog(ROOT),
                    ).start(spec)
                    self.assertEqual(result.run.state.value, "finished")
                    used = {task.metadata.get("profile") for task in store.list_tasks(result.run.id)} - {None}
                    self.assertEqual(used, set(roles.used))
                    self.assertNotIn("incompatible", used)
                self.assertGreaterEqual(len(backend.views), 4)
                self.assertTrue(all(view["app.py"] == b"VALUE = 1\n" for view in backend.views))

    def test_an_explicit_plan_cannot_bypass_runtime_independence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, base = init_repo(root)
            spec = _compiled("how", HOW_PLAIN_REQUEST, source, base).program_spec
            for task in spec["tasks"]:
                if task.get("multi_agent", {}).get("role") == "final_verifier":
                    task["profile"] = "alpha"
            runtime = root / "runtime"
            runtime.mkdir()
            backend = SeeingBackend()
            with SQLiteStore(runtime / "runtime.db") as store:
                with self.assertRaisesRegex(ProgramDefinitionError, "independent"):
                    ProgramCoordinator(store, profiles=profiles(), runtime_root=runtime,
                                       runner_backend=AdmittedRunner(runtime, backend=backend),
                                       catalog=Catalog(ROOT)).start(spec)
            self.assertFalse(backend.calls)

    def test_two_models_share_production_but_never_certify_their_own_work(self):
        inventory = {name: profile(name) for name in ("alpha", "beta")}
        for method in ("how", "why", "interrogate"):
            plan = plan_roles(list(inventory), inventory, task_type="investigation", methodology=method)
            self.assertTrue(plan.independent)
            self.assertFalse(plan.cross_review)
            self.assertNotIn(plan.verifier, plan.producers)
            self.assertNotEqual(plan.verifier, plan.synthesizer)
        with self.assertRaises(SelectionError):
            plan_roles(list(inventory), inventory, task_type="architecture", methodology="arena")

    def test_one_to_six_models_and_incompatible_profile(self):
        for count in range(1, 7):
            inventory = {f"m{i}": profile(f"future-{i}", adapter="future") for i in range(count)}
            inventory["incompatible"] = profile("bad")
            inventory["incompatible"]["capabilities"]["read_workspace"] = "rejected"
            if count == 1:
                with self.assertRaises(SelectionError):
                    plan_roles(list(inventory), inventory, task_type="investigation", methodology="how")
                continue
            plan = plan_roles(list(inventory), inventory, task_type="investigation", methodology="how")
            self.assertNotIn("incompatible", plan.used)
            self.assertNotIn(plan.verifier, plan.producers)
            self.assertNotEqual(plan.verifier, plan.synthesizer)

    def test_alias_profiles_do_not_create_an_independent_model(self):
        inventory = {name: {**profile("same-model"), "family": name}
                     for name in ("first", "alias", "alias2")}
        with self.assertRaises(SelectionError):
            plan_roles(list(inventory), inventory, task_type="investigation", methodology="how")


if __name__ == "__main__":
    unittest.main()
