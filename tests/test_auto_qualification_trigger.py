"""Déclenchement automatique de la qualification (2b), sans modèle réel.

Runtimes, dossiers Codex et caches temporaires (`QualWorkspace`) ; le
processus enfant est remplacé par un faux, sauf dans le test du runtime
transmis, qui lance le vrai `potato.py` avec un HOME et un runtime jetables
(politique absente : aucune campagne, aucun réseau).
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import os
import subprocess
import time
from datetime import timedelta
from pathlib import Path
from unittest import mock

import auto_qualification
import auto_qualification_policy as policies
import auto_qualification_trigger as trigger
import model_inventory as inventory
from governor import ResourceGovernor
from qualification_fixtures import HEADER_SECRET, FakeCodex, QualWorkspace, passing_bench
from qualification_ledger import QualificationLedger

ROOT = Path(__file__).resolve().parent.parent
MODEL = "gpt-7-sol"
OTHER = "gpt-7-terra"
CANDIDATE = f"openai/codex@codex-potato-qual/{MODEL}"


class FakeChild:
    def __init__(self, alive=True):
        self.alive = alive

    def poll(self):
        return None if self.alive else 0


class Spawner:
    def __init__(self, error=None):
        self.calls = []
        self.error = error
        self.children = []

    def __call__(self, root, request_id):
        self.calls.append((root, request_id))
        if self.error is not None:
            raise self.error
        child = FakeChild()
        self.children.append(child)
        return child

    def finish(self):
        for child in self.children:
            child.alive = False


class TriggerTests(QualWorkspace):
    def setUp(self):
        super().setUp()
        trigger._PENDING.clear()
        trigger._SHOWN.clear()
        self.addCleanup(trigger._PENDING.clear)
        self.addCleanup(trigger._SHOWN.clear)

    def auto_on(self, **changes):
        self.enable_policy(**changes)
        policies.set_auto_trigger(self.runtime, True)

    def request(self, spawner):
        return trigger.request(self.runtime, {}, now=self.now, spawn=spawner)

    def recent_refresh(self, moment=None):
        path = self.runtime / trigger.STATE_DIR / trigger.CATALOG_REFRESH_NAME
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"attempted_at": (moment or self.now).isoformat(),
                                    "outcome": "exit_0"}))

    def child(self, fake=None, **options):
        return trigger.run_child(
            self.runtime, {}, options.pop("request_id", "req-1"), now=self.clock,
            launcher=fake or FakeCodex(MODEL), bench=passing_bench(),
            sleep=lambda seconds: None, **options)

    # ── Interrupteur distinct, désactivé par défaut ──────────────────────

    def test_default_and_legacy_policies_never_trigger(self):
        self.write_qual_cache([MODEL])
        spawner = Spawner()
        self.assertEqual(self.request(spawner), [])
        self.assertFalse(self.runtime.exists())  # aucune écriture
        # Politique écrite avant le champ : lue sans déclenchement, jamais réécrite.
        self.enable_policy()
        path = policies.policy_path(self.runtime)
        legacy = json.loads(path.read_text())
        legacy.pop("auto_trigger")
        path.write_text(json.dumps(legacy))
        before = path.read_bytes()
        self.assertFalse(policies.load_policy(self.runtime)["auto_trigger"])
        self.assertEqual(self.request(spawner), [])
        self.assertEqual(spawner.calls, [])
        self.assertEqual(path.read_bytes(), before)
        # Activer les campagnes manuelles n'allume pas l'automatisme.
        self.assertFalse(policies.enable(self.runtime, days=3, now=self.now)["auto_trigger"])

    def test_auto_switch_keeps_activation_expiry_and_restrictions(self):
        self.enable_policy(allowed={"model_include": [MODEL]},
                           budget={"max_candidates_per_campaign": 1})
        before = policies.load_policy(self.runtime)
        after = policies.set_auto_trigger(self.runtime, True)
        for key in ("enabled", "activated_at", "expires_at", "allowed", "budget"):
            self.assertEqual(after[key], before[key])
        self.assertFalse(policies.set_auto_trigger(self.runtime, False)["auto_trigger"])

    def test_expired_policy_and_stale_or_absent_cache_are_reported_without_launch(self):
        spawner = Spawner()
        self.auto_on()
        lines = self.request(spawner)
        self.assertIn("cache de qualification absent", " ".join(lines))
        self.write_qual_cache([MODEL], fetched_at=self.now - timedelta(days=4))
        # Rafraîchissement déjà tenté récemment : le cache périmé est seulement signalé.
        self.recent_refresh()
        self.assertIn("périmé ou illisible", " ".join(self.request(spawner)))
        self.write_qual_cache([MODEL])
        self.now += timedelta(days=20)
        self.write_qual_cache([MODEL])
        self.assertIn("politique expirée", " ".join(self.request(spawner)))
        self.assertEqual(spawner.calls, [])

    def test_candidate_outside_policy_is_never_launched(self):
        self.write_qual_cache([MODEL])
        self.auto_on(allowed={"model_exclude": ["gpt-7-*"]})
        spawner = Spawner()
        self.assertEqual(self.request(spawner), [])
        self.assertEqual(spawner.calls, [])

    # ── Précision 1 : cache inchangé ─────────────────────────────────────

    def test_unchanged_cache_is_evaluated_first_then_after_activation_or_policy_change(self):
        self.write_qual_cache([MODEL])
        self.enable_policy(allowed={"model_include": ["other-*"]})
        spawner = Spawner()
        self.request(spawner)  # automatisme éteint
        policies.set_auto_trigger(self.runtime, True)
        self.request(spawner)  # allumé, mais candidat hors politique
        self.assertEqual(spawner.calls, [])
        policy = policies.load_policy(self.runtime)
        policy["allowed"]["model_include"] = ["*"]
        policies.write_policy(self.runtime, policy)  # même cache, politique changée
        lines = self.request(spawner)
        self.assertEqual(len(spawner.calls), 1)
        self.assertIn(f"lancement demandé pour {MODEL}", lines[0])
        self.assertEqual(spawner.calls[0][0], self.runtime.resolve())

    def test_first_pass_with_an_old_unchanged_cache_launches(self):
        self.write_qual_cache([MODEL], fetched_at=self.now - timedelta(days=2))
        os.utime(self.qual_home / "models_cache.json", (1, 1))
        self.auto_on()
        spawner = Spawner()
        self.request(spawner)
        self.assertEqual(len(spawner.calls), 1)

    # ── Précision 2 : refus jamais mémorisés ─────────────────────────────

    def test_spawn_failure_is_not_remembered(self):
        self.write_qual_cache([MODEL])
        self.auto_on()
        failing = Spawner(error=OSError("no fork"))
        self.assertIn("lancement automatique impossible", " ".join(self.request(failing)))
        spawner = Spawner()
        self.request(spawner)
        self.assertEqual(len(spawner.calls), 1)

    def test_open_campaign_or_held_lock_postpones_without_remembering(self):
        self.write_qual_cache([MODEL])
        self.auto_on()
        spawner = Spawner()
        ledger = QualificationLedger(ResourceGovernor(self.runtime), now=self.clock)
        campaign = ledger.open_campaign(policy_sha256="0" * 64,
                                        duration=timedelta(minutes=30), calls_cap=1)
        self.assertIn("déjà ouverte", " ".join(self.request(spawner)))
        ledger.close_campaign(campaign, "completed")
        handle = trigger._try_lock(trigger.lock_path(self.runtime))
        self.assertIn("déjà en cours", " ".join(self.request(spawner)))
        handle.close()
        self.assertEqual(spawner.calls, [])
        self.request(spawner)
        self.assertEqual(len(spawner.calls), 1)

    def test_insufficient_window_budget_postpones_then_relaunches_when_freed(self):
        self.write_qual_cache([OTHER])
        self.auto_on(budget={"max_calls_per_window": 20})
        self.child(FakeCodex(OTHER))  # 12 appels comptés sur la fenêtre
        self.write_qual_cache([OTHER, MODEL])
        spawner = Spawner()
        self.assertIn("budget de qualification insuffisant", " ".join(self.request(spawner)))
        self.assertEqual(spawner.calls, [])
        self.now += timedelta(hours=25)
        self.write_qual_cache([OTHER, MODEL])
        self.request(spawner)
        self.assertEqual(len(spawner.calls), 1)

    def test_pending_child_is_not_duplicated_then_reevaluated_once_finished(self):
        self.write_qual_cache([MODEL])
        self.auto_on()
        spawner = Spawner()
        self.request(spawner)
        self.assertEqual(self.request(spawner), [])
        self.assertEqual(len(spawner.calls), 1)
        spawner.finish()  # enfant terminé sans tentative enregistrée
        self.request(spawner)
        self.assertEqual(len(spawner.calls), 2)

    # ── Après une vraie tentative : jamais d'automatisme ─────────────────

    def test_recorded_attempts_are_never_retried_automatically(self):
        self.write_qual_cache([MODEL])
        self.auto_on()
        status = self.child(FakeCodex(MODEL, wrong={"structured_output"}))
        self.assertEqual(status["state"], "finished")
        self.assertEqual(status["result"]["candidates"][0]["outcome"], "rejected")
        self.now += timedelta(days=8)  # cooldown écoulé : la campagne manuelle le reprendrait
        self.write_qual_cache([MODEL])
        report = auto_qualification.run_campaign(self.runtime, {}, dry_run=True, now=self.clock)
        self.assertEqual(report["eligible"], [CANDIDATE])
        self.assertEqual(trigger.evaluate(self.runtime, {}, now=self.now).reason,
                         "no_new_candidate")

    def test_interrupted_attempt_is_not_retried_automatically(self):
        self.write_qual_cache([MODEL])
        self.enable_policy(budget={"max_calls_per_window": 3})
        report = auto_qualification.run_campaign(
            self.runtime, {}, now=self.clock, launcher=FakeCodex(MODEL),
            bench=passing_bench(), sleep=lambda seconds: None)
        self.assertEqual(report["candidates"][0]["outcome"], "interrupted")
        policies.set_auto_trigger(self.runtime, True)
        self.assertEqual(trigger.evaluate(self.runtime, {}, now=self.now).reason,
                         "no_new_candidate")

    # ── Processus enfant ─────────────────────────────────────────────────

    def test_child_holds_the_lock_for_the_whole_campaign_and_records_states(self):
        self.write_qual_cache([MODEL])
        self.auto_on()
        seen = {}

        def campaign(root, profiles, **options):
            original = options["on_open"]

            def opened(campaign_id, candidates):
                original(campaign_id, candidates)
                seen["started"] = json.loads(
                    (trigger._requests_dir(self.runtime) / "req-1.json").read_text())
            seen["held"] = trigger.lock_held(self.runtime)
            seen["second"] = trigger.run_child(self.runtime, {}, "req-2", now=self.clock)
            seen["only_new"] = options["only_new"]
            options["on_open"] = opened
            report = auto_qualification.run_campaign(root, profiles, **options)
            seen["held_after"] = trigger.lock_held(self.runtime)
            return report

        status = self.child(campaign=campaign)
        self.assertTrue(seen["held"] and seen["held_after"] and seen["only_new"])
        self.assertEqual(seen["second"]["state"], "not_started")
        self.assertEqual(seen["second"]["reason"], "campaign_running")
        self.assertEqual(seen["started"]["state"], "started")
        self.assertEqual(seen["started"]["candidates"], [CANDIDATE])
        self.assertEqual(status["state"], "finished")
        self.assertFalse(trigger.lock_held(self.runtime))
        self.assertEqual(status["result"]["candidates"][0]["outcome"], "admissible")

    def test_child_reevaluates_under_the_lock(self):
        self.write_qual_cache([MODEL])
        self.auto_on()
        policies.set_auto_trigger(self.runtime, False)  # éteint entre demande et lancement
        called = []
        status = self.child(campaign=lambda *a, **k: called.append(1))
        self.assertEqual((status["state"], status["reason"]), ("not_started", "auto_disabled"))
        self.assertEqual(called, [])

    # ── Cache périmé : rafraîchissement borné dans l'enfant (phase 2, I3) ──

    def refresh_record(self):
        path = self.runtime / trigger.STATE_DIR / trigger.CATALOG_REFRESH_NAME
        return json.loads(path.read_text()) if path.exists() else None

    def test_a_stale_cache_asks_the_child_to_refresh_without_any_session_write(self):
        self.write_qual_cache([MODEL], fetched_at=self.now - timedelta(days=4))
        self.auto_on()
        spawner = Spawner()
        lines = " ".join(self.request(spawner))
        self.assertIn("rafraîchissement demandé", lines)
        self.assertIn("aucune génération", lines)
        self.assertEqual(len(spawner.calls), 1)
        self.assertIsNone(self.refresh_record())  # l'évaluation reste sans écriture

    def test_the_child_refreshes_once_then_qualifies_through_the_normal_campaign(self):
        self.write_qual_cache([MODEL], fetched_at=self.now - timedelta(days=4))
        self.auto_on()
        refreshed, campaigns = [], []

        def refresh(root, moment):
            refreshed.append(moment)
            self.write_qual_cache([MODEL])  # Codex réécrit sa liste, datée de maintenant
            return {"attempted_at": moment.isoformat(), "outcome": "exit_0"}

        def campaign(root, profiles, **options):
            campaigns.append(options["only_new"])
            return auto_qualification.run_campaign(root, profiles, **options)

        status = self.child(refresh=refresh, campaign=campaign)
        self.assertEqual(len(refreshed), 1)
        self.assertEqual(campaigns, [True])  # seule la campagne admet, protections comprises
        self.assertEqual(status["state"], "finished")
        self.assertEqual(status["catalog_refresh"]["outcome"], "exit_0")
        self.assertEqual(status["result"]["candidates"][0]["outcome"], "admissible")
        self.assertIn("rafraîchissement tenté (exit_0)",
                      " ".join(trigger.announcements(self.runtime)))

    def test_a_failed_refresh_is_recorded_and_not_retried_inside_the_window(self):
        self.write_qual_cache([MODEL], fetched_at=self.now - timedelta(days=4))
        self.auto_on()
        calls = []

        def execute(command, **options):
            calls.append(command)
            return subprocess.CompletedProcess(command, 1)

        status = self.child(refresh=lambda root, moment: trigger.refresh_catalog(
            root, moment, execute=execute))
        self.assertEqual(len(calls), 1)  # jamais un second rafraîchissement dans l'enfant
        self.assertEqual((status["state"], status["reason"]), ("not_started", "source_not_fresh"))
        self.assertEqual(self.refresh_record()["outcome"], "exit_1")
        spawner = Spawner()
        self.now += trigger.CATALOG_REFRESH_INTERVAL - timedelta(minutes=1)
        self.assertIn("périmé ou illisible", " ".join(self.request(spawner)))
        self.assertEqual(spawner.calls, [])
        self.now += timedelta(minutes=2)
        trigger._SHOWN.clear()
        self.request(spawner)
        self.assertEqual(len(spawner.calls), 1)

    def test_an_unreadable_or_future_refresh_record_never_allows_a_burst(self):
        path = self.runtime / trigger.STATE_DIR / trigger.CATALOG_REFRESH_NAME
        path.parent.mkdir(parents=True, exist_ok=True)
        for content in ("{", "[]", json.dumps({"attempted_at": "x"}),
                        json.dumps({"attempted_at": (self.now + timedelta(hours=1)).isoformat()}),
                        json.dumps({"attempted_at": "2026-10-18T10:00:00"})):
            with self.subTest(content=content):
                path.write_text(content)
                self.assertFalse(trigger.refresh_due(self.runtime, self.now))
        path.unlink()
        self.assertTrue(trigger.refresh_due(self.runtime, self.now))

    def test_the_refresh_command_is_bounded_and_inherits_no_access_variable(self):
        seen = {}

        def execute(command, **options):
            seen.update(options, command=command)
            return subprocess.CompletedProcess(command, 0)

        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-secret",
                                          "CODEX_API_KEY": "secret", "CODEX_HOME": "/elsewhere"}):
            record = trigger.refresh_catalog(self.runtime, self.now, execute=execute)
        self.assertEqual(seen["command"], ["codex", "debug", "models"])
        self.assertEqual(seen["env"]["CODEX_HOME"], str(self.qual_home))
        self.assertFalse({"OPENAI_API_KEY", "CODEX_API_KEY"} & set(seen["env"]))
        self.assertEqual(seen["timeout"], trigger.CATALOG_REFRESH_TIMEOUT)
        self.assertEqual((seen["stdout"], seen["stderr"], seen["stdin"]),
                         (subprocess.DEVNULL,) * 3)
        self.assertEqual(record["outcome"], "exit_0")
        self.assertNotIn("sk-secret", json.dumps(self.refresh_record()))
        for error, outcome in ((subprocess.TimeoutExpired("codex", 60), "timeout"),
                               (FileNotFoundError("codex"), "tool_missing")):
            with self.subTest(outcome=outcome):
                record = trigger.refresh_catalog(
                    self.runtime, self.now, execute=mock.Mock(side_effect=error))
                self.assertEqual(record["outcome"], outcome)

    def test_no_refresh_for_an_absent_or_unreadable_cache_or_without_the_switch(self):
        spawner = Spawner()
        self.auto_on()
        self.request(spawner)  # absent : la connexion du dossier dédié reste manuelle
        (self.qual_home / "models_cache.json").write_text("{")
        trigger._SHOWN.clear()
        self.request(spawner)
        self.write_qual_cache([MODEL], fetched_at=self.now - timedelta(days=4))
        policies.set_auto_trigger(self.runtime, False)
        self.request(spawner)
        self.assertEqual(spawner.calls, [])
        self.assertIsNone(self.refresh_record())

    def test_request_id_cannot_leave_the_state_directory(self):
        for hostile in ("../x", "a/b", "", "x" * 65):
            with self.assertRaises(ValueError):
                trigger.run_child(self.runtime, {}, hostile, now=self.clock)
        self.assertFalse((self.runtime / "auto-qualification").exists())

    def test_child_evaluation_error_is_recorded_as_failed(self):
        self.write_qual_cache([MODEL])
        self.auto_on()
        with mock.patch.object(trigger, "evaluate", side_effect=inventory.InventoryError("x")):
            status = self.child()
        self.assertEqual((status["state"], status["reason"]), ("failed", "InventoryError"))
        self.assertFalse(trigger.lock_held(self.runtime))
        self.assertIn("arrêtée par une erreur", " ".join(trigger.announcements(self.runtime)))

    def test_states_are_announced_once_and_keep_no_raw_provider_output(self):
        self.write_qual_cache([MODEL])
        self.auto_on()
        self.child()
        path = trigger._requests_dir(self.runtime) / "req-1.json"
        text = path.read_text()
        self.assertNotIn(HEADER_SECRET, text)
        self.assertNotIn("Request completed", text)
        self.assertNotIn("openai-model", text)
        lines = trigger.announcements(self.runtime)
        joined = "\n".join(lines)
        self.assertIn("qualification automatique terminée", joined)
        self.assertIn(f"{MODEL} : admissible", joined)
        self.assertIn("identité fournisseur", joined)
        self.assertIn("non ajouté à ton pool", joined)
        self.assertEqual(trigger.announcements(self.runtime), [])  # une seule fois, persistant

    def test_started_then_result_are_distinct_and_dead_child_is_reported(self):
        directory = trigger._requests_dir(self.runtime)
        trigger._write_json(directory / "a.json", {
            "schema": trigger.SCHEMA, "request_id": "a", "state": "started",
            "campaign_id": "qual-x", "candidates": [CANDIDATE]})
        handle = trigger._try_lock(trigger.lock_path(self.runtime))
        self.assertIn("campagne qual-x démarrée", " ".join(trigger.announcements(self.runtime)))
        self.assertEqual(trigger.announcements(self.runtime), [])
        handle.close()  # l'enfant meurt sans résultat
        self.assertIn("interrompue sans résultat",
                      " ".join(trigger.announcements(self.runtime)))
        self.assertEqual(trigger.announcements(self.runtime), [])

    def test_hostile_text_in_a_state_file_is_rendered_safely(self):
        trigger._write_json(trigger._requests_dir(self.runtime) / "b.json", {
            "schema": trigger.SCHEMA, "request_id": "b", "state": "not_started",
            "reason": "x\x1b]0;pwn\x07‮"})
        for line in trigger.announcements(self.runtime):
            self.assertNotIn("\x1b", line)
            self.assertNotIn("‮", line)

    # ── Runtime transmis à l'enfant ──────────────────────────────────────

    def test_spawn_passes_the_exact_runtime_detached(self):
        with mock.patch.object(trigger.subprocess, "Popen") as popen:
            trigger.spawn_child(self.runtime, "req-9")
        command, options = popen.call_args.args[0], popen.call_args.kwargs
        index = command.index("--runtime-root")
        self.assertEqual(command[index + 1], str(self.runtime))
        self.assertEqual(command[2:6], ["models", "qualify", "--auto", "--request-id"])
        self.assertEqual(options["env"]["POTATO_RUNTIME_ROOT"], str(self.runtime))
        self.assertTrue(options["start_new_session"])
        self.assertIs(options["stdin"], subprocess.DEVNULL)
        self.assertIs(options["stdout"], subprocess.DEVNULL)

    def test_real_child_writes_its_state_in_the_given_runtime_only(self):
        home = self.base / "home"
        home.mkdir()
        runtime = self.base / "other-runtime"
        environment = dict(os.environ, HOME=str(home),
                           POTATO_RUNTIME_ROOT=str(self.base / "decoy"),
                           POTATO_CODEX_MODELS_CACHE="/dev/null.potato-tests-absent")
        with mock.patch.dict(os.environ, environment, clear=True):
            child = trigger.spawn_child(runtime, "req-real")
        self.assertEqual(child.wait(timeout=60), 0)
        status = json.loads((runtime / "auto-qualification" / "requests" /
                             "req-real.json").read_text())
        self.assertEqual((status["state"], status["reason"]), ("not_started", "auto_disabled"))
        self.assertFalse((self.base / "decoy").exists())
        self.assertFalse((home / ".potato-runtime").exists())

    # ── Session : réactive, pool explicite inchangé ──────────────────────

    def test_session_starts_immediately_and_announces_after_a_turn(self):
        from session import PotatoSession

        self.write_qual_cache([MODEL])
        self.auto_on()
        workspace = self.base / "workspace"
        workspace.mkdir()
        output, spawner = [], Spawner()
        replies = iter(["", "/exit"])
        announced = iter([["modèles : qualification automatique terminée (campagne q)"]])
        started = time.monotonic()
        with mock.patch.object(trigger, "spawn_child", spawner):
            session = PotatoSession(
                workspace, self.runtime, models=None, out=output.append,
                read=lambda prompt: next(replies), model_notices=lambda root: [],
                auto_announcements=lambda root: next(announced, []))
        self.addCleanup(session.store.close)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(len(spawner.calls), 1)
        self.assertEqual(spawner.calls[0][0], self.runtime.resolve())
        self.assertTrue(any("lancement demandé" in item for item in session.notices))
        pool_before = session.store.get(session.session.id).pool
        session.loop()
        self.assertIn("modèles : qualification automatique terminée (campagne q)", output)
        self.assertEqual(session.store.get(session.session.id).pool, pool_before)

    def test_trigger_and_child_never_write_the_repository(self):
        from test_auto_qualification import tree_digest

        before = tree_digest(ROOT / "qualification-evidence")
        self.write_qual_cache([MODEL])
        self.auto_on()
        self.request(Spawner())
        self.child()
        self.assertEqual(tree_digest(ROOT / "qualification-evidence"), before)
        entry = next(item for item in inventory.load_inventory(self.runtime)["entries"]
                     if item["candidate_id"] == CANDIDATE)
        self.assertEqual(entry["qualification_state"], "admissible")


def setUpModule():
    # Le vrai cache Codex de Potato n'est jamais lu, sous-processus compris.
    global _CODEX_CACHE_ISOLATION
    _CODEX_CACHE_ISOLATION = mock.patch.dict(
        "os.environ", {"POTATO_CODEX_MODELS_CACHE": "/dev/null.potato-tests-absent"})
    _CODEX_CACHE_ISOLATION.start()


def tearDownModule():
    _CODEX_CACHE_ISOLATION.stop()


if __name__ == "__main__":
    import unittest

    unittest.main()
