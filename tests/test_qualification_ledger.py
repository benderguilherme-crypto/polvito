"""Budget atomique de la qualification : concurrence, crash, relance, échéances."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import multiprocessing
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from governor import BudgetRefused, ResourceGovernor
from qualification_ledger import QualificationLedger, QualificationRefused

NOW = datetime(2026, 10, 8, 15, 0, tzinfo=UTC)
POLICY = "a" * 64
CANDIDATE = "openai/codex@codex-potato-qual/gpt-7-sol"
TIMEOUT = timedelta(seconds=180)
WINDOW = timedelta(hours=24)
POOL = "codex:account"
ONE = {POOL: {"max_concurrency": 1}}


def claim(ledger, hold, limits=None):
    return ledger.claim(hold, profile_id="qual-candidate", call_timeout=TIMEOUT,
                        pool_ids=(POOL,), pool_limits=limits or {})


def admit(ledger, campaign, count=1, *, candidate=CANDIDATE, retry=False, cap=13,
          window_cap=36, precheck=lambda: None, policy=POLICY):
    return ledger.admit_stage(
        campaign_id=campaign, candidate_id=candidate, profile_id="qual-candidate",
        stage="base", cases=[("read_workspace", f"case-{index}") for index in range(count)],
        policy_sha256=policy, candidate_cap=cap, window_cap=window_cap, window=WINDOW,
        call_timeout=TIMEOUT, retry=retry, precheck=precheck)


def _race(root, campaign, owner_json, barrier, queue):
    """Processus concurrent : même propriétaire déclaré, même étape, même instant."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    ledger = QualificationLedger(ResourceGovernor(root), now=lambda: NOW,
                                 owner=json.loads(owner_json), owner_alive=lambda _: True)
    barrier.wait()
    try:
        queue.put(len(admit(ledger, campaign, 4, window_cap=4)))
    except QualificationRefused as refused:
        queue.put(refused.code)


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="potato-ledger-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.now = NOW
        self.governor = ResourceGovernor(self.root)
        self.ledger = QualificationLedger(self.governor, now=lambda: self.now,
                                          owner={"pid": 1, "boot_id": "b", "process_start_id": "s"},
                                          owner_alive=lambda owner: True)
        self.campaign = self.ledger.open_campaign(policy_sha256=POLICY,
                                                  duration=timedelta(minutes=90), calls_cap=26)
        self.ledger.acquire_lease(self.campaign, CANDIDATE, duration=timedelta(minutes=45),
                                  calls_cap=13)

    def query(self, sql, *args):
        connection = sqlite3.connect(self.root / "governor.db")
        try:
            return connection.execute(sql, args).fetchall()
        finally:
            connection.close()

    def states(self):
        return dict(self.query(
            "SELECT r.state, COUNT(*) FROM qualification_calls q JOIN reservations r"
            " ON r.id=q.reservation_id GROUP BY r.state"))

    def holds(self):
        return dict(self.query("SELECT state, COUNT(*) FROM qualification_holds GROUP BY state"))

    def test_stage_admission_is_all_or_nothing(self):
        admit(self.ledger, self.campaign, 12)
        with self.assertRaises(QualificationRefused) as refused:
            admit(self.ledger, self.campaign, 2)
        self.assertEqual(refused.exception.code, "candidate_cap")
        # Provisions posées, aucune réservation en vol avant la revendication.
        self.assertEqual(self.holds(), {"held": 12})
        self.assertEqual(self.states(), {})

    def test_two_processes_never_obtain_the_same_budget(self):
        context = multiprocessing.get_context("spawn")
        barrier, queue = context.Barrier(2), context.Queue()
        owner = self.ledger.owner_json
        workers = [context.Process(target=_race, args=(str(self.root), self.campaign, owner,
                                                       barrier, queue)) for _ in range(2)]
        for worker in workers:
            worker.start()
        results = sorted(str(queue.get(timeout=60)) for _ in workers)
        for worker in workers:
            worker.join(timeout=60)
        self.assertEqual(results, ["4", "window_cap"])
        self.assertEqual(self.holds(), {"held": 4})

    def test_unclaimed_hold_is_returned_and_claimed_call_stays_charged(self):
        first, second = admit(self.ledger, self.campaign, 2)
        reservation = claim(self.ledger, first)
        self.governor.settle(reservation, outcome_known=False)
        self.ledger.release_unclaimed([first, second])
        self.assertEqual(self.states(), {"settled_unknown": 1})
        self.assertEqual(self.holds(), {"claimed": 1, "released": 1})

    def test_claim_is_recorded_before_launch_and_crash_stays_charged(self):
        first, second = admit(self.ledger, self.campaign, 2)
        reservation = claim(self.ledger, first)
        [(claimed_at,)] = self.query(
            "SELECT launch_claimed_at FROM reservations WHERE id=?", reservation)
        self.assertIsNotNone(claimed_at)
        # Le propriétaire meurt avant tout lancement enregistré : pid impossible.
        connection = sqlite3.connect(self.root / "governor.db")
        try:
            connection.execute("UPDATE reservations SET owner_pid=999999999,"
                               "owner_boot_id='dead-boot'")
            connection.commit()
        finally:
            connection.close()
        successor = QualificationLedger(self.governor, now=lambda: self.now,
                                        owner={"pid": 3, "boot_id": "b", "process_start_id": "u"},
                                        owner_alive=lambda owner: False)
        successor.reconcile()
        self.assertEqual(self.states(), {"settled_unknown": 1})
        # La provision jamais revendiquée d'un propriétaire mort est rendue.
        self.assertEqual(self.holds(), {"claimed": 1, "released": 1})

    def test_one_call_in_flight_per_campaign(self):
        first, second = admit(self.ledger, self.campaign, 2)
        claim(self.ledger, first)
        with self.assertRaises(QualificationRefused) as refused:
            claim(self.ledger, second)
        self.assertEqual(refused.exception.code, "concurrency_exhausted")
        self.assertEqual(self.holds(), {"claimed": 1, "released": 1})

    def test_claimed_qualification_blocks_a_run_on_the_shared_account_pool(self):
        [hold] = admit(self.ledger, self.campaign, 1)
        claim(self.ledger, hold, ONE)
        self.assertEqual(self.query("SELECT pool_id FROM reservation_pools"), [(POOL,)])
        self.governor.admit_run("run-1", scope="run")
        run = {"profile_id": "codex-default", "access_binding_id": "codex-default:access",
               "pool_ids": [POOL], "pool_limits": ONE}
        with self.assertRaises(BudgetRefused) as refused:
            self.governor.reserve(run, root_run_id="run-1", run_id="run-1", store_path="",
                                  anchor_kind="adhoc", anchor_id="a1")
        self.assertEqual(refused.exception.code, "pool_concurrency_exhausted")
        self.assertEqual(refused.exception.pool_id, POOL)
        self.assertIn("limite de concurrence atteinte", str(refused.exception))

    def test_running_production_call_blocks_a_qualification_claim(self):
        self.governor.admit_run("run-1", scope="run")
        run = {"profile_id": "codex-default", "access_binding_id": "codex-default:access",
               "pool_ids": [POOL], "pool_limits": ONE}
        self.governor.reserve(run, root_run_id="run-1", run_id="run-1", store_path="",
                              anchor_kind="adhoc", anchor_id="a1")
        [hold] = admit(self.ledger, self.campaign, 1)
        with self.assertRaises(QualificationRefused) as refused:
            claim(self.ledger, hold, ONE)
        self.assertEqual(refused.exception.code, "pool_concurrency_exhausted")
        self.assertEqual(self.states(), {})
        self.assertEqual(self.holds(), {"released": 1})

    def test_single_charged_retry_per_candidate(self):
        admit(self.ledger, self.campaign, 12)
        admit(self.ledger, self.campaign, 1, retry=True)
        with self.assertRaises(QualificationRefused) as refused:
            admit(self.ledger, self.campaign, 1, retry=True)
        self.assertEqual(refused.exception.code, "retry_exhausted")

    def test_campaign_and_window_caps(self):
        other = "openai/codex@codex-potato-qual/gpt-7-terra"
        self.ledger.acquire_lease(self.campaign, other, duration=timedelta(minutes=45),
                                  calls_cap=13)
        admit(self.ledger, self.campaign, 13)
        admit(self.ledger, self.campaign, 13, candidate=other)
        third = "openai/codex@codex-potato-qual/gpt-7-zeta"
        self.ledger.acquire_lease(self.campaign, third, duration=timedelta(minutes=45),
                                  calls_cap=13)
        with self.assertRaises(QualificationRefused) as refused:
            admit(self.ledger, self.campaign, 1, candidate=third)
        self.assertEqual(refused.exception.code, "campaign_cap")

    def test_window_is_sliding_across_campaigns(self):
        admit(self.ledger, self.campaign, 13)
        self.ledger.close_campaign(self.campaign, "completed")
        self.now += timedelta(hours=1)
        campaign = self.ledger.open_campaign(policy_sha256=POLICY,
                                             duration=timedelta(minutes=90), calls_cap=26)
        self.ledger.acquire_lease(campaign, "c2", duration=timedelta(minutes=45), calls_cap=13)
        with self.assertRaises(QualificationRefused) as refused:
            admit(self.ledger, campaign, 13, candidate="c2", window_cap=20)
        self.assertEqual(refused.exception.code, "window_cap")
        # 24 h plus tard, les appels de la première campagne sortent de la fenêtre.
        self.ledger.close_campaign(campaign, "completed")
        self.now += timedelta(hours=24)
        later = self.ledger.open_campaign(policy_sha256=POLICY,
                                          duration=timedelta(minutes=90), calls_cap=26)
        self.ledger.acquire_lease(later, "c3", duration=timedelta(minutes=45), calls_cap=13)
        self.assertEqual(len(admit(self.ledger, later, 13, candidate="c3", window_cap=20)), 13)

    def test_deadline_freshness_policy_and_lease_refusals(self):
        with self.assertRaises(QualificationRefused) as refused:
            admit(self.ledger, self.campaign, 1, precheck=lambda: "source_not_fresh")
        self.assertEqual(refused.exception.code, "source_not_fresh")
        with self.assertRaises(QualificationRefused) as refused:
            admit(self.ledger, self.campaign, 1, policy="b" * 64)
        self.assertEqual(refused.exception.code, "policy_changed")
        with self.assertRaises(QualificationRefused) as refused:
            self.ledger.acquire_lease(self.campaign, CANDIDATE,
                                      duration=timedelta(minutes=45), calls_cap=13)
        self.assertEqual(refused.exception.code, "lease_held")
        [hold] = admit(self.ledger, self.campaign, 1)
        self.now += timedelta(minutes=43)
        with self.assertRaises(QualificationRefused) as refused:
            admit(self.ledger, self.campaign, 1)
        self.assertEqual(refused.exception.code, "deadline_insufficient")
        # L'échéance est revérifiée à la revendication : provision rendue, rien lancé.
        with self.assertRaises(QualificationRefused) as refused:
            claim(self.ledger, hold)
        self.assertEqual(refused.exception.code, "deadline_insufficient")
        self.assertEqual(self.states(), {})

    def test_only_one_open_campaign_and_dead_owner_is_abandoned(self):
        with self.assertRaises(QualificationRefused) as refused:
            self.ledger.open_campaign(policy_sha256=POLICY, duration=timedelta(minutes=90),
                                      calls_cap=26)
        self.assertEqual(refused.exception.code, "campaign_running")
        successor = QualificationLedger(self.governor, now=lambda: self.now,
                                        owner={"pid": 2, "boot_id": "b", "process_start_id": "t"},
                                        owner_alive=lambda owner: False)
        campaign = successor.open_campaign(policy_sha256=POLICY,
                                           duration=timedelta(minutes=90), calls_cap=26)
        successor.acquire_lease(campaign, CANDIDATE, duration=timedelta(minutes=45),
                                calls_cap=13)
        connection = sqlite3.connect(self.root / "governor.db")
        try:
            rows = dict(connection.execute(
                "SELECT campaign_id, outcome FROM qualification_leases").fetchall())
        finally:
            connection.close()
        self.assertEqual(rows[self.campaign], "interrupted")


if __name__ == "__main__":
    unittest.main()
