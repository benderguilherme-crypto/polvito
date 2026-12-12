"""V5 : la sélection (V3) gouverne le plan (V4), et une autorisation dit qui l'a donnée.

Exécution simulée (tests.test_tool_orchestration.FakeRunner), canal réel avec une
surface de code simulée : aucune fenêtre, aucun réseau, aucune installation, aucun modèle.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import builtins
import json
import threading
import time
import unittest
from unittest import mock

import session_channel as channel
from session import PotatoSession
from tests.test_tool_intelligence import git
import tests.test_tool_orchestration as v4
from tool_actions import ExecutionRefused, plan_lines
from tool_bridge import requests_for
from tool_consent import PLAN, SENSITIVE, Authority, bound_action, bound_plan, check, record
from tool_execution import execute, result_lines

LOCAL = v4.MISSION.replace("range-le", "en local, sans envoyer le document à un service externe, "
                        "range-le")
REFUSED = v4.MISSION.replace("range-le", "sans tesseract, range-le")
PORTUGUESE = v4.MISSION.replace("scannée", "scannée en portugais")


class SelectionGovernsThePlan(v4.Project):
    def test_each_step_says_what_the_selection_decided(self):
        plan = self.plan()
        self.assertEqual(plan["selection"]["main"], "ocr")
        ocr, store = plan["steps"]
        self.assertIn("sélection", ocr["why"])
        self.assertIn("conversion imposée", store["why"])
        # La V3 préférait un service externe : il n'est pas employé, et le plan dit pourquoi.
        notes = " ".join(plan["notes"])
        self.assertIn("service externe", notes)
        self.assertIn("non employé", notes)

    def test_a_local_only_mission_lets_the_selection_choose_the_tool(self):
        plan = self.plan(LOCAL)
        self.assertEqual(plan["selection"]["level"], "A")
        self.assertIn("choisi par la sélection", plan["steps"][0]["why"])
        self.assertEqual(plan["notes"], [])

    def test_a_tool_refused_in_the_selection_is_never_planned(self):
        allowed, refused = self.plan(), self.plan(REFUSED)
        self.assertIn("tesseract", [step["tool"] for step in allowed["steps"]])
        self.assertNotIn("tesseract", json.dumps(refused["steps"]))
        self.assertFalse(refused["executable"])
        self.assertTrue(refused["blocked"])
        self.runner.calls.clear()
        with self.assertRaises(ExecutionRefused):
            self.run_plan(refused)
        self.assertEqual(self.runner.calls, [])

    def test_a_recommended_tool_without_an_approved_action_is_prepared_never_run(self):
        source = self.repo / ".potato" / "tool-sources"
        source.mkdir(parents=True)
        (source / "zorb.json").write_text(json.dumps({
            "format": "potato-tool-source-1", "candidates": [
                {"id": "zorbocr", "name": "zorbocr", "capabilities": ["ocr"],
                 "availability": "installed", "delivery": "local"}]}))
        self.tools["zorbocr"] = "/opt/fake/bin/zorbocr"
        plan = self.plan(REFUSED + " Utilise zorbocr.")
        self.assertNotIn("zorbocr", json.dumps(plan["steps"]))
        self.assertFalse(plan["executable"])
        self.assertFalse(any(call[0] == "zorbocr" for call in self.runner.calls))

    def test_equivalent_candidates_are_never_chosen_for_an_irreversible_action(self):
        def item(name, **extra):
            return {"id": name, "name": name, "kind": "cli", "availability": "discovered",
                    "delivery": "local", "rank": 1, "chosen": False, "finalist": True,
                    "evidence": [], "uncertainties": [], "brew": f"formula {name}",
                    "cost": "free", **extra}

        tie = {"level": "C", "candidates": {"ocr": [item("gocr", chosen=True), item("ocrad")]}}
        prepared, question = requests_for(tie, "ocr", request=v4.MISSION)
        self.assertEqual([item["command"] for item in prepared],
                         ["brew install gocr", "brew install ocrad"])
        self.assertTrue(all(item["option"] for item in prepared))
        self.assertIn("choix requis", question)
        lone = {"level": "A", "candidates": {"ocr": [item("ocrad", chosen=True)]}}
        [request], question = requests_for(lone, "ocr", request=v4.MISSION)
        self.assertIsNone(question)
        self.assertEqual(request["command"], "brew install ocrad")
        self.assertFalse(request["approved_action"])


class ConsentProvenance(v4.SessionProject):
    def sensitive_question(self, mission=PORTUGUESE):
        self.ask("/outils-executer " + mission)
        pending = self.pending()
        self.assertEqual(pending["kind"], "confirm_sensitive_tool_action")
        return pending

    def consents(self):
        return json.loads((self.root / "tool-runs" / "consents.json").read_text())

    def test_a_script_yes_is_never_a_human_authorisation(self):
        self.sensitive_question()
        answer = self.ask("oui")
        [entry] = self.consents()
        self.assertEqual(entry["source"], "script")
        self.assertFalse(entry["human"] or entry["authenticated"] or entry["authorizes"])
        self.assertIn("n'autorise rien", answer)

    def test_a_simulated_or_agent_yes_is_never_a_human_authorisation(self):
        for flags, expected in (({"consent_simulation": True}, "simulation"),
                                ({"driven_by_channel": True, "channel_confirmed": None}, "agent")):
            with self.subTest(source=expected):
                self.sensitive_question()
                for key, value in flags.items():
                    setattr(self.session, key, value)
                self.ask("oui")
                for key in flags:
                    delattr(self.session, key)
                self.assertEqual(self.consents()[-1]["source"], expected)
                self.assertFalse(self.consents()[-1]["authorizes"])

    def test_only_the_verified_code_or_the_terminal_counts_as_the_user(self):
        pending = self.sensitive_question()
        self.session.driven_by_channel = True
        self.session.channel_confirmed = channel.pending_token(pending)
        answer = self.ask("oui")
        entry = self.consents()[-1]
        self.assertEqual((entry["source"], entry["authenticated"], entry["authorizes"]),
                         ("humain_verifie", True, True))
        self.assertFalse(entry["executed"])
        self.assertIn("non exécutée", answer)
        self.assertFalse(any(call[0] == "brew" for call in self.runner.calls))
        # Déjà autorisée pour cette opération exacte : plus de question, et rien d'exécuté.
        self.ask("/outils-executer " + PORTUGUESE)
        self.assertNotEqual(self.pending().get("kind"), "confirm_sensitive_tool_action")
        self.assertIn("Autorisation déjà enregistrée", "\n".join(self.output[-8:]))
        # Une autre demande ne profite pas du code vérifié pour la précédente.
        self.sensitive_question(PORTUGUESE.replace("portugais", "espagnol"))
        self.ask("oui")
        self.assertEqual(self.consents()[-1]["source"], "agent")
        del self.session.driven_by_channel, self.session.channel_confirmed
        self.session.read = builtins.input
        codes = []
        self.session.code_notifier = lambda code, text: codes.append(code) or True
        with mock.patch("sys.stdin") as stdin:
            stdin.isatty.return_value = True
            self.sensitive_question(PORTUGUESE.replace("portugais", "italien"))
            self.ask("oui")  # un terminal se simule : le code est exigé, rien n'est gardé
            self.assertEqual(self.pending()["kind"], "confirm_sensitive_tool_code")
            self.assertEqual(self.consents()[-1]["source"], "agent")
            self.ask(codes[-1])
        self.assertEqual(self.consents()[-1]["source"], "humain_verifie")

    def test_equivalent_options_are_prepared_but_none_is_put_to_consent(self):
        text = self.ask("/outils-executer " + REFUSED)
        self.assertNotIn(self.pending().get("kind"), {"confirm_sensitive_tool_action",
                                                      "confirm_tool_plan"})
        self.assertIn("choix requis", text)
        self.assertIn("Option préparée", text)
        self.assertFalse((self.root / "tool-runs" / "consents.json").exists())

    def test_a_plan_authorisation_never_covers_an_installation(self):
        self.ask("/outils-executer " + v4.MISSION)
        self.ask("oui")  # plan local confiné, lancé et tracé comme réponse d'un script
        [plan_consent] = self.consents()
        self.assertEqual((plan_consent["scope"], plan_consent["source"]), (PLAN, "script"))
        self.assertTrue(plan_consent["consumed"])
        plan = self.session._tool_plan(PORTUGUESE)
        bound = bound_action(plan["sensitive"][0], plan)
        entry, reason = check(self.root, SENSITIVE, bound, plan_consent["id"])
        self.assertIsNone(entry)
        self.assertIn("ne couvre pas", reason)
        self.assertEqual(check(self.root, SENSITIVE, bound)[0], None)

    def test_a_yes_is_refused_when_the_action_changed_before_it(self):
        pending = self.sensitive_question()
        (self.repo / "autre.txt").write_text("x")
        git(self.repo, "add", ".")
        git(self.repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "moved")
        self.session.driven_by_channel = True
        self.session.channel_confirmed = channel.pending_token(pending)
        answer = self.ask("oui")
        self.assertIn("a changé", answer)
        self.assertFalse((self.root / "tool-runs" / "consents.json").exists())


class ChangedOperation(v4.Project):
    def test_any_change_to_an_authorised_action_invalidates_it(self):
        plan = self.plan(PORTUGUESE)
        action = plan["sensitive"][0]
        bound = bound_action(action, plan)
        authority = Authority()
        record(self.root, SENSITIVE, bound, "humain_verifie", authority=authority)
        self.assertIsNotNone(check(self.root, SENSITIVE, bound, authority=authority)[0])
        for field, value in (("command", "brew install tesseract-lang evil"),
                             ("destination", "https://ailleurs.example"),
                             ("data", "le document de la mission"),
                             ("head", "0" * 40), ("consequences", "aucune")):
            with self.subTest(field=field):
                entry, reason = check(self.root, SENSITIVE, {**bound, field: value},
                                      authority=authority)
                self.assertIsNone(entry)
                self.assertIn(field, reason)
        other = dict(bound, tool="autre-outil")  # autre outil : aucune autorisation
        self.assertIn("aucune autorisation", check(self.root, SENSITIVE, other)[1])

    def test_a_changed_plan_is_refused_even_with_an_authorisation(self):
        plan = self.plan()
        consent = self.grant(plan)
        changed = self.plan(v4.MISSION.replace("FAC-2026-0042", "FAC-2026-0043"))
        with self.assertRaises(ExecutionRefused) as refused:
            self.run_plan(changed, consent_id=consent)
        self.assertIn("a changé", str(refused.exception))
        with self.assertRaises(ExecutionRefused):
            execute(plan, self.root, self.repo, consent_id=None, which=self.which,
                    runner=self.runner)


class Interrupted(v4.FakeRunner):
    def __call__(self, command, copy, **kwargs):
        if command[0].endswith("sqlite3") and len(command) > 2:
            raise KeyboardInterrupt  # coupure en pleine étape
        return super().__call__(command, copy, **kwargs)


class ResumeAndQuality(v4.Project):
    def test_an_interrupted_run_keeps_plan_and_evidence_but_not_its_authorisation(self):
        plan = self.plan()
        consent = self.grant(plan)
        with self.assertRaises(KeyboardInterrupt):
            self.run_plan(plan, Interrupted(), consent_id=consent)
        evidence = self.root / "tool-runs" / plan["plan_id"]
        kept = json.loads((evidence / "record.json").read_text())
        self.assertEqual(kept["status"], "in_progress")
        self.assertEqual([step["status"] for step in kept["steps"]], ["passed"])
        self.assertEqual(json.loads((evidence / "plan.json").read_text())["plan_id"],
                         plan["plan_id"])
        with self.assertRaises(ExecutionRefused) as refused:  # l'autorisation a servi
            self.run_plan(plan, consent_id=consent)
        self.assertIn("déjà utilisée", str(refused.exception))
        runner = v4.FakeRunner()
        resumed = self.run_plan(plan, runner)  # nouvelle confirmation
        self.assertEqual([step["status"] for step in resumed["steps"]], ["reused", "passed"])
        self.assertFalse(any(call[0] == "tesseract" and len(call) > 2 for call in runner.calls))
        # Le projet a changé pendant l'interruption : plan nouveau, ancienne autorisation morte.
        (self.repo / "autre.txt").write_text("x")
        git(self.repo, "add", ".")
        git(self.repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "moved")
        fresh = self.plan()
        self.assertNotEqual(fresh["plan_id"], plan["plan_id"])
        with self.assertRaises(ExecutionRefused):
            self.run_plan(fresh, consent_id=self.grant(plan))

    def test_success_criteria_and_completeness_are_never_confused(self):
        result = self.run_plan(self.plan())
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["quality"], {"executed": True, "criteria": "met",
                                             "complete": None})
        text = "\n".join(result_lines(result))
        self.assertIn("NON démontrées", text)
        self.assertNotIn("complet et exact", text.replace("complétude et exactitude", ""))
        self.assertIn("simulation", text)
        self.assertIn("ne prouve pas que l'extraction est complète",
                      "\n".join(plan_lines(self.plan())))


class ChannelCode(v4.Project):
    """Le vrai canal : sans le code remis à l'utilisateur, aucun « oui » ne l'engage."""

    def test_the_channel_code_alone_makes_a_verified_human_authorisation(self):
        directory = channel.channel_dir(self.root, self.repo)
        delivered = []
        server = channel.ChannelServer(directory, poll=0.02, notifier=lambda code, shown:
                                       delivered.append((code, shown)) or True)

        def run():
            session = PotatoSession(
                self.repo, self.root, new=True, models=v4.POOL, out=lambda line: None,
                read=lambda prompt: "", launcher=lambda **kw: None, control=lambda *_: None,
                narrator_factory=lambda pool: None, pool_resolver=lambda: (v4.POOL.split(","), "t"),
                model_notices=lambda root: [], auto_qualification=lambda root: [],
                auto_announcements=lambda root: [])
            session.tool_runner, session.tool_which = self.runner, self.which
            session.tool_sources = self.context
            try:
                server.serve(session)
            finally:
                session.store.close()

        with mock.patch("potato.load_project_verification", return_value={}):
            thread = threading.Thread(target=run, daemon=True)
            thread.start()
            self.addCleanup(thread.join, 10)
            self.addCleanup(channel.stop, directory)
            for _ in range(250):
                if channel.read_state(directory):
                    break
                time.sleep(0.02)

            def send(text, confirm=None):
                return channel.send(directory, text, confirm=confirm, wait=60, poll=0.02,
                                    require_alive=False)

            shown = send("/outils-executer " + PORTUGUESE)
            self.assertEqual(shown["state"]["pending_kind"], "confirm_sensitive_tool_action")
            self.assertTrue(shown["state"]["confirmation"]["available"], shown["state"])
            code, question = delivered[-1]
            self.assertIn("brew install --formula tesseract-lang", question)
            refused = send("oui")
            self.assertIn("Rien n'a été transmis", "\n".join(refused["lines"]))
            self.assertFalse((self.root / "tool-runs" / "consents.json").exists())
            for path in directory.rglob("*"):  # avant que l'utilisateur le donne à l'agent
                if path.is_file():
                    self.assertNotIn(code, path.read_text(encoding="utf-8", errors="replace"))
            send("oui", confirm=code)
        [entry] = json.loads((self.root / "tool-runs" / "consents.json").read_text())
        self.assertEqual(entry["source"], "humain_verifie")
        self.assertTrue(entry["authorizes"])
        self.assertFalse(entry["executed"])
        self.assertNotIn(code, (self.root / "tool-runs" / "consents.json").read_text())


if __name__ == "__main__":
    unittest.main()
