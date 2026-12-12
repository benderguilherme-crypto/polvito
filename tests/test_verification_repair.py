"""Boucle de réparation après une vérification officielle rouge.

Aucun modèle réel : les agents sont scriptés. Les recettes, elles, sont de
vraies commandes confinées par le vérificateur officiel, comme en production.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from admission import AdmittedRunner
from catalog import Catalog
from methodology import MethodologyCatalog
from models import ArtifactKind, RunState, TaskState, VerificationKind
from outcomes import extract_run_outcomes
from playbooks import compile as compile_methodology
from program import ProgramCoordinator, repair_writer_profile
from routing import TaskPlan, TeamPlan
from runner import RunnerResult
from types import SimpleNamespace
from store import SQLiteStore
import verification_repair as vrepair


ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable
VALUE_RECIPE = {
    "id": "value", "expect": "success",
    "command": [PY, "-c", "import app; assert app.VALUE == 3, f'VALUE is {app.VALUE}'"],
}
NAME_RECIPE = {
    "id": "name", "expect": "success",
    "command": [PY, "-c", "import app; assert app.NAME == 'ok', f'NAME is {app.NAME!r}'"],
}
GOOD = "VALUE = 3\nNAME = 'ok'\n"


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def profile(name, family):
    return {
        "id": name, "adapter": "codex", "model": name, "family": family,
        "auth_ref": "local", "options": {"available": True, "qualifications": {"general": 1.0}},
        "capabilities": {
            "read_workspace": "validated", "write_isolated_workspace": "validated",
            "execute_commands": "validated", "structured_output": "validated",
            "write_code": "validated", "review": "validated", "judge": "validated",
        },
    }


class Handle(dict):
    process = None


class ScriptedAgents:
    """Candidats, juge et diagnostic répondent ; chaque writer suit le script.

    Actions writer : contenu de `app.py`, `"provider_fail"` ou `"hang"`.
    """

    def __init__(self, writes, *, charged=False):
        self.writes = list(writes)
        self.calls = []
        self.conformity = {
            "verdict": "passed", "findings": [], "evidence": ["app.py"],
            "requirements": [{"requirement": "VALUE is 3", "status": "met",
                              "evidence": "app.py:1"}],
            "uncertain": []}
        # Avec un processus visible, le governor facture l'invocation comme
        # en production ; sans, il l'annule.
        self.charged = charged

    def describe(self, selected):
        return {"adapter": selected["adapter"], "cli_version": "test"}

    def start(self, invocation, context):
        handle = Handle(self._start(invocation, context))
        if self.charged:
            handle.process = SimpleNamespace(pid=os.getpid())
        return handle

    def _start(self, invocation, context):
        prompt = invocation.prompt
        who = invocation.profile["id"]
        if '"role": "verification_repair"' in prompt or '"role": "arena_writer"' in prompt:
            phase = "repair" if "verification_repair" in prompt else "writer"
            seen = (Path(context.workspace) / "app.py").read_text()
            action = self.writes.pop(0)
            self.calls.append({"phase": phase, "profile": who, "prompt": prompt, "seen": seen})
            if action in {"provider_fail", "hang"}:
                return {"status": action}
            (Path(context.workspace) / "app.py").write_text(action)
            return {"status": "completed", "output": f"{phase} done"}
        if '"role": "final_verifier"' in prompt:
            # Relecture de conformité du changement livré (multi_agent.conformity_review).
            self.calls.append({"phase": "conformity", "profile": who, "prompt": prompt})
            return {"status": "completed", "output": json.dumps(self.conformity)}
        if '"role": "repair_diagnostician"' in prompt:
            self.calls.append({"phase": "diagnosis", "profile": who, "prompt": prompt})
            return {"status": "completed", "output": json.dumps({
                "root_cause": "NAME and VALUE disagree", "evidence": ["app.py"],
                "recommended_changes": ["set both"], "persisting_failures": ["value"],
            })}
        if '"role": "arena_judge"' in prompt:
            self.calls.append({"phase": "judge", "profile": who})
            return {"status": "completed", "output": json.dumps({
                "verdict": "candidate_A", "reasons": ["best"],
                "selected_elements": [{"candidate": "candidate_A", "element": "approach"}],
            })}
        self.calls.append({"phase": "candidate", "profile": who})
        return {"status": "completed", "output": json.dumps({
            "approach": f"approach of {who}", "trade_offs": [], "evidence": ["app.py"],
            "assumptions": [], "risks": [],
        })}

    def poll(self, handle):
        if handle["status"] == "hang":
            return RunnerResult("running", None, None, None, None, {})
        if handle["status"] == "provider_fail":
            return RunnerResult("failed", None, 1, "provider_unavailable", None, {})
        return RunnerResult("completed", handle["output"], 0, None, None, {})

    def stop(self, handle, force=False):
        return RunnerResult("failed", None, -15, "stopped", None, {})

    def phases(self, name):
        return [call for call in self.calls if call["phase"] == name]


class VerificationRepairTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.source = self.root / "source"
        self.source.mkdir()
        git(self.source, "init", "-q")
        git(self.source, "config", "user.name", "Test User")
        git(self.source, "config", "user.email", "user@example.test")
        (self.source / "app.py").write_text("VALUE = 1\nNAME = 'ok'\n")
        git(self.source, "add", "app.py")
        git(self.source, "commit", "-q", "-m", "base")
        self.base = git(self.source, "rev-parse", "HEAD")
        self.runtime = self.root / "runtime"
        self.runtime.mkdir()
        self.profiles = {
            name: profile(name, family) for name, family in (
                ("writer-a", "fa"), ("writer-b", "fb"), ("judge-c", "fc"),
            )
        }
        self.messages = []

    def tearDown(self):
        self.temporary.cleanup()

    def budget(self, invocations):
        (self.runtime / "governor.json").write_text(json.dumps(
            {"run": {"invocations": invocations, "concurrency": 4, "retries": 4}}
        ))

    def compile(self, recipes, *, timeout=None):
        plan = TaskPlan(
            task_type="feature", complexity="high", risk="high", topology="arena",
            needs_write=True, playbooks=("feature", "arena"),
            team=TeamPlan(("writer-a", "writer-b"), "writer-a", None, "judge-c"),
            capabilities=("execute_commands", "judge", "read_workspace",
                          "structured_output", "write_code", "write_isolated_workspace"),
            reason="test writer arena",
        )
        spec = compile_methodology(
            "feature", catalog=Catalog(ROOT), methodology_catalog=MethodologyCatalog(ROOT),
            methodology_ids=("feature", "arena"),
            request="Set VALUE to 3 and keep NAME ok",
            repository_path=str(self.source), base_commit=self.base,
            recipes=recipes,
            routing_plan={**plan.as_dict(), "multi_agent_fanout": 2},
            selection_source="natural", profile_id="writer-a",
        ).program_spec
        if timeout is not None:
            for task in spec["tasks"]:
                if task["id"].startswith("repair-") and task["kind"] == "writer":
                    task["timeout_seconds"] = timeout
        return spec

    def run_program(self, writes, recipes=(VALUE_RECIPE,), *, invocations=60, timeout=None,
                    charged=False):
        self.budget(invocations)
        agents = ScriptedAgents(writes, charged=charged)
        store = SQLiteStore(self.runtime / "runtime.db")
        self.addCleanup(store.close)
        status = ProgramCoordinator(
            store, profiles=self.profiles, runtime_root=self.runtime,
            runner_backend=AdmittedRunner(self.runtime, backend=agents),
            catalog=Catalog(ROOT), progress=self.messages.append,
        ).start(self.compile(list(recipes), timeout=timeout))
        return status, store, agents

    def snapshots(self, store, run_id):
        tasks = {task.id: task.step for task in store.list_tasks(run_id)}
        return {
            str(tasks[item.task_id]): item for item in store.list_artifacts(run_id)
            if item.kind is ArtifactKind.SOURCE_SNAPSHOT and item.metadata.get("role") != "base"
        }

    def task(self, store, run_id, step):
        return store.get_task_by_step(run_id, step)

    # ------------------------------------------------------------ succès

    def test_tw_shape_candidates_judge_writer_then_red_check_is_repaired_and_approved(self):
        # Reproduction conceptuelle du run TW 4e21efd4 : candidats, juge et
        # writer réussissent, la première vérification est rouge.
        status, store, agents = self.run_program(["VALUE = 2\nNAME = 'ok'\n", GOOD])

        self.assertEqual(len(agents.phases("candidate")), 2)
        self.assertEqual(len(agents.phases("judge")), 1)
        self.assertEqual(status.run.state, RunState.FINISHED)
        self.assertEqual(status.outcome["result"], "approved")
        self.assertEqual(status.outcome["verification"], "passed")
        self.assertTrue(status.outcome["verification_repair"]["repaired"])
        self.assertEqual(status.outcome["verification_repair"]["rounds_executed"], 1)
        self.assertEqual(self.task(store, status.run.id, "verify").state, TaskState.BLOCKED)
        self.assertEqual(self.task(store, status.run.id, "verify-repair-1").state,
                         TaskState.COMPLETED)
        for later in ("repair-2", "verify-repair-2", "repair-diagnosis", "repair-3"):
            self.assertEqual(self.task(store, status.run.id, later).state, TaskState.SKIPPED)
        # La réparation est partie du candidat rouge, pas de la base.
        self.assertEqual(agents.phases("repair")[0]["seen"], "VALUE = 2\nNAME = 'ok'\n")
        self.assertEqual(agents.phases("repair")[0]["profile"], "writer-a")
        self.assertIn("VALUE is 2", agents.phases("repair")[0]["prompt"])

    def test_progress_messages_are_compact_and_ordered(self):
        self.run_program(["VALUE = 2\nNAME = 'ok'\n", GOOD])
        joined = "\n".join(self.messages)
        for expected in (
            "implémentation terminée (writer-a)",
            "vérification : 1 recette(s) échouée(s) (value)",
            "réparation 1/3 : diagnostic → writer-a",
            "nouvelle vérification : recettes en échec d'abord...",
            "réparation validée (vérification complète au vert)",
        ):
            self.assertIn(expected, joined)
        self.assertTrue(all("{" not in message for message in self.messages))

    def test_two_repairs_use_the_newest_failure_each_time(self):
        status, store, agents = self.run_program(
            ["VALUE = 2\nNAME = 'ok'\n", "VALUE = 3\nNAME = 'bad'\n", GOOD],
            recipes=(VALUE_RECIPE, NAME_RECIPE),
        )
        self.assertEqual(status.outcome["result"], "approved")
        first, second = agents.phases("repair")
        self.assertIn("VALUE is 2", first["prompt"])
        # Le second tour reçoit l'erreur NAME de la vérification précédente,
        # plus l'ancienne erreur VALUE déjà corrigée.
        self.assertIn("NAME is 'bad'", second["prompt"])
        self.assertNotIn("VALUE is 2", second["prompt"])
        self.assertEqual(second["seen"], "VALUE = 3\nNAME = 'bad'\n")
        self.assertEqual(status.outcome["verification_repair"]["rounds_executed"], 2)

    def test_targeted_recipes_run_first_then_the_full_mandatory_set(self):
        status, store, _ = self.run_program(
            ["VALUE = 2\nNAME = 'ok'\n", GOOD], recipes=(NAME_RECIPE, VALUE_RECIPE),
        )
        check = self.task(store, status.run.id, "verify-repair-1")
        order = [item.details["recipe_id"] for item in store.list_verifications(status.run.id)
                 if item.task_id == check.id and item.kind is VerificationKind.COMMAND]
        self.assertEqual(order, ["value", "name"])
        repaired = self.snapshots(store, status.run.id)["repair-1"]
        self.assertIn("repair-1", status.frontier.ready_to_integrate)
        self.assertEqual(status.outcome["result"], "approved")
        self.assertTrue(repaired.metadata["sha256"])

    def test_targeted_failure_stops_before_the_rest_of_the_recipes(self):
        status, store, _ = self.run_program(
            ["VALUE = 2\nNAME = 'ok'\n", "VALUE = 4\nNAME = 'ok'\n", GOOD],
            recipes=(NAME_RECIPE, VALUE_RECIPE),
        )
        check = self.task(store, status.run.id, "verify-repair-1")
        executed = [item.details["recipe_id"] for item in store.list_verifications(status.run.id)
                    if item.task_id == check.id and item.kind is VerificationKind.COMMAND]
        self.assertEqual(executed, ["value"])
        feedback = next(item for item in store.list_artifacts(status.run.id)
                        if item.task_id == check.id
                        and item.metadata.get("role") == vrepair.FEEDBACK_ROLE)
        content = json.loads(Path(feedback.location).read_text())
        self.assertEqual(content["not_run_recipes"], ["name"])
        self.assertEqual(status.outcome["result"], "approved")

    # ------------------------------------------------------------ arrêts

    def test_three_failed_repairs_stop_with_a_controlled_reason(self):
        bad = "VALUE = 2\nNAME = 'ok'\n"
        status, store, agents = self.run_program([bad, bad, bad, bad])
        self.assertEqual(status.run.state, RunState.BLOCKED)
        self.assertEqual(status.outcome["result"], "not_approved")
        self.assertEqual(len(agents.phases("repair")), 3)
        self.assertEqual(len(agents.phases("diagnosis")), 1)
        self.assertEqual(agents.phases("diagnosis")[0]["profile"], "judge-c")
        # Le diagnostic arrive avant la dernière réparation et la nourrit.
        self.assertIn("NAME and VALUE disagree", agents.phases("repair")[2]["prompt"])
        stop = status.outcome["verification_repair"]["stop"]
        self.assertEqual(stop["reason"], "repair_attempts_exhausted")
        self.assertEqual(stop["repairs_executed"], 3)
        self.assertIn("stop_repair_attempts_exhausted", status.outcome["reasons"])
        self.assertTrue(any("3 réparation(s) épuisée(s)" in item for item in self.messages))

    def test_no_approval_when_the_final_full_verification_fails(self):
        # Chaque tour verdit sa recette ciblée mais casse l'autre.
        status, store, agents = self.run_program(
            ["VALUE = 2\nNAME = 'ok'\n", "VALUE = 3\nNAME = 'bad'\n",
             "VALUE = 2\nNAME = 'ok'\n", "VALUE = 3\nNAME = 'bad'\n"],
            recipes=(VALUE_RECIPE, NAME_RECIPE),
        )
        last = self.task(store, status.run.id, "verify-repair-3")
        rows = [item for item in store.list_verifications(status.run.id)
                if item.task_id == last.id and item.kind is VerificationKind.COMMAND]
        self.assertEqual([item.verdict.value for item in rows], ["passed", "failed"])
        self.assertEqual(status.run.state, RunState.BLOCKED)
        self.assertEqual(status.outcome["result"], "not_approved")
        self.assertEqual(status.outcome["verification"], "failed")
        self.assertFalse(status.outcome["verification_repair"]["repaired"])

    def test_sandbox_failure_is_not_repaired_and_names_the_real_cause(self):
        socket_recipe = {
            "id": "socket", "expect": "success",
            "command": [PY, "-c", "import socket; socket.socket().bind(('127.0.0.1', 0))"],
        }
        status, store, agents = self.run_program(
            [GOOD], recipes=(VALUE_RECIPE, socket_recipe),
        )
        self.assertEqual(agents.phases("repair"), [])
        stop = status.outcome["verification_repair"]["stop"]
        self.assertEqual(stop["reason"], "human_required")
        self.assertEqual(stop["cause"], "verification_environment")
        self.assertIn("sandbox_denied", stop["signals"])
        self.assertEqual(stop["failed_recipes"], ["socket"])
        self.assertEqual(self.task(store, status.run.id, "repair-1").state, TaskState.SKIPPED)
        self.assertTrue(any("intervention humaine requise" in item for item in self.messages))

    def test_missing_tool_is_environment_even_when_code_also_fails(self):
        missing = {"id": "tool", "expect": "success",
                   "command": ["sh", "-c", "definitely-not-a-tool-xyz"]}
        status, _, agents = self.run_program(
            ["VALUE = 2\nNAME = 'ok'\n"], recipes=(VALUE_RECIPE, missing),
        )
        self.assertEqual(agents.phases("repair"), [])
        stop = status.outcome["verification_repair"]["stop"]
        self.assertEqual(stop["cause"], "verification_environment")
        self.assertIn("tool_missing", stop["signals"])

    def test_unfunded_repair_is_not_started_half_way(self):
        # 2 candidats + juge + writer + 1 recette = 5 facturées sur 6 ;
        # un tour de réparation en exige 2 (writer + recette).
        status, store, agents = self.run_program(["VALUE = 2\nNAME = 'ok'\n", GOOD],
                                                 invocations=6, charged=True)
        self.assertEqual(agents.phases("repair"), [])
        stop = status.outcome["verification_repair"]["stop"]
        self.assertEqual(stop["reason"], "repair_budget_exhausted")
        self.assertEqual(self.task(store, status.run.id, "repair-1").state, TaskState.SKIPPED)

    # ------------------------------------------------------------ résilience

    def test_provider_failure_during_repair_falls_back_to_another_writer(self):
        status, store, agents = self.run_program(
            ["VALUE = 2\nNAME = 'ok'\n", "provider_fail", GOOD]
        )
        self.assertEqual(status.outcome["result"], "approved")
        self.assertEqual([call["profile"] for call in agents.phases("repair")],
                         ["writer-a", "writer-b"])
        repair = self.task(store, status.run.id, "repair-1")
        self.assertEqual(len(store.list_attempts(repair.id)), 2)
        repaired = self.snapshots(store, status.run.id)["repair-1"]
        self.assertEqual(repaired.metadata["profile_id"], "writer-b")
        self.assertEqual(repaired.metadata["writer_replaced"], "writer-a")

    def test_timeout_during_repair_is_retried_under_a_bound(self):
        status, store, agents = self.run_program(
            ["VALUE = 2\nNAME = 'ok'\n", "hang", GOOD], timeout=0.5,
        )
        self.assertEqual(status.outcome["result"], "approved")
        repair = self.task(store, status.run.id, "repair-1")
        self.assertEqual(len(store.list_attempts(repair.id)), 2)
        self.assertTrue(any(event.event_type == "writer.timed_out"
                            for event in store.list_events(status.run.id)))

    def test_repeated_agent_failure_stops_without_looping(self):
        status, store, agents = self.run_program(
            ["VALUE = 2\nNAME = 'ok'\n", "provider_fail", "provider_fail", GOOD]
        )
        repair = self.task(store, status.run.id, "repair-1")
        self.assertEqual(len(store.list_attempts(repair.id)), vrepair.REPAIR_AGENT_ATTEMPTS)
        self.assertEqual(len(agents.phases("repair")), vrepair.REPAIR_AGENT_ATTEMPTS)
        self.assertEqual(agents.writes, [GOOD])  # jamais consommé
        self.assertEqual(status.run.state, RunState.BLOCKED)
        stop = status.outcome["verification_repair"]["stop"]
        self.assertEqual(stop["reason"], "repair_agent_failed")

    # ------------------------------------------------------------ preuves

    def test_run_report_concludes_verified_after_a_repair(self):
        # Mission Mode lit cette conclusion : un run réparé et revérifié au vert
        # ne doit pas y apparaître comme non vérifié.
        from observability import build_run_report

        status, store, _ = self.run_program(["VALUE = 2\nNAME = 'ok'\n", GOOD])
        report = build_run_report(store, status.run.id)
        self.assertEqual(report["conclusion"]["result"]["status"], "verified")
        superseded = [row for row in report["verifications"] if row.get("superseded")]
        self.assertTrue(superseded)
        self.assertTrue(all(row["verdict"] == "failed" for row in superseded))

    def test_run_report_stays_not_verified_when_repairs_are_exhausted(self):
        from observability import build_run_report

        bad = "VALUE = 2\nNAME = 'ok'\n"
        status, store, _ = self.run_program([bad, bad, bad, bad])
        report = build_run_report(store, status.run.id)
        self.assertNotEqual(report["conclusion"]["result"]["status"], "verified")

    def test_repaired_artifact_provenance_and_verification_identity(self):
        status, store, _ = self.run_program(["VALUE = 2\nNAME = 'ok'\n", GOOD])
        snapshots = self.snapshots(store, status.run.id)
        original, repaired = snapshots["implement"], snapshots["repair-1"]
        self.assertEqual(repaired.metadata["repair_of_artifact_id"], original.id)
        bound = {item["artifact_id"] for item in repaired.metadata["input_artifacts"]}
        self.assertIn(original.id, bound)
        check = self.task(store, status.run.id, "verify-repair-1")
        for row in store.list_verifications(status.run.id):
            if row.task_id != check.id or row.kind is not VerificationKind.COMMAND:
                continue
            self.assertEqual(row.details["artifact_id"], repaired.id)
            self.assertEqual(row.details["artifact_sha256"], repaired.metadata["sha256"])
            self.assertEqual(row.details["producer_attempt_id"], repaired.attempt_id)
        self.assertNotEqual(original.metadata["sha256"], repaired.metadata["sha256"])
        # La première vérification rouge reste conservée, liée à l'original.
        first = self.task(store, status.run.id, "verify")
        red = [row for row in store.list_verifications(status.run.id)
               if row.task_id == first.id and row.kind is VerificationKind.COMMAND]
        self.assertEqual(red[0].details["artifact_id"], original.id)
        self.assertEqual(red[0].verdict.value, "failed")

    def test_outcomes_are_attributed_to_the_real_writer(self):
        status, store, _ = self.run_program(["VALUE = 2\nNAME = 'ok'\n", GOOD])
        events = {(item.artifact_id, item.profile_id): item
                  for item in extract_run_outcomes(store, status.run.id)
                  if item.role == "writer"}
        snapshots = self.snapshots(store, status.run.id)
        self.assertEqual(events[(snapshots["implement"].id, "writer-a")].result, "failure")
        self.assertEqual(events[(snapshots["repair-1"].id, "writer-a")].result, "success")

    def test_repair_by_another_profile_is_never_credited_as_solo_work(self):
        status, store, _ = self.run_program(
            ["VALUE = 2\nNAME = 'ok'\n", "provider_fail", GOOD]
        )
        snapshots = self.snapshots(store, status.run.id)
        events = [item for item in extract_run_outcomes(store, status.run.id)
                  if item.artifact_id == snapshots["repair-1"].id and item.role == "writer"]
        self.assertEqual([item.profile_id for item in events], ["writer-b"])
        self.assertEqual(events[0].result, "neutral")
        self.assertEqual(events[0].neutral_reason, "repaired_by_other_profile")


class ClassificationTests(unittest.TestCase):
    def failure(self, output, **details):
        return ({"recipe_id": "r", "reason": "unexpected_exit_code", "exit_code": 1,
                 "command": ["python", "-m", "pytest"], **details}, "failed", output)

    def test_code_failures_open_a_repair(self):
        for output in ("E   AssertionError: assert 2 == 3",
                       "ImportError: cannot import name 'parse' from 'app'",
                       "SyntaxError: invalid syntax",
                       "ModuleNotFoundError: No module named 'app.tw'",
                       "FAILED tests/test_x.py::test_y - assert False"):
            with self.subTest(output=output):
                self.assertTrue(vrepair.classify_failure([self.failure(output)]).repairable)
        self.assertTrue(vrepair.classify_failure(
            [self.failure("", exit_code=2)]).repairable)

    def test_environment_failures_never_open_a_repair(self):
        cases = (
            self.failure("PermissionError: [Errno 1] Operation not permitted"),
            self.failure("sh: foo: command not found", exit_code=127),
            self.failure("/usr/bin/python: No module named pytest"),
            self.failure("usage error", exit_code=4),
            self.failure("OPENAI_API_KEY secret is missing"),
            ({"recipe_id": "r", "reason": "environment_error"}, "inconclusive", "timed out"),
            ({"recipe_id": "r", "reason": "recipe_expect_missing", "exit_code": 0},
             "failed", ""),
        )
        for case in cases:
            with self.subTest(case=case):
                self.assertFalse(vrepair.classify_failure([case]).repairable)

    def test_tw_mixture_is_environment(self):
        # Le run TW mélangeait sockets refusés et assertions : corriger le code
        # ne rendrait jamais vertes les recettes bloquées par le sandbox.
        result = vrepair.classify_failure([
            self.failure("E   PermissionError: [Errno 1] Operation not permitted"),
            self.failure("E   AssertionError: assert False is True"),
        ])
        self.assertFalse(result.repairable)
        self.assertEqual(result.reason, "sandbox_denied")

    def test_excerpt_keeps_summary_and_errors_under_the_bound(self):
        output = "x\n" * 20_000 + "=== short test summary info ===\nFAILED t::a\nE   boom\n"
        excerpt = vrepair.failure_excerpt(output, 2_000)
        self.assertLessEqual(len(excerpt), 2_000)
        self.assertIn("FAILED t::a", excerpt)

    def test_repair_chain_is_bounded_and_activated_only_by_verification(self):
        tasks = vrepair.compile_verification_repairs(
            writer_task={"id": "implement", "kind": "writer", "objective": "o",
                         "profile": "w"},
            verify_task={"id": "verify", "recipes": [VALUE_RECIPE]},
            methodology="feature",
        )
        writers = [task for task in tasks if task["kind"] == "writer"]
        self.assertEqual(len(writers), vrepair.DEFAULT_REPAIR_ROUNDS)
        self.assertTrue(all(task["activation"]["when"] == "verification_failed"
                            for task in tasks))
        self.assertTrue(all(task["required"] is False for task in tasks))
        self.assertEqual([task["id"] for task in tasks][-1], "verify-repair-3")

    def test_same_writer_is_retried_when_no_other_is_admissible(self):
        class Store:
            def list_events(self, run_id):
                return [type("E", (), {"task_id": "t", "event_type": "writer.attempt_created",
                                       "payload": {"profile_id": "solo"}})()]

        task = type("T", (), {"id": "t", "run_id": "r", "metadata": {}})()
        seed = type("A", (), {"metadata": {"profile_id": "solo"}})()
        self.assertEqual(repair_writer_profile(Store(), task, seed, {"solo": {}}),
                         ("solo", None))


if __name__ == "__main__":
    unittest.main()
