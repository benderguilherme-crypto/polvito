"""Model Discovery : caches invalides, historique des sources, fichiers spéciaux, terminal."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import io
import json
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from datetime import timedelta
from pathlib import Path

import codex_model_cache
import model_discovery as discovery
import model_inventory as inventory
import potato
from final_report_render import terminal_safe

try:  # exécuté depuis la racine ou depuis tests/
    from tests.discovery_fixtures import (
        ROOT, NOW, ESC, stamp, cache_payload, model, DEFAULT_MODELS, Workspace,
    )
except ImportError:
    from discovery_fixtures import (
        ROOT, NOW, ESC, stamp, cache_payload, model, DEFAULT_MODELS, Workspace,
    )


class InvalidCacheTests(Workspace):
    def seeded(self):
        self.write_cache(cache_payload(DEFAULT_MODELS))
        return self.discover().inventory

    def assert_unknown_after_seed(self, state):
        before = inventory.load_inventory(self.runtime)
        result = self.discover(now=NOW + timedelta(minutes=5))
        source = self.source(result)
        self.assertEqual(source["last_attempt"]["state"], state)
        # État inconnu : aucune entrée modifiée, aucun retrait déduit, et la
        # dernière liste valide reste enregistrée avec ses dates.
        self.assertEqual(result.inventory["entries"], before["entries"])
        self.assertEqual(source["last_valid"], before["sources"]["codex_models_cache"]["last_valid"])
        self.assertEqual(result.new_candidates, [])
        self.assertTrue(any("état inconnu" in line or "ignoré" in line
                            for line in discovery.summary_lines(result)))
        return result

    def test_missing_cache(self):
        self.seeded()
        self.cache.unlink()
        self.assert_unknown_after_seed("missing")

    def test_unreadable_json(self):
        self.seeded()
        self.write_cache("{not json")
        self.assert_unknown_after_seed("unreadable")

    def test_unexpected_shape(self):
        self.seeded()
        self.write_cache(json.dumps({"models": {"gpt-6.1-sol": {}}}))
        self.assert_unknown_after_seed("unreadable")

    def test_stale_cache(self):
        self.seeded()
        self.write_cache(cache_payload([], fetched_at="2026-09-01T00:00:00Z"))
        self.assert_unknown_after_seed("stale")

    def test_undated_and_future_cache(self):
        self.seeded()
        payload = cache_payload([model("gpt-9")])
        del payload["fetched_at"]
        self.write_cache(payload)
        self.assert_unknown_after_seed("undated")
        self.write_cache(cache_payload([model("gpt-9")], fetched_at="2027-01-01T00:00:00Z"))
        self.assert_unknown_after_seed("undated")

    def test_oversized_cache(self):
        self.seeded()
        self.write_cache(b" " * (codex_model_cache.MAX_CACHE_BYTES + 1))
        self.assert_unknown_after_seed("unreadable")

    def test_missing_cache_on_first_run_records_unknown_only(self):
        result = self.discover()
        self.assertEqual(result.inventory["entries"], [])
        source = self.source(result)
        self.assertEqual(source["last_attempt"]["state"], "missing")
        self.assertIsNone(source["last_valid"])
        self.assertEqual(discovery.summary_lines(result),
                         ["modèles (hors ligne) : cache Codex de Polvito absent — état inconnu."])

    def test_model_absent_from_fresh_list_is_not_retired(self):
        self.seeded()
        self.write_cache(cache_payload([model("gpt-5.6-sol")],
                                       fetched_at=stamp(NOW - timedelta(minutes=30))))
        entry = self.entries(self.discover(now=NOW + timedelta(minutes=5)))["gpt-6.1-sol"]
        self.assertEqual(entry["status"], "quarantined")
        self.assertFalse(entry["evidence"]["announced"]["listed_in_latest"])
        self.assertEqual(entry["last_seen_at"], "2026-10-08T15:00:00Z")
        self.assertEqual(entry["hints"], [])

    def test_corrupted_inventory_is_never_overwritten(self):
        self.runtime.mkdir(parents=True)
        path = inventory.inventory_path(self.runtime)
        path.write_text("{broken")
        self.write_cache(cache_payload(DEFAULT_MODELS))
        with self.assertRaises(inventory.InventoryError):
            self.discover()
        self.assertEqual(path.read_text(), "{broken")
        notices = discovery.offline_notices(self.runtime, self.profiles)
        self.assertIn("inventaire non mis à jour", notices[0])
        self.assertEqual(path.read_text(), "{broken")

    def test_unknown_schema_version_is_rejected(self):
        self.runtime.mkdir(parents=True)
        for schema in ("potato.model_inventory.v1", "potato.model_inventory.v4"):
            inventory.inventory_path(self.runtime).write_text(json.dumps(
                {"schema": schema, "sources": {}, "entries": []}))
            with self.assertRaisesRegex(inventory.InventoryError, "unsupported inventory schema"):
                inventory.load_inventory(self.runtime)


class SourceHistoryTests(Workspace):
    """F5–F6 : une lecture plus ancienne ou vide ne remplace pas la dernière liste valide."""

    def test_older_list_does_not_replace_newer_one(self):
        upgrade = {"model": "gpt-6.1-sol", "retirement_at": "2026-12-01T00:00:00Z"}
        self.write_cache(cache_payload([model("gpt-5.6-sol", upgrade=upgrade),
                                        model("gpt-6.1-sol")]))
        before = self.discover().inventory
        self.write_cache(cache_payload([model("gpt-5.6-sol")],
                                       fetched_at=stamp(NOW - timedelta(days=2))))
        result = self.discover(now=NOW + timedelta(minutes=5))
        source = self.source(result)
        self.assertEqual(source["last_attempt"]["state"], "superseded")
        self.assertEqual(source["last_attempt"]["fetched_at"], "2026-10-06T15:00:00Z")
        self.assertEqual(source["last_valid"]["fetched_at"], "2026-10-08T14:00:00Z")
        self.assertEqual(result.inventory["entries"], before["entries"])
        self.assertEqual(self.entries(result)["gpt-5.6-sol"]["hints"][0]["retirement_at"],
                         "2026-12-01T00:00:00Z")

    def test_same_list_read_again_is_accepted(self):
        self.write_cache(cache_payload(DEFAULT_MODELS))
        self.discover()
        result = self.discover(now=NOW + timedelta(minutes=5))
        self.assertEqual(self.source(result)["last_attempt"]["state"], "fresh")

    def test_empty_list_is_unknown_not_absence(self):
        before = self.write_cache(cache_payload(DEFAULT_MODELS)) and self.discover().inventory
        self.write_cache(cache_payload([], fetched_at=stamp(NOW - timedelta(minutes=1))))
        result = self.discover(now=NOW + timedelta(minutes=5))
        self.assertEqual(self.source(result)["last_attempt"]["state"], "empty")
        self.assertEqual(result.inventory["entries"], before["entries"])
        self.assertTrue(all(entry["evidence"]["announced"]["listed_in_latest"]
                            for entry in result.inventory["entries"]))

    def test_unknown_source_keeps_last_valid_list_visible(self):
        self.write_cache(cache_payload(DEFAULT_MODELS))
        self.discover()
        self.cache.unlink()
        result = self.discover(now=NOW + timedelta(minutes=5))
        valid = self.source(result)["last_valid"]
        self.assertEqual((valid["fetched_at"], valid["client_version"], valid["model_count"]),
                         ("2026-10-08T14:00:00Z", "0.160.0", 4))
        shown = "\n".join(discovery.render_inventory(result.inventory))
        self.assertIn("absent — état inconnu", shown)
        self.assertIn("Dernière liste valide : du 2026-10-08T14:00:00Z", shown)


class SpecialFileTests(Workspace):
    """F4 : un fichier spécial est refusé sans jamais bloquer."""

    @unittest.skipUnless(hasattr(os, "mkfifo"), "FIFO POSIX")
    def test_fifo_is_refused_without_blocking(self):
        fifo = self.base / "fifo.json"
        os.mkfifo(fifo)
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import model_discovery as d; "
                "print(d.read_codex_cache(sys.argv[2]).detail)")
        completed = subprocess.run([sys.executable, "-c", code, str(ROOT), str(fifo)],
                                   capture_output=True, text=True, timeout=20)
        self.assertEqual(completed.stdout.strip(), "fichier spécial refusé", completed.stderr)

    def test_directory_and_device_are_refused(self):
        for path in (self.base, Path(os.devnull)):
            observation = discovery.read_codex_cache(path, now=NOW)
            self.assertEqual(observation.state, "unreadable")
            self.assertEqual(observation.detail, "fichier spécial refusé")


class TerminalSafetyTests(Workspace):
    """F1 : aucun texte enregistré ou affiché ne peut piloter le terminal."""

    def tampered(self, mutate):
        self.write_cache(cache_payload(DEFAULT_MODELS))
        payload = json.loads(json.dumps(self.discover().inventory))
        mutate(payload)
        return payload

    def test_validation_rejects_control_text_everywhere(self):
        def hint_source(payload):
            payload["entries"][0]["hints"] = [{
                "kind": "retirement", "replacement_model": None,
                "retirement_at": "2026-10-14T19:00:00Z", "source": "codex_models_cache" + ESC,
                "source_fetched_at": None, "observed_at": "2026-10-08T15:00:00Z"}]

        def rename_source(payload):
            payload["sources"]["codex" + ESC] = payload["sources"].pop("codex_models_cache")

        mutations = {
            "location": lambda p: p["sources"]["codex_models_cache"].update(location="x" + ESC),
            "detail": lambda p: p["sources"]["codex_models_cache"]["last_attempt"].update(
                detail="x‮y"),
            "source id": rename_source,
            "hint source": hint_source,
            "profile id": lambda p: p["entries"][2].update(profile_ids=["codex" + ESC]),
            "client version": lambda p: p["sources"]["codex_models_cache"]["last_valid"].update(
                client_version="0.1\n"),
        }
        for name, mutate in mutations.items():
            with self.subTest(field=name), self.assertRaises(inventory.InventoryError):
                inventory.validate_inventory(self.tampered(mutate))

    def test_validation_matches_terminal_safe(self):
        for code in [*range(0, 0x20), *range(0x7f, 0xa0), 0x061c, *range(0x200b, 0x2010),
                     *range(0x2028, 0x202f), *range(0x2060, 0x206a), 0xfeff]:
            character = chr(code)
            if terminal_safe(f"a{character}b") != f"a{character}b" or character in "\n\t":
                self.assertFalse(inventory.is_safe_text(f"a{character}b"), hex(code))

    def test_tampered_inventory_is_never_displayed_raw(self):
        self.runtime.mkdir(parents=True, exist_ok=True)
        payload = self.tampered(lambda p: p["entries"][2]["hints"].append({
            "kind": "retirement", "replacement_model": None,
            "retirement_at": "2026-10-14T19:00:00Z", "source": "codex_models_cache" + ESC,
            "source_fetched_at": None, "observed_at": "2026-10-08T15:00:00Z"}))
        inventory.inventory_path(self.runtime).write_text(json.dumps(payload))
        self.cache.unlink()
        outputs = []
        for run in (
            lambda: potato._offline_model_discovery(str(self.runtime)),
            lambda: potato.run_model_inventory_command(
                "inventory", ["--runtime-root", str(self.runtime)]),
        ):
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                try:
                    run()
                except SystemExit as stop:
                    buffer.write(str(stop.code))
            outputs.append(buffer.getvalue())
        for output in outputs:
            self.assertNotIn("\x1b", output)
            self.assertNotIn("\x07", output)
        self.assertIn("inventaire", outputs[1])

    def test_error_messages_are_neutralized(self):
        runtime = self.base / ("rt" + ESC)
        runtime.mkdir()
        inventory.inventory_path(runtime).write_text("{broken")
        notices = discovery.offline_notices(runtime, self.profiles)
        self.assertIn("inventaire non mis à jour", notices[0])
        self.assertNotIn("\x1b", notices[0])
        with self.assertRaises(SystemExit) as stop:
            potato.run_model_inventory_command("inventory", ["--runtime-root", str(runtime)])
        self.assertNotIn("\x1b", str(stop.exception.code))

    def test_unsafe_cache_location_is_not_copied(self):
        odd = self.base / ("cache" + ESC + ".json")
        self.write_cache(cache_payload([model("gpt-6.1-sol")]), odd)
        result = self.discover(codex_cache=odd)
        source = next(iter(result.inventory["sources"].values()))
        self.assertEqual(source["location"], "(emplacement non affichable)")


if __name__ == "__main__":
    unittest.main()
