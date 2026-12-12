"""Essai A/B par run : lecture fixée, instantané figé, runtime isolé, plan contrôlé.

Aucun modèle n'est appelé : les commandes réelles sont jouées jusqu'à la
frontière d'exécution (harnais `Contract`), et le contrôle du plan exécuté
relit un vrai magasin de run construit à la main. Profils fictifs uniquement.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import copy
import hashlib
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import potato
from model_selection import shadow_role_plan
from models import ArtifactKind, AttemptState
from performance import PerformanceSnapshot
from qualification import _canonical
from selection_trial import (
    SPEC_FIELD, TrialError, compare_arms, executed_plan, file_sha256, load_trial,
    recorded_plan_problems,
)
from store import SQLiteStore
from test_interactive_provider_flow import ARCHITECTURE, Contract, profiles
from test_selection_calibration import outcome

ROOT = Path(__file__).resolve().parent.parent
POOL = "alpha,beta,gamma"


def write_snapshot(path, entries):
    payload = {
        "schema": "potato.qualifications.v1", "min_samples": 3, "excluded": {},
        "sources": {name: {"record_count": 0, "digest": "0" * 64}
                    for name in ("benchmark_results", "provider_observations")},
        "qualifications": list(entries),
    }
    Path(path).write_bytes(_canonical(payload) + b"\n")
    return file_sha256(path)


def optional_sha256(path):
    """Empreinte d'un fichier, ou None s'il n'existe pas (création comme modification détectées)."""

    return file_sha256(path) if Path(path).exists() else None


def discriminating(path):
    # Trois défaites Arena pour « beta » : la lecture actuelle le condamne,
    # la lecture calibrée non (3/3 contre 0/3 n'est pas significatif).
    return write_snapshot(path, [
        outcome("alpha", "architect_candidate", wins=3),
        outcome("beta", "architect_candidate", losses=3),
        outcome("gamma", "architect_candidate", wins=2, losses=1),
    ])


def tree_digest(root):
    digest = hashlib.sha256()
    for path in sorted(Path(root).rglob("*")):
        if path.is_file():
            digest.update(str(path.relative_to(root)).encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()


class LoadTrialTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.snapshot = self.dir / "frozen.json"
        self.sha = discriminating(self.snapshot)
        self.active = self.dir / "active-runtime"
        self.active_snapshot = self.dir / "active-qualifications.json"

    def load(self, reading="calibrated", snapshot=None, sha=None, runtime="trial"):
        return load_trial(
            reading, self.snapshot if snapshot is None else snapshot,
            self.sha if sha is None else sha,
            runtime_root=None if runtime is None else self.dir / runtime,
            active_runtime=self.active, active_snapshot=self.active_snapshot)

    def test_a_valid_trial_pins_the_snapshot_and_its_reading(self):
        trial = self.load()
        self.assertEqual(trial.snapshot.id, PerformanceSnapshot.load(self.snapshot).id)
        self.assertTrue(trial.policy("quality_first").calibrated)
        current = self.load("current")
        self.assertFalse(current.policy("quality_first").calibrated)
        self.assertEqual(current.policy("balanced").name, "balanced")

    def test_absent_invalid_or_modified_snapshots_are_refused(self):
        with self.assertRaisesRegex(TrialError, "absent"):
            self.load(snapshot=self.dir / "missing.json")
        broken = self.dir / "broken.json"
        broken.write_text("{not json")
        with self.assertRaisesRegex(TrialError, "invalide"):
            self.load(snapshot=broken, sha=file_sha256(broken))
        with self.assertRaisesRegex(TrialError, "modifié"):
            self.load(sha="0" * 64)
        with self.assertRaisesRegex(TrialError, "64 caractères"):
            self.load(sha="abc")
        with self.assertRaisesRegex(TrialError, "exige"):
            load_trial("calibrated", None, None, runtime_root=self.dir / "trial",
                       active_runtime=self.active, active_snapshot=self.active_snapshot)
        with self.assertRaisesRegex(TrialError, "lecture inconnue"):
            self.load("bold")

    def test_the_active_runtime_and_snapshot_are_refused(self):
        with self.assertRaisesRegex(TrialError, "exige un --runtime-root"):
            self.load(runtime=None)
        for runtime in ("active-runtime", "active-runtime/inner"):
            with self.assertRaisesRegex(TrialError, "recouvre"):
                self.load(runtime=runtime)
        self.active_snapshot.write_bytes(self.snapshot.read_bytes())
        with self.assertRaisesRegex(TrialError, "pas figé"):
            self.load(snapshot=self.active_snapshot)

    def test_a_snapshot_changed_after_loading_is_detected(self):
        trial = self.load()
        self.assertTrue(trial.still_pinned())
        write_snapshot(self.snapshot, [outcome("beta", "architect_candidate", wins=9)])
        self.assertFalse(trial.still_pinned())
        # La mesure lue par le run reste celle chargée : rien ne change en silence.
        self.assertEqual(trial.snapshot.entry("beta", "outcome", "architect_candidate")
                         ["success_count"], 0)


class ExecutedPlanTests(unittest.TestCase):
    ASSIGNMENT = {"methodology": "arena", "producers": ["alpha", "gamma"],
                  "candidates": ["alpha", "gamma"], "judge": "beta",
                  "synthesizer": "gamma", "verifier": "alpha", "writer": None}

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.store = SQLiteStore(self.dir / "runtime.db")
        self.addCleanup(self.store.close)
        trial = {"schema": "potato.selection_trial.v1", "reading": "calibrated",
                 "role_plans": {"arena": {"assignment": dict(self.ASSIGNMENT),
                                          "decisions": []}}}
        self.spec = {"workflow": "bugfix.v1", SPEC_FIELD: trial,
                     "tasks": [{"routing_plan": {"role_assignment": dict(self.ASSIGNMENT),
                                                 "selection_evidence": [{"role": "arena"}]}}]}
        self.run = self.store.create_run(self.spec, {})
        self.tasks = list(self.store.list_tasks(self.run.id))
        self.count = 0

    def artifact(self, profile_id, role, *, model=None, served=()):
        self.count += 1
        location = self.dir / f"report-{self.count}"
        location.write_text(role)
        task = self.tasks[(self.count - 1) % len(self.tasks)]
        for previous in self.store.list_attempts(task.id):  # une tentative ouverte par tâche
            if previous.state is AttemptState.CREATED:
                self.store.set_attempt_state(previous.id, AttemptState.RUNNING)
                previous = self.store.get_attempt(previous.id)
            if previous.state is AttemptState.RUNNING:
                self.store.set_attempt_state(previous.id, AttemptState.COMPLETED)
        attempt = self.store.create_attempt(task.id)
        return self.store.record_artifact(
            self.run.id, ArtifactKind.REPORT, str(location), task_id=task.id,
            attempt_id=attempt.id, metadata={
                "profile_id": profile_id, "multi_agent_role": role,
                "model": model or f"model-{profile_id}",
                "observed_models": list(served) or [model or f"model-{profile_id}"]})

    def test_a_conforming_run_traces_profiles_models_and_decisions(self):
        for profile_id, role in (("alpha", "arena_candidate"), ("gamma", "arena_candidate"),
                                 ("beta", "arena_judge"), ("gamma", "arena_synthesizer"),
                                 ("alpha", "final_verifier")):
            self.artifact(profile_id, role)
        report = executed_plan(self.store, self.run.id)
        self.assertEqual(report["problems"], [])
        self.assertEqual(report["role_assignment"], self.ASSIGNMENT)
        self.assertEqual(report["selection"], [{"role": "arena"}])
        self.assertIn(("arena_judge", "beta", "model-beta", ("model-beta",)), {
            (item["role"], item["profile_id"], item["model_requested"],
             tuple(item["models_served"])) for item in report["executed"]})

    def test_the_run_check_records_its_verdict_and_stops_on_a_violation(self):
        snapshot = self.dir / "frozen.json"
        sha = discriminating(snapshot)
        trial = load_trial("calibrated", snapshot, sha, runtime_root=self.dir / "trial",
                           active_runtime=self.dir / "active",
                           active_snapshot=self.dir / "none.json")
        previous = potato._SELECTION_TRIAL
        potato._SELECTION_TRIAL = trial
        self.addCleanup(setattr, potato, "_SELECTION_TRIAL", previous)
        self.artifact("alpha", "arena_candidate")
        with redirect_stdout(io.StringIO()) as output:
            potato._check_selection_trial(self.store, self.run.id)
        self.assertIn("plan exécuté conforme", output.getvalue())
        self.artifact("gamma", "arena_judge")
        with redirect_stderr(io.StringIO()) as errors, self.assertRaises(SystemExit):
            potato._check_selection_trial(self.store, self.run.id)
        self.assertIn("ESSAI INVALIDE", errors.getvalue())
        checks = [event.payload for event in self.store.list_events(self.run.id)
                  if event.event_type == "selection_trial.checked"]
        self.assertEqual([bool(item["problems"]) for item in checks], [False, True])
        # Un instantané modifié pendant le run invalide aussi l'essai.
        write_snapshot(snapshot, [])
        with redirect_stderr(io.StringIO()) as errors, self.assertRaises(SystemExit):
            potato._check_selection_trial(self.store, self.run.id)
        self.assertIn("instantané épinglé a changé", errors.getvalue())

    def test_a_profile_outside_its_planned_role_fails_explicitly(self):
        self.artifact("alpha", "arena_judge")
        problems = executed_plan(self.store, self.run.id)["problems"]
        self.assertTrue(any("arena_judge exécuté par alpha" in item for item in problems))

    def test_a_substituted_model_fails_explicitly(self):
        self.artifact("alpha", "arena_candidate", model="m-requested", served=["m-other"])
        problems = executed_plan(self.store, self.run.id)["problems"]
        self.assertTrue(any("modèle servi" in item for item in problems))

    def test_the_recorded_plan_must_be_the_selector_plan(self):
        self.assertEqual(recorded_plan_problems(self.spec), [])
        other = copy.deepcopy(self.spec)
        other["tasks"][0]["routing_plan"]["role_assignment"]["judge"] = "alpha"
        self.assertTrue(recorded_plan_problems(other))
        missing = {key: value for key, value in self.spec.items() if key != SPEC_FIELD}
        self.assertTrue(recorded_plan_problems(missing))
        run = self.store.create_run({**missing}, {})
        self.assertIn("run sans preuve d'essai de sélection",
                      executed_plan(self.store, run.id)["problems"])


class CompareArmsTests(unittest.TestCase):
    BASE = {"snapshot_file_sha256": "s", "snapshot_id": "i", "profiles_digest": "p",
            "governor_digest": "g"}

    def test_comparable_arms_and_each_invalidating_difference(self):
        first = {**self.BASE, "reading": "current", "runtime_root": "/a"}
        second = {**self.BASE, "reading": "calibrated", "runtime_root": "/b"}
        self.assertEqual(compare_arms(first, second), [])
        for name in self.BASE:
            self.assertTrue(compare_arms(first, {**second, name: "x"}))
        self.assertTrue(compare_arms(first, {**second, "runtime_root": "/a"}))
        self.assertTrue(compare_arms(first, {**second, "reading": "current"}))


class TrialCommandTests(Contract):
    """Commande réelle jusqu'à l'exécution ; aucun runner, aucun modèle."""

    interactive = False

    def setUp(self):
        super().setUp()
        self.dir = self.runtime.parent
        self.active = self.dir / "active-runtime"
        self.active.mkdir()
        (self.active / "governor.db").write_bytes(b"active measurements")
        env = mock.patch.dict(os.environ, {"POTATO_RUNTIME_ROOT": str(self.active)})
        env.start()
        self.addCleanup(env.stop)
        self.snapshot = self.dir / "frozen.json"
        self.sha = discriminating(self.snapshot)
        # Le fichier de qualifications est absent de l'export public : son absence
        # (None) doit alors rester une absence, comme son contenu doit rester intact.
        self.qualifications = optional_sha256(ROOT / "qualifications.json")
        self.router = file_sha256(ROOT / "router.json")

    def capture(self, request, decision, plan, *args, **kwargs):
        trial = potato._SELECTION_TRIAL
        spec = {"tasks": [{"routing_plan": plan.as_dict()}]}
        evidence = potato._selection_trial_evidence(kwargs.get("runtime_root") or args[1]) \
            if trial is not None else {}
        self.executed.append({
            "plan": plan, "trial": trial, "spec": {**spec, **evidence},
            "snapshot_id": potato._performance_snapshot().id,
            "policy": potato._selection_settings()[0],
            "profiles": copy.deepcopy(potato._active_profiles()),
        })
        return {"status": "captured"}

    def arm(self, reading, runtime, *extra):
        self.runtime = self.dir / runtime
        flags = ["--models", POOL, "--selection-reading", reading,
                 "--selection-snapshot", str(self.snapshot),
                 "--selection-snapshot-sha256", self.sha, *extra]
        self.run_command("arena", ARCHITECTURE, *flags)
        return self.executed[-1]

    def test_each_arm_uses_its_reading_on_the_same_frozen_snapshot(self):
        first = self.arm("current", "arm-a")
        second = self.arm("calibrated", "arm-b")
        frozen = PerformanceSnapshot.load(self.snapshot).id
        self.assertEqual(first["snapshot_id"], frozen)
        self.assertEqual(second["snapshot_id"], frozen)
        self.assertFalse(first["policy"].calibrated)
        self.assertTrue(second["policy"].calibrated)
        # Le plan exécuté de chaque bras est celui que le moteur calcule pour cette
        # lecture — et ici, les deux lectures choisissent réellement autrement.
        expected = shadow_role_plan(POOL.split(","), profiles(), task_type="architecture",
                                    methodology="arena", snapshot=PerformanceSnapshot.load(
                                        self.snapshot))
        self.assertEqual(first["plan"].role_assignment, expected["active"])
        self.assertEqual(second["plan"].role_assignment, expected["shadow"])
        self.assertNotEqual(expected["active"], expected["shadow"])
        a, b = (item["spec"][SPEC_FIELD] for item in (first, second))
        self.assertEqual(compare_arms(a, b), [])
        for item in (first, second):
            self.assertEqual(recorded_plan_problems(item["spec"]), [])
        decisions = b["role_plans"]["arena"]["decisions"]
        self.assertTrue(decisions and all(item["snapshot_id"] == frozen for item in decisions))
        # Run explicitement autorisé : la lecture calibrée n'y est plus « shadow ».
        self.assertTrue(any("reading=calibrated(run)" in item["rationale"][0]
                            for item in decisions))
        self.assertFalse(any("calibrated(shadow)" in line for item in decisions
                             for line in item["rationale"]))
        self.assertFalse(any("calibrated" in line for item in
                             a["role_plans"]["arena"]["decisions"]
                             for line in item["rationale"]))
        self.assertEqual(first["profiles"], second["profiles"])

    def test_trials_never_touch_active_data(self):
        before = tree_digest(self.active)
        self.arm("current", "arm-a")
        self.arm("calibrated", "arm-b")
        self.assertEqual(tree_digest(self.active), before)
        self.assertEqual(optional_sha256(ROOT / "qualifications.json"), self.qualifications)
        self.assertEqual(file_sha256(ROOT / "router.json"), self.router)
        self.assertEqual(file_sha256(self.snapshot), self.sha)

    def test_refusals_happen_before_any_model_call(self):
        cases = [
            ("calibrated", "arm-b", ["--selection-snapshot-sha256", "0" * 64]),
            ("calibrated", "active-runtime/inner", []),
        ]
        for reading, runtime, extra in cases:
            self.executed.clear()
            self.probed.clear()
            with self.assertRaises(SystemExit):
                self.arm(reading, runtime, *extra)
            self.assertIn("essai refusé", self.errors)
            self.assert_refused_before_any_call()
        # Sans --runtime-root explicite, l'essai retomberait sur le runtime actif.
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors, \
                self.assertRaises(SystemExit):
            potato.run_named_methodology_command("arena", [
                ARCHITECTURE, "--workspace", str(self.repo), "--models", POOL,
                "--selection-reading", "current", "--selection-snapshot", str(self.snapshot),
                "--selection-snapshot-sha256", self.sha])
        self.assertIn("exige un --runtime-root", errors.getvalue())

    def test_authorization_and_governor_controls_still_apply(self):
        # Sans pool autorisé, un essai est refusé comme un run ordinaire.
        self.runtime = self.dir / "arm-a"
        with self.assertRaises(SystemExit):
            self.run_command("arena", ARCHITECTURE, "--selection-reading", "current",
                             "--selection-snapshot", str(self.snapshot),
                             "--selection-snapshot-sha256", self.sha)
        self.assert_refused_before_any_call()
        # L'enveloppe du governor du runtime d'essai s'applique, et sa trace aussi.
        limited = self.dir / "arm-limited"
        limited.mkdir()
        (limited / "governor.json").write_text(json.dumps(
            {"run": {"invocations": 1, "concurrency": 1, "retries": 0},
             "adhoc": {"invocations": 1}, "planning": {"invocations": 1}}))
        with self.assertRaises(SystemExit):
            self.arm("calibrated", "arm-limited")
        self.assertIn("budget insuffisant", self.errors)
        self.assert_refused_before_any_call()

    def test_without_trial_options_the_run_is_exactly_the_historical_one(self):
        self.arm("calibrated", "arm-b")  # un essai ne déborde jamais sur le run suivant
        self.runtime = self.dir / "plain"
        self.run_command("arena", ARCHITECTURE, "--models", POOL)
        plain = self.executed[-1]
        self.assertIsNone(plain["trial"])
        self.assertNotIn(SPEC_FIELD, plain["spec"])
        self.assertFalse(potato._performance_snapshot() is None)
        self.assertEqual(plain["snapshot_id"], potato._performance_snapshot().id)
        self.assertEqual(plain["policy"], potato.CONFIG.get("selection", {}).get("policy"))
        self.assertIsNone(potato._SELECTION_TRIAL)
        self.assertEqual(potato._SELECTION_TRIAL_PLANS, {})


if __name__ == "__main__":
    unittest.main()
