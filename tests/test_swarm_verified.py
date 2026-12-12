"""Swarm vérifié : spécialistes, synthèse, vérification indépendante, réparation unique.

Le Swarm d'investigation décidé par le routeur passe par le pipeline multi-agents
existant (ProgramCoordinator, Governor, admission, `_final_verifier`,
`_repair_continuation`). Ces tests l'exécutent de bout en bout avec un fournisseur
scripté ; le compilateur, le coordinateur, le governor et le store sont réels.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import contextlib
import json
import unittest

from catalog import Catalog
from methodology import MethodologyCatalog
from models import RunState
from multi_agent import (
    BLOCKING_FINDING_FIELDS, BLOCKING_SEVERITY, REPAIR_REVIEW_ID, REPAIR_TASK_ID,
    SWARM_SYNTHESIS_CONTRACT, compile_multi_agent_tasks,
)
from playbooks import PlaybookCompileError, compile as compile_methodology
from routing import SwarmUnit, TaskPlan, TeamPlan
from runner import RunnerResult
from supermode import SuperMode

from tests.test_repair_continuation import ROOT, Crash, Harness

REQUEST = ("Analyse complète de ce paquet : sécurité, tests et performance. Liste chaque "
           "problème avec le fichier, la fonction et la preuve.")
UNITS = ("security", "tests", "performance")
PASSED = {"verdict": "passed", "findings": [], "evidence": ["app.py:1"]}


def blocking(statement="La synthèse affirme un défaut qu'aucun spécialiste n'établit."):
    finding = {"severity": BLOCKING_SEVERITY, "statement": statement}
    for field in BLOCKING_FINDING_FIELDS:
        finding[field] = f"{field} renseigné"
    return finding


FAILED = {"verdict": "failed", "findings": [blocking()], "evidence": ["app.py:1"]}
# Refus sans constat bloquant exploitable : rien à réparer.
FAILED_UNUSABLE = {"verdict": "failed", "findings": ["vague"], "evidence": []}


def swarm_plan(*, reviewer="judge", synthesizer="gamma", profiles=("alpha", "beta", "gamma")):
    units = tuple(
        SwarmUnit(unit, f"Inspect the requested scope for {unit} concerns",
                  ("read_workspace", "structured_output"), profiles[index % len(profiles)],
                  False)
        for index, unit in enumerate(UNITS)
    )
    return TaskPlan(
        task_type="investigation", complexity="high", risk="medium", topology="swarm",
        needs_write=False, playbooks=("figure-it-out",),
        team=TeamPlan(tuple(dict.fromkeys(profiles)), None, reviewer, None, synthesizer),
        capabilities=("read_workspace", "structured_output"), reason="test swarm",
        execution_status="supported", units=units, waves=(UNITS,),
    ).as_dict()


def swarm_spec(source, base, plan=None):
    decision = SuperMode(MethodologyCatalog(ROOT)).plan(
        REQUEST, explicit_methodology="figure-it-out", selection_source="explicit",
        topology_hint="swarm",
    )
    return compile_methodology(
        "figure-it-out", catalog=Catalog(ROOT), methodology_catalog=MethodologyCatalog(ROOT),
        decision_plan=decision.as_dict(), request=REQUEST, repository_path=str(source),
        base_commit=base, routing_plan=plan or swarm_plan(),
    ).program_spec


SYNTHESIS = {
    "findings": [{"statement": "requête SQL interpolée", "location": "app.py:1",
                  "specialists": ["security"], "evidence": ["app.py:1"]}],
    "evidence": ["app.py:1"], "unknowns": [],
    "specialist_coverage": [{"specialist_id": unit, "status": "used", "reason": "cité"}
                            for unit in UNITS],
    "summary": "un défaut établi",
}


class SwarmBackend:
    """Spécialistes, synthèse, réparation et reviews scriptés ; le reste est réel."""

    def __init__(self, *, reviews, repair=SYNTHESIS, crash_on=(), fail_units=()):
        self.reviews = list(reviews)
        self.repair = repair
        self.crash_on = set(crash_on)
        self.fail_units = set(fail_units)
        self.crashed = set()
        self.calls = []

    def describe(self, selected_profile):
        return {"adapter": selected_profile["adapter"], "cli_version": "test"}

    @staticmethod
    def _request(prompt):
        raw = prompt.split("REFERENCE REQUEST\n", 1)[1]
        return json.loads(raw.split("\n\nMETHODOLOGY BINDING", 1)[0])

    def start(self, invocation, context):
        request = self._request(invocation.prompt)
        role = request["role"]
        self.calls.append({"role": role, "profile": invocation.profile["id"],
                           "request": request})
        if role in self.crash_on and role not in self.crashed:
            self.crashed.add(role)
            raise Crash(f"crash simulé pendant {role}")
        if role == "investigator":
            unit = next(item for item in UNITS
                        if item in request["assigned_responsibility"])
            if unit in self.fail_units:
                return {"failed": "worker_crash"}
            output = {"findings": [f"constat {unit}"], "evidence": ["app.py:1"], "unknowns": []}
        elif role == "swarm_synthesizer":
            output = {field: SYNTHESIS.get(field, []) for field in request["output_contract"]}
        elif role == "repair_producer":
            output = self.repair
        elif role == "final_verifier":
            output = self.reviews.pop(0) if self.reviews else PASSED
        else:
            raise AssertionError(f"rôle inattendu : {role}")
        return {"output": json.dumps(output, ensure_ascii=False)}

    def poll(self, handle):
        if "failed" in handle:
            return RunnerResult("failed", None, 1, handle["failed"], None, {})
        return RunnerResult("completed", handle["output"], 0, None, None, {})

    def stop(self, handle, force=False):
        return RunnerResult("failed", None, -15, "stopped", None, {})

    def roles(self):
        return [call["role"] for call in self.calls]

    def profile_of(self, role):
        return [call["profile"] for call in self.calls if call["role"] == role]


class SwarmHarness(Harness):
    def __init__(self, backend, *, budget=None, plan=None):
        super().__init__(backend, budget=budget)
        self.spec = swarm_spec(self.source, self.base, plan)

    def outcome(self):
        return self.coordinator().outcome(self.run_id)

    def reserved(self):
        return self.runner.governor.connection().execute(
            "SELECT COUNT(*) FROM reservations WHERE state != 'voided'").fetchone()[0] \
            if hasattr(self.runner.governor, "connection") else None


def harness(test, backend, **options):
    item = SwarmHarness(backend, **options)
    test.addCleanup(item.close)
    return item


class CompilationTests(unittest.TestCase):
    def test_swarm_compiles_specialists_synthesis_verifier_and_one_repair(self):
        compiled = compile_multi_agent_tasks(
            "figure-it-out", request=REQUEST, repository_path="/tmp/x", routing_plan=swarm_plan())
        by_id = {task["id"]: task for task in compiled.tasks}
        specialists = [f"specialist-{unit}" for unit in UNITS]
        self.assertEqual(list(by_id), [*specialists, "synthesize", "final-verification",
                                       REPAIR_TASK_ID, REPAIR_REVIEW_ID])
        for task_id in specialists:
            self.assertEqual(by_id[task_id]["multi_agent"]["role"], "investigator")
            self.assertLessEqual(set(by_id[task_id]["required_capabilities"]),
                                 {"read_workspace", "structured_output"})
        self.assertEqual(by_id["synthesize"]["depends_on"], specialists)
        self.assertEqual(set(by_id["synthesize"]["multi_agent"]["output_contract"]),
                         set(SWARM_SYNTHESIS_CONTRACT))
        verifier = by_id["final-verification"]
        self.assertEqual(verifier["multi_agent"]["role"], "final_verifier")
        self.assertEqual(verifier["multi_agent"]["reviewed_task"], "synthesize")
        self.assertIn("review", verifier["required_capabilities"])
        self.assertEqual(verifier["profile"], "judge")
        self.assertNotEqual(verifier["profile"], by_id["synthesize"]["profile"])
        self.assertEqual(by_id[REPAIR_TASK_ID]["activation"]["when"], "review_rejected")
        self.assertEqual(by_id[REPAIR_REVIEW_ID]["profile"], "judge")
        self.assertTrue(compiled.topology["swarm_executed"])
        self.assertEqual(compiled.topology["repair_continuation"]["maximum_repairs"], 1)

    def test_no_reviewer_means_no_launch(self):
        with self.assertRaises((ValueError, PlaybookCompileError)):
            compile_multi_agent_tasks("figure-it-out", request=REQUEST, repository_path="/tmp/x",
                                      routing_plan=swarm_plan(reviewer=None))

    def test_a_verifier_never_reviews_its_own_synthesis(self):
        # Un seul profil : la synthèse ne peut pas quitter le relecteur.
        with self.assertRaises((ValueError, PlaybookCompileError)):
            compile_multi_agent_tasks(
                "figure-it-out", request=REQUEST, repository_path="/tmp/x",
                routing_plan=swarm_plan(reviewer="gamma", synthesizer="gamma",
                                        profiles=("gamma",)))

    def test_same_reviewer_and_synthesizer_moves_the_synthesis_elsewhere(self):
        compiled = compile_multi_agent_tasks(
            "figure-it-out", request=REQUEST, repository_path="/tmp/x",
            routing_plan=swarm_plan(reviewer="gamma", synthesizer="gamma"))
        by_id = {task["id"]: task for task in compiled.tasks}
        self.assertEqual(by_id["final-verification"]["profile"], "gamma")
        self.assertNotEqual(by_id["synthesize"]["profile"], "gamma")

    def test_solo_figure_it_out_is_unchanged(self):
        plan = swarm_plan()
        plan.update(topology="solo", units=[], waves=[])
        with self.assertRaises(ValueError):
            compile_multi_agent_tasks("figure-it-out", request=REQUEST, repository_path="/tmp/x",
                                      routing_plan=plan)


class ExecutionTests(unittest.TestCase):
    def test_correct_synthesis_is_verified_then_approved(self):
        run = harness(self, SwarmBackend(reviews=[PASSED]))
        status = run.start()
        self.assertEqual(status.run.state, RunState.FINISHED)
        self.assertEqual(sorted(run.backend.roles()), sorted(
            ["investigator"] * 3 + ["swarm_synthesizer", "final_verifier"]))
        self.assertNotIn(run.backend.profile_of("swarm_synthesizer")[0],
                         run.backend.profile_of("final_verifier"))
        outcome = run.outcome()
        self.assertEqual(outcome["result"], "approved")
        self.assertEqual(outcome["verification"], "passed")

    def test_specialists_run_in_parallel_before_the_synthesis(self):
        run = harness(self, SwarmBackend(reviews=[PASSED]))
        run.start()
        roles = run.backend.roles()
        self.assertEqual(roles[:3], ["investigator"] * 3)
        synthesis = run.backend.calls[3]["request"]
        upstream = json.dumps(synthesis.get("upstream_artifacts_untrusted_data", []))
        for unit in UNITS:
            self.assertIn(f"constat {unit}", upstream)

    def test_wrong_synthesis_with_no_usable_finding_is_blocked(self):
        run = harness(self, SwarmBackend(reviews=[FAILED_UNUSABLE]))
        run.start()
        self.assertNotIn("repair_producer", run.backend.roles())
        self.assertEqual(run.outcome()["result"], "not_approved")

    def test_correct_repair_is_verified_again_then_approved(self):
        run = harness(self, SwarmBackend(reviews=[FAILED, PASSED]))
        run.start()
        self.assertEqual(run.backend.roles().count("repair_producer"), 1)
        self.assertEqual(run.backend.roles().count("final_verifier"), 2)
        outcome = run.outcome()
        self.assertEqual(outcome["result"], "approved")
        self.assertEqual(run.conclusion()["review_task"], REPAIR_REVIEW_ID)

    def test_incorrect_repair_stays_blocked_and_is_never_repaired_twice(self):
        run = harness(self, SwarmBackend(reviews=[FAILED, FAILED]))
        run.start()
        self.assertEqual(run.backend.roles().count("repair_producer"), 1)
        self.assertEqual(run.outcome()["result"], "not_approved")

    def test_a_missing_required_specialist_is_never_approved(self):
        run = harness(self, SwarmBackend(reviews=[PASSED], fail_units={"security"}))
        run.start()
        self.assertNotEqual(run.outcome()["result"], "approved")

    def test_budget_without_room_for_repair_never_reports_ready(self):
        # 5 appels : spécialistes, synthèse, vérification ; la réparation n'est pas financée.
        run = harness(self, SwarmBackend(reviews=[FAILED, PASSED]), budget=5)
        run.start()
        self.assertNotIn("repair_producer", run.backend.roles())
        self.assertEqual(run.outcome()["result"], "not_approved")

    def test_budget_too_small_for_every_axis_refuses_before_any_call(self):
        # 4 appels ne couvrent pas 3 spécialistes + synthèse + vérification : aucun
        # axe obligatoire n'est retiré pour faire tenir le run, il est refusé.
        from program import ProgramDefinitionError

        run = harness(self, SwarmBackend(reviews=[PASSED]), budget=4)
        with self.assertRaises(ProgramDefinitionError) as refused:
            run.start()
        self.assertIn("insufficient_resources", str(refused.exception))
        self.assertEqual(run.backend.calls, [])

    def test_crash_during_synthesis_resumes_without_paying_the_specialists_twice(self):
        run = harness(self, SwarmBackend(reviews=[PASSED], crash_on=("swarm_synthesizer",)))
        with self.assertRaises(Crash):
            run.start()
        run.run_id = run.store.connection.execute(
            "SELECT id FROM runs ORDER BY created_at").fetchone()["id"]
        resumed_backend = SwarmBackend(reviews=[PASSED])
        resumed = run.coordinator(resumed_backend).resume(run.run_id)
        self.assertEqual(resumed.run.state, RunState.FINISHED)
        self.assertNotIn("investigator", resumed_backend.roles())
        self.assertEqual(run.outcome()["result"], "approved")

    def test_cancel_after_a_crash_never_resumes_nor_approves(self):
        run = harness(self, SwarmBackend(reviews=[PASSED], crash_on=("swarm_synthesizer",)))
        with self.assertRaises(Crash):
            run.start()
        run.run_id = run.store.connection.execute(
            "SELECT id FROM runs ORDER BY created_at").fetchone()["id"]
        cancelled = run.coordinator(SwarmBackend(reviews=[PASSED])).cancel(run.run_id)
        self.assertIn(cancelled.run.state, {RunState.CANCELLED, RunState.BLOCKED})
        later = SwarmBackend(reviews=[PASSED])
        with contextlib.suppress(Exception):
            run.coordinator(later).resume(run.run_id)
        self.assertEqual(later.calls, [])
        self.assertNotEqual(run.outcome()["result"], "approved")


if __name__ == "__main__":
    unittest.main()
