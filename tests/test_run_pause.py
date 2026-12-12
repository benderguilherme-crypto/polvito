"""Pause reprenable : vrai ordonnanceur, exécutants contrôlés, états persistés vérifiés.

Chaque cas lit le store (états, événements, tentatives) et la liste des tâches
réellement exécutées, pas seulement les messages. Aucun modèle n'est appelé.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

import mission
import potato
import run_pause
import session_bridge
from mission import MAIN, UNDERSTAND
from mission_runner import (MissionRunner, StageExecution, mission_display_state,
                            request_mission_pause)
from models import AttemptState, RunState, TaskState
from program import ProgramCoordinator, ProgramTaskOutcome
from store import SQLiteStore
from views import build_mission_view

try:
    from tests.test_mission_mode import ANALYTIC, _plan
except ImportError:
    from test_mission_mode import ANALYTIC, _plan

ROOT = Path(__file__).resolve().parent.parent


def spec(*steps):
    tasks, previous = [], []
    for step in steps:
        tasks.append({"id": step, "kind": "agent_readonly", "objective": step,
                      "depends_on": previous, "required": True})
        previous = [step]
    return {"workflow": "program.v2c", "request": "pause", "tasks": tasks}


class GatedExecutor:
    """Enregistre chaque tâche lancée ; une tâche « gardée » attend son feu vert."""

    def __init__(self, gates=(), clone=None):
        self.calls, self.lock = [], threading.Lock()
        self.started = {}
        self.gates = {step: threading.Event() for step in gates}
        self.clone = clone

    def execute(self, run, task, attempt):
        step = str(task.step)
        with self.lock:
            self.calls.append(step)
            self.started.setdefault(step, threading.Event()).set()
        if self.clone is not None and step == "implement":
            self.clone.mkdir(parents=True, exist_ok=True)
            (self.clone / "change.py").write_text("VALUE = 2\n")
        if step in self.gates:
            assert self.gates[step].wait(20), f"gate {step} jamais ouverte"
        return ProgramTaskOutcome("completed", output=f"done:{step}")

    def wait_started(self, step):
        deadline = time.time() + 20
        while time.time() < deadline:
            event = self.started.get(step)
            if event is not None and event.is_set():
                return
            time.sleep(0.02)
        raise AssertionError(f"{step} n'a jamais démarré")


class FakeGovernor:
    def __init__(self):
        self.released = []

    def reconcile_all(self):
        return None

    def launch_evidence(self, database, attempt_id):
        return False, [], None

    def release_holds(self, run_id, store_path=None):
        self.released.append(run_id)


class Backend:
    def __init__(self):
        self.governor = FakeGovernor()


class PauseFixture(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.database = self.root / "runtime.db"
        self.store = SQLiteStore(self.database)
        self.backend = Backend()

    def tearDown(self):
        self.store.close()
        self.directory.cleanup()

    def coordinator(self, store=None, executor=None):
        return ProgramCoordinator(store or self.store, runtime_root=self.root,
                                  executor=executor, runner_backend=self.backend)

    def in_thread(self, action):
        """Exécution dans un autre fil, avec sa propre connexion (comme un autre processus)."""

        box = {}

        def target():
            with SQLiteStore(self.database) as store:
                box["status"] = action(store)

        thread = threading.Thread(target=target)
        thread.start()
        return thread, box

    def run_id(self):
        deadline = time.time() + 20
        while time.time() < deadline:
            row = self.store.connection.execute("SELECT id FROM runs").fetchone()
            if row:
                return row[0]
            time.sleep(0.02)
        raise AssertionError("aucun run créé")

    def events(self, run_id, kind):
        return [event for event in self.store.list_events(run_id) if event.event_type == kind]

    def states(self, run_id):
        return {str(task.step): task.state.value for task in self.store.list_tasks(run_id)}

    def attempts(self, run_id, step):
        return len(self.store.list_attempts(self.store.get_task_by_step(run_id, step).id))

    def start_gated(self, executor, *steps):
        # Même boucle que `start` (qui exige une méthodologie liée) : le run est créé,
        # puis exécuté par `resume`, son unique point d'entrée.
        run_id = self.store.create_program_run(spec(*steps), {}).id
        thread, box = self.in_thread(
            lambda store: self.coordinator(store, executor).resume(run_id))
        executor.wait_started(steps[0])
        return thread, box, run_id

    def pause_after_first(self, steps=("A", "B", "C"), executor=None):
        executor = executor or GatedExecutor(gates=[steps[0]])
        thread, _, run_id = self.start_gated(executor, *steps)
        self.assertEqual(self.coordinator().request_pause(run_id)["status"], "requested")
        self.assertEqual(session_bridge.run_state(self.database, run_id), "pause_requested")
        executor.gates[steps[0]].set()
        thread.join(30)
        return executor, run_id


class PauseTests(PauseFixture):
    def test_pause_during_a_task_stops_at_the_next_boundary(self):
        executor, run_id = self.pause_after_first()
        self.assertEqual(executor.calls, ["A"])  # aucune tâche lancée après la demande
        self.assertEqual(self.store.get_run(run_id).state, RunState.BLOCKED)
        self.assertEqual(self.states(run_id), {"A": "completed", "B": "pending", "C": "pending"})
        self.assertEqual(session_bridge.run_state(self.database, run_id), "paused")
        note = self.events(run_id, run_pause.PAUSED)[-1].payload
        self.assertEqual(note, {"completed": ["A"], "remaining": ["B", "C"], "blocker": None,
                                "next_action": f"potato resume {run_id}"})
        outcome = self.coordinator().outcome(run_id)
        self.assertEqual((outcome["execution"], outcome["result"]), ("paused", "not_approved"))
        self.assertEqual(outcome["pause"]["state"], "paused")
        self.assertIsNone(outcome["delivery"])
        self.assertEqual(self.backend.governor.released, [])  # réservations conservées
        lines = "\n".join(potato._outcome_lines(outcome))
        self.assertIn("pause: en pause", lines)
        self.assertIn("reste : B, C", lines)

    def test_close_and_resume_continue_without_replaying_finished_tasks(self):
        executor, run_id = self.pause_after_first()
        self.store.close()
        self.store = SQLiteStore(self.database)  # session fermée puis rouverte
        self.assertEqual(session_bridge.run_state(self.database, run_id), "paused")
        resumed = GatedExecutor()
        status = self.coordinator(executor=resumed).resume(run_id)
        self.assertEqual(status.run.state, RunState.FINISHED)
        self.assertEqual(resumed.calls, ["B", "C"])
        self.assertEqual([self.attempts(run_id, step) for step in "ABC"], [1, 1, 1])
        self.assertEqual(len(self.events(run_id, run_pause.RESUMED)), 1)
        self.assertIsNone(self.coordinator().outcome(run_id)["pause"])
        self.assertEqual(self.backend.governor.released, [run_id])  # une seule fois, à la fin

    def test_double_request_and_concurrent_resumes_execute_each_task_once(self):
        executor = GatedExecutor(gates=["A"])
        thread, _, run_id = self.start_gated(executor, "A", "B", "C")
        coordinator = self.coordinator()
        self.assertEqual(coordinator.request_pause(run_id)["status"], "requested")
        self.assertEqual(coordinator.request_pause(run_id)["status"], "already_requested")
        executor.gates["A"].set()
        thread.join(30)
        self.assertEqual(coordinator.request_pause(run_id)["status"], "already_paused")
        self.assertEqual(len(self.events(run_id, run_pause.PAUSE_REQUESTED)), 1)
        self.assertEqual(len(self.events(run_id, run_pause.PAUSED)), 1)

        first = GatedExecutor(gates=["B"])
        thread, box = self.in_thread(lambda store: self.coordinator(store, first).resume(run_id))
        first.wait_started("B")
        second = GatedExecutor()
        other = self.coordinator(executor=second).resume(run_id)  # reprise concurrente
        self.assertEqual(second.calls, [])
        self.assertEqual(other.run.state, RunState.RUNNING)
        first.gates["B"].set()
        thread.join(30)
        self.assertEqual(box["status"].run.state, RunState.FINISHED)
        self.assertEqual(executor.calls + first.calls, ["A", "B", "C"])
        self.assertEqual([self.attempts(run_id, step) for step in "ABC"], [1, 1, 1])

    def test_pause_after_a_clone_write_keeps_it_and_delivers_nothing(self):
        clone = self.root / "workspaces" / "clone"
        executor = GatedExecutor(gates=["implement"], clone=clone)
        executor, run_id = self.pause_after_first(("implement", "verify"), executor)
        self.assertEqual(executor.calls, ["implement"])
        self.assertEqual((clone / "change.py").read_text(), "VALUE = 2\n")
        coordinator = self.coordinator()
        status = coordinator.status(run_id)

        class NoDelivery:
            def deliver(self, *args, **kwargs):
                raise AssertionError("livraison pendant une pause")
        self.assertIs(potato._deliver_after_run(NoDelivery(), status), status)
        self.assertEqual(self.events(run_id, "delivery.applied"), [])
        resumed = GatedExecutor()
        self.coordinator(executor=resumed).resume(run_id)
        self.assertEqual(resumed.calls, ["verify"])  # l'écriture n'est pas refaite
        self.assertEqual((clone / "change.py").read_text(), "VALUE = 2\n")

    def test_cancel_keeps_its_meaning_on_a_paused_run(self):
        _, run_id = self.pause_after_first()
        status = self.coordinator().cancel(run_id)
        self.assertEqual(status.run.state, RunState.CANCELLED)
        self.assertEqual(self.states(run_id)["B"], "cancelled")
        self.assertEqual(session_bridge.run_state(self.database, run_id), "cancelled")
        resumed = GatedExecutor()
        self.coordinator(executor=resumed).resume(run_id)
        self.assertEqual(resumed.calls, [])
        self.assertEqual(self.coordinator().request_pause(run_id),
                         {"status": "refused", "reason": "run_cancelled"})

    def test_pause_is_refused_when_nothing_executes(self):
        run = self.store.create_program_run(spec("A"), {})
        self.assertEqual(self.coordinator().request_pause(run.id),
                         {"status": "refused", "reason": "not_executing"})
        self.assertEqual(self.events(run.id, run_pause.PAUSE_REQUESTED), [])
        status, lines = potato._request_pause(self.root, run.id)
        self.assertEqual(status, "refused:not_executing")
        self.assertIn("Rien n'a changé", lines[0])

    def test_a_status_probe_never_prevents_the_executor_from_starting(self):
        self.assertFalse(run_pause.executing(self.root, "absent"))
        self.assertFalse((self.root / "locks" / "run-absent.lock").exists())  # lecture seule
        with run_pause.executor_lock(self.root, "r") as owned:
            self.assertTrue(owned)
        path = self.root / "locks" / "run-r.lock"
        descriptor = os.open(path, os.O_RDONLY)
        import fcntl
        fcntl.flock(descriptor, fcntl.LOCK_SH)  # une lecture d'état en cours
        threading.Timer(0.2, lambda: os.close(descriptor)).start()
        with run_pause.executor_lock(self.root, "r") as owned:
            self.assertTrue(owned)

    def test_second_terminal_command_and_a_crash_before_the_boundary(self):
        """`potato pause` dans un autre processus, puis l'exécutant est tué net."""

        script = (
            "import sys, time\n"
            f"sys.path.insert(0, {str(ROOT)!r})\n"
            "from program import ProgramCoordinator, ProgramTaskOutcome\n"
            "from store import SQLiteStore\n"
            "class Slow:\n"
            "    def execute(self, run, task, attempt):\n"
            "        if str(task.step) == 'B':\n"
            "            time.sleep(600)\n"
            "        return ProgramTaskOutcome('completed', output='ok')\n"
            f"store = SQLiteStore({str(self.database)!r})\n"
            f"run = store.create_program_run({spec('A', 'B', 'C')!r}, {{}})\n"
            f"ProgramCoordinator(store, runtime_root={str(self.root)!r}, executor=Slow())"
            f".resume(run.id)\n")
        process = subprocess.Popen([sys.executable, "-c", script])
        self.addCleanup(lambda: process.poll() is None and process.kill())
        run_id = self.run_id()
        deadline = time.time() + 20
        while not any(event.payload.get("task") == "B"
                      for event in self.events(run_id, "task.started")):
            self.assertLess(time.time(), deadline)
            time.sleep(0.05)
        command = subprocess.run(
            [sys.executable, str(ROOT / "potato.py"), "pause", run_id,
             "--runtime-root", str(self.root)], capture_output=True, text=True)
        self.assertEqual(command.returncode, 0, command.stderr)
        self.assertIn("pause demandée", command.stdout)
        self.assertEqual(session_bridge.run_state(self.database, run_id), "pause_requested")
        os.kill(process.pid, signal.SIGKILL)  # crash avant la frontière
        process.wait(10)
        # Plus d'exécutant : ni « pause demandée » ni « en pause », l'état brut.
        self.assertEqual(session_bridge.run_state(self.database, run_id), "running")
        resumed = GatedExecutor()
        status = self.coordinator(executor=resumed).resume(run_id)
        self.assertEqual(status.run.state, RunState.FINISHED)
        self.assertEqual(resumed.calls, ["B", "C"])  # A n'est pas rejouée
        interrupted = [attempt.state for attempt in self.store.list_attempts(
            self.store.get_task_by_step(run_id, "B").id)]
        self.assertEqual(interrupted, [AttemptState.INTERRUPTED, AttemptState.COMPLETED])


class MissionPauseTests(PauseFixture):
    """Mission : l'étape en cours s'arrête à sa frontière, l'approbation garde son sens."""

    def stage_runner(self, executor, store_box):
        def run(plan, stage, context):
            store = store_box["store"]
            run_id = store.create_program_run(spec("U1", "U2"), {}).id
            self.coordinator(store, executor).resume(run_id)
            return StageExecution(run_id, ANALYTIC, invocations=len(executor.calls))

        def resume(plan, stage, run_id):
            store = store_box["store"]
            before = len(executor.calls)
            self.coordinator(store, executor).resume(run_id)
            return StageExecution(run_id, ANALYTIC,
                                  invocations=len(executor.calls) - before + 1)
        return run, resume

    def runner(self, store, executor, box, **options):
        box["store"] = store
        run, resume = self.stage_runner(executor, box)
        return MissionRunner(store, stage_runner=run, stage_resumer=resume,
                             lock_root=self.root, **options)

    def test_mission_pause_then_resume_respects_approval_and_budget(self):
        plan = _plan(approval=True, budget=10)
        executor = GatedExecutor(gates=["U1"])
        box = {}
        thread, result = self.in_thread(
            lambda store: self.runner(store, executor, box).start(plan))
        executor.wait_started("U1")
        self.assertEqual(request_mission_pause(self.store, self.root, plan.id)["status"],
                         "requested")
        self.assertEqual(session_bridge.run_state(self.database, plan.id),
                         "mission:pause_requested")
        executor.gates["U1"].set()
        thread.join(30)
        self.assertEqual(result["status"].cause, "paused")
        record = self.store.get_mission(plan.id)
        self.assertEqual(record["state"], "blocked")
        stage = {item["stage_id"]: item for item in record["stages"]}[UNDERSTAND]
        self.assertEqual(stage["state"], "running")  # étape liée, reprenable
        self.assertEqual(executor.calls, ["U1"])
        self.assertEqual(session_bridge.run_state(self.database, plan.id), "mission:paused")
        self.assertEqual(mission_display_state(self.store, self.root, plan.id, "blocked"),
                         "paused")
        self.assertEqual(request_mission_pause(self.store, self.root, plan.id)["status"],
                         "already_paused")
        view = build_mission_view(self.store, plan.id)
        self.assertEqual(view["state"], "PAUSED")
        self.assertEqual(view["next"]["command"], f"potato resume {plan.id}")
        self.assertEqual(view["budget"]["spent"], 0)  # l'étape en pause n'est pas comptée deux fois

        # Reprise sans approbation : l'étape en pause continue, MAIN reste bloquée.
        outcome = self.runner(self.store, executor, box).resume(plan.id)
        self.assertEqual(outcome.status, mission.NEEDS_APPROVAL)
        self.assertEqual(outcome.cause, mission.APPROVAL_REQUIRED)
        self.assertEqual(executor.calls, ["U1", "U2"])  # U1 non rejouée, MAIN jamais lancée
        self.assertEqual(outcome.invocations, 2)
        run_id = stage["run_id"]
        self.assertEqual([self.attempts(run_id, step) for step in ("U1", "U2")], [1, 1])
        self.assertEqual(request_mission_pause(self.store, self.root, plan.id),
                         {"status": "refused", "reason": "mission_needs_approval"})

    def test_refused_resume_of_a_paused_stage_names_its_blocker(self):
        plan = _plan(approval=True, budget=10)
        executor = GatedExecutor(gates=["U1"])
        box = {}
        thread, _ = self.in_thread(lambda store: self.runner(store, executor, box).start(plan))
        executor.wait_started("U1")
        request_mission_pause(self.store, self.root, plan.id)
        executor.gates["U1"].set()
        thread.join(30)

        def refused(plan, stage, run_id):
            return StageExecution(run_id, {"execution": "blocked"},
                                  errors=("vérification du pool de l'étape en échec",))
        outcome = MissionRunner(self.store, stage_resumer=refused,
                                lock_root=self.root).resume(plan.id)
        self.assertEqual(outcome.cause, "paused")
        self.assertEqual(outcome.detail["blocker"], "vérification du pool de l'étape en échec")
        self.assertIn("blocage : vérification du pool", "\n".join(
            run_pause.note_lines(outcome.detail)))
        self.assertEqual(executor.calls, ["U1"])

    def test_mission_pause_between_stages_launches_nothing_more(self):
        plan = _plan(approval=False, budget=10)
        executor = GatedExecutor()
        box = {}
        runner = self.runner(self.store, executor, box)
        self.store.create_mission(plan.id, plan.objective, plan.as_dict(), plan.digest,
                                  [stage.id for stage in plan.stages])
        self.store.append_mission_control(plan.id, run_pause.PAUSE_REQUESTED)
        outcome = runner._drive(plan)  # la demande précède la première étape
        self.assertEqual(outcome.cause, "paused")
        self.assertEqual(executor.calls, [])
        self.assertEqual(outcome.detail["remaining"], [stage.id for stage in plan.stages])


if __name__ == "__main__":
    unittest.main()
