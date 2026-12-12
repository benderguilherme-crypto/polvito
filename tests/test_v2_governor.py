import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit
import multiprocessing
import json
import os
import signal
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import potato
import runner
from admission import AdmittedRunner
from governor import BudgetRefused, GovernorError, ResourceGovernor
from registry import ResourcePool, lift_router_json
from program import ProgramCoordinator, ProgramTaskOutcome
from runtime import WRITER_CAPABILITIES
from models import AttemptState, RunState, TaskState
from store import SQLiteStore


CANDIDATE = {"profile_id": "test-profile", "access_binding_id": "test-access"}


def _single_pool_registry():
    registry = lift_router_json(potato.CONFIG)
    binding = registry.bindings[registry.profiles["codex-default"].access_binding_id]
    pool_id = binding.pool_ids[0]
    registry.pools[pool_id] = ResourcePool(pool_id, "account", {"max_concurrency": 1})
    return registry, pool_id


def _kill_mid_writer(root, database, run_id, task_id, evidence_file):
    with SQLiteStore(database) as store:
        attempt = store.create_attempt(task_id)
        store.set_run_state(run_id, RunState.RUNNING)
        store.set_task_state(task_id, TaskState.RUNNING)
        store.set_attempt_state(attempt.id, AttemptState.RUNNING)
    registry, _ = _single_pool_registry()
    admitted = AdmittedRunner(root, registry=registry)
    profile = potato.CONFIG["profiles"]["codex-default"]
    invocation = runner.RunnerInvocation(profile, "local writer crash test")
    context = runner.ExecutionContext(
        workspace=Path(root), permissions=frozenset(WRITER_CAPABILITIES),
        log_dir=Path(root) / "logs" / attempt.id,
        admission={"scope": "run", "root_run_id": run_id, "run_id": run_id,
                   "store_path": database, "anchor_kind": "attempt",
                   "anchor_id": attempt.id, "attempt_id": attempt.id,
                   "task_id": task_id, "phase": "writer", "role": "worker"},
    )
    command = [sys.executable, "-c", "import time; time.sleep(0.05); print('writer')"]
    with mock.patch.object(runner, "_build_command", return_value=(command, os.environ.copy(), False)), \
         mock.patch.object(runner, "_cli_version", return_value="local"):
        handle = admitted.start(invocation, context)
    reservation_id = next(iter(admitted._live.values()))
    with SQLiteStore(database) as store:
        store.append_event(run_id, "writer.process_started", {"pid": handle.process.pid},
                           task_id=task_id, attempt_id=attempt.id)
    Path(evidence_file).write_text(json.dumps({
        "reservation_id": reservation_id, "process_pid": handle.process.pid,
        "attempt_id": attempt.id,
    }))
    os.kill(os.getpid(), signal.SIGKILL)


def _competing_reserve(root, queue):
    governor = ResourceGovernor(root, {"run": {"invocations": 1}})
    try:
        result = governor.reserve(
            CANDIDATE, root_run_id="one", run_id="one", store_path="store.db",
            anchor_kind="adhoc", anchor_id=str(os.getpid()),
        )
        queue.put(("ok", result.id))
    except BudgetRefused:
        queue.put(("refused", None))


def _killed_reservation(root, id_file, started):
    governor = ResourceGovernor(root, {"run": {"invocations": 2}})
    reservation = governor.reserve(
        CANDIDATE, root_run_id="kill", run_id="kill", store_path="store.db",
        anchor_kind="adhoc", anchor_id=str(os.getpid()),
    )
    if started:
        governor.process_started(reservation.id, os.getpid())
    Path(id_file).write_text(reservation.id)
    os.kill(os.getpid(), signal.SIGKILL)


class GovernorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def governor(self, limit=8):
        return ResourceGovernor(self.root, {"run": {
            "invocations": limit, "concurrency": 4, "retries": 2,
        }})

    def reserve(self, governor, root="one", **kwargs):
        if kwargs.get("requirement_id") is not None:
            kwargs.setdefault("role", "verifier")
            kwargs.setdefault("execution_class", "mandatory_command")
        return governor.reserve(
            CANDIDATE, root_run_id=root, run_id=root, store_path="store.db",
            anchor_kind="adhoc", anchor_id="adhoc", **kwargs,
        )

    @unittest.skipUnless(hasattr(signal, "SIGKILL"), "requires SIGKILL")
    def test_sigkill_mid_writer_resume_automatically_reopens_shared_pool(self):
        database = self.root / "runtime.db"
        with SQLiteStore(database) as store:
            run = store.create_program_run({
                "workflow": "program.v2c", "request": "complete local writer",
                "tasks": [{"id": "writer", "kind": "writer", "objective": "local",
                           "depends_on": [], "required": True}],
            }, {})
            task = store.get_task_by_step(run.id, "writer")
        ResourceGovernor(self.root).admit_run(run.id)
        evidence_file = self.root / "crash.json"
        process = multiprocessing.get_context("spawn").Process(
            target=_kill_mid_writer,
            args=(str(self.root), str(database), run.id, task.id, str(evidence_file)),
        )
        process.start()
        process.join(timeout=15)
        self.assertEqual(process.exitcode, -signal.SIGKILL)
        evidence = json.loads(evidence_file.read_text())
        time.sleep(0.15)
        registry, pool_id = _single_pool_registry()
        admitted = AdmittedRunner(self.root, registry=registry)
        profile = potato.CONFIG["profiles"]["codex-default"]

        class LocalResumeExecutor:
            def execute(self, current_run, current_task, attempt):
                invocation = runner.RunnerInvocation(profile, "local resumed writer")
                context = runner.ExecutionContext(
                    workspace=self_root, permissions=frozenset(WRITER_CAPABILITIES),
                    log_dir=self_root / "logs" / attempt.id,
                    admission={"scope": "run", "root_run_id": current_run.id,
                               "run_id": current_run.id, "store_path": str(database),
                               "anchor_kind": "attempt", "anchor_id": attempt.id,
                               "attempt_id": attempt.id, "task_id": current_task.id,
                               "phase": "writer", "role": "worker"},
                )
                handle = admitted.start(invocation, context)
                with SQLiteStore(database) as event_store:
                    event_store.append_event(current_run.id, "writer.process_started",
                        {"pid": handle.process.pid}, task_id=current_task.id,
                        attempt_id=attempt.id)
                handle.process.wait(timeout=5)
                result = admitted.poll(handle)
                return ProgramTaskOutcome("completed", output=result.final_output)

        self_root = self.root
        command = [sys.executable, "-c", "print('resumed')"]
        with mock.patch.object(runner, "_build_command", return_value=(command, os.environ.copy(), False)), \
             mock.patch.object(runner, "_cli_version", return_value="local"), \
             SQLiteStore(database) as store:
            status = ProgramCoordinator(
                store, runtime_root=self.root, executor=LocalResumeExecutor(),
                runner_backend=admitted,
            ).resume(run.id)
            self.assertEqual(status.run.state, RunState.FINISHED)
            self.assertEqual(status.frontier.completed, ("writer",))
        with admitted.governor._connection() as connection:
            old = connection.execute("SELECT state FROM reservations WHERE id=?",
                                     (evidence["reservation_id"],)).fetchone()[0]
            self.assertEqual(old, "settled_unknown")
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM reservations WHERE root_run_id=? AND state='committed'",
                (run.id,),
            ).fetchone()[0], 1)
        admitted.governor.admit_run("next-run")
        self.assertTrue(admitted.governor.can_fund({
            "profile_id": profile["id"],
            "access_binding_id": registry.profiles[profile["id"]].access_binding_id,
            "pool_ids": (pool_id,), "pool_limits": {pool_id: {"max_concurrency": 1}},
        }, root_run_id="next-run"))

    def test_crash_windows_use_store_event_metric_and_conservative_claim(self):
        database = self.root / "store.db"
        governor = self.governor(4)
        identifiers = {}
        with SQLiteStore(database) as store:
            for case in ("untouched", "claimed", "store_event", "governor_metric"):
                run = store.create_run({"request": case}, {})
                task = store.list_tasks(run.id)[0]
                attempt = store.create_attempt(task.id)
                governor.admit_run(run.id)
                reservation = governor.reserve(
                    CANDIDATE, root_run_id=run.id, run_id=run.id,
                    store_path=str(database), anchor_kind="attempt",
                    anchor_id=attempt.id, attempt_id=attempt.id,
                    task_id=task.id,
                )
                identifiers[case] = reservation.id
                if case == "store_event":
                    store.append_event(run.id, "writer.process_started",
                                       {"pid": 999999}, task_id=task.id,
                                       attempt_id=attempt.id)
                if case == "governor_metric":
                    governor.process_started(reservation.id, 999999)
                if case == "claimed":
                    with governor._connection() as connection:
                        connection.execute(
                            "UPDATE reservations SET launch_claimed_at='claimed' WHERE id=?",
                            (reservation.id,),
                        )
            with governor._connection() as connection:
                connection.execute("UPDATE reservations SET owner_boot_id='prior-boot'")
        ResourceGovernor(self.root)
        with governor._connection() as connection:
            states = {case: connection.execute(
                "SELECT state FROM reservations WHERE id=?", (identifier,)
            ).fetchone()[0] for case, identifier in identifiers.items()}
            self.assertEqual(states, {
                "untouched": "voided", "claimed": "settled_unknown",
                "store_event": "settled_unknown", "governor_metric": "settled_unknown",
            })
            for case in ("claimed", "store_event", "governor_metric"):
                usage = connection.execute(
                    "SELECT value_json FROM metric_observations WHERE reservation_id=?"
                    " AND metric='usage'", (identifiers[case],)
                ).fetchone()[0]
                self.assertIsNone(usage)

    def test_abandoned_external_pool_reservation_is_swept_on_open(self):
        governor = self.governor(2)
        governor.admit_run("run")
        external = governor.external_reservation(pool_id="shared", profile_id="benchmark")
        candidate = {**CANDIDATE, "pool_ids": ("shared",),
                     "pool_limits": {"shared": {"max_concurrency": 1}}}
        self.assertFalse(governor.can_fund(candidate, root_run_id="run"))
        with governor._connection() as connection:
            connection.execute(
                "UPDATE external_reservations SET owner_boot_id='prior-boot' WHERE id=?",
                (external.id,),
            )
        restarted = self.governor(2)
        self.assertTrue(restarted.can_fund(candidate, root_run_id="run"))
        with restarted._connection() as connection:
            self.assertEqual(connection.execute(
                "SELECT state FROM external_reservations WHERE id=?", (external.id,)
            ).fetchone()[0], "voided")

    def test_exact_method_formula_and_mandatory_guard(self):
        contracts = [
            {"requirement_id": "a", "method": "policy", "required": True},
            {"requirement_id": "b", "method": "command", "required": True},
            {"requirement_id": "c", "method": "independent_review", "required": True},
            {"requirement_id": "d", "method": "command", "required": False},
        ]
        self.assertEqual(ResourceGovernor.required_invocations(contracts), 2)
        with self.assertRaises(GovernorError):
            ResourceGovernor.required_invocations([
                {"requirement_id": "bad", "method": "reproduced", "required": True}
            ])
        with self.assertRaises(GovernorError):
            ResourceGovernor.required_invocations([
                {"requirement_id": "bad", "method": "command", "required": True,
                 "required_kind": "claimed_sourced"}
            ])
        with self.assertRaises(BudgetRefused):
            self.governor(1).admit_run("one", contracts)
        with self.governor(2)._connection() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM budgets").fetchone()[0], 0)

    def test_hold_offset_atomic_and_optional_work_cannot_consume_it(self):
        governor = self.governor(1)
        contract = {"requirement_id": "proof", "method": "command", "required": True}
        governor.admit_run("one", [contract])
        self.assertFalse(governor.can_fund(CANDIDATE, root_run_id="one"))
        with self.assertRaises(BudgetRefused):
            self.reserve(governor)
        funded = self.reserve(governor, requirement_id="proof")
        with governor._connection() as connection:
            hold = connection.execute("SELECT * FROM budget_holds").fetchone()
            self.assertEqual(hold["state"], "discharged")
            self.assertEqual(hold["discharged_by_reservation_id"], funded.id)
        self.assertFalse(governor.can_fund(CANDIDATE, root_run_id="one", requirement_id="proof"))
        with self.assertRaises(BudgetRefused):
            self.reserve(governor, requirement_id="proof", parent_reservation_id=funded.id,
                         launch_sequence=2)

    def test_reproduced_uses_one_existing_command_hold(self):
        governor = self.governor(1)
        contract = {"requirement_id": "reproduction", "method": "command",
                    "required_kind": "reproduced", "required": True}
        self.assertEqual(ResourceGovernor.required_invocations([contract]), 1)
        governor.admit_run("one", [contract])
        with governor._connection() as connection:
            hold = connection.execute(
                "SELECT method,invocations,state FROM budget_holds WHERE root_run_id='one'"
            ).fetchone()
        self.assertEqual(tuple(hold), ("command", 1, "held"))
        self.assertFalse(governor.can_fund(CANDIDATE, root_run_id="one"))
        with self.assertRaises(BudgetRefused):
            self.reserve(governor)
        reservation = self.reserve(governor, requirement_id="reproduction")
        with governor._connection() as connection:
            hold = connection.execute(
                "SELECT state,discharged_by_reservation_id FROM budget_holds"
                " WHERE root_run_id='one'"
            ).fetchone()
        self.assertEqual(tuple(hold), ("discharged", reservation.id))
        self.assertFalse(governor.can_fund(CANDIDATE, root_run_id="one"))

    def test_hold_discharge_rolls_back_with_reservation(self):
        governor = self.governor(1)
        governor.admit_run("one", [{"requirement_id": "proof", "method": "command", "required": True}])
        with governor._connection() as connection:
            connection.execute("""CREATE TRIGGER reject_discharge BEFORE UPDATE ON budget_holds
                BEGIN SELECT RAISE(ABORT, 'injected failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.reserve(governor, requirement_id="proof")
        with governor._connection() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM reservations").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT state FROM budget_holds").fetchone()[0], "held")

    def test_voided_mandatory_launch_restores_its_hold(self):
        governor = self.governor(1)
        governor.admit_run("one", [{"requirement_id": "proof", "method": "command", "required": True}])
        reservation = self.reserve(governor, requirement_id="proof")
        self.assertEqual(governor.settle(reservation.id), "voided")
        with governor._connection() as connection:
            self.assertEqual(connection.execute(
                "SELECT state FROM budget_holds WHERE requirement_id='proof'"
            ).fetchone()[0], "held")
        self.assertFalse(governor.can_fund(CANDIDATE, root_run_id="one"))

    def test_cross_process_reservation_is_serialized(self):
        self.governor(1).admit_run("one")
        context = multiprocessing.get_context("spawn")
        queue = context.Queue()
        processes = [context.Process(target=_competing_reserve, args=(str(self.root), queue))
                     for _ in range(2)]
        for process in processes:
            process.start()
        outcomes = [queue.get(timeout=15)[0] for _ in processes]
        for process in processes:
            process.join(timeout=15)
            self.assertEqual(process.exitcode, 0)
        self.assertCountEqual(outcomes, ["ok", "refused"])

    @unittest.skipUnless(hasattr(signal, "SIGKILL"), "requires SIGKILL")
    def test_sigkill_voids_unstarted_and_charges_unknown_started(self):
        governor = self.governor(2)
        governor.admit_run("kill")
        context = multiprocessing.get_context("spawn")
        ids = []
        for started in (False, True):
            id_file = self.root / f"reservation-{started}"
            process = context.Process(target=_killed_reservation,
                                      args=(str(self.root), str(id_file), started))
            process.start()
            process.join(timeout=15)
            self.assertEqual(process.exitcode, -signal.SIGKILL)
            ids.append(id_file.read_text())
        governor.reconcile("kill", lambda pid: False)
        with governor._connection() as connection:
            states = [connection.execute("SELECT state FROM reservations WHERE id=?", (item,)).fetchone()[0]
                      for item in ids]
            self.assertEqual(states, ["voided", "settled_unknown"])
            usage = connection.execute("SELECT value_json FROM metric_observations"
                                       " WHERE reservation_id=? AND metric='usage'", (ids[1],)).fetchone()
            self.assertIsNone(usage[0])

    def test_holds_survive_restart_and_release_requires_terminal(self):
        governor = self.governor(1)
        with SQLiteStore(self.root / "store.db") as store:
            run = store.create_run({"request": "proof"}, {})
            governor.admit_run(run.id, [{"requirement_id": "proof", "method": "command", "required": True}])
        restarted = self.governor(1)
        self.assertFalse(restarted.can_fund(CANDIDATE, root_run_id=run.id))
        with self.assertRaises(GovernorError):
            restarted.release_holds(run.id, store_path=store.database_path)
        with SQLiteStore(self.root / "store.db") as store:
            store.set_run_state(run.id, RunState.CANCELLED)
            restarted.release_holds(run.id, store_path=store.database_path)
        self.assertTrue(restarted.can_fund(CANDIDATE, root_run_id=run.id))

    def test_retry_uses_next_launch_sequence_and_parent_reservation(self):
        governor = self.governor(3)
        governor.admit_run("one")
        first = governor.reserve(
            CANDIDATE, root_run_id="one", run_id="one", store_path="store.db",
            anchor_kind="attempt", anchor_id="attempt-1", attempt_id="attempt-1",
            task_id="task", launch_sequence=0,
        )
        governor.process_started(first.id, 123)
        governor.settle(first.id)
        retry = governor.reserve(
            CANDIDATE, root_run_id="one", run_id="one", store_path="store.db",
            anchor_kind="attempt", anchor_id="attempt-2", attempt_id="attempt-2",
            task_id="task", launch_sequence=0,
        )
        self.assertEqual(retry.launch_sequence, 2)
        with governor._connection() as connection:
            self.assertEqual(connection.execute(
                "SELECT parent_reservation_id FROM reservations WHERE id=?", (retry.id,)
            ).fetchone()[0], first.id)

    def test_requirement_class_union_and_mandatory_role_guard(self):
        governor = self.governor(2)
        governor.admit_run("one", [{"requirement_id": "proof", "method": "command", "required": True}])
        base = dict(root_run_id="one", run_id="one", store_path="store.db",
                    anchor_kind="adhoc", anchor_id="test")
        for options in (
            {"requirement_id": "proof", "role": "verifier", "execution_class": "work"},
            {"requirement_id": None, "role": "verifier", "execution_class": "mandatory_command"},
            {"requirement_id": "proof", "role": "reviewer", "execution_class": "mandatory_command"},
            {"requirement_id": "proof", "role": "verifier", "execution_class": "mandatory_review"},
        ):
            with self.subTest(options=options), self.assertRaises(GovernorError):
                governor.reserve(CANDIDATE, **base, **options)
        with governor._connection() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM reservations").fetchone()[0], 0)

    def test_defaults_are_observed_but_not_written(self):
        governor = ResourceGovernor(self.root)
        governor.admit_run("one")
        self.assertFalse((self.root / "governor.json").exists())
        with governor._connection() as connection:
            self.assertEqual(connection.execute("SELECT invocations_limit FROM budgets").fetchone()[0], 8)
            self.assertEqual(connection.execute("SELECT metric FROM metric_observations").fetchone()[0],
                             "budget.default_applied")
