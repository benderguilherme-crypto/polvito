"""Model Discovery : concurrence, compatibilité, entrées de sélection, notices."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import io
import json
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from unittest import mock

import model_discovery as discovery
import model_inventory as inventory
import potato
from model_selection import SelectionError, configured_profiles

try:  # exécuté depuis la racine ou depuis tests/
    from tests.discovery_fixtures import (
        ROOT, ESC, cache_payload, model, DEFAULT_MODELS, Workspace,
    )
except ImportError:
    from discovery_fixtures import (
        ROOT, ESC, cache_payload, model, DEFAULT_MODELS, Workspace,
    )


CHILD = """
import sys
from datetime import UTC, datetime
sys.path.insert(0, sys.argv[1])
import model_discovery
model_discovery.discover(sys.argv[2], {}, codex_cache=sys.argv[3],
                         now=datetime(2026, 10, 8, 15, 0, tzinfo=UTC))
"""


class ConcurrencyTests(Workspace):
    def test_concurrent_discoveries_lose_no_candidate(self):
        caches = []
        for index in range(8):
            path = self.base / f"cache-{index}.json"
            path.write_text(json.dumps(cache_payload([model(f"gpt-test-{index}")])))
            caches.append(path)
        children = [
            subprocess.Popen([sys.executable, "-c", CHILD, str(ROOT), str(self.runtime),
                              str(path)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            for path in caches
        ]
        for child in children:
            _, stderr = child.communicate(timeout=60)
            self.assertEqual(child.returncode, 0, stderr.decode())
        payload = inventory.load_inventory(self.runtime)
        self.assertEqual(sorted(entry["model"] for entry in payload["entries"]),
                         [f"gpt-test-{index}" for index in range(8)])
        self.assertEqual(len(payload["sources"]), 8)
        leftovers = [item.name for item in self.runtime.iterdir()
                     if item.name.startswith(".model_inventory.json.")]
        self.assertEqual(leftovers, [])

    @unittest.skipUnless(os.name == "posix", "verrou POSIX")
    def test_held_lock_times_out_without_writing(self):
        import fcntl

        self.runtime.mkdir(parents=True)
        lock = inventory.inventory_path(self.runtime).with_name("model_inventory.json.lock")
        with open(lock, "a+b") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            with self.assertRaises(inventory.InventoryBusy):
                inventory.update_inventory(self.runtime, lambda current: current, timeout=0.1)
        self.assertFalse(inventory.inventory_path(self.runtime).exists())

    def test_failed_change_leaves_previous_inventory(self):
        self.write_cache(cache_payload([model("gpt-6.1-sol")]))
        self.discover()
        path = inventory.inventory_path(self.runtime)
        before = path.read_bytes()

        def broken(current):
            current["entries"][0]["status"] = "selectable"
            return current

        with self.assertRaises(inventory.InventoryError):
            inventory.update_inventory(self.runtime, broken)
        self.assertEqual(path.read_bytes(), before)

    def test_replacement_is_made_durable(self):
        self.write_cache(cache_payload([model("gpt-6.1-sol")]))
        with mock.patch.object(inventory, "sync_canonical_file") as sync:
            self.discover()
        sync.assert_called_once_with(inventory.inventory_path(self.runtime))


class CompatibilityTests(Workspace):
    def test_router_json_is_untouched(self):
        before = (ROOT / "router.json").read_bytes()
        self.write_cache(cache_payload(DEFAULT_MODELS))
        with redirect_stdout(io.StringIO()):
            potato.run_model_inventory_command("discover", ["--runtime-root", str(self.runtime)])
        self.assertEqual((ROOT / "router.json").read_bytes(), before)

    def test_models_catalog_unchanged_by_inventory(self):
        def catalog():
            with redirect_stdout(io.StringIO()) as output:
                potato.run_models_command(["--json"])
            return output.getvalue()

        before = catalog()
        self.write_cache(cache_payload(DEFAULT_MODELS))
        os.environ["POTATO_RUNTIME_ROOT"] = str(self.runtime)
        self.discover()
        self.assertEqual(catalog(), before)

    def test_inventory_command_reads_without_discovering(self):
        with redirect_stdout(io.StringIO()) as output:
            payload = potato.run_model_inventory_command(
                "inventory", ["--runtime-root", str(self.runtime)])
        self.assertEqual(payload, inventory.empty_inventory())
        self.assertIn("Aucune découverte enregistrée", output.getvalue())
        self.assertFalse(inventory.inventory_path(self.runtime).exists())

    def test_run_hook_informs_without_changing_choice(self):
        self.write_cache(cache_payload(DEFAULT_MODELS))
        with redirect_stdout(io.StringIO()) as output:
            potato._offline_model_discovery(str(self.runtime))
        self.assertIn("en quarantaine, non sélectionnable", output.getvalue())
        self.assertTrue(inventory.inventory_path(self.runtime).is_file())

    def test_dry_run_hook_writes_nothing_not_even_a_lock(self):
        self.write_cache(cache_payload(DEFAULT_MODELS))
        self.runtime.mkdir()
        with redirect_stdout(io.StringIO()):
            potato._offline_model_discovery(str(self.runtime), persist=False)
        self.assertEqual(list(self.runtime.iterdir()), [])

    def test_run_hook_never_raises(self):
        with mock.patch.object(discovery, "discover", side_effect=RuntimeError("boom")), \
                redirect_stdout(io.StringIO()) as output:
            potato._offline_model_discovery(str(self.runtime))
        self.assertIn("découverte ignorée (RuntimeError)", output.getvalue())

    def test_run_with_pool_runs_discovery_before_selection(self):
        calls = []
        with mock.patch.object(potato, "_offline_model_discovery",
                               side_effect=lambda *a, **k: calls.append(("discover", k))), \
                mock.patch.object(potato, "_prepare_models",
                                  side_effect=lambda *a, **k: calls.append(("prepare", None))
                                  or None), \
                mock.patch.object(potato, "_deferred_pool", return_value=None), \
                mock.patch.object(potato, "_dry_run_route"), \
                redirect_stdout(io.StringIO()):
            potato._run_with_pool("demande", models_argument=None, workspace=str(self.base),
                                  runtime_root=str(self.runtime), recipes=None, dry_run=True)
        self.assertEqual(calls, [("discover", {"persist": False}), ("prepare", None)])


class SelectionEntryTests(Workspace):
    """F3 : missions, reprises et replanifications passent par la découverte."""

    def test_selection_funnel_discovers_before_choosing(self):
        calls = []

        def recorded(*args, **kwargs):
            calls.append(("discover", kwargs.get("persist")))

        for verify in (True, False):
            calls.clear()
            with mock.patch.object(potato, "_offline_model_discovery", side_effect=recorded), \
                    mock.patch("model_selection.resolve_selection",
                               side_effect=lambda *a, **k: calls.append(("select", None))
                               or (_ for _ in ()).throw(SelectionError("stop"))), \
                    redirect_stdout(io.StringIO()), self.assertRaises(BaseException):
                potato._select_verify_and_plan(
                    [], "codex-default,claude-default", str(self.base), str(self.runtime),
                    interactive=False, verify=verify)
            self.assertEqual(calls[0], ("discover", verify))

    def test_mission_resume_and_replan_reach_the_funnel(self):
        source = (ROOT / "potato.py").read_text()
        for function in ("run_mission_command", "run_runtime_command", "_mission_guard",
                         "_mission_stage_resumer"):
            body = source.split(f"def {function}(", 1)[1].split("\ndef ", 1)[0]
            with self.subTest(function=function):
                self.assertIn("_select_verify_and_plan(", body)

    def test_notices_are_printed_once_per_process_and_root(self):
        self.write_cache(cache_payload(DEFAULT_MODELS))
        with redirect_stdout(io.StringIO()) as output:
            potato._offline_model_discovery(str(self.runtime))
            potato._offline_model_discovery(str(self.runtime))
        self.assertEqual(output.getvalue().count("en quarantaine"), 1)

    def test_dry_run_then_real_selection_writes_without_repeating(self):
        self.write_cache(cache_payload(DEFAULT_MODELS))
        with redirect_stdout(io.StringIO()) as output:
            potato._offline_model_discovery(str(self.runtime), persist=False)
            self.assertFalse(inventory.inventory_path(self.runtime).exists())
            potato._offline_model_discovery(str(self.runtime), persist=True)
        self.assertTrue(inventory.inventory_path(self.runtime).is_file())
        self.assertEqual(output.getvalue().count("en quarantaine"), 1)

    def test_session_and_run_share_the_same_notice(self):
        import session as session_module

        self.write_cache(cache_payload(DEFAULT_MODELS))
        notices = session_module._offline_model_notices(self.runtime)
        self.assertTrue(any("en quarantaine" in line for line in notices), notices)
        with redirect_stdout(io.StringIO()) as output:
            potato._offline_model_discovery(str(self.runtime))
        self.assertEqual(output.getvalue(), "")

    def test_refreshed_cache_is_discovered_again_in_the_same_process(self):
        self.write_cache(cache_payload(DEFAULT_MODELS))
        with redirect_stdout(io.StringIO()) as first:
            potato._offline_model_discovery(str(self.runtime))
        self.assertIn("en quarantaine", first.getvalue())
        # Codex actualise son cache : un nouveau modèle apparaît.
        self.write_cache(cache_payload([*DEFAULT_MODELS, model("gpt-7-new")]))
        with redirect_stdout(io.StringIO()) as second:
            potato._offline_model_discovery(str(self.runtime))
        entries = {entry["model"]: entry
                   for entry in inventory.load_inventory(self.runtime)["entries"]}
        self.assertEqual(entries["gpt-7-new"]["status"], "quarantined")
        self.assertEqual(entries["gpt-7-new"]["profile_ids"], [])
        self.assertIn("dont 1 nouveau(x)", second.getvalue())
        self.assertNotIn("gpt-7-new", {item["id"] for item in
                                       configured_profiles(potato._active_profiles())})
        # Cache inchangé ensuite : ni relecture ni notice répétée.
        with mock.patch.object(discovery, "read_codex_cache") as reread, \
                redirect_stdout(io.StringIO()) as third:
            potato._offline_model_discovery(str(self.runtime))
        reread.assert_not_called()
        self.assertEqual(third.getvalue(), "")

    @unittest.skipUnless(os.name == "posix", "verrou POSIX")
    def test_busy_inventory_is_retried_after_the_lock_is_released(self):
        import fcntl

        self.write_cache(cache_payload(DEFAULT_MODELS))
        self.runtime.mkdir()
        lock = inventory.inventory_path(self.runtime).with_name("model_inventory.json.lock")
        real_update = inventory.update_inventory

        def quick(root, change):
            return real_update(root, change, timeout=0.1)

        with mock.patch.object(inventory, "update_inventory", side_effect=quick):
            with open(lock, "a+b") as holder:
                fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
                with redirect_stdout(io.StringIO()) as busy:
                    potato._offline_model_discovery(str(self.runtime))
                    potato._offline_model_discovery(str(self.runtime))
                fcntl.flock(holder.fileno(), fcntl.LOCK_UN)
            self.assertEqual(busy.getvalue().count("inventaire non mis à jour"), 1)
            self.assertFalse(inventory.inventory_path(self.runtime).exists())
            # Verrou libéré, cache inchangé : la tentative suivante écrit.
            with redirect_stdout(io.StringIO()) as retry:
                potato._offline_model_discovery(str(self.runtime))
        entries = {entry["model"]: entry
                   for entry in inventory.load_inventory(self.runtime)["entries"]}
        # gpt-6.1-sol est configuré depuis le 7 nov. : un modèle encore nouveau du cache.
        self.assertEqual(entries["gpt-5.5"]["status"], "quarantined")
        self.assertIn("en quarantaine", retry.getvalue())

    def test_corrupted_inventory_is_retried_after_repair(self):
        self.write_cache(cache_payload(DEFAULT_MODELS))
        self.runtime.mkdir()
        path = inventory.inventory_path(self.runtime)
        path.write_text("{broken")
        with redirect_stdout(io.StringIO()) as broken:
            potato._offline_model_discovery(str(self.runtime))
            potato._offline_model_discovery(str(self.runtime))
        self.assertEqual(broken.getvalue().count("inventaire non mis à jour"), 1)
        self.assertEqual(path.read_text(), "{broken")
        path.unlink()  # réparation par l'opérateur ; cache inchangé
        with redirect_stdout(io.StringIO()) as retry:
            potato._offline_model_discovery(str(self.runtime))
        entries = {entry["model"]: entry
                   for entry in inventory.load_inventory(self.runtime)["entries"]}
        # gpt-6.1-sol est configuré depuis le 7 nov. : un modèle encore nouveau du cache.
        self.assertEqual(entries["gpt-5.5"]["status"], "quarantined")
        self.assertIn("en quarantaine", retry.getvalue())
        # Réussite mémorisée : cache inchangé ensuite, ni relecture ni notice.
        with mock.patch.object(discovery, "read_codex_cache") as reread, \
                redirect_stdout(io.StringIO()) as after:
            potato._offline_model_discovery(str(self.runtime))
        reread.assert_not_called()
        self.assertEqual(after.getvalue(), "")


class SessionNoticeTests(Workspace):
    def test_session_banner_shows_discovery_notice(self):
        from session import PotatoSession

        lines = []
        session = PotatoSession(self.base, self.runtime, new=True, out=lines.append,
                                read=lambda prompt: "/exit",
                                model_notices=lambda root: ["modèles (hors ligne) : test" + ESC])
        try:
            session.banner()
        finally:
            session.store.close()
        self.assertIn("modèles (hors ligne) : test]0;PWNED[2J", lines)
        self.assertFalse(any("\x1b" in line for line in lines))


if __name__ == "__main__":
    unittest.main()
