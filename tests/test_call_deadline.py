"""Délai d'un appel fournisseur compté aussi en temps réel (incident inv-v3a, 20 oct. 2026).

L'écran rabattu a mis la machine en veille deux minutes après le lancement d'une
vérification Grok : le temps monotone (qui s'arrête pendant la veille sur macOS) n'a
compté que 351 s, le délai de 600 s n'a jamais expiré, et Potato a attendu 2 h 35 un
client qui se reconnectait à chaque réveil de maintenance.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import runner
from admission import AdmittedRunner
from models import AttemptState
from routing import RunnerAgentBackend
from runner import RunnerResult
from runtime import WriterRuntime, WriterTimeoutError
from store import SQLiteStore

PROFILE = {
    "id": "local-test", "adapter": "codex", "model": "local", "family": "test",
    "auth_ref": "local-test", "options": {},
    "capabilities": {"read_workspace": "validated"},
}


class SleepingHost:
    """Horloges d'une machine en veille : le temps éveillé est figé, le temps réel avance."""

    def __init__(self, wall_step=100.0, awake_step=0.0):
        self.awake, self.wall = 1000.0, 1_792_549_128.0
        self.wall_step, self.awake_step = wall_step, awake_step

    def awake_clock(self):
        self.awake += self.awake_step
        return self.awake

    def wall_clock(self):
        self.wall += self.wall_step
        return self.wall

    def patch(self):
        return mock.patch.multiple(runner, awake_clock=self.awake_clock,
                                   wall_clock=self.wall_clock)


class StuckRunner:
    """Fournisseur bloqué : tourne tant qu'on ne l'arrête pas ; finit seul, tard."""

    def __init__(self, finish_after=400, stoppable=True):
        self.polls, self.stops = 0, []
        self.finish_after, self.stoppable, self.stopped = finish_after, stoppable, False

    def start(self, invocation, execution_context):
        return object()

    def poll(self, handle):
        self.polls += 1
        if self.stopped:
            return RunnerResult("failed", None, -15, "process_exit_-15", None, {})
        if self.polls >= self.finish_after:
            return RunnerResult("completed", '{"verdict": "passed"}', 0, None, None, {})
        return RunnerResult("running", None, None, None, None, {})

    def stop(self, handle, force=False):
        self.stops.append(force)
        if self.stoppable or force:
            self.stopped = True
        return self.poll(handle)


class CallDeadlineTests(unittest.TestCase):
    def test_a_suspended_host_expires_the_deadline_with_its_cause(self):
        host = SleepingHost(wall_step=100.0)
        with host.patch():
            deadline = runner.CallDeadline(600)
            self.assertFalse(deadline.expired())
            for _ in range(5):
                deadline.expired()
            self.assertTrue(deadline.expired())
            details = deadline.details()
        self.assertEqual(details["timeout_cause"], "host_suspended")
        self.assertEqual(details["awake_seconds"], 0.0)
        self.assertGreaterEqual(details["wall_seconds"], 600)

    def test_an_awake_slow_call_keeps_the_ordinary_timeout(self):
        host = SleepingHost(wall_step=50.0, awake_step=50.0)
        with host.patch():
            deadline = runner.CallDeadline(600)
            while not deadline.expired():
                pass
            self.assertEqual(deadline.details()["timeout_cause"], "timeout")


class AgentBackendDeadlineTests(unittest.TestCase):
    def test_a_stuck_provider_on_a_sleeping_host_is_stopped_not_awaited(self):
        stuck = StuckRunner()
        backend = RunnerAgentBackend(runner_backend=stuck, timeout_seconds=600)
        with SleepingHost().patch(), mock.patch("time.sleep"):
            result = backend.execute(PROFILE, "verify", Path("."))
        # Arrêté par SIGTERM, jamais attendu jusqu'à sa fin tardive.
        self.assertEqual(stuck.stops, [False])
        self.assertLess(stuck.polls, stuck.finish_after)
        self.assertEqual(result.technical_status, "failed")
        self.assertEqual(result.error_code, "timeout")
        self.assertIsNone(result.final_output)  # jamais un verdict, ni APPROVED ni refus métier
        self.assertEqual(result.metadata["timeout_cause"], "host_suspended")
        self.assertEqual(result.metadata["retry_count"], 0)  # un délai dépassé ne relance rien

    def test_a_provider_that_ignores_sigterm_is_killed(self):
        stuck = StuckRunner(stoppable=False)
        backend = RunnerAgentBackend(runner_backend=stuck, timeout_seconds=600)
        backend.stop_grace_seconds = 0
        with SleepingHost().patch(), mock.patch("time.sleep"):
            result = backend.execute(PROFILE, "verify", Path("."))
        self.assertEqual(stuck.stops, [False, True])
        self.assertEqual(result.error_code, "timeout")

    def test_a_slow_but_awake_provider_is_not_interrupted(self):
        slow = StuckRunner(finish_after=8)
        backend = RunnerAgentBackend(runner_backend=slow, timeout_seconds=600)
        # 8 interrogations de 70 s chacune : 560 s, sous le délai.
        host = SleepingHost(wall_step=70.0, awake_step=70.0)
        with host.patch(), mock.patch("time.sleep"):
            result = backend.execute(PROFILE, "verify", Path("."))
        self.assertEqual(slow.stops, [])
        self.assertEqual(result.technical_status, "completed")

    def test_governed_timeout_kills_the_process_group_and_keeps_the_ledger(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pid_file = root / "grandchild.pid"
            admitted = AdmittedRunner(root)
            # Le client lance un sous-processus puis attend : comme un CLI qui se reconnecte.
            script = ("import subprocess, sys, time\n"
                      f"child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)'])\n"
                      f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
                      "time.sleep(300)\n")
            command = [sys.executable, "-c", script]
            backend = RunnerAgentBackend(runner_backend=admitted, timeout_seconds=600,
                                         log_root=root / "logs")
            host = SleepingHost(wall_step=0.0)
            real_wall = host.wall_clock

            def wall_after_grandchild():
                # La veille commence une fois le petit-enfant lancé.
                if pid_file.exists() and pid_file.read_text():
                    host.wall_step = 200.0
                return real_wall()

            # Commande locale simulée : le confinement des lectures (testé à part
            # dans test_source_confinement) ne s'applique pas à ce faux client.
            with mock.patch.object(runner, "_build_command",
                                   return_value=(command, os.environ.copy(), False)), \
                    mock.patch("source_confinement.confine_readonly",
                               side_effect=lambda command, *_: command), \
                    mock.patch.object(runner, "_cli_version", return_value="local"), \
                    mock.patch.multiple(runner, awake_clock=host.awake_clock,
                                        wall_clock=wall_after_grandchild):
                result = backend.execute(PROFILE, "verify", root)
            self.assertEqual(result.error_code, "timeout")
            self.assertEqual(result.metadata["timeout_cause"], "host_suspended")
            grandchild = int(pid_file.read_text())
            gone = time.monotonic() + 5
            while time.monotonic() < gone:
                try:
                    os.kill(grandchild, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.05)
            else:
                os.kill(grandchild, signal.SIGKILL)
                self.fail("processus orphelin après l'arrêt sur délai")
            with admitted.governor._connection() as connection:
                reservations = connection.execute(
                    "SELECT state FROM reservations").fetchall()
                rows = connection.execute(
                    "SELECT observation_json FROM provider_observations").fetchall()
            # La réservation reste comptée (consommée), une seule fois ; l'échec est technique.
            self.assertEqual([row["state"] for row in reservations], ["committed"])
            self.assertEqual(len(rows), 1)
            self.assertEqual(json.loads(rows[0]["observation_json"])["technical_status"], "failed")


class SlowWriter(StuckRunner):
    """Rédacteur qui écrirait un changement s'il était attendu jusqu'au bout."""

    def describe(self, profile):
        return {"adapter": profile["adapter"]}

    def start(self, invocation, execution_context):
        self.workspace = execution_context.workspace
        return object()

    def poll(self, handle):
        result = super().poll(handle)
        if result.technical_status == "completed":
            (self.workspace / "app.py").write_text("print('late')\n")
        return result


class WriterDeadlineTests(unittest.TestCase):
    def test_a_writer_on_a_sleeping_host_times_out_with_its_cause(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            source.mkdir()
            for args in (("init", "-q"), ("config", "user.name", "Test User"),
                         ("config", "user.email", "user@example.test")):
                subprocess.run(["git", "-C", str(source), *args], check=True)
            (source / "app.py").write_text("print('base')\n")
            subprocess.run(["git", "-C", str(source), "add", "app.py"], check=True)
            subprocess.run(["git", "-C", str(source), "commit", "-q", "-m", "initial"], check=True)
            base = subprocess.run(["git", "-C", str(source), "rev-parse", "HEAD"], check=True,
                                  capture_output=True, text=True).stdout.strip()
            profile = {"id": "codex-writer", "adapter": "codex", "model": "fake",
                       "family": "openai", "auth_ref": "test", "options": {},
                       "capabilities": {"read_workspace": "validated",
                                        "write_isolated_workspace": "validated",
                                        "execute_commands": "validated",
                                        "structured_output": "untested",
                                        "write_code": "validated", "review": "untested",
                                        "judge": "untested"}}
            with SQLiteStore(root / "runtime.db") as store:
                run = store.create_run({"request": "write"}, {})
                task = store.list_tasks(run.id)[1]
                writer = SlowWriter()
                runtime = WriterRuntime(store=store, profiles={profile["id"]: profile},
                                        runtime_root=root / "potato", runner_backend=writer,
                                        poll_interval=0, stop_confirmation_timeout=0.1)
                with SleepingHost().patch(), self.assertRaises(WriterTimeoutError):
                    runtime.run_writer(run_id=run.id, task_id=task.id,
                                       profile_id=profile["id"], prompt="write",
                                       source_repo=source, base_commit=base,
                                       change_scope=["app.py"], timeout_seconds=600)
                self.assertEqual(writer.stops[:1], [False])
                self.assertEqual(store.list_artifacts(run.id), [])
                events = [e for e in store.list_events(run.id) if e.event_type == "writer.timed_out"]
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0].payload["timeout_cause"], "host_suspended")
                attempt = store.get_latest_attempt(task.id)
                self.assertEqual(attempt.state, AttemptState.INTERRUPTED)
            self.assertEqual((source / "app.py").read_text(), "print('base')\n")


if __name__ == "__main__":
    unittest.main()
