"""Lot 3 : plan commun intelligent, figé et rejoué ; campagne gouvernée et arrêt global.

Commandes réelles de bout en bout, sans aucun modèle : le planner est un faux qui
compte ses appels, les connexions sont simulées, et seul `ProgramCoordinator`
est remplacé par un exécutant qui produit les artefacts du plan des rôles. Le
pré-vol, la compilation, la spec, les barrières et le contrôle du plan exécuté
sont ceux du parcours réel.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import io
import json
import os
import signal
import sqlite3
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import potato
import program
from governor import ResourceGovernor
from models import ArtifactKind, AttemptState
from multi_agent import _final_verifier
from routing import IntelligenceRouter, PlanValidationError
from selection_trial import (
    campaign_open, campaign_state, campaign_stop, file_sha256, runtime_calls,
)
from test_interactive_provider_flow import Contract
from test_selection_trial import discriminating

T1 = ("Deux corrections s'opposent pour la survente concurrente du stock de ce dépôt : un "
      "verrou autour des opérations ou une réservation atomique.")
POOL = "alpha,beta,gamma"
PROPOSAL = {
    "task_type": "judgment", "complexity": "medium", "risk": "medium", "topology": "arena",
    "needs_write": False, "team": {},
    # `review` : ce que le vérificateur final compilé de l'arène reçoit de toute façon.
    "capabilities": ["read_workspace", "structured_output", "judge", "review"],
    "reason": "two contested approaches",
}
ROLE_OF = {"producers": "arena_candidate", "judge": "arena_judge",
           "synthesizer": "arena_synthesizer", "verifier": "final_verifier"}


class FakePlanner:
    def __init__(self, proposal):
        self.proposal, self.calls = proposal, 0

    def propose(self, request, context):
        self.calls += 1
        return json.dumps(self.proposal)


class FakeCoordinator:
    """Exécutant simulé : un artefact par rôle planifié, modèle servi = demandé."""

    def __init__(self, store, *, profiles, interrupt=False, **_):
        self.store, self.profiles, self.interrupt = store, profiles, interrupt

    def start(self, spec, run_id=None):
        run = self.store.create_run({"workflow": "bugfix.v1", **spec}, {})
        assignment = spec["tasks"][0]["routing_plan"]["role_assignment"]
        tasks = self.store.list_tasks(run.id)
        if self.interrupt:
            os.kill(os.getpid(), signal.SIGTERM)
        index = 0
        for slot, role in ROLE_OF.items():
            members = assignment[slot] if slot == "producers" else [assignment[slot]]
            for profile_id in members:
                task = tasks[index % len(tasks)]
                index += 1
                for previous in self.store.list_attempts(task.id):
                    if previous.state is AttemptState.CREATED:
                        self.store.set_attempt_state(previous.id, AttemptState.RUNNING)
                    if self.store.get_attempt(previous.id).state is AttemptState.RUNNING:
                        self.store.set_attempt_state(previous.id, AttemptState.COMPLETED)
                attempt = self.store.create_attempt(task.id)
                location = Path(self.store.database_path).with_name(f"art-{index}")
                location.write_text(role)
                model = self.profiles[profile_id]["model"]
                self.store.record_artifact(
                    run.id, ArtifactKind.REPORT, str(location), task_id=task.id,
                    attempt_id=attempt.id, metadata={"profile_id": profile_id,
                                                     "multi_agent_role": role, "model": model,
                                                     "observed_models": [model]})
        return SimpleNamespace(run=self.store.get_run(run.id))


class RoutingAuthorityTests(unittest.TestCase):
    def router(self, proposal):
        from test_interactive_provider_flow import profiles
        return IntelligenceRouter(profiles(), planner=FakePlanner(proposal))

    def test_arena_review_request_is_accepted_without_widening_the_plan(self):
        plan = self.router(PROPOSAL).plan("compare deux approches contestées : " + T1,
                                          workspace=".")
        self.assertEqual(plan.topology, "arena")
        # La borne du plan est inchangée : `review` n'y est pas ajouté.
        self.assertEqual(set(plan.capabilities),
                         {"read_workspace", "structured_output", "judge"})

    def test_the_compiled_arena_verifier_fits_the_requestable_bound(self):
        verifier = _final_verifier("arena", "synthesis", None, "alpha")
        requestable = IntelligenceRouter._requestable_capabilities(
            {"task_type": "judgment", "topology": "arena", "needs_write": False})
        self.assertLessEqual(set(verifier["required_capabilities"]), requestable)

    def test_forbidden_capabilities_are_still_refused(self):
        for proposal in ({**PROPOSAL, "capabilities": [*PROPOSAL["capabilities"], "write_code"]},
                         {**PROPOSAL, "topology": "solo"}):
            with self.assertRaisesRegex(PlanValidationError, "outside core authority"):
                self.router(proposal).plan("compare deux approches contestées : " + T1,
                                           workspace=".")


class CommonPlanTests(Contract):
    interactive = False

    def setUp(self):
        super().setUp()
        self.dir = self.runtime.parent
        active = self.dir / "active-runtime"
        active.mkdir()
        env = mock.patch.dict(os.environ, {"POTATO_RUNTIME_ROOT": str(active)})
        env.start()
        self.addCleanup(env.stop)
        self.planner = FakePlanner(PROPOSAL)
        self.snapshot = self.dir / "frozen.json"
        self.sha = discriminating(self.snapshot)
        self.campaign = self.dir / "campaign"
        campaign_open(self.campaign, 30)
        self.interrupt = False
        stack_patches = [
            mock.patch.object(potato, "_execute_compiled_plan", self.real_execute),
            mock.patch.object(potato, "_admitted_runner", return_value=None),
            mock.patch.object(program, "ProgramCoordinator", self.coordinator),
            mock.patch.object(potato, "_deliver_after_run", side_effect=lambda c, s: s),
            mock.patch.object(potato, "_print_program_status"),
            mock.patch.object(potato, "_show_final_report"),
            mock.patch.object(potato, "_exit_if_not_delivered"),
        ]
        for patch in stack_patches:
            patch.start()
            self.addCleanup(patch.stop)

    real_execute = staticmethod(potato._execute_compiled_plan)

    def coordinator(self, store, **options):
        return FakeCoordinator(store, interrupt=self.interrupt, **options)

    def rule_router(self, workspace, runtime_root, planner=True):
        return IntelligenceRouter(potato._active_profiles(),
                                  planner=self.planner if planner else None)

    def plan(self, key="T1-plan", proposal=None):
        if proposal is not None:
            self.planner.proposal = proposal
        self.plan_file = self.dir / f"{key}.json"
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors:
            try:
                potato.run_selection_command([
                    "trial-plan", "--command", "arena", "--request", T1,
                    "--workspace", str(self.repo), "--runtime-root", str(self.dir / key),
                    "--pool", POOL, "--budget", "5", "--out", str(self.plan_file),
                    "--campaign", str(self.campaign), "--key", key])
            finally:
                self.errors = errors.getvalue()
        return json.loads(self.plan_file.read_text())

    def arm(self, reading, *, key=None, budget="5"):
        key = key or f"T1-{reading}"
        self.runtime = self.dir / key
        self.run_command("arena", T1, "--models", POOL, "--budget", budget,
                         "--selection-reading", reading,
                         "--selection-snapshot", str(self.snapshot),
                         "--selection-snapshot-sha256", self.sha,
                         "--selection-common-plan", str(self.plan_file),
                         "--selection-common-plan-sha256", file_sha256(self.plan_file),
                         "--selection-campaign", str(self.campaign),
                         "--selection-campaign-key", key)
        with sqlite3.connect(self.runtime / "runtime.db") as db:
            return db.execute("select id, spec_json from runs").fetchone()

    def test_one_planner_call_two_selectors_same_method(self):
        common = self.plan()
        self.assertEqual(self.planner.calls, 1)
        self.assertEqual((common["source"], common["frozen"]["topology"]), ("planner", "arena"))
        run_a = self.arm("current")
        run_b = self.arm("calibrated")
        # Les deux bras ont rejoué la proposition figée : aucun nouvel appel au planner.
        self.assertEqual(self.planner.calls, 1)
        spec_a, spec_b = (json.loads(item[1]) for item in (run_a, run_b))
        plan_a, plan_b = (item["tasks"][0]["routing_plan"] for item in (spec_a, spec_b))
        for name in ("task_type", "topology", "needs_write", "playbooks", "capabilities"):
            self.assertEqual(plan_a[name], plan_b[name])
        self.assertNotEqual(plan_a["role_assignment"], plan_b["role_assignment"])
        for spec in (spec_a, spec_b):
            evidence = spec["selection_trial"]
            self.assertEqual(evidence["common_plan_sha256"], file_sha256(self.plan_file))
        state = campaign_state(self.campaign)
        self.assertEqual({key: entry["status"] for key, entry in state["entries"].items()},
                         {"T1-plan": "completed", "T1-current": "completed",
                          "T1-calibrated": "completed"})
        # Connexions comptées (3 par bras) même quand le travail est simulé.
        self.assertEqual(state["entries"]["T1-current"]["actual"], 3)
        self.assertFalse(state["stopped"])
        with redirect_stdout(io.StringIO()) as output:
            potato.run_selection_command([
                "trial-compare", "--campaign", str(self.campaign),
                "--a-runtime-root", str(self.dir / "T1-current"), "--a-run-id", run_a[0],
                "--b-runtime-root", str(self.dir / "T1-calibrated"), "--b-run-id", run_b[0]])
        self.assertEqual(json.loads(output.getvalue())["problems"], [])

    def test_a_forbidden_plan_is_refused_counted_and_stops_the_campaign(self):
        forbidden = {**PROPOSAL, "capabilities": [*PROPOSAL["capabilities"], "write_code"]}
        with self.assertRaises(SystemExit):
            self.plan(proposal=forbidden)
        self.assertIn("plan commun refusé", self.errors)
        self.assertFalse(self.plan_file.exists())
        state = campaign_state(self.campaign)
        self.assertEqual(state["entries"]["T1-plan"]["status"], "failed")
        self.assertTrue(state["stopped"])

    def test_drift_from_the_common_plan_is_refused_before_any_call(self):
        common = self.plan()
        tampered = {**common, "frozen": {**common["frozen"], "topology": "solo"}}
        self.plan_file.write_text(json.dumps(tampered))
        self.probed.clear()
        with self.assertRaises(SystemExit):
            self.arm("current")
        self.assertIn("dérive par rapport au plan commun", self.errors)
        self.assertEqual(self.probed, [])
        self.assertNotIn("T1-current", campaign_state(self.campaign)["entries"])

    def test_a_stopped_campaign_starts_nothing_more(self):
        self.plan()
        self.arm("current")
        campaign_stop(self.campaign, "annulée par l'opérateur")
        self.probed.clear()
        with self.assertRaises(SystemExit):
            self.arm("calibrated")
        self.assertIn("campagne arrêtée", self.errors)
        self.assertEqual(self.probed, [])
        self.assertNotIn("T1-calibrated", campaign_state(self.campaign)["entries"])

    def test_an_interrupted_run_is_settled_and_stops_the_campaign(self):
        self.plan()
        self.interrupt = True
        with self.assertRaises(SystemExit):
            self.arm("current")
        state = campaign_state(self.campaign)
        entry = state["entries"]["T1-current"]
        self.assertEqual((entry["status"], entry["actual"]), ("interrupted", 3))
        self.assertTrue(state["stopped"])
        self.interrupt = False
        self.probed.clear()
        with self.assertRaises(SystemExit):
            self.arm("calibrated")
        self.assertEqual(self.probed, [])

    def test_probes_interrupted_midway_are_counted_at_their_maximum(self):
        self.plan()

        def dying_probe(item, **options):
            raise SystemExit(143)
        with mock.patch("model_selection.probe_profile", side_effect=dying_probe), \
                self.assertRaises(SystemExit):
            self.arm("current")
        entry = campaign_state(self.campaign)["entries"]["T1-current"]
        self.assertEqual(entry["actual"], 3)
        self.assertNotEqual(entry["status"], "completed")

    def test_the_cap_and_single_launch_are_enforced_before_any_call(self):
        self.plan()
        self.probed.clear()
        with self.assertRaises(SystemExit):
            self.arm("current", budget="40")  # 3 + 40 + 0 (plan) > 30
        self.assertIn("plafond de campagne", self.errors)
        self.assertEqual(self.probed, [])
        self.arm("current", key="T1-once")
        with self.assertRaises(SystemExit):
            self.arm("current", key="T1-once")
        self.assertIn("aucune relance", self.errors)

    def test_without_trial_options_the_planner_is_called_live_as_before(self):
        self.runtime = self.dir / "plain"
        self.run_command("arena", T1, "--models", POOL)
        self.assertEqual(self.planner.calls, 1)
        self.assertIsNone(potato._SELECTION_TRIAL)
        self.assertIsNone(potato._TRIAL_PLAN_CAPTURE)


class RuntimeCallsTests(unittest.TestCase):
    def test_governed_launches_are_counted_and_voided_ones_are_not(self):
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            ResourceGovernor(temp)
            with sqlite3.connect(Path(temp) / "governor.db") as db:
                columns = [row[1] for row in db.execute("pragma table_info(reservations)")]
                for index, state in enumerate(("committed", "settled_unknown", "proposed",
                                               "voided")):
                    row = {name: "x" for name in columns}
                    row.update(id=f"r{index}", launch_sequence=1, affects_decision=1,
                               anchor_kind="planning",
                               owner_pid=1, state=state, attempt_id=None,
                               parent_reservation_id=None)
                    db.execute(f"insert into reservations ({','.join(columns)}) values "
                               f"({','.join('?' for _ in columns)})",
                               [row[name] for name in columns])
            self.assertEqual(runtime_calls(temp), 3)


if __name__ == "__main__":
    unittest.main()
