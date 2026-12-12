"""Reprise unique d'un candidat d'Arena tombé sur une sortie illisible.

Mission réelle du 18 oct. (self-dev) : Codex a rendu un JSON tronqué (fin de liste sans
`]}`, code de sortie 0, aucune erreur du client) ; le candidat était rejeté, le juge ne
voyait qu'un survivant et le rédacteur était refusé. Contrat : une seule nouvelle
tentative, même rôle, même profil, mêmes entrées, comptée par le Governor ; jamais pour
une réponse complète mais fausse ou incomplète ; jamais après qu'une tâche aval a lu le
résultat. Aucun appel de modèle : fournisseur simulé, admission et Governor réels.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import runner
from admission import AdmittedRunner
from catalog import Catalog
from methodology import MethodologyCatalog
from models import AttemptState, RunState
from playbooks import compile as compile_methodology
from potato import program_envelope
from program import (PROTOCOL_RETRY_ATTEMPTS, PROTOCOL_RETRY_STARTED, PROTOCOL_RETRY_UNFUNDED,
                     ProgramCoordinator, _protocol_retry_open)
from store import SQLiteStore
from supermode import SuperMode
from test_multi_agent_intelligence import (ROOT, MultiAgentBackend, profiles, routing_plan,
                                           source_repo)

# Forme réelle de la sortie de Codex (18 oct.) : listes fermées, puis `trade_offs` jamais
# fermée ; le décodeur y trouve plusieurs fragments (« JSON invalide »).
TRUNCATED = ('{"approach":"move the guard before the preflight branch","assumptions":["a"],'
             '"evidence":["potato.py:4085"],"risks":["ordering"],'
             '"trade_offs":["a single guard keeps one authority."')
# Coupure plus courte : un seul fragment extrait (« pas un objet », texte autour).
SHORT_TRUNCATION = ('{"approach":"move the guard","assumptions":[],'
                    '"trade_offs":["a single guard keeps one authority."')


class FlakyCandidates(MultiAgentBackend):
    """``bad`` : sorties rendues, dans l'ordre, aux appels du premier candidat qui échoue
    (None = réponse valide du fournisseur simulé)."""

    def __init__(self, bad, *, charged=False, **options):
        super().__init__(**options)
        self.charged = charged
        self.bad = list(bad)
        self.flaky_profile = None
        self.candidate_requests = []

    def start(self, invocation, context):
        if self.charged and getattr(context, "admission_token", None) is not None:
            # Comme le vrai runner : le lancement revendiqué est facturé au Governor.
            runner.claim_admission_token(context.admission_token, context.governor_path)
        handle = super().start(invocation, context)
        call = self.calls[-1]
        if call["role"] != "arena_candidate":
            return handle
        self.candidate_requests.append((call["profile"], call["request"]))
        if self.flaky_profile is None and self.bad:
            self.flaky_profile = call["profile"]
        if call["profile"] == self.flaky_profile and self.bad:
            output = self.bad.pop(0)
            if output is not None:
                return {"output": output}
        return handle


class ArenaProtocolRetryTests(unittest.TestCase):
    def run_arena(self, backend, *, cap=None):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        source, base = source_repo(root)
        runtime = root / "runtime"
        plan = routing_plan("bug-fix", topology="arena", fanout=2, write=True)
        decision = SuperMode(MethodologyCatalog(ROOT)).plan(
            "fix this bug by comparing two approaches", explicit_methodology="bug-fix",
            selection_source="explicit", topology_hint="arena")
        compiled = compile_methodology(
            "bug-fix", catalog=Catalog(ROOT), methodology_catalog=MethodologyCatalog(ROOT),
            decision_plan=decision.as_dict(), request=decision.original_request,
            repository_path=str(source), base_commit=base,
            recipes=[{"id": "diff-check", "command": ["git", "diff", "--check"],
                      "expect": "success", "required": True}],
            routing_plan=plan)
        if cap is not None:
            runtime.mkdir(parents=True, exist_ok=True)
            envelope = program_envelope(compiled.program_spec, runtime)
            (runtime / "governor.json").write_text(json.dumps({"run": {
                "invocations": cap(envelope), "concurrency": 4, "retries": 2}}))
        admitted = AdmittedRunner(runtime, backend=backend)
        store = SQLiteStore(runtime / "runtime.db")
        self.addCleanup(store.close)
        status = ProgramCoordinator(store, profiles=profiles(), runtime_root=runtime,
                                    runner_backend=admitted, catalog=Catalog(ROOT),
                                    ).start(compiled.program_spec)
        return store, status, admitted

    def judge_result(self, store, run_id):
        judge = next(item for item in store.list_artifacts(run_id)
                     if item.metadata.get("multi_agent_role") == "arena_judge")
        return json.loads(Path(judge.location).read_text())["result"]

    def reasons(self, store, run_id, step):
        task = store.get_task_by_step(run_id, step)
        return [event.payload.get("reason") for event in store.list_events(run_id)
                if event.task_id == task.id and event.event_type == "task.failed"]

    def candidate_tasks(self, store, run_id):
        return [task for task in store.list_tasks(run_id)
                if (task.metadata.get("multi_agent") or {}).get("role") == "arena_candidate"]

    def test_truncated_json_is_retried_once_then_judged_with_two_candidates(self):
        backend = FlakyCandidates([TRUNCATED, None], charged=True)
        store, status, admitted = self.run_arena(backend)
        candidates = self.candidate_tasks(store, status.run.id)
        attempts = sorted(len(store.list_attempts(task.id)) for task in candidates)
        self.assertEqual(attempts, [1, 2])
        retried = next(task for task in candidates if len(store.list_attempts(task.id)) == 2)
        self.assertEqual(self.reasons(store, status.run.id, retried.step),
                         ["multi_agent_output_invalid_json"])
        started = [event.payload for event in store.list_events(status.run.id)
                   if event.event_type == PROTOCOL_RETRY_STARTED]
        self.assertEqual([(item["task"], item["attempt_number"], item["of"]) for item in started],
                         [(retried.step, 2, PROTOCOL_RETRY_ATTEMPTS)])
        # Même profil et mêmes entrées : la nouvelle tentative n'est pas un autre candidat.
        same = [request for profile, request in backend.candidate_requests
                if profile == backend.flaky_profile]
        self.assertEqual(len(same), 2)
        self.assertEqual(same[0], same[1])
        judge = self.judge_result(store, status.run.id)
        self.assertNotEqual(judge.get("comparison_status"), "single_survivor")
        self.assertEqual(judge["verdict"], "candidate_A")
        self.assertIn("arena_writer", [call["role"] for call in backend.calls])
        self.assertEqual(status.run.state, RunState.FINISHED)
        # Chaque appel, reprise comprise, est une réservation facturée par le Governor.
        with sqlite3.connect(admitted.governor.database_path) as connection:
            charged = connection.execute(
                "SELECT COUNT(*) FROM reservations WHERE root_run_id=? AND class='work' "
                "AND state='committed'", (status.run.id,)).fetchone()[0]
        self.assertEqual(charged, len(backend.calls))
        self.assertEqual([call["role"] for call in backend.calls].count("arena_candidate"), 3)

    def test_the_short_truncation_is_the_same_protocol_failure(self):
        backend = FlakyCandidates([SHORT_TRUNCATION, None])
        store, status, _ = self.run_arena(backend)
        retried = next(task for task in self.candidate_tasks(store, status.run.id)
                       if len(store.list_attempts(task.id)) == 2)
        self.assertEqual(self.reasons(store, status.run.id, retried.step), [
            "structured_output_extra_text_unusable:multi_agent_output_must_be_object"])
        self.assertEqual(status.run.state, RunState.FINISHED)

    def test_a_second_unreadable_answer_is_a_terminal_refusal(self):
        backend = FlakyCandidates([TRUNCATED, TRUNCATED, None, None])
        store, status, _ = self.run_arena(backend)
        candidate_calls = [call for call in backend.calls if call["role"] == "arena_candidate"]
        self.assertEqual(len(candidate_calls), 3)  # 2 candidats + 1 seule reprise
        retried = next(task for task in self.candidate_tasks(store, status.run.id)
                       if len(store.list_attempts(task.id)) == PROTOCOL_RETRY_ATTEMPTS)
        self.assertEqual(self.reasons(store, status.run.id, retried.step),
                         ["multi_agent_output_invalid_json"] * 2)
        self.assertEqual(self.judge_result(store, status.run.id)["comparison_status"],
                         "single_survivor")
        self.assertEqual(self.reasons(store, status.run.id, "implement"),
                         ["arena_has_no_admissible_comparative_result"])
        self.assertNotIn("arena_writer", [call["role"] for call in backend.calls])
        self.assertEqual(status.run.state, RunState.BLOCKED)

    def test_an_unfunded_retry_is_refused_before_any_new_call(self):
        backend = FlakyCandidates([TRUNCATED, None], charged=True)
        # Plafond minimal qui finance le programme (relecture de conformité comprise) : la
        # reprise prendrait l'appel du rédacteur. Elle est refusée avant tout appel, et le
        # refus est enregistré.
        store, status, _ = self.run_arena(backend, cap=lambda envelope: 6)
        candidate_calls = [call for call in backend.calls if call["role"] == "arena_candidate"]
        self.assertEqual(len(candidate_calls), 2)
        refused = [event.payload for event in store.list_events(status.run.id)
                   if event.event_type == PROTOCOL_RETRY_UNFUNDED]
        self.assertEqual(len(refused), 1)
        self.assertLess(refused[0]["remaining_invocations"], refused[0]["needed_invocations"])
        self.assertNotIn(PROTOCOL_RETRY_STARTED, [event.event_type for event in
                                                  store.list_events(status.run.id)])
        self.assertEqual(self.judge_result(store, status.run.id)["comparison_status"],
                         "single_survivor")
        self.assertNotIn("arena_writer", [call["role"] for call in backend.calls])
        self.assertEqual(status.run.state, RunState.BLOCKED)

    def test_a_complete_but_unacceptable_answer_opens_no_retry(self):
        incomplete = json.dumps({"approach": "valid JSON, contract fields missing"})
        backend = FlakyCandidates([incomplete, None])
        store, status, _ = self.run_arena(backend)
        candidate_calls = [call for call in backend.calls if call["role"] == "arena_candidate"]
        self.assertEqual(len(candidate_calls), 2)
        self.assertTrue(all(len(store.list_attempts(task.id)) == 1
                            for task in self.candidate_tasks(store, status.run.id)))
        self.assertEqual(status.run.state, RunState.BLOCKED)

    def test_without_unreadable_output_nothing_changes(self):
        backend = FlakyCandidates([])
        store, status, _ = self.run_arena(backend)
        self.assertEqual([call["role"] for call in backend.calls].count("arena_candidate"), 2)
        self.assertEqual(status.run.state, RunState.FINISHED)


class FlakyJudge(MultiAgentBackend):
    """``bad`` : sorties rendues, dans l'ordre, aux appels du juge (None = verdict valide
    du fournisseur simulé)."""

    def __init__(self, bad, *, charged=False, **options):
        super().__init__(**options)
        self.charged = charged
        self.bad = list(bad)
        self.judge_prompts = []

    def start(self, invocation, context):
        if self.charged and getattr(context, "admission_token", None) is not None:
            runner.claim_admission_token(context.admission_token, context.governor_path)
        handle = super().start(invocation, context)
        call = self.calls[-1]
        if call["role"] != "arena_judge":
            return handle
        self.judge_prompts.append(call["request"])
        if self.bad:
            output = self.bad.pop(0)
            if output is not None:
                return {"output": output}
        return handle


def judge_document(verdict="candidate_A"):
    return json.dumps({"verdict": verdict, "reasons": ["criteria applied"],
                       "selected_elements": []})


# Forme réelle du juge Fable en phase 2 (`p2-v01`) : une trace en prose contenant `[]`,
# puis le verdict seul dans un bloc. Le décodeur compte deux documents : illisible.
P2_V01_JUDGE = ("Hand-tracing `/a/b/../c` through the loop gives `[] → ['a'] → ['a','b'] "
                "→ [] → ['c']` → `/c`.\n\n```json\n" + judge_document() + "\n```")
TRUNCATED_JUDGE = '{"verdict":"candidate_A","reasons":["criteria applied"'


class ArenaJudgeProtocolRetryTests(ArenaProtocolRetryTests):
    """Phase 2 : un verdict illisible du juge bloquait tout le run, sans reprise.
    Même contrat que pour un candidat : une seule reprise, comptée, mêmes entrées, même
    tirage à l'aveugle ; jamais pour un verdict lisible, même refusé."""

    # Les cas des candidats ne sont pas rejoués ici.
    test_truncated_json_is_retried_once_then_judged_with_two_candidates = None
    test_the_short_truncation_is_the_same_protocol_failure = None
    test_a_second_unreadable_answer_is_a_terminal_refusal = None
    test_an_unfunded_retry_is_refused_before_any_new_call = None
    test_a_complete_but_unacceptable_answer_opens_no_retry = None
    test_without_unreadable_output_nothing_changes = None

    def judge_task(self, store, run_id):
        return next(task for task in store.list_tasks(run_id)
                    if (task.metadata.get("multi_agent") or {}).get("role") == "arena_judge")

    def charged(self, admitted, run_id):
        with sqlite3.connect(admitted.governor.database_path) as connection:
            return connection.execute(
                "SELECT COUNT(*) FROM reservations WHERE root_run_id=? AND class='work' "
                "AND state='committed'", (run_id,)).fetchone()[0]

    def test_the_p2_v01_unreadable_verdict_is_retried_once_with_the_same_draw(self):
        backend = FlakyJudge([P2_V01_JUDGE, None], charged=True)
        store, status, admitted = self.run_arena(backend)
        judge = self.judge_task(store, status.run.id)
        self.assertEqual(len(store.list_attempts(judge.id)), 2)
        self.assertEqual(self.reasons(store, status.run.id, judge.step),
                         ["multi_agent_output_invalid_json"])
        started = [event.payload for event in store.list_events(status.run.id)
                   if event.event_type == PROTOCOL_RETRY_STARTED]
        self.assertEqual([(item["task"], item["attempt_number"]) for item in started],
                         [(judge.step, 2)])
        # Même objectif, mêmes preuves, même ordre présenté : requête identique.
        self.assertEqual(len(backend.judge_prompts), 2)
        self.assertEqual(backend.judge_prompts[0], backend.judge_prompts[1])
        draws = [item.metadata["arena_blinding"] for item in store.list_artifacts(status.run.id)
                 if item.task_id == judge.id and "arena_blinding" in item.metadata]
        self.assertEqual(len(draws), 2)
        self.assertEqual(draws[0]["seed"], draws[1]["seed"])
        self.assertEqual(draws[0]["mapping"], draws[1]["mapping"])
        self.assertIn("arena_writer", [call["role"] for call in backend.calls])
        self.assertEqual(status.run.state, RunState.FINISHED)
        self.assertEqual(self.charged(admitted, status.run.id), len(backend.calls))
        self.assertEqual([call["role"] for call in backend.calls].count("arena_judge"), 2)

    def test_a_second_unreadable_verdict_is_a_terminal_refusal_never_approved(self):
        backend = FlakyJudge([P2_V01_JUDGE, TRUNCATED_JUDGE, None])
        store, status, _ = self.run_arena(backend)
        judge = self.judge_task(store, status.run.id)
        self.assertEqual([call["role"] for call in backend.calls].count("arena_judge"),
                         PROTOCOL_RETRY_ATTEMPTS)
        self.assertEqual(self.reasons(store, status.run.id, judge.step),
                         ["multi_agent_output_invalid_json"] * 2)
        self.assertNotIn("arena_writer", [call["role"] for call in backend.calls])
        self.assertEqual(status.run.state, RunState.BLOCKED)

    def test_an_unfunded_judge_retry_is_refused_before_any_new_call(self):
        backend = FlakyJudge([TRUNCATED_JUDGE, None], charged=True)
        # Plafond qui finance le programme seul : la reprise prendrait l'appel du rédacteur.
        store, status, _ = self.run_arena(backend, cap=lambda envelope: 6)
        self.assertEqual([call["role"] for call in backend.calls].count("arena_judge"), 1)
        refused = [event.payload for event in store.list_events(status.run.id)
                   if event.event_type == PROTOCOL_RETRY_UNFUNDED]
        self.assertEqual(len(refused), 1)
        self.assertNotIn(PROTOCOL_RETRY_STARTED, [event.event_type for event in
                                                  store.list_events(status.run.id)])
        self.assertNotIn("arena_writer", [call["role"] for call in backend.calls])
        self.assertEqual(status.run.state, RunState.BLOCKED)

    def test_a_readable_but_refused_verdict_opens_no_retry(self):
        # Lisible mais hors contrat (verdict absent, puis étiquette inconnue) : refus métier.
        for output in (json.dumps({"reasons": ["no verdict"], "selected_elements": []}),
                       judge_document("candidate_Z")):
            with self.subTest(output=output):
                backend = FlakyJudge([output, None])
                store, status, _ = self.run_arena(backend)
                self.assertEqual([call["role"] for call in backend.calls].count("arena_judge"), 1)
                self.assertNotIn("arena_writer", [call["role"] for call in backend.calls])
                self.assertEqual(status.run.state, RunState.BLOCKED)

    def test_a_valid_verdict_is_never_judged_twice(self):
        backend = FlakyJudge([])
        store, status, _ = self.run_arena(backend)
        self.assertEqual([call["role"] for call in backend.calls].count("arena_judge"), 1)
        self.assertEqual(status.run.state, RunState.FINISHED)


class RetryRuleTests(unittest.TestCase):
    """La règle seule, sur des états figés : reprise, interruption, aval déjà servi."""

    def state(self, *, reason="multi_agent_output_invalid_json", attempts=1,
              attempt_state=AttemptState.FAILED, role="arena_candidate", judged=False,
              extra_events=()):
        latest = SimpleNamespace(id="a-last", state=attempt_state)
        task = SimpleNamespace(id="t-cand", step="candidate-1", kind="agent_readonly",
                               dependencies=(), metadata={"id": "candidate-1",
                                                          "multi_agent": {"role": role}})
        judge = SimpleNamespace(id="t-judge", step="judge", dependencies=("candidate-1",),
                                metadata={"id": "judge"})
        events = [SimpleNamespace(attempt_id="a-last", event_type="task.failed",
                                  payload={"reason": reason}),
                  *(SimpleNamespace(attempt_id="a-last", event_type=kind, payload={})
                    for kind in extra_events)]
        store = SimpleNamespace(list_attempts=lambda task_id: (
            ["x"] * attempts if task_id == "t-cand" else (["j"] if judged else [])))
        return _protocol_retry_open(store, task, latest, events, [task, judge])

    def test_one_retry_for_an_unreadable_answer_only(self):
        self.assertIs(self.state(), True)
        self.assertIs(self.state(reason="multi_agent_output_must_be_object"), True)
        self.assertIs(self.state(reason="structured_output_extra_text_unusable:"
                                        "multi_agent_output_invalid_json"), True)
        for reason in ("multi_agent_output_missing_fields:approach", "failed:provider_unavailable",
                       "structured_output_extra_text_unusable:multi_agent_output_missing_fields:x",
                       "BudgetRefused: invocations_exhausted", "arena_judge_verdict_invalid",
                       "served_model_mismatch", "failed:authentication"):
            with self.subTest(reason=reason):
                self.assertIsNone(self.state(reason=reason))

    def test_never_a_second_retry_even_after_a_resume(self):
        self.assertIs(self.state(attempts=PROTOCOL_RETRY_ATTEMPTS), False)
        self.assertIs(self.state(attempts=5), False)
        # Une interruption suit la règle commune (reprise), jamais celle-ci.
        self.assertIsNone(self.state(attempt_state=AttemptState.INTERRUPTED))

    def test_an_answer_already_consumed_downstream_is_not_replaced(self):
        self.assertIs(self.state(judged=True), False)

    def test_the_arena_judge_follows_the_same_rule(self):
        self.assertIs(self.state(role="arena_judge"), True)
        self.assertIsNone(self.state(role="arena_judge", reason="arena_judge_verdict_invalid"))
        self.assertIsNone(self.state(role="arena_judge",
                                     reason="multi_agent_output_missing_fields:verdict"))
        self.assertIs(self.state(role="arena_judge", attempts=PROTOCOL_RETRY_ATTEMPTS), False)
        self.assertIs(self.state(role="arena_judge", judged=True), False)

    def test_other_roles_and_stopped_attempts_are_not_retried(self):
        for role in ("arena_synthesizer", "reviewer", "arena_writer", "judge"):
            with self.subTest(role=role):
                self.assertIsNone(self.state(role=role))
        self.assertIs(self.state(extra_events=("writer.cancelled",)), False)


if __name__ == "__main__":
    unittest.main()
