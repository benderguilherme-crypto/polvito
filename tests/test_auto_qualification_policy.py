"""Politique d'auto-qualification et migration de l'inventaire v2 → v3."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

import auto_qualification_policy as policies
import model_discovery
import model_inventory as inventory
from qualification_fixtures import QualWorkspace

NOW = datetime(2026, 10, 8, 15, 0, tzinfo=UTC)


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="potato-policy-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_disabled_by_default_without_creating_anything(self):
        policy = policies.load_policy(self.root)
        self.assertFalse(policy["enabled"])
        self.assertEqual(policies.inactive_reason(policy, NOW), "policy_disabled")
        self.assertFalse(policy["writer_capabilities"])
        self.assertFalse(policy["join_provider_pools"])
        self.assertEqual(policy["budget"]["max_calls_per_candidate"], 13)
        self.assertEqual(policy["budget"]["max_calls_per_campaign"], 26)
        self.assertEqual(policy["budget"]["max_calls_per_window"], 36)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_enable_is_dated_and_bounded_then_expires(self):
        policy = policies.enable(self.root, days=14, now=NOW)
        self.assertIsNone(policies.inactive_reason(policy, NOW + timedelta(days=13)))
        self.assertEqual(policies.inactive_reason(policy, NOW + timedelta(days=14)),
                         "policy_expired")
        with self.assertRaises(policies.PolicyError):
            policies.enable(self.root, days=31, now=NOW)
        self.assertFalse(policies.disable(self.root)["enabled"])

    def test_ceilings_and_closed_options_cannot_be_raised(self):
        policies.enable(self.root, days=3, now=NOW)
        changes = {
            ("budget", "max_calls_per_candidate"): 14,
            ("budget", "max_calls_per_campaign"): 27,
            ("budget", "max_calls_per_window"): 37,
            ("retry", "infra_retries"): 2,
            ("durations", "candidate_minutes"): 46,
            ("writer_capabilities",): True,
            ("join_provider_pools",): True,
            ("concurrency",): 2,
            ("allowed", "access_paths"): ["codex@codex-potato-home"],
        }
        for path, value in changes.items():
            with self.subTest(path=path):
                policy = policies.load_policy(self.root)
                target = policy
                for key in path[:-1]:
                    target = target[key]
                target[path[-1]] = value
                with self.assertRaises(policies.PolicyError):
                    policies.validate_policy(policy)

    def test_invalid_file_is_an_error_not_a_silent_default(self):
        policies.policy_path(self.root).write_text("{broken")
        with self.assertRaises(policies.PolicyError):
            policies.load_policy(self.root)

    def test_model_patterns(self):
        policy = policies.default_policy()
        policy["allowed"]["model_exclude"] = ["*-mini"]
        self.assertTrue(policies.model_allowed(policy, "gpt-7-sol"))
        self.assertFalse(policies.model_allowed(policy, "gpt-7-sol-mini"))


class MigrationTests(QualWorkspace):
    def v2_inventory(self):
        """Inventaire tel que l'écrit 56404f7 (v2), produit par une vraie découverte."""
        self.write_qual_cache(["gpt-7-sol", "gpt-7-terra"])
        from codex_model_cache import qual_origin, read_codex_cache

        observation = read_codex_cache(origin=qual_origin(), now=self.now)
        result = model_discovery.discover(self.runtime, {}, now=self.now, persist=False,
                                          observations=(observation,))
        payload = json.loads(json.dumps(result.inventory))
        payload["schema"] = inventory.SCHEMA_V2
        for entry in payload["entries"]:
            del entry["qualification_state"]
        self.runtime.mkdir(parents=True, exist_ok=True)
        inventory.inventory_path(self.runtime).write_text(json.dumps(payload))
        return payload

    def test_v2_is_read_in_memory_with_announcements_and_no_fabricated_evidence(self):
        v2 = self.v2_inventory()
        raw = inventory.inventory_path(self.runtime).read_bytes()
        migrated = inventory.load_inventory(self.runtime)
        self.assertEqual(inventory.inventory_path(self.runtime).read_bytes(), raw)
        self.assertEqual(migrated["schema"], inventory.SCHEMA)
        self.assertEqual(migrated["sources"], v2["sources"])
        for before, after in zip(v2["entries"], migrated["entries"]):
            self.assertEqual(after["evidence"]["announced"], before["evidence"]["announced"])
            self.assertEqual(after["hints"], before["hints"])
            self.assertEqual(after["first_seen_at"], before["first_seen_at"])
            self.assertIsNone(after["evidence"]["probe"])
            self.assertIsNone(after["evidence"]["qualification"])
            self.assertEqual(after["qualification_state"], "never_attempted")

    def test_first_v3_write_keeps_a_v2_backup(self):
        self.v2_inventory()
        raw = inventory.inventory_path(self.runtime).read_bytes()
        inventory.update_inventory(self.runtime, lambda current: current)
        backups = list(self.runtime.glob(inventory.BACKUP_PREFIX + "*.json"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), raw)
        self.assertEqual(json.loads(inventory.inventory_path(self.runtime).read_text())["schema"],
                         inventory.SCHEMA)
        inventory.update_inventory(self.runtime, lambda current: current)
        self.assertEqual(len(list(self.runtime.glob(inventory.BACKUP_PREFIX + "*.json"))), 1)

    def test_v2_with_evidence_or_v1_is_refused(self):
        v2 = self.v2_inventory()
        v2["entries"][0]["evidence"]["probe"] = {"ok": True}
        inventory.inventory_path(self.runtime).write_text(json.dumps(v2))
        with self.assertRaises(inventory.InventoryError):
            inventory.load_inventory(self.runtime)
        inventory.inventory_path(self.runtime).write_text(json.dumps(
            {"schema": "potato.model_inventory.v1", "sources": {}, "entries": []}))
        with self.assertRaisesRegex(inventory.InventoryError, "unsupported"):
            inventory.load_inventory(self.runtime)


if __name__ == "__main__":
    unittest.main()
