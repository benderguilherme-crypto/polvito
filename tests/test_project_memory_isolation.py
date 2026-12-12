"""Mémoire, préférences et rappel isolés par projet physique (identité de S2).

Deux projets issus du même modèle Git partagent leur commit racine : ils ne
partagent plus rien d'autre. Un projet déplacé sur le même disque garde sa
mémoire ; un dossier recréé au même chemin n'hérite de rien ; une identité
incertaine n'ouvre jamais la mémoire d'un autre projet. Les anciennes entrées
(clé Git ou chemin) ne sont plus servies automatiquement, ni supprimées.
Aucun appel de modèle.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import contextlib
import hashlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import potato
import preferences as prefs
import project_history as history
import project_recall as recall
from control import ControlReader
from memory import (VERIFIED_FINDING, MemoryEntry, MemoryQuery, MemoryScope,
                    WorkspaceProbe)
from memory_store import MemoryStore
from session_store import SessionStore
from store import SQLiteStore
from verification_runtimes import project_identity


def git(directory, *args):
    return subprocess.run(
        ["git", "-C", str(directory), "-c", "user.name=Test",
         "-c", "user.email=test@example.test", *args],
        check=True, capture_output=True, text=True).stdout.strip()


class Base(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.runtime = self.root / "runtime"
        self.runtime.mkdir()
        self.template = self.root / "template"
        self.template.mkdir()
        git(self.template, "init", "-q")
        (self.template / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        git(self.template, "add", "app.py")
        git(self.template, "commit", "-q", "-m", "template")
        self.a = self.clone("a")
        self.b = self.clone("b")

    def clone(self, name):
        target = self.root / name
        git(self.root, "clone", "-q", str(self.template), str(target))
        return target

    def recreate(self, path):
        shutil.rmtree(path)
        git(self.root, "clone", "-q", str(self.template), str(path))

    def memories_digest(self):
        """Contenu exact des mémoires (le journal des consultations peut grandir)."""
        connection = sqlite3.connect(self.runtime / "memory.db")
        try:
            rows = connection.execute("SELECT * FROM memories ORDER BY memory_id").fetchall()
        finally:
            connection.close()
        return hashlib.sha256(repr(rows).encode("utf-8")).hexdigest()


class MemoryIsolationTests(Base):
    def remember(self, project, statement="the import window drops boundary records"):
        probe = WorkspaceProbe(project)
        entry = MemoryEntry(
            kind=VERIFIED_FINDING, statement=statement,
            scope=MemoryScope(probe.repo_id(), str(project)),
            evidence_refs=("app.py:1",), source_commit=probe.head() or "",
            tags={"paths": ["app.py"], "components": ["persistence"]})
        with MemoryStore(self.runtime / "memory.db") as store:
            return store.promote([entry])[0]

    def found(self, project):
        probe = WorkspaceProbe(project)
        scope = probe.repo_id()
        if scope is None:
            return None
        with MemoryStore(self.runtime / "memory.db") as store:
            lookup = store.search(MemoryQuery(scope=MemoryScope(scope, str(project)),
                                              paths=("app.py",)), probe=probe)
            return [hit.entry.statement for hit in lookup.considered]

    def test_identity_is_the_physical_identity_of_s2(self):
        self.assertEqual(WorkspaceProbe(self.a).repo_id(),
                         "project:" + project_identity(self.a))
        self.assertNotEqual(WorkspaceProbe(self.a).repo_id(), WorkspaceProbe(self.b).repo_id())

    def test_two_clones_of_one_template_never_share_memory(self):
        self.remember(self.a)
        self.assertEqual(len(self.found(self.a)), 1)
        self.assertEqual(self.found(self.b), [])

    def test_control_center_lists_only_the_open_project(self):
        self.remember(self.a, "memory of project a")
        self.remember(self.b, "memory of project b")
        rows = ControlReader(self.runtime, self.b).memory_entries()["rows"]
        self.assertEqual([row["statement"] for row in rows], ["memory of project b"])
        searched = ControlReader(self.runtime, self.b).memory_entries("memory")["rows"]
        self.assertEqual([row["statement"] for row in searched], ["memory of project b"])

    def test_moved_project_keeps_its_memory(self):
        self.remember(self.a)
        moved = self.root / "moved-a"
        os.rename(self.a, moved)
        self.assertEqual(len(self.found(moved)), 1)

    def test_recreated_project_inherits_nothing(self):
        self.remember(self.a)
        self.recreate(self.a)
        self.assertEqual(self.found(self.a), [])

    def test_uncertain_identity_gives_no_project_memory(self):
        self.remember(self.a)
        with mock.patch("project_history.project_identity", return_value=None):
            self.assertIsNone(WorkspaceProbe(self.a).repo_id())
            with self.assertRaises(SystemExit) as refused:
                potato.run_memory_command(["search", "window", "--workspace", str(self.a),
                                           "--runtime-root", str(self.runtime)])
            self.assertIn("identité", str(refused.exception).lower())
            self.assertEqual(ControlReader(self.runtime, self.a).memory_entries()["rows"], [])
            with MemoryStore(self.runtime / "memory.db") as store:
                probe, scope, lookup = potato._memory_lookup(
                    store, self.a, "window",
                    mock.Mock(task_type="investigation", selected_methodology="why"))
            self.assertIsNone(scope)
            self.assertIsNone(lookup)
        self.assertIsNone(WorkspaceProbe(Path.home()).repo_id())

    def test_legacy_entries_are_never_served_but_stay_readable_by_id(self):
        root_commit = git(self.a, "rev-list", "--max-parents=0", "HEAD")
        legacy = []
        for key in (f"git:{root_commit}", f"path:{self.a.resolve()}"):
            entry = MemoryEntry(
                kind=VERIFIED_FINDING, statement=f"legacy {key[:4]}",
                scope=MemoryScope(key, str(self.a)), evidence_refs=("app.py:1",),
                tags={"paths": ["app.py"]})
            with MemoryStore(self.runtime / "memory.db") as store:
                legacy += store.promote([entry])
        before = self.memories_digest()
        self.assertEqual(self.found(self.a), [])
        self.assertEqual(ControlReader(self.runtime, self.a).memory_entries()["rows"], [])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            potato.run_memory_command(["search", "legacy", "--workspace", str(self.a),
                                       "--runtime-root", str(self.runtime), "--json"])
        view = json.loads(output.getvalue())
        self.assertEqual(view["considered"], [])
        self.assertEqual(view["legacy_ignored"], 2)
        for item in legacy:
            with contextlib.redirect_stdout(io.StringIO()):
                shown = potato.run_memory_command(
                    ["show", item.memory_id, "--workspace", str(self.a),
                     "--runtime-root", str(self.runtime), "--json"])
            self.assertEqual(shown["memory_id"], item.memory_id)
        self.assertEqual(self.memories_digest(), before)


class PreferenceIsolationTests(Base):
    def test_two_clones_and_a_recreated_project_share_no_preference(self):
        prefs.for_project(self.runtime, self.a).add("réponds en français", provenance="t")
        self.assertEqual(prefs.for_project(self.runtime, self.b).active(), [])
        self.recreate(self.a)
        self.assertEqual(prefs.for_project(self.runtime, self.a).active(), [])

    def test_moved_project_keeps_its_preferences(self):
        prefs.for_project(self.runtime, self.a).add("réponds en français", provenance="t")
        moved = self.root / "moved-a"
        os.rename(self.a, moved)
        self.assertEqual([item.text for item in prefs.for_project(self.runtime, moved).active()],
                         ["réponds en français"])

    def test_global_preferences_stay_shared_by_explicit_choice(self):
        prefs.for_project(self.runtime, self.a).add("réponses courtes", scope=prefs.GLOBAL,
                                                    provenance="t")
        self.assertEqual([item.text for item in prefs.for_project(self.runtime, self.b).active()],
                         ["réponses courtes"])

    def test_uncertain_identity_refuses_project_preferences_keeps_global(self):
        prefs.for_project(self.runtime, self.a).add("réponses courtes", scope=prefs.GLOBAL,
                                                    provenance="t")
        uncertain = prefs.for_project(self.runtime, Path.home())
        with self.assertRaises(prefs.PreferenceRefused):
            uncertain.add("réponds en français", provenance="t")
        self.assertEqual([item.text for item in uncertain.active()], ["réponses courtes"])

    def test_legacy_project_preferences_are_ignored(self):
        root_commit = git(self.a, "rev-list", "--max-parents=0", "HEAD")
        legacy = prefs.Preferences(self.runtime, self.a, root_commit)
        legacy.project_scope = MemoryScope(
            f"preferences:{root_commit}:{self.a.resolve()}", str(self.a.resolve()))
        legacy.add("ancienne préférence", provenance="t")
        self.assertEqual(prefs.for_project(self.runtime, self.a).active(), [])


class RecallIsolationTests(Base):
    def setUp(self):
        super().setUp()
        self.database = self.runtime / "runtime.db"
        self.store = SQLiteStore(self.database)
        self.addCleanup(self.store.close)

    def run_for(self, project, request, *, identity="current"):
        spec = {"request": request, "repository_path": str(Path(project).resolve()),
                "base_commit": git(project, "rev-parse", "HEAD")}
        if identity == "current":
            spec["project_identity"] = project_identity(project)
        elif identity is not None:
            spec["project_identity"] = identity
        return self.store.create_run(spec, {}).id

    def titles(self, project):
        works, notices = recall.collect(self.runtime, project)
        return sorted(work.title for work in works), notices

    def test_recreated_project_never_sees_the_old_runs_or_explanations(self):
        self.run_for(self.a, "old project work")
        recall.record_explanation(self.database, session_id=None, pin=history.pin(self.a),
                                  kind="why", question="old explanation", sources={})
        self.assertEqual(self.titles(self.a)[0], ["old explanation", "old project work"])
        self.recreate(self.a)
        self.assertEqual(self.titles(self.a)[0], [])
        self.run_for(self.a, "new project work")
        self.assertEqual(self.titles(self.a)[0], ["new project work"])

    def test_history_without_a_verifiable_identity_is_excluded(self):
        self.run_for(self.a, "legacy run", identity=None)
        self.run_for(self.a, "forged run", identity="fs:1:ino:2:birth:3")
        session = SessionStore(self.database)
        opened = session.create(self.a)
        session.record_launch(opened.id, parent_run_id=None, user_message="unbound launch",
                              request="unbound launch", methodology="why")
        self.assertEqual(self.titles(self.a)[0], [])

    def test_session_launches_follow_their_run_identity(self):
        session = SessionStore(self.database)
        opened = session.create(self.a)
        launch = session.record_launch(opened.id, parent_run_id=None,
                                       user_message="verified launch",
                                       request="verified launch", methodology="why")
        session.bind_run(launch, self.run_for(self.a, "verified launch"))
        self.assertEqual(self.titles(self.a)[0], ["verified launch"])
        self.recreate(self.a)
        self.assertEqual(self.titles(self.a)[0], [])

    def test_missions_are_recalled_only_when_their_runs_carry_the_identity(self):
        session = SessionStore(self.database)
        opened = session.create(self.a)
        for name, identity in (("verified", "current"), ("unverified", None)):
            mission_id = f"mission-{name}"
            self.store.create_mission(mission_id, name, {"workspace": str(self.a)},
                                      "sha256:x", ["explore"])
            self.store.bind_mission_stage_run(
                mission_id, "explore", self.run_for(self.a, f"{name} stage", identity=identity))
            launch = session.record_launch(opened.id, parent_run_id=None,
                                           user_message=f"{name} mission",
                                           request=name, methodology="why")
            session.bind_run(launch, mission_id)
        titles = self.titles(self.a)[0]
        self.assertIn("verified mission", titles)
        self.assertNotIn("unverified mission", titles)

    def test_moved_project_keeps_its_history(self):
        self.run_for(self.a, "work before the move")
        moved = self.root / "moved-a"
        os.rename(self.a, moved)
        self.assertEqual(self.titles(moved)[0], ["work before the move"])

    def test_uncertain_identity_recalls_nothing(self):
        self.run_for(self.a, "work of a")
        with mock.patch("project_history.project_identity", return_value=None):
            works, notices = recall.collect(self.runtime, self.a)
        self.assertEqual(works, [])
        self.assertTrue(any("identité" in notice.lower() for notice in notices))


class FrozenSpecIdentityTests(unittest.TestCase):
    def test_program_freezes_the_source_identity_and_overrides_a_supplied_one(self):
        from tests.test_source_authority import run_with_committed_secrets

        temporary, source, _, store, coordinator, compiled, _ = run_with_committed_secrets(
            "how", "how does this system work")
        spec = dict(compiled.program_spec)
        spec["tasks"] = [task for task in spec["tasks"] if task["id"] == "explore-architecture"]
        spec.pop("multi_agent_topology", None)
        spec["project_identity"] = "fs:1:ino:2:birth:3"
        with temporary, store:
            status = coordinator.start(spec)
            self.assertEqual(status.run.spec["project_identity"], project_identity(source))


if __name__ == "__main__":
    unittest.main()
