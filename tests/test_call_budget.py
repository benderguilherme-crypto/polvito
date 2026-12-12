"""Plafond d'appels de l'utilisateur, du pré-vol au dernier appel.

Réel (28 oct., validation ORCA) : plafond autorisé de 6 appels, connexions comprises ;
le pré-vol annonçait « une enveloppe de 47 appels » (limite configurée 48, moins une
commande réservée) : --budget arrivait jusqu'au run, mais ni l'enveloppe annoncée ni
les contrôles de connexion ne le suivaient. Ces tests prouvent la règle unique : la
limite configurée, réduite par le plafond, connexions comprises, appliquée par le
governor ; et qu'aucun appel ne part une fois ce plafond épuisé.
"""

from __future__ import annotations

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import os
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import potato
from governor import BudgetRefused, ResourceGovernor
from models import RunState
from store import SQLiteStore

try:
    from tests.test_arena_repair import PASSED, ArenaBackend, ArenaHarness, pilot
except ImportError:
    from test_arena_repair import PASSED, ArenaBackend, ArenaHarness, pilot

COMMAND = {"requirement_id": "tests", "method": "command", "required": True}
WORK = [{"id": f"task-{index}", "kind": "agent_readonly"} for index in range(3)]
PROFILES = {name: {"id": name, "adapter": "test"} for name in ("alpha", "beta", "gamma")}


def ok_probe(seen):
    def probe(profile, *, execute, **_options):
        seen.append(profile["id"])
        return SimpleNamespace(profile_id=profile["id"], ok=True)
    return probe


class Fixture(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        (self.root / "governor.json").write_text(json.dumps(
            {"run": {"invocations": 48, "concurrency": 4, "retries": 2},
             "adhoc": {"invocations": 1}, "planning": {"invocations": 2}}))
        for name, value in (("_COMMAND_RUNTIME_ROOT", self.root), ("_INVOCATION_BUDGET", None),
                            ("_CONNECTION_ROOT", None), ("_FORCED_RUN_ID", None),
                            ("_PROBE_ROOT", None), ("_active_registry", lambda: None)):
            patcher = mock.patch.object(potato, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def capped(self, limit):
        patcher = mock.patch.object(potato, "_INVOCATION_BUDGET", limit)
        patcher.start()
        self.addCleanup(patcher.stop)


class EnvelopeTests(Fixture):
    def test_the_announced_47_was_the_configured_limit_the_cap_now_rules(self):
        spec = {"tasks": WORK, "evidence_contracts": [COMMAND]}
        self.assertEqual(potato.program_envelope(spec, self.root)["work_limit"], 47)
        self.capped(6)
        envelope = potato.program_envelope(spec, self.root, connection_checks=2)
        self.assertEqual((envelope["run_limit"], envelope["holds"],
                          envelope["connection_checks"], envelope["work_limit"],
                          envelope["authorized"]), (6, 1, 2, 3, 6))
        verdict = potato.envelope_verdict(envelope)
        self.assertTrue(verdict["admissible"])
        self.assertEqual((verdict["minimum"], verdict["maximum"]), (6, 6))

    def test_a_mission_needing_more_says_so_and_asks_for_a_new_authorization(self):
        self.capped(5)
        envelope = potato.program_envelope({"tasks": WORK, "evidence_contracts": [COMMAND]},
                                           self.root, connection_checks=2)
        verdict = potato.envelope_verdict(envelope)
        self.assertFalse(verdict["admissible"])
        self.assertIn("au moins 6 appels (3 de modèle, 2 contrôle(s) de connexion, 1 "
                      "commande(s) de vérification obligatoire(s))", verdict["reason"])
        self.assertIn("le plafond autorisé est de 5", verdict["reason"])
        self.assertIn("Aucune vérification n'est retirée", verdict["reason"])
        self.assertNotIn("governor.json", verdict["reason"])  # c'est à l'utilisateur de dire

    def test_the_cap_never_raises_the_configured_limit(self):
        self.capped(500)
        envelope = potato.program_envelope({"tasks": WORK}, self.root, connection_checks=2)
        self.assertEqual(envelope["run_limit"], 48)

    def test_no_model_call_outside_the_run_under_a_cap(self):
        # Planificateur (routage) et compte rendu narré : appels hors run, coupés.
        with mock.patch.object(potato, "_planner_profile", return_value={"id": "alpha"}), \
                mock.patch("planner.RunnerPlanner") as planner:
            potato._natural_router(self.root, self.root, planner=True)
            self.assertTrue(planner.called)
            planner.reset_mock()
            self.capped(6)
            router = potato._natural_router(self.root, self.root, planner=True)
        self.assertFalse(planner.called)
        self.assertIsNone(router.planner)
        status = SimpleNamespace(
            outcome={"result": "approved", "delivery": {"status": "applied"}},
            run=SimpleNamespace(id="r", spec={"call_budget": {"authorized": 6}}))
        with mock.patch.object(potato, "_final_report") as report, \
                mock.patch.object(potato, "_run_selection", return_value=[]), \
                mock.patch("final_report_render.render_final_report", return_value=""):
            potato._show_final_report(SimpleNamespace(store=None, runtime_root=self.root),
                                      status)
        self.assertFalse(report.call_args.kwargs["use_model"])


class ReturnedRefusalTests(unittest.TestCase):
    def test_a_refusal_the_command_prints_and_returns_is_a_refusal_not_an_unknown_cost(self):
        # Réel (29 oct.) : la vérification d'écriture rend son refus en JSON ; le pré-vol
        # l'annonçait « coût non déterminable » et la session posait sa question.
        printed = ("[potato] parcours bug-fix\n{\"agents\": []}\n"
                   + json.dumps({"status": "refused", "code": "mission_prohibition_unresolved",
                                 "detail": "the mission forbids changing « x »"}))
        self.assertEqual(potato._returned_refusal(printed), {
            "status": "refused", "code": "mission_prohibition_unresolved",
            "reason": "the mission forbids changing « x »"})
        self.assertIsNone(potato._returned_refusal("[potato] dry-run\n{\"agents\": []}"))


class ConnectionTests(Fixture):
    def test_connection_checks_are_billed_inside_the_cap_then_deducted(self):
        self.capped(6)
        seen = []
        with mock.patch.object(potato, "_FORCED_RUN_ID", "run-1"):
            potato._probe_profiles(["alpha", "beta"], PROFILES, probe=ok_probe(seen))
            self.assertEqual(seen, ["alpha", "beta"])
            governor = ResourceGovernor(self.root)
            self.assertEqual(governor.charged_invocations("run-1:connections"), 2)
            self.assertEqual(potato._effective_run_limit(self.root), 4)
            # Le run ne reçoit que le reste : 4 appels, jamais 6.
            governor.admit_run("run-1", [], invocation_limit=potato._effective_run_limit(
                self.root))
        self.assertEqual(governor.invocation_limit("run-1"), 4)

    def test_checks_that_do_not_all_fit_never_start(self):
        self.capped(3)
        seen = []
        with self.assertRaises(potato.ModelChoiceRefused) as refused:
            potato._probe_profiles(["alpha", "beta", "gamma", "alpha"], PROFILES,
                                   probe=ok_probe(seen))
        self.assertEqual(refused.exception.code, "insufficient_budget")
        self.assertEqual(seen, [])

    def test_a_resume_bills_its_checks_on_the_run_and_stops_at_the_cap(self):
        governor = ResourceGovernor(self.root)
        governor.admit_run("run-2", [], invocation_limit=5)
        spend(governor, "run-2", 4)
        seen = []
        with mock.patch.object(potato, "_PROBE_ROOT", "run-2"):
            with self.assertRaises(potato.ModelChoiceRefused):
                potato._probe_profiles(["alpha", "beta"], PROFILES, probe=ok_probe(seen))
            self.assertEqual(seen, [])  # tous ou aucun
            potato._probe_profiles(["alpha"], PROFILES, probe=ok_probe(seen))
        self.assertEqual(governor.charged_invocations("run-2"), 5)
        self.assertFalse(governor.can_fund({"profile_id": "alpha",
                                            "access_binding_id": "alpha:access"},
                                           root_run_id="run-2"))

    def test_the_resume_command_targets_the_run_budget_for_its_checks(self):
        with SQLiteStore(self.root / "runtime.db") as store:
            run = store.create_program_run(
                {"workflow": "program.v2c", "model_selection": ["alpha", "beta"],
                 "repository_path": str(self.root),
                 "tasks": [{"id": "analyse", "kind": "agent_readonly", "objective": "o",
                            "depends_on": [], "required": True}],
                 "call_budget": {"authorized": 6, "connection_checks": 2}}, {})
        seen = {}

        def capture(*_args, **_kwargs):
            seen["root"] = potato._PROBE_ROOT
            raise RuntimeError("arrêt du test")

        with mock.patch.object(potato, "_select_verify_and_plan", side_effect=capture), \
                self.assertRaises(RuntimeError):
            potato.run_runtime_command("resume", [run.id, "--runtime-root", str(self.root)])
        self.assertEqual(seen["root"], run.id)


def spend(governor, root, count):
    for _ in range(count):
        reservation = governor.reserve(
            {"profile_id": "alpha", "access_binding_id": "alpha:access"}, root_run_id=root,
            run_id=root, store_path="", anchor_kind="adhoc", anchor_id=str(uuid.uuid4()),
            phase="connection_check", role="probe", execution_class="adhoc")
        governor.process_started(reservation.id, os.getpid())
        governor.settle(reservation.id)


class _Handle(dict):
    process = SimpleNamespace(pid=os.getpid())  # appel réellement parti : facturé


class BilledBackend(ArenaBackend):
    def start(self, invocation, context):
        return _Handle(super().start(invocation, context))


class ExhaustionTests(unittest.TestCase):
    def test_after_the_cap_no_call_is_possible_and_partial_work_is_kept(self):
        # Plafond 6 : 2 contrôles de connexion facturés, le run reçoit 4… mais la
        # reprise en a déjà facturé 2 sur sa racine : l'arène n'a plus que 3 appels.
        backend = BilledBackend(synthesis=pilot("T2-calibrated")["synthesis"],
                                reviews=[PASSED])
        harness = ArenaHarness(backend)
        self.addCleanup(harness.close)
        harness.spec = {**harness.spec, "invocation_budget": 5}
        run_id = str(uuid.uuid4())
        governor = ResourceGovernor(harness.runtime)
        governor.admit_run(run_id, [], invocation_limit=5)
        spend(governor, run_id, 2)
        status = harness.coordinator().start(harness.spec, run_id=run_id)
        harness.run_id = status.run.id
        self.assertEqual(status.run.state, RunState.BLOCKED)
        self.assertEqual(backend.roles(), ["arena_candidate", "arena_candidate", "arena_judge"])
        self.assertEqual(governor.charged_invocations(run_id), 5)
        states = {name: task.state.value for name, task in harness.tasks().items()}
        self.assertEqual((states["candidate-1"], states["candidate-2"], states["judge"]),
                         ("completed", "completed", "completed"))  # travail partiel gardé
        self.assertEqual(states["synthesis"], "blocked")
        with self.assertRaises(BudgetRefused):
            spend(governor, run_id, 1)
        self.assertEqual(governor.charged_invocations(run_id), 5)

    def test_a_cap_below_the_path_is_refused_before_the_first_call(self):
        backend = BilledBackend(synthesis=pilot("T2-calibrated")["synthesis"],
                                reviews=[PASSED])
        harness = ArenaHarness(backend)
        self.addCleanup(harness.close)
        harness.spec = {**harness.spec, "invocation_budget": 4}
        with self.assertRaises(Exception):
            harness.start()
        self.assertEqual(backend.calls, [])


if __name__ == "__main__":
    unittest.main()
