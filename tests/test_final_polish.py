"""Régressions locales des preuves, processus et espaces temporaires."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import potato
import runner
from admission import AdmittedRunner, CommandAdmission
from benchmark import _kill_process_group
from bounded_output import MAX_STREAM_BYTES, TRUNCATION_MARKER, read_bounded_stream
from models import ArtifactKind, VerificationKind, VerificationVerdict
from redaction import redact_sensitive
from routing import IntelligenceExecutor
from store import RelationshipIntegrityError, SQLiteStore
from verify import OfficialVerifier
from workspace import create_readonly_snapshot, reap_readonly_snapshots


class FinalPolishTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.admitted_runner = AdmittedRunner(self.root)
        version_probe = mock.patch("runner._cli_version", return_value="fake-cli")
        version_probe.start()
        self.addCleanup(version_probe.stop)

    def tearDown(self):
        self.temp.cleanup()

    def _local_runner(self, script):
        profile = potato.CONFIG["profiles"]["codex-default"]
        context = runner.ExecutionContext(self.root, frozenset({"read_workspace"}), self.root / "logs")
        with mock.patch("runner._build_command", return_value=([sys.executable, "-c", script], os.environ.copy(), False)):
            return self.admitted_runner.start(runner.RunnerInvocation(profile, "fake"), context)

    def _finished(self, handle):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            result = self.admitted_runner.poll(handle)
            if result.technical_status != "running":
                return result
            time.sleep(0.01)
        self.fail("local fake CLI did not finish")

    def test_large_streams_are_bounded_marked_utf8_and_redacted(self):
        secret = "fake-secret-value-123456789"
        script = (
            "import os,sys\n"
            "secret=os.environ['POTATO_TEST_SECRET']\n"
            f"sys.stdout.buffer.write(('é'+secret).encode()+b'a'*{MAX_STREAM_BYTES}+b'END')\n"
            f"sys.stderr.buffer.write(('é'+secret).encode()+b'b'*{MAX_STREAM_BYTES}+b'END')\n"
        )
        with mock.patch.dict(os.environ, {"POTATO_TEST_SECRET": secret}):
            result = self._finished(self._local_runner(script))
        stdout = (self.root / "logs" / "stdout.log").read_text()
        stderr = (self.root / "logs" / "stderr.log").read_text()
        for value in (stdout, stderr):
            self.assertIn(TRUNCATION_MARKER, value)
            self.assertIn("END", value)
            self.assertNotIn(secret, value)
            self.assertLess(len(value.encode()), MAX_STREAM_BYTES + 128)
        self.assertTrue(result.metadata["stdout_truncated"])
        self.assertTrue(result.metadata["stderr_truncated"])
        self.assertNotIn(secret, result.final_output)

    def test_utf8_cut_drops_only_incomplete_boundary_character(self):
        with tempfile.TemporaryFile(mode="w+b") as stream:
            stream.write(b"a" * 9 + "é".encode() + b"x" * 20)
            text, truncated = read_bounded_stream(stream, limit=20)
        self.assertTrue(truncated)
        self.assertNotIn("\ufffd", text)
        self.assertIn(TRUNCATION_MARKER, text)

    def test_small_output_unchanged(self):
        small = self._finished(self._local_runner("print('normal')"))
        self.assertEqual(small.final_output, "normal")
        self.assertFalse(small.metadata["stdout_truncated"])

    @unittest.skipUnless(os.name == "posix", "process groups require POSIX")
    def test_partial_stop_logs(self):
        ready = self.root / "ready"
        script = (
            "import pathlib,sys,time\n"
            "print('partial stdout',flush=True)\n"
            "print('partial stderr',file=sys.stderr,flush=True)\n"
            f"pathlib.Path({str(ready)!r}).write_text('ready')\n"
            "time.sleep(30)\n"
        )
        handle = self._local_runner(script)
        deadline = time.monotonic() + 3
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(ready.exists())
        runner.stop(handle, force=True)
        stopped = self._finished(handle)
        self.assertIn("partial stdout", handle.stdout_path.read_text())
        self.assertIn("partial stderr", handle.stderr_path.read_text())
        self.assertIsNone(stopped.final_output)

    @unittest.skipUnless(os.name == "posix", "process groups require POSIX")
    def test_unconfirmed_stop_keeps_partial_logs_without_final_answer(self):
        ready = self.root / "unconfirmed-ready"
        script = (
            "import pathlib,sys,time\n"
            "print('before stop',flush=True)\n"
            "print('stderr before stop',file=sys.stderr,flush=True)\n"
            f"pathlib.Path({str(ready)!r}).write_text('ready')\n"
            "time.sleep(30)\n"
        )
        handle = self._local_runner(script)
        try:
            deadline = time.monotonic() + 3
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(ready.exists())
            with mock.patch("runner.os.killpg", return_value=None):
                result = runner.stop(handle)
            self.assertEqual(result.technical_status, "running")
            self.assertIsNone(result.final_output)
            self.assertIn("before stop", handle.stdout_path.read_text())
            self.assertIn("stderr before stop", handle.stderr_path.read_text())
        finally:
            runner.stop(handle, force=True)
            self._finished(handle)

    @unittest.skipUnless(os.name == "posix", "snapshot leases require POSIX")
    def test_reaper_removes_only_dead_owned_roots(self):
        parent = self.root / "potato-readonly-executions"
        dead = parent / ("a" * 32)
        active = parent / ("b" * 32)
        source = self.root / "human-source"
        for root, pid in ((dead, 99999999), (active, os.getpid())):
            (root / "readonly" / "snapshot").mkdir(parents=True)
            (root / "leases").mkdir()
            (root / "leases" / "snapshot").touch()
            (root / "owner.json").write_text(json.dumps({"pid": pid, "lease_version": 1}))
        source.mkdir()
        (source / "keep.txt").write_text("human")
        self.assertEqual(reap_readonly_snapshots(parent), [dead.resolve()])
        self.assertFalse(dead.exists())
        self.assertTrue((active / "readonly" / "snapshot").exists())
        self.assertEqual((source / "keep.txt").read_text(), "human")

    @unittest.skipUnless(os.name == "posix", "snapshot leases require POSIX")
    def test_readonly_reaper_runs_when_executor_starts(self):
        parent = self.root / "potato-readonly-executions"
        dead = parent / ("c" * 32)
        (dead / "readonly" / "orphan").mkdir(parents=True)
        (dead / "leases").mkdir()
        (dead / "leases" / "orphan").touch()
        (dead / "owner.json").write_text(json.dumps({"pid": 99999999, "lease_version": 1}))
        with mock.patch("routing.tempfile.gettempdir", return_value=str(self.root)):
            executor = IntelligenceExecutor({}, runtime_root=self.root / "runtime")
        self.assertFalse(dead.exists())
        self.assertTrue((executor.readonly_root / "owner.json").is_file())

    def test_reaper_cleans_only_old_empty_legacy_roots(self):
        parent = self.root / "potato-readonly-executions"
        empty = parent / ("e" * 32)
        unknown = parent / ("f" * 32)
        (empty / "readonly").mkdir(parents=True)
        (unknown / "readonly" / "snapshot").mkdir(parents=True)
        old = time.time() - 7200
        os.utime(empty, (old, old))
        os.utime(unknown, (old, old))
        self.assertEqual(reap_readonly_snapshots(parent), [empty.resolve()])
        self.assertFalse(empty.exists())
        self.assertTrue((unknown / "readonly" / "snapshot").exists())

    def test_unreadable_legacy_root_does_not_block_other_roots_or_executor(self):
        parent = self.root / "potato-readonly-executions"
        unreadable = parent / ("1" * 32)
        orphan = parent / ("2" * 32)
        active = parent / ("3" * 32)
        stat_unreadable = parent / ("6" * 32)
        source = self.root / "human-source"
        (unreadable / "readonly" / "snapshot").mkdir(parents=True)
        (orphan / "readonly").mkdir(parents=True)
        (active / "readonly" / "snapshot").mkdir(parents=True)
        (stat_unreadable / "readonly" / "snapshot").mkdir(parents=True)
        (active / "owner.json").write_text(
            json.dumps({"pid": os.getpid(), "lease_version": 1})
        )
        source.mkdir()
        (source / "keep.txt").write_text("human")
        old = time.time() - 7200
        os.utime(orphan, (old, old))
        original_iterdir = Path.iterdir
        original_is_dir = Path.is_dir
        unreadable_path = unreadable.resolve()
        stat_unreadable_path = stat_unreadable.resolve()

        def guarded_iterdir(path):
            if path == unreadable_path:
                raise PermissionError("legacy root is unreadable")
            return original_iterdir(path)

        def guarded_is_dir(path):
            if path == stat_unreadable_path:
                raise PermissionError("legacy root cannot be stat-ed")
            return original_is_dir(path)

        with mock.patch.object(Path, "iterdir", guarded_iterdir), mock.patch.object(Path, "is_dir", guarded_is_dir):
            self.assertEqual(reap_readonly_snapshots(parent), [orphan.resolve()])
            self.assertEqual(reap_readonly_snapshots(parent), [])
            with mock.patch("routing.tempfile.gettempdir", return_value=str(self.root)):
                executor = IntelligenceExecutor({}, runtime_root=self.root / "runtime")

        self.assertTrue(unreadable.is_dir())
        self.assertTrue(stat_unreadable.is_dir())
        self.assertFalse(orphan.exists())
        self.assertTrue((active / "readonly" / "snapshot").is_dir())
        self.assertEqual((source / "keep.txt").read_text(), "human")
        self.assertTrue((executor.readonly_root / "owner.json").is_file())

    def test_failed_legacy_cleanup_keeps_root_and_reaps_the_next_one(self):
        parent = self.root / "potato-readonly-executions"
        blocked = parent / ("4" * 32)
        orphan = parent / ("5" * 32)
        for root in (blocked, orphan):
            (root / "readonly").mkdir(parents=True)
            old = time.time() - 7200
            os.utime(root, (old, old))
        original_rmtree = shutil.rmtree
        blocked_path = blocked.resolve()

        def guarded_rmtree(path, *args, **kwargs):
            if path == blocked_path:
                raise PermissionError("legacy cleanup denied")
            return original_rmtree(path, *args, **kwargs)

        with mock.patch("workspace.shutil.rmtree", side_effect=guarded_rmtree):
            self.assertEqual(reap_readonly_snapshots(parent), [orphan.resolve()])
            self.assertEqual(reap_readonly_snapshots(parent), [])
        self.assertTrue(blocked.is_dir())
        self.assertFalse(orphan.exists())

    @unittest.skipUnless(os.name == "posix", "snapshot leases require POSIX")
    def test_dead_parent_does_not_reap_snapshot_used_by_live_cli(self):
        source = self.root / "source"
        source.mkdir()
        (source / "keep.txt").write_text("human")
        root = self.root / "potato-readonly-executions" / ("d" * 32)
        root.mkdir(parents=True)
        (root / "owner.json").write_text(json.dumps({"pid": 99999999, "lease_version": 1}))
        snapshot = create_readonly_snapshot(source, root, execution_id="active-cli")
        ready = self.root / "cli-ready"
        script = f"import pathlib,time; pathlib.Path({str(ready)!r}).write_text('ready'); time.sleep(30)"
        profile = potato.CONFIG["profiles"]["codex-default"]
        context = runner.ExecutionContext(snapshot, frozenset({"read_workspace"}), self.root / "lease-logs")
        with mock.patch("runner._build_command", return_value=([sys.executable, "-c", script], os.environ.copy(), False)):
            handle = self.admitted_runner.start(runner.RunnerInvocation(profile, "fake"), context)
        try:
            deadline = time.monotonic() + 3
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(ready.exists())
            self.assertEqual(reap_readonly_snapshots(root.parent), [])
            self.assertTrue(snapshot.is_dir())
        finally:
            runner.stop(handle, force=True)
            self._finished(handle)
        self.assertEqual(reap_readonly_snapshots(root.parent), [root.resolve()])
        self.assertTrue((source / "keep.txt").is_file())

    def test_secret_name_matching_is_specific(self):
        secret = "fake-sensitive-value-123456"
        for name in ("MY_AUTH_TOKEN", "AUTHORIZATION", "POTATO_API_KEY"):
            self.assertEqual(redact_sensitive(secret, {name: secret}), "[REDACTED]")
        for name in ("SSH_AUTH_SOCK", "AUTHOR", "GIT_AUTHOR_NAME", "AUTHORITY"):
            self.assertEqual(redact_sensitive(secret, {name: secret}), secret)
        self.assertEqual(redact_sensitive("abc", {"MY_AUTH_TOKEN": "abc"}), "abc")
        self.assertIsNone(redact_sensitive(None, {"TOKEN": secret}))

    def test_missing_canonical_artifact_is_not_recorded(self):
        with SQLiteStore(self.root / "store.db") as store:
            run = store.create_run({"request": "local"}, {})
            with self.assertRaisesRegex(RelationshipIntegrityError, "file is missing"):
                store.record_artifact(run.id, ArtifactKind.REPORT, str(self.root / "absent.json"))
            self.assertEqual(store.list_artifacts(run.id), [])

    def test_verification_details_and_evidence_are_redacted_before_persistence(self):
        secret = "fake-verification-secret-123456"
        with mock.patch.dict(os.environ, {"POTATO_TEST_SECRET": secret}):
            with SQLiteStore(self.root / "verify.db") as store:
                run = store.create_run({"request": "local"}, {})
                task = store.list_tasks(run.id)[0]
                attempt = store.create_attempt(task.id)
                verification = store.record_verification(
                    run.id, VerificationKind.COMMAND, VerificationVerdict.FAILED,
                    task_id=task.id, attempt_id=attempt.id,
                    details={"error": f"failed with {secret}"},
                )
                evidence = OfficialVerifier(store, self.root / "runtime")._write_evidence(
                    run.id, task.id, attempt.id, "check", {"id": "fake"},
                    verification, f"stdout {secret} stderr {secret}",
                )
                self.assertNotIn(secret, json.dumps(store.get_verification(verification.id).details))
                self.assertNotIn(secret, Path(evidence.location).read_text())
                self.assertIn("[REDACTED]", Path(evidence.location).read_text())
                outcome = OfficialVerifier(
                    store, self.root / "runtime",
                    command_admission=CommandAdmission(self.root / "runtime"),
                )._run_recipes(
                    run.id, task.id, attempt.id, self.root, "check",
                    [{"id": "secret-output", "command": [sys.executable, "-c", f"print({secret!r})"],
                      "expect": "success", "required_output": secret}],
                )
                self.assertEqual(outcome.status, "passed")
                self.assertNotIn(secret, json.dumps(outcome.verifications[0].details))
                self.assertNotIn(secret, Path(outcome.evidence[0].location).read_text())

    def test_official_timeout_keeps_partial_evidence(self):
        with SQLiteStore(self.root / "timeout.db") as store:
            run = store.create_run({"request": "local"}, {})
            task = store.list_tasks(run.id)[0]
            attempt = store.create_attempt(task.id)
            outcome = OfficialVerifier(
                store, self.root / "runtime",
                command_admission=CommandAdmission(self.root / "runtime"),
            )._run_recipes(
                run.id, task.id, attempt.id, self.root, "check",
                [{"id": "slow", "command": [sys.executable, "-c",
                  "import sys,time; print('partial proof',flush=True); "
                  "print('partial error',file=sys.stderr,flush=True); time.sleep(30)"],
                  "expect": "success", "timeout_seconds": 0.2}],
            )
            self.assertEqual(outcome.status, "blocked")
            proof = Path(outcome.evidence[0].location).read_text()
            self.assertIn("partial proof", proof)
            self.assertIn("partial error", proof)

    @unittest.skipUnless(os.name == "posix", "process groups require POSIX")
    def test_sigkill_not_sent_after_sigterm_exits(self):
        process = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            start_new_session=True,
        )
        real_killpg = os.killpg
        signals = []

        def recorded_killpg(pgid, sig):
            signals.append(sig)
            return real_killpg(pgid, sig)

        with mock.patch("benchmark.os.killpg", side_effect=recorded_killpg):
            _kill_process_group(process)
        self.assertIn(signal.SIGTERM, signals)
        self.assertNotIn(signal.SIGKILL, signals)
        self.assertIsNotNone(process.poll())
