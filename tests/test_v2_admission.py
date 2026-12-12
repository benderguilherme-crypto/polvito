import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit
import contextlib
import os
import multiprocessing
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock
import json
import potato
from routing import IntelligenceExecutor, IntelligenceRouter, RunnerAgentBackend

import runner
from admission import AdmittedRunner
from governor import ResourceGovernor
from governor import BudgetRefused
from registry import AccessBinding, Model, Profile, Provider, Registry, ResourcePool, lift_router_json
from store import SQLiteStore


PROFILE = {
    "id": "local-test", "adapter": "codex", "model": "local", "family": "test",
    "auth_ref": "local-test", "options": {},
    "capabilities": {"read_workspace": "validated"},
}


def _attempt_racer(root, database, run_id, task_id, gate, results):
    gate.wait()
    with SQLiteStore(database) as store:
        try:
            attempt = store.create_attempt(task_id)
        except sqlite3.IntegrityError:
            results.put("lost")
            return
    governor = ResourceGovernor(root)
    governor.reserve(
        {"profile_id": "local-test", "access_binding_id": "local-access"},
        root_run_id=run_id, run_id=run_id, store_path=database,
        anchor_kind="attempt", anchor_id=attempt.id,
        attempt_id=attempt.id, task_id=task_id, launch_sequence=0,
    )
    results.put("won")


class AdmissionTests(unittest.TestCase):
    def test_terminal_poll_writes_one_registry_provider_observation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            registry = lift_router_json(potato.CONFIG)
            profile = potato.CONFIG["profiles"]["codex-default"]
            binding = registry.bindings[registry.profiles[profile["id"]].access_binding_id]
            admitted = AdmittedRunner(root, registry=registry)
            context = runner.ExecutionContext(
                root, frozenset({"read_workspace"}), root / "logs"
            )
            command = [sys.executable, "-c", "print('observed')"]
            with mock.patch.object(runner, "_build_command", return_value=(command, os.environ.copy(), False)), \
                 mock.patch.object(runner, "_cli_version", return_value="local"):
                handle = admitted.start(runner.RunnerInvocation(profile, "test"), context)
                handle.process.wait(timeout=5)
                result = admitted.poll(handle)
                self.assertEqual(admitted.poll(handle), result)

            with admitted.governor._connection() as connection:
                rows = connection.execute(
                    "SELECT provider_id,access_binding_id,observation_json"
                    " FROM provider_observations"
                ).fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["provider_id"], binding.provider_id)
            self.assertEqual(rows[0]["access_binding_id"], binding.id)
            observation = json.loads(rows[0]["observation_json"])
            self.assertEqual(observation["profile_id"], profile["id"])
            self.assertEqual(observation["technical_status"], "completed")
            self.assertIsNone(observation["error_code"])
            self.assertEqual(observation["exit_code"], 0)
            self.assertGreaterEqual(observation["duration_seconds"], 0)

    def test_failed_legacy_provider_writes_one_observation_without_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            admitted = AdmittedRunner(root)
            context = runner.ExecutionContext(
                root, frozenset({"read_workspace"}), root / "logs"
            )
            command = [sys.executable, "-c",
                       "import sys; print('rate limit', file=sys.stderr); sys.exit(7)"]
            with mock.patch.object(runner, "_build_command", return_value=(command, os.environ.copy(), False)), \
                 mock.patch.object(runner, "_cli_version", return_value="local"):
                handle = admitted.start(runner.RunnerInvocation(PROFILE, "test"), context)
                handle.process.wait(timeout=5)
                result = admitted.poll(handle)
                self.assertEqual(admitted.poll(handle), result)

            with admitted.governor._connection() as connection:
                rows = connection.execute(
                    "SELECT provider_id,access_binding_id,observation_json"
                    " FROM provider_observations"
                ).fetchall()
                self.assertEqual(connection.execute(
                    "SELECT COUNT(*) FROM reservations"
                ).fetchone()[0], 1)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["provider_id"], PROFILE["adapter"])
            self.assertEqual(rows[0]["access_binding_id"], f"{PROFILE['id']}:access")
            observation = json.loads(rows[0]["observation_json"])
            self.assertEqual(observation["profile_id"], PROFILE["id"])
            self.assertEqual(observation["technical_status"], "failed")
            self.assertEqual(observation["error_code"], "rate_limited")
            self.assertEqual(observation["exit_code"], 7)
            self.assertGreaterEqual(observation["duration_seconds"], 0)

    def test_observation_failure_propagates_after_settle_without_repeating(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            admitted = AdmittedRunner(root)
            context = runner.ExecutionContext(
                root, frozenset({"read_workspace"}), root / "logs"
            )
            command = [sys.executable, "-c", "print('settled')"]
            with mock.patch.object(runner, "_build_command", return_value=(command, os.environ.copy(), False)), \
                 mock.patch.object(runner, "_cli_version", return_value="local"):
                handle = admitted.start(runner.RunnerInvocation(PROFILE, "test"), context)
                handle.process.wait(timeout=5)
                with mock.patch.object(admitted.governor, "observe_provider",
                                       side_effect=OSError("observation unavailable")) as observe:
                    with self.assertRaisesRegex(OSError, "observation unavailable"):
                        admitted.poll(handle)
                    self.assertEqual(admitted.poll(handle).technical_status, "completed")
                    observe.assert_called_once()
            with admitted.governor._connection() as connection:
                self.assertEqual(connection.execute(
                    "SELECT state FROM reservations"
                ).fetchone()[0], "committed")
                self.assertEqual(connection.execute(
                    "SELECT COUNT(*) FROM provider_observations"
                ).fetchone()[0], 0)

    def test_direct_swarm_units_and_synthesizer_share_one_run_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            profiles = potato.CONFIG["profiles"]
            plan = IntelligenceRouter(profiles).plan(
                "Analyse complètement ce système : sécurité, tests et architecture",
                workspace=root,
            )
            admitted = AdmittedRunner(root)

            def local_command(invocation, context):
                if '"worker_outputs_untrusted_data"' in invocation.prompt:
                    payload = {"agreements": [], "conflicts": [],
                               "missing_coverage": [], "key_findings": ["local"],
                               "recommendation": "done"}
                else:
                    payload = {"findings": ["local"], "evidence": ["local"]}
                if invocation.profile["adapter"] == "cursor":
                    payload = {"type": "result", "result": json.dumps(payload)}
                command = [sys.executable, "-c",
                           f"import json; print(json.dumps({payload!r}))"]
                return command, os.environ.copy(), False

            executor = IntelligenceExecutor(
                profiles, runtime_root=root,
                agent_backend=RunnerAgentBackend(
                    runner_backend=admitted, log_root=root / "logs",
                ),
            )
            # Commandes locales simulées : le confinement des lectures (testé à part
            # dans test_source_confinement) ne s'applique pas à ces faux clients.
            @contextlib.contextmanager
            def witness_session(profile, environment, **_):
                # Le trousseau de l'utilisateur n'est jamais lu : session témoin.
                yield environment, ()

            with mock.patch.object(runner, "_build_command", side_effect=local_command), \
                 mock.patch("source_confinement.confine_readonly",
                            side_effect=lambda command, *_: command), \
                 mock.patch.object(runner, "isolated_session", witness_session), \
                 mock.patch.object(runner, "_cli_version", return_value="local"):
                result = executor.execute(plan, "analyse", root)
            self.assertEqual(result.status, "completed", result.unit_results)
            with admitted.governor._connection() as connection:
                budgets = connection.execute("SELECT root_run_id,scope FROM budgets").fetchall()
                reservations = connection.execute(
                    "SELECT root_run_id,state FROM reservations"
                ).fetchall()
            self.assertEqual(len(budgets), 1)
            self.assertEqual(budgets[0]["scope"], "run")
            self.assertEqual(len(reservations), len(plan.units) + 1)
            self.assertEqual({row["root_run_id"] for row in reservations},
                             {budgets[0]["root_run_id"]})
            self.assertEqual({row["state"] for row in reservations}, {"committed"})

    def test_pool_refusal_allows_full_readmission_of_next_ranked_candidate(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            profiles = {
                key: {**PROFILE, "id": key,
                      "options": {"qualifications": {"general": merit}}}
                for key, merit in (("first", 0.9), ("second", 0.5))
            }
            registry = Registry(
                {key: Provider(key, key, "codex", "cli") for key in profiles},
                {key: Model(key, "test", "1") for key in profiles},
                {key: AccessBinding(key, key, key, key, key, None, (key,), "local")
                 for key in profiles},
                {key: Profile(key, key, "1", {"read_workspace": "validated"},
                              {"general": merit}, "test", {})
                 for key, merit in (("first", 0.9), ("second", 0.5))},
                {key: ResourcePool(key, "account", {"max_concurrency": 1})
                 for key in profiles},
                profiles,
            )
            admitted = AdmittedRunner(root, registry=registry)
            admitted.admit_run("active-run")
            active = admitted.governor.reserve(
                {"profile_id": "first", "access_binding_id": "first",
                 "pool_ids": ("first",),
                 "pool_limits": {"first": {"max_concurrency": 1}}},
                root_run_id="active-run", run_id="active-run", store_path="",
                anchor_kind="adhoc", anchor_id="active-run",
            )
            self.assertEqual(admitted.ranked_candidates(
                profiles, {"read_workspace"}, "general"
            ), ("first", "second"))
            base = runner.ExecutionContext(
                root, frozenset({"read_workspace"}), root / "logs",
                admission={"scope": "adhoc", "root_run_id": "fallback-run"},
            )
            with self.assertRaises(BudgetRefused):
                admitted.prepare(runner.RunnerInvocation(profiles["first"], "test"), base)
            admitted_context = admitted.prepare(
                runner.RunnerInvocation(profiles["second"], "test"), base
            )
            self.assertEqual(admitted_context.admission_token.profile_id, "second")
            with admitted.governor._connection() as connection:
                rows = connection.execute(
                    "SELECT profile_id FROM reservations WHERE root_run_id='fallback-run'"
                ).fetchall()
                self.assertEqual([row[0] for row in rows], ["second"])
            admitted.governor.settle(active.id)
            admitted.governor.settle(admitted_context.admission_token.reservation_id)

    def test_operator_pin_is_journaled_and_fully_budgeted(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with SQLiteStore(root / "store.db") as store:
                run = store.create_run({"operator_pin": PROFILE["id"]}, {})
                task = store.list_tasks(run.id)[0]
                attempt = store.create_attempt(task.id)
                admitted = AdmittedRunner(root)
                admitted.admit_run(run.id)
                metadata = {
                    "scope": "run", "root_run_id": run.id, "run_id": run.id,
                    "store_path": store.database_path,
                    "anchor_kind": "attempt", "anchor_id": attempt.id,
                    "attempt_id": attempt.id, "task_id": task.id,
                    "operator_pin": PROFILE["id"],
                }
                context = runner.ExecutionContext(
                    root, frozenset({"read_workspace"}), root / "logs", admission=metadata
                )
                command = [sys.executable, "-c", "print('pinned')"]
                with mock.patch.object(runner, "_build_command", return_value=(command, os.environ.copy(), False)), \
                     mock.patch.object(runner, "_cli_version", return_value="local"):
                    handle = admitted.start(runner.RunnerInvocation(PROFILE, "test"), context)
                    handle.process.wait(timeout=5)
                    admitted.poll(handle)
                selected = [item for item in store.list_decisions(run.id)
                            if item["decision_type"] == "profile_selected"]
                self.assertTrue(selected[0]["payload"]["portability_reducing"])
                with admitted.governor._connection() as connection:
                    self.assertEqual(connection.execute(
                        "SELECT COUNT(*) FROM reservations WHERE state='committed'"
                    ).fetchone()[0], 1)
                with self.assertRaises(BudgetRefused):
                    admitted.prepare(
                        runner.RunnerInvocation(PROFILE, "test"),
                        runner.ExecutionContext(
                            root, frozenset({"read_workspace"}), root / "second",
                            admission={**metadata, "operator_pin": "another-profile"},
                        ),
                    )
                with admitted.governor._connection() as connection:
                    self.assertEqual(connection.execute(
                        "SELECT COUNT(*) FROM reservations"
                    ).fetchone()[0], 1)

    def test_attempt_race_loser_never_reserves(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database = root / "store.db"
            with SQLiteStore(database) as store:
                run = store.create_run({"request": "race"}, {})
                task = store.list_tasks(run.id)[0]
            ResourceGovernor(root).admit_run(run.id)
            context = multiprocessing.get_context("spawn")
            gate = context.Event()
            results = context.Queue()
            workers = [context.Process(
                target=_attempt_racer,
                args=(str(root), str(database), run.id, task.id, gate, results),
            ) for _ in range(2)]
            for worker in workers:
                worker.start()
            gate.set()
            outcomes = [results.get(timeout=15) for _ in workers]
            for worker in workers:
                worker.join(timeout=15)
                self.assertEqual(worker.exitcode, 0)
            self.assertCountEqual(outcomes, ["won", "lost"])
            with ResourceGovernor(root)._connection() as connection:
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM reservations").fetchone()[0], 1)

    def test_missing_expired_and_unbacked_tokens_are_refused_before_process(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            invocation = runner.RunnerInvocation(PROFILE, "test")
            context = runner.ExecutionContext(root, frozenset({"read_workspace"}), root / "logs")
            with mock.patch.object(runner.subprocess, "Popen") as popen:
                with self.assertRaises(PermissionError):
                    runner.start(invocation, context)
                expired = runner.AdmissionToken("missing", "adhoc:missing", PROFILE["id"],
                                                context.permissions, time.time() - 1)
                with self.assertRaises(PermissionError):
                    runner.start(invocation, runner.ExecutionContext(
                        root, context.permissions, root / "logs", expired, root / "governor.db"
                    ))
                popen.assert_not_called()
            self.assertFalse(hasattr(runner.AdmissionToken, "for_test"))
            self.assertFalse(hasattr(runner.AdmissionToken, "unbudgeted"))

    def test_real_admission_records_every_started_process(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            admitted = AdmittedRunner(root)
            context = runner.ExecutionContext(root, frozenset({"read_workspace"}), root / "logs")
            command = [sys.executable, "-c", "print('admitted')"]
            with mock.patch.object(runner, "_build_command", return_value=(command, os.environ.copy(), False)), \
                 mock.patch.object(runner, "_cli_version", return_value="local"):
                handle = admitted.start(runner.RunnerInvocation(PROFILE, "test"), context)
                handle.process.wait(timeout=5)
                result = admitted.poll(handle)
            self.assertEqual(result.final_output, "admitted")
            with admitted.governor._connection() as connection:
                reservation = connection.execute("SELECT id,state FROM reservations").fetchone()
                self.assertEqual(reservation["state"], "committed")
                started = connection.execute(
                    "SELECT COUNT(*) FROM metric_observations"
                    " WHERE reservation_id=? AND metric='process_started'",
                    (reservation["id"],),
                ).fetchone()[0]
                self.assertEqual(started, 1)

    def test_one_token_cannot_launch_two_processes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            admitted = AdmittedRunner(root)
            invocation = runner.RunnerInvocation(PROFILE, "test")
            context = admitted.prepare(
                invocation,
                runner.ExecutionContext(root, frozenset({"read_workspace"}), root / "logs"),
            )
            command = [sys.executable, "-c", "print('once')"]
            with mock.patch.object(runner, "_build_command", return_value=(command, os.environ.copy(), False)), \
                 mock.patch.object(runner, "_cli_version", return_value="local"):
                handle = admitted.start(invocation, context)
                with self.assertRaises(PermissionError):
                    runner.start(invocation, context)
                handle.process.wait(timeout=5)
                admitted.poll(handle)
            with admitted.governor._connection() as connection:
                self.assertEqual(connection.execute(
                    "SELECT COUNT(*) FROM metric_observations WHERE metric='process_started'"
                ).fetchone()[0], 1)
