"""Model Discovery hors ligne : découverte, doublons, origines de cache, quarantaine."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import os
import unittest
from datetime import timedelta

import model_discovery as discovery
import model_inventory as inventory
import potato
from model_selection import SelectionError, configured_profiles, parse_selection

try:  # exécuté depuis la racine ou depuis tests/
    from tests.discovery_fixtures import (
        NOW, SECRET_MARKERS, POTATO_PATH, ESC, cache_payload, model, DEFAULT_MODELS,
        Workspace,
    )
except ImportError:
    from discovery_fixtures import (
        NOW, SECRET_MARKERS, POTATO_PATH, ESC, cache_payload, model, DEFAULT_MODELS,
        Workspace,
    )


class DiscoveryTests(Workspace):
    def test_new_models_enter_quarantine_with_announcement_only(self):
        self.write_cache(cache_payload(DEFAULT_MODELS))
        result = self.discover()
        entries = self.entries(result)
        self.assertEqual(entries["gpt-6.1-sol"]["status"], "quarantined")
        self.assertEqual(entries["gpt-6.1-sol"]["candidate_id"],
                         f"openai/{POTATO_PATH}/gpt-6.1-sol")
        evidence = entries["gpt-6.1-sol"]["evidence"]
        self.assertEqual(evidence["announced"]["source"], "codex_models_cache")
        self.assertEqual(evidence["announced"]["observed_at"], "2026-10-08T15:00:00Z")
        self.assertEqual(evidence["announced"]["source_fetched_at"], "2026-10-08T14:00:00Z")
        # Annonce, probe et qualification restent trois preuves distinctes.
        self.assertIsNone(evidence["probe"])
        self.assertIsNone(evidence["qualification"])
        self.assertEqual(entries["gpt-reserve"]["evidence"]["announced"]["visibility"], "hide")
        self.assertEqual(sorted(result.new_candidates), [
            f"openai/{POTATO_PATH}/gpt-5.5", f"openai/{POTATO_PATH}/gpt-6.1-sol",
            f"openai/{POTATO_PATH}/gpt-reserve",
        ])
        source = self.source(result)
        self.assertEqual(source["last_attempt"]["state"], "fresh")
        self.assertEqual(source["last_valid"]["client_version"], "0.160.0")
        self.assertEqual(source["access_path"], POTATO_PATH)

    def test_existing_profile_is_recognized_not_quarantined(self):
        self.write_cache(cache_payload(DEFAULT_MODELS))
        entry = self.entries(self.discover())["gpt-5.6-sol"]
        self.assertEqual(entry["status"], "configured")
        self.assertEqual(entry["profile_ids"], ["codex-default"])

    def test_identity_includes_provider_and_access_path(self):
        self.write_cache(cache_payload([model("gpt-5.6-sol")]))
        # Le même modèle par un autre chemin d'accès n'est pas le profil existant.
        other_path = {"codex-other": {**self.profiles["codex-default"],
                                      "auth_ref": "codex-operator-home"}}
        result = discovery.discover(self.runtime, other_path, now=NOW)
        entry = self.entries(result)["gpt-5.6-sol"]
        self.assertEqual(entry["status"], "quarantined")
        self.assertEqual(entry["profile_ids"], [])

    def test_hints_keep_their_source_and_do_not_touch_profiles(self):
        upgrade = {"model": "gpt-6.1-sol", "retirement_at": "2026-10-14T19:00:00Z"}
        self.write_cache(cache_payload([model("gpt-5.6-sol", upgrade=upgrade)]))
        before = json.loads(json.dumps(self.profiles))
        result = self.discover()
        hint = self.entries(result)["gpt-5.6-sol"]["hints"][0]
        self.assertEqual(hint, {
            "kind": "retirement", "replacement_model": "gpt-6.1-sol",
            "retirement_at": "2026-10-14T19:00:00Z", "source": "codex_models_cache",
            "source_fetched_at": "2026-10-08T14:00:00Z", "observed_at": "2026-10-08T15:00:00Z",
        })
        self.assertEqual(self.profiles, before)
        lines = discovery.summary_lines(result)
        self.assertTrue(any("codex-default inchangé" in line and "cache Codex de Polvito" in line
                            for line in lines), lines)

    def test_no_secret_is_copied_or_displayed(self):
        self.write_cache(cache_payload(DEFAULT_MODELS))
        result = self.discover()
        stored = inventory.inventory_path(self.runtime).read_text()
        shown = "\n".join(discovery.render_inventory(result.inventory)
                          + discovery.summary_lines(result))
        for marker in (*SECRET_MARKERS, "migration_markdown", "retires soon", "texte libre"):
            self.assertNotIn(marker, stored)
            self.assertNotIn(marker, shown)

    def test_unexpected_model_values_are_ignored(self):
        self.write_cache(cache_payload([
            model("gpt-6.1-sol"), {"slug": "bad slug with spaces"}, {"slug": 42},
            "not-an-object", {"visibility": "list"}, model("gpt/6"), model("gpt" + ESC),
        ]))
        result = self.discover()
        self.assertEqual(list(self.entries(result)), ["gpt-6.1-sol"])
        self.assertEqual(self.source(result)["last_valid"]["ignored_count"], 6)


class DuplicateTests(Workspace):
    def test_duplicates_in_cache_are_merged(self):
        self.write_cache(cache_payload([model("gpt-6.1-sol"), model("gpt-6.1-sol"),
                                        model("GPT-6.1-Sol")]))
        result = self.discover()
        self.assertEqual(len(result.inventory["entries"]), 1)
        self.assertEqual(self.source(result)["last_valid"]["duplicate_count"], 2)

    def test_rediscovery_is_idempotent(self):
        self.write_cache(cache_payload(DEFAULT_MODELS))
        first = self.discover()
        second = self.discover(now=NOW + timedelta(minutes=30))
        self.assertEqual(second.new_candidates, [])
        self.assertEqual(len(second.inventory["entries"]), len(first.inventory["entries"]))
        entry = self.entries(second)["gpt-6.1-sol"]
        self.assertEqual(entry["first_seen_at"], "2026-10-08T15:00:00Z")
        self.assertEqual(entry["last_seen_at"], "2026-10-08T15:30:00Z")

    def test_inventory_rejects_duplicate_identity(self):
        self.write_cache(cache_payload([model("gpt-6.1-sol")]))
        payload = self.discover().inventory
        twin = json.loads(json.dumps(payload["entries"][0]))
        twin["model"] = "GPT-6.1-SOL"
        twin["candidate_id"] = f"openai/{POTATO_PATH}/GPT-6.1-SOL"
        payload["entries"].insert(0, twin)
        with self.assertRaisesRegex(inventory.InventoryError, "duplicate candidate"):
            inventory.validate_inventory(payload)


class CacheOriginTests(Workspace):
    """F2 : un cache alternatif n'est jamais rattaché aux profils de Potato."""

    def test_alternative_cache_gets_its_own_source_and_access_path(self):
        other = self.write_cache(cache_payload([model("gpt-5.6-sol"), model("gpt-7-private")]),
                                 self.base / "operator-cache.json")
        result = self.discover(codex_cache=other)
        entries = self.entries(result)
        # Même nom que codex-default, mais une autre origine : jamais « configured ».
        self.assertEqual(entries["gpt-5.6-sol"]["status"], "quarantined")
        self.assertEqual(entries["gpt-5.6-sol"]["profile_ids"], [])
        access = entries["gpt-5.6-sol"]["access_path"]
        self.assertRegex(access, r"^codex@alt-[0-9a-f]{12}$")
        source_ids = list(result.inventory["sources"])
        self.assertEqual(len(source_ids), 1)
        self.assertRegex(source_ids[0], r"^codex_models_cache:alt-[0-9a-f]{12}$")
        self.assertNotIn(discovery.CODEX_SOURCE, result.inventory["sources"])

    def test_environment_override_is_also_alternative(self):
        other = self.write_cache(cache_payload([model("gpt-5.6-sol")]), self.base / "env.json")
        os.environ[discovery.CODEX_CACHE_ENV] = str(other)
        entry = self.entries(self.discover())["gpt-5.6-sol"]
        self.assertEqual(entry["status"], "quarantined")
        self.assertNotEqual(entry["access_path"], POTATO_PATH)

    def test_explicit_path_to_potato_cache_keeps_potato_origin(self):
        self.write_cache(cache_payload([model("gpt-5.6-sol")]))
        link = self.base / "link.json"
        link.symlink_to(self.cache)
        entry = self.entries(self.discover(codex_cache=link))["gpt-5.6-sol"]
        self.assertEqual(entry["status"], "configured")
        self.assertEqual(entry["access_path"], POTATO_PATH)

    def test_two_origins_never_merge(self):
        self.write_cache(cache_payload([model("gpt-6.1-sol")]))
        other = self.write_cache(cache_payload([model("gpt-6.1-sol")]), self.base / "other.json")
        self.discover()
        result = self.discover(codex_cache=other)
        ids = sorted(entry["candidate_id"] for entry in result.inventory["entries"])
        self.assertEqual(len(ids), 2)
        self.assertEqual(len(result.inventory["sources"]), 2)
        self.assertEqual(len({entry["access_path"] for entry in result.inventory["entries"]}), 2)

    def test_entry_must_match_its_source_origin(self):
        other = self.write_cache(cache_payload([model("gpt-6.1-sol")]), self.base / "other.json")
        payload = self.discover(codex_cache=other).inventory
        entry = payload["entries"][0]
        entry["access_path"] = POTATO_PATH
        entry["candidate_id"] = f"openai/{POTATO_PATH}/gpt-6.1-sol"
        with self.assertRaisesRegex(inventory.InventoryError, "differs from its source"):
            inventory.validate_inventory(payload)

    def test_origin_is_derived_from_location_not_content(self):
        other = self.write_cache(cache_payload([model("gpt-6.1-sol")]), self.base / "other.json")
        first = discovery.codex_origin(other)
        self.write_cache(cache_payload([model("gpt-6.1-sol")], identity={"email": "x@y"}), other)
        self.assertEqual(discovery.codex_origin(other), first)


class QuarantineTests(Workspace):
    def test_candidates_never_become_selectable(self):
        self.write_cache(cache_payload(DEFAULT_MODELS))
        os.environ["POTATO_RUNTIME_ROOT"] = str(self.runtime)
        before_profiles = potato._active_profiles()
        before_registry = sorted(potato._active_registry().profiles)
        self.discover()
        self.assertTrue(inventory.inventory_path(self.runtime).is_file())
        self.assertEqual(potato._active_profiles(), before_profiles)
        self.assertEqual(sorted(potato._active_registry().profiles), before_registry)
        known = {item["id"] for item in configured_profiles(potato._active_profiles())}
        self.assertNotIn("gpt-6.1-sol", known)
        with self.assertRaisesRegex(SelectionError, "inconnu"):
            parse_selection(f"openai/{POTATO_PATH}/gpt-6.1-sol,codex-default",
                            potato._active_profiles())

    def test_inventory_refuses_malformed_or_unbacked_qualification_evidence(self):
        self.write_cache(cache_payload([model("gpt-6.1-sol")]))
        payload = self.discover().inventory
        self.assertEqual(payload["entries"][0]["qualification_state"], "never_attempted")
        # Une preuve informe, ou une preuve sans état de qualification cohérent, est refusée.
        payload["entries"][0]["evidence"]["qualification"] = {"qualified": True}
        with self.assertRaisesRegex(inventory.InventoryError, "keys must be"):
            inventory.validate_inventory(payload)
        payload["entries"][0]["evidence"]["qualification"] = None
        payload["entries"][0]["qualification_state"] = "admissible"
        with self.assertRaisesRegex(inventory.InventoryError, "disagree"):
            inventory.validate_inventory(payload)

    def test_unknown_status_is_rejected(self):
        self.write_cache(cache_payload([model("gpt-6.1-sol")]))
        payload = self.discover().inventory
        payload["entries"][0]["status"] = "qualified"
        with self.assertRaisesRegex(inventory.InventoryError, "unknown status"):
            inventory.validate_inventory(payload)


if __name__ == "__main__":
    unittest.main()
