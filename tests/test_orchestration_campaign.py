"""Campagne d'objectifs : échéance, plafond persistant, arrière-plan, raison d'arrêt.

Vrais dépôts, vrai runtime, vrais runs enfants (modèles scriptés) ; l'horloge des
échéances est injectée : aucune attente réelle. Les assertions portent sur les runs
lancés, les fichiers livrés, les événements et le ledger du governor.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import threading
import unittest
from unittest import mock

import orchestration as orch
import orchestration_campaign as campaign
import orchestration_command as command
import orchestration_driver
from orchestration_fixtures import Child, OrchestrationFixture
from orchestration_view import status_lines


class Clock:
    def __init__(self, now=1_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


class CampaignFixture(OrchestrationFixture):
    def setUp(self):
        super().setUp()
        self.clock = Clock()
        patcher = mock.patch.object(campaign, "CLOCK", self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)

    def prepare(self, objectives, *, budget=60, parallel=2, guidance="", duration=None):
        import uuid

        return command.prepare(objectives=objectives, workspace=self.repo,
                               runtime_root=self.runtime, models=self.models, cap=budget,
                               parallel=parallel, guidance=guidance,
                               plan_id=str(uuid.uuid4()), max_duration=duration)

    def starts(self, store, plan_id):
        return [item["objective"] for item in self.events(store, plan_id, orch.LAUNCHED_EVENT)
                if item["action"] == "start"]

    def text(self, plan_id):
        return "\n".join(status_lines(self.runtime, plan_id))


class DeadlineTests(CampaignFixture, unittest.TestCase):
    def test_duration_is_parsed_bounded_and_shown_in_the_contract(self):
        from orchestration_view import plan_lines

        self.assertEqual(campaign.parse_duration("2h30m"), 9000)
        self.assertEqual(campaign.parse_duration("90m"), 5400)
        with self.assertRaises(orch.OrchestrationRefused):
            campaign.parse_duration("demain")
        refused = self.prepare(["/feature UNIT-ALPHA alpha()"], duration="30s")
        self.assertEqual(refused.state, orch.REFUSED)
        self.assertIn("durée maximale de 1 min à 7 jours", refused.reasons)
        plan = self.prepare(["/feature UNIT-ALPHA alpha()"], duration="6h")
        self.assertEqual((plan.state, plan.max_duration_seconds), (orch.PREPARED, 21600))
        self.assertIn("Durée maximale : 6 h", "\n".join(plan_lines(plan)))

    def test_past_the_deadline_nothing_starts_and_running_work_is_paused(self):
        def late(_arguments):
            self.clock.now += 3601  # l'échéance passe pendant le premier travail
            self.hooks.pop("feature")

        self.hooks["feature"] = late
        plan = self.prepare(["/feature UNIT-ALPHA alpha()",
                             f"--project {self.other} /feature UNIT-BETA beta()"],
                            parallel=1, duration="1h")
        store, run, rows = self.execute(plan)
        self.assertEqual(run.spec["orchestration"]["deadline"], 1_000_000.0 + 3600)
        self.assertEqual(self.starts(store, plan.plan_id), ["1"])
        self.assertEqual(rows["2"]["state"], "expired")
        self.assertEqual(self.writers.units(), ["alpha"])
        self.assertFalse((self.other / "beta.py").exists())
        # Le travail en cours a reçu une demande de pause, pas un arrêt brutal.
        self.assertTrue(any(arguments[0] == "pause" for arguments in self.launched))
        self.assertIn("arrêtée : échéance atteinte", self.text(plan.plan_id))
        # Une reprise relit la même échéance et ne lance toujours rien.
        store, run, rows = self.resume(plan.plan_id)
        self.assertEqual(run.spec["orchestration"]["deadline"], 1_000_000.0 + 3600)
        self.assertEqual(self.starts(store, plan.plan_id), ["1"])
        self.assertEqual(self.writers.units(), ["alpha"])

    def test_independent_work_advances_while_a_decision_waits_then_the_deadline_wins(self):
        plan = self.prepare(["/feature UNIT-ALPHA alpha()",
                             f'--project {self.other} --decision "Beta ?" /feature UNIT-BETA b()'],
                            duration="1h")
        store, run, rows = self.execute(plan)
        self.assertEqual((rows["1"]["state"], rows["2"]["state"]), ("done", "awaiting_decision"))
        self.assertIn("en attente : décision humaine requise pour l'objectif(s) 2 ; rien "
                      "d'autre n'est exécutable", self.text(plan.plan_id))
        self.clock.now += 7200
        command.answer(plan.plan_id, self.runtime, "2", "oui")
        store, run, rows = self.resume(plan.plan_id)
        self.assertEqual(rows["2"]["state"], "expired")
        self.assertEqual(self.writers.units(), ["alpha"])
        self.assertEqual(self.starts(store, plan.plan_id), ["1"])


class BudgetAndResumeTests(CampaignFixture, unittest.TestCase):
    def test_spent_budget_survives_a_crash_and_is_never_reset_by_a_resume(self):
        real = orchestration_driver._first_launch
        crashed = []

        def crash_before_second(executor, store, run, task, attempt, objective, *rest):
            if objective["id"] == "2" and not crashed:
                crashed.append(1)
                raise KeyboardInterrupt("simulated crash")
            return real(executor, store, run, task, attempt, objective, *rest)

        plan = self.prepare(["--budget 10 /feature UNIT-ALPHA alpha()",
                             f"--budget 10 --project {self.other} /feature UNIT-BETA beta()"],
                            budget=13, parallel=1)
        self.assertEqual(plan.state, orch.PREPARED, plan.reasons)
        with mock.patch.object(orchestration_driver, "_first_launch", crash_before_second), \
                self.assertRaises(KeyboardInterrupt):
            self.execute(plan)
        store, run, _ = self.state(plan.plan_id)
        spent_before = orch.consumption(self.runtime, store.list_events(plan.plan_id))
        engaged_before = orchestration_driver.committed(self.runtime,
                                                        store.list_events(plan.plan_id))
        self.assertGreaterEqual(engaged_before, 2)
        store, run, rows = self.resume(plan.plan_id)
        events = store.list_events(plan.plan_id)
        spent_after = orch.consumption(self.runtime, events)
        # La dépense de l'objectif 1 est relue telle quelle : rien n'est remis à zéro.
        self.assertEqual(spent_after["by_root"], spent_before["by_root"])
        self.assertEqual(rows["2"]["state"], "failed")
        self.assertIn("plafond global épuisé", rows["2"]["outcome"]["reason"])
        self.assertEqual(self.writers.units(), ["alpha"])
        self.assertLessEqual(spent_after["models"] + spent_after["commands"], 13)
        self.assertIn("arrêtée : plafond global épuisé", self.text(plan.plan_id))

    def test_two_concurrent_resumes_launch_the_objective_once(self):
        plan = self.prepare(['--decision "Go ?" /feature UNIT-ALPHA alpha()'])
        self.execute(plan)
        command.answer(plan.plan_id, self.runtime, "1", "oui")
        barrier, errors = threading.Barrier(2), []

        def resume():
            try:
                barrier.wait()
                command.resume(plan.plan_id, self.runtime)
            except BaseException as error:  # noqa: BLE001 — remonté au test
                errors.append(error)

        threads = [threading.Thread(target=resume) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(120)
        self.assertEqual(errors, [])
        store, run, rows = self.state(plan.plan_id)
        self.assertEqual(rows["1"]["state"], "done")
        self.assertEqual(self.starts(store, plan.plan_id), ["1"])
        self.assertEqual(self.writers.units(), ["alpha"])


class BackgroundTests(CampaignFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.background = []

        def launcher(arguments, log_path):
            self.background.append(list(arguments))
            action, plan_id = arguments[1], arguments[2]
            target = command.run if action == "run" else command.resume
            child = Child(lambda: target(plan_id, self.runtime), log_path)
            self.children.append(child)
            return child

        self.children = []
        patcher = mock.patch.object(campaign, "LAUNCHER", launcher)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_background_run_is_found_again_and_never_doubled(self):
        import run_pause

        plan = self.prepare(["/feature UNIT-ALPHA alpha()"], duration="2h")
        shown = []
        record = command.background(plan.plan_id, self.runtime, "run", shown.extend)
        self.assertIn("continue en arrière-plan", shown[0])
        self.children[0].thread.join(120)
        self.assertEqual(self.children[0].poll(), 0)
        # « Réouverture » : l'état se relit dans les preuves, sans le processus d'origine.
        store, run, rows = self.state(plan.plan_id)
        self.assertEqual(rows["1"]["state"], "done")
        self.assertEqual(campaign.background_record(self.runtime, plan.plan_id)["number"],
                         record["number"])
        text = self.text(plan.plan_id)
        self.assertIn("Arrière-plan : `run` n°1", text)
        self.assertIn("terminée : chaque objectif est dans un état final", text)
        self.assertIn("Échéance : ", text)
        # Déjà lancé : un second `run` est refusé avant tout lancement.
        with self.assertRaises(orch.OrchestrationRefused) as refused:
            command.background(plan.plan_id, self.runtime, "run", shown.extend)
        self.assertEqual(refused.exception.code, "plan_not_launchable")
        # Un exécutant vivant (verrou ou processus d'arrière-plan) : reprise refusée.
        with run_pause.executor_lock(self.runtime, plan.plan_id) as owned:
            self.assertTrue(owned)
            with self.assertRaises(orch.OrchestrationRefused) as busy:
                command.background(plan.plan_id, self.runtime, "resume", shown.extend)
        self.assertEqual(busy.exception.code, "already_running")
        with mock.patch.object(campaign, "background_alive", return_value=True), \
                self.assertRaises(orch.OrchestrationRefused):
            command.background(plan.plan_id, self.runtime, "resume", shown.extend)
        self.assertEqual([item[1] for item in self.background], ["run"])
        self.assertEqual(self.writers.units(), ["alpha"])


class DetachedProcessTests(unittest.TestCase):
    def test_a_real_detached_process_is_recorded_and_its_end_is_seen(self):
        import os
        import tempfile
        import time
        import uuid
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            runtime, plan_id = Path(directory), str(uuid.uuid4())
            record = campaign.launch_background(plan_id, runtime, "resume")
            self.assertEqual(record["process"]["pid"], record["pid"])
            for _ in range(200):  # la commande échoue vite : orchestration inconnue
                try:
                    os.waitpid(record["pid"], os.WNOHANG)
                except ChildProcessError:
                    break
                if not campaign.background_alive(record):
                    break
                time.sleep(0.05)
            self.assertFalse(campaign.background_alive(
                campaign.background_record(runtime, plan_id)))
            self.assertTrue(Path(record["log"]).is_file())


class SessionCampaignTests(CampaignFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.output, self.calls = [], []

        def launcher(arguments, log_path):
            # Processus détaché simulé : la même commande, exécutée jusqu'au bout.
            action, plan_id = arguments[1], arguments[2]
            (command.run if action == "run" else command.resume)(plan_id, self.runtime)
            return mock.Mock(pid=0)

        patcher = mock.patch.object(campaign, "LAUNCHER", launcher)
        patcher.start()
        self.addCleanup(patcher.stop)

    def child(self, arguments, on_interrupt=None):
        self.calls.append(list(arguments))
        if arguments[0] == "prepare":
            options, objectives, rest = {}, [], arguments[1:]
            while rest:
                if rest[0] == "--quiet":
                    rest = rest[1:]
                    continue
                (objectives.append(rest[1]) if rest[0] == "--objective"
                 else options.__setitem__(rest[0], rest[1]))
                rest = rest[2:]
            plan = command.prepare(objectives=objectives, workspace=options["--workspace"],
                                   runtime_root=self.runtime, models=options["--models"],
                                   cap=int(options["--budget"]),
                                   parallel=int(options["--parallel"]),
                                   guidance=options["--guidance"], plan_id=options["--plan-id"],
                                   max_duration=options.get("--max-duration"))
            if plan.state != orch.PREPARED:
                raise SystemExit(4)
            return 0
        command.run_orchestrate_command([*arguments, "--runtime-root", str(self.runtime)])
        return 0

    def session(self):
        from session import PotatoSession

        session = PotatoSession(
            self.repo, self.runtime, models=self.models, out=self.output.append,
            read=lambda _prompt: "/exit", launcher=lambda **_: self.fail("generic launch"),
            control=lambda *_: self.fail("control"), narrator_factory=lambda pool: None,
            pool_resolver=lambda: self.fail("pool"), model_notices=lambda _root: [],
            auto_qualification=lambda _root: [], auto_announcements=lambda _root: [],
            pool_describer=lambda pool: list(pool))
        session.orchestrate_launcher = self.child
        self.addCleanup(session.store.close)
        return session

    def say(self, session, message):
        start = len(self.output)
        session.handle(message)
        return "\n".join(self.output[start:])

    def test_a_duration_and_background_are_part_of_the_confirmed_contract(self):
        session = self.session()
        self.say(session, "/orchestrate add /feature UNIT-ALPHA ajoute alpha() avec son test")
        shown = self.say(session, "/orchestrate start --budget 40 --duree 2h --arriere-plan")
        self.assertIn("Durée maximale : 2 h", shown)
        self.assertIn("en arrière-plan ? (oui/non)", shown)
        self.assertIn(["--max-duration", "2h"], [self.calls[0][index:index + 2]
                                                 for index in range(len(self.calls[0]))])
        self.assertEqual(self.writers.units(), [])  # rien avant le « oui »
        self.say(session, "oui")
        self.assertEqual(self.calls[-1][-1], "--background")
        self.assertTrue((self.repo / "alpha.py").is_file())
        reopened = self.session()  # réouverture : l'état est relu, rien n'est relancé
        status = self.say(reopened, "/orchestrate status")
        self.assertIn("1. /feature — terminé", status)
        self.assertIn("Arrière-plan : `run` n°1", status)
        self.assertIn("Échéance : ", status)
        self.assertEqual(self.writers.units(), ["alpha"])


class StopReasonTests(unittest.TestCase):
    def rows(self, **states):
        return [{"id": key, "state": value, "depends_on": ["1"] if key == "3" else []}
                for key, value in states.items()]

    def test_each_stop_reason_comes_from_the_states(self):
        spec = {"orchestration": {}}
        reason = campaign.stop_reason
        self.assertEqual(reason(self.rows(**{"1": "running", "2": "ready"}), spec,
                                "running", 3, 10), "en cours")
        self.assertTrue(reason(self.rows(**{"1": "done", "2": "cancelled"}), spec,
                               "finished", 3, 10).startswith("terminée"))
        self.assertIn("dépendent d'un objectif non abouti",
                      reason(self.rows(**{"1": "failed", "3": "pending"}), spec, "blocked",
                             3, 10))
        with mock.patch.object(campaign, "CLOCK", lambda: 50.0):
            late = reason(self.rows(**{"1": "done", "2": "ready"}),
                          {"orchestration": {"deadline": 10.0}}, "blocked", 3, 10)
        self.assertIn("échéance atteinte", late)
        self.assertIn("objectif(s) 2", late)


if __name__ == "__main__":
    unittest.main()
