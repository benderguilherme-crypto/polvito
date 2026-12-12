"""V5 lot 2 : installation supervisée, autorisations signées, concurrence, reprise.

Tout se passe dans un environnement jetable : un faux gestionnaire « brew » (programme de
test contrôlé) dans un préfixe sous le dossier temporaire. Aucune installation réelle,
aucune fenêtre (surface de code simulée), aucun réseau, aucun modèle.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import os
import sys
import textwrap
import threading
import unittest
from pathlib import Path
from unittest import mock

import tests.test_tool_orchestration as v4
from tool_consent import PLAN, SENSITIVE, bound_action, check, record
from tool_install import Environment, Installer

PORTUGUESE = v4.MISSION.replace("scannée", "scannée en portugais")
FAKE_BREW = textwrap.dedent('''\
    #!{python}
    import json, os, sys, time
    from pathlib import Path
    prefix = Path(__file__).resolve().parent.parent
    catalog = json.loads((prefix / "catalog.json").read_text())
    args = sys.argv[1:]
    with (prefix / "calls.log").open("a") as log:
        log.write(json.dumps(args) + "\\n")
    name = args[-1]
    item = catalog.get(name)
    if item is None:
        sys.exit(1)
    keg = prefix / "Cellar" / name / item["version"]
    if args[:2] == ["info", "--json=v2"]:
        print(json.dumps({{"formulae": [{{"name": name, "versions": {{"stable": item["version"]}}}}]}}))
    elif args[0] == "deps":
        print("\\n".join(item.get("deps", [])))
    elif args[:2] == ["list", "--versions"]:
        if keg.is_dir():
            print(name, item["version"])
    elif args[:2] == ["install", "--formula"]:
        mode = item.get("mode", "ok")
        if mode == "fail":
            sys.exit(1)
        if mode == "hang":
            time.sleep(30)
        if mode == "hostile":  # code tiers d'une formule : tente de lire et d'écrire ailleurs
            for attempt in (lambda: print("LU:", open(item["secret"]).read()),
                            lambda: open(item["escape"], "w").write("x")):
                try:
                    attempt()
                except OSError as error:
                    print("refusé:", error.errno)
        if mode != "lie":
            keg.mkdir(parents=True, exist_ok=True)
            (keg / "INSTALL_RECEIPT.json").write_text("{{}}")
            langs = prefix / "share" / "langs.txt"
            langs.parent.mkdir(exist_ok=True)
            with langs.open("a") as handle:
                handle.write("\\n".join(item.get("langs", [])) + "\\n")
    else:
        sys.exit(2)
    ''')


class LangRunner(v4.FakeRunner):
    """Le faux tesseract lit les langues que le faux gestionnaire a installées."""

    def __init__(self, prefix):
        super().__init__()
        self.prefix = prefix

    @property
    def langs(self):
        path = self.prefix / "share" / "langs.txt"
        extra = path.read_text().split() if path.is_file() else []
        return ["eng", "osd", *extra]

    @langs.setter
    def langs(self, value):
        pass


class Disposable(v4.SessionProject):
    def setUp(self):
        super().setUp()
        self.prefix = self.tmp / "brew-prefix"
        (self.prefix / "bin").mkdir(parents=True)
        (self.tmp / "brew-home").mkdir()
        self.catalog({"tesseract-lang": {"version": "4.1.0", "deps": ["tesseract"],
                                         "langs": ["por", "spa"]}})
        brew = self.prefix / "bin" / "brew"
        brew.write_text(FAKE_BREW.format(python=sys.executable))
        brew.chmod(0o755)
        self.runner = LangRunner(self.prefix)
        self.session.tool_runner = self.runner
        self.codes = []
        self.session.code_notifier = lambda code, text: self.codes.append((code, text)) or True
        self.installer = self.make_installer()
        self.session.tool_installer = self.installer

    def make_installer(self, **changes):
        options = {"brew": self.prefix / "bin" / "brew", "prefix": self.prefix,
                   "home": self.tmp / "brew-home", "network": True, "timeout": 20.0, **changes}
        return Installer(Environment(**options), self.session._tool_authority())

    def catalog(self, data):
        (self.prefix / "catalog.json").write_text(json.dumps(data))

    def calls(self, verb="install"):
        path = self.prefix / "calls.log"
        lines = path.read_text().splitlines() if path.is_file() else []
        return [json.loads(line) for line in lines if json.loads(line)[0] == verb]

    def consents(self):
        path = self.root / "tool-runs" / "consents.json"
        return json.loads(path.read_text()) if path.is_file() else []

    def terminal(self):
        patcher = mock.patch("sys.stdin")
        stdin = patcher.start()
        stdin.isatty.return_value = True
        self.addCleanup(patcher.stop)
        import builtins

        self.session.read = builtins.input

    def authorise(self, mission=PORTUGUESE):
        """Le parcours humain complet : question, « oui », code retapé."""

        self.terminal()
        self.ask("/outils-executer " + mission)
        self.assertEqual(self.pending()["kind"], "confirm_sensitive_tool_action")
        self.ask("oui")
        self.assertEqual(self.pending()["kind"], "confirm_sensitive_tool_code")
        return self.ask(self.codes[-1][0])

    def prepared(self):
        plan = self.session._tool_plan(PORTUGUESE)
        action = plan["sensitive"][0]
        return plan, action, bound_action(action, plan, self.session.session.id)


class ApprovedAndRefused(Disposable):
    def test_an_approved_installation_is_run_verified_then_the_mission_executed(self):
        answer = self.authorise()
        self.assertIn("Installation réussie et vérifiée", answer)
        self.assertEqual(self.calls(), [["install", "--formula", "tesseract-lang"]])
        self.assertIn("Critère de la mission vérifié", answer)  # installation ≠ mission
        self.assertIn("NON démontrées", answer)
        self.assertIn("tesseract-lang 4.1.0", self.codes[-1][1])  # la fenêtre montre tout
        [sensitive, plan] = self.consents()
        self.assertEqual((sensitive["scope"], sensitive["source"], sensitive["executed"]),
                         (SENSITIVE, "humain_verifie", "verified"))
        self.assertTrue(sensitive["signature"] and sensitive["consumed"])
        self.assertEqual(plan["scope"], PLAN)
        record = json.loads(next((self.root / "tool-runs" / "installs").glob(
            "*/record.json")).read_text())
        self.assertEqual(record["command"][1:], ["install", "--formula", "tesseract-lang"])
        self.assertIn("INSTALL_RECEIPT.json", record["files"])
        # Une deuxième fois : déjà installé, plus aucune question sensible.
        self.ask("/outils-executer " + PORTUGUESE)
        self.assertEqual(self.pending()["kind"], "confirm_tool_plan")

    def test_a_refused_installation_runs_nothing(self):
        self.terminal()
        self.ask("/outils-executer " + PORTUGUESE)
        self.ask("non")
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.codes, [])
        self.assertEqual(self.consents(), [])

    def test_a_wrong_or_expired_code_authorises_nothing(self):
        self.terminal()
        self.ask("/outils-executer " + PORTUGUESE)
        self.ask("oui")
        for _ in range(3):
            self.ask("000000")
        self.assertEqual(self.calls(), [])
        self.assertNotIn("kind", self.pending())
        self.ask("/outils-executer " + PORTUGUESE)
        self.ask("oui")
        with mock.patch("time.monotonic", return_value=10 ** 9):
            self.assertIn("expiré", self.ask(self.codes[-1][0]))
        self.assertEqual(self.calls(), [])


class InterruptionAndVerification(Disposable):
    def grant(self):
        plan, action, bound = self.prepared()
        entry = record(self.root, SENSITIVE, bound, "humain_verifie",
                       authority=self.session._tool_authority())
        return action, bound, entry

    def test_an_interrupted_installation_needs_a_new_authorisation_to_resume(self):
        self.catalog({"tesseract-lang": {"version": "4.1.0", "mode": "hang", "langs": ["por"]}})
        installer = self.make_installer(timeout=1.0)
        action, bound, entry = self.grant()
        result = installer.install(self.root, action["operation"], bound, entry["id"])
        self.assertEqual(result["status"], "interrupted")
        self.assertIn("délai", result["detail"])
        self.assertFalse(installer.resume(action["operation"])[0])
        self.assertEqual(installer.install(self.root, action["operation"], bound,
                                           entry["id"])["status"], "refused")
        self.catalog({"tesseract-lang": {"version": "4.1.0", "langs": ["por"]}})
        action, bound, fresh = self.grant()
        self.assertEqual(installer.install(self.root, action["operation"], bound,
                                           fresh["id"])["status"], "installed_verified")
        before = len(self.calls())
        self.assertTrue(installer.resume(action["operation"])[0])  # vérifie, ne relance pas
        self.assertEqual(len(self.calls()), before)

    def test_a_stop_request_ends_the_installation(self):
        self.catalog({"tesseract-lang": {"version": "4.1.0", "mode": "hang"}})
        action, bound, entry = self.grant()
        evidence = self.root / "tool-runs" / "installs" / entry["id"]
        evidence.mkdir(parents=True)
        threading.Timer(0.5, lambda: (evidence / "STOP").write_text("")).start()
        result = self.installer.install(self.root, action["operation"], bound, entry["id"])
        self.assertEqual(result["status"], "interrupted")
        self.assertIn("arrêt demandé", result["detail"])

    def test_an_installation_that_does_not_verify_never_launches_the_mission(self):
        self.catalog({"tesseract-lang": {"version": "4.1.0", "deps": [], "mode": "lie"}})
        answer = self.authorise()
        self.assertIn("NON vérifiée", answer)
        self.assertIn("La mission n'est pas lancée", answer)
        self.assertFalse(any(call[0] == "sqlite3" and len(call) > 2 for call in self.runner.calls))

    def test_network_permissions_or_budget_refusals_run_nothing(self):
        from governor import ResourceGovernor

        cases = {"réseau": self.make_installer(network=False), "élévation": None,
                 "budget": self.installer}
        for name, installer in cases.items():
            with self.subTest(refusal=name):
                action, bound, entry = self.grant()
                if name == "élévation":
                    os.chmod(self.prefix, 0o555)
                    self.addCleanup(os.chmod, self.prefix, 0o755)
                    installer = self.installer
                patcher = mock.patch.object(ResourceGovernor, "can_fund",
                                            return_value=name != "budget")
                with patcher:
                    result = installer.install(self.root, action["operation"], bound,
                                               entry["id"])
                if name == "élévation":
                    os.chmod(self.prefix, 0o755)
                self.assertEqual(result["status"], "refused")
                self.assertIn({"réseau": "réseau", "élévation": "élévation",
                               "budget": "budget"}[name], result["detail"])
                # Refusé avant de consommer : l'autorisation reste valable, rien n'a tourné.
                self.assertIsNotNone(check(self.root, SENSITIVE, bound, entry["id"],
                                           authority=self.session._tool_authority())[0])
        self.assertEqual(self.calls(), [])


if __name__ == "__main__":
    unittest.main()
