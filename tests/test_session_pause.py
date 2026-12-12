"""Pause depuis `potato session` : Ctrl+C pendant un lancement, réouverture, /status, /runs.

Le run lancé est exécuté par le vrai ordonnanceur avec un exécutant contrôlé ;
le Ctrl+C est le crochet que la session installe pendant le lancement.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import contextlib
import io
import os
import signal
import subprocess
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import run_pause
import session_bridge
from models import RunState
from program import ProgramCoordinator

try:
    import tests.test_session as base
    from tests.test_run_pause import GatedExecutor
except ImportError:
    import test_session as base
    from test_run_pause import GatedExecutor

POOL = base.POOL
git = base.git


class SessionPauseTests(base.SessionFixture, unittest.TestCase):
    def paused_launch(self, box):
        """Lanceur : vrai run, Ctrl+C simulé pendant la première tâche."""

        def launch(*, request, methodology, models, base_commit=None):
            spec = {"workflow": "program.v2c", "request": request,
                    "base_commit": git(self.repo, "rev-parse", "HEAD"),
                    "repository_path": str(self.repo),
                    "tasks": [{"id": step, "kind": "agent_readonly", "objective": step,
                               "depends_on": [previous] if previous else [],
                               "required": True}
                              for step, previous in (("explore", None),
                                                     ("synthesize", "explore"))]}
            run_id = self.store.create_program_run(spec, {}).id
            executor = box["executor"] = GatedExecutor(gates=["explore"])

            def press_ctrl_c():
                executor.wait_started("explore")
                box["settled"] = box["session"].interrupt()  # premier Ctrl+C
                executor.gates["explore"].set()

            thread = threading.Thread(target=press_ctrl_c)
            thread.start()
            ProgramCoordinator(self.store, runtime_root=self.root,
                               executor=executor).resume(run_id)
            thread.join(30)
            box["run_id"] = run_id
        return launch

    def test_ctrl_c_during_a_launch_pauses_and_survives_a_reopened_session(self):
        box = {}
        session = box["session"] = self.session(models=POOL, launcher=self.paused_launch(box))
        answer = self.ask(session, "/how comment fonctionne le moteur")
        answer += self.ask(session, "oui")
        run_id = box["run_id"]
        self.assertTrue(box["settled"])
        self.assertIn("(Ctrl+C) pause demandée pour le run", answer)
        self.assertIn(f"run {run_id[:8]} (how) : en pause", answer)
        self.assertIn("rien n'a été livré ni annulé", answer)
        self.assertEqual(box["executor"].calls, ["explore"])
        self.assertEqual(self.store.get_run(run_id).state, RunState.BLOCKED)
        self.assertEqual([event.event_type for event in self.store.list_events(run_id)
                          if event.event_type.startswith("run.pa")],
                         [run_pause.PAUSE_REQUESTED, run_pause.PAUSED])
        session.handle("/exit")
        session.store.close()

        reopened = self.session(models=POOL)  # terminal fermé puis rouvert
        start = len(self.output)
        reopened.banner()
        self.assertIn(f"Dernier run : {run_id[:8]} — en pause", "\n".join(self.output[start:]))
        self.assertIn("en pause", self.ask(reopened, "/runs"))
        printed = io.StringIO()
        reopened.control = session_bridge_control(self.root)
        with contextlib.redirect_stdout(printed):
            reopened.handle("/status")
        self.assertIn("pause: en pause", printed.getvalue())
        self.assertIn("reste : synthesize", printed.getvalue())
        reopened.control = lambda command, target: self.controls.append((command, target))
        self.ask(reopened, "/resume")
        self.assertEqual(self.controls, [("resume", run_id)])  # même chemin que `potato resume`

        resumed = GatedExecutor()
        ProgramCoordinator(self.store, runtime_root=self.root, executor=resumed).resume(run_id)
        self.assertEqual(resumed.calls, ["synthesize"])
        self.assertEqual(self.store.get_run(run_id).state, RunState.FINISHED)

    def test_slash_pause_without_an_executing_run_changes_nothing(self):
        session = self.bound_session(models=POOL)
        events = len(self.store.list_events(self.run_id))
        answer = self.ask(session, "/pause")
        self.assertIn("rien à mettre en pause", answer)
        self.assertEqual(len(self.store.list_events(self.run_id)), events)
        self.assertIn("/pause", self.ask(session, "/help"))
        self.assertIn("potato pause <run|mission>", self.ask(session, "/help"))


def session_bridge_control(runtime_root):
    def control(command, run_id):
        session_bridge.control(runtime_root, command, run_id)
    return control


class ChildSignalTests(unittest.TestCase):
    """Le premier Ctrl+C n'atteint que la session ; le second garde l'arrêt immédiat."""

    def test_first_ctrl_c_asks_for_a_pause_and_the_child_keeps_running(self):
        process = mock.Mock(pid=4321)
        process.wait.side_effect = [KeyboardInterrupt, 0]
        asked = []
        with mock.patch("session_bridge.subprocess.Popen", return_value=process) as popen:
            session_bridge.child(Path("/tmp"), ["how", "x"],
                                 lambda: asked.append(True) or True)
        self.assertEqual(asked, [True])
        options = popen.call_args.kwargs
        self.assertEqual((options["process_group"], options["stdin"]),
                         (0, subprocess.DEVNULL))
        process.terminate.assert_not_called()

    def test_second_ctrl_c_interrupts_the_child_group(self):
        process = mock.Mock(pid=4321)
        process.wait.side_effect = [KeyboardInterrupt, KeyboardInterrupt, 0, 0]
        process.poll.return_value = None
        with mock.patch("session_bridge.subprocess.Popen", return_value=process), \
                mock.patch("session_bridge.os.killpg") as killpg, \
                self.assertRaises(KeyboardInterrupt):
            session_bridge.child(Path("/tmp"), ["how", "x"], lambda: True)
        killpg.assert_called_once_with(4321, signal.SIGINT)
        process.terminate.assert_called_once()

    def test_ctrl_c_during_the_pause_request_never_orphans_the_child(self):
        process = mock.Mock(pid=4321)
        process.wait.side_effect = [KeyboardInterrupt, 0, 0]
        process.poll.return_value = None

        def interrupted_request():
            raise KeyboardInterrupt
        with mock.patch("session_bridge.subprocess.Popen", return_value=process), \
                mock.patch("session_bridge.os.killpg") as killpg, \
                self.assertRaises(KeyboardInterrupt):
            session_bridge.child(Path("/tmp"), ["how", "x"], interrupted_request)
        killpg.assert_called_once_with(4321, signal.SIGINT)
        process.terminate.assert_called_once()

    def test_closing_the_terminal_stops_the_isolated_child(self):
        process = mock.Mock(pid=4321)
        process.poll.return_value = None

        def hangup(timeout=None):
            if not process.wait.call_count - 1:
                os.kill(os.getpid(), signal.SIGHUP)
                time.sleep(1)
            return 0
        process.wait.side_effect = hangup
        with mock.patch("session_bridge.subprocess.Popen", return_value=process), \
                mock.patch("session_bridge.os.killpg") as killpg, \
                self.assertRaises(SystemExit):
            session_bridge.child(Path("/tmp"), ["how", "x"], lambda: True)
        killpg.assert_called_once_with(4321, signal.SIGINT)
        self.assertIs(signal.getsignal(signal.SIGHUP), signal.SIG_DFL)

    def test_pause_waits_for_the_run_to_exist(self):
        process = mock.Mock(pid=1)
        process.wait.side_effect = [KeyboardInterrupt, subprocess.TimeoutExpired("x", 1), 0]
        attempts = iter([False, True])
        with mock.patch("session_bridge.subprocess.Popen", return_value=process):
            session_bridge.child(Path("/tmp"), ["how", "x"], lambda: next(attempts))
        # Run pas encore exécuté : nouvel essai une seconde plus tard, puis attente normale.
        self.assertEqual([call.kwargs for call in process.wait.call_args_list],
                         [{}, {"timeout": 1}, {}])


if __name__ == "__main__":
    unittest.main()
