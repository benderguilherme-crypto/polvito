"""Arena : produire → juger → synthétiser → vérifier → réparer une fois → revérifier.

La continuation de réparation d'Architect (multi_agent._repair_continuation) est
réutilisée telle quelle par toute arène gouvernée. Ces tests exercent le vrai
ProgramCoordinator, le vrai store, le vrai gouverneur et la vraie compilation ;
seuls les modèles sont simulés.

Références : les quatre synthèses réelles du pilote A/B du 13 oct 2026, copiées
dans tests/fixtures/arena_pilot (les originaux restent dans ~/potato-ab-pilot).
Les constats bloquants scriptés reprennent les affirmations que le vérificateur
réel a contestées, mises au format structuré que le contrat exige désormais.
Un vérificateur simulé ne démontre aucun jugement réel : seule la mécanique l'est.
"""

from __future__ import annotations

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import copy
import json
import unittest
from pathlib import Path

from catalog import Catalog
from methodology import MethodologyCatalog
from models import AttemptState, RunState, TaskState
from multi_agent import (
    BLOCKING_FINDING_FIELDS,
    BLOCKING_SEVERITY,
    REPAIR_REVIEW_ID,
    REPAIR_TASK_ID,
    compile_multi_agent_tasks,
)
from playbooks import compile as compile_methodology
from runner import RunnerResult
from selection_trial import _ASSIGNED_ROLE
from supermode import SuperMode

from tests.test_multi_agent_intelligence import routing_plan
from tests.test_repair_continuation import ROOT, Crash, Harness

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "arena_pilot"
REQUEST = (
    "Deux approches s'opposent pour l'annulation dans l'ordonnanceur de ce dépôt. "
    "Compare-les et recommande la correction, en citant le code et le test concernés."
)
PASSED = {"verdict": "passed", "findings": [], "evidence": ["scheduler.py:22-23"]}


def pilot(arm):
    return json.loads((FIXTURES / f"{arm}.json").read_text(encoding="utf-8"))


def blocking(statement, contested, reference):
    """Constat bloquant complet, au format que le core contrôle."""
    finding = {"severity": BLOCKING_SEVERITY, "statement": statement}
    for field in BLOCKING_FINDING_FIELDS:
        finding[field] = f"{field} renseigné"
    finding.update(contested=contested, reference=reference)
    return finding


# T2-calibrated, constat F1 du vérificateur réel (claude-opus-5-5) : la synthèse
# décrit deux passes de run() ; parse et store s'exécutent dans la même passe.
T2_PASSES = blocking(
    "La synthèse décrit deux passes de run() alors que parse et store s'exécutent "
    "dans la même passe.",
    "evidence[4] : 'parse runs and becomes done; store runs on the next pass'",
    "scheduler.py:30 itère sur un instantané, _ready (scheduler.py:23) lit l'état vivant",
)
# T1-calibrated, constat F2 : la pause placée avant le verrou ne prouve plus
# l'entrelacement (0 détection sur 200 essais, contrôle déterministe du 14 oct).
T1_PAUSE = blocking(
    "Avec la pause avant le verrou, un test vert ne prouve plus l'entrelacement.",
    "decision (2) : « le test exerce vraiment l'entrelacement »",
    "stock.py:16-22 et tests/test_stock.py:9-15",
)


def corrected(synthesis, note):
    """Synthèse réparée : contenu essentiel conservé, passage contesté corrigé."""
    fixed = copy.deepcopy(synthesis)
    fixed["evidence"] = [*fixed["evidence"], note]
    fixed["open_questions"] = list(fixed.get("open_questions", ()))
    return fixed


class ArenaBackend:
    """Candidats, juge, synthèse, réparation et reviews scriptés ; tout le reste est réel."""

    def __init__(self, *, synthesis, reviews, repair=None, crash_on=(), fail_roles=()):
        self.synthesis = synthesis
        self.reviews = list(reviews)
        self.repair = repair
        self.crash_on = set(crash_on)
        self.fail_roles = dict(fail_roles)
        self.calls = []
        self.crashed = set()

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
        if role in self.fail_roles:
            return {"failed": self.fail_roles[role]}
        if role == "arena_candidate":
            rank = sum(call["role"] == "arena_candidate" for call in self.calls)
            output = {"alternative": f"approche {rank}", "constraints": ["c"],
                      "trade_offs": [f"compromis {rank}"],
                      "evidence": ["scheduler.py:18-23"], "assumptions": [],
                      "open_questions": []}
        elif role == "arena_judge":
            output = {"verdict": "candidate_A", "reasons": ["preuves"],
                      "selected_elements": [{"candidate": "candidate_A", "element": "cœur"}]}
        elif role == "arena_synthesizer":
            output = self.synthesis
        elif role == "repair_producer":
            output = self.repair(request) if callable(self.repair) else self.repair
        elif role == "final_verifier":
            output = self.reviews.pop(0) if self.reviews else PASSED
        else:
            raise AssertionError(f"rôle inattendu: {role}")
        return {"output": json.dumps(output, ensure_ascii=False)}

    def poll(self, handle):
        if "failed" in handle:
            return RunnerResult("failed", None, 1, handle["failed"], None, {})
        return RunnerResult("completed", handle["output"], 0, None, None, {})

    def stop(self, handle, force=False):
        return RunnerResult("failed", None, -15, "stopped", None, {})

    def roles(self):
        return [call["role"] for call in self.calls]

    def first(self, role):
        return next(call for call in self.calls if call["role"] == role)


def _arena_spec(source, base, request=REQUEST):
    decision = SuperMode(MethodologyCatalog(ROOT)).plan(
        request, explicit_methodology="arena", selection_source="explicit",
        topology_hint="arena",
    )
    return compile_methodology(
        "arena", catalog=Catalog(ROOT), methodology_catalog=MethodologyCatalog(ROOT),
        decision_plan=decision.as_dict(), request=request,
        repository_path=str(source), base_commit=base,
        routing_plan=routing_plan("arena", topology="arena"),
    ).program_spec


class ArenaHarness(Harness):
    def __init__(self, backend, *, budget=None):
        super().__init__(backend, budget=budget)
        self.spec = _arena_spec(self.source, self.base)


def _run(test, backend, *, budget=None):
    harness = ArenaHarness(backend, budget=budget)
    test.addCleanup(harness.close)
    status = harness.start()
    return harness, status


class CompilationTests(unittest.TestCase):
    def setUp(self):
        compiled = compile_multi_agent_tasks(
            "arena", request=REQUEST, repository_path=str(ROOT),
            routing_plan=routing_plan("arena", topology="arena"),
        )
        self.tasks = {task["id"]: task for task in compiled.tasks}
        self.topology = compiled.topology

    def test_the_arena_carries_the_architect_continuation(self):
        self.assertEqual(self.topology["repair_continuation"], {
            "review": "final-verification", "repair": REPAIR_TASK_ID,
            "final_review": REPAIR_REVIEW_ID, "maximum_repairs": 1})
        self.assertEqual(self.tasks[REPAIR_TASK_ID]["activation"],
                         {"when": "review_rejected", "source": "final-verification"})

    def test_the_repair_targets_only_the_synthesis(self):
        repair = self.tasks[REPAIR_TASK_ID]
        self.assertEqual(repair["depends_on"], ["synthesis", "final-verification"])
        self.assertEqual(repair["multi_agent"]["repaired_task"], "synthesis")
        self.assertEqual(repair["profile"], self.tasks["synthesis"]["profile"])
        self.assertEqual(self.tasks[REPAIR_REVIEW_ID]["multi_agent"]["reviewed_task"],
                         REPAIR_TASK_ID)

    def test_the_repair_stays_readonly(self):
        repair = self.tasks[REPAIR_TASK_ID]
        self.assertEqual(repair["kind"], "agent_readonly")
        self.assertEqual(set(repair["required_capabilities"]),
                         {"read_workspace", "structured_output"})

    def test_both_reviews_are_structured_and_off_the_producer(self):
        for identifier, reviewed in (("final-verification", "synthesis"),
                                     (REPAIR_REVIEW_ID, REPAIR_TASK_ID)):
            review = self.tasks[identifier]
            self.assertIn("finding_contract", review["multi_agent"])
            self.assertNotEqual(review["profile"], self.tasks[reviewed]["profile"])

    def test_the_trial_check_holds_the_repair_to_the_synthesizer_slot(self):
        self.assertEqual(_ASSIGNED_ROLE["repair_producer"], "synthesizer")


class RepairedSynthesisTests(unittest.TestCase):
    """Cas 1 et 2 : erreur technique (T2) puis affirmation secondaire (T1), corrigées."""

    def test_an_incorrect_claim_is_repaired_then_reviewed_again(self):
        synthesis = pilot("T2-calibrated")["synthesis"]
        backend = ArenaBackend(
            synthesis=synthesis,
            reviews=[{"verdict": "failed", "findings": [T2_PASSES], "evidence": []}, PASSED],
            repair=corrected(synthesis, "scheduler.py:30 : parse et store dans la même passe"),
        )
        harness, status = _run(self, backend)
        self.assertEqual(status.run.state, RunState.FINISHED)
        self.assertEqual(backend.roles().count("repair_producer"), 1)
        self.assertEqual(backend.roles().count("final_verifier"), 2)
        self.assertEqual([item.verdict.value for item in harness.reviews()],
                         ["failed", "passed"])
        self.assertEqual(harness.conclusion()["review_task"], REPAIR_REVIEW_ID)
        # Candidats et juge ne sont jamais relancés.
        self.assertEqual(backend.roles().count("arena_candidate"), 2)
        self.assertEqual(backend.roles().count("arena_judge"), 1)

    def test_the_repair_receives_the_synthesis_and_the_exact_findings(self):
        synthesis = pilot("T1-calibrated")["synthesis"]
        backend = ArenaBackend(
            synthesis=synthesis,
            reviews=[{"verdict": "failed", "findings": [T1_PAUSE], "evidence": []}, PASSED],
            repair=corrected(synthesis, "tests/test_stock.py:9-15 : pause avant verrou = test aveugle"),
        )
        _run(self, backend)
        sent = json.dumps(backend.first("repair_producer")["request"], ensure_ascii=False)
        self.assertIn(T1_PAUSE["contested"], sent)
        self.assertIn(T1_PAUSE["reference"], sent)
        self.assertIn(synthesis["decision"][:80], sent)

    def test_the_second_review_examines_the_repaired_artifact(self):
        synthesis = pilot("T1-calibrated")["synthesis"]
        backend = ArenaBackend(
            synthesis=synthesis,
            reviews=[{"verdict": "failed", "findings": [T1_PAUSE], "evidence": []}, PASSED],
            repair=corrected(synthesis, "correction"),
        )
        harness, _ = _run(self, backend)
        repaired = next(item for item in harness.store.list_artifacts(harness.run_id)
                        if item.metadata.get("multi_agent_role") == "repair_producer")
        second = [call for call in backend.calls if call["role"] == "final_verifier"][1]
        self.assertEqual(second["request"]["reviewed_artifact_id"], repaired.id)
        synthesizer = backend.first("arena_synthesizer")["profile"]
        self.assertNotEqual(second["profile"], synthesizer)
        self.assertEqual(backend.first("repair_producer")["profile"], synthesizer)

    def test_the_initial_synthesis_and_its_rejection_are_kept(self):
        synthesis = pilot("T2-calibrated")["synthesis"]
        backend = ArenaBackend(
            synthesis=synthesis,
            reviews=[{"verdict": "failed", "findings": [T2_PASSES], "evidence": []}, PASSED],
            repair=corrected(synthesis, "correction"),
        )
        harness, _ = _run(self, backend)
        roles = [item.metadata.get("multi_agent_role")
                 for item in harness.store.list_artifacts(harness.run_id)]
        self.assertEqual(roles.count("arena_synthesizer"), 1)
        self.assertEqual(roles.count("repair_producer"), 1)
        self.assertEqual(roles.count("final_verifier"), 2)
        first = harness.reviews()[0]
        self.assertTrue(first.details["repair_requested"])


class StillWrongTests(unittest.TestCase):
    """Cas 3, 4 et 7 : correction encore fausse, preuve inventée, aucun troisième essai."""

    def test_a_repair_still_rejected_blocks_with_no_third_attempt(self):
        synthesis = pilot("T2-current")["synthesis"]
        backend = ArenaBackend(
            synthesis=synthesis,
            reviews=[{"verdict": "failed", "findings": [T2_PASSES], "evidence": []},
                     {"verdict": "failed", "findings": [T2_PASSES], "evidence": []}],
            repair=synthesis,
        )
        harness, status = _run(self, backend)
        self.assertEqual(status.run.state, RunState.BLOCKED)
        self.assertEqual(backend.roles().count("repair_producer"), 1)
        self.assertEqual(backend.roles().count("arena_synthesizer"), 1)
        self.assertEqual(backend.roles().count("final_verifier"), 2)
        self.assertEqual(harness.conclusion(), {})

    def test_invented_candidate_provenance_is_replaced_by_the_core_record(self):
        synthesis = pilot("T2-calibrated")["synthesis"]
        invented = corrected(synthesis, "correction")
        invented["source_candidate_ids"] = ["candidat-inventé"]
        backend = ArenaBackend(
            synthesis=synthesis,
            reviews=[{"verdict": "failed", "findings": [T2_PASSES], "evidence": []}, PASSED],
            repair=invented,
        )
        harness, _ = _run(self, backend)
        artifacts = harness.store.list_artifacts(harness.run_id)
        recorded = next(item for item in artifacts
                        if item.metadata.get("multi_agent_role") == "arena_synthesizer")
        repaired = next(item for item in artifacts
                        if item.metadata.get("multi_agent_role") == "repair_producer")
        kept = json.loads(Path(repaired.location).read_text())["result"]
        original = json.loads(Path(recorded.location).read_text())["result"]
        self.assertEqual(kept["source_candidate_ids"], original["source_candidate_ids"])
        self.assertNotIn("candidat-inventé", json.dumps(kept))

    def test_unsupported_evidence_rejected_by_the_new_review_blocks(self):
        synthesis = pilot("T1-current")["synthesis"]
        fabricated = corrected(synthesis, "stock.py:99 : verrou réentrant (ligne inexistante)")
        backend = ArenaBackend(
            synthesis=synthesis,
            reviews=[{"verdict": "failed", "findings": [T1_PAUSE], "evidence": []},
                     {"verdict": "failed", "findings": [blocking(
                         "La correction cite une preuve qui n'existe pas.",
                         "evidence : 'stock.py:99'", "stock.py compte 30 lignes")],
                      "evidence": []}],
            repair=fabricated,
        )
        _, status = _run(self, backend)
        self.assertEqual(status.run.state, RunState.BLOCKED)

    def test_a_repair_that_drops_a_mandatory_field_is_refused(self):
        synthesis = pilot("T2-calibrated")["synthesis"]
        stripped = {key: value for key, value in synthesis.items() if key != "alternatives"}
        backend = ArenaBackend(
            synthesis=synthesis,
            reviews=[{"verdict": "failed", "findings": [T2_PASSES], "evidence": []}],
            repair=stripped,
        )
        harness, status = _run(self, backend)
        self.assertEqual(status.run.state, RunState.BLOCKED)
        self.assertEqual(backend.roles().count("final_verifier"), 1)
        repair = harness.tasks()[REPAIR_TASK_ID]
        attempt = harness.store.get_latest_attempt(repair.id)
        self.assertEqual(attempt.state, AttemptState.FAILED)

    def test_a_pass_on_the_first_review_is_not_reopened(self):
        backend = ArenaBackend(synthesis=pilot("T1-calibrated")["synthesis"], reviews=[PASSED])
        harness, status = _run(self, backend)
        self.assertEqual(status.run.state, RunState.FINISHED)
        self.assertNotIn("repair_producer", backend.roles())
        self.assertEqual(harness.tasks()[REPAIR_TASK_ID].state, TaskState.SKIPPED)

    def test_free_text_findings_from_the_pilot_open_no_repair(self):
        # Forme réellement rendue par Codex dans le pilote (T2-current) : des
        # chaînes. Le contrat structuré la refuse ; rien n'est réparé ni accepté.
        review = pilot("T2-current")["review"]
        backend = ArenaBackend(synthesis=pilot("T2-current")["synthesis"], reviews=[review])
        _, status = _run(self, backend)
        self.assertEqual(status.run.state, RunState.BLOCKED)
        self.assertNotIn("repair_producer", backend.roles())


class BudgetTests(unittest.TestCase):
    """Cas 5 : sans de quoi financer la réparation ET sa review, aucune réparation."""

    def _rejected(self, budget):
        backend = ArenaBackend(
            synthesis=pilot("T2-calibrated")["synthesis"],
            reviews=[{"verdict": "failed", "findings": [T2_PASSES], "evidence": []}, PASSED],
            repair=pilot("T2-calibrated")["synthesis"],
        )
        return backend, *_run(self, backend, budget=budget)

    def test_the_pilot_envelope_keeps_a_rejection_terminal_and_says_why(self):
        for budget in (5, 6):  # 6 couvre la réparation mais pas sa review
            with self.subTest(budget=budget):
                backend, harness, status = self._rejected(budget)
                self.assertEqual(status.run.state, RunState.BLOCKED)
                self.assertNotIn("repair_producer", backend.roles())
                self.assertNotIn(REPAIR_TASK_ID, harness.tasks())
                topology = status.run.spec["multi_agent_topology"]
                self.assertEqual(topology["repair_continuation"],
                                 {"available": False,
                                  "reason": "insufficient_invocation_budget"})
                self.assertLessEqual(len(backend.calls), 5)

    def test_an_explicit_run_budget_drops_the_branch_like_the_governor_limit(self):
        # --budget arrive dans la spec (invocation_budget), pas dans governor.json.
        # Trace du pilote T3 : budget 5, enveloppe calculée sur la limite configurée.
        for budget, kept in ((5, False), (6, False), (7, True)):
            with self.subTest(budget=budget):
                backend = ArenaBackend(
                    synthesis=pilot("T2-calibrated")["synthesis"],
                    reviews=[{"verdict": "failed", "findings": [T2_PASSES], "evidence": []},
                             PASSED],
                    repair=pilot("T2-calibrated")["synthesis"],
                )
                harness = ArenaHarness(backend)
                self.addCleanup(harness.close)
                harness.spec = {**harness.spec, "invocation_budget": budget}
                status = harness.start()
                topology = status.run.spec["multi_agent_topology"]
                self.assertEqual(topology["budget"]["invocation_limit"], budget)
                self.assertEqual(REPAIR_TASK_ID in harness.tasks(), kept)
                self.assertEqual("repair_producer" in backend.roles(), kept)
                self.assertLessEqual(len(backend.calls), budget)
                if not kept:
                    self.assertEqual(topology["repair_continuation"]["reason"],
                                     "insufficient_invocation_budget")
                    self.assertEqual(status.run.state, RunState.BLOCKED)

    def test_a_funded_envelope_never_exceeds_its_limit(self):
        backend, _, status = self._rejected(7)
        self.assertEqual(status.run.state, RunState.FINISHED)
        self.assertEqual(status.run.spec["multi_agent_topology"]["budget"]
                         ["planned_model_invocations"], 7)
        self.assertEqual(len(backend.calls), 7)


class FailureAttributionTests(unittest.TestCase):
    """Cas 6 : une panne pendant la réparation reste une panne, jamais un succès."""

    def test_a_provider_failure_during_the_repair_blocks_without_success(self):
        backend = ArenaBackend(
            synthesis=pilot("T2-calibrated")["synthesis"],
            reviews=[{"verdict": "failed", "findings": [T2_PASSES], "evidence": []}],
            fail_roles={"repair_producer": "rate_limited"},
        )
        harness, status = _run(self, backend)
        self.assertEqual(status.run.state, RunState.BLOCKED)
        self.assertEqual(harness.conclusion(), {})
        self.assertEqual(backend.roles().count("final_verifier"), 1)
        attempt = harness.store.get_latest_attempt(harness.tasks()[REPAIR_TASK_ID].id)
        self.assertEqual(attempt.state, AttemptState.FAILED)
        failures = [item.payload for item in harness.events("task.failed")
                    if item.payload.get("task") == REPAIR_TASK_ID]
        self.assertEqual([item["reason"] for item in failures], ["failed:rate_limited"])


class RecoveryTests(unittest.TestCase):
    """Cas 8 et 9 : reprise sans double activation, résultat tardif sans autorité."""

    def test_a_crash_during_the_repair_resumes_one_single_repair(self):
        synthesis = pilot("T2-calibrated")["synthesis"]
        harness = ArenaHarness(ArenaBackend(
            synthesis=synthesis,
            reviews=[{"verdict": "failed", "findings": [T2_PASSES], "evidence": []}],
            repair=corrected(synthesis, "correction"), crash_on=("repair_producer",),
        ))
        self.addCleanup(harness.close)
        with self.assertRaises(Crash):
            harness.start()
        harness.run_id = harness.store.connection.execute(
            "SELECT id FROM runs ORDER BY created_at").fetchone()["id"]
        resumed_backend = ArenaBackend(synthesis=synthesis, reviews=[PASSED],
                                       repair=corrected(synthesis, "correction"))
        resumed = harness.coordinator(resumed_backend).resume(harness.run_id)
        self.assertEqual(resumed.run.state, RunState.FINISHED)
        self.assertEqual(len(harness.events("run.repair_activated")), 1)
        attempts = harness.store.list_attempts(harness.tasks()[REPAIR_TASK_ID].id)
        self.assertEqual([item.state for item in attempts],
                         [AttemptState.INTERRUPTED, AttemptState.COMPLETED])
        # Rien d'amont n'est relancé à la reprise.
        self.assertEqual(resumed_backend.roles(), ["repair_producer", "final_verifier"])

    def test_resolving_the_activation_again_launches_nothing(self):
        synthesis = pilot("T2-calibrated")["synthesis"]
        backend = ArenaBackend(
            synthesis=synthesis,
            reviews=[{"verdict": "failed", "findings": [T2_PASSES], "evidence": []}, PASSED],
            repair=corrected(synthesis, "correction"),
        )
        harness, _ = _run(self, backend)
        coordinator = harness.coordinator()
        for _ in range(3):
            coordinator._resolve_repair_activations(harness.run_id)
        self.assertEqual(len(harness.events("run.repair_activated")), 1)
        self.assertEqual(backend.roles().count("repair_producer"), 1)

    def test_a_late_first_verdict_has_no_authority(self):
        from program import ProgramTaskOutcome

        synthesis = pilot("T2-calibrated")["synthesis"]
        backend = ArenaBackend(
            synthesis=synthesis,
            reviews=[{"verdict": "failed", "findings": [T2_PASSES], "evidence": []}, PASSED],
            repair=corrected(synthesis, "correction"),
        )
        harness, _ = _run(self, backend)
        review = harness.tasks()["final-verification"]
        attempt = harness.store.get_latest_attempt(review.id)
        before = [item.verdict for item in harness.reviews()]
        accepted = harness.coordinator().accept_outcome(
            harness.run_id, review.id, attempt.id,
            ProgramTaskOutcome("completed", output=json.dumps(PASSED)),
        )
        self.assertFalse(accepted)
        self.assertEqual([item.verdict for item in harness.reviews()], before)
        self.assertTrue(harness.events("task.late_result_ignored"))


class PilotFixtureTests(unittest.TestCase):
    """Les références du pilote restent des copies fidèles et non réécrites."""

    def test_the_four_pilot_references_are_rejected_syntheses(self):
        for arm in ("T1-current", "T1-calibrated", "T2-current", "T2-calibrated"):
            with self.subTest(arm=arm):
                record = pilot(arm)
                self.assertEqual(record["review"]["verdict"], "failed")
                self.assertIn("decision", record["synthesis"])


if __name__ == "__main__":
    unittest.main()
