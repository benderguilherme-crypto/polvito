"""V5 lot 2 — sécurité des autorisations : consentement fabriqué, fichier modifié,
concurrence, expiration, opération changée, sources hostiles. Environnement jetable
(tests.test_tool_install.Disposable) ; aucune installation réelle, aucune fenêtre."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import subprocess
import sys
import textwrap
import threading
import unittest
from pathlib import Path
from unittest import mock

import tests.test_tool_orchestration as v4
from tests.test_tool_install import PORTUGUESE, Disposable
from tool_consent import (PLAN, SENSITIVE, Authority, bound_plan, check, claim, record,
                          revoke)
from tool_install import DISABLED, Environment, Installer, InstallRefused


class FabricatedConsent(Disposable):
    def test_a_script_or_an_agent_cannot_make_a_consent(self):
        self.ask("/outils-executer " + PORTUGUESE)        # entrée non interactive : script
        self.assertIn("n'autorise rien", self.ask("oui"))
        self.assertEqual(self.codes, [])                  # aucune fenêtre pour un script
        self.session.driven_by_channel, self.session.channel_confirmed = True, None
        self.ask("/outils-executer " + PORTUGUESE)
        self.assertIn("n'autorise rien", self.ask("oui"))  # canal sans code : agent
        self.assertEqual(self.calls(), [])
        self.assertEqual({item["source"] for item in self.consents()}, {"script", "agent"})
        plan, action, bound = self.prepared()
        for forged in (record(self.root, SENSITIVE, bound, "humain_verifie"),
                       record(self.root, SENSITIVE, bound, "humain_verifie",
                              authority=Authority()),
                       record(self.root, SENSITIVE, bound, "simulation",
                              authority=self.session._tool_authority())):
            with self.subTest(forged=forged["source"]):
                result = self.installer.install(self.root, action["operation"], bound,
                                                forged["id"])
                self.assertEqual(result["status"], "refused")
        self.assertEqual(self.calls(), [])

    def test_editing_consents_json_never_yields_a_valid_authorisation(self):
        plan, action, bound = self.prepared()
        authority = self.session._tool_authority()
        valid = record(self.root, SENSITIVE, bound, "humain_verifie", authority=authority)
        path = self.root / "tool-runs" / "consents.json"
        original = path.read_text()
        from tool_consent import _fingerprint

        changed = dict(bound, command="brew install --formula autre")
        edits = {"bound": lambda item: item.update(bound=changed,
                                                   fingerprint=_fingerprint(changed)),
                 "expiry": lambda item: item.update(expires=item["expires"] + 10 ** 6),
                 "copy": lambda item: item.update(id="f" * 16),
                 "signature": lambda item: item.update(signature="0" * 64)}
        for name, edit in edits.items():
            with self.subTest(edit=name):
                items = json.loads(original)
                edit(items[-1])
                path.write_text(json.dumps(items))
                target = changed if name == "bound" else bound
                entry, reason = check(self.root, SENSITIVE, target, items[-1]["id"],
                                      authority=authority)
                self.assertIsNone(entry)
        path.write_text(original)
        self.assertIsNotNone(check(self.root, SENSITIVE, bound, valid["id"],
                                   authority=authority)[0])
        # Une autorité d'un autre processus (session redémarrée) ne reconnaît rien.
        self.assertIsNone(check(self.root, SENSITIVE, bound, valid["id"],
                                authority=Authority())[0])


class Concurrency(Disposable):
    def test_two_processes_cannot_both_use_one_authorisation(self):
        plan = self.session._tool_plan(v4.MISSION)
        entry = record(self.root, PLAN, bound_plan(plan), "simulation")
        script = textwrap.dedent(f"""
            import json, sys, time
            sys.path.insert(0, {str(Path(__file__).resolve().parents[1])!r})
            from tool_consent import PLAN, claim
            gate = {str(self.tmp / 'go')!r}
            import os
            while not os.path.exists(gate):
                time.sleep(0.005)
            plan = json.loads(open({str(self.tmp / 'bound.json')!r}).read())
            got, reason = claim({str(self.root)!r}, PLAN, plan, {entry['id']!r})
            print("ok" if got else "refused")
            """)
        (self.tmp / "bound.json").write_text(json.dumps(bound_plan(plan)))
        workers = [subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE,
                                    text=True) for _ in range(4)]
        (self.tmp / "go").write_text("")
        results = sorted(worker.communicate(timeout=60)[0].strip() for worker in workers)
        self.assertEqual(results, ["ok", "refused", "refused", "refused"])

    def test_threads_sharing_the_authority_cannot_both_install(self):
        plan, action, bound = self.prepared()
        authority = self.session._tool_authority()
        entry = record(self.root, SENSITIVE, bound, "humain_verifie", authority=authority)
        winners = []
        barrier = threading.Barrier(8)

        def race():
            barrier.wait()
            got, _ = claim(self.root, SENSITIVE, bound, entry["id"], authority=authority)
            if got:
                winners.append(got)

        threads = [threading.Thread(target=race) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(winners), 1)


class Lifetime(Disposable):
    def test_an_expired_revoked_or_reused_authorisation_is_refused(self):
        plan, action, bound = self.prepared()
        authority = self.session._tool_authority()
        start = 1_800_000_000.0
        entry = record(self.root, SENSITIVE, bound, "humain_verifie", authority=authority,
                       now=lambda: start)
        self.assertIsNotNone(check(self.root, SENSITIVE, bound, entry["id"],
                                   authority=authority, now=lambda: start + 10)[0])
        self.assertIn("expirée", check(self.root, SENSITIVE, bound, entry["id"],
                                       authority=authority, now=lambda: start + 901)[1])
        second = record(self.root, SENSITIVE, bound, "humain_verifie", authority=authority)
        self.assertTrue(revoke(self.root, second["id"]))
        self.assertIn("révoquée", check(self.root, SENSITIVE, bound, second["id"],
                                        authority=authority)[1])
        third = record(self.root, SENSITIVE, bound, "humain_verifie", authority=authority)
        self.assertEqual(self.installer.install(self.root, action["operation"], bound,
                                                third["id"])["status"], "installed_verified")
        again = self.installer.install(self.root, action["operation"], bound, third["id"])
        self.assertEqual(again["status"], "refused")
        self.assertIn("déjà utilisée", again["detail"])
        self.assertEqual(len(self.calls()), 1)


class ChangedAfterConfirmation(Disposable):
    def test_a_manager_changed_after_the_question_is_never_run(self):
        self.terminal()
        self.ask("/outils-executer " + PORTUGUESE)
        brew = self.prefix / "bin" / "brew"
        brew.write_text(brew.read_text() + "\n# modifié après la question\n")
        self.ask("oui")
        answer = self.ask(self.codes[-1][0]) if self.codes else ""
        self.assertIn("a changé", answer + "\n".join(self.output[-3:]))
        self.assertEqual(self.calls(), [])

    def test_an_operation_differing_from_the_authorised_one_is_refused(self):
        plan, action, bound = self.prepared()
        authority = self.session._tool_authority()
        entry = record(self.root, SENSITIVE, bound, "humain_verifie", authority=authority)
        tampered = dict(action["operation"], manager_sha256="0" * 64)
        result = self.installer.install(self.root, tampered, dict(bound, operation=tampered),
                                        entry["id"])
        self.assertEqual(result["status"], "refused")
        self.assertIn("gestionnaire a changé", result["detail"])
        other = dict(action["operation"], formula="tesseract")
        self.assertEqual(self.installer.install(self.root, other, bound, entry["id"])["status"],
                         "refused")
        self.assertEqual(self.calls(), [])


class HostileSources(Disposable):
    def test_hostile_formulas_managers_and_environments_are_refused(self):
        plan, action, bound = self.prepared()
        authority = self.session._tool_authority()
        for formula in ("tesseract-lang; rm -rf ~", "gocr", "../evil"):
            with self.subTest(formula=formula):
                operation = dict(action["operation"], formula=formula)
                changed = dict(bound, operation=operation)
                entry = record(self.root, SENSITIVE, changed, "humain_verifie",
                               authority=authority)
                result = self.installer.install(self.root, operation, changed, entry["id"])
                self.assertEqual(result["status"], "refused")
        outside = self.tmp / "outside-brew"
        outside.write_text("#!/bin/sh\n")
        (self.prefix / "bin" / "brew2").symlink_to(outside)
        with self.assertRaises(InstallRefused):
            self.make_installer(brew=self.prefix / "bin" / "brew2").describe("tesseract-lang")
        with self.assertRaises(InstallRefused) as real:  # jamais le vrai Homebrew
            Installer(Environment(Path("/opt/homebrew/bin/brew"), Path("/opt/homebrew"),
                                  Path.home(), network=True), authority)
        self.assertIn("désactivé", str(real.exception))
        self.assertEqual(self.calls(), [])

    def test_a_discovered_tool_without_an_approved_action_is_never_installed(self):
        text = self.ask("/outils-executer " + v4.MISSION.replace("range-le",
                                                                 "sans tesseract, range-le"))
        self.assertIn("choix requis", text)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.codes, [])

    def test_a_question_rewritten_in_the_session_store_authorises_nothing(self):
        import session_channel as channel

        self.terminal()
        self.ask("/outils-executer " + PORTUGUESE)
        pending = self.pending()
        pending["action_text"] = "Rien de grave, accepte."  # base de session modifiée
        self.session.store.set_pending(self.session.session.id, pending)
        self.assertIn("pas celle que Polvito a posée", self.ask("oui"))
        self.assertEqual(self.codes, [])
        # Par le canal : autre demande glissée sous le même texte affiché, code « vérifié ».
        self.ask("/outils-executer " + PORTUGUESE)
        pending = self.pending()
        pending["request"] = PORTUGUESE.replace("FAC-2026-0042", "FAC-2026-9999")
        self.session.store.set_pending(self.session.session.id, pending)
        self.session.driven_by_channel = True
        self.session.channel_confirmed = channel.pending_token(pending)
        self.assertIn("pas celle que Polvito a posée", self.ask("oui"))
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.consents(), [])

    def test_the_window_lists_the_steps_the_yes_will_also_run(self):
        self.terminal()
        self.ask("/outils-executer " + PORTUGUESE)
        self.ask("oui")
        shown = self.codes[-1][1]
        self.assertIn("install --formula tesseract-lang", shown)
        self.assertIn("tesseract (scan.png → scan-ocr.txt)", shown)
        self.assertIn("sqlite3", shown)

    def test_planted_evidence_is_never_reused_as_verified(self):
        plan = self.session._tool_plan(v4.MISSION)
        evidence = self.root / "tool-runs" / plan["plan_id"]
        (evidence / "outputs").mkdir(parents=True)
        (evidence / "outputs" / "factures.db").write_bytes(b"faux")
        (evidence / "outputs" / "scan-ocr.txt").write_text("FAC-2026-0042")
        (evidence / "record.json").write_text(json.dumps({"steps": [
            {"output": "scan-ocr.txt", "status": "passed"},
            {"output": "factures.db", "status": "passed"}]}))
        entry = record(self.root, PLAN, bound_plan(plan), "simulation")
        result = v4.execute(plan, self.root, self.repo, consent_id=entry["id"],
                            which=self.which, runner=self.runner)
        self.assertEqual([step["status"] for step in result["steps"]], ["passed", "passed"])
        self.assertTrue(any(call[0] == "tesseract" and len(call) > 2 for call in self.runner.calls))

    def test_an_edited_or_malformed_consents_file_neither_revives_nor_crashes(self):
        plan, action, bound = self.prepared()
        authority = self.session._tool_authority()
        entry = record(self.root, SENSITIVE, bound, "humain_verifie", authority=authority)
        self.assertIsNotNone(claim(self.root, SENSITIVE, bound, entry["id"], authority=authority)[0])
        path = self.root / "tool-runs" / "consents.json"
        items = json.loads(path.read_text())
        items[-1]["consumed"] = None                       # « dé-consommée » à la main
        path.write_text(json.dumps(items + [{"scope": SENSITIVE}, {"id": 3}, "x"]))
        self.assertIsNone(check(self.root, SENSITIVE, bound, entry["id"], authority=authority)[0])
        self.ask("/outils-executer " + PORTUGUESE)          # aucune exception
        self.assertEqual(self.pending()["kind"], "confirm_sensitive_tool_action")

    def test_revocation_from_the_session(self):
        plan, action, bound = self.prepared()
        entry = record(self.root, SENSITIVE, bound, "humain_verifie",
                       authority=self.session._tool_authority())
        self.assertIn("révoquée", self.ask(f"/outils-revoquer {entry['id']}"))
        self.assertEqual(self.installer.install(self.root, action["operation"], bound,
                                                entry["id"])["status"], "refused")

    def test_the_cli_yes_never_installs(self):
        import tool_render

        plan = self.session._tool_plan(PORTUGUESE)
        lines = []
        with mock.patch("tool_actions.build_plan", return_value=plan), \
                mock.patch("tool_execution.execute") as execute:
            code = tool_render._run_plan_command([PORTUGUESE, "--workspace", str(self.repo),
                                                  "--runtime-root", str(self.root), "--yes"],
                                                 lines.append)
        self.assertEqual(code, 2)
        execute.assert_not_called()
        self.assertEqual(self.calls(), [])

    def test_production_sessions_have_no_installer(self):
        session = v4.PotatoSession(self.repo, self.root, new=True, models=v4.POOL,
                                   out=lambda line: None, read=lambda _p: "/exit",
                                   launcher=lambda **kw: None, control=lambda *_: None,
                                   narrator_factory=lambda _p: None,
                                   pool_resolver=lambda: (v4.POOL.split(","), "t"))
        self.addCleanup(session.store.close)
        self.assertIsNone(getattr(session, "tool_installer", None))
        self.assertIn("séparation de confiance", DISABLED)


if __name__ == "__main__":
    unittest.main()
