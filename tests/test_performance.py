"""Parcours performance : décisions, intégrité du protocole, livraison, reprise.

Vrais dépôts temporaires, vraies commandes confinées, rédacteurs scriptés. Le classement
se fait sur la durée prise par Potato ; les versions du jeu d'essai ont des durées très
écartées (dixièmes de seconde) : ces tests prouvent la logique de sélection, de
provenance des mesures et de livraison, pas une performance réelle.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import subprocess
import unittest
from unittest import mock

import autonomous as auto
import performance_protocol as protocol_module
import run_pause
from autonomous_driver import assessments, stop_reason
from models import RunState, TaskState
from performance_driver import confirmed
from performance_fixtures import (CACHING, FAST, FASTER, FORGER, REWRITES_BENCH, SLIGHT, SLOW,
                                  TAMPER, WRONG_FAST,
                                  Agents, PerformanceFixture, git,
                                  planned_durations)
from program import ProgramCoordinator


class DecisionTests(unittest.TestCase):
    PROTOCOL = {"repetitions": 3, "threshold_percent": 10,
                "metric": {"direction": "lower"}}

    def decide(self, reference, candidate, direction="lower"):
        protocol = {**self.PROTOCOL, "metric": {"direction": direction}}
        return protocol_module.decide(reference, candidate, protocol)["status"]

    def test_the_ranked_value_is_the_supervisor_duration_never_the_printed_one(self):
        protocol = {"metric": {"source": "output", "pattern": r"METRIC (\d+)",
                               "direction": "higher"}}
        # Le programme imprime 0 : la valeur qui classe reste la durée mesurée.
        self.assertEqual(protocol_module.reading(protocol, "METRIC 0", 0.42),
                         (0.42, 0.0, None))
        # Sortie illisible ou durée absente : mesure illisible, jamais une valeur.
        self.assertEqual(protocol_module.reading(protocol, "rien", 0.42),
                         (None, None, "unreadable_output"))
        self.assertEqual(protocol_module.reading(protocol, "METRIC 5", None)[2],
                         "unreadable_output")
        elapsed = {"metric": {"source": "elapsed", "direction": "lower"}}
        self.assertEqual(protocol_module.reading(elapsed, '{"elapsed": 0}', 0.3),
                         (0.3, None, None))
        # Un protocole « plus haut = mieux » ne retourne pas le sens de la durée.
        self.assertEqual(self.decide([1.0, 1.0, 1.0], [0.5, 0.5, 0.5], "higher"),
                         "improvement")
        decision = protocol_module.decide([1.0] * 3, [0.5] * 3, {**self.PROTOCOL})
        self.assertEqual((decision["timing"], decision["direction"], decision["unit"]),
                         (protocol_module.TIMING, "lower", "s"))

    def test_decisions_from_series_never_from_one_value(self):
        self.assertEqual(self.decide([100, 101, 99], [50, 51, 49]), "improvement")
        self.assertEqual(self.decide([100, 101, 99], [96, 97, 95]), "no_gain")  # sous le seuil
        self.assertEqual(self.decide([100, 140, 60], [80, 81, 79]), "inconclusive")  # recouvrement
        self.assertEqual(self.decide([100, 100, 100], [120, 121, 119]), "no_gain")  # pire
        self.assertEqual(self.decide([20, 21, 20], [10, 10, 10], "higher"), "improvement")
        self.assertEqual(self.decide([100, 100, 100], [50, 50]), "measurement_impossible")
        # Bruit au-delà du seuil sans gain net : on ne conclut pas « aucun gain ».
        self.assertEqual(self.decide([100, 130, 80], [95, 125, 75]), "inconclusive")


class SupervisorClockTests(unittest.TestCase):
    """L'horloge officielle est tenue par Potato, hors du processus mesuré."""

    def run_script(self, source, timeout=10):
        import sys
        import tempfile
        import time
        from pathlib import Path

        from verify import run_confined_measure

        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "probe.py").write_text(source)
            started = time.monotonic()
            result = run_confined_measure([sys.executable, "probe.py"], Path(folder),
                                          protected=[], timeout_seconds=timeout)
            return result, time.monotonic() - started

    def test_forged_clocks_and_printed_zero_leave_the_real_duration(self):
        result, wall = self.run_script(
            "import time\nsleep = time.sleep\n"
            "for name in ('time', 'monotonic', 'perf_counter', 'process_time'):\n"
            "    setattr(time, name, lambda: 0.0)\n"
            "sleep(0.3)\nprint('elapsed_seconds=0')\nprint('{\"elapsed_seconds\": 0}')\n")
        self.assertEqual((result["exit_code"], result["problem"]), (0, None))
        self.assertIn("elapsed_seconds=0", result["output"])
        self.assertGreaterEqual(result["elapsed_seconds"], 0.25)
        self.assertLessEqual(result["elapsed_seconds"], wall)

    def test_a_background_child_does_not_outlive_the_confined_command(self):
        import os
        import time

        result, _ = self.run_script(
            "import subprocess, sys\n"
            "child = subprocess.Popen(['sleep', '30'])\n"
            "print(child.pid)\n")
        self.assertEqual((result["exit_code"], result["problem"]), (0, None))
        pid = int(result["output"].split()[-1])
        for _ in range(50):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.1)
        else:
            os.kill(pid, 9)
            self.fail("l'enfant en arrière-plan a survécu à la commande confinée")

    def test_timeout_stops_the_process_and_gives_no_duration(self):
        result, wall = self.run_script("import time\ntime.sleep(30)\n", timeout=1)
        self.assertEqual(result["problem"], "timeout")
        self.assertIsNone(result["elapsed_seconds"])
        self.assertLess(wall, 10)


class ProtocolValidationTests(unittest.TestCase):
    FILES = ["bench.py", "data.txt", "test_slow.py", "slow.py"]
    RECIPES = [{"id": "tests", "command": ["python3", "-m", "unittest"]}]

    def proposal(self, command):
        return {"command": command, "frozen_paths": ["bench.py", "data.txt"],
                "metric": {"name": "steps", "source": "output", "pattern": r"METRIC (\d+)",
                           "direction": "lower"}}

    def test_a_model_proposed_command_runs_a_repository_file_never_inline_code(self):
        def reasons(command):
            return protocol_module.validate(self.proposal(command), files=self.FILES,
                                            recipes=self.RECIPES, proposed=True)[1]

        self.assertEqual(reasons(["python3", "bench.py"]), [])
        for command in (["python3", "-c", "import os; os.system('x')"],
                        ["python3", "-m", "http.server"], ["sh", "bench.py"],
                        ["python3", "-cimport os"], ["python3", "--eval=x", "bench.py"],
                        ["python3", "bench.py", "-c", "x"],
                        ["node", "bench.py"], ["python3", "absent.py"]):
            with self.subTest(command=command):
                self.assertTrue(reasons(command))

    def test_files_named_by_the_command_are_frozen_with_the_protocol(self):
        raw = {**self.proposal(["python3", "slow.py"]), "version": "potato-performance-1"}
        protocol, problems = protocol_module.validate(raw, files=self.FILES,
                                                      recipes=self.RECIPES, proposed=False)
        self.assertEqual(problems, [])
        self.assertIn("slow.py", protocol["frozen_paths"])


class HillclimbTests(PerformanceFixture, unittest.TestCase):
    def test_real_improvement_is_kept_confirmed_verified_and_delivered_exactly(self):
        self.enterContext(planned_durations())  # logique, pas chronométrage
        agents = Agents([FAST, FASTER])
        plan = self.climb(agents)
        self.assertEqual(plan.state, auto.PREPARED, plan.reasons)
        before = self.repo_state()
        store, run = self.run_plan(plan, agents)
        self.assertEqual(run.state, RunState.FINISHED)
        history = assessments(store, run.id)
        self.assertEqual([item["accepted"] for item in history], [True, True])
        self.assertGreater(history[0]["performance"]["decision"]["reference"]["median"], 0.3)
        self.assertEqual(history[1]["performance"]["reference"], "best-1")
        check = confirmed(store, run.id)
        self.assertEqual(check["status"], "improvement")
        self.assertEqual(check["decision"]["timing"], protocol_module.TIMING)
        base, final = check["series"]["base"], check["series"]["final"]
        # Durées officielles prises par Potato ; le compteur imprimé reste à part.
        self.assertTrue(all(value > 0.3 for value in base["samples"]))
        self.assertTrue(all(value < 0.2 for value in final["samples"]))
        self.assertEqual((base["self_reported"], final["self_reported"]),
                         ([100.0] * 3, [1.0] * 3))
        self.assertEqual({base["timing"], final["timing"]}, {protocol_module.TIMING})
        from performance_view import run_lines

        shown = run_lines(store, run, self.runtime)
        self.assertTrue(any(line.startswith("    déclaré par le programme (non vérifié")
                            for line in shown))
        self.assertFalse(any("\n" in line for line in shown))
        # L'artefact confirmé est celui que la vérification finale a jugé et qui est livré.
        final = next(task for task in store.list_tasks(run.id) if task.kind == "verify")
        judged = {item.details.get("artifact_id") for item in store.list_verifications(run.id)
                  if item.task_id == final.id and item.details.get("artifact_id")}
        self.assertEqual(judged, {check["artifact_id"]})
        self.assertEqual(self.repo_state(), before)  # rien d'appliqué sans confirmation
        coordinator = ProgramCoordinator(store, runtime_root=self.runtime)
        self.assertEqual(coordinator.status(run.id).outcome["result"], "approved")
        self.assertEqual(coordinator.deliver(run.id)["status"], "applied")
        self.assertEqual((self.repo / "slow.py").read_text(), FASTER["slow.py"])
        spent = auto.consumption(self.runtime, run.id)
        self.assertEqual((spent["probes"], spent["writers"]), (1, 2))
        self.assertLessEqual(spent["commands"], plan.command_cap)

    def test_faster_but_wrong_variant_is_rejected_and_nothing_is_delivered(self):
        agents = Agents([WRONG_FAST, WRONG_FAST])
        store, run = self.run_plan(self.climb(agents), agents)
        history = assessments(store, run.id)
        self.assertEqual([item["refusal"]["code"] for item in history],
                         ["official_failed", "official_failed"])
        self.assertEqual(history[0]["performance"]["status"], "incorrect")
        self.assertIsNone(confirmed(store, run.id))  # jamais mesurée ni confirmée
        self.assertNotEqual(run.state, RunState.FINISHED)
        measured = [item for item in store.list_verifications(run.id)
                    if item.details.get("phase") == "measure"]
        self.assertEqual(measured, [])

    def test_small_differences_and_cross_run_caches_are_not_gains(self):
        # Bruit et recouvrement : DecisionTests. Ici, rien ne survit d'une mesure à
        # l'autre : la variante à cache reste mesurée lente, chaque fois.
        agents = Agents([SLIGHT, CACHING])
        store, run = self.run_plan(self.climb(agents), agents)
        history = assessments(store, run.id)
        # Durées proches (5 %) ou pires : jamais « amélioration » ; « non concluant » si
        # la machine est bruitée.
        self.assertTrue(set(item["refusal"]["code"] for item in history)
                        <= {"no_gain", "inconclusive"}, history)
        self.assertGreater(history[1]["performance"]["decision"]["candidate"]["median"], 0.7)
        self.assertEqual(stop_reason(store, run.id)["reason"], "no_progress")
        self.assertIsNone(confirmed(store, run.id))
        tasks = {task.metadata.get("id") or task.step: task.state
                 for task in store.list_tasks(run.id)}
        self.assertIsNot(tasks["verify"], TaskState.COMPLETED)  # aucun gain : aucune livraison
        from autonomous_view import awaiting_application

        self.assertFalse(awaiting_application(self.runtime / "runtime.db", run.id))

    def test_a_forged_printed_duration_or_clock_never_replaces_the_official_one(self):
        # La variante imprime « METRIC 0 » après le script figé et remplace les horloges de
        # son processus ; elle travaille autant que la base. Ancien protocole : gain de
        # 100 %. Ici : sa vraie durée est gardée, la valeur forgée relevée comme déclarée.
        agents = Agents([FORGER, FORGER])
        store, run = self.run_plan(self.climb(agents), agents)
        history = assessments(store, run.id)
        self.assertEqual([item["accepted"] for item in history], [False, False])
        self.assertTrue(set(item["refusal"]["code"] for item in history)
                        <= {"no_gain", "inconclusive"}, history)
        judged = history[0]["performance"]
        self.assertEqual(judged["self_reported"]["candidate"], [0.0] * 3)
        self.assertEqual(judged["self_reported"]["base"], [100.0] * 3)
        self.assertEqual(judged["decision"]["timing"], protocol_module.TIMING)
        self.assertGreater(judged["decision"]["candidate"]["min"], 0.3)
        self.assertGreater(judged["decision"]["reference"]["min"], 0.3)
        self.assertIsNone(confirmed(store, run.id))
        from performance_view import run_lines

        text = "\n".join(run_lines(store, run, self.runtime))
        self.assertIn("durée officielle prise par Polvito", text)

    def test_reference_and_variants_are_timed_by_the_same_protocol(self):
        agents = Agents([FAST])
        store, run = self.run_plan(self.climb(agents, cycles=1), agents)
        measured = [item for item in store.list_verifications(run.id)
                    if item.details.get("phase") == "measure"]
        labels = {item.details["recipe_id"].split(":")[2] for item in measured}
        self.assertEqual(labels, {"base", "candidate", "final"})
        # Même commande figée, même confinement, durée prise par le vérificateur.
        self.assertEqual({json.dumps(item.details.get("command")) for item in measured},
                         {json.dumps([self.python, "bench.py"])})
        self.assertTrue(all(isinstance(item.details.get("elapsed_seconds"), float)
                            for item in measured))
        judged = assessments(store, run.id)[0]["performance"]
        self.assertEqual((judged["timing"], judged["decision"]["timing"]),
                         (protocol_module.TIMING, protocol_module.TIMING))
        self.assertEqual(confirmed(store, run.id)["decision"]["timing"],
                         protocol_module.TIMING)

    def test_touching_the_benchmark_or_its_data_is_rejected_before_measuring(self):
        agents = Agents([TAMPER, {"data.txt": "1\n"}])
        store, run = self.run_plan(self.climb(agents), agents)
        history = assessments(store, run.id)
        self.assertEqual([item["refusal"]["code"] for item in history],
                         ["out_of_scope", "out_of_scope"])
        self.assertEqual([item for item in store.list_verifications(run.id)
                          if item.details.get("phase") == "measure"], [])

    def test_a_variant_rewriting_the_benchmark_while_measured_is_rejected(self):
        agents = Agents([REWRITES_BENCH, REWRITES_BENCH])
        store, run = self.run_plan(self.climb(agents), agents)
        history = assessments(store, run.id)
        self.assertEqual(history[0]["refusal"]["code"], "protocol_tampered")
        self.assertIsNone(confirmed(store, run.id))

    def test_protocol_change_after_confirmation_launches_nothing(self):
        agents = Agents([FAST])
        plan = self.climb(agents)
        raw = json.loads(auto.plan_path(self.runtime, plan.plan_id).read_text())
        raw["performance"]["protocol"]["threshold_percent"] = 1  # seuil abaissé après le « oui »
        auto.plan_path(self.runtime, plan.plan_id).write_text(json.dumps(raw))
        with self.assertRaises(auto.AutonomousRefused) as refused:
            self.run_plan(plan, agents)
        self.assertEqual(refused.exception.code, "protocol_changed")
        self.assertEqual(agents.writers(), [])
        # Un protocole commité ensuite déplace HEAD : la base confirmée n'est plus là.
        other = self.climb(agents)
        self.write_protocol(threshold_percent=1)
        with self.assertRaises(auto.AutonomousRefused):
            self.run_plan(other, agents)
        self.assertEqual(agents.writers(), [])

    def test_error_timeout_or_unreadable_measure_stops_before_any_model_call(self):
        cases = {
            "erreur": {"command": [self.python, "-c", "raise SystemExit(1)"]},
            "illisible": {"command": [self.python, "-c", "print('rien')"]},
            "délai": {"command": [self.python, "-c", "import time; time.sleep(5)"],
                      "timeout_seconds": 1},
        }
        for name, changes in cases.items():
            with self.subTest(name=name):
                self.write_protocol(**changes)
                agents = Agents([FAST])
                plan = self.climb(agents)
                with self.assertRaises(auto.AutonomousRefused) as refused:
                    self.run_plan(plan, agents)
                self.assertEqual(refused.exception.code, "measurement_not_possible")
                self.assertEqual(agents.writers(), [])
                self.assertIn("mesure impossible",
                              auto.load_plan(self.runtime, plan.plan_id).reasons[0])

    def test_insufficient_budget_is_refused_before_any_call(self):
        agents = Agents([FAST])
        with self.assertRaises(auto.AutonomousRefused) as refused:
            self.climb(agents, budget=1)
        self.assertEqual(refused.exception.code, "insufficient_budget")
        self.assertEqual(self.probes, [])

    def test_pause_then_resume_neither_replays_nor_double_counts(self):
        holder = {}

        def pause_during_first_writer(count):
            if count == 1:
                from store import SQLiteStore

                with SQLiteStore(self.runtime / "runtime.db") as other:
                    ProgramCoordinator(other, runtime_root=self.runtime).request_pause(
                        holder["run_id"])

        agents = Agents([FAST, FASTER], on_write=pause_during_first_writer)
        plan = self.climb(agents)
        holder["run_id"] = plan.plan_id
        store, run = self.run_plan(plan, agents)
        self.assertEqual(run_pause.pause_state(store.list_events(run.id)), run_pause.IN_PAUSE)
        before = auto.consumption(self.runtime, run.id)
        measured_before = len([item for item in store.list_verifications(run.id)
                               if item.details.get("phase") == "measure"])
        store, run = self.resume(run.id, agents)
        self.assertEqual(run.state, RunState.FINISHED)
        self.assertEqual(len(agents.writers()), 2)
        attempts = self.attempts(store, run.id)
        self.assertEqual((attempts["write-1"], attempts["cycle-1"]), (1, 1))
        after = auto.consumption(self.runtime, run.id)
        self.assertEqual(after["writers"], before["writers"] + 1)
        ids = [item.details.get("recipe_id") for item in store.list_verifications(run.id)
               if item.details.get("phase") == "measure"]
        self.assertEqual(len(ids), len(set(ids)))  # aucune mesure rejouée
        self.assertGreaterEqual(len(ids), measured_before)
        # Chaque commande facturée = une vérification enregistrée (+ la mesure et le
        # contrôle de la base au lancement) : rien n'est compté deux fois.
        commands = [item for item in store.list_verifications(run.id)
                    if item.kind.value == "command"]
        self.assertEqual(after["commands"], len(commands) + 2)
        self.assertEqual(confirmed(store, run.id)["status"], "improvement")


class BenchmarkTests(PerformanceFixture, unittest.TestCase):
    def test_benchmark_measures_compares_and_writes_nothing(self):
        import performance_command as perf

        start = git(self.repo, "rev-parse", "--abbrev-ref", "HEAD")
        for branch, content in (("fast", FAST), ("wrong", WRONG_FAST)):
            git(self.repo, "checkout", "-q", "-b", branch)
            (self.repo / "slow.py").write_text(content["slow.py"])
            git(self.repo, "commit", "-qam", branch)
            git(self.repo, "checkout", "-q", start)
        before = self.repo_state()
        report = perf.benchmark(workspace=self.repo, runtime_root=self.runtime,
                                compare=["fast", "wrong"],
                                report_id="00000000-0000-4000-8000-000000000001")
        self.assertEqual(report["outcomes"]["variant-1"]["status"], "improvement")
        self.assertEqual(report["outcomes"]["variant-2"]["status"], "incorrect")
        self.assertEqual(report["series"]["reference"]["self_reported"], [100.0] * 3)
        self.assertTrue(all(value > 0.3 for value in report["series"]["reference"]["samples"]))
        self.assertEqual(self.repo_state(), before)

    def test_variant_with_other_benchmark_files_is_not_comparable(self):
        import performance_command as perf

        start = git(self.repo, "rev-parse", "--abbrev-ref", "HEAD")
        git(self.repo, "checkout", "-q", "-b", "other")
        (self.repo / "data.txt").write_text("1\n")
        git(self.repo, "commit", "-qam", "data")
        git(self.repo, "checkout", "-q", start)
        report = perf.benchmark(workspace=self.repo, runtime_root=self.runtime,
                                compare=["other"],
                                report_id="00000000-0000-4000-8000-000000000002")
        self.assertEqual(report["outcomes"]["variant-1"]["status"], "protocol_tampered")


if __name__ == "__main__":
    unittest.main()
