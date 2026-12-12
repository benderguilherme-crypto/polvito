"""Préférences transportées dans tous les parcours, jusqu'à la demande réellement construite.

Mêmes dépôts temporaires, runtimes et agents scriptés que les tests de chaque parcours :
les assertions portent sur le texte remis aux rôles (rédacteurs, juges, préparateur),
pas sur la seule présence d'un champ en base.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import subprocess
import unittest
import uuid
from unittest import mock

import potato
import preferences as prefs
import run_pause
from autonomous_fixtures import DURATION, REPORT, AutonomousFixture
from autonomous_fixtures import Agents as AutonomousAgents
from models import RunState
from orchestration_fixtures import OrchestrationFixture
from parallel_write_fixtures import ALPHA, BETA, Fixture
from parallel_write_fixtures import Agents as SwarmAgents
from program import ProgramCoordinator

FIRST = "Commente le code en français."
SECOND = "Commente le code en anglais."
OTHER = "Nomme les tests en snake_case."


def remember(runtime, repo, text):
    return prefs.for_project(runtime, repo).add(text, provenance="test")


class Prompted(AutonomousAgents):
    """Agents du mode autonome qui gardent chaque demande reçue."""

    def start(self, invocation, context):
        handle = super().start(invocation, context)
        self.calls[-1]["prompt"] = invocation.prompt
        return handle


class AutonomousPreferenceTests(AutonomousFixture, unittest.TestCase):
    def prepare_with(self, agents, **options):
        import autonomous_command as command
        from admission import AdmittedRunner

        self.probes = []
        return command.prepare(
            objective="Ajoute parse() dans duration.py puis total() dans report.py qui "
                      "réutilise parse()",
            workspace=self.repo, runtime_root=self.runtime, models=self.models, budget=24,
            cycles=3, minutes=20, plan_id=str(uuid.uuid4()), expected_base=self.base,
            probe=self.ok_probe, say=lambda _line: None,
            runner_backend=AdmittedRunner(self.runtime, backend=agents),
            preferences=prefs.snapshot_for(self.runtime, self.repo), **options)

    def test_cycle_writers_get_the_frozen_version_and_the_preparer_never(self):
        remember(self.runtime, self.repo, FIRST)
        agents = Prompted([DURATION, REPORT])
        plan = self.prepare_with(agents)
        store, run = self.launch(plan, agents)
        self.assertEqual(run.state, RunState.FINISHED)
        self.assertEqual([item["text"] for item in prefs.from_spec(run.spec)], [FIRST])
        writers = [call for call in agents.calls if call["phase"] == "writer"]
        self.assertEqual(len(writers), 2)
        for call in writers:
            self.assertIn(FIRST, call["prompt"])
            self.assertIn("Position words in a preference are literal", call["prompt"])
        preparer = [call for call in agents.calls if call["phase"] == "preparer"]
        self.assertNotIn(FIRST, json.dumps(preparer))  # les critères ne la voient jamais

    def test_resume_keeps_the_frozen_version_new_work_gets_the_new_one(self):
        stored = remember(self.runtime, self.repo, FIRST)
        holder = {}

        def pause_during_first_writer(count):
            if count == 1:
                from store import SQLiteStore

                with SQLiteStore(self.runtime / "runtime.db") as other:
                    ProgramCoordinator(other, runtime_root=self.runtime).request_pause(
                        holder["run_id"])

        agents = Prompted([DURATION, REPORT], on_write=pause_during_first_writer)
        plan = self.prepare_with(agents)
        holder["run_id"] = plan.plan_id
        store, run = self.launch(plan, agents)
        self.assertEqual(run_pause.pause_state(store.list_events(run.id)), run_pause.IN_PAUSE)
        # La préférence change pendant la pause : nouvelle version, pour les futurs travaux.
        prefs.for_project(self.runtime, self.repo).edit(stored, SECOND, origin="correction",
                                                        provenance="test")
        store, run = self.resume(run.id, agents)
        self.assertEqual(run.state, RunState.FINISHED)
        writers = [call for call in agents.calls if call["phase"] == "writer"]
        self.assertEqual(len(writers), 2)
        self.assertIn(FIRST, writers[1]["prompt"])  # reprise : version figée
        self.assertNotIn(SECOND, writers[1]["prompt"])
        self.assertEqual([item["text"] for item in
                          prefs.snapshot_for(self.runtime, self.repo)["items"]], [SECOND])


class Swarm(SwarmAgents):
    def _start(self, invocation, context):
        result = super()._start(invocation, context)
        self.calls[-1]["prompt"] = invocation.prompt
        return result


class SwarmPreferenceTests(Fixture, unittest.TestCase):
    def test_each_parallel_writer_gets_the_preferences_of_the_user_project(self):
        import parallel_write_command as command
        from admission import AdmittedRunner

        remember(self.runtime, self.repo, FIRST)
        agents = Swarm({"alpha": ALPHA, "beta": BETA})
        plan = command.prepare(
            objective="Add alpha() and beta() in separate files with their tests",
            workspace=self.repo, runtime_root=self.runtime, models="writer-a,reader-r",
            budget=24, plan_id=str(uuid.uuid4()), expected_base=self.base,
            probe=self.ok_probe, say=lambda _line: None,
            runner_backend=AdmittedRunner(self.runtime, backend=agents),
            preferences=prefs.snapshot_for(self.runtime, self.repo))
        store, run = self.execute(plan, agents)
        self.assertEqual([item["text"] for item in prefs.from_spec(run.spec)], [FIRST])
        writers = agents.phase("writer")
        self.assertEqual(sorted(call["unit"] for call in writers), ["alpha", "beta"])
        for call in writers:
            self.assertIn(FIRST, call["prompt"])
            # Le clone de travail n'est pas un nouveau projet : il ne résout rien lui-même.
            self.assertIsNone(prefs.snapshot_for(self.runtime, call["workspace"]))

    def test_a_clone_of_the_project_is_not_the_project(self):
        remember(self.runtime, self.repo, FIRST)
        clone = self.root / "clone"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(clone)], check=True)
        self.assertIsNone(prefs.snapshot_for(self.runtime, clone))
        self.assertEqual(len(prefs.snapshot_for(self.runtime, self.repo)["items"]), 1)


class OrchestrationPreferenceTests(OrchestrationFixture, unittest.TestCase):
    def test_each_objective_carries_the_preferences_of_its_own_project(self):
        remember(self.runtime, self.repo, FIRST)
        remember(self.runtime, self.other, OTHER)
        plan = self.prepare([
            "/feature UNIT-ALPHA ajoute alpha() avec son test",
            f"--project {self.other} /feature UNIT-BETA ajoute beta() avec son test"])
        self.assertEqual(plan.state, "prepared", plan.reasons)
        frozen = {item["id"]: [entry["text"] for entry in item["preferences"]["items"]]
                  for item in plan.objectives}
        self.assertEqual(frozen, {"1": [FIRST], "2": [OTHER]})
        from orchestration_view import plan_lines

        shown = "\n".join(plan_lines(plan))
        self.assertIn(f"préférences figées (présentation seulement) : « {FIRST} » (v1", shown)
        _, _, states = self.execute(plan)
        self.assertEqual({key: row["state"] for key, row in states.items()},
                         {"1": "done", "2": "done"})
        writers = {call["unit"]: call["prompt"] for call in self.writers.calls
                   if call["unit"]}
        self.assertIn(FIRST, writers["alpha"])
        self.assertNotIn(OTHER, writers["alpha"])
        self.assertIn(OTHER, writers["beta"])
        self.assertNotIn(FIRST, writers["beta"])
        judges = [call["prompt"] for call in self.writers.calls
                  if call.get("role") == "arena_judge"]
        for prompt in judges:  # les juges ne les reçoivent jamais
            self.assertNotIn(FIRST, prompt)
            self.assertNotIn(OTHER, prompt)
        children = [arguments for arguments in self.launched if arguments[0] == "feature"]
        self.assertTrue(all("--user-preferences" in item for item in children))

    def test_a_project_without_preferences_gets_none(self):
        remember(self.runtime, self.repo, FIRST)
        plan = self.prepare([
            f"--project {self.other} /feature UNIT-BETA ajoute beta() avec son test"])
        self.assertIsNone(plan.objectives[0]["preferences"])


class MissionPreferenceTests(Fixture, unittest.TestCase):
    def test_mission_plan_freezes_them_and_every_stage_receives_them(self):
        remember(self.runtime, self.repo, FIRST)
        snapshot = prefs.snapshot_for(self.runtime, self.repo)
        path = self.runtime / "prefs.json"
        path.write_text(json.dumps(snapshot))
        printed = []
        with mock.patch("builtins.print", lambda *items, **_: printed.append(items[0])):
            potato.run_mission_command([
                "comment fonctionne shared.py", "--workspace", str(self.repo),
                "--runtime-root", str(self.runtime), "--plan-only",
                "--user-preferences", str(path)])
        plan = json.loads(printed[-1])["mission"]
        self.assertEqual(plan["constraints"]["user_preferences"], snapshot)
        seen = []

        def capture(request, **_options):
            seen.append(potato._USER_PREFERENCES)
            return {"status": "refused", "detail": "captured"}

        from mission import plan_from_dict

        mission = plan_from_dict(plan)
        with mock.patch.object(potato, "run_natural_request", capture), \
                mock.patch.object(potato, "_mission_guard",
                                  lambda *_a, **_k: lambda *_x: (None, None)):
            stage_runner = potato._mission_stage_runner(self.runtime, str(self.repo), None,
                                                        selection=["reader-r"])
            stage_runner(mission, mission.stages[0], {})
        self.assertEqual(seen, [snapshot])
        self.assertIsNone(potato._USER_PREFERENCES)  # rétablies après l'étape


if __name__ == "__main__":
    unittest.main()
