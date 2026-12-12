"""Profils admissibles en mémoire : identité, capacités, expiration, pools figés."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
from datetime import timedelta
from pathlib import Path

import auto_profiles
import auto_qualification
import potato
import runner
from model_selection import SelectionError, configured_profiles, parse_selection
from provider_selection import expand_providers, providers
from qualification_fixtures import FakeCodex, QualWorkspace, passing_bench

ROOT = Path(__file__).resolve().parent.parent
MODEL = "gpt-7-sol"


class AutoProfileTests(QualWorkspace):
    def qualify(self, fake=None):
        auto_qualification.run_campaign(
            self.runtime, {}, now=self.clock, launcher=fake or FakeCodex(MODEL),
            bench=passing_bench(), sleep=lambda seconds: None)

    def profiles(self):
        return auto_profiles.admissible_profiles(self.runtime, now=self.now,
                                                 qual_home=self.qual_home)

    def setUp(self):
        super().setUp()
        self.write_qual_cache([MODEL])
        self.enable_policy()

    def test_profile_uses_the_tested_path_without_scores_or_write_rights(self):
        self.qualify(FakeCodex(MODEL, wrong={"review"}))
        [profile] = self.profiles().values()
        self.assertTrue(profile["id"].startswith(f"auto-codex-qual-{MODEL}-"))
        self.assertEqual(profile["auth_ref"], runner.QUAL_AUTH_REF)
        self.assertEqual(profile["options"]["qualifications"], {})
        self.assertFalse(profile["options"]["join_provider_pools"])
        self.assertEqual(profile["capabilities"], {
            "read_workspace": "validated", "structured_output": "validated",
            "review": "rejected", "judge": "validated",
            "write_isolated_workspace": "untested", "execute_commands": "untested",
            "write_code": "untested"})

    def test_identity_is_shown_soberly_and_never_changes_the_frozen_identifier(self):
        self.qualify(FakeCodex(MODEL, confirmed=None))
        [profile] = self.profiles().values()
        self.assertEqual(profile["options"]["auto_qualification"]["served_identity"],
                         "unconfirmed")
        self.assertEqual(auto_profiles.identity_line(profile),
                         f"modèle demandé : {MODEL} ; identité fournisseur non confirmée")
        entry = json.loads((self.runtime / "model_inventory.json").read_text())["entries"][0]
        frozen = auto_profiles.profile_id(entry)
        entry["evidence"]["probe"]["served_model_source"] = "provider"
        entry["evidence"]["probe"]["provider_confirmed_models"] = [MODEL]
        self.assertEqual(auto_profiles.profile_id(entry), frozen)
        self.assertEqual(profile["id"], frozen)
        self.assertIsNone(auto_profiles.identity_line({"model": "m", "options": {}}))

    def test_pool_description_names_models_and_unavailable_choices(self):
        import session_bridge

        self.qualify(FakeCodex(MODEL, confirmed=None))
        [auto_id] = self.profiles()
        lines = session_bridge.describe_pool(self.runtime, (auto_id, "gone-profile"))
        self.assertEqual(lines[0], f"{auto_id} (modèle demandé : {MODEL} ; "
                                   "identité fournisseur non confirmée)")
        self.assertIn("indisponible : corrige avec /pool", lines[1])

    def test_production_path_entry_is_untouched(self):
        self.qualify()
        payload = json.loads((self.runtime / "model_inventory.json").read_text())
        prod = [entry for entry in payload["entries"]
                if entry["access_path"] == "codex@codex-potato-home"]
        self.assertTrue(all(entry["evidence"]["qualification"] is None for entry in prod))
        for profile in self.profiles().values():
            self.assertNotEqual(profile["auth_ref"], "codex-potato-home")

    def test_expiry_reasons_are_evaluated_now_even_with_an_unchanged_cache(self):
        self.qualify()
        self.assertEqual(len(self.profiles()), 1)
        cases = {
            "evidence_expired": lambda: setattr(self, "now", self.now + timedelta(days=31)),
            "config_drift": lambda: (self.qual_home / "config.toml").write_text(
                (self.qual_home / "config.toml").read_text() + "\n# changed\n"),
        }
        for reason, change in cases.items():
            with self.subTest(reason=reason):
                saved_now, config = self.now, (self.qual_home / "config.toml").read_text()
                change()
                self.assertEqual(self.profiles(), {})
                report = auto_profiles.expiry_report(self.runtime, now=self.now,
                                                     qual_home=self.qual_home)
                self.assertEqual(report[0][1], reason)
                self.now = saved_now
                (self.qual_home / "config.toml").write_text(config)

    def test_new_client_version_or_delisting_retires_the_profile(self):
        self.qualify()
        self.write_qual_cache([MODEL], client="0.161.0")
        auto_qualification.run_campaign(self.runtime, {}, dry_run=False, now=self.clock,
                                        launcher=FakeCodex(MODEL),
                                        bench=passing_bench(verdict="leak"),
                                        sleep=lambda seconds: None)
        self.assertEqual(self.profiles(), {})
        self.write_qual_cache([MODEL])
        auto_qualification.run_campaign(self.runtime, {}, dry_run=False, now=self.clock,
                                        launcher=FakeCodex(MODEL),
                                        bench=passing_bench(verdict="leak"),
                                        sleep=lambda seconds: None)
        self.assertEqual(len(self.profiles()), 1)
        self.write_qual_cache(["gpt-other"])
        auto_qualification.run_campaign(self.runtime, {}, dry_run=False, now=self.clock,
                                        launcher=FakeCodex(MODEL),
                                        bench=passing_bench(verdict="leak"),
                                        sleep=lambda seconds: None)
        self.assertEqual(self.profiles(), {})

    def test_requalification_changes_the_identifier(self):
        self.qualify()
        [first] = self.profiles()
        self.now += timedelta(days=31)
        self.write_qual_cache([MODEL])
        self.qualify()
        self.assertEqual(self.profiles(), {})  # politique expirée : rien de nouveau
        self.enable_policy()
        self.qualify()
        [second] = self.profiles()
        self.assertNotEqual(first, second)

    def test_active_profiles_include_it_but_provider_pools_do_not(self):
        self.qualify()
        [profile_id] = self.profiles()
        with self._real_now():
            active = potato._active_profiles()
            self.assertIn(profile_id, active)
            self.assertIn("codex-default", active)
            # Pool par fournisseur : inchangé (join_provider_pools=false).
            openai = next(group for group in providers(active) if group["key"] == "openai")
            self.assertNotIn(profile_id, openai["profiles"])
            pool = expand_providers(["openai", "anthropic"], active)
            self.assertNotIn(profile_id, pool)
            # Utilisable seulement nommé explicitement.
            self.assertIn(profile_id, parse_selection(f"{profile_id},claude-default", active))
            registry = potato._active_registry()
            self.assertIn(profile_id, {item.id for item in registry.eligible({"read_workspace"})})
            self.assertEqual(registry.bindings[f"{profile_id}:access"].auth_ref,
                             runner.QUAL_AUTH_REF)

    def test_operator_inventory_excludes_auto_profiles(self):
        self.qualify()
        [profile_id] = self.profiles()
        with self._real_now(), potato_override({"codex-default": dict(
                potato.CONFIG["profiles"]["codex-default"], id="codex-default")}):
            self.assertNotIn(profile_id, potato._active_profiles())

    def test_pinned_pool_is_refused_after_revocation_never_redirected(self):
        self.qualify()
        [profile_id] = self.profiles()
        with self._real_now():
            selection = parse_selection(f"{profile_id},claude-default", potato._active_profiles())
        # Expiration : l'ancien identifiant disparaît, rien ne le remplace.
        self.now += timedelta(days=31)
        with self._real_now(), self.assertRaises(SelectionError):
            parse_selection(",".join(selection), potato._active_profiles())

    def test_inventory_display_separates_admitted_and_quarantined_entries(self):
        from model_discovery_render import render_inventory
        from model_inventory import load_inventory

        self.write_qual_cache([MODEL, "gpt-7-terra"])
        self.qualify()
        text = "\n".join(render_inventory(load_inventory(self.runtime)))
        self.assertIn("cache Codex de qualification (dossier dédié", text)
        self.assertNotIn("cache Codex alternatif (qual)", text)
        admitted, quarantined = text.split("Admis par qualification (1)")[1].split("En quarantaine")
        self.assertIn(f"codex@codex-potato-qual/{MODEL}", admitted)
        self.assertNotIn("gpt-7-terra", admitted)
        self.assertIn("gpt-7-terra", quarantined)
        self.assertNotIn(f"codex@codex-potato-qual/{MODEL}\n", quarantined)

    def test_qualified_flag_comes_from_validated_base(self):
        self.qualify()
        with self._real_now():
            listed = {item["id"]: item for item in configured_profiles(potato._active_profiles())}
        [profile_id] = self.profiles()
        self.assertTrue(listed[profile_id]["qualified"])

    def _real_now(self):
        """`potato._active_profiles` lit l'heure réelle : on la fige au temps du test."""
        from unittest import mock

        original = auto_profiles.admissible_profiles
        clock = self.clock
        return mock.patch.object(auto_profiles, "admissible_profiles",
                                 lambda root, **kwargs: original(root, now=clock()))


class potato_override:
    def __init__(self, profiles):
        self.profiles = profiles

    def __enter__(self):
        self.saved = potato._PROFILE_OVERRIDE
        potato._PROFILE_OVERRIDE = self.profiles

    def __exit__(self, *exc):
        potato._PROFILE_OVERRIDE = self.saved


class RuntimeIsolationTests(QualWorkspace):
    """Revue R1 : deux runtimes temporaires A (profil admis) et B (vide)."""

    def setUp(self):
        super().setUp()
        self.runtime_a = self.runtime
        self.runtime_b = self.base / "runtime-b"
        self.write_qual_cache([MODEL])
        self.enable_policy()
        auto_qualification.run_campaign(
            self.runtime_a, {}, now=self.clock, launcher=FakeCodex(MODEL),
            bench=passing_bench(), sleep=lambda seconds: None)
        [self.auto_id] = auto_profiles.admissible_profiles(self.runtime_a, now=self.now,
                                                           qual_home=self.qual_home)
        from unittest import mock

        original = auto_profiles.admissible_profiles
        clock = self.clock
        frozen = mock.patch.object(auto_profiles, "admissible_profiles",
                                   lambda root, **kwargs: original(root, now=clock()))
        frozen.start()
        self.addCleanup(frozen.stop)

    def profiles_via_main(self, runtime):
        import contextlib
        import io
        import sys
        from unittest import mock

        output = io.StringIO()
        argv = ["potato", "profiles", "--runtime-root", str(runtime), "--json"]
        with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(output):
            potato.main()
        return {item["id"] for item in json.loads(output.getvalue())}

    def resolve(self):
        return potato._resolve_pool(f"{self.auto_id},claude-default", interactive=False,
                                    label="test", maximum=None, stop=False)

    def test_default_a_requested_b_never_borrows_a(self):
        import os
        from unittest import mock

        with mock.patch.dict(os.environ, {"POTATO_RUNTIME_ROOT": str(self.runtime_a)}):
            self.assertNotIn(self.auto_id, self.profiles_via_main(self.runtime_b))
            with potato._command_runtime(self.runtime_b):
                self.assertNotIn(self.auto_id, potato._active_profiles())
                self.assertNotIn(self.auto_id, potato._active_registry().profiles)
                with self.assertRaises(potato.ModelChoiceRefused):
                    self.resolve()
            # Point d'entrée appelable directement : son --runtime-root s'applique.
            import contextlib
            import io

            with contextlib.redirect_stdout(io.StringIO()):
                listed = potato.run_profiles_command(["--runtime-root", str(self.runtime_b)])
            self.assertNotIn(self.auto_id, {item["id"] for item in listed})

    def test_default_b_requested_a_sees_a(self):
        import os
        from unittest import mock

        with mock.patch.dict(os.environ, {"POTATO_RUNTIME_ROOT": str(self.runtime_b)}):
            self.assertIn(self.auto_id, self.profiles_via_main(self.runtime_a))
            with potato._command_runtime(self.runtime_a):
                pool, _ = self.resolve()
                self.assertIn(self.auto_id, pool)
                self.assertIn(self.auto_id, potato._active_registry().profiles)
            # Hors de la portée, le runtime par défaut (B) reprend la main.
            self.assertNotIn(self.auto_id, potato._active_profiles())

    def test_runtime_scoped_entry_points_use_their_runtime(self):
        import os
        from unittest import mock

        seen = []

        @potato._scoped_by_runtime_root
        def entry(request, *, runtime_root):
            seen.append(set(potato._active_profiles()))

        with mock.patch.dict(os.environ, {"POTATO_RUNTIME_ROOT": str(self.runtime_b)}):
            entry("x", runtime_root=str(self.runtime_a))
            entry("x", runtime_root=None)
        self.assertIn(self.auto_id, seen[0])
        self.assertNotIn(self.auto_id, seen[1])
        for name in ("_run_with_pool", "_select_verify_and_plan", "run_runtime_command",
                     "run_named_methodology_command", "run_mission_command",
                     "run_models_command", "run_selection_command"):
            self.assertTrue(hasattr(getattr(potato, name), "__wrapped__"), name)

    def test_session_children_receive_and_apply_the_runtime(self):
        import session_bridge

        captured = []

        class Process:
            def __init__(self, command):
                captured.append(command)

            def wait(self):
                return 0

        from unittest import mock

        with mock.patch.object(session_bridge.subprocess, "Popen", Process):
            session_bridge.child(self.runtime_a, ["status", "run-x"])
        command = captured[0]
        self.assertEqual(potato._argv_runtime_root(command[2:]), str(self.runtime_a))
