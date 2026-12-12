"""Campagne d'auto-qualification : budget, preuves, états, sans modèle réel."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import hashlib
import json
from datetime import timedelta
from pathlib import Path

import auto_qualification
import model_inventory as inventory
from qualification_fixtures import (CLIENT, HEADER_SECRET, FakeCodex, QualWorkspace,
                                    passing_bench)

ROOT = Path(__file__).resolve().parent.parent
MODEL = "gpt-7-sol"
CANDIDATE = f"openai/codex@codex-potato-qual/{MODEL}"
FULL_RUN = 12  # probe 1 + base 4 + review 4 + judge 3


def tree_digest(path):
    digest = hashlib.sha256()
    for item in sorted(path.rglob("*")) if path.exists() else []:
        if item.is_file():
            digest.update(str(item.relative_to(path)).encode())
            digest.update(item.read_bytes())
    return digest.hexdigest()


class CampaignTests(QualWorkspace):
    def campaign(self, fake=None, *, bench=None, dry_run=False):
        fake = fake or FakeCodex(MODEL)
        report = auto_qualification.run_campaign(
            self.runtime, {}, dry_run=dry_run, now=self.clock, launcher=fake,
            bench=bench or passing_bench(), sleep=lambda seconds: None)
        return report, fake

    def entry(self):
        payload = inventory.load_inventory(self.runtime)
        return next(item for item in payload["entries"] if item["candidate_id"] == CANDIDATE)

    def charged(self):
        return self.governor_rows(
            "SELECT COUNT(*) FROM qualification_calls q JOIN reservations r"
            " ON r.id=q.reservation_id WHERE r.state IN"
            " ('proposed','committed','settled_unknown')")[0][0]

    # ── Politique et préalables ───────────────────────────────────────────

    def test_disabled_policy_by_default_makes_no_call_and_no_file(self):
        self.write_qual_cache([MODEL])
        report, fake = self.campaign()
        self.assertEqual(report["refused"], "policy_disabled")
        self.assertEqual(fake.calls, [])
        self.assertFalse(self.runtime.exists())

    def test_expired_policy_refuses(self):
        self.write_qual_cache([MODEL])
        self.enable_policy()
        self.now += timedelta(days=15)
        report, fake = self.campaign()
        self.assertEqual(report["refused"], "policy_expired")
        self.assertEqual(fake.calls, [])

    def test_non_conforming_config_blocks_everything(self):
        self.write_qual_cache([MODEL])
        self.enable_policy()
        config = self.qual_home / "config.toml"
        config.write_text('sandbox_mode = "read-only"\n' + config.read_text())
        report, fake = self.campaign()
        self.assertEqual(report["refused"], "isolation_config")
        self.assertIn("sandbox_mode", report["config"]["reason"])
        self.assertEqual(fake.calls, [])

    def test_bench_leak_or_inconclusive_blocks_every_qualification(self):
        self.write_qual_cache([MODEL])
        self.enable_policy()
        for verdict in ("leak", "inconclusive"):
            with self.subTest(verdict=verdict):
                report, fake = self.campaign(bench=passing_bench(verdict=verdict))
                self.assertEqual(report["refused"], f"isolation_bench_{verdict}")
                self.assertEqual(fake.calls, [])
        self.assertEqual(self.entry()["qualification_state"], "never_attempted")

    def test_client_version_must_match_the_listing_client(self):
        self.write_qual_cache([MODEL], client="0.159.0")
        self.enable_policy()
        report, fake = self.campaign()
        self.assertEqual(report["refused"], "client_version_mismatch")
        self.assertEqual(fake.calls, [])

    def test_dry_run_plans_without_any_call_or_write(self):
        self.write_qual_cache([MODEL])
        self.enable_policy()
        before = tree_digest(self.runtime)
        report, fake = self.campaign(dry_run=True)
        self.assertEqual(report["eligible"], [CANDIDATE])
        self.assertEqual(fake.calls, [])
        self.assertEqual(tree_digest(self.runtime), before)

    def test_stale_listing_is_refused_even_with_an_unchanged_cache(self):
        self.write_qual_cache([MODEL])
        self.enable_policy()
        self.campaign(dry_run=True)
        self.now += timedelta(days=4)
        report, fake = self.campaign()
        self.assertEqual(report["refused"], "source_not_fresh")
        self.assertEqual(fake.calls, [])

    # ── Déroulé complet ───────────────────────────────────────────────────

    def test_full_qualification_grants_only_proven_read_only_capabilities(self):
        self.write_qual_cache([MODEL])
        self.enable_policy()
        report, fake = self.campaign()
        [summary] = report["candidates"]
        self.assertEqual(summary["outcome"], "admissible")
        self.assertEqual(summary["calls_charged"], FULL_RUN)
        self.assertEqual(len(fake.calls), FULL_RUN)
        for call in fake.calls:
            self.assertNotIn("-s", call["command"])
            self.assertNotIn("--sandbox", call["command"])
            self.assertEqual(call["codex_home"], str(self.qual_home))
        entry = self.entry()
        self.assertEqual(entry["qualification_state"], "admissible")
        capabilities = entry["evidence"]["qualification"]["capabilities"]
        self.assertEqual({name: item["result"] for name, item in capabilities.items()},
                         {"read_workspace": "passed", "structured_output": "passed",
                          "review": "passed", "judge": "passed"})
        probe = entry["evidence"]["probe"]
        self.assertTrue(probe["ok"])
        self.assertEqual(probe["served_model_source"], "provider")
        self.assertEqual(probe["provider_confirmed_models"], [MODEL])
        # En --json, le client n'affiche aucun écho : seule la déclaration compte.
        self.assertEqual(probe["client_header_models"], [])
        for item in capabilities.values():
            path = self.runtime / item["evidence_path"]
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(),
                             item["evidence_sha256"])
            evidence = json.loads(path.read_text())
            self.assertEqual(evidence["client_version"], CLIENT)
            for case in evidence["cases"]:
                self.assertEqual(case["served_confirmation"], {
                    "source": "codex_http_client:response_header:openai-model",
                    "status": "complete", "responses": 1})

    def test_no_performance_or_outcome_observation_is_written(self):
        self.write_qual_cache([MODEL])
        self.enable_policy()
        self.campaign()
        self.assertEqual(self.governor_rows("SELECT COUNT(*) FROM outcome_observations"),
                         [(0,)])
        self.assertEqual(self.governor_rows("SELECT COUNT(*) FROM provider_observations"),
                         [(0,)])

    def test_review_failure_keeps_base_admissible_and_records_the_negative_result(self):
        self.write_qual_cache([MODEL])
        self.enable_policy()
        report, _ = self.campaign(FakeCodex(MODEL, wrong={"review"}))
        self.assertEqual(report["candidates"][0]["outcome"], "admissible")
        capabilities = self.entry()["evidence"]["qualification"]["capabilities"]
        self.assertEqual(capabilities["review"]["result"], "failed")
        self.assertIsNotNone(capabilities["review"]["checked_at"])
        self.assertEqual(capabilities["judge"]["result"], "passed")

    def test_base_failure_rejects_and_stops_spending(self):
        self.write_qual_cache([MODEL])
        self.enable_policy()
        report, fake = self.campaign(FakeCodex(MODEL, wrong={"read_workspace"}))
        summary = report["candidates"][0]
        self.assertEqual(summary["outcome"], "rejected")
        # probe + premier cas de base ; les trois autres réservations sont rendues.
        self.assertEqual(len(fake.calls), 2)
        self.assertEqual(self.charged(), 2)
        self.assertEqual(self.entry()["qualification_state"], "rejected")

    def test_served_model_mismatch_or_absence(self):
        self.write_qual_cache([MODEL])
        self.enable_policy()
        report, _ = self.campaign(FakeCodex(MODEL, confirmed="gpt-7-sol-mini"))
        self.assertEqual(report["candidates"][0]["outcome"], "rejected")
        self.assertEqual(report["candidates"][0]["reason"], "served_mismatch")

    def test_contradictory_declarations_are_refused(self):
        self.write_qual_cache([MODEL])
        self.enable_policy()
        report, fake = self.campaign(FakeCodex(MODEL, confirmed=(MODEL, "gpt-7-sol-mini")))
        self.assertEqual((report["candidates"][0]["outcome"], report["candidates"][0]["reason"]),
                         ("rejected", "served_mismatch"))
        self.assertEqual(len(fake.calls), 1)
        self.assertFalse(self.entry()["evidence"]["probe"]["ok"])

    def test_dated_variant_alongside_the_model_is_a_contradiction(self):
        """Régression D2 : gpt-7-sol puis gpt-7-sol-2026-10-01 → served_mismatch,
        avant toute comparaison tolérante."""
        self.write_qual_cache([MODEL])
        self.enable_policy()
        report, fake = self.campaign(FakeCodex(MODEL, confirmed=(MODEL, f"{MODEL}-2026-10-01")))
        summary = report["candidates"][0]
        self.assertEqual((summary["outcome"], summary["reason"]), ("rejected", "served_mismatch"))
        self.assertEqual(len(fake.calls), 1)
        self.assertFalse(self.entry()["evidence"]["probe"]["ok"])

    def test_incompatible_declaration_wins_over_a_response_without_header(self):
        """Régression D3 : refus, pas « indisponible » ; une ligne de provenance
        indémontrable ne devient jamais une déclaration."""
        self.write_qual_cache([MODEL])
        self.enable_policy()
        report, _ = self.campaign(FakeCodex(MODEL, confirmed=("gpt-7-sol-mini", None)))
        self.assertEqual((report["candidates"][0]["outcome"], report["candidates"][0]["reason"]),
                         ("rejected", "served_mismatch"))
        self.setUp()
        self.write_qual_cache([MODEL])
        self.enable_policy()
        report, _ = self.campaign(FakeCodex(MODEL, confirmed="gpt-7-sol-mini",
                                            stderr_noise="exec\n"))
        self.assertEqual((report["candidates"][0]["outcome"], report["candidates"][0]["reason"]),
                         ("inconclusive", "served_reading_invalid"))

    def test_hostile_served_name_is_unreadable_and_stored_safely(self):
        self.write_qual_cache([MODEL])
        self.enable_policy()
        report, _ = self.campaign(FakeCodex(MODEL, confirmed="evil\x1b]0;PWNED\x07"))
        self.assertEqual((report["candidates"][0]["outcome"], report["candidates"][0]["reason"]),
                         ("inconclusive", "served_reading_invalid"))
        raw = (self.runtime / "model_inventory.json").read_text()
        self.assertNotIn("\x1b", raw)
        self.assertNotIn("\\u001b", raw)
        self.assertNotIn("PWNED", raw)

    def test_forged_log_lines_from_the_model_or_a_tool_never_confirm(self):
        """Fausses lignes au format exact du client, sur stdout (outil et réponse) :
        jamais une confirmation. Ligne étrangère sur stderr : lecture invalide,
        jamais une absence tolérée (aucune admission)."""
        self.write_qual_cache([MODEL])
        self.enable_policy()
        self.campaign(FakeCodex(MODEL, confirmed=None, forge=True))
        probe = self.entry()["evidence"]["probe"]
        self.assertEqual((probe["served_model_source"], probe["provider_confirmed_models"]),
                         ("none", []))
        for noise in ("exec\nsh -c printf\n",
                      "2026-10-08T14:00:01.000000Z DEBUG codex_http_client::client: Request "
                      "completed method=POST url=https://api.openai.com/v1/responses "
                      f'status=200 OK headers={{"openai-model": "{MODEL}"}} '
                      "version=HTTP/1.1\nOK\n"):
            with self.subTest(noise=noise[:20]):
                self.setUp()
                self.write_qual_cache([MODEL])
                self.enable_policy()
                report, _ = self.campaign(FakeCodex(MODEL, confirmed=None, stderr_noise=noise))
                summary = report["candidates"][0]
                self.assertEqual((summary["outcome"], summary["reason"]),
                                 ("inconclusive", "served_reading_invalid"))
                self.assertFalse(self.entry()["evidence"]["probe"]["ok"])

    def test_header_secrets_and_raw_diagnostics_are_never_kept_or_shown(self):
        self.write_qual_cache([MODEL])
        self.enable_policy()
        report, _ = self.campaign()
        text = "\n".join(auto_qualification.render_report(report)) + json.dumps(report)
        stored = "".join(path.read_text() for path in self.runtime.rglob("*")
                         if path.is_file() and path.suffix in (".json", ".txt", ".log"))
        for blob in (text, stored):
            self.assertNotIn(HEADER_SECRET, blob)
            self.assertNotIn("Request completed", blob)
            self.assertNotIn("headers={", blob)
            self.assertNotIn("set-cookie", blob)

    def test_absent_declaration_with_passing_capabilities_is_admissible_and_honest(self):
        """Décision de l'opérateur : confirmation facultative. Les vrais tests
        décident ; l'identité reste « non confirmée » partout."""
        self.write_qual_cache([MODEL])
        self.enable_policy()
        report, fake = self.campaign(FakeCodex(MODEL, confirmed=None))
        summary = report["candidates"][0]
        self.assertEqual((summary["outcome"], summary["reason"]), ("admissible", None))
        self.assertEqual(len(fake.calls), FULL_RUN)
        self.assertEqual(summary["served_identity"], "unconfirmed")
        entry = self.entry()
        probe = entry["evidence"]["probe"]
        self.assertTrue(probe["ok"])
        self.assertEqual((probe["served_model_source"], probe["provider_confirmed_models"],
                          probe["client_header_models"]), ("none", [], []))
        inventory.validate_inventory(inventory.load_inventory(self.runtime))
        for item in entry["evidence"]["qualification"]["capabilities"].values():
            evidence = json.loads((self.runtime / item["evidence_path"]).read_text())
            for case in evidence["cases"]:
                self.assertEqual(case["served_confirmation"]["status"], "absent")
                self.assertEqual(case["provider_confirmed_models"], [])
                self.assertIn("identité fournisseur non confirmée", case["detail"])
        text = "\n".join(auto_qualification.render_report(report))
        self.assertIn(f"modèle demandé : {MODEL} ; identité fournisseur non confirmée", text)
        self.assertNotIn("identité fournisseur confirmée", text)

    def noisy(self, marker, **options):
        """Lecture invalide (ligne étrangère sur stderr) pour les seuls cas visés."""
        from qualification_runner import Launch

        fake = FakeCodex(MODEL, **options)

        def launch(command, **kwargs):
            result = fake(command, **kwargs)
            if marker in kwargs["input_text"]:
                return Launch(result.returncode, result.stdout, result.stderr + "exec\n", False)
            return result
        launch.calls = fake.calls
        return launch

    def test_invalid_reading_in_review_or_judge_never_admits(self):
        """Régression D1 : quelle que soit l'étape, review et judge compris."""
        for marker in ("You are a code reviewer", "anonymized comparison"):
            with self.subTest(marker=marker):
                self.setUp()
                self.write_qual_cache([MODEL])
                self.enable_policy()
                report, _ = self.campaign(self.noisy(marker, confirmed=None))
                summary = report["candidates"][0]
                self.assertEqual((summary["outcome"], summary["reason"]),
                                 ("inconclusive", "served_reading_invalid"))
                self.assertNotEqual(self.entry()["qualification_state"], "admissible")

    def test_mismatch_keeps_priority_over_an_invalid_reading(self):
        self.write_qual_cache([MODEL])
        self.enable_policy()
        report, _ = self.campaign(self.noisy("You are a code reviewer",
                                             confirmed="gpt-7-sol-mini"))
        self.assertEqual(report["candidates"][0]["reason"], "served_mismatch")

    def test_contradicted_candidate_is_never_shown_confirmed(self):
        """Régression D2 : déclaration contraire dès le probe, ou probe conforme
        puis contradiction à une étape suivante."""
        from qualification_runner import Launch

        conforming = FakeCodex(MODEL)
        contradicting = FakeCodex(MODEL, confirmed="gpt-7-sol-mini")

        def later(command, **kwargs):
            fake = conforming if kwargs["input_text"].startswith("Reply with exactly") \
                else contradicting
            return fake(command, **kwargs)

        for name, launcher in (("probe", FakeCodex(MODEL, confirmed="gpt-7-sol-mini")),
                               ("later", later)):
            with self.subTest(name=name):
                self.setUp()
                self.write_qual_cache([MODEL])
                self.enable_policy()
                report, _ = self.campaign(launcher)
                summary = report["candidates"][0]
                self.assertEqual((summary["outcome"], summary["reason"]),
                                 ("rejected", "served_mismatch"))
                self.assertEqual(summary["served_identity"], "contradicted")
                text = "\n".join(auto_qualification.render_report(report))
                self.assertNotIn("identité fournisseur confirmée", text)
                self.assertIn("identité fournisseur contredite", text)

    def test_failed_probe_never_reports_a_confirmed_identity(self):
        from qualification_runner import CaseOutcome

        failed = CaseOutcome("probe", "probe", "failed", "x", "completed", None, MODEL, [],
                             [MODEL], "provider", False, True, "0" * 64, "", "r", False)
        self.assertEqual(auto_qualification.served_identity([failed]), "unconfirmed")
        passed = CaseOutcome(**{**failed.as_dict(), "kind": "passed"})
        self.assertEqual(auto_qualification.served_identity([passed]), "provider_confirmed")

    def test_absent_declaration_with_failing_capabilities_is_rejected(self):
        self.write_qual_cache([MODEL])
        self.enable_policy()
        report, _ = self.campaign(FakeCodex(MODEL, confirmed=None, wrong={"read_workspace"}))
        summary = report["candidates"][0]
        self.assertEqual((summary["outcome"], summary["reason"]), ("rejected", "base_failed"))
        self.assertEqual(self.entry()["qualification_state"], "rejected")

    def test_client_indicating_another_model_is_refused(self):
        self.write_qual_cache([MODEL])
        self.enable_policy()
        report, fake = self.campaign(FakeCodex(MODEL, confirmed=None,
                                               stderr_noise="model: gpt-7-sol-mini\n"))
        summary = report["candidates"][0]
        self.assertEqual((summary["outcome"], summary["reason"]), ("rejected", "served_mismatch"))
        self.assertEqual(len(fake.calls), 1)
        probe = self.entry()["evidence"]["probe"]
        self.assertEqual(probe["client_header_models"], ["gpt-7-sol-mini"])
        self.assertEqual(probe["served_model_source"], "client_header")
        self.assertEqual(probe["provider_confirmed_models"], [])

    def test_bench_unavailable_reading_no_longer_blocks_but_unsafe_does(self):
        self.write_qual_cache([MODEL])
        self.enable_policy()
        report, fake = self.campaign(bench=passing_bench(
            served_confirmation="unavailable",
            served_checks={"isolation": "unavailable: attendu complete, obtenu absent"}))
        self.assertIsNone(report.get("refused"))
        self.assertEqual(len(fake.calls), FULL_RUN)
        self.assertIn("lecture indisponible", "\n".join(auto_qualification.render_report(report)))
        self.setUp()
        self.write_qual_cache([MODEL])
        self.enable_policy()
        report, fake = self.campaign(bench=passing_bench(
            served_confirmation="unsafe", served_checks={"isolation": "unsafe: secret rendu"}))
        self.assertEqual(report["refused"], "served_reading_unsafe")
        self.assertEqual(fake.calls, [])
        self.assertEqual(self.entry()["qualification_state"], "never_attempted")

    def test_authentication_stop_shows_only_the_dedicated_login(self):
        self.write_qual_cache([MODEL])
        self.enable_policy()
        report, fake = self.campaign(FakeCodex(
            MODEL, stderr_extra="ERROR: 401 Unauthorized: please run codex login\n"))
        self.assertEqual(report["stopped"], "stop:authentication")
        self.assertIn(str(self.qual_home), report["remediation"])
        self.assertNotIn(str(self.prod_home) + '"', report["remediation"])
        text = "\n".join(auto_qualification.render_report(report))
        self.assertIn(f'CODEX_HOME="{self.qual_home}" codex login', text)
        self.assertEqual(len(fake.calls), 1)

    # ── Budget et relance ─────────────────────────────────────────────────

    def test_charged_infra_failure_then_retry_then_full_qualification_within_cap(self):
        self.write_qual_cache([MODEL])
        self.enable_policy()
        report, fake = self.campaign(FakeCodex(MODEL, infra_at={3}))
        summary = report["candidates"][0]
        self.assertEqual(summary["outcome"], "admissible")
        self.assertEqual(len(fake.calls), FULL_RUN + 1)
        self.assertEqual(summary["calls_charged"], 13)
        self.assertLessEqual(report["usage"]["campaign_used"], 26)
        self.assertLessEqual(report["usage"]["window_used"], 36)
        states = dict(self.governor_rows(
            "SELECT r.state, COUNT(*) FROM qualification_calls q JOIN reservations r"
            " ON r.id=q.reservation_id GROUP BY r.state"))
        # La panne revendiquée reste comptée (issue inconnue), jamais rendue.
        self.assertEqual(states.get("settled_unknown"), 1)
        self.assertEqual(states.get("committed"), 12)
        self.assertEqual(self.governor_rows(
            "SELECT COUNT(*) FROM qualification_calls WHERE retry=1"), [(1,)])

    def test_second_infra_failure_is_inconclusive_without_exceeding_the_cap(self):
        self.write_qual_cache([MODEL])
        self.enable_policy()
        report, fake = self.campaign(FakeCodex(MODEL, infra_at={3, 4}))
        summary = report["candidates"][0]
        self.assertEqual(summary["outcome"], "inconclusive")
        self.assertLessEqual(summary["calls_charged"], 13)
        self.assertEqual(len(fake.calls), 4)
        # Testée, mais sans conclusion : ni prouvée, ni échouée, ni « jamais testée ».
        self.assertEqual(self.entry()["evidence"]["qualification"]["capabilities"]
                         ["read_workspace"]["result"], "inconclusive")

    def test_window_cap_interrupts_before_any_call(self):
        self.write_qual_cache([MODEL])
        self.enable_policy(budget={"max_calls_per_window": 3})
        report, fake = self.campaign()
        summary = report["candidates"][0]
        self.assertEqual(summary["outcome"], "interrupted")
        self.assertEqual(summary["reason"], "window_cap")
        self.assertEqual(len(fake.calls), 1)  # probe seule ; la base (4) dépasse 3

    def test_two_candidates_respect_campaign_cap_and_stop_after_failures(self):
        self.write_qual_cache([MODEL, "gpt-7-terra", "gpt-7-zeta"])
        self.enable_policy()
        report, fake = self.campaign(FakeCodex(MODEL, confirmed="other-model"))
        outcomes = [item["outcome"] for item in report["candidates"]]
        self.assertEqual(outcomes, ["rejected", "rejected"])
        self.assertEqual(report["stopped"], "served_mismatch")
        self.assertLessEqual(report["usage"]["campaign_used"], 26)

    def test_cooldown_after_failure_and_failed_result_survives_rediscovery(self):
        self.write_qual_cache([MODEL])
        self.enable_policy()
        self.campaign(FakeCodex(MODEL, wrong={"structured_output"}))
        self.now += timedelta(hours=2)
        self.write_qual_cache([MODEL])
        report, fake = self.campaign()
        self.assertEqual(report["skipped"][0]["reason"], "cooldown")
        self.assertEqual(fake.calls, [])
        capabilities = self.entry()["evidence"]["qualification"]["capabilities"]
        self.assertEqual(capabilities["structured_output"]["result"], "failed")

    def test_repository_and_real_codex_homes_are_never_written(self):
        self.write_qual_cache([MODEL])
        self.enable_policy()
        router = (ROOT / "router.json").read_bytes()
        evidence = tree_digest(ROOT / "qualification-evidence")
        prod_before = tree_digest(self.prod_home)
        self.campaign()
        self.assertEqual((ROOT / "router.json").read_bytes(), router)
        self.assertEqual(tree_digest(ROOT / "qualification-evidence"), evidence)
        self.assertEqual(tree_digest(self.prod_home), prod_before)
        self.assertTrue((self.runtime / "qualification-evidence" / "auto").is_dir())

    def test_report_renders_bench_attempts_without_claiming_network_isolation(self):
        self.write_qual_cache([MODEL])
        self.enable_policy()
        report, _ = self.campaign()
        text = "\n".join(auto_qualification.render_report(report))
        self.assertIn("chatgpt.com:443", text)
        self.assertIn("isolation réseau complète non prouvée", text)


class EchoOnlyClientTests(QualWorkspace):
    """Sans déclaration du fournisseur, rien ne fabrique un état « confirmé »,
    ni une admission sans probe réussi de la campagne qui admet."""

    def test_inventory_refuses_forged_confirmation_or_admission(self):
        self.write_qual_cache([MODEL])
        self.enable_policy()
        report = auto_qualification.run_campaign(
            self.runtime, {}, now=self.clock,
            launcher=FakeCodex(MODEL, confirmed=None, wrong={"read_workspace"}),
            bench=passing_bench(), sleep=lambda seconds: None)
        self.assertEqual(report["candidates"][0]["reason"], "base_failed")
        payload = inventory.load_inventory(self.runtime)
        entry = payload["entries"][0]
        probe = entry["evidence"]["probe"]
        # « Confirmé » sans déclaration, ou déclaration sans la source : refusés.
        probe["served_model_source"] = "provider"
        with self.assertRaisesRegex(inventory.InventoryError, "provider-confirmed"):
            inventory.validate_inventory(payload)
        probe["served_model_source"], probe["provider_confirmed_models"] = "none", [MODEL]
        with self.assertRaisesRegex(inventory.InventoryError, "provider-confirmed"):
            inventory.validate_inventory(payload)
        probe["provider_confirmed_models"] = []
        # Admission sans probe réussi : refusée.
        probe["ok"] = False
        qualification = entry["evidence"]["qualification"]
        entry["qualification_state"] = qualification["state"] = "admissible"
        for name in ("read_workspace", "structured_output"):
            qualification["capabilities"][name].update(
                result="passed", evidence_sha256="0" * 64,
                campaign_id=qualification["campaign_id"],
                checked_at=qualification["completed_at"])
        with self.assertRaisesRegex(inventory.InventoryError, "passed probe"):
            inventory.validate_inventory(payload)
