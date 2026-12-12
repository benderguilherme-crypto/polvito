"""Mode autonome borné : vrais dépôts temporaires, vrai runtime, agents scriptés.

Les assertions portent sur les fichiers, les tâches, les tentatives, les
événements et le ledger du governor ; jamais sur un simple message.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import subprocess
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import autonomous as auto
import autonomous_driver
import run_pause
from autonomous_driver import accepted_state, assessments, stop_reason
from autonomous_fixtures import (BROKEN, CRITERIA, DURATION, NOISE, PY, REPORT, Agents,
                                 AutonomousFixture, git)
from models import RunState, TaskState
from program import ProgramCoordinator


class AutonomousCycleTests(AutonomousFixture, unittest.TestCase):
    def test_two_useful_cycles_each_start_from_the_accepted_result(self):
        agents = Agents([DURATION, REPORT])
        plan = self.prepare(agents)
        self.assertEqual(plan.state, auto.PREPARED, plan.reasons)
        before = self.repo_state()
        store, run = self.launch(plan, agents)
        self.assertEqual(run.state, RunState.FINISHED)
        history = assessments(store, run.id)
        self.assertEqual([(item["cycle"], item["accepted"], item["target"]) for item in history],
                         [(1, True, "parse"), (2, True, "total")])
        writers = agents.writers()
        self.assertNotIn("duration.py", writers[0]["seen"])
        # Le cycle 2 part du résultat accepté du cycle 1, sans l'avoir réécrit.
        self.assertEqual(writers[1]["seen"]["duration.py"], DURATION["duration.py"])
        self.assertEqual(stop_reason(store, run.id)["reason"], "finished")
        self.assertEqual(self.attempts(store, run.id)["write-1"], 1)
        tasks = {item.metadata.get("id") or item.step: item.state for item in
                 store.list_tasks(run.id)}
        self.assertEqual(sum(state is TaskState.SKIPPED for state in tasks.values()), 2)
        spent = auto.consumption(self.runtime, run.id)
        self.assertEqual((spent["probes"], spent["preparation"], spent["writers"]), (2, 1, 2))
        # 2 critères sur la base + 2 cycles de 4 recettes + vérification finale
        self.assertEqual(spent["commands"], 2 + 3 * 4)
        # Rien n'est appliqué sans la confirmation séparée.
        self.assertEqual(self.repo_state(), before)
        coordinator = ProgramCoordinator(store, runtime_root=self.runtime)
        self.assertEqual(coordinator.status(run.id).outcome["result"], "approved")
        self.assertEqual(coordinator.deliver(run.id)["status"], "applied")
        self.assertEqual((self.repo / "report.py").read_text(), REPORT["report.py"])
        check = subprocess.run([PY, "-c", "from report import total; "
                                "assert total(['1h', '30']) == 90"], cwd=self.repo)
        self.assertEqual(check.returncode, 0)
        self.assertIn("?? duration.py", git(self.repo, "status", "--porcelain"))

    def test_refused_result_never_replaces_the_accepted_state(self):
        agents = Agents([DURATION, BROKEN, REPORT])
        store, run = self.launch(self.prepare(agents), agents)
        history = assessments(store, run.id)
        self.assertEqual([(item["accepted"], (item["refusal"] or {}).get("code"))
                          for item in history],
                         [(True, None), (False, "regression"), (True, None)])
        writers = agents.writers()
        # Cycle 3 : repart du cycle 1 accepté, jamais du candidat cassé du cycle 2.
        self.assertEqual(writers[2]["seen"]["duration.py"], DURATION["duration.py"])
        self.assertEqual(history[1]["accepted_artifact_id"], history[0]["artifact_id"])
        self.assertEqual(run.state, RunState.FINISHED)

    def test_green_tests_alone_do_not_finish_an_incomplete_objective(self):
        agents = Agents([DURATION, NOISE, NOISE])
        store, run = self.launch(self.prepare(agents), agents)
        history = assessments(store, run.id)
        self.assertEqual([item["official"] for item in history], ["passed"] * 3)
        self.assertEqual([item["accepted"] for item in history], [True, False, False])
        self.assertEqual(stop_reason(store, run.id)["reason"], "repeated_failure")
        self.assertEqual(run.state, RunState.BLOCKED)
        self.assertEqual(accepted_state(history)["criteria_passed"], ["parse"])
        coordinator = ProgramCoordinator(store, runtime_root=self.runtime)
        self.assertNotEqual(coordinator.status(run.id).outcome["result"], "approved")
        self.assertNotEqual(coordinator.deliver(run.id)["status"], "applied")
        self.assertFalse((self.repo / "duration.py").exists())
        import io
        from contextlib import redirect_stdout

        import potato

        with redirect_stdout(output := io.StringIO()):
            potato.run_runtime_command("report", [run.id, "--runtime-root", str(self.runtime)])
        text = output.getvalue()
        # Le bilan d'abord, puis la vraie issue du mode autonome, avant le détail brut.
        self.assertTrue(text.startswith("BILAN — mode autonome"))
        self.assertIn("NON approuvé", text.split("\n\n", 1)[0])
        self.assertLess(text.index("MODE AUTONOME"), text.index("DÉTAIL TECHNIQUE BRUT"))
        self.assertIn("Arrêt : le même échec s'est répété", text)
        self.assertIn("Restant : total", text)

    def test_two_cycles_without_progress_stop_and_absorb_a_writer_failure(self):
        agents = Agents(["provider_fail", NOISE])
        store, run = self.launch(self.prepare(agents), agents)
        history = assessments(store, run.id)
        self.assertEqual([item["refusal"]["code"] for item in history],
                         ["writer_failed", "no_new_criterion"])
        self.assertEqual(stop_reason(store, run.id)["reason"], "no_progress")
        self.assertEqual(len(agents.writers()), 2)  # la panne n'a pas arrêté la boucle
        self.assertEqual(run.state, RunState.BLOCKED)

    def test_global_model_cap_covers_checks_preparation_and_writers(self):
        agents = Agents([DURATION, REPORT])
        plan = self.prepare(agents, budget=4)  # 2 contrôles + 1 préparation + 1 rédacteur
        store, run = self.launch(plan, agents)
        self.assertEqual(stop_reason(store, run.id)["reason"], "budget_exhausted")
        self.assertEqual(len(agents.writers()), 1)
        spent = auto.consumption(self.runtime, run.id)
        self.assertEqual(spent["models"], 4)
        self.assertLessEqual(spent["commands"], plan.command_cap)
        self.assertEqual(run.state, RunState.BLOCKED)
        with self.assertRaises(auto.AutonomousRefused):
            self.prepare(Agents([]), budget=3)  # même pas un rédacteur : rien ne part

    def test_cycle_and_duration_caps_stop_with_their_real_reason(self):
        agents = Agents([DURATION, REPORT])
        store, run = self.launch(self.prepare(agents, cycles=1), agents)
        self.assertEqual(stop_reason(store, run.id)["reason"], "max_cycles")
        agents = Agents([DURATION, REPORT])
        plan = self.prepare(agents, minutes=3)
        store, run = self.launch(plan, agents,
                                 now=datetime.now(timezone.utc) - timedelta(seconds=70))
        self.assertEqual(stop_reason(store, run.id)["reason"], "duration_exhausted")
        self.assertEqual(len(agents.writers()), 1)

    def test_pause_then_resume_replays_nothing_and_counts_the_resume_check(self):
        holder = {}

        def pause_during_first_writer(count):
            if count == 1:
                from store import SQLiteStore

                with SQLiteStore(self.runtime / "runtime.db") as other:
                    ProgramCoordinator(other, runtime_root=self.runtime).request_pause(
                        holder["run_id"])

        agents = Agents([DURATION, REPORT], on_write=pause_during_first_writer)
        plan = self.prepare(agents)
        holder["run_id"] = plan.plan_id
        store, run = self.launch(plan, agents)
        self.assertEqual(run.state, RunState.BLOCKED)
        self.assertEqual(run_pause.pause_state(store.list_events(run.id)), run_pause.IN_PAUSE)
        self.assertEqual(len(agents.writers()), 1)
        before = auto.consumption(self.runtime, run.id)
        store, run = self.resume(run.id, agents)
        self.assertEqual(run.state, RunState.FINISHED)
        self.assertEqual(len(agents.writers()), 2)
        attempts = self.attempts(store, run.id)
        self.assertEqual((attempts["write-1"], attempts["cycle-1"], attempts["write-2"]), (1, 1, 1))
        after = auto.consumption(self.runtime, run.id)
        self.assertEqual(after["probes"], before["probes"] + 1)
        self.assertEqual(after["writers"], before["writers"] + 1)

    def test_crash_after_checks_rejudges_from_recorded_evidence(self):
        agents = Agents([DURATION, REPORT])
        plan = self.prepare(agents)
        real = autonomous_driver._budget_left
        calls = []

        def crash_once(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise KeyboardInterrupt("simulated crash")
            return real(*args, **kwargs)

        with mock.patch.object(autonomous_driver, "_budget_left", crash_once), \
                self.assertRaises(KeyboardInterrupt):
            self.launch(plan, agents)
        commands = auto.consumption(self.runtime, plan.plan_id)["commands"]
        self.assertEqual(commands, 2 + 4)
        with mock.patch.object(autonomous_driver, "_budget_left", crash_once):
            store, run = self.resume(plan.plan_id, agents)
        self.assertEqual(run.state, RunState.FINISHED)
        history = assessments(store, run.id)
        self.assertEqual([item["cycle"] for item in history], [1, 2])
        self.assertEqual(len(agents.writers()), 2)  # le cycle 1 n'est pas réécrit
        # Cycle 1 rejugé sur ses preuves : 4 commandes seulement, puis cycle 2 et final.
        self.assertEqual(auto.consumption(self.runtime, run.id)["commands"], 2 + 12)

    def test_crash_in_the_middle_of_checks_runs_only_the_missing_ones(self):
        import verify

        agents = Agents([DURATION, REPORT])
        plan = self.prepare(agents)
        real = verify.OfficialVerifier._execute_command
        calls = []

        def crash_on_third(self_, *args, **kwargs):
            calls.append(1)
            if len(calls) == 3:
                raise KeyboardInterrupt("simulated crash during the third check")
            return real(self_, *args, **kwargs)

        with mock.patch.object(verify.OfficialVerifier, "_execute_command", crash_on_third), \
                self.assertRaises(KeyboardInterrupt):
            self.launch(plan, agents)
        before = auto.consumption(self.runtime, plan.plan_id)["commands"]
        # 2 critères sur la base + 2 recettes jugées ; la commande interrompue est
        # facturée par prudence (issue incertaine), jamais oubliée.
        self.assertIn(before, {4, 5})
        store, run = self.resume(plan.plan_id, agents)
        self.assertEqual(run.state, RunState.FINISHED)
        cycle_one = [item for item in store.list_verifications(run.id)
                     if item.details.get("recipe_id", "").startswith("cycle:")
                     and item.task_id == store.get_task_by_step(run.id, "cycle-1").id]
        self.assertEqual(len(cycle_one), 4)  # jugées une seule fois chacune
        # Reprise : 2 manquantes du cycle 1, puis 4 au cycle 2 et 4 en vérification finale.
        self.assertEqual(auto.consumption(self.runtime, run.id)["commands"], before + 10)

    def test_resume_without_room_for_a_writer_still_closes_a_met_objective(self):
        single = {"criteria": [CRITERIA["criteria"][0]]}
        holder = {}

        def pause(count):
            from store import SQLiteStore

            with SQLiteStore(self.runtime / "runtime.db") as other:
                ProgramCoordinator(other, runtime_root=self.runtime).request_pause(
                    holder["run_id"])

        agents = Agents([DURATION], on_write=pause)
        plan = self.prepare(agents, budget=4, proposal=single)  # 2 + 1 + 1 rédacteur
        holder["run_id"] = plan.plan_id
        store, run = self.launch(plan, agents)
        self.assertEqual(run_pause.pause_state(store.list_events(run.id)), run_pause.IN_PAUSE)
        probes = len(self.probes)
        store, run = self.resume(run.id, agents)
        self.assertEqual(run.state, RunState.FINISHED)  # vérifié, jamais bloqué à vie
        self.assertEqual(len(self.probes), probes)  # aucun rédacteur à relancer : aucun appel
        self.assertEqual(auto.consumption(self.runtime, run.id)["models"], 4)

    def test_human_decision_stays_blocking_after_resume(self):
        agents = Agents([DURATION, REPORT])
        plan = self.prepare(agents)
        with mock.patch.object(autonomous_driver, "_checks",
                               return_value=("blocked", {}, [])):
            store, run = self.launch(plan, agents)
        self.assertEqual(stop_reason(store, run.id)["reason"], "human_decision_required")
        self.assertEqual(run.state, RunState.BLOCKED)
        spent = auto.consumption(self.runtime, run.id)
        store, run = self.resume(run.id, agents)
        self.assertEqual(run.state, RunState.BLOCKED)
        self.assertEqual(len(agents.writers()), 1)
        self.assertEqual(auto.consumption(self.runtime, run.id), spent)  # ni contrôle ni appel


class AutonomousContractTests(AutonomousFixture, unittest.TestCase):
    def runs_created(self, run_id):
        from store import SQLiteStore

        with SQLiteStore(self.runtime / "runtime.db") as store:
            return store.connection.execute("SELECT 1 FROM runs WHERE id = ?",
                                            (run_id,)).fetchone() is not None

    def test_unverifiable_criteria_launch_nothing(self):
        cases = {
            "shell": {"criteria": [{"id": "x", "description": "d",
                                    "command": ["bash", "-c", "true"]}]},
            "suite_only": {"criteria": [{"id": "x", "description": "tests verts",
                                         "command": [PY, "-m", "unittest", "discover", "-s",
                                                     ".", "-p", "test_*.py"]}]},
            "suite_superset": {"criteria": [{"id": "x", "description": "tests verts",
                                             "command": [PY, "-m", "unittest", "discover",
                                                         "-s", ".", "-p", "test_*.py",
                                                         "-q"]}]},
            "already_met_on_base": {"criteria": [{"id": "x", "description": "rien",
                                                  "command": [PY, "-c", "pass"]}]},
            "not_evaluable": {"evaluable": False, "reason": "objectif flou"},
        }
        for name, proposal in cases.items():
            with self.subTest(name=name):
                agents = Agents([DURATION])
                plan = self.prepare(agents, proposal=proposal)
                # Aucune commande proposée n'est exécutée avant le « oui » de lancement.
                self.assertEqual(auto.consumption(self.runtime, plan.plan_id)["commands"], 0)
                self.assertEqual(plan.state, auto.PREPARED if name == "already_met_on_base"
                                 else auto.NOT_EVALUABLE)
                with self.assertRaises(auto.AutonomousRefused):
                    self.launch(plan, agents)
                self.assertEqual(agents.writers(), [])
                if name == "already_met_on_base":
                    self.assertEqual(auto.load_plan(self.runtime, plan.plan_id).state,
                                     auto.NOT_EVALUABLE)
                    self.assertFalse((self.runtime / "runtime.db").exists()
                                     and self.runs_created(plan.plan_id))

    def test_contract_must_fit_the_configured_governor_envelope(self):
        self.budget_file(10)  # politique du runtime, jamais élargie par le mode
        plan = self.prepare(Agents([]), budget=12, cycles=3)
        self.assertEqual(plan.state, auto.REFUSED)
        self.assertIn("limite configurée du governor (10)", plan.reasons[0])

    def test_unqualified_profiles_never_write(self):
        self.models = "reader-r,reader-s"
        with self.assertRaises(auto.AutonomousRefused) as refused:
            self.prepare(Agents([DURATION]))
        self.assertEqual(refused.exception.code, "no_qualified_writer")
        self.assertEqual(auto.consumption(self.runtime, "x" * 36)["models"], 0)

    def test_plan_shows_criteria_scope_profiles_and_limits(self):
        from autonomous_view import plan_lines

        plan = self.prepare(Agents([]))
        text = "\n".join(plan_lines(plan, self.runtime))
        for expected in ("parse('1h30') renvoie 90", "vérifié par :", "Périmètre d'écriture",
                         "rédacteur writer-a", "24 invocations de modèles", "3 cycle(s)",
                         "20 min", "Il n'autorise ni"):
            self.assertIn(expected, text)
        self.assertEqual(CRITERIA["criteria"][0]["id"], plan.criteria[0]["id"])



class PlanIdentifierTests(AutonomousFixture, unittest.TestCase):
    def test_the_displayed_prefix_resolves_only_when_unique(self):
        plan = self.prepare(Agents([]))
        self.assertEqual(auto.resolve_plan_id(self.runtime, plan.plan_id[:8]), plan.plan_id)
        self.assertEqual(auto.resolve_plan_id(self.runtime, plan.plan_id), plan.plan_id)
        with self.assertRaises(auto.AutonomousRefused):
            auto.resolve_plan_id(self.runtime, "ffffffff")


class AutonomousStrategyChangeTests(AutonomousFixture, unittest.TestCase):
    """Après un cycle refusé, un autre modèle du pool reprend : vrai changement de
    stratégie avant l'arrêt pour stagnation (le même rédacteur rejouait le même mandat)."""

    models = "reader-r,writer-a,writer-b"

    def setUp(self):
        from parallel_write_fixtures import profile

        self.profiles = {"reader-r": profile("reader-r", writer=False),
                         "reader-s": profile("reader-s", writer=False),
                         "writer-a": profile("writer-a"), "writer-b": profile("writer-b")}
        super().setUp()

    def test_a_refused_cycle_hands_the_next_one_to_the_relief_writer(self):
        from autonomous_view import plan_lines

        agents = Agents(["provider_fail", DURATION, REPORT])
        plan = self.prepare(agents)
        self.assertEqual(plan.state, auto.PREPARED, plan.reasons)
        primary, relief = plan.writer["profile"], plan.relief_writer["profile"]
        self.assertNotEqual(primary, relief)
        self.assertIn(relief, self.probes)  # contrôlé avant le « oui », comme le titulaire
        self.assertIn(f"Relève : après un cycle refusé, {relief}",
                      "\n".join(plan_lines(plan, self.runtime)))
        store, run = self.launch(plan, agents)
        self.assertEqual([call["profile"] for call in agents.writers()],
                         [primary, relief, primary])
        self.assertEqual([(item["accepted"], (item["refusal"] or {}).get("code"))
                          for item in assessments(store, run.id)],
                         [(False, "writer_failed"), (True, None), (True, None)])
        self.assertEqual(stop_reason(store, run.id)["reason"], "finished")
        self.assertEqual(run.state, RunState.FINISHED)

    def test_two_refusals_in_a_row_still_stop_for_stagnation(self):
        agents = Agents(["provider_fail", NOISE])
        store, run = self.launch(self.prepare(agents), agents)
        self.assertEqual(len({call["profile"] for call in agents.writers()}), 2)
        self.assertEqual(stop_reason(store, run.id)["reason"], "no_progress")


if __name__ == "__main__":
    unittest.main()
