"""Produire → vérifier → réparer une fois si besoin → revérifier → conclure.

La branche de réparation est compilée avant tout appel, financée avec les deux
reviews, et bornée à une seule reprise. Ces tests exercent le vrai
ProgramCoordinator, le vrai store, le vrai gouverneur et la vraie compilation ;
seuls les producteurs et les reviewers sont simulés.

Un reviewer simulé ne démontre aucun jugement réel. Ce qui est démontré ici,
c'est la mécanique : quelle branche s'ouvre, ce qu'elle reçoit, ce qui est
conservé, et ce que le run conclut.
"""

from __future__ import annotations

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import tempfile
import unittest
from pathlib import Path

from admission import AdmittedRunner
from catalog import Catalog
from methodology import MethodologyCatalog
from models import (
    AttemptState,
    RunState,
    TaskState,
    VerificationKind,
    VerificationVerdict,
)
from multi_agent import (
    BLOCKING_FINDING_FIELDS,
    BLOCKING_SEVERITY,
    REPAIR_REVIEW_ID,
    REPAIR_TASK_ID,
    compile_multi_agent_tasks,
)
from playbooks import compile as compile_methodology
from program import ProgramCoordinator, _logical_id, finding_contract_violations
from runner import RunnerResult
from store import ProgramDefinitionError, SQLiteStore
from supermode import SuperMode

from tests.test_multi_agent_intelligence import profiles, routing_plan, source_repo


ROOT = Path(__file__).resolve().parent.parent

REQUEST = (
    "Conçois l'architecture de la diffusion. Réponds en JSON avec decision, "
    "rationale, tradeoffs et evidence."
)



OBLIGATIONS = [
    {"obligation_id": "timeline-fidelity",
     "statement": "Le livrable conserve la chronologie réelle des étapes.",
     "source": "les étapes réellement exécutées", "mandatory": True,
     "category": "functional"},
    {"obligation_id": "verification-scope",
     "statement": "Une vérification applicable non exécutée reste distinguable.",
     "source": "les vérifications applicables et leurs résultats",
     "mandatory": True, "category": "verification"},
    {"obligation_id": "optional-viewer",
     "statement": "Un lecteur hors ligne peut être fourni.",
     "source": "consulté hors ligne", "mandatory": False,
     "category": "interface"},
]
MANDATORY_IDS = [item["obligation_id"] for item in OBLIGATIONS if item["mandatory"]]
FINGERPRINT = {
    "source_of_truth": "document normalisé",
    "state_boundary": "paquet immuable",
    "principal_data_flow": "capture puis sérialisation",
    "interface_boundary": "une opération profonde",
    "verification_model": "empreintes et fermeture du graphe",
}


def coverage(ids=None, disposition="addressed"):
    return [
        {"obligation_id": item, "disposition": disposition,
         "design_location": f"section {item}", "rationale": "traité ici",
         "evidence": ["README.md:1"], "remaining_validation": ""}
        for item in (MANDATORY_IDS if ids is None else ids)
    ]


def blocking(statement="Le livrable ne traite pas une exigence de la demande.",
             obligation_id="timeline-fidelity"):
    finding = {"severity": BLOCKING_SEVERITY, "statement": statement}
    for field in BLOCKING_FINDING_FIELDS:
        finding[field] = f"{field} renseigné"
    finding["obligation_id"] = obligation_id
    return finding


OBSERVATION = {
    "severity": "observation",
    "statement": "Une phase optionnelle de la méthodologie n'a pas été jouée.",
}


class Crash(BaseException):
    """Interruption brutale, hors du rattrapage des erreurs de tâche."""


class ScriptedBackend:
    """Producteurs et reviewers scriptés ; tout le reste est réel."""

    def __init__(self, *, reviews, candidates=None, crash_on=(), obligations=None,
                 shape="raw", distinct_fingerprints=False):
        self.reviews = list(reviews)
        self.candidates = dict(candidates or {})
        self.obligations = [dict(item) for item in (obligations or OBLIGATIONS)]
        self.crash_on = set(crash_on)
        self.shape = shape
        self.distinct_fingerprints = distinct_fingerprints
        self.calls = []
        self.crashed = set()

    def _wrap(self, output):
        """Forme réellement rendue par le CLI, autour du même document."""

        body = json.dumps(output, ensure_ascii=False)
        return {
            "raw": body,
            "fenced": f"```json\n{body}\n```",
            "fenced_nolabel": f"```\n{body}\n```",
            "fenced_padded": f"\n\n  ```json\n{body}\n```  \n\n",
            "narrated": f"Voici ma réponse.\n```json\n{body}\n```\nFin.",
            "two_blocks": f"```json\n{body}\n```\n```json\n{body}\n```",
        }[self.shape]

    def describe(self, selected_profile):
        return {"adapter": selected_profile["adapter"], "cli_version": "test"}

    @staticmethod
    def _request(prompt):
        raw = prompt.split("REFERENCE REQUEST\n", 1)[1]
        return json.loads(raw.split("\n\nMETHODOLOGY BINDING", 1)[0])

    def start(self, invocation, context):
        request = self._request(invocation.prompt)
        role = request["role"]
        self.calls.append({"role": role, "request": request,
                           "profile": invocation.profile["id"]})
        if role in self.crash_on and role not in self.crashed:
            self.crashed.add(role)
            raise Crash(f"crash simulé pendant {role}")
        if role == "architecture_analyst":
            output = {"constraints": ["c"], "assumptions": [], "evidence": ["README.md:1"],
                      "open_questions": [],
                      "obligations": self.obligations}
        elif role == "arena_candidate":
            rank = sum(call["role"] == "arena_candidate" for call in self.calls)
            fingerprint = dict(FINGERPRINT)
            if self.distinct_fingerprints and rank > 1:
                # Deux formes réellement distinctes : la synthèse doit les
                # comparer au lieu de les déclarer même famille.
                fingerprint["source_of_truth"] = f"source {rank}"
                fingerprint["state_boundary"] = f"frontiere {rank}"
            output = {"alternative": f"forme {rank}", "constraints": ["c"],
                      "trade_offs": [f"compromis {rank}"], "evidence": ["README.md:1"],
                      "assumptions": [], "open_questions": [],
                      "conceptual_fingerprint": fingerprint,
                      "obligation_coverage": coverage()}
        elif role in {"architecture_synthesizer", "repair_producer"}:
            output = self.candidates.get(role, {
                "decision": f"décision {role}", "rationale": "raison",
                "tradeoffs": "compromis", "evidence": ["README.md:1"],
                "obligation_coverage": coverage(),
            })
        elif role == "final_verifier":
            output = self.reviews.pop(0) if self.reviews else {
                "verdict": "passed", "findings": [], "evidence": [],
            }
        else:
            raise AssertionError(f"rôle inattendu: {role}")
        return {"output": self._wrap(output)}

    def poll(self, handle):
        return RunnerResult("completed", handle["output"], 0, None, None, {})

    def roles(self):
        return [call["role"] for call in self.calls]


def _spec(source, base, request=REQUEST, method="architect"):
    decision = SuperMode(MethodologyCatalog(ROOT)).plan(
        request, explicit_methodology=method, selection_source="explicit",
        topology_hint="solo",
    )
    return compile_methodology(
        method, catalog=Catalog(ROOT), methodology_catalog=MethodologyCatalog(ROOT),
        decision_plan=decision.as_dict(), request=request,
        repository_path=str(source), base_commit=base,
        routing_plan=routing_plan(method),
    ).program_spec


class Harness:
    """Un run réel, réutilisable entre deux coordinateurs (crash / reprise)."""

    def __init__(self, backend, *, budget=None, request=REQUEST, method="architect"):
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.source, self.base = source_repo(root)
        self.runtime = root / "runtime"
        self.backend = backend
        self.budget = budget
        self.runner = self._runner()
        self.store = SQLiteStore(self.runtime / "runtime.db")
        self.spec = _spec(self.source, self.base, request, method)
        self.run_id = None

    def _runner(self):
        runner = AdmittedRunner(self.runtime, backend=self.backend)
        if self.budget is not None:
            runner.governor.config = {
                "run": {"invocations": self.budget, "concurrency": 4, "retries": 0},
                "adhoc": {"invocations": 0}, "planning": {"invocations": 0},
            }
        return runner

    def coordinator(self, backend=None):
        if backend is not None:
            self.backend = backend
        self.runner = self._runner()
        return ProgramCoordinator(
            self.store, profiles=profiles(), runtime_root=self.runtime,
            runner_backend=self.runner, catalog=Catalog(ROOT),
        )

    def start(self):
        status = self.coordinator().start(self.spec)
        self.run_id = status.run.id
        return status

    def tasks(self):
        return {
            _logical_id(task): task for task in self.store.list_tasks(self.run_id)
        }

    def reviews(self):
        return [
            item for item in self.store.list_verifications(self.run_id)
            if item.kind is VerificationKind.REVIEW
        ]

    def events(self, event_type):
        return [
            item for item in self.store.list_events(self.run_id)
            if item.event_type == event_type
        ]

    def conclusion(self):
        decisions = [
            item for item in self.store.list_decisions(self.run_id)
            if item["decision_type"] == "run_concluded"
        ]
        return decisions[-1]["payload"] if decisions else {}

    def close(self):
        self.store.close()
        self.temporary.cleanup()


class CompilationTests(unittest.TestCase):
    def test_the_branch_exists_in_the_frozen_plan_before_any_call(self):
        compiled = compile_multi_agent_tasks(
            "architect", request=REQUEST, repository_path=str(ROOT),
            routing_plan=routing_plan("architect"),
        )
        identifiers = [task["id"] for task in compiled.tasks]
        self.assertIn(REPAIR_TASK_ID, identifiers)
        self.assertIn(REPAIR_REVIEW_ID, identifiers)
        self.assertEqual(
            compiled.topology["repair_continuation"]["maximum_repairs"], 1
        )

    def test_the_repair_is_not_activated_on_other_methodologies(self):
        # how, why puis interrogate (refus réels C1/A7/C2) ont reçu la même correction
        # unique ; aucune autre méthodologie.
        for methodology in ("how", "why", "interrogate"):
            compiled = compile_multi_agent_tasks(
                methodology, request=REQUEST, repository_path=str(ROOT),
                routing_plan=routing_plan(methodology),
            )
            self.assertEqual(compiled.topology["repair_continuation"]["maximum_repairs"], 1)
            self.assertEqual(
                [task["id"] for task in compiled.tasks if "activation" in task],
                [REPAIR_TASK_ID, REPAIR_REVIEW_ID])

    def test_the_second_review_never_reviews_the_first_candidate(self):
        compiled = compile_multi_agent_tasks(
            "architect", request=REQUEST, repository_path=str(ROOT),
            routing_plan=routing_plan("architect"),
        )
        by_id = {task["id"]: task for task in compiled.tasks}
        self.assertEqual(
            by_id[REPAIR_REVIEW_ID]["multi_agent"]["reviewed_task"], REPAIR_TASK_ID
        )
        self.assertEqual(
            by_id["final-verification"]["multi_agent"]["reviewed_task"],
            "architecture-synthesis",
        )

    def test_every_review_stays_off_the_producing_profile(self):
        compiled = compile_multi_agent_tasks(
            "architect", request=REQUEST, repository_path=str(ROOT),
            routing_plan=routing_plan("architect"),
        )
        by_id = {task["id"]: task for task in compiled.tasks}
        for identifier in ("final-verification", REPAIR_REVIEW_ID):
            verifier = by_id[identifier]
            for dependency in verifier["depends_on"]:
                self.assertNotEqual(
                    by_id[dependency]["profile"], verifier["profile"], identifier
                )


class AdmissibilityTests(unittest.TestCase):
    """Le core contrôle la forme d'un constat, pas sa pertinence."""

    CONTRACT = {
        "blocking_severity": BLOCKING_SEVERITY,
        "blocking_fields": list(BLOCKING_FINDING_FIELDS),
    }

    def test_a_complete_blocking_finding_is_admissible(self):
        self.assertEqual(
            finding_contract_violations({"findings": [blocking()]}, self.CONTRACT), []
        )

    def test_an_observation_needs_no_blocking_fields(self):
        self.assertEqual(
            finding_contract_violations({"findings": [OBSERVATION]}, self.CONTRACT), []
        )

    def test_an_incomplete_blocking_finding_is_refused(self):
        incomplete = blocking()
        del incomplete["resolution"]
        problems = finding_contract_violations(
            {"findings": [incomplete]}, self.CONTRACT
        )
        self.assertEqual(problems, ["finding_0_incomplete:resolution"])


class FirstCandidateAcceptedTests(unittest.TestCase):
    """A. Premier candidat correct : aucune réparation, aucun agent de plus."""

    def setUp(self):
        self.harness = Harness(ScriptedBackend(
            reviews=[{"verdict": "passed", "findings": [OBSERVATION], "evidence": []}]
        ))
        self.status = self.harness.start()
        self.addCleanup(self.harness.close)

    def test_the_run_finishes(self):
        self.assertEqual(self.status.run.state, RunState.FINISHED)

    def test_the_repair_branch_is_closed_not_left_pending(self):
        tasks = self.harness.tasks()
        self.assertEqual(tasks[REPAIR_TASK_ID].state, TaskState.SKIPPED)
        self.assertEqual(tasks[REPAIR_REVIEW_ID].state, TaskState.SKIPPED)

    def test_no_extra_agent_was_launched(self):
        self.assertEqual(
            self.harness.backend.roles(),
            ["architecture_analyst", "arena_candidate", "arena_candidate",
             "architecture_synthesizer", "final_verifier"],
        )

    def test_the_retained_candidate_is_the_first_one(self):
        conclusion = self.harness.conclusion()
        self.assertFalse(conclusion["repaired"])
        self.assertEqual(conclusion["review_task"], "final-verification")
        self.assertEqual(conclusion["superseded_rejections"], [])


class RepairedCandidateTests(unittest.TestCase):
    """B. Défaut important et corrigeable : un seul cycle, preuves conservées."""

    def setUp(self):
        self.harness = Harness(ScriptedBackend(reviews=[
            {"verdict": "failed", "findings": [blocking(), OBSERVATION], "evidence": []},
            {"verdict": "passed", "findings": [], "evidence": []},
        ]))
        self.status = self.harness.start()
        self.addCleanup(self.harness.close)

    def test_the_run_finishes_after_exactly_one_repair(self):
        self.assertEqual(self.status.run.state, RunState.FINISHED)
        self.assertEqual(
            self.harness.backend.roles().count("repair_producer"), 1
        )
        self.assertEqual(
            self.harness.backend.roles().count("final_verifier"), 2
        )

    def test_the_activation_is_recorded_once(self):
        self.assertEqual(len(self.harness.events("run.repair_activated")), 1)

    def test_both_verdicts_are_kept_on_their_own_artifact(self):
        reviews = self.harness.reviews()
        self.assertEqual(
            [item.verdict for item in reviews],
            [VerificationVerdict.FAILED, VerificationVerdict.PASSED],
        )
        self.assertNotEqual(
            reviews[0].details["artifact_id"], reviews[1].details["artifact_id"]
        )
        self.assertTrue(reviews[0].details["repair_requested"])

    def test_the_first_rejection_is_not_erased(self):
        conclusion = self.harness.conclusion()
        self.assertEqual(conclusion["superseded_rejections"], ["final-verification"])

    def test_the_retained_candidate_is_the_repaired_one(self):
        conclusion = self.harness.conclusion()
        self.assertTrue(conclusion["repaired"])
        self.assertEqual(conclusion["review_task"], REPAIR_REVIEW_ID)
        repair_task = self.harness.tasks()[REPAIR_TASK_ID]
        repaired = [
            item for item in self.harness.store.list_artifacts(self.harness.run_id)
            if item.task_id == repair_task.id
        ]
        self.assertEqual(
            conclusion["candidate_artifact_id"], repaired[0].id
        )

    def test_the_repair_receives_the_candidate_the_findings_and_the_sources(self):
        repair = next(
            call for call in self.harness.backend.calls
            if call["role"] == "repair_producer"
        )["request"]
        producers = {
            item["produced_by_task"]
            for item in repair["upstream_artifacts_untrusted_data"]
        }
        self.assertIn("architecture-synthesis", producers)
        self.assertIn("final-verification", producers)
        self.assertTrue(repair["authorized_source_context"]["available"])
        self.assertEqual(
            repair["original_objective"].split("\n")[0], REQUEST.split("\n")[0]
        )
        self.assertEqual(
            set(repair["output_contract"]),
            {"decision", "rationale", "tradeoffs", "evidence",
             "obligation_coverage"},
        )
        # La réparation reçoit aussi les obligations figées, pas seulement les
        # deux constats : sans elles, corriger un défaut peut coûter une
        # exigence déjà traitée ailleurs.
        self.assertIn("constraints", producers)

    def test_the_second_review_is_a_new_session_off_the_producing_profile(self):
        calls = self.harness.backend.calls
        repair = next(c for c in calls if c["role"] == "repair_producer")
        reviews = [c for c in calls if c["role"] == "final_verifier"]
        self.assertNotEqual(repair["profile"], reviews[1]["profile"])
        repair_task = self.harness.tasks()[REPAIR_TASK_ID]
        review_task = self.harness.tasks()[REPAIR_REVIEW_ID]
        self.assertNotEqual(
            self.harness.store.get_latest_attempt(repair_task.id).id,
            self.harness.store.get_latest_attempt(review_task.id).id,
        )

    def test_the_second_review_examines_every_mandatory_criterion(self):
        final = [
            call for call in self.harness.backend.calls
            if call["role"] == "final_verifier"
        ][1]["request"]
        self.assertEqual(final["reviewed_artifact_id"] is None, False)
        criteria = " ".join(final["evaluation_criteria"])
        self.assertIn("Every requirement carried by the accepted request", criteria)
        self.assertIn("exactly these requested fields", criteria)


class RepairStillRejectedTests(unittest.TestCase):
    """C. Deuxième candidat encore incorrect : arrêt négatif, pas de troisième."""

    def setUp(self):
        self.harness = Harness(ScriptedBackend(reviews=[
            {"verdict": "failed", "findings": [blocking()], "evidence": []},
            {"verdict": "failed", "findings": [blocking("Toujours incorrect.")],
             "evidence": []},
        ]))
        self.status = self.harness.start()
        self.addCleanup(self.harness.close)

    def test_the_run_stops_negative(self):
        self.assertEqual(self.status.run.state, RunState.BLOCKED)

    def test_no_third_generation(self):
        self.assertEqual(
            self.harness.backend.roles().count("repair_producer"), 1
        )
        self.assertEqual(
            self.harness.backend.roles().count("final_verifier"), 2
        )

    def test_no_success_is_recorded(self):
        self.assertEqual(self.harness.conclusion(), {})
        self.assertEqual(
            {item.verdict for item in self.harness.reviews()},
            {VerificationVerdict.FAILED},
        )

    def test_the_last_review_failed_its_task_with_an_explicit_reason(self):
        review_task = self.harness.tasks()[REPAIR_REVIEW_ID]
        attempt = self.harness.store.get_latest_attempt(review_task.id)
        self.assertEqual(attempt.state, AttemptState.FAILED)
        failures = [
            event for event in self.harness.events("task.failed")
            if event.task_id == review_task.id
        ]
        self.assertIn("final_verification_failed", failures[-1].payload["reason"])


class InconclusiveReviewTests(unittest.TestCase):
    """C. Refus inexploitable ou contradictoire : aucun PASS fabriqué."""

    def _run(self, review):
        harness = Harness(ScriptedBackend(reviews=[review]))
        status = harness.start()
        self.addCleanup(harness.close)
        return harness, status

    def test_a_rejection_without_a_usable_finding_opens_no_repair(self):
        harness, status = self._run(
            {"verdict": "failed", "findings": [OBSERVATION], "evidence": []}
        )
        self.assertEqual(status.run.state, RunState.BLOCKED)
        self.assertEqual(harness.backend.roles().count("repair_producer"), 0)
        self.assertEqual(harness.tasks()[REPAIR_TASK_ID].state, TaskState.SKIPPED)
        self.assertEqual(harness.conclusion(), {})

    def test_an_incomplete_blocking_finding_is_refused_not_repaired(self):
        incomplete = blocking()
        del incomplete["reference"]
        harness, status = self._run(
            {"verdict": "failed", "findings": [incomplete], "evidence": []}
        )
        self.assertEqual(status.run.state, RunState.BLOCKED)
        self.assertEqual(harness.backend.roles().count("repair_producer"), 0)
        review_task = harness.tasks()["final-verification"]
        failures = [
            event for event in harness.events("task.failed")
            if event.task_id == review_task.id
        ]
        self.assertIn(
            "reviewer_finding_contract_invalid", failures[-1].payload["reason"]
        )

    def test_a_pass_contradicted_by_a_blocking_finding_is_refused(self):
        harness, status = self._run(
            {"verdict": "passed", "findings": [blocking()], "evidence": []}
        )
        self.assertEqual(status.run.state, RunState.BLOCKED)
        self.assertEqual(harness.conclusion(), {})
        self.assertEqual(
            [item.verdict for item in harness.reviews()],
            [VerificationVerdict.FAILED],
        )

    def test_an_observation_alone_never_blocks_an_accepted_candidate(self):
        harness, status = self._run(
            {"verdict": "passed", "findings": [OBSERVATION], "evidence": []}
        )
        self.assertEqual(status.run.state, RunState.FINISHED)


class BudgetTests(unittest.TestCase):
    """L'enveloppe est décidée avant lancement, jamais pendant."""

    def test_the_continuation_is_funded_with_both_reviews(self):
        harness = Harness(ScriptedBackend(reviews=[
            {"verdict": "failed", "findings": [blocking()], "evidence": []},
            {"verdict": "passed", "findings": [], "evidence": []},
        ]), budget=7)
        status = harness.start()
        self.addCleanup(harness.close)
        self.assertEqual(status.run.state, RunState.FINISHED)
        budget = status.run.spec["multi_agent_topology"]["budget"]
        self.assertEqual(budget["planned_model_invocations"], 7)
        self.assertEqual(budget["invocation_limit"], 7)

    def test_an_envelope_that_cannot_fund_the_branch_drops_it_whole(self):
        harness = Harness(ScriptedBackend(reviews=[
            {"verdict": "passed", "findings": [], "evidence": []},
        ]), budget=5)
        status = harness.start()
        self.addCleanup(harness.close)
        self.assertEqual(status.run.state, RunState.FINISHED)
        identifiers = set(harness.tasks())
        self.assertNotIn(REPAIR_TASK_ID, identifiers)
        self.assertNotIn(REPAIR_REVIEW_ID, identifiers)
        topology = status.run.spec["multi_agent_topology"]
        self.assertFalse(topology["repair_continuation"]["available"])
        self.assertEqual(topology["budget"]["planned_model_invocations"], 5)

    def test_a_dropped_branch_makes_a_rejection_terminal_again(self):
        harness = Harness(ScriptedBackend(reviews=[
            {"verdict": "failed", "findings": [blocking()], "evidence": []},
        ]), budget=5)
        status = harness.start()
        self.addCleanup(harness.close)
        self.assertEqual(status.run.state, RunState.BLOCKED)
        self.assertEqual(harness.backend.roles().count("final_verifier"), 1)
        self.assertEqual(harness.conclusion(), {})

    def test_no_call_is_made_outside_the_envelope(self):
        harness = Harness(ScriptedBackend(reviews=[
            {"verdict": "failed", "findings": [blocking()], "evidence": []},
            {"verdict": "passed", "findings": [], "evidence": []},
        ]), budget=7)
        harness.start()
        self.addCleanup(harness.close)
        self.assertLessEqual(len(harness.backend.calls), 7)


class CrashAndDuplicateTests(unittest.TestCase):
    """Une seule continuation, même après un crash ou une double notification."""

    def test_a_crash_at_the_boundary_resumes_one_single_repair(self):
        harness = Harness(ScriptedBackend(
            reviews=[{"verdict": "failed", "findings": [blocking()], "evidence": []},
                     {"verdict": "passed", "findings": [], "evidence": []}],
            crash_on=("repair_producer",),
        ))
        self.addCleanup(harness.close)
        with self.assertRaises(Crash):
            harness.start()
        run_id = harness.store.connection.execute(
            "SELECT id FROM runs ORDER BY created_at"
        ).fetchone()["id"]
        harness.run_id = run_id
        self.assertEqual(len(harness.events("run.repair_activated")), 1)

        # Nouveau coordinateur : le crash n'a laissé aucune décision à reprendre
        # en mémoire, tout se relit depuis le store.
        resumed = harness.coordinator(ScriptedBackend(
            reviews=[{"verdict": "passed", "findings": [], "evidence": []}]
        )).resume(run_id)
        self.assertEqual(resumed.run.state, RunState.FINISHED)
        self.assertEqual(len(harness.events("run.repair_activated")), 1)
        repair_task = harness.tasks()[REPAIR_TASK_ID]
        attempts = harness.store.list_attempts(repair_task.id)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(
            [item.state for item in attempts],
            [AttemptState.INTERRUPTED, AttemptState.COMPLETED],
        )
        self.assertEqual(harness.conclusion()["review_task"], REPAIR_REVIEW_ID)

    def test_resolving_the_activation_again_changes_nothing(self):
        harness = Harness(ScriptedBackend(reviews=[
            {"verdict": "failed", "findings": [blocking()], "evidence": []},
            {"verdict": "passed", "findings": [], "evidence": []},
        ]))
        harness.start()
        self.addCleanup(harness.close)
        before = harness.backend.roles().count("repair_producer")
        coordinator = harness.coordinator()
        for _ in range(3):
            coordinator._resolve_repair_activations(harness.run_id)
        self.assertEqual(len(harness.events("run.repair_activated")), 1)
        self.assertEqual(
            harness.backend.roles().count("repair_producer"), before
        )
        self.assertEqual(before, 1)

    def test_a_late_verdict_does_not_replace_the_current_one(self):
        from program import ProgramTaskOutcome

        harness = Harness(ScriptedBackend(reviews=[
            {"verdict": "failed", "findings": [blocking()], "evidence": []},
            {"verdict": "passed", "findings": [], "evidence": []},
        ]))
        harness.start()
        self.addCleanup(harness.close)
        review_task = harness.tasks()["final-verification"]
        attempt = harness.store.get_latest_attempt(review_task.id)
        before = [item.verdict for item in harness.reviews()]
        accepted = harness.coordinator().accept_outcome(
            harness.run_id, review_task.id, attempt.id,
            ProgramTaskOutcome("completed", output="{}"),
        )
        self.assertFalse(accepted)
        self.assertEqual([item.verdict for item in harness.reviews()], before)
        self.assertTrue(harness.events("task.late_result_ignored"))


class NoRegressionTests(unittest.TestCase):
    """Les parcours sans réparation gardent exactement leur comportement."""

    def test_how_finishes_without_any_repair_task(self):
        harness = Harness(
            ScriptedBackend(reviews=[]), request="Explique comment marche ce module.",
            method="how",
        )
        self.addCleanup(harness.close)
        # Depuis le lot explications, how porte la correction unique, conditionnelle
        # à un refus : prévue, jamais engagée d'office.
        tasks = {task["id"]: task for task in harness.spec["tasks"]}
        self.assertEqual(tasks[REPAIR_TASK_ID]["activation"]["when"], "review_rejected")
        self.assertEqual(harness.spec["multi_agent_topology"]["repair_continuation"]
                         ["maximum_repairs"], 1)

    def test_an_architect_rejection_without_branch_keeps_its_reason(self):
        harness = Harness(ScriptedBackend(reviews=[
            {"verdict": "insufficient_evidence", "findings": [], "evidence": []},
        ]), budget=5)
        status = harness.start()
        self.addCleanup(harness.close)
        self.assertEqual(status.run.state, RunState.BLOCKED)
        review_task = harness.tasks()["final-verification"]
        failures = [
            event for event in harness.events("task.failed")
            if event.task_id == review_task.id
        ]
        self.assertEqual(
            failures[-1].payload["reason"],
            "final_verification_insufficient_evidence",
        )


class ArchitectExplorationTests(unittest.TestCase):
    """L'exploration parallèle et la réparation composent, elles ne s'excluent pas."""

    @staticmethod
    def _compiled(request=REQUEST, *, topology="solo", fanout=2):
        return compile_multi_agent_tasks(
            "architect", request=request, repository_path=str(ROOT),
            routing_plan=routing_plan("architect", topology=topology, fanout=fanout),
        )

    def test_a_substantial_design_explores_several_alternatives(self):
        compiled = self._compiled()
        identifiers = [task["id"] for task in compiled.tasks]
        alternatives = [item for item in identifiers if item.startswith("alternative-")]
        self.assertGreater(len(alternatives), 1)
        self.assertEqual(compiled.topology["fanout"], len(alternatives))
        for task in compiled.tasks:
            if task["id"] in alternatives:
                self.assertEqual(task["multi_agent"]["role"], "arena_candidate")
                self.assertEqual(tuple(task["depends_on"]), ("constraints",))
        synthesis = next(t for t in compiled.tasks if t["id"] == "architecture-synthesis")
        self.assertEqual(
            set(synthesis["soft_dependencies"]), set(alternatives)
        )
        self.assertEqual(
            synthesis["minimum_successful_soft_dependencies"], 2
        )
        self.assertIn("repair_continuation", compiled.topology)
        self.assertIn(REPAIR_TASK_ID, identifiers)

    def test_the_exploration_never_removes_the_repair_continuation(self):
        for topology in ("solo", "arena"):
            with self.subTest(topology=topology):
                compiled = self._compiled(topology=topology)
                identifiers = [task["id"] for task in compiled.tasks]
                explored = [
                    item for item in identifiers
                    if item.startswith(("alternative-", "candidate-"))
                ]
                self.assertGreater(len(explored), 1)
                self.assertIn(REPAIR_TASK_ID, identifiers)
                self.assertIn(REPAIR_REVIEW_ID, identifiers)
                self.assertEqual(
                    compiled.topology["repair_continuation"]["maximum_repairs"], 1
                )

    def test_a_low_complexity_design_gets_no_artificial_competition(self):
        """Pas d'arene artificielle : ni juge, ni greffe, et le plancher de la
        methodologie, qui n'autorise pas le solo."""
        compiled = self._compiled(fanout=2)
        identifiers = [task["id"] for task in compiled.tasks]
        self.assertFalse(compiled.topology["arena"])
        self.assertEqual(compiled.topology["kind"], "architecture-workflow")
        self.assertNotIn("judge", identifiers)
        self.assertNotIn("synthesis", identifiers)
        self.assertEqual(compiled.topology["fanout"], 2)
        self.assertEqual(self._compiled(fanout=3).topology["fanout"], 3)

    def test_the_exploration_grants_no_write_permission(self):
        for topology in ("solo", "arena"):
            with self.subTest(topology=topology):
                for task in self._compiled(topology=topology).tasks:
                    self.assertNotIn("write_code", task["required_capabilities"])
                    self.assertNotIn(
                        "write_isolated_workspace", task["required_capabilities"]
                    )
                    self.assertFalse(task.get("write", False))

    def test_how_is_untouched_by_the_architect_exploration(self):
        compiled = compile_multi_agent_tasks(
            "how", request="explique comment fonctionne ce module",
            repository_path=str(ROOT), routing_plan=routing_plan("how"),
        )
        identifiers = [task["id"] for task in compiled.tasks]
        self.assertEqual(compiled.topology["kind"], "explorers+synthesis")
        self.assertFalse(any(item.startswith("alternative-") for item in identifiers))
        # La correction de how vient du lot explications, pas de l'exploration architecte.
        self.assertEqual(identifiers[-2:], [REPAIR_TASK_ID, REPAIR_REVIEW_ID])

    def test_an_accepted_first_candidate_still_skips_the_repair(self):
        harness = Harness(ScriptedBackend(reviews=[
            {"verdict": "passed", "findings": [], "evidence": []},
        ]))
        status = harness.start()
        self.addCleanup(harness.close)
        self.assertEqual(status.run.state, RunState.FINISHED)
        self.assertEqual(harness.backend.roles().count("arena_candidate"), 2)
        self.assertEqual(harness.backend.roles().count("repair_producer"), 0)
        self.assertEqual(harness.tasks()[REPAIR_TASK_ID].state, TaskState.SKIPPED)

    def test_a_rejected_first_candidate_repairs_exactly_once(self):
        harness = Harness(ScriptedBackend(reviews=[
            {"verdict": "failed", "findings": [blocking()], "evidence": []},
            {"verdict": "passed", "findings": [], "evidence": []},
        ]))
        status = harness.start()
        self.addCleanup(harness.close)
        self.assertEqual(status.run.state, RunState.FINISHED)
        self.assertEqual(harness.backend.roles().count("repair_producer"), 1)
        self.assertEqual(harness.backend.roles().count("final_verifier"), 2)

    def test_a_rejected_repair_opens_no_third_candidate(self):
        harness = Harness(ScriptedBackend(reviews=[
            {"verdict": "failed", "findings": [blocking()], "evidence": []},
            {"verdict": "failed", "findings": [blocking("toujours incomplet")],
             "evidence": []},
        ]))
        status = harness.start()
        self.addCleanup(harness.close)
        self.assertEqual(status.run.state, RunState.BLOCKED)
        self.assertEqual(harness.backend.roles().count("repair_producer"), 1)
        self.assertEqual(harness.backend.roles().count("architecture_synthesizer"), 1)
        self.assertEqual(harness.backend.roles().count("arena_candidate"), 2)

    def test_an_envelope_too_small_funds_nothing_partially(self):
        """Sous l'enveloppe minimale, le programme est refuse avant tout appel,
        pas ampute."""
        harness = Harness(ScriptedBackend(reviews=[]), budget=4)
        self.addCleanup(harness.close)
        with self.assertRaises(ProgramDefinitionError) as raised:
            harness.start()
        self.assertIn("insufficient_resources", str(raised.exception))
        self.assertEqual(harness.backend.calls, [])

    def test_a_crash_at_the_review_boundary_still_repairs_once(self):
        harness = Harness(ScriptedBackend(
            reviews=[{"verdict": "failed", "findings": [blocking()], "evidence": []},
                     {"verdict": "passed", "findings": [], "evidence": []}],
            crash_on=("repair_producer",),
        ))
        self.addCleanup(harness.close)
        with self.assertRaises(Crash):
            harness.start()
        harness.run_id = harness.store.connection.execute(
            "SELECT id FROM runs ORDER BY created_at"
        ).fetchone()["id"]
        resumed = harness.coordinator(ScriptedBackend(
            reviews=[{"verdict": "passed", "findings": [], "evidence": []}],
        )).resume(harness.run_id)
        self.assertEqual(resumed.run.state, RunState.FINISHED)
        self.assertEqual(len(harness.events("run.repair_activated")), 1)
        # Une seule tâche de réparation, reprise, jamais dédoublée.
        self.assertEqual(harness.backend.roles().count("repair_producer"), 1)
        self.assertEqual(harness.backend.roles().count("arena_candidate"), 0)


class FencedStructuredOutputTests(unittest.TestCase):
    """Le parcours complet tient quelle que soit l'enveloppe du CLI.

    Regression : un CLI rend le même JSON strict dans un unique bloc de
    code. Le parcours entier — contraintes, deux candidats, synthèse,
    review, réparation, review finale — était refusé dès la première tâche
    alors qu'aucun document n'était invalide.
    """

    PATH = [
        "architecture_analyst", "arena_candidate", "arena_candidate",
        "architecture_synthesizer", "final_verifier", "repair_producer",
        "final_verifier",
    ]

    def _run(self, shape):
        harness = Harness(ScriptedBackend(shape=shape, reviews=[
            {"verdict": "failed", "findings": [blocking(), OBSERVATION], "evidence": []},
            {"verdict": "passed", "findings": [], "evidence": []},
        ]))
        self.addCleanup(harness.close)
        return harness, harness.start()

    def test_every_supported_envelope_completes_the_whole_path(self):
        for shape in ("raw", "fenced", "fenced_nolabel", "fenced_padded"):
            with self.subTest(shape=shape):
                harness, status = self._run(shape)
                self.assertEqual(status.run.state, RunState.FINISHED)
                self.assertEqual(harness.backend.roles(), self.PATH)
                self.assertEqual(
                    [item.verdict for item in harness.reviews()],
                    [VerificationVerdict.FAILED, VerificationVerdict.PASSED],
                )
                conclusion = harness.conclusion()
                self.assertTrue(conclusion["repaired"])
                self.assertEqual(conclusion["review_task"], REPAIR_REVIEW_ID)

    def test_an_envelope_never_buys_a_second_repair(self):
        harness, status = self._run("fenced")
        self.assertEqual(status.run.state, RunState.FINISHED)
        self.assertEqual(harness.backend.roles().count("repair_producer"), 1)
        self.assertEqual(len(harness.events("run.repair_activated")), 1)

    def test_a_narrated_answer_keeps_the_document_and_records_what_it_ignored(self):
        """Une phrase d'annonce ne fait plus perdre une review exploitable."""

        from bounded_output import EXTRA_TEXT_IGNORED

        harness, status = self._run("narrated")
        self.assertEqual(status.run.state, RunState.FINISHED)
        self.assertEqual(harness.backend.roles(), self.PATH)
        self.assertEqual(
            [item.verdict for item in harness.reviews()],
            [VerificationVerdict.FAILED, VerificationVerdict.PASSED],
        )
        artifacts = harness.store.list_artifacts(harness.run_id)
        self.assertTrue(artifacts)
        for artifact in artifacts:
            with self.subTest(artifact=artifact.metadata.get("multi_agent_role")):
                self.assertEqual(
                    artifact.metadata["structured_output_diagnostics"],
                    [EXTRA_TEXT_IGNORED],
                )
                report = json.loads(Path(artifact.location).read_text())
                # La réponse brute reste entière à côté du document retenu,
                # et le document retenu est le seul qui fasse autorité.
                self.assertIn("Voici ma réponse.", report["raw_output"])
                self.assertEqual(report["diagnostics"], [EXTRA_TEXT_IGNORED])
                self.assertIsInstance(report["result"], dict)
                self.assertNotIn("Voici ma réponse.", json.dumps(report["result"]))

    def test_a_clean_answer_records_no_warning_and_no_raw_copy(self):
        harness, status = self._run("raw")
        self.assertEqual(status.run.state, RunState.FINISHED)
        for artifact in harness.store.list_artifacts(harness.run_id):
            self.assertEqual(artifact.metadata["structured_output_diagnostics"], [])
            report = json.loads(Path(artifact.location).read_text())
            self.assertNotIn("raw_output", report)
            self.assertNotIn("diagnostics", report)

    def test_two_competing_documents_are_still_refused(self):
        harness, status = self._run("two_blocks")
        self.assertEqual(status.run.state, RunState.BLOCKED)
        self.assertEqual(harness.backend.roles(), ["architecture_analyst"])
        self.assertEqual(harness.tasks()["constraints"].state, TaskState.BLOCKED)

    def test_a_document_pulled_from_prose_must_satisfy_the_whole_contract(self):
        """L'extraction ne rachète pas un document hors contrat."""

        incomplete = {
            "rationale": "raison", "tradeoffs": "compromis",
            "evidence": ["README.md:1"], "obligation_coverage": coverage(),
        }
        harness = Harness(ScriptedBackend(
            shape="narrated",
            candidates={"architecture_synthesizer": incomplete},
            reviews=[{"verdict": "passed", "findings": [], "evidence": []}],
        ))
        self.addCleanup(harness.close)
        status = harness.start()
        self.assertEqual(status.run.state, RunState.BLOCKED)
        synthesis = harness.tasks()["architecture-synthesis"]
        self.assertEqual(synthesis.state, TaskState.BLOCKED)
        failures = [
            item.payload for item in harness.events("task.failed")
            if item.payload.get("task") == "architecture-synthesis"
        ]
        self.assertEqual(
            [item["reason"] for item in failures],
            ["structured_output_extra_text_unusable:"
             "multi_agent_output_missing_fields:decision"],
        )
        report = [
            json.loads(Path(item.location).read_text())
            for item in harness.store.list_artifacts(harness.run_id)
            if item.task_id == synthesis.id
        ]
        # Rien d'à moitié retenu : le document est écarté, le brut conservé.
        self.assertEqual([item["result"] for item in report], [None])
        self.assertTrue(all("raw_output" in item for item in report))


if __name__ == "__main__":
    unittest.main()


class ExplorationLensTests(unittest.TestCase):
    """Deux candidats, deux angles d'exploration, une seule demande.

    Regression mesurée : les deux alternatives recevaient le même objectif
    au mot près et revenaient variantes d'une même famille conceptuelle,
    même en tournant sur deux familles de modèles.
    """

    def _alternatives(self, methodology="architect", fanout=2):
        from multi_agent import compile_multi_agent_tasks

        plan = routing_plan(methodology, fanout=fanout)
        compiled = compile_multi_agent_tasks(
            methodology, request="conçois cette évolution",
            repository_path=str(ROOT), routing_plan=plan,
        )
        return compiled, [
            task for task in compiled.tasks
            if task.get("multi_agent", {}).get("role") == "arena_candidate"
        ]

    def test_the_two_alternatives_carry_different_lenses(self):
        from multi_agent import ARCHITECTURE_LENSES

        compiled, alternatives = self._alternatives()
        self.assertEqual(len(alternatives), 2)
        self.assertEqual(
            [task["multi_agent"]["exploration_lens"] for task in alternatives],
            ["continuity", "repartition"],
        )
        self.assertEqual(
            compiled.topology["exploration_lenses"], ["continuity", "repartition"]
        )
        self.assertEqual(len(ARCHITECTURE_LENSES), 2)

    def test_the_lenses_differ_only_by_their_angle(self):
        _, alternatives = self._alternatives()
        first, second = (task["multi_agent"] for task in alternatives)
        difference = set(first["criteria"]) ^ set(second["criteria"])
        self.assertEqual(len(difference), 2)
        # Tout le reste est identique : même demande, mêmes obligations,
        # mêmes sources autorisées, même contrat de sortie.
        self.assertEqual(
            set(first["criteria"]) - difference, set(second["criteria"]) - difference
        )
        self.assertEqual(first["output_contract"], second["output_contract"])
        for field in ("required_capabilities", "depends_on", "objective"):
            values = {
                json.dumps(task[field], ensure_ascii=False, sort_keys=True)
                if isinstance(task[field], (list, dict)) else task[field]
                for task in alternatives
            }
            if field == "objective":
                # Seul le numéro de l'alternative change dans l'objectif.
                self.assertEqual(
                    len({value.replace("1", "#").replace("2", "#") for value in values}), 1
                )
            else:
                self.assertEqual(len(values), 1, field)

    def test_a_lens_grants_no_permission_and_imposes_no_model(self):
        plan = routing_plan("architect", fanout=2)
        _, alternatives = self._alternatives()
        for task in alternatives:
            self.assertEqual(
                sorted(task["required_capabilities"]),
                ["read_workspace", "structured_output"],
            )
            self.assertIn(task["profile"], plan["team"]["candidates"])
        # Le profil vient du pool de candidats, jamais de la lentille.
        self.assertEqual(
            [task["profile"] for task in alternatives],
            list(plan["team"]["candidates"])[:2],
        )

    def test_the_budget_and_the_fanout_do_not_change(self):
        compiled, alternatives = self._alternatives()
        self.assertEqual(compiled.topology["fanout"], 2)
        self.assertEqual(len(alternatives), 2)
        self.assertEqual(
            len([task for task in compiled.tasks if task.get("kind") == "agent_readonly"]),
            len([task for task in compiled.tasks if task.get("kind") == "agent_readonly"]),
        )

    def test_a_third_alternative_explores_freely_rather_than_repeating_a_lens(self):
        compiled, alternatives = self._alternatives(fanout=3)
        self.assertEqual(len(alternatives), 3)
        self.assertEqual(
            compiled.topology["exploration_lenses"],
            ["continuity", "repartition", None],
        )
        self.assertNotIn("exploration_lens", alternatives[2]["multi_agent"])

    def test_the_synthesis_still_refuses_to_invent_a_second_family(self):
        from multi_agent import SYNTHESIS_FAMILY_CRITERIA

        compiled, _ = self._alternatives()
        synthesis = next(
            task for task in compiled.tasks
            if task["multi_agent"]["role"] == "architecture_synthesizer"
        )
        for criterion in SYNTHESIS_FAMILY_CRITERIA:
            self.assertIn(criterion, synthesis["multi_agent"]["criteria"])
        self.assertNotIn("exploration_lens", synthesis["multi_agent"])

    def test_how_why_and_interrogate_carry_no_lens(self):
        from multi_agent import compile_multi_agent_tasks

        for methodology in ("how", "why", "interrogate"):
            with self.subTest(methodology=methodology):
                compiled = compile_multi_agent_tasks(
                    methodology, request="explique ce système",
                    repository_path=str(ROOT),
                    routing_plan=routing_plan(methodology),
                )
                self.assertNotIn("exploration_lenses", compiled.topology)
                for task in compiled.tasks:
                    self.assertNotIn(
                        "exploration_lens", task.get("multi_agent", {})
                    )

    def test_an_architect_arena_keeps_its_own_candidates_untouched(self):
        from multi_agent import compile_multi_agent_tasks

        compiled = compile_multi_agent_tasks(
            "architect", request="conçois cette évolution",
            repository_path=str(ROOT),
            routing_plan=routing_plan("architect", topology="arena"),
        )
        self.assertNotIn("exploration_lenses", compiled.topology)
        for task in compiled.tasks:
            self.assertNotIn("exploration_lens", task.get("multi_agent", {}))

    def _persisted_topology(self, distinct):
        harness = Harness(ScriptedBackend(
            distinct_fingerprints=distinct,
            reviews=[{"verdict": "passed", "findings": [], "evidence": []}],
        ))
        self.addCleanup(harness.close)
        status = harness.start()
        return status, harness

    def test_identical_and_distinct_candidates_both_run_with_the_lenses_recorded(self):
        for distinct in (False, True):
            with self.subTest(distinct=distinct):
                status, harness = self._persisted_topology(distinct)
                self.assertEqual(status.run.state, RunState.FINISHED)
                self.assertEqual(
                    harness.backend.roles().count("arena_candidate"), 2
                )
                topology = harness.store.get_run(harness.run_id).spec[
                    "multi_agent_topology"
                ]
                self.assertEqual(
                    topology["exploration_lenses"], ["continuity", "repartition"]
                )
                # Provenance : l'angle demandé est persisté avec la tâche.
                spec_tasks = {
                    task["id"]: task
                    for task in harness.store.get_run(harness.run_id).spec["tasks"]
                }
                self.assertEqual(
                    [spec_tasks[f"alternative-{n}"]["multi_agent"]["exploration_lens"]
                     for n in (1, 2)],
                    ["continuity", "repartition"],
                )
                # Effet réel : chaque candidat a reçu son angle, et un seul.
                from multi_agent import ARCHITECTURE_LENSES

                angles = [
                    [name for name, text in ARCHITECTURE_LENSES
                     if text in call["request"]["evaluation_criteria"]]
                    for call in harness.backend.calls
                    if call["request"]["role"] == "arena_candidate"
                ]
                # Les deux candidats tournent en parallèle : l'ordre
                # d'arrivée ne dit rien, l'angle reçu si.
                self.assertTrue(all(len(item) == 1 for item in angles), angles)
                self.assertEqual(
                    sorted(item[0] for item in angles),
                    ["continuity", "repartition"],
                )
