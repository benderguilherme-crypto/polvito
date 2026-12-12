"""Époque de preuve par profil : l'historique reste, seul le calcul l'écarte.

Une observation antérieure à `options.evidence_since` de son profil reste en
base, mais n'entre plus dans les qualifications compilées ; son exclusion est
comptée et tracée. Sans époque, la compilation est exactement celle d'avant.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import hashlib
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest import mock

import potato
import runner
from admission import AdmittedRunner, _LiveLaunch
from performance import PerformanceSnapshot
from qualification import QualificationError, compile_qualifications, load_qualifications

EPOCH = "2026-09-30T16:41:58-03:00"          # = 2026-09-30T19:41:58Z
BEFORE = "2026-09-20T12:06:27.840400Z"
AFTER = "2026-10-01T08:00:00.000000Z"


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def _digest(records):
    hashes = sorted(hashlib.sha256(_canonical(row)).hexdigest() for row in records)
    return hashlib.sha256("\n".join(hashes).encode("ascii")).hexdigest()


def _obs(profile, status="completed", at=AFTER, **extra):
    return {"profile_id": profile, "technical_status": status,
            "error_code": None if status == "completed" else "process_exit_1",
            "exit_code": 0 if status == "completed" else 1, "duration_seconds": 1.0,
            "_at": at, **extra}


def _write(root, observations):
    with closing(sqlite3.connect(root / "governor.db")) as connection, connection:
        connection.execute(
            "CREATE TABLE provider_observations (id INTEGER PRIMARY KEY, provider_id TEXT, "
            "access_binding_id TEXT, observation_json TEXT, observed_at TEXT)")
        for item in observations:
            body = {key: value for key, value in item.items() if key != "_at"}
            connection.execute(
                "INSERT INTO provider_observations "
                "(provider_id,access_binding_id,observation_json,observed_at) VALUES (?,?,?,?)",
                ("claude", f"{item['profile_id']}:access", json.dumps(body), item["_at"]))


def _rows(root):
    with closing(sqlite3.connect(root / "governor.db")) as connection:
        return connection.execute(
            "SELECT id,observation_json,observed_at FROM provider_observations ORDER BY id"
        ).fetchall()


def _launch(payload, profile):
    return next(item for item in payload["qualifications"]
                if item["profile_id"] == profile and item["dimension"] == "technical")


HISTORY = (
    [_obs("old-launcher", "failed", BEFORE) for _ in range(110)]
    + [_obs("old-launcher", at=AFTER) for _ in range(5)]
    + [_obs("other", at=BEFORE) for _ in range(4)]
)


class EvidenceEpochTests(unittest.TestCase):
    def _compile(self, observations, epochs=None, name="out.json"):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        _write(root, observations)
        payload = compile_qualifications(root, output=root / name, evidence_since=epochs)
        return root, payload

    def test_observations_before_the_epoch_are_excluded_after_kept(self):
        _, payload = self._compile(HISTORY, {"old-launcher": EPOCH})
        launch = _launch(payload, "old-launcher")
        self.assertEqual((launch["success_count"], launch["sample_count"]), (5, 5))
        self.assertEqual(launch["success_rate"], 1.0)
        self.assertEqual(launch["evidence_since"], EPOCH)
        self.assertEqual(payload["excluded"]["before_epoch"], 110)
        role = next(item for item in payload["qualifications"]
                    if item["profile_id"] == "old-launcher" and item["dimension"] == "role")
        self.assertEqual(role["infra_failure_count"], 0)
        # Le profil sans époque garde tout son historique, même ancien.
        self.assertEqual(_launch(payload, "other")["sample_count"], 4)
        self.assertNotIn("evidence_since", _launch(payload, "other"))

    def test_the_exclusion_is_counted_and_traced_for_audit(self):
        _, payload = self._compile(HISTORY, {"old-launcher": EPOCH})
        excluded = [{key: value for key, value in item.items() if key != "_at"}
                    | {"provider_id": "claude", "access_binding_id": "old-launcher:access"}
                    for item in HISTORY[:110]]
        self.assertEqual(payload["epochs"], [{
            "profile_id": "old-launcher", "evidence_since": EPOCH,
            "excluded_record_count": 110, "excluded_digest": _digest(excluded),
            "kept_record_count": 5,
        }])
        # La source reste entière : son digest et son compte ne bougent pas.
        _, without = self._compile(HISTORY, None, "plain.json")
        self.assertEqual(payload["sources"], without["sources"])

    def test_history_is_never_erased(self):
        root, _ = self._compile(HISTORY, {"old-launcher": EPOCH})
        database = (root / "governor.db").read_bytes()
        before = _rows(root)
        compile_qualifications(root, output=root / "again.json",
                               evidence_since={"old-launcher": EPOCH})
        self.assertEqual(_rows(root), before)
        self.assertEqual(len(before), len(HISTORY))
        self.assertEqual((root / "governor.db").read_bytes(), database)

    def test_without_any_epoch_the_output_is_exactly_the_previous_one(self):
        root, plain = self._compile(HISTORY, None)
        empty = compile_qualifications(root, output=root / "empty.json", evidence_since={})
        self.assertEqual(plain, empty)
        self.assertEqual((root / "out.json").read_bytes(), (root / "empty.json").read_bytes())
        self.assertNotIn("before_epoch", plain["excluded"])
        self.assertNotIn("epochs", plain)
        # Une époque sur un autre profil ne change pas les mesures de celui-ci.
        _, dated = self._compile(HISTORY, {"old-launcher": EPOCH}, "dated.json")
        self.assertEqual(_launch(plain, "other"), _launch(dated, "other"))

    def test_old_and_new_observations_are_both_readable(self):
        observations = [
            _obs("p", at=AFTER),                                         # ancienne forme
            _obs("p", at=AFTER, model_requested="claude-opus-5-5",
                 model_served=["claude-opus-5-5[1m]"]),                  # nouvelle forme
            _obs("p", at=AFTER, model_requested="claude-opus-5-5"),      # servi inconnu
        ]
        root, payload = self._compile(observations, None)
        self.assertEqual(_launch(payload, "p")["sample_count"], 3)
        self.assertEqual(load_qualifications(root / "out.json"), payload)
        broken = [_obs("q", at=AFTER, model_served="not-a-list")]
        with self.assertRaises(QualificationError):
            self._compile(broken, None, "broken.json")

    def test_compilation_is_deterministic_and_order_independent(self):
        root, first = self._compile(HISTORY, {"old-launcher": EPOCH})
        again = compile_qualifications(root, output=root / "again.json",
                                       evidence_since={"old-launcher": EPOCH})
        self.assertEqual((root / "out.json").read_bytes(), (root / "again.json").read_bytes())
        _, shuffled = self._compile(list(reversed(HISTORY)), {"old-launcher": EPOCH}, "r.json")
        self.assertEqual(first, again)
        self.assertEqual(first, shuffled)

    def test_a_malformed_epoch_audit_is_a_qualification_error(self):
        root, payload = self._compile(HISTORY, {"old-launcher": EPOCH})
        for bad in (None, 3, {"profile_id": "x"}):
            broken = {**payload, "epochs": bad}
            path = root / "broken.json"
            path.write_bytes(_canonical(broken) + b"\n")
            with self.subTest(epochs=bad), self.assertRaises(QualificationError):
                load_qualifications(path)

    def test_an_epoch_without_time_zone_is_refused(self):
        with self.assertRaises(QualificationError):
            self._compile(HISTORY, {"old-launcher": "2026-09-30T16:41:58"})

    def test_selection_no_longer_sees_the_old_launcher_failures(self):
        _, plain = self._compile(HISTORY, None)
        _, dated = self._compile(HISTORY, {"old-launcher": EPOCH}, "dated.json")
        self.assertEqual(PerformanceSnapshot(plain).reliability("old-launcher")[0],
                         round(5 / 115, 6))
        self.assertEqual(PerformanceSnapshot(dated).reliability("old-launcher")[0], 1.0)

    def test_cli_compile_reads_the_epoch_from_the_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write(root, HISTORY)
            profiles = {"old-launcher": {"options": {"evidence_since": EPOCH}},
                        "other": {"options": {}}}
            with mock.patch.object(sys, "argv", [
                    "potato", "qualification", "compile", "--runtime-root", str(root),
                    "--output", str(root / "cli.json"), "--json"]), \
                    mock.patch.object(potato, "_active_profiles", return_value=profiles), \
                    redirect_stdout(io.StringIO()):
                potato.main()
            payload = json.loads((root / "cli.json").read_text())
        self.assertEqual(payload["excluded"]["before_epoch"], 110)
        self.assertEqual(payload["epochs"][0]["evidence_since"], EPOCH)

    def test_the_shipped_claude_epoch_is_the_commit_that_pinned_opus(self):
        options = potato.CONFIG["profiles"]["claude-default"]["options"]
        self.assertEqual(options["evidence_since"], EPOCH)
        for profile_id in ("codex-default", "grok-default", "claude-fable-5-1"):
            self.assertNotIn("evidence_since", potato.CONFIG["profiles"][profile_id]["options"])


class ObservationModelTests(unittest.TestCase):
    def _settle(self, result, model="claude-opus-5-5"):
        with tempfile.TemporaryDirectory() as directory:
            admitted = AdmittedRunner(Path(directory))
        governor = mock.Mock()
        admitted.governor = governor
        handle = object()
        admitted._live[id(handle)] = _LiveLaunch(
            "reservation", "claude-default", "claude", "claude-default:access", 0.0,
            "judge", model_requested=model)
        admitted._settle_if_finished(handle, result)
        return governor.observe_provider.call_args.args[2]

    def test_new_observations_record_the_requested_and_served_models(self):
        result = runner.RunnerResult("completed", "ok", 0, None, None,
                                     {"observed_models": ["claude-opus-5-5[1m]"]})
        observation = self._settle(result)
        self.assertEqual(observation["model_requested"], "claude-opus-5-5")
        self.assertEqual(observation["model_served"], ["claude-opus-5-5[1m]"])

    def test_unknown_models_are_simply_absent(self):
        result = runner.RunnerResult("failed", None, 1, "process_exit_1", None, {})
        observation = self._settle(result, model=None)
        self.assertNotIn("model_requested", observation)
        self.assertNotIn("model_served", observation)


if __name__ == "__main__":
    unittest.main()
