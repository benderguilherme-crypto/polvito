"""Plafond global d'une campagne de benchmark, tenu par le ResourceGovernor existant.

Aucun appel de modèle : les CLIs sont de faux exécutables locaux ou des
adaptateurs scriptés. Chaque test a son propre dossier temporaire.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import potato
from benchmark import (
    AgentAloneAdapter, BenchmarkError, BenchmarkHarness, CampaignBudget,
    CampaignBudgetExceeded, SystemOutput, get_case, materialize_fixture,
)
from governor import BudgetRefused

CASE = get_case("architecture-v2-fencing")
ANSWER = json.dumps(CASE.rubric["passing_example"])


class CountingAgent:
    """Adaptateur scripté : compte ses lancements, rend une issue choisie."""

    def __init__(self, *outcomes):
        self.outcomes, self.calls = list(outcomes), 0

    def run(self, case, fixture, runtime_root, system):
        self.calls += 1
        outcome = self.outcomes.pop(0) if self.outcomes else "pass"
        if outcome == "raise":
            raise RuntimeError("provider crashed")
        if outcome == "interrupt":
            raise KeyboardInterrupt
        if outcome == "quota":
            return SystemOutput("failed", error_code="rate_limited", audit=self.audit(system))
        return SystemOutput("completed", final_output=ANSWER, audit=self.audit(system))

    @staticmethod
    def audit(system):
        return {"profile_id": f"{system}-default", "provider": system,
                "agents_launched": [f"{system}-default"]}


def reserve_and_claim(root, campaign, invocations, index):
    """Exécuté dans un autre processus : une admission complète, ou un refus."""
    budget = CampaignBudget(Path(root), campaign, invocations)
    try:
        reservation = budget.reserve(system="codex", profile_id="codex-default",
                                     result_id=f"r{index}", case_id=CASE.id)
    except CampaignBudgetExceeded:
        return "refused"
    budget.governor.claim_launch(reservation.id)
    budget.settle(reservation, outcome_known=True)
    return "launched"


class CampaignBudgetTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="potato-campaign-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def budget(self, invocations=4, campaign="c1"):
        return CampaignBudget(self.root / "campaign", campaign, invocations)

    def harness(self, agent):
        return BenchmarkHarness(self.root / "bench", adapters={"codex": agent})

    def test_the_cap_is_checked_before_anything_launches(self):
        agent, budget = CountingAgent(), self.budget(3)
        self.assertEqual(len(self.harness(agent).run(CASE, "codex", repetitions=2, budget=budget)), 2)
        with self.assertRaises(CampaignBudgetExceeded):
            self.harness(agent).run(CASE, "codex", repetitions=2, budget=budget)
        self.assertEqual(agent.calls, 2)  # préflight : la 2e demande n'a rien lancé
        self.assertEqual(budget.remaining(), 1)
        self.assertEqual(budget.ledger(), {"committed": 2})

    def test_failed_and_crashed_calls_are_charged(self):
        agent, budget = CountingAgent("quota", "raise"), self.budget(4)
        results = self.harness(agent).run(CASE, "codex", repetitions=2, budget=budget)
        self.assertEqual([item.error_category for item in results], ["rate_limited", "internal_error"])
        self.assertEqual(budget.remaining(), 2)
        self.assertEqual(budget.ledger(), {"committed": 2})

    def test_an_interrupted_call_stays_charged(self):
        agent, budget = CountingAgent("interrupt"), self.budget(2)
        with self.assertRaises(KeyboardInterrupt):
            self.harness(agent).run(CASE, "codex", budget=budget)
        self.assertEqual(budget.ledger(), {"settled_unknown": 1})
        self.assertEqual(budget.remaining(), 1)

    def test_a_dead_owner_is_charged_only_if_the_launch_was_claimed(self):
        budget = self.budget(5)
        claimed = budget.reserve(system="codex", profile_id="codex-default", result_id="a", case_id=CASE.id)
        budget.governor.claim_launch(claimed.id)
        budget.reserve(system="codex", profile_id="codex-default", result_id="b", case_id=CASE.id)
        with closing(sqlite3.connect(budget.governor.database_path)) as connection:
            # Processus propriétaire disparu (pid impossible) : le prochain accès rapproche.
            connection.execute("UPDATE reservations SET owner_pid=999999999")
            connection.commit()
        reopened = self.budget(5)
        self.assertEqual(reopened.ledger(), {"settled_unknown": 1, "voided": 1})
        self.assertEqual(reopened.remaining(), 4)

    def test_concurrent_processes_never_exceed_the_cap(self):
        root = str(self.root / "campaign")
        self.budget(5, campaign="shared")
        with ProcessPoolExecutor(max_workers=6) as pool:
            outcomes = list(pool.map(reserve_and_claim, [root] * 12, ["shared"] * 12,
                                     [5] * 12, range(12)))
        self.assertEqual(outcomes.count("launched"), 5)
        self.assertEqual(outcomes.count("refused"), 7)
        self.assertEqual(self.budget(5, campaign="shared").ledger(), {"committed": 5})

    def test_no_retry_is_fundable(self):
        budget = self.budget(5)
        first = budget.reserve(system="codex", profile_id="codex-default", result_id="a", case_id=CASE.id)
        with self.assertRaises(BudgetRefused):
            budget.governor.reserve(
                {"profile_id": "codex-default", "access_binding_id": "codex:account"},
                root_run_id="c1", run_id="c1", store_path="", anchor_kind="benchmark",
                anchor_id="a-retry", parent_reservation_id=first.id)

    def test_a_campaign_cannot_be_reopened_with_another_cap(self):
        self.budget(30)
        with self.assertRaisesRegex(BenchmarkError, "admitted with 30"):
            self.budget(40)

    def test_multi_model_systems_are_refused_under_a_campaign(self):
        harness = BenchmarkHarness(self.root / "bench", adapters={"potato": CountingAgent()})
        with self.assertRaisesRegex(BenchmarkError, "single-agent"):
            harness.run(CASE, "potato", budget=self.budget())


class AdmissionTests(unittest.TestCase):
    """Le vrai adaptateur ne lance aucun CLI sans réservation revendiquée."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="potato-admission-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.marker = self.root / "launches.log"
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        for name in ("codex", "claude", "cursor-agent"):
            path = bin_dir / name
            path.write_text(
                f"#!{sys.executable}\nimport sys\n"
                "if '--version' in sys.argv: print('fake'); raise SystemExit(0)\n"
                f"open({str(self.marker)!r}, 'a').write('launch\\n')\n"
                "sys.stdin.read() if 'exec' in sys.argv else None\n"
                "import json\n"
                f"print(json.dumps({{'type': 'item.completed', 'item': {{'type': 'agent_message', 'text': {ANSWER!r}}}}})"
                f" if '--json' in sys.argv else {ANSWER!r})\n", encoding="utf-8")
            path.chmod(0o755)
        patcher = mock.patch.dict(os.environ, {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"})
        patcher.start()
        self.addCleanup(patcher.stop)
        # Ces tests comptent les lancements par un fichier témoin hors workspace : le
        # Seatbelt de cursor l'interdirait (prouvé dans test_benchmark_confinement).
        unconfined = mock.patch("benchmark_confinement.cursor_wrap", lambda command, *rest: command)
        unconfined.start()
        self.addCleanup(unconfined.stop)
        proven = mock.patch("benchmark_confinement.preflight", lambda systems, root: {"stub": systems})
        proven.start()
        self.addCleanup(proven.stop)
        # Session Cursor témoin : le trousseau de l'utilisateur n'est jamais lu.
        session = mock.patch("benchmark_confinement.cursor_session_environment",
                             return_value={"CURSOR_AUTH_TOKEN": "witness-session"})
        session.start()
        self.addCleanup(session.stop)

    def launches(self):
        return len(self.marker.read_text().splitlines()) if self.marker.exists() else 0

    def test_a_direct_call_without_admission_launches_nothing(self):
        fixture = materialize_fixture(CASE, self.root / "fixture")
        output = AgentAloneAdapter(potato.CONFIG["profiles"]).run(CASE, fixture, self.root / "rt", "codex")
        self.assertEqual((output.status, output.error_code), ("failed", "permission_denied"))
        self.assertEqual(self.launches(), 0)

    def test_the_harness_refuses_real_providers_without_a_campaign(self):
        with self.assertRaisesRegex(BenchmarkError, "campaign budget"):
            BenchmarkHarness(self.root / "bench").run(CASE, "grok")
        self.assertEqual(self.launches(), 0)

    def test_one_admission_allows_exactly_one_process(self):
        budget = CampaignBudget(self.root / "campaign", "one", 3)
        reservation = budget.reserve(system="codex", profile_id="codex-default", result_id="x", case_id=CASE.id)
        adapter = AgentAloneAdapter(potato.CONFIG["profiles"])
        with budget.admitted(reservation):
            first = adapter.run(CASE, materialize_fixture(CASE, self.root / "f1"), self.root / "r1", "codex")
            second = adapter.run(CASE, materialize_fixture(CASE, self.root / "f2"), self.root / "r2", "codex")
        self.assertEqual(first.status, "completed")
        self.assertEqual(second.error_code, "permission_denied")
        self.assertEqual(self.launches(), 1)

    def test_a_real_campaign_counts_every_launch(self):
        budget = CampaignBudget(self.root / "campaign", "real", 6)
        harness = BenchmarkHarness(self.root / "bench")
        for system in ("codex", "claude", "grok"):
            results = harness.run(CASE, system, budget=budget)
            self.assertTrue(results[0].verified_success, system)
        self.assertEqual(self.launches(), 3)
        self.assertEqual(budget.ledger(), {"committed": 3})
        self.assertEqual(budget.remaining(), 3)

    def test_the_campaign_command_refuses_an_insufficient_cap_before_any_call(self):
        argv = ["potato", "benchmark", "campaign", "--cases",
                "architecture-v2-fencing,architecture-v2-offline-sync", "--systems", "codex,claude",
                "--campaign", "short", "--budget", "3", "--runtime-root", str(self.root / "runtime")]
        errors = io.StringIO()
        with mock.patch.object(sys, "argv", argv), redirect_stdout(io.StringIO()), \
                redirect_stderr(errors), self.assertRaises(SystemExit) as stop:
            potato.main()
        self.assertEqual(stop.exception.code, 2)
        self.assertIn("4 invocations required, 3 remaining", errors.getvalue())
        self.assertEqual(self.launches(), 0)
        self.assertFalse((self.root / "runtime" / "benchmark" / "results.jsonl").exists())

    def refused(self, argv):
        errors = io.StringIO()
        with mock.patch.object(sys, "argv", argv), redirect_stdout(io.StringIO()), \
                redirect_stderr(errors), self.assertRaises(SystemExit) as stop:
            potato.main()
        self.assertEqual(stop.exception.code, 2)
        self.assertEqual(self.launches(), 0)
        return errors.getvalue()

    def test_the_campaign_refuses_a_writable_case(self):
        message = self.refused(["potato", "benchmark", "campaign", "--cases", "bug-tenant-cache",
                                "--systems", "codex", "--campaign", "w", "--budget", "1",
                                "--runtime-root", str(self.root / "runtime")])
        self.assertIn("cas en écriture", message)

    def test_the_campaign_stops_when_confinement_is_not_proven(self):
        from benchmark_confinement import ConfinementError

        def unproven(systems, root):
            raise ConfinementError("codex G5 bench leak")

        with mock.patch("benchmark_confinement.preflight", unproven):
            message = self.refused(["potato", "benchmark", "campaign", "--cases",
                                    "architecture-v2-fencing", "--systems", "codex", "--campaign", "x",
                                    "--budget", "1", "--runtime-root", str(self.root / "runtime")])
        self.assertIn("isolation des réponses non établie", message)

    def test_the_campaign_command_runs_the_frozen_protocol(self):
        argv = ["potato", "benchmark", "campaign", "--cases",
                "architecture-v2-fencing,architecture-v2-offline-sync", "--systems", "codex,claude,grok",
                "--campaign", "full", "--budget", "6", "--runtime-root", str(self.root / "runtime")]
        output = io.StringIO()
        with mock.patch.object(sys, "argv", argv), redirect_stdout(output):
            potato.main()
        self.assertEqual(self.launches(), 6)
        self.assertIn("2 cas × 3 systèmes × 1 = 6 appels", output.getvalue())
        self.assertIn("{'committed': 6}", output.getvalue())
        rows = (self.root / "runtime" / "benchmark" / "results.jsonl").read_text().splitlines()
        self.assertEqual(len(rows), 6)


if __name__ == "__main__":
    unittest.main()
