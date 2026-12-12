"""Orchestration de plusieurs objectifs : vrais dépôts, vrai runtime, vrais runs enfants.

Les assertions portent sur les fichiers livrés, les runs enfants, les événements, les
états et le ledger du governor ; jamais sur un simple message.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import subprocess
import unittest

import orchestration as orch
from orchestration_fixtures import OrchestrationFixture, git
from program import DECISION_RECORDED


def third_repo(fixture, name="third"):
    repo = fixture.root / name
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.name", "Test User")
    git(repo, "config", "user.email", "user@example.test")
    (repo / ".potato").mkdir()
    (repo / ".potato" / "verification.json").write_text(
        (fixture.other / ".potato" / "verification.json").read_text())
    (repo / "seed.py").write_text("Y = 2\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "base")
    return repo


class OrchestrationTests(OrchestrationFixture, unittest.TestCase):
    def test_two_independent_objectives_and_a_dependent_one(self):
        third = third_repo(self)
        plan = self.prepare([
            "/feature UNIT-ALPHA ajoute alpha() avec son test",
            f"--project {self.other} /feature UNIT-BETA ajoute beta() avec son test",
            f"--after 1 --project {third} /feature UNIT-GAMMA ajoute gamma() avec son test",
        ])
        self.assertEqual(plan.state, orch.PREPARED, plan.reasons)
        store, run, rows = self.execute(plan)
        self.assertEqual(run.state.value, "finished")
        self.assertEqual({key: row["state"] for key, row in rows.items()},
                         {"1": "done", "2": "done", "3": "done"})
        self.assertTrue((self.repo / "alpha.py").is_file())
        self.assertTrue((self.other / "beta.py").is_file())
        self.assertTrue((third / "gamma.py").is_file())
        launches = [item for item in self.events(store, plan.plan_id, orch.LAUNCHED_EVENT)
                    if item["action"] == "start"]
        order = [item["objective"] for item in launches]
        # 1 et 2 partent ensemble ; 3 attend le résultat vérifié de 1.
        self.assertEqual(set(order[:2]), {"1", "2"})
        self.assertEqual(order[2], "3")
        events = store.list_events(plan.plan_id)
        position = {(event.event_type, event.payload.get("objective"),
                     event.payload.get("action")): index for index, event in enumerate(events)}
        self.assertLess(position[(orch.OUTCOME_EVENT, "1", None)],
                        position[(orch.LAUNCHED_EVENT, "3", "start")])
        self.assertIn("objectif 1 : run", launches[2]["request"])
        children = {item["child_run_id"] for item in launches}
        self.assertEqual(len(children), 3)
        spent = orch.consumption(self.runtime, events)
        self.assertLessEqual(spent["models"] + spent["commands"], plan.cap)
        # Écriture simple : un rédacteur et un contrôleur, un contrôle de connexion
        # par profil planifié (2), le troisième autorisé reste en réserve.
        self.assertEqual(spent["probes"], 3 * 2)
        self.assertEqual(git(self.repo, "log", "--oneline").count("\n"), 0)  # aucun commit

    def test_a_human_question_lets_independent_objectives_advance(self):
        import orchestration_command as command

        plan = self.prepare([
            "/feature UNIT-ALPHA ajoute alpha() avec son test",
            f'--project {self.other} --decision "Ajouter beta() maintenant ?" '
            "/feature UNIT-BETA ajoute beta() avec son test",
        ])
        self.assertEqual(plan.decisions_needed, ["objectif 2 : « Ajouter beta() maintenant ? »"])
        store, run, rows = self.execute(plan)
        self.assertEqual((rows["1"]["state"], rows["2"]["state"]), ("done", "awaiting_decision"))
        self.assertEqual(run.state.value, "blocked")
        self.assertTrue((self.repo / "alpha.py").is_file())
        self.assertFalse((self.other / "beta.py").exists())
        self.assertEqual(self.writers.units(), ["alpha"])
        # Sans réponse, une reprise ne lance rien : l'absence de réponse n'est pas un accord.
        store, run, rows = self.resume(plan.plan_id)
        self.assertEqual(rows["2"]["state"], "awaiting_decision")
        self.assertEqual(self.writers.units(), ["alpha"])
        with self.assertRaises(orch.OrchestrationRefused):
            command.answer(plan.plan_id, self.runtime, "2", "peut-être")
        result = command.answer(plan.plan_id, self.runtime, "2", "oui")
        self.assertIn("est lancé", result["effect"])
        store, run, rows = self.resume(plan.plan_id)
        self.assertEqual((run.state.value, rows["2"]["state"]), ("finished", "done"))
        self.assertTrue((self.other / "beta.py").is_file())
        self.assertEqual(self.writers.units(), ["alpha", "beta"])  # alpha jamais relancé
        from orchestration_view import status_lines

        self.assertIn("décision : « Ajouter beta() maintenant ? » → « oui » (enregistrée)",
                      "\n".join(status_lines(self.runtime, plan.plan_id)))
        recorded = self.events(store, plan.plan_id, DECISION_RECORDED)
        self.assertEqual([(item["choice"], item["by"]) for item in recorded], [("oui", "user")])

    def test_declining_a_question_skips_the_objective_and_its_dependents_only(self):
        import orchestration_command as command

        third = third_repo(self)
        plan = self.prepare([
            "/feature UNIT-ALPHA ajoute alpha() avec son test",
            f'--project {self.other} --decision "Ajouter beta() ?" /feature UNIT-BETA beta()',
            f"--after 2 --project {third} /feature UNIT-GAMMA gamma()",
        ])
        self.execute(plan)
        result = command.answer(plan.plan_id, self.runtime, "2", "non")
        self.assertEqual(result["skipped"], ["2", "3"])
        store, run, rows = self.resume(plan.plan_id)
        self.assertEqual({key: row["state"] for key, row in rows.items()},
                         {"1": "done", "2": "cancelled", "3": "cancelled"})
        self.assertEqual(run.state.value, "finished")
        self.assertFalse((third / "gamma.py").exists())

    def test_a_failure_blocks_its_dependents_only(self):
        third = third_repo(self)
        plan = self.prepare([
            "/feature UNIT-BROKEN ajoute broken() avec son test",
            f"--project {self.other} /feature UNIT-BETA ajoute beta() avec son test",
            f"--after 1 --project {third} /feature UNIT-GAMMA gamma()",
        ])
        store, run, rows = self.execute(plan)
        self.assertEqual({key: row["state"] for key, row in rows.items()},
                         {"1": "failed", "2": "done", "3": "pending"})
        self.assertNotIn("gamma", self.writers.units())
        self.assertFalse((self.repo / "broken.py").exists())  # rien de non vérifié appliqué
        self.assertEqual(run.state.value, "blocked")

    def test_the_global_cap_bounds_every_child_and_waits_for_returned_budget(self):
        plan = self.prepare(["--budget 10 /feature UNIT-ALPHA alpha()",
                             f"--budget 10 --project {self.other} /feature UNIT-BETA beta()"],
                            # Deux parts de 10 + 3 contrôles (26) ne tiennent pas ensemble ;
                            # la seconde tient après le retour du non-dépensé de la première.
                            budget=24)
        store, run, rows = self.execute(plan)
        events = store.list_events(plan.plan_id)
        spent = orch.consumption(self.runtime, events)
        allocations = [event.payload for event in events
                       if event.event_type == orch.ALLOCATED_EVENT]
        first_close = next(index for index, event in enumerate(events)
                           if event.event_type == "orchestration.allocation_closed"
                           and event.payload["root"] == allocations[0]["root"])
        second = next(index for index, event in enumerate(events)
                      if event.event_type == orch.ALLOCATED_EVENT
                      and event.payload["objective"] != allocations[0]["objective"])
        # La seconde part n'est réservée qu'après le retour du budget non dépensé.
        self.assertLess(first_close, second)
        self.assertEqual({row["state"] for row in rows.values()}, {"done"})
        self.assertLessEqual(spent["models"] + spent["commands"], 24)
        refused = self.prepare(["--budget 30 /feature UNIT-ALPHA alpha()"], budget=20)
        self.assertEqual(refused.state, orch.REFUSED)
        self.assertIn("dépasse le plafond global 20", refused.reasons[0])

    def test_two_writes_on_one_project_are_serialized_and_never_overwrite(self):
        import orchestration_command as command

        plan = self.prepare(["/feature UNIT-ALPHA ajoute alpha() avec son test",
                             "/feature UNIT-BETA ajoute beta() avec son test"])
        self.assertEqual(plan.objectives[1]["serialized_after"], ["1"])
        store, run, rows = self.execute(plan)
        self.assertEqual((rows["1"]["state"], rows["2"]["state"]), ("done", "awaiting_decision"))
        self.assertIn("modifications non commitées", rows["2"]["question"]["question"])
        self.assertEqual(self.writers.units(), ["alpha"])  # jamais sur une base sale
        git(self.repo, "add", "alpha.py", "test_alpha.py")
        git(self.repo, "commit", "-q", "-m", "alpha (commit de l'utilisateur)")
        head = git(self.repo, "rev-parse", "HEAD")
        command.answer(plan.plan_id, self.runtime, "2", "reprendre")
        store, run, rows = self.resume(plan.plan_id)
        self.assertEqual(rows["2"]["state"], "done")
        start = [item for item in self.events(store, plan.plan_id, orch.LAUNCHED_EVENT)
                 if item["action"] == "start" and item["objective"] == "2"]
        self.assertEqual([item["base_commit"] for item in start], [head])
        self.assertEqual((self.repo / "alpha.py").read_text(), "def alpha():\n    return 'a'\n")
        self.assertTrue((self.repo / "beta.py").is_file())

    def test_pause_then_resume_never_relaunches_and_cancel_stops_what_is_left(self):
        import orchestration_command as command
        from program import ProgramCoordinator
        from store import SQLiteStore

        third = third_repo(self)
        holder = {}

        def pause_parent(_arguments):
            with SQLiteStore(self.runtime / "runtime.db") as other:
                ProgramCoordinator(other, runtime_root=self.runtime).request_pause(
                    holder["plan"])
            self.hooks.pop("feature")

        self.hooks["feature"] = pause_parent
        plan = self.prepare(["/feature UNIT-ALPHA alpha()",
                             f"--project {self.other} /feature UNIT-BETA beta()",
                             f'--project {third} --decision "Gamma ?" /feature UNIT-GAMMA g()'],
                            parallel=1)
        holder["plan"] = plan.plan_id
        store, run, rows = self.execute(plan)
        self.assertEqual(rows["1"]["state"], "done")
        self.assertNotEqual(rows["2"]["state"], "done")
        self.assertEqual(self.writers.units(), ["alpha"])
        store, run, rows = self.resume(plan.plan_id)
        self.assertEqual((rows["1"]["state"], rows["2"]["state"], rows["3"]["state"]),
                         ("done", "done", "awaiting_decision"))
        starts = [item["objective"] for item in self.events(store, plan.plan_id,
                                                            orch.LAUNCHED_EVENT)
                  if item["action"] == "start"]
        self.assertEqual(starts, ["1", "2"])
        command.cancel(plan.plan_id, self.runtime)
        store, run, rows = self.state(plan.plan_id)
        self.assertEqual((run.state.value, rows["3"]["state"]), ("cancelled", "cancelled"))
        self.assertFalse((third / "g.py").exists())

    def test_crash_after_a_child_finished_recovers_without_a_second_launch(self):
        import orchestration_driver
        from unittest import mock

        real = orchestration_driver._classify
        calls = []

        def crash_once(*arguments, **named):
            calls.append(1)
            if len(calls) == 1:
                raise KeyboardInterrupt("simulated crash")
            return real(*arguments, **named)

        plan = self.prepare(["/feature UNIT-ALPHA alpha()"])
        with mock.patch.object(orchestration_driver, "_classify", crash_once), \
                self.assertRaises(KeyboardInterrupt):
            self.execute(plan)
        store, run, rows = self.resume(plan.plan_id)
        self.assertEqual((run.state.value, rows["1"]["state"]), ("finished", "done"))
        starts = [item for item in self.events(store, plan.plan_id, orch.LAUNCHED_EVENT)
                  if item["action"] == "start"]
        self.assertEqual(len(starts), 1)
        self.assertEqual(self.writers.units(), ["alpha"])

    def test_two_processes_cannot_resume_the_same_orchestration(self):
        import orchestration_command as command
        import run_pause

        plan = self.prepare([f'--decision "Go ?" /feature UNIT-ALPHA alpha()'])
        self.execute(plan)
        command.answer(plan.plan_id, self.runtime, "1", "oui")
        with run_pause.executor_lock(self.runtime, plan.plan_id) as owned:
            self.assertTrue(owned)
            store, run, rows = self.resume(plan.plan_id)  # l'autre processus tient le verrou
            self.assertEqual(rows["1"]["state"], "ready")
            self.assertEqual(self.writers.units(), [])
        store, run, rows = self.resume(plan.plan_id)
        self.assertEqual(rows["1"]["state"], "done")
        self.assertEqual(self.writers.units(), ["alpha"])

    def test_guidance_versions_reach_only_future_objectives(self):
        import orchestration_command as command

        third = third_repo(self)
        plan = self.prepare([
            "/feature UNIT-ALPHA alpha()",
            f'--project {third} --decision "Gamma ?" /feature UNIT-GAMMA gamma()'],
            guidance="pas de dépendance externe")
        store, run, rows = self.execute(plan)
        result = command.guidance(plan.plan_id, self.runtime, "noms en anglais")
        self.assertEqual((result["version"], result["future"], result["kept"]), (2, ["2"], ["1"]))
        command.answer(plan.plan_id, self.runtime, "2", "oui")
        store, run, rows = self.resume(plan.plan_id)
        starts = {item["objective"]: item for item in self.events(store, plan.plan_id,
                                                                 orch.LAUNCHED_EVENT)
                  if item["action"] == "start"}
        self.assertEqual((starts["1"]["guidance_version"], starts["2"]["guidance_version"]),
                         (1, 2))
        self.assertIn("Consignes de l'utilisateur (v2) : noms en anglais",
                      starts["2"]["request"])
        self.assertIn("(v1) : pas de dépendance externe", starts["1"]["request"])

    def test_a_refused_application_asks_first_and_applies_only_after_reprendre(self):
        import orchestration_command as command
        from orchestration_driver import committed

        def occupy(_arguments):
            # Un fichier de l'utilisateur occupe le chemin livré : jamais écrasé.
            (self.repo / "alpha.py").write_text("MINE = True\n")
            self.hooks.pop("feature")

        self.hooks["feature"] = occupy
        plan = self.prepare(["/feature UNIT-ALPHA ajoute alpha() avec son test"])
        store, run, rows = self.execute(plan)
        self.assertEqual(rows["1"]["state"], "awaiting_decision")
        self.assertIn("n'a pas été appliquée", rows["1"]["question"]["question"])
        self.assertEqual((self.repo / "alpha.py").read_text(), "MINE = True\n")
        store, run, rows = self.resume(plan.plan_id)  # sans réponse : rien n'est appliqué
        self.assertEqual((self.repo / "alpha.py").read_text(), "MINE = True\n")
        (self.repo / "alpha.py").unlink()
        command.answer(plan.plan_id, self.runtime, "1", "reprendre")
        store, run, rows = self.resume(plan.plan_id)
        self.assertEqual(rows["1"]["state"], "done")
        self.assertEqual((self.repo / "alpha.py").read_text(), "def alpha():\n    return 'a'\n")
        self.assertEqual(self.writers.units(), ["alpha"])  # application, pas une réécriture
        events = store.list_events(plan.plan_id)
        spent = orch.consumption(self.runtime, events)
        self.assertEqual(committed(self.runtime, events), spent["models"] + spent["commands"])

    def test_abandoning_returns_the_unspent_share_to_the_cap(self):
        import orchestration_command as command
        from orchestration_driver import committed

        def occupy(_arguments):
            (self.repo / "alpha.py").write_text("MINE = True\n")
            self.hooks.pop("feature")

        self.hooks["feature"] = occupy
        plan = self.prepare(["/feature UNIT-ALPHA alpha()"])
        store, run, rows = self.execute(plan)
        events = store.list_events(plan.plan_id)
        # Part ouverte pendant la question : 8 + un contrôle par profil planifié (2 :
        # tâche simple selon la demande routée, un rédacteur et un contrôleur).
        self.assertEqual(committed(self.runtime, events), 8 + 2)
        command.answer(plan.plan_id, self.runtime, "1", "abandonner")
        store, run, rows = self.state(plan.plan_id)
        events = store.list_events(plan.plan_id)
        spent = orch.consumption(self.runtime, events)
        self.assertEqual(committed(self.runtime, events), spent["models"] + spent["commands"])
        self.assertEqual(rows["1"]["state"], "cancelled")

    def test_commit_axis_reads_head_not_the_absence_of_a_diff(self):
        from orchestration_view import status_lines

        plan = self.prepare(["/feature UNIT-ALPHA ajoute alpha() avec son test"])
        self.execute(plan)
        self.assertIn("commit : non (livraison non commitée)",
                      "\n".join(status_lines(self.runtime, plan.plan_id)))
        (self.repo / "alpha.py").unlink()  # retiré à la main : toujours pas commité
        (self.repo / "test_alpha.py").unlink()
        self.assertIn("commit : non", "\n".join(status_lines(self.runtime, plan.plan_id)))
        git(self.repo, "checkout", "--", ".")
        (self.repo / "alpha.py").write_text("def alpha():\n    return 'a'\n")
        (self.repo / "test_alpha.py").write_text(
            "import unittest\nfrom alpha import alpha\n\n"
            "class T(unittest.TestCase):\n    def test(self):\n"
            "        self.assertEqual(alpha(), 'a')\n")
        git(self.repo, "add", "alpha.py", "test_alpha.py")
        git(self.repo, "commit", "-q", "-m", "commit de l'utilisateur")
        text = "\n".join(status_lines(self.runtime, plan.plan_id))
        self.assertIn("commit : oui (HEAD contient le contenu livré)", text)
        self.assertIn("PR : aucune", text)

    def test_budget_wait_is_a_durable_hold_not_a_retry_loop(self):
        plan = self.prepare(["--budget 10 /feature UNIT-ALPHA alpha()",
                             f"--budget 10 --project {self.other} /feature UNIT-BETA beta()"],
                            budget=20)
        store, run, rows = self.execute(plan)
        attempts = self.attempts_of(store, plan.plan_id)
        self.assertLessEqual(max(attempts.values()), 2)  # une attente, puis l'exécution
        held = [event for event in store.list_events(plan.plan_id)
                if event.event_type == "task.held"]
        self.assertEqual([event.payload["reason"] for event in held], ["budget_wait"])

    def test_a_child_cannot_be_resumed_outside_its_orchestration(self):
        import potato

        plan = self.prepare(["/feature UNIT-ALPHA alpha()"])
        store, run, rows = self.execute(plan)
        child = rows["1"]["child"]
        with self.assertRaises(SystemExit) as stop:
            potato.run_runtime_command("resume", [child, "--runtime-root", str(self.runtime)])
        self.assertEqual(stop.exception.code, 3)

    def attempts_of(self, store, plan_id):
        return {task.metadata.get("objective_id"): len(store.list_attempts(task.id))
                for task in store.list_tasks(plan_id)}


if __name__ == "__main__":
    unittest.main()
