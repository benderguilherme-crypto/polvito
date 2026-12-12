"""Écriture parallèle : rédacteurs simultanés, périmètres, assemblage, vérification, livraison.

Vrais dépôts et runtimes temporaires ; seuls les modèles sont scriptés. Les
assertions portent sur les fichiers, les tâches, les événements et le governor.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import sqlite3
import subprocess
import sys
import threading
import unittest
from unittest import mock

import potato

import parallel_write as pw
from models import RunState, TaskState
from parallel_write_view import consumption, overlap_seconds, run_lines, writer_intervals

try:
    from tests.parallel_write_fixtures import (ALPHA, BETA, PROPOSAL, Agents, Fixture, git,
                                               profile)
except ImportError:
    from parallel_write_fixtures import ALPHA, BETA, PROPOSAL, Agents, Fixture, git, profile


def reservations(runtime, plan_id):
    connection = sqlite3.connect(runtime / "governor.db")
    try:
        return connection.execute(
            "SELECT class, profile_id, state FROM reservations WHERE root_run_id=?",
            (plan_id,)).fetchall()
    finally:
        connection.close()


def reservations_all(runtime):
    connection = sqlite3.connect(runtime / "governor.db")
    try:
        return connection.execute("SELECT id FROM reservations").fetchall()
    finally:
        connection.close()


class ParallelWriteRunTests(Fixture, unittest.TestCase):
    def test_two_writers_write_at_the_same_time_then_the_assembled_result_is_applied(self):
        agents = Agents({"alpha": ALPHA, "beta": BETA}, barrier=threading.Barrier(2))
        before = self.repo_state()
        plan = self.prepare(agents)
        self.assertEqual(plan.state, pw.PREPARED, plan.reasons)
        # Préparation : un seul appel, facturé sur le budget du futur run ; dépôt intact.
        self.assertEqual(len(agents.phase("planner")), 1)
        self.assertEqual(self.repo_state(), before)
        self.assertEqual([unit["writer"] for unit in plan.units], ["writer-a", "writer-a"])
        self.assertEqual(plan.planner["profile"], "writer-a")
        self.assertEqual(consumption(self.runtime, plan.plan_id)["preparation"], 1)

        store, run = self.execute(plan, agents)

        self.assertEqual(run.state, RunState.FINISHED)
        # Les deux rédacteurs ont franchi la barrière : ils écrivaient en même temps.
        writers = agents.phase("writer")
        self.assertEqual(sorted(call["unit"] for call in writers), ["alpha", "beta"])
        self.assertNotEqual(writers[0]["workspace"], writers[1]["workspace"])
        tasks = {task.step: task for task in store.list_tasks(run.id)}
        ids = {tasks["write-alpha"].id: "alpha", tasks["write-beta"].id: "beta"}
        self.assertGreater(overlap_seconds(writer_intervals(store, run.id, ids)), 0)
        # Assemblé dans un clone distinct, vérifié, puis seulement appliqué.
        self.assertEqual(tasks["integrate"].state, TaskState.COMPLETED)
        self.assertEqual(tasks["verify"].state, TaskState.COMPLETED)
        events = [event.event_type for event in store.list_events(run.id)]
        self.assertIn("integration.assembled", events)
        for path, content in {**ALPHA, **BETA}.items():
            self.assertEqual((self.repo / path).read_text(), content)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)
        # Une contribution = base, auteur, périmètre, preuve conservés.
        contributions = [artifact for artifact in store.list_artifacts(run.id)
                         if artifact.metadata.get("role") == "candidate"]
        self.assertEqual(len(contributions), 2)
        for artifact in contributions:
            self.assertEqual(artifact.metadata["base_commit"], self.base)
            self.assertEqual(artifact.metadata["profile_id"], "writer-a")
            self.assertTrue(artifact.metadata["sha256"])
        # Budget : 1 préparation + 2 rédacteurs + commandes, sous le plafond annoncé.
        spent = consumption(self.runtime, plan.plan_id)
        self.assertEqual((spent["preparation"], spent["models"]), (1, 2))
        self.assertLessEqual(spent["preparation"] + spent["models"] + spent["commands"],
                             plan.budget)
        lines = "\n".join(run_lines(store, run, self.runtime))
        self.assertIn("écritures simultanées : oui", lines)
        self.assertIn("livraison : applied", lines)


    def test_status_and_report_commands_show_writers_contributions_and_integration(self):
        import contextlib
        import io

        agents = Agents({"alpha": ALPHA, "beta": BETA})
        plan = self.prepare(agents)
        self.execute(plan, agents)
        for command in ("status", "report"):
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                potato.run_runtime_command(command, [plan.plan_id, "--runtime-root",
                                                     str(self.runtime)])
            text = buffer.getvalue()
            self.assertIn("ÉCRITURE PARALLÈLE", text, command)
            self.assertIn("alpha → writer-a : completed", text, command)
            self.assertIn("contribution ", text, command)
            self.assertIn("intégration : completed", text, command)
            self.assertIn("invocations : ", text, command)
        self.assertEqual(len(agents.calls), 3)  # aucun appel de modèle pour lire

    def test_cli_refuses_an_insufficient_budget_before_any_call(self):
        import contextlib
        import io

        from parallel_write_command import run_swarm_write_command

        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer), self.assertRaises(SystemExit) as caught:
            run_swarm_write_command(["prepare", "Add alpha and beta", "--workspace",
                                     str(self.repo), "--budget", "3", "--models",
                                     "writer-a,reader-r", "--runtime-root", str(self.runtime)])
        self.assertEqual(caught.exception.code, 3)
        self.assertIn("insufficient_budget", buffer.getvalue())
        self.assertFalse((self.runtime / "parallel-write").exists())

    # --- refus avant toute dépense ------------------------------------------------

    def assert_nothing_spent(self, agents):
        self.assertEqual(agents.calls, [])
        self.assertFalse((self.runtime / "governor.db").exists()
                         and any(True for _ in reservations_all(self.runtime)))

    def test_only_qualified_writers_can_write_and_none_means_refusal(self):
        agents = Agents({"alpha": ALPHA, "beta": BETA})
        with self.assertRaises(pw.ParallelWriteRefused) as caught:
            self.prepare(agents, models="reader-r,reader-s")
        self.assertEqual(caught.exception.code, "no_qualified_writer")
        self.assertEqual(agents.calls, [])
        self.assertEqual(pw.writer_profiles(["reader-r", "writer-a"], self.profiles),
                         ["writer-a"])

    def test_profile_limits_that_would_serialize_writers_refuse_before_any_call(self):
        self.profiles["writer-a"] = profile("writer-a", concurrency=2)  # 1 place d'écriture
        with mock.patch.object(potato, "_PROFILE_OVERRIDE", dict(self.profiles)):
            agents = Agents({"alpha": ALPHA, "beta": BETA})
            with self.assertRaises(pw.ParallelWriteRefused) as caught:
                self.prepare(agents)
        self.assertEqual(caught.exception.code, "not_simultaneous")
        self.assertIn("séquentielle", caught.exception.detail)
        self.assertEqual(agents.calls, [])

    def test_run_concurrency_below_two_refuses_before_any_call(self):
        self.budget_file(24, concurrency=1)
        agents = Agents({"alpha": ALPHA, "beta": BETA})
        with self.assertRaises(pw.ParallelWriteRefused) as caught:
            self.prepare(agents)
        self.assertEqual(caught.exception.code, "not_simultaneous")
        self.assertEqual(agents.calls, [])

    def test_budget_below_the_minimum_refuses_before_any_call(self):
        agents = Agents({"alpha": ALPHA, "beta": BETA})
        with self.assertRaises(pw.ParallelWriteRefused) as caught:
            self.prepare(agents, budget=4)  # 1 + 2 + 2 commandes = 5
        self.assertEqual(caught.exception.code, "insufficient_budget")
        self.assertEqual(agents.calls, [])

    def test_undecomposable_work_is_explained_and_nothing_is_launched(self):
        agents = Agents({}, proposal={"parallel": False, "units": [],
                                      "reason": "un seul fichier à modifier"})
        plan = self.prepare(agents)
        self.assertEqual(plan.state, pw.NOT_PARALLEL)
        self.assertIn("un seul fichier", plan.reasons[0])
        self.assertEqual(consumption(self.runtime, plan.plan_id)["preparation"], 1)
        with self.assertRaises(pw.ParallelWriteRefused):
            self.execute(plan, agents)
        self.assertFalse((self.runtime / "runtime.db").exists())

    # --- périmètres, chevauchements, conflits ---------------------------------------

    def test_validation_refuses_overlaps_globs_protected_and_out_of_scope_paths(self):
        def units(*paths):
            return {"units": [{"id": f"u{index}", "objective": "o", "paths": list(group)}
                              for index, group in enumerate(paths)]}

        cases = {
            "chevauchement": units(["a.py"], ["A.py"]),
            "motif": units(["a/*.py"], ["b.py"]),
            "protégé": units([".potato/verification.json"], ["b.py"]),
            "relatif exact": units(["../x.py"], ["b.py"]),
        }
        for label, proposal in cases.items():
            state, _, reasons = pw.validate_proposal(
                proposal, change_scope=["*.py", ".potato/**"],
                protected_paths=[".potato/**"])
            self.assertEqual(state, pw.INVALID, label)
            self.assertTrue(any(label in reason for reason in reasons), (label, reasons))
        for label, proposal in {"hors du périmètre": units(["lib/a.py"], ["src/b.py"])}.items():
            state, _, reasons = pw.validate_proposal(proposal, change_scope=["src/**"])
            self.assertEqual(state, pw.INVALID, label)
            self.assertTrue(any(label in reason for reason in reasons), (label, reasons))
        state, _, _ = pw.validate_proposal(units(["a.py"]), change_scope=["**"])
        self.assertEqual(state, pw.NOT_PARALLEL)
        # Un fichier répété dans la même unité n'est pas un chevauchement entre rédacteurs.
        state, accepted, _ = pw.validate_proposal(units(["a.py", "a.py"], ["b.py"]),
                                                  change_scope=["**"])
        self.assertEqual((state, accepted[0].paths), ("parallel", ("a.py",)))

    def test_write_outside_the_assigned_scope_blocks_integration_and_touches_nothing(self):
        before = self.repo_state()
        agents = Agents({"alpha": {**ALPHA, "beta.py": "intrus\n"}, "beta": BETA})
        plan = self.prepare(agents)
        store, run = self.execute(plan, agents)
        self.assertEqual(run.state, RunState.BLOCKED)
        events = [event.event_type for event in store.list_events(run.id)]
        self.assertIn("writer.change_scope_rejected", events)
        self.assertNotIn("integration.assembled", events)
        tasks = {task.step: task for task in store.list_tasks(run.id)}
        self.assertNotEqual(tasks["integrate"].state, TaskState.COMPLETED)
        self.assertEqual(self.repo_state(), before)
        self.assertIn("writer.change_scope_rejected",
                      "\n".join(run_lines(store, run, self.runtime)))

    def test_contribution_checks_name_overlap_missing_and_unexpected_contributions(self):
        from types import SimpleNamespace

        tasks = {"t1": SimpleNamespace(step="write-a"), "t2": SimpleNamespace(step="write-b"),
                 "t3": SimpleNamespace(step="write-c")}
        store = SimpleNamespace(get_task=lambda task_id: tasks[task_id])

        def artifact(task_id, *paths):
            return SimpleNamespace(task_id=task_id, metadata={"manifest": {
                "created": list(paths), "modified": [], "deleted": []}})

        scopes = {"write-a": ["a.py", "x.py"], "write-b": ["b.py", "X.py"]}
        self.assertEqual(pw.contribution_problem(
            store, "r", [artifact("t1", "x.py"), artifact("t2", "X.py")], scopes)[0],
            "integration.overlap")
        self.assertEqual(pw.contribution_problem(
            store, "r", [artifact("t1", "a.py")], scopes)[0],
            "integration.missing_contribution")
        self.assertEqual(pw.contribution_problem(
            store, "r", [artifact("t1", "a.py"), artifact("t3", "c.py")], scopes)[0],
            "integration.unexpected_contribution")
        self.assertEqual(pw.contribution_problem(
            store, "r", [artifact("t1", "b.py"), artifact("t2", "b.py")], scopes)[0],
            "integration.scope_violation")
        self.assertIsNone(pw.contribution_problem(
            store, "r", [artifact("t1", "a.py"), artifact("t2", "b.py")], scopes))

    def test_valid_separately_but_incompatible_together_is_never_applied(self):
        shared = {"shared.py": "def base():\n    return 2\n",
                  "test_shared.py": "import unittest\nfrom shared import base\n\n"
                  "class T(unittest.TestCase):\n    def test(self):\n"
                  "        self.assertEqual(base(), 2)\n"}
        beta = {"beta.py": "from shared import base\n\ndef beta():\n    return base() + 1\n",
                "test_beta.py": "import unittest\nfrom beta import beta\n\n"
                "class T(unittest.TestCase):\n    def test(self):\n"
                "        self.assertEqual(beta(), 2)\n"}
        proposal = {"parallel": True, "units": [
            {"id": "alpha", "objective": "UNIT-ALPHA make base() return 2",
             "paths": ["shared.py", "test_shared.py"]},
            {"id": "beta", "objective": "UNIT-BETA add beta()", "paths": ["beta.py",
                                                                       "test_beta.py"]}]}
        before = self.repo_state()
        agents = Agents({"alpha": shared, "beta": beta}, proposal=proposal)
        plan = self.prepare(agents)
        store, run = self.execute(plan, agents)
        # Chaque contribution passe seule les recettes officielles…
        from verify import verify_candidate_artifact

        for artifact in store.list_artifacts(run.id):
            if artifact.metadata.get("role") != "candidate":
                continue
            clone = self.root / f"alone-{artifact.id}"
            git(self.root, "clone", "-q", str(self.repo), str(clone))
            git(clone, "checkout", "-q", self.base)
            _, diff = verify_candidate_artifact(artifact, self.base)
            subprocess.run(["git", "-C", str(clone), "apply", "-"], input=diff, check=True)
            alone = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", ".",
                                    "-p", "test_*.py"], cwd=clone, capture_output=True)
            self.assertEqual(alone.returncode, 0, alone.stderr)
        # …mais l'assemblage échoue : rien n'est appliqué, l'état le dit.
        self.assertEqual(run.state, RunState.BLOCKED)
        tasks = {task.step: task for task in store.list_tasks(run.id)}
        self.assertEqual(tasks["integrate"].state, TaskState.COMPLETED)
        self.assertNotEqual(tasks["verify"].state, TaskState.COMPLETED)
        # Réparations existantes sur le résultat assemblé ; leur agent échoue → arrêt nommé.
        self.assertGreaterEqual(len(agents.phase("repair")), 1)
        self.assertIn("repair_agent_failed", [event.payload.get("reason") for event in
                                              store.list_events(run.id)
                                              if event.event_type == "run.blocked"])
        self.assertEqual(self.repo_state(), before)
        lines = "\n".join(run_lines(store, run, self.runtime))
        self.assertIn("livraison : aucune", lines)
        spent = consumption(self.runtime, plan.plan_id)
        self.assertLessEqual(spent["preparation"] + spent["models"] + spent["commands"],
                             plan.budget)

    def test_incompatibility_repaired_on_the_assembled_result_is_applied(self):
        proposal = {"parallel": True, "units": [
            {"id": "alpha", "objective": "UNIT-ALPHA add alpha()", "paths": list(ALPHA)},
            {"id": "beta", "objective": "UNIT-BETA add beta()", "paths": list(BETA)}]}
        broken = {**BETA, "test_beta.py": BETA["test_beta.py"].replace("'b')", "'B')")}
        agents = Agents({"alpha": ALPHA, "beta": broken}, proposal=proposal,
                        repairs=[{"test_beta.py": BETA["test_beta.py"]}])
        plan = self.prepare(agents)
        store, run = self.execute(plan, agents)
        self.assertEqual(run.state, RunState.FINISHED)
        self.assertEqual((self.repo / "test_beta.py").read_text(), BETA["test_beta.py"])
        self.assertEqual((self.repo / "alpha.py").read_text(), ALPHA["alpha.py"])
        self.assertIn("réparée (1 tour(s))", "\n".join(run_lines(store, run, self.runtime)))

    def test_budget_cap_holds_when_repairs_would_exceed_it(self):
        broken = {**BETA, "test_beta.py": BETA["test_beta.py"].replace("'b')", "'B')")}
        agents = Agents({"alpha": ALPHA, "beta": broken},
                        repairs=[{"test_beta.py": BETA["test_beta.py"]}] * 3)
        # Exactement le minimum : 1 contrôle de connexion, déduit du plafond, puis 5.
        plan = self.prepare(agents, budget=6)
        before = self.repo_state()
        store, run = self.execute(plan, agents)
        self.assertNotEqual(run.state, RunState.FINISHED)
        spent = consumption(self.runtime, plan.plan_id)
        self.assertLessEqual(spent["preparation"] + spent["models"] + spent["commands"], 5)
        self.assertEqual(spent["limit"], 5)
        self.assertEqual(self.repo_state(), before)

    # --- échec, pause, reprise --------------------------------------------------------

    def coordinator(self, agents):
        from admission import AdmittedRunner
        from catalog import Catalog
        from program import ProgramCoordinator
        from store import SQLiteStore

        store = SQLiteStore(self.runtime / "runtime.db")
        self.addCleanup(store.close)
        return ProgramCoordinator(store, profiles=potato._active_profiles(),
                                  runtime_root=self.runtime,
                                  runner_backend=AdmittedRunner(self.runtime, backend=agents),
                                  catalog=Catalog(potato.ROOT), progress=lambda _m: None)

    def test_failed_writer_blocks_explicitly_and_resume_replays_nothing(self):
        before = self.repo_state()
        agents = Agents({"alpha": ALPHA, "beta": "provider_fail"})
        plan = self.prepare(agents)
        store, run = self.execute(plan, agents)
        self.assertEqual(run.state, RunState.BLOCKED)
        tasks = {task.step: task for task in store.list_tasks(run.id)}
        self.assertEqual(tasks["write-alpha"].state, TaskState.COMPLETED)
        self.assertNotEqual(tasks["integrate"].state, TaskState.COMPLETED)
        self.assertEqual(self.repo_state(), before)
        lines = "\n".join(run_lines(store, run, self.runtime))
        self.assertIn("contribution(s) manquante(s) : beta", lines)
        self.assertIn("writer.failed provider_unavailable", lines)
        # La reprise ne rejoue ni la contribution terminée ni l'échec (tâche terminale) :
        # aucun appel, aucune facturation en double, rien d'appliqué.
        spent = consumption(self.runtime, plan.plan_id)
        coordinator = self.coordinator(agents)
        status = potato._deliver_after_run(coordinator, coordinator.resume(run.id))
        self.assertEqual(status.run.state, RunState.BLOCKED)
        self.assertEqual([call["unit"] for call in agents.phase("writer")].count("alpha"), 1)
        self.assertEqual(consumption(self.runtime, plan.plan_id), spent)
        self.assertEqual(self.repo_state(), before)

    def test_pause_during_writing_then_resume_without_replaying_contributions(self):
        state = {}

        def pause(unit):
            if unit == "alpha":
                from program import ProgramCoordinator
                from store import SQLiteStore

                with SQLiteStore(self.runtime / "runtime.db") as other:
                    state["pause"] = ProgramCoordinator(
                        other, runtime_root=self.runtime).request_pause(state["run"])

        agents = Agents({"alpha": ALPHA, "beta": BETA}, on_write=pause)
        plan = self.prepare(agents)
        state["run"] = plan.plan_id
        before = self.repo_state()
        store, run = self.execute(plan, agents)
        self.assertEqual(state["pause"]["status"], "requested")
        events = [event.event_type for event in store.list_events(run.id)]
        self.assertIn("run.paused", events)
        self.assertNotIn("integration.assembled", events)
        self.assertEqual(self.repo_state(), before)  # rien appliqué pendant la pause
        coordinator = self.coordinator(agents)
        status = potato._deliver_after_run(coordinator, coordinator.resume(run.id))
        self.assertEqual(status.run.state, RunState.FINISHED)
        self.assertEqual(len(agents.phase("writer")), 2)
        spent = consumption(self.runtime, plan.plan_id)
        self.assertEqual((spent["preparation"], spent["models"]), (1, 2))
        self.assertEqual((self.repo / "alpha.py").read_text(), ALPHA["alpha.py"])

    def test_a_prepared_plan_runs_once_and_a_crash_before_creation_can_still_launch(self):
        agents = Agents({"alpha": ALPHA, "beta": BETA})
        plan = self.prepare(agents)
        # Crash entre l'écriture « lancé » du plan et la création du run.
        plan.state = pw.LAUNCHED
        pw.save_plan(self.runtime, plan)
        store, run = self.execute(plan, agents)
        self.assertEqual(run.state, RunState.FINISHED)
        with self.assertRaises(pw.ParallelWriteRefused) as caught:
            self.execute(plan, agents)
        self.assertEqual(caught.exception.code, "already_launched")
        self.assertEqual(len(agents.phase("writer")), 2)

    def test_overlap_measure_says_no_when_writers_did_not_run_together(self):
        from datetime import datetime, timedelta

        start = datetime(2026, 10, 11, 12, 0, 0)
        sequential = {"a": (start, start + timedelta(seconds=5)),
                      "b": (start + timedelta(seconds=6), start + timedelta(seconds=9))}
        self.assertLess(overlap_seconds(sequential), 0)
        self.assertIsNone(overlap_seconds({"a": (start, None), "b": (start, start)}))


if __name__ == "__main__":
    unittest.main()
