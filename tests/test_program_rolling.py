"""Ordonnancement au fil de l'eau : une place libérée relance une tâche prête.

Aucune durée n'est comparée : des événements (barrières) imposent l'ordre. Une
tâche reste bloquée tant que le test ne la libère pas ; la troisième doit démarrer
pendant ce temps, sans quoi le test échoue (garde de 30 s contre un blocage)."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import tempfile
import threading
import unittest
from pathlib import Path

import run_pause
from program import ProgramCoordinator, ProgramTaskOutcome
from store import SQLiteStore

GUARD = 30


def spec(parallel, tasks=("A", "B", "C")):
    return {"workflow": "program.v2c", "request": "rolling", "max_parallel_tasks": parallel,
            "tasks": [{"id": name, "kind": "agent_readonly", "objective": f"run {name}",
                       "depends_on": [], "required": True} for name in tasks]}


class Gates:
    """A attend `release_a` ; B se termine (et peut demander une pause) ; C le note."""

    def __init__(self, database, pause_after_b=False):
        self.database, self.pause_after_b = database, pause_after_b
        self.release_a, self.c_started = threading.Event(), threading.Event()
        self.b_done = threading.Event()
        self.lock, self.active, self.max_active = threading.Lock(), 0, 0
        self.a_running_when_c_started = None
        self.started = []

    def execute(self, run, task, attempt):
        name = str(task.step)
        with self.lock:
            self.started.append(name)
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            if name == "A":
                if not self.release_a.wait(GUARD):
                    return ProgramTaskOutcome("failed", reason="A never released")
            elif name == "B" and self.pause_after_b:
                with SQLiteStore(self.database) as store:
                    store.append_event(run.id, run_pause.PAUSE_REQUESTED, {"by": "test"})
                self.b_done.set()
            elif name == "C":
                with self.lock:
                    self.a_running_when_c_started = not self.release_a.is_set()
                self.c_started.set()
            return ProgramTaskOutcome("completed", output=f"done:{name}")
        finally:
            with self.lock:
                self.active -= 1


class RollingSchedulerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.database = self.root / "runtime.db"
        SQLiteStore(self.database).close()

    def start(self, gates, program):
        result = {}

        def body():
            with SQLiteStore(self.database) as store:
                coordinator = ProgramCoordinator(store, runtime_root=self.root / "rt",
                                                 executor=gates)
                run = store.create_program_run(program, {})
                result["run_id"] = run.id
                coordinator.resume(run.id)
                result["state"] = store.get_run(run.id).state.value

        thread = threading.Thread(target=body, daemon=True)
        thread.start()
        return thread, result

    def test_a_freed_slot_starts_a_ready_task_while_a_long_one_continues(self):
        gates = Gates(self.database)
        thread, result = self.start(gates, spec(parallel=2))
        # C ne peut démarrer que si la place de B est réutilisée pendant que A attend.
        started = gates.c_started.wait(GUARD)
        gates.release_a.set()
        thread.join(GUARD)
        self.assertTrue(started, "C attendait la fin de tout le lot (ordonnanceur par lots)")
        self.assertTrue(gates.a_running_when_c_started)
        self.assertEqual(gates.started[:2], ["A", "B"])
        self.assertEqual(gates.started[2], "C")
        self.assertLessEqual(gates.max_active, 2)  # limite de concurrence respectée
        self.assertEqual(result["state"], "finished")

    def test_an_answer_starts_a_waiting_task_at_once_when_a_slot_is_free(self):
        from program import DECISION_RECORDED

        program = spec(parallel=2, tasks=("A", "C"))
        program["tasks"][1]["decision_gate"] = {
            "question_id": "gate-c", "question": "Lancer C ?",
            "options": {"oui": "C part", "non": "C ne part pas"}}
        gates = Gates(self.database)
        thread, result = self.start(gates, program)
        while "A" not in gates.started:  # A occupe une place ; l'autre est libre
            self.assertTrue(thread.is_alive())
            threading.Event().wait(0.01)
        with SQLiteStore(self.database) as store:
            store.append_event(result["run_id"], DECISION_RECORDED, {
                "question_id": "gate-c", "choice": "oui", "by": "user"})
        # Sans attendre la fin de A : la réponse suffit à occuper la place libre.
        started = gates.c_started.wait(GUARD)
        gates.release_a.set()
        thread.join(GUARD)
        self.assertTrue(started, "C attendait qu'une autre tâche se termine")
        self.assertTrue(gates.a_running_when_c_started)
        self.assertEqual(result["state"], "finished")

    def test_a_pause_stops_new_launches_while_running_tasks_finish(self):
        gates = Gates(self.database, pause_after_b=True)
        thread, result = self.start(gates, spec(parallel=2))
        # B demande la pause en se terminant : sa place libre ne doit rien relancer.
        self.assertTrue(gates.b_done.wait(GUARD))
        gates.release_a.set()
        thread.join(GUARD)
        self.assertNotIn("C", gates.started)
        with SQLiteStore(self.database) as store:
            run_id = result["run_id"]
            events = [event.event_type for event in store.list_events(run_id)]
            self.assertIn(run_pause.PAUSED, events)
            states = {str(task.step): task.state.value for task in store.list_tasks(run_id)}
        self.assertEqual((states["A"], states["B"], states["C"]),
                         ("completed", "completed", "pending"))
        # Reprise : seule C part ; A et B ne sont jamais relancées.
        with SQLiteStore(self.database) as store:
            ProgramCoordinator(store, runtime_root=self.root / "rt",
                               executor=gates).resume(run_id)
            self.assertEqual(store.get_run(run_id).state.value, "finished")
        self.assertEqual(sorted(gates.started), ["A", "B", "C"])


if __name__ == "__main__":
    unittest.main()
