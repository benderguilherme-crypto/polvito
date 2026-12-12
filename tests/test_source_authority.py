"""Autorité des sources : seul base_commit est visible des modèles.

Le checkout humain sert à identifier le dépôt, vérifier son état Git et
déterminer le commit de base. Les fichiers untracked ou ignorés (.env) sont
tolérés, mais n'atteignent jamais un snapshot, une copie figée, une empreinte,
un candidat, un juge, une synthèse ou le writer.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import io
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

import potato
import tests.test_methodology as methodology_tests
import tests.test_multi_agent_intelligence as multi_agent_tests
from admission import AdmittedRunner
from catalog import Catalog
from methodology import MethodologyCatalog
from playbooks import compile as compile_methodology
from program import ProgramCoordinator
from routing import TaskPlan, TeamPlan
from store import SQLiteStore
from workspace import (
    DirtySourceRepositoryError,
    authorized_source_inventory,
    create_readonly_snapshot,
    freeze_sources,
    is_secret_name,
    validate_source_repo,
)


ROOT = Path(__file__).resolve().parent.parent
HIDDEN = {"notes.txt", ".env"}
SECRET_CONTENT = "TOKEN=never-shown-to-a-model"
# Secrets commités dans base_commit : retirés de toute vue modèle.
COMMITTED_SECRETS = {
    ".env": "COMMITTED_TOKEN=committed-secret-value\n",
    "id_rsa": "-----BEGIN OPENSSH PRIVATE KEY-----committed-key\n",
}


def git(repo, *args, check=True):
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=check, capture_output=True, text=True,
    ).stdout.strip()


def init_repo(root, *, secrets=False):
    source = Path(root) / "source"
    source.mkdir()
    git(source, "init", "-q")
    git(source, "config", "user.name", "Test User")
    git(source, "config", "user.email", "user@example.test")
    (source / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (source / "lib").mkdir()
    (source / "lib" / "util.py").write_text("def f(): pass\n", encoding="utf-8")
    if secrets:
        commit_secrets(source)
    git(source, "add", ".")
    git(source, "commit", "-q", "-m", "base")
    return source, git(source, "rev-parse", "HEAD")


def commit_secrets(source):
    """Écrit les secrets (et un modèle .env.example, conservé) à committer."""
    for name, content in COMMITTED_SECRETS.items():
        (source / name).write_text(content, encoding="utf-8")
    (source / ".env.example").write_text("COMMITTED_TOKEN=\n", encoding="utf-8")


def add_local_files(source, ignored=".env"):
    """Un fichier untracked et un fichier ignoré, sans toucher à l'état suivi."""
    (source / "notes.txt").write_text("brouillon local\n", encoding="utf-8")
    (source / ignored).write_text(SECRET_CONTENT + "\n", encoding="utf-8")
    with (source / ".git" / "info" / "exclude").open("a", encoding="utf-8") as stream:
        stream.write(f"{ignored}\n")


def tree(path):
    """Contenu exact d'un arbre de travail, hors métadonnées Git."""
    root = Path(path)
    return {
        item.relative_to(root).as_posix(): item.read_bytes()
        for item in root.rglob("*")
        if item.is_file() and ".git" not in item.relative_to(root).parts
    }


def commit_tree(source, commit):
    return {
        path: subprocess.run(
            ["git", "-C", str(source), "show", f"{commit}:{path}"],
            check=True, capture_output=True,
        ).stdout
        for path in git(source, "ls-tree", "-r", "--name-only", commit).splitlines()
    }


def authorized_tree(source, commit):
    """La vue assainie de base_commit : le commit, moins les noms de secrets."""
    return {
        path: content for path, content in commit_tree(source, commit).items()
        if not any(is_secret_name(part) for part in Path(path).parts)
    }


def assert_no_secret_in(case, text):
    for content in (SECRET_CONTENT, *COMMITTED_SECRETS.values()):
        case.assertNotIn(content.strip(), text)


class SourceStateTests(unittest.TestCase):
    """Ce qui bloque (état suivi) et ce qui est toléré (untracked, ignoré)."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.source, self.base = init_repo(self.temporary.name)

    def tearDown(self):
        self.temporary.cleanup()

    def assert_dirty(self, fragment=None):
        with self.assertRaises(DirtySourceRepositoryError) as raised:
            validate_source_repo(self.source, self.base)
        if fragment:
            self.assertIn(fragment, str(raised.exception))

    def test_untracked_only_is_accepted(self):
        (self.source / "notes.txt").write_text("local\n", encoding="utf-8")
        self.assertEqual(validate_source_repo(self.source, self.base).base_commit, self.base)

    def test_gitignored_env_is_accepted(self):
        add_local_files(self.source)
        self.assertEqual(validate_source_repo(self.source, self.base).base_commit, self.base)

    def test_tracked_modification_is_refused(self):
        (self.source / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
        self.assert_dirty("tracked")

    def test_staged_changes_are_refused(self):
        def staged_add():
            (self.source / "new.py").write_text("x\n", encoding="utf-8")
            git(self.source, "add", "new.py")

        def staged_modify():
            (self.source / "app.py").write_text("VALUE = 3\n", encoding="utf-8")
            git(self.source, "add", "app.py")

        for name, change in (
            ("add", staged_add),
            ("modify", staged_modify),
            ("delete", lambda: git(self.source, "rm", "-q", "app.py")),
            ("rename", lambda: git(self.source, "mv", "app.py", "main.py")),
        ):
            with self.subTest(change=name):
                change()
                self.assert_dirty("tracked")
                git(self.source, "reset", "-q", "--hard", self.base)
                git(self.source, "clean", "-qfd")

    def _diverge(self):
        """Une branche `other` qui modifie app.py autrement que `main`."""
        main = git(self.source, "rev-parse", "--abbrev-ref", "HEAD")
        git(self.source, "checkout", "-q", "-b", "other")
        (self.source / "app.py").write_text("VALUE = 'other'\n", encoding="utf-8")
        git(self.source, "commit", "-qam", "other")
        other = git(self.source, "rev-parse", "HEAD")
        git(self.source, "checkout", "-q", main)
        (self.source / "app.py").write_text("VALUE = 'main'\n", encoding="utf-8")
        git(self.source, "commit", "-qam", "main")
        self.base = git(self.source, "rev-parse", "HEAD")
        return other

    def test_conflict_is_refused(self):
        other = self._diverge()
        git(self.source, "merge", other, check=False)
        self.assertIn("UU", git(self.source, "status", "--porcelain"))
        self.assert_dirty()

    def test_operations_in_progress_are_refused_even_with_a_clean_tree(self):
        for operation, command in (
            ("merge", ("merge",)),
            ("cherry-pick", ("cherry-pick",)),
            ("revert", ("revert", "--no-edit")),
            ("rebase", ("rebase",)),
        ):
            with self.subTest(operation=operation), tempfile.TemporaryDirectory() as root:
                self.source, self.base = init_repo(root)
                other = self._diverge()
                git(self.source, *command, other, check=False)
                # Conflit résolu en gardant HEAD : l'arbre suivi redevient
                # propre, mais l'opération reste en cours.
                git(self.source, "checkout", "--ours", "--", "app.py")
                git(self.source, "add", "app.py")
                self.assertEqual(git(self.source, "status", "--porcelain", "-uno"), "")
                self.base = git(self.source, "rev-parse", "HEAD")
                self.assert_dirty(f"{operation} in progress")

    def test_modified_submodule_is_refused(self):
        with tempfile.TemporaryDirectory() as root:
            library, _ = init_repo(Path(root))
            git(self.source, "-c", "protocol.file.allow=always", "submodule", "add",
                "-q", str(library), "vendor/lib")
            git(self.source, "commit", "-qm", "submodule")
            self.base = git(self.source, "rev-parse", "HEAD")
            (self.source / "vendor" / "lib" / "app.py").write_text("x\n", encoding="utf-8")
            self.assert_dirty("tracked")


class ModelVisibleSourceTests(unittest.TestCase):
    """Snapshots, copies figées, empreintes et inventaires viennent du commit."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.source, self.base = init_repo(self.root)
        add_local_files(self.source)

    def tearDown(self):
        self.temporary.cleanup()

    def test_readonly_snapshot_is_exactly_the_commit(self):
        snapshot = create_readonly_snapshot(
            self.source, self.root / "potato", execution_id="view",
        )
        self.assertEqual(tree(snapshot), commit_tree(self.source, self.base))
        self.assertFalse(HIDDEN & set(tree(snapshot)))

    def test_frozen_sources_are_exactly_the_commit(self):
        record = freeze_sources(
            self.source, self.root / "runtime", freeze_id="f1", source_commit=self.base,
        )
        self.assertEqual(tree(record["path"]), commit_tree(self.source, self.base))
        self.assertEqual(record["base_commit"], self.base)

    def test_untracked_and_ignored_do_not_change_the_fingerprint(self):
        hidden = freeze_sources(
            self.source, self.root / "runtime", freeze_id="with", source_commit=self.base,
        )
        (self.source / "notes.txt").unlink()
        (self.source / ".env").unlink()
        clean = freeze_sources(
            self.source, self.root / "runtime", freeze_id="without",
            source_commit=self.base,
        )
        self.assertEqual(hidden["fingerprint"], clean["fingerprint"])

    def test_inventory_of_a_live_checkout_names_only_commit_files(self):
        inventory = authorized_source_inventory(
            self.source, base_commit=self.base, source_commit=self.base,
        )
        paths = {item["path"] for item in inventory["files"]}
        self.assertEqual(paths, set(commit_tree(self.source, self.base)))
        self.assertEqual(inventory["origin"], str(self.source.resolve()))

    def test_committed_secrets_are_absent_from_snapshot_and_inventory(self):
        with tempfile.TemporaryDirectory() as directory:
            source, base = init_repo(directory, secrets=True)
            self.assertTrue(set(COMMITTED_SECRETS) <= set(commit_tree(source, base)))
            snapshot = tree(create_readonly_snapshot(
                source, Path(directory) / "potato", execution_id="sanitized",
            ))
            inventory = authorized_source_inventory(
                source, base_commit=base, source_commit=base,
            )
            frozen = tree(freeze_sources(
                source, Path(directory) / "runtime", freeze_id="same",
                source_commit=base,
            )["path"])
            expected = authorized_tree(source, base)
        self.assertEqual(snapshot, expected)
        self.assertIn(".env.example", snapshot)
        self.assertFalse(set(COMMITTED_SECRETS) & set(snapshot))
        self.assertEqual({item["path"] for item in inventory["files"]}, set(expected))
        # Une seule vue assainie : snapshot readonly et sources figées identiques.
        self.assertEqual(frozen, snapshot)

    def test_uncommitted_verification_file_never_gains_authority(self):
        (self.source / ".potato").mkdir()
        (self.source / ".potato" / "verification.json").write_text(
            '{"version": 1, "recipes": []}', encoding="utf-8",
        )
        validate_source_repo(self.source, self.base)
        with self.assertRaises(SystemExit) as refused:
            potato.load_project_verification(self.source, self.base)
        self.assertIn("approved version", str(refused.exception))
        snapshot = create_readonly_snapshot(
            self.source, self.root / "potato", execution_id="approval",
        )
        self.assertNotIn(".potato/verification.json", tree(snapshot))


class SeeingBackend(multi_agent_tests.MultiAgentBackend):
    """Note, pour chaque appel de modèle, l'arbre réellement fourni."""

    def __init__(self):
        super().__init__()
        self.views = []

    def start(self, invocation, context):
        self.views.append(tree(context.workspace))
        return super().start(invocation, context)


def run_with_committed_secrets(method, request, *, topology="solo", fanout=2):
    """Comme le helper multi-agents, mais base_commit contient des secrets."""
    helper = multi_agent_tests.MultiAgentIntelligenceTests()
    temporary = tempfile.TemporaryDirectory()
    root = Path(temporary.name)
    source, _ = multi_agent_tests.source_repo(root)
    commit_secrets(source)
    git(source, "add", ".")
    git(source, "commit", "-q", "-m", "secrets")
    base = git(source, "rev-parse", "HEAD")
    runtime = root / "runtime"
    runtime.mkdir()
    backend = SeeingBackend()
    compiled = helper._compiled(method, request, source, base,
                                topology=topology, fanout=fanout)
    store = SQLiteStore(runtime / "runtime.db")
    coordinator = ProgramCoordinator(
        store, profiles=multi_agent_tests.profiles(), runtime_root=runtime,
        runner_backend=AdmittedRunner(runtime, backend=backend), catalog=Catalog(ROOT),
    )
    return temporary, source, base, store, coordinator, compiled, backend


class ProgramSourceTests(unittest.TestCase):
    """Chemin réel du ProgramCoordinator : aucun rôle ne voit le checkout vivant."""

    def assert_only_commit_reaches_models(self, source, base, backend):
        expected = authorized_tree(source, base)
        self.assertTrue(backend.calls)
        for call, view in zip(backend.calls, backend.views):
            with self.subTest(role=call["role"]):
                self.assertEqual(view, expected)
                context = call["request"].get("authorized_source_context") or {}
                paths = {item["path"] for item in context.get("files", ())}
                self.assertFalse(HIDDEN & paths)
                self.assertFalse(set(COMMITTED_SECRETS) & paths)
                assert_no_secret_in(self, call["prompt"])

    def test_arena_roles_never_see_committed_secrets(self):
        temporary, source, base, store, coordinator, compiled, backend = (
            run_with_committed_secrets(
                "arena", "arena with three alternatives", topology="arena", fanout=3,
            )
        )
        # `.env` est commité ici : le fichier ignoré est `.env.local`.
        add_local_files(source, ignored=".env.local")
        with temporary, store:
            status = coordinator.start(compiled.program_spec)
            self.assertEqual(status.run.state.value, "finished")
            self.assertTrue(set(COMMITTED_SECRETS) <= set(commit_tree(source, base)))
            roles = {call["role"] for call in backend.calls}
            self.assertTrue({"arena_candidate", "arena_judge", "arena_synthesizer"} <= roles)
            self.assert_only_commit_reaches_models(source, base, backend)

    def test_single_readonly_task_never_sees_committed_secrets(self):
        temporary, source, base, store, coordinator, compiled, backend = (
            run_with_committed_secrets("how", "how does this system work")
        )
        spec = dict(compiled.program_spec)
        spec["tasks"] = [task for task in spec["tasks"] if task["id"] == "explore-architecture"]
        spec.pop("multi_agent_topology", None)
        with temporary, store:
            status = coordinator.start(spec)
            self.assertIn("frozen_sources", status.run.spec)
            self.assert_only_commit_reaches_models(source, base, backend)

    def test_arena_with_untracked_and_ignored_files_starts_and_hides_them(self):
        backend = SeeingBackend()
        temporary, source, _, store, coordinator, compiled, backend = (
            multi_agent_tests.MultiAgentIntelligenceTests()._run(
                "arena", "arena with three alternatives", topology="arena",
                fanout=3, backend=backend,
            )
        )
        add_local_files(source)
        base = git(source, "rev-parse", "HEAD")
        with temporary, store:
            status = coordinator.start(compiled.program_spec)
            events = {
                event.event_type: event.payload
                for event in store.list_events(status.run.id)
            }
            self.assertEqual(status.run.state.value, "finished")
            roles = {call["role"] for call in backend.calls}
            self.assertTrue({"arena_candidate", "arena_judge", "arena_synthesizer"} <= roles)
            self.assert_only_commit_reaches_models(source, base, backend)
        # Décomptes seulement : ni nom, ni contenu.
        self.assertEqual(events["sources.local_files_hidden"], {"untracked": 1, "ignored": 1})

    def test_single_readonly_task_reads_the_commit_not_the_checkout(self):
        backend = SeeingBackend()
        temporary, source, _, store, coordinator, compiled, backend = (
            multi_agent_tests.MultiAgentIntelligenceTests()._run(
                "how", "how does this system work", backend=backend,
            )
        )
        spec = dict(compiled.program_spec)
        spec["tasks"] = [task for task in spec["tasks"] if task["id"] == "explore-architecture"]
        spec.pop("multi_agent_topology", None)
        add_local_files(source)
        with temporary, store:
            status = coordinator.start(spec)
            self.assertIn("frozen_sources", status.run.spec)
            self.assert_only_commit_reaches_models(
                source, git(source, "rev-parse", "HEAD"), backend,
            )

    def test_tracked_modification_is_refused_before_any_model_call(self):
        backend = SeeingBackend()
        temporary, source, _, store, coordinator, compiled, backend = (
            multi_agent_tests.MultiAgentIntelligenceTests()._run(
                "arena", "arena with three alternatives", topology="arena",
                fanout=3, backend=backend,
            )
        )
        (source / "app.py").write_text("VALUE = 'dirty'\n", encoding="utf-8")
        with temporary, store:
            with self.assertRaises(DirtySourceRepositoryError):
                coordinator.start(compiled.program_spec)
        self.assertEqual(backend.calls, [])


class WriterArenaSourceTests(unittest.TestCase):
    """Candidats, juge et writer partent exactement du même base_commit."""

    def test_candidates_judge_and_writer_see_the_same_commit(self):
        class Recording(methodology_tests.ArenaBackend):
            def __init__(self):
                super().__init__()
                self.views = []

            def start(self, invocation, context):
                self.views.append(tree(context.workspace))
                return super().start(invocation, context)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, base = init_repo(root, secrets=True)
            add_local_files(source, ignored=".env.local")
            runtime = root / "runtime"
            runtime.mkdir()
            profiles = {
                name: {**methodology_tests.profile(), "id": name, "model": f"model-{name}", "family": family}
                for name, family in (
                    ("candidate-a", "family-a"), ("candidate-b", "family-b"),
                    ("independent-judge", "family-c"),
                )
            }
            plan = TaskPlan(
                task_type="feature", complexity="high", risk="high", topology="arena",
                needs_write=True, playbooks=("feature", "arena"),
                team=TeamPlan(("candidate-a", "candidate-b"), "candidate-a", None,
                              "independent-judge"),
                capabilities=("execute_commands", "judge", "read_workspace",
                              "structured_output", "write_code",
                              "write_isolated_workspace"),
                reason="source authority writer arena",
            )
            compiled = compile_methodology(
                "feature", catalog=Catalog(ROOT),
                methodology_catalog=MethodologyCatalog(ROOT),
                methodology_ids=("feature", "arena"),
                request="Implement feature through arena",
                repository_path=str(source), base_commit=base,
                recipes=[{"id": "diff-check", "command": ["git", "diff", "--check"],
                          "expect": "success"}],
                routing_plan={**plan.as_dict(), "multi_agent_fanout": 2},
                selection_source="natural",
            )
            backend = Recording()
            with SQLiteStore(runtime / "runtime.db") as store:
                ProgramCoordinator(
                    store, profiles=profiles, runtime_root=runtime,
                    runner_backend=AdmittedRunner(runtime, backend=backend),
                    catalog=Catalog(ROOT),
                ).start(compiled.program_spec)
            phases = [phase for phase, _, _ in backend.phases]
            authorized = authorized_tree(source, base)
        self.assertEqual(phases.count("candidate"), 2)
        self.assertIn("judge", phases)
        self.assertIn("writer", phases)
        # Le writer aussi reçoit la vue autorisée (dépôt synthétique).
        for (phase, _, prompt), view in zip(backend.phases, backend.views):
            with self.subTest(phase=phase):
                assert_no_secret_in(self, prompt)
                self.assertEqual(view, authorized)


class OperatorWarningTests(unittest.TestCase):
    def test_warning_gives_counts_never_names_or_content(self):
        with tempfile.TemporaryDirectory() as directory:
            source, _ = init_repo(directory)
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                potato._warn_local_files_outside_commit(source)
            self.assertEqual(buffer.getvalue(), "")
            add_local_files(source)
            with redirect_stdout(buffer):
                potato._warn_local_files_outside_commit(source)
        output = buffer.getvalue()
        self.assertIn("1 fichier(s) non suivi(s)", output)
        self.assertIn("1 entrée(s) ignorée(s)", output)
        for leaked in ("notes.txt", ".env", SECRET_CONTENT, "brouillon"):
            self.assertNotIn(leaked, output)


if __name__ == "__main__":
    unittest.main()
