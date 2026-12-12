"""Pool de compte partagé : limite de référence quel que soit l'ordre des profils.

Régression de l'essai réel du 10 oct 2026 : sous une sélection explicite
« profil auto-qualifié, codex-default », le registre reconstruit prenait les
limites de `codex:account` dans le premier profil (le profil auto, bridé à 1
appel) ; la seconde proposition parallèle était refusée. Aucun modèle n'est
appelé ; le runtime et le governor sont temporaires.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import copy
import os
import pickle
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

import auto_qualification
import potato
from governor import BudgetRefused, ConcurrencyLimitReached, ResourceGovernor
from qualification_ledger import QualificationLedger, QualificationRefused
from registry import load_registry

AUTO = "auto-codex-qual-gpt-7-sol-0123456789"
POOL = "codex:account"
NOW = datetime(2026, 10, 10, 15, 0, tzinfo=UTC)


def auto_profile():
    """Profil admis tel que `auto_profiles.build_profile` le construit (quota bridé à 1)."""
    profile = copy.deepcopy(potato.CONFIG["profiles"]["codex-default"])
    profile.update(id=AUTO, model="gpt-7-sol", auth_ref="codex-potato-qual")
    profile["options"] = {**profile["options"], "auto_qualified": True,
                          "join_provider_pools": False,
                          "quota": {"max_concurrency": 1, "account_max_concurrency": 4,
                                    "max_retries": 1, "backoff_seconds": 1}}
    return profile


class AccountPoolTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="potato-pool-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        environment = mock.patch.dict(os.environ, {"POTATO_RUNTIME_ROOT": str(self.root)})
        environment.start()
        self.addCleanup(environment.stop)
        patcher = mock.patch.object(potato, "_auto_profiles", return_value={AUTO: auto_profile()})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.reference = dict(load_registry(potato.ROOT).pools[POOL].limits)

    def candidate(self, registry, profile_id):
        binding = registry.bindings[registry.profiles[profile_id].access_binding_id]
        return {"profile_id": profile_id, "access_binding_id": binding.id,
                "pool_ids": binding.pool_ids,
                "pool_limits": {pool: registry.pools[pool].limits for pool in binding.pool_ids}}

    def test_reference_limit_is_independent_of_the_selection_order(self):
        self.assertGreater(self.reference["max_concurrency"], 1)
        for order in ([AUTO, "codex-default"], ["codex-default", AUTO]):
            with self.subTest(order=order), potato._selected_profiles(order):
                registry = potato._active_registry()
                self.assertEqual(dict(registry.pools[POOL].limits), self.reference)
                # Le profil garde ses propres limites ; seul le pool est de référence.
                self.assertEqual(registry.profiles[AUTO].execution_limits["max_concurrency"], 1)

    def test_two_parallel_proposals_are_funded_in_both_orders(self):
        for index, order in enumerate(([AUTO, "codex-default"], ["codex-default", AUTO])):
            with self.subTest(order=order), potato._selected_profiles(order):
                registry = potato._active_registry()
                governor = ResourceGovernor(self.root / f"governor-{index}")
                run = f"run-{index}"
                governor.admit_run(run, scope="run")
                for anchor, profile_id in enumerate(order):
                    governor.reserve(self.candidate(registry, profile_id), root_run_id=run,
                                     run_id=run, store_path="", anchor_kind="adhoc",
                                     anchor_id=f"proposal-{anchor}")
                with governor._connection() as connection:
                    self.assertEqual(connection.execute(
                        "SELECT COUNT(*) FROM reservations WHERE root_run_id=?"
                        " AND state='proposed'", (run,)).fetchone()[0], 2)

    def test_full_pool_is_reported_as_a_concurrency_limit_with_its_pool(self):
        governor = ResourceGovernor(self.root / "governor")
        governor.admit_run("run", scope="run")
        candidate = {"profile_id": "codex-default", "access_binding_id": "codex-default:access",
                     "pool_ids": (POOL,), "pool_limits": {POOL: {"max_concurrency": 1}}}
        governor.reserve(candidate, root_run_id="run", run_id="run", store_path="",
                         anchor_kind="adhoc", anchor_id="a1")
        with self.assertRaises(ConcurrencyLimitReached) as refused:
            governor.reserve(candidate, root_run_id="run", run_id="run", store_path="",
                             anchor_kind="adhoc", anchor_id="a2")
        self.assertIsInstance(refused.exception, BudgetRefused)
        self.assertEqual(str(refused.exception), f"limite de concurrence atteinte (pool {POOL})")
        self.assertNotIn("budget", str(refused.exception).lower())
        self.assertIsInstance(governor.concurrency_refusal(candidate, root_run_id="run"),
                              ConcurrencyLimitReached)

    def test_qualification_campaign_keeps_one_call_in_flight(self):
        pool_ids, pool_limits = auto_qualification._account_pools(
            {AUTO: auto_profile(), **potato.CONFIG["profiles"]})
        self.assertEqual(pool_ids, (POOL,))
        self.assertEqual(dict(pool_limits[POOL]), self.reference)
        ledger = QualificationLedger(ResourceGovernor(self.root / "qual"), now=lambda: NOW,
                                     owner={"pid": 1, "boot_id": "b", "process_start_id": "s"},
                                     owner_alive=lambda owner: True)
        campaign = ledger.open_campaign(policy_sha256="a" * 64, duration=timedelta(hours=1),
                                        calls_cap=13)
        ledger.acquire_lease(campaign, "openai/codex@codex-potato-qual/gpt-7-sol",
                             duration=timedelta(minutes=45), calls_cap=13)
        first, second = ledger.admit_stage(
            campaign_id=campaign, candidate_id="openai/codex@codex-potato-qual/gpt-7-sol",
            profile_id="qual-candidate", stage="base",
            cases=[("read_workspace", "a"), ("read_workspace", "b")], policy_sha256="a" * 64,
            candidate_cap=13, window_cap=36, window=timedelta(hours=24),
            call_timeout=timedelta(seconds=180), retry=False, precheck=lambda: None)
        options = dict(profile_id="qual-candidate", call_timeout=timedelta(seconds=180),
                       pool_ids=pool_ids, pool_limits=pool_limits)
        ledger.claim(first, **options)
        with self.assertRaises(QualificationRefused) as refused:
            ledger.claim(second, **options)
        self.assertEqual(refused.exception.code, "concurrency_exhausted")


class RefusalTransportTests(unittest.TestCase):
    """Un refus du governor garde ses champs et son message une fois copié ou sérialisé
    (avant correction : message doublé « pool limite de concurrence atteinte (pool …) »)."""

    def test_refusals_survive_pickle_and_copy_unchanged(self):
        refusals = (ConcurrencyLimitReached(POOL), QualificationRefused("probe_failed", "x"),
                    QualificationRefused("probe_failed"), BudgetRefused("budget_exhausted"))
        for refusal in refusals:
            for label, transport in (("pickle", lambda e: pickle.loads(pickle.dumps(e))),
                                     ("copy", copy.copy), ("deepcopy", copy.deepcopy)):
                with self.subTest(refusal=type(refusal).__name__, transport=label):
                    restored = transport(refusal)
                    self.assertIs(type(restored), type(refusal))
                    self.assertEqual((restored.args, str(restored), restored.__dict__),
                                     (refusal.args, str(refusal), refusal.__dict__))
        self.assertEqual(pickle.loads(pickle.dumps(refusals[0])).pool_id, POOL)


if __name__ == "__main__":
    unittest.main()
