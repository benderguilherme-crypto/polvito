"""/benchmark, /perf-issue, /hillclimb dans `potato session`, par la vraie CLI `potato perf`.

Vraie session, vrai dépôt, vraies commandes de mesure confinées ; seuls les modèles
sont scriptés (contrôles de connexion, analyste, rédacteurs). Le classement porte sur la
durée prise par Potato ; le compteur imprimé est une valeur déclarée. La logique est
vérifiée, pas une performance réelle.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import unittest
from unittest import mock

import potato
from admission import AdmittedRunner
from performance_cli import run_perf_command
from performance_fixtures import (FAST, FASTER, Agents, PerformanceFixture, git,
                                  planned_durations)
from program import ProgramCoordinator
from session import PotatoSession
from store import SQLiteStore

ANALYSIS = {"diagnosis": [{"finding": "total() avance d'une unité à la fois",
                           "location": "slow.py:7", "basis": "read_in_code"}],
            "hypotheses": ["la boucle interne domine"], "proposed_protocol": None,
            "proposed_objective": "Remplacer la boucle interne de total()",
            "suggested_cycles": 1}


class Analyst(Agents):
    """Rédacteurs du mode autonome + analyste /perf-issue scripté."""

    def __init__(self, actions, analysis):
        super().__init__(actions)
        self.analysis = analysis

    def start(self, invocation, context):
        if "Potato perf-issue analyst" in invocation.prompt:
            from types import SimpleNamespace

            from autonomous_fixtures import Handle
            import os

            self.calls.append({"phase": "analyst", "prompt": invocation.prompt})
            handle = Handle({"status": "completed", "output": json.dumps(self.analysis)})
            handle.process = SimpleNamespace(pid=os.getpid())
            return handle
        return super().start(invocation, context)


class SessionPerformanceTests(PerformanceFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.output, self.calls = [], []
        self.agents = Analyst([FAST, FASTER], dict(ANALYSIS))
        for patcher in (
                mock.patch.object(potato, "_admitted_runner",
                                  lambda root, **_: AdmittedRunner(root, backend=self.agents)),
                mock.patch("model_probe.probe_profile", self.ok_probe)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def launcher(self, arguments, on_interrupt=None):
        self.calls.append(list(arguments))
        with mock.patch("builtins.print"):
            try:
                run_perf_command([*arguments, "--runtime-root", str(self.runtime)])
            except SystemExit as stop:
                if stop.code not in (0, None):
                    raise
        return 0

    def autonomous(self, arguments, on_interrupt=None):
        self.calls.append(list(arguments))
        with SQLiteStore(self.runtime / "runtime.db") as store:
            ProgramCoordinator(store, runtime_root=self.runtime).deliver(arguments[1])
        return 0

    def session(self):
        session = PotatoSession(
            self.repo, self.runtime, models="reader-r,writer-a", out=self.output.append,
            read=lambda _prompt: "/exit", launcher=lambda **_: self.fail("generic launch"),
            control=lambda command_, run_id: self.output.append(f"control {command_}"),
            narrator_factory=lambda pool: None, pool_resolver=lambda: self.fail("pool"),
            model_notices=lambda _root: [], auto_qualification=lambda _root: [],
            auto_announcements=lambda _root: [], pool_describer=lambda pool: list(pool))
        session.performance_launcher = self.launcher
        session.autonomous_launcher = self.autonomous
        self.addCleanup(session.store.close)
        return session

    def say(self, session, message):
        start = len(self.output)
        session.handle(message)
        return "\n".join(self.output[start:])

    def models_called(self):
        return [call for call in self.agents.calls if call["phase"] in {"writer", "analyst"}]

    def test_benchmark_shows_the_protocol_then_measures_without_any_model(self):
        session = self.session()
        before = self.repo_state()
        shown = self.say(session, "/benchmark")
        for expected in ("MESURE SEULEMENT", "commande de mesure",
                         "chronométrage officiel (classement) : temps mural pris par Potato",
                         "caches du système (fichiers, disque, processeur) non vidés",
                         "valeur déclarée par le programme : steps",
                         "seuil d'annonce : gain d'au moins 10 %", "Je lance ces mesures"):
            self.assertIn(expected, shown)
        self.assertEqual(self.calls, [])  # rien n'est exécuté avant le « oui »
        measured = self.say(session, "oui")
        self.assertIn("reference", measured)
        self.assertIn("déclaré par le programme (non vérifié, non utilisé pour classer) : "
                      "[100, 100, 100]", measured)
        self.assertRegex(measured, r"reference \([0-9a-f]+\) : \[[0-9.]+, [0-9.]+, [0-9.]+\] s")
        self.assertIn("Limites : mesures prises sur cette machine", measured)
        self.assertEqual(self.models_called(), [])
        self.assertEqual(self.repo_state(), before)

    def test_perf_issue_reads_then_measures_only_after_a_second_yes(self):
        session = self.session()
        asked = self.say(session, "/perf-issue --budget 3 total() est lent sur de gros nombres")
        self.assertIn("lecture seule", asked)
        diagnosed = self.say(session, "oui")
        self.assertIn("DIAGNOSTIC (/perf-issue)", diagnosed)
        self.assertIn("[read_in_code] total() avance", diagnosed)
        self.assertIn("Je mesure la base avec cette commande", diagnosed)
        self.assertEqual([call["phase"] for call in self.models_called()], ["analyst"])
        reports = list((self.runtime / "performance").glob("*.json"))
        self.assertEqual(len(reports), 1)  # aucune mesure avant le second « oui »
        measured = self.say(session, "oui")
        self.assertRegex(measured, r"mesure de la base : \[[0-9.]+, [0-9.]+, [0-9.]+\] s")
        self.assertIn("déclaré par le programme (non vérifié, non utilisé pour classer) : "
                      "[100, 100, 100] étapes", measured)
        self.assertIn("/hillclimb --budget N Remplacer", measured)  # protocole déclaré

    def test_a_model_proposed_command_never_runs_before_yes(self):
        git(self.repo, "rm", "-q", ".potato/performance.json")
        git(self.repo, "commit", "-qm", "sans protocole")
        self.base = git(self.repo, "rev-parse", "HEAD")
        proposal = {"command": [self.python, "bench.py"],
                    "metric": {"name": "steps", "source": "output",
                               "pattern": r"METRIC (\d+)", "direction": "lower"},
                    "frozen_paths": ["bench.py", "data.txt", "test_slow.py"],
                    "repetitions": 3, "warmup": 0, "timeout_seconds": 30,
                    "threshold_percent": 10}
        self.agents.analysis = {**ANALYSIS, "proposed_protocol": proposal}
        session = self.session()
        self.say(session, "/perf-issue --budget 3 total() est lent")
        diagnosed = self.say(session, "oui")
        self.assertIn("(non exécuté)", diagnosed)
        self.assertIn("Je mesure la base avec cette commande", diagnosed)
        self.say(session, "non")
        reports = [json.loads(path.read_text())
                   for path in (self.runtime / "performance").glob("*.json")]
        self.assertEqual([item["kind"] for item in reports], ["perf-issue"])
        self.assertIsNone(reports[0]["measured"])

    def test_hillclimb_contract_one_yes_for_the_cycles_then_separate_apply(self):
        self.enterContext(planned_durations())  # logique, pas chronométrage
        session = self.session()
        asked = self.say(session, "/hillclimb --budget 6 --cycles 2 Rends total() plus rapide")
        self.assertIn("rien n'est exécuté", asked)
        shown = self.say(session, "oui")
        for expected in ("AMÉLIORATION MESURÉE (/hillclimb)", "commande de mesure",
                         "hors périmètre", "bench.py", "Ce « oui » vaut pour tous les cycles"):
            self.assertIn(expected, shown)
        before = self.repo_state()
        finished = self.say(session, "oui")
        self.assertEqual(len(self.agents.writers()), 2)
        self.assertIn("Je l'applique au dépôt", finished)
        self.assertEqual(self.repo_state(), before)
        applied = self.say(session, "oui")
        self.assertEqual((self.repo / "slow.py").read_text(), FASTER["slow.py"])
        self.assertIn("Je commite cette livraison ? (oui/non)", applied)
        status = self.say(session, "/runs")
        self.assertIn("hillclimb : 2/2 cycle(s)", status)

    def test_hillclimb_to_commit_through_public_commands_then_reopen(self):
        self.enterContext(planned_durations())  # logique, pas chronométrage
        # Application par la vraie commande `potato apply` (processus enfant), /commit
        # tapé à part avec son propre « oui », puis fermeture et réouverture : la
        # livraison et son commit sont retrouvés sans modèle ni doublon.
        session = self.session()
        session.autonomous_launcher = None
        self.say(session, "/hillclimb --budget 6 --cycles 2 Rends total() plus rapide")
        self.say(session, "oui")
        finished = self.say(session, "oui")
        self.assertIn("Gain confirmé au protocole et vérifié", finished)
        offered = self.say(session, "oui")
        self.assertEqual((self.repo / "slow.py").read_text(), FASTER["slow.py"])
        self.assertIn("Je commite cette livraison ? (oui/non)", offered)
        self.say(session, "non")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)
        shown = self.say(session, "/commit")
        self.assertRegex(shown, r"modifié\s+slow\.py")
        self.assertIn("Je commite cette livraison ? (oui/non)", shown)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)
        committed = self.say(session, "oui")
        self.assertIn("créé sur", committed)
        commit = git(self.repo, "rev-parse", "HEAD")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD~1"), self.base)
        self.assertEqual(git(self.repo, "show", "--name-only", "--format=", commit), "slow.py")
        self.assertEqual(git(self.repo, "show", f"{commit}:slow.py") + "\n",
                         FASTER["slow.py"])
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        run_id = next(path.stem for path in (self.runtime / "autonomous").glob("*.json"))
        self.assertIn(run_id, git(self.repo, "log", "-1", "--format=%B"))
        models = len(self.models_called())
        self.say(session, "/exit")
        session.store.close()

        again = self.session()
        runs = self.say(again, "/runs")
        self.assertIn("hillclimb : 2/2 cycle(s)", runs)
        repeated = self.say(again, "/commit")
        self.assertIn(f"déjà intégrée dans le commit {commit[:12]}", repeated)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), commit)
        self.assertEqual(int(git(self.repo, "rev-list", "--count", "HEAD")),
                         int(git(self.repo, "rev-list", "--count", self.base)) + 1)
        self.assertEqual(len(self.models_called()), models)

    def test_usage_redirects_and_help_say_what_writes(self):
        session = self.session()
        self.assertIn("Usage : /hillclimb", self.say(session, "/hillclimb plus rapide"))
        self.assertIn("Usage : /perf-issue", self.say(session, "/perf-issue lent"))
        help_text = self.say(session, "/help")
        for expected in ("MESURE SEULEMENT", "LECTURE SEULE", "PEUT ÉCRIRE (clones isolés)"):
            self.assertIn(expected, help_text)
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
