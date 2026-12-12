"""Consulter l'utilisateur seulement quand il le faut, et reprendre après sa réponse.

Réel (29 oct., campagne de validation, run fdce0d6b) : la relecture avait noté « forme du
rapport non précisée, choix du rédacteur », et Potato avait approuvé et appliqué quand
même. Ici : vrai coordinateur, vrai store, vrai governor, vraies vérifications ; seuls les
modèles sont scriptés. Les tests cachés du banc ne sont jamais utilisés : une question ne
devine aucun critère caché, elle remet le choix à l'utilisateur.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import clarification
from admission import AdmittedRunner
from catalog import Catalog
from models import RunState, TaskState
from program import ProgramCoordinator, resumable_work, settling_work
from store import SQLiteStore

try:
    import tests.test_verification_repair as bench
except ImportError:
    import test_verification_repair as bench


def ambiguity(kind="blocking", affects="interface", options=("dict", "list"),
              current="dict", question="Quelle forme doit avoir le rapport ?", item="report"):
    return {"item": item, "kind": kind, "affects": affects, "question": question,
            "options": list(options), "current_choice": current}


def review(*ambiguities, verdict="passed", unmet=()):
    return {"verdict": verdict, "findings": [], "evidence": ["app.py"],
            "requirements": [{"requirement": "VALUE is 3", "status": "met",
                              "evidence": "app.py:1"},
                             *({"requirement": item, "status": "unmet", "evidence": "x"}
                               for item in unmet)],
            "uncertain": [], "ambiguities": list(ambiguities)}


NAME_QUESTION = ambiguity(affects="result", options=("ok", "OK"), current="ok",
                          question="Quelle valeur NAME doit-elle prendre ?", item="NAME")
REVISED = "VALUE = 3\nNAME = 'OK'\n"


class Triage(unittest.TestCase):
    """Bloquant, hypothèse raisonnable, simple réserve : décidé par le core."""

    def test_an_open_interface_choice_with_real_options_is_a_question(self):
        found = clarification.triage(review(ambiguity()))
        self.assertEqual([item["question"] for item in found["questions"]],
                         ["Quelle forme doit avoir le rapport ?"])
        self.assertEqual(found["questions"][0]["options"], ["dict", "list"])

    def test_useless_questions_are_never_asked(self):
        cases = (ambiguity(affects="internal"),          # détail interne
                 ambiguity(options=("dict",)),           # aucune vraie alternative
                 ambiguity(question=""),                 # rien à demander
                 ambiguity(current=""),                  # aucun choix relu
                 ambiguity(kind="assumption"))           # défaut raisonnable
        for case in cases:
            found = clarification.triage(review(case))
            self.assertEqual(found["questions"], [], case)
            self.assertEqual(len(found["assumptions"]), 1, case)  # gardé, affiché

    def test_a_note_stays_a_note(self):
        found = clarification.triage(review(ambiguity(kind="note", item="naming style")))
        self.assertEqual((found["questions"], found["assumptions"], found["notes"]),
                         ([], [], ["naming style"]))

    def test_at_most_two_questions_the_rest_are_kept_assumptions(self):
        found = clarification.triage(review(*(ambiguity(item=f"choice {n}") for n in range(3))))
        self.assertEqual([item["question_id"] for item in found["questions"]], ["q1", "q2"])
        self.assertEqual(len(found["assumptions"]), 1)

    def test_a_reviewed_choice_outside_the_options_is_offered_first(self):
        found = clarification.triage(review(ambiguity(options=("list", "tuple"))))
        self.assertEqual(found["questions"][0]["options"], ["dict", "list", "tuple"])

    def test_nothing_is_asked_when_asking_is_not_allowed(self):
        found = clarification.triage(review(ambiguity()), may_ask=False)
        self.assertEqual(found["questions"], [])
        self.assertEqual(found["assumptions"], ["report — choix retenu : dict"])

    def test_answers_by_number_option_text_or_free_words(self):
        question = clarification.triage(review(ambiguity()))["questions"][0]
        self.assertEqual(clarification.resolve_answer(question, "2")["answer"], "list")
        self.assertTrue(clarification.resolve_answer(question, " DICT ")["keeps_current"])
        free = clarification.resolve_answer(question, "un dict avec des compteurs")
        self.assertEqual((free["answer"], free["option"], free["keeps_current"]),
                         ("un dict avec des compteurs", None, False))


# Incertitudes réelles de la relecture du run fdce0d6b (campagne du 29 oct.). Leur
# classement ci-dessous est SIMULÉ selon les nouveaux critères : ce test montre ce que le
# core en fait, pas ce qu'un vrai modèle classerait (aucun appel payant ici).
REAL_IMPORT = [
    ("Normalisation rule: the request does not define normalisation.", "assumption",
     "business_rule"),
    ("Calling normalize_email with a non-string raises TypeError.", "assumption", "internal"),
    ("Definition of an invalid row: the reasons are the writer's choices.", "assumption",
     "business_rule"),
    ("Report shape: the request asks for an accepted/rejected/duplicate report but gives no "
     "format.", "blocking", "interface"),
    ("Public interface change: import_contacts now returns a dict report.", "note",
     "interface"),
    ("The meaning of 'stable' deduplication rests only on the writer's tests.", "assumption",
     "result"),
]


class RealImportReplay(unittest.TestCase):
    def test_only_the_report_shape_is_asked_the_rest_stays_visible(self):
        payload = review(*(
            ambiguity(item=text, kind=kind, affects=affects,
                      question=("Quelle forme veux-tu pour le rapport d'import ?"
                                if kind == "blocking" else ""),
                      options=("listes accepted/rejected/duplicate + compteurs",
                               "compteurs seuls", "autre forme (à préciser)"),
                      current="listes accepted/rejected/duplicate + compteurs")
            for text, kind, affects in REAL_IMPORT))
        found = clarification.triage(payload)
        self.assertEqual([item["question"] for item in found["questions"]],
                         ["Quelle forme veux-tu pour le rapport d'import ?"])
        self.assertEqual(len(found["assumptions"]), 4)
        self.assertEqual(len(found["notes"]), 1)
        # La réponse libre de l'utilisateur est gardée telle quelle, jamais devinée.
        answer = clarification.resolve_answer(
            found["questions"][0], "un dict avec contacts, accepted, duplicate et rejected")
        self.assertEqual((answer["option"], answer["keeps_current"]), (None, False))


class Agents(bench.ScriptedAgents):
    """Rédacteurs, relectures et révision scriptés ; le reste est réel."""

    def __init__(self, writes, reviews):
        super().__init__(writes)
        self.reviews = list(reviews)

    def _start(self, invocation, context):
        prompt = invocation.prompt
        if '"role": "clarification_revision"' in prompt:
            seen = (Path(context.workspace) / "app.py").read_text()
            self.calls.append({"phase": "revision", "profile": invocation.profile["id"],
                               "prompt": prompt, "seen": seen})
            action = self.writes.pop(0)
            if action == "provider_fail":
                return {"status": action}
            (Path(context.workspace) / "app.py").write_text(action)
            return {"status": "completed", "output": "revised"}
        if '"role": "final_verifier"' in prompt:
            self.conformity = self.reviews.pop(0)
        elif "TOPOLOGY / PHASE\nprogram / writer" in prompt \
                and '"role": "arena_writer"' not in prompt:
            # Rédacteur unique (méthode proportionnée) : la demande brute, sans rôle d'arène.
            self.calls.append({"phase": "writer", "profile": invocation.profile["id"],
                               "prompt": prompt})
            (Path(context.workspace) / "app.py").write_text(self.writes.pop(0))
            return {"status": "completed", "output": "writer done"}
        return super()._start(invocation, context)

    def models(self):
        return len(self.calls)


class ClarificationRuns(unittest.TestCase):
    setUp = bench.VerificationRepairTests.setUp
    tearDown = bench.VerificationRepairTests.tearDown
    budget = bench.VerificationRepairTests.budget
    compile = bench.VerificationRepairTests.compile

    def start(self, writes, reviews, plan=None):
        self.budget(60)
        self.agents = Agents(writes, reviews)
        self.store = SQLiteStore(self.runtime / "runtime.db")
        self.addCleanup(self.store.close)
        self.coordinator = ProgramCoordinator(
            self.store, profiles=self.profiles, runtime_root=self.runtime,
            runner_backend=AdmittedRunner(self.runtime, backend=self.agents),
            catalog=Catalog(bench.ROOT))
        spec = plan or self.compile([bench.VALUE_RECIPE])
        return self.coordinator.start(spec)

    def app(self):
        return (self.source / "app.py").read_text()

    def test_a_blocking_ambiguity_is_asked_before_any_approval_or_delivery(self):
        status = self.start([bench.GOOD], [review(NAME_QUESTION)])
        self.assertEqual(status.run.state, RunState.BLOCKED)
        self.assertEqual(status.outcome["result"], "not_approved")
        self.assertIn("clarification_required", status.outcome["reasons"])
        self.assertEqual(status.outcome["clarification"]["status"], "awaiting")
        self.assertNotIn("verification_absent", status.outcome["reasons"])
        self.assertEqual(self.coordinator.deliver(status.run.id)["status"], "not_applicable")
        self.assertNotIn("VALUE = 3", self.app())  # rien n'est appliqué
        import potato

        shown = "\n".join(potato._outcome_lines(status.outcome))
        self.assertIn("QUESTION AVANT APPROBATION", shown)
        self.assertIn("1. ok (choix actuel du travail relu)", shown)
        self.assertIn("potato answer", shown)

    def test_a_different_answer_revises_the_reviewed_change_then_verifies_it_again(self):
        status = self.start([bench.GOOD, REVISED], [review(NAME_QUESTION), review()])
        before = self.agents.models()
        result = clarification.record_answer(self.store, status.run.id, "2")
        self.assertTrue(result["revision"])
        self.assertIn("révisé", "\n".join(clarification.answer_lines(result)))
        status = self.coordinator.resume(status.run.id)
        self.assertEqual(status.outcome["result"], "approved")
        revision = self.agents.phases("revision")
        self.assertEqual(len(revision), 1)
        self.assertEqual(revision[0]["seen"], bench.GOOD)  # repart du travail relu
        self.assertIn('"answer": "OK"', revision[0]["prompt"])
        self.assertEqual(revision[0]["profile"], "writer-a")  # même rédacteur
        rereview = self.agents.phases("conformity")[-1]["prompt"]
        self.assertIn("confirmed_clarifications", rereview)
        self.assertIn("Do not ask again", rereview)
        self.assertEqual(self.agents.models() - before, 2)  # révision + relecture
        self.assertEqual(self.coordinator.deliver(status.run.id)["status"], "applied")
        self.assertEqual(self.app(), REVISED)  # la version révisée et revérifiée

    def test_a_failed_revision_never_approves_the_version_the_user_rejected(self):
        status = self.start([bench.GOOD, "provider_fail", "provider_fail"],
                            [review(NAME_QUESTION)])
        clarification.record_answer(self.store, status.run.id, "2")
        status = self.coordinator.resume(status.run.id)
        self.assertEqual(status.outcome["result"], "not_approved")
        self.assertIn("clarification_revision_incomplete", status.outcome["reasons"])
        self.assertEqual(self.coordinator.deliver(status.run.id)["status"], "not_applicable")
        self.assertNotIn("VALUE = 3", self.app())  # rien n'est appliqué

    def test_an_answer_that_confirms_the_choice_concludes_without_any_call(self):
        status = self.start([bench.GOOD], [review(NAME_QUESTION)])
        before = self.agents.models()
        result = clarification.record_answer(self.store, status.run.id, "ok")
        self.assertFalse(result["revision"])
        self.assertEqual(resumable_work(self.store, status.run.id), ())
        self.assertEqual(settling_work(self.store, status.run.id),
                         ("clarify", "verify-clarified"))
        status = self.coordinator.resume(status.run.id)
        self.assertEqual(status.outcome["result"], "approved")
        self.assertEqual(self.agents.models(), before)
        self.assertEqual(status.outcome["clarification"]["answers"]["q1"]["keeps_current"], True)

    def test_a_clear_request_is_never_interrupted(self):
        status = self.start([bench.GOOD], [review()])
        self.assertEqual(status.outcome["result"], "approved")
        self.assertNotIn("clarification", status.outcome)
        shown = {item["task"] for item in status.outcome["roles"]}
        self.assertFalse(shown & {"clarify", "verify-clarified", "conformity-review-clarified"})

    def test_an_internal_choice_becomes_a_visible_assumption_not_a_question(self):
        status = self.start([bench.GOOD], [review(ambiguity(affects="internal",
                                                             item="helper name"))])
        self.assertEqual(status.outcome["result"], "approved")
        self.assertEqual(status.outcome["conformity"]["assumptions"],
                         ["helper name — choix retenu : dict"])
        self.assertNotIn("helper name", status.outcome["conformity"]["met"])  # jamais exigé

    def test_failed_work_is_never_turned_into_a_question(self):
        status = self.start([bench.GOOD], [review(NAME_QUESTION, verdict="failed",
                                                  unmet=["NAME is kept"])])
        self.assertNotEqual(status.outcome["result"], "approved")
        self.assertNotIn("clarification", status.outcome)

    def test_the_revised_review_never_asks_a_second_round(self):
        status = self.start([bench.GOOD, REVISED],
                            [review(NAME_QUESTION), review(NAME_QUESTION)])
        clarification.record_answer(self.store, status.run.id, "2")
        status = self.coordinator.resume(status.run.id)
        self.assertEqual(status.outcome["result"], "approved")
        self.assertEqual(len(clarification.requested(self.store.list_events(status.run.id))),
                         1)
        self.assertEqual(len(status.outcome["conformity"]["assumptions"]), 1)

    def test_a_waiting_run_is_never_resumed_without_an_answer(self):
        status = self.start([bench.GOOD], [review(NAME_QUESTION)])
        self.assertEqual(resumable_work(self.store, status.run.id), ())
        self.assertEqual(settling_work(self.store, status.run.id), ())
        before = self.agents.models()
        status = self.coordinator.resume(status.run.id)
        self.assertEqual(status.run.state, RunState.BLOCKED)
        self.assertEqual(self.agents.models(), before)

    def test_two_questions_are_answered_one_by_one(self):
        status = self.start([bench.GOOD], [review(NAME_QUESTION, ambiguity(
            item="VALUE type", affects="result", options=("int", "str"), current="int",
            question="VALUE doit-il être un entier ?"))])
        first = clarification.record_answer(self.store, status.run.id, "1")
        self.assertFalse(first["complete"])
        self.assertIn("VALUE doit-il être un entier ?",
                      "\n".join(clarification.answer_lines(first)))
        second = clarification.record_answer(self.store, status.run.id, "oui c'est un int")
        self.assertTrue(second["complete"])
        self.assertTrue(second["revision"])  # formulation libre : gardée telle quelle
        self.assertEqual(clarification.record_answer(self.store, status.run.id, "1")["status"],
                         "nothing_to_answer")


class ProportionateOrchestration(unittest.TestCase):
    """Une seule approche : un rédacteur et un relecteur indépendant, pas quatre appels."""

    setUp = bench.VerificationRepairTests.setUp
    tearDown = bench.VerificationRepairTests.tearDown
    budget = bench.VerificationRepairTests.budget

    def plan(self, producers):
        from methodology import MethodologyCatalog
        from playbooks import compile as compile_methodology
        from routing import TaskPlan, TeamPlan

        plan = TaskPlan(
            task_type="bug_fix", complexity="medium", risk="medium", topology="arena",
            needs_write=True, playbooks=("bug-fix", "arena"),
            team=TeamPlan(tuple(producers), "writer-a", None, "judge-c"),
            capabilities=("execute_commands", "judge", "read_workspace",
                          "structured_output", "write_code", "write_isolated_workspace"),
            reason="test")
        routing = {**plan.as_dict(), "role_assignment": {
            "producers": list(producers), "candidates": list(producers), "judge": "judge-c",
            "writer": "writer-a", "synthesizer": "writer-a", "verifier": None}}
        return compile_methodology(
            "bug-fix", catalog=Catalog(bench.ROOT),
            methodology_catalog=MethodologyCatalog(bench.ROOT),
            methodology_ids=("bug-fix", "arena"), request="Set VALUE to 3 and keep NAME ok",
            repository_path=str(self.source), base_commit=self.base,
            recipes=[bench.VALUE_RECIPE], routing_plan=routing, selection_source="natural",
            profile_id="writer-a").program_spec

    def test_one_approach_compiles_a_writer_and_an_independent_reviewer(self):
        spec = self.plan(["writer-a"])
        ids = [task["id"] for task in spec["tasks"]]
        self.assertNotIn("judge", ids)
        self.assertNotIn("candidate-1", ids)
        review_task = next(task for task in spec["tasks"] if task["id"] == "conformity-review")
        writer = next(task for task in spec["tasks"] if task["id"] == "implement")
        self.assertEqual((writer["profile"], review_task["profile"]), ("writer-a", "judge-c"))
        self.assertTrue(spec["multi_agent_topology"]["proportionate"])

    def test_one_approach_runs_two_model_calls_and_keeps_independent_verification(self):
        self.budget(60)
        agents = Agents([bench.GOOD], [review()])
        store = SQLiteStore(self.runtime / "runtime.db")
        self.addCleanup(store.close)
        status = ProgramCoordinator(
            store, profiles=self.profiles, runtime_root=self.runtime,
            runner_backend=AdmittedRunner(self.runtime, backend=agents),
            catalog=Catalog(bench.ROOT)).start(self.plan(["writer-a"]))
        self.assertEqual(status.outcome["result"], "approved")
        self.assertEqual([(call["phase"], call["profile"]) for call in agents.calls],
                         [("writer", "writer-a"), ("conformity", "judge-c")])

    def test_several_approaches_keep_the_arena(self):
        ids = [task["id"] for task in self.plan(["writer-a", "writer-b"])["tasks"]]
        self.assertIn("judge", ids)
        self.assertIn("candidate-2", ids)


class ConversationAndCommand(unittest.TestCase):
    """La question passe dans la conversation ; la réponse relance le travail relu."""

    def setUp(self):
        runs = ClarificationRuns("test_a_waiting_run_is_never_resumed_without_an_answer")
        runs.setUp()
        self.addCleanup(runs.tearDown)
        self.runs = runs
        self.status = runs.start([bench.GOOD, REVISED], [review(NAME_QUESTION), review()])

    def session(self):
        from session_launch import LaunchFlow

        said, controls, pending = [], [], []
        flow = LaunchFlow.__new__(LaunchFlow)
        flow.database = self.runs.runtime / "runtime.db"
        flow.session = SimpleNamespace(id="s")
        flow.store = SimpleNamespace(set_pending=lambda _id, value: pending.append(value),
                                     add_turn=lambda *args: None)
        flow.say = said.append
        flow._ask = lambda question, value: (said.append(question), pending.append(value))
        flow.reply = lambda lines, *_args, **_kwargs: said.extend(lines)
        flow._run_control = lambda command, run_id: controls.append(
            (command, self.runs.coordinator.resume(run_id).outcome["result"]))
        flow._run_state = lambda run_id: self.runs.store.get_run(run_id).state.value
        flow._propose_commit = lambda **kwargs: said.append("commit proposé")
        return flow, said, controls, pending

    def test_the_question_is_natural_and_the_answer_resumes_the_work(self):
        flow, said, controls, pending = self.session()
        self.assertTrue(flow._ask_clarification(self.status.run.id))
        self.assertIn("j'ai besoin d'une précision", said[0])
        self.assertIn("2. OK", said[0])
        self.assertEqual(pending[-1], {"kind": "clarification_answer",
                                       "run_id": self.status.run.id})
        self.assertTrue(flow._clarification_answer(pending[-1], "la deuxième, OK"))
        self.assertEqual(controls, [("resume", "approved")])
        self.assertIn("commit proposé", said)

    def test_yes_keeps_the_current_choice_and_no_alone_chooses_nothing(self):
        flow, said, controls, pending = self.session()
        flow._ask_clarification(self.status.run.id)
        self.assertTrue(flow._clarification_answer(pending[-1], "non"))
        self.assertEqual(controls, [])  # la question reste posée
        self.assertTrue(flow._clarification_answer(pending[-1], "oui"))
        self.assertIn("confirmé", "\n".join(said))
        self.assertEqual(controls, [("resume", "approved")])
        self.assertEqual(self.runs.agents.phases("revision"), [])

    def test_the_answer_command_records_then_resumes(self):
        import potato

        with mock.patch.object(potato, "run_runtime_command") as resumed, \
                mock.patch("builtins.print") as printed:
            clarification.run_answer_command([self.status.run.id, "OK", "--runtime-root",
                                              str(self.runs.runtime)])
        self.assertEqual(resumed.call_args.args[0], "resume")
        self.assertIn("révisé", " ".join(str(call.args[0]) for call in printed.call_args_list))


if __name__ == "__main__":
    unittest.main()
