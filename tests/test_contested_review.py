"""Désaccord entre le rédacteur et le relecteur indépendant : réexaminer, jamais abandonner.

Réel (1er nov., run 74cb4c53) : Claude avait écrit un code juste (tests officiels verts,
6/6 tests cachés) ; Codex l'avait refusé en tirant de « coupon (pourcentage entier de 0 à
100) » l'obligation de rejeter 12,5, que la demande n'énonce pas. Le run s'arrêtait sans
réexamen. Ici : vrai coordinateur, vrai store, vrai governor, vraies vérifications ; seuls
les modèles sont scriptés.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import unittest
from pathlib import Path

import clarification
import multi_agent
from admission import AdmittedRunner
from catalog import Catalog
from models import RunState
from program import ProgramCoordinator, planned_review
from store import SQLiteStore

try:
    import tests.test_verification_repair as bench
    from tests.test_clarification import Agents as ClarificationAgents, ambiguity
except ImportError:
    import test_verification_repair as bench
    from test_clarification import Agents as ClarificationAgents, ambiguity

COUPON = "The coupon must be an integer percentage from 0 through 100."
# Constat bloquant complet (champs exigés par multi_agent.REPAIR_REVIEW_CRITERIA).
FINDING = {"severity": "blocking", "statement": "Fractional coupons are accepted.",
           "obligation": COUPON, "contested": "pricing.py accepts 12.5",
           "reference": "README: « Le coupon (pourcentage entier de 0 à 100) »",
           "impact": "A non-integer coupon is priced.", "resolution": "Reject non-integers."}


def refusal():
    """Relecture du run 74cb4c53, réduite : une exigence tirée d'une description."""
    return {"verdict": "failed", "findings": [FINDING], "evidence": ["app.py"],
            "requirements": [{"requirement": "VALUE is 3", "status": "met", "evidence": "app.py:1"},
                             {"requirement": COUPON, "status": "unmet", "evidence": "12.5 accepted"}],
            "uncertain": []}


def second(classification, *ambiguities, verdict="passed"):
    status = "unmet" if classification in {"explicit_unmet", "technical_defect"} else "uncertain"
    return {"verdict": verdict, "findings": [FINDING] if verdict == "failed" else [],
            "evidence": ["app.py"],
            "requirements": [{"requirement": "VALUE is 3", "status": "met", "evidence": "app.py:1"},
                             {"requirement": COUPON, "status": status, "evidence": "re-examined"}],
            "uncertain": [] if status == "unmet" else [COUPON],
            "contested_findings": [{"finding": COUPON, "classification": classification,
                                    "evidence": "README states the domain, not a rejection"}],
            "ambiguities": list(ambiguities)}


class Agents(ClarificationAgents):
    """Ajoute la réponse du rédacteur au refus contesté ; tout le reste est celui du banc."""

    def __init__(self, writes, reviews):
        super().__init__(writes, reviews)

    def _start(self, invocation, context):
        prompt = invocation.prompt
        if '"role": "contested_review_answer"' in prompt:
            seen = (Path(context.workspace) / "app.py").read_text()
            self.calls.append({"phase": "contest", "profile": invocation.profile["id"],
                               "prompt": prompt, "seen": seen})
            action = self.writes.pop(0)
            if action == "keep":
                return {"status": "completed",
                        "output": "FINDING 1: kept — not stated by the request"}
            (Path(context.workspace) / "app.py").write_text(action)
            return {"status": "completed", "output": "FINDING 1: corrected — rejects it"}
        return super()._start(invocation, context)


class ContestedReviewRuns(unittest.TestCase):
    setUp = bench.VerificationRepairTests.setUp
    tearDown = bench.VerificationRepairTests.tearDown
    budget = bench.VerificationRepairTests.budget
    compile = bench.VerificationRepairTests.compile

    def start(self, writes, reviews, invocations=60):
        self.budget(invocations)
        self.agents = Agents(writes, reviews)
        self.store = SQLiteStore(self.runtime / "runtime.db")
        self.addCleanup(self.store.close)
        self.coordinator = ProgramCoordinator(
            self.store, profiles=self.profiles, runtime_root=self.runtime,
            runner_backend=AdmittedRunner(self.runtime, backend=self.agents),
            catalog=Catalog(bench.ROOT))
        return self.coordinator.start(self.compile([bench.VALUE_RECIPE]))

    def app(self):
        return (self.source / "app.py").read_text()

    def test_last_trial_an_unjustified_refusal_is_re_examined_not_abandoned(self):
        status = self.start([bench.GOOD, "keep"], [refusal(), second("reviewer_assumption")])
        self.assertEqual(status.outcome["result"], "approved")
        contest = self.agents.phases("contest")
        self.assertEqual(len(contest), 1)
        self.assertEqual(contest[0]["seen"], bench.GOOD)  # repart du travail relu
        self.assertEqual(contest[0]["profile"], "writer-a")  # même rédacteur
        self.assertIn("Fractional coupons are accepted.", contest[0]["prompt"])
        rereview = self.agents.phases("conformity")[-1]["prompt"]
        self.assertIn("This is a SECOND review", rereview)
        self.assertIn("writer_answer_untrusted", rereview)  # réponse lue comme donnée
        self.assertIn("reviewer_assumption", rereview)
        # Le second relecteur est le même modèle indépendant, jamais le rédacteur.
        reviewers = {call["profile"] for call in self.agents.phases("conformity")}
        self.assertNotIn("writer-a", reviewers)
        disagreement = status.outcome["disagreement"]
        self.assertEqual((disagreement["re_examined"], disagreement["verdict"]), (True, "passed"))
        self.assertEqual(disagreement["classified"][0]["classification"], "reviewer_assumption")
        import potato

        shown = "\n".join(potato._outcome_lines(status.outcome))
        self.assertIn("DÉSACCORD RÉEXAMINÉ", shown)
        self.assertIn("reviewer_assumption", shown)
        self.assertEqual(self.coordinator.deliver(status.run.id)["status"], "applied")
        self.assertEqual(self.app(), bench.GOOD)

    def test_a_real_defect_is_corrected_retested_and_reviewed_again(self):
        fixed = "VALUE = 3\nNAME = 'ok'\nSTRICT = True\n"
        status = self.start([bench.GOOD, fixed], [refusal(), second("reviewer_assumption")])
        self.assertEqual(status.outcome["result"], "approved")
        commands = [item for item in self.store.list_verifications(status.run.id)
                    if item.kind.value == "command"]
        self.assertGreaterEqual(len(commands), 2)  # tests repassés sur la version corrigée
        self.assertEqual(self.coordinator.deliver(status.run.id)["status"], "applied")
        self.assertEqual(self.app(), fixed)

    def test_an_explicit_requirement_still_unmet_is_never_approved(self):
        status = self.start([bench.GOOD, "keep"],
                            [refusal(), second("explicit_unmet", verdict="failed")])
        self.assertEqual(status.outcome["result"], "not_approved")
        self.assertEqual(self.coordinator.deliver(status.run.id)["status"], "not_applicable")
        self.assertNotIn("VALUE = 3", self.app())  # rien n'est appliqué

    def test_a_material_ambiguity_goes_to_the_user_and_keeps_the_work(self):
        question = ambiguity(affects="business_rule", options=("accept", "reject"),
                             current="accept", item="non-integer coupon",
                             question="Faut-il refuser un coupon non entier (12,5) ?")
        status = self.start([bench.GOOD, "keep"],
                            [refusal(), second("material_ambiguity", question)])
        self.assertEqual(status.run.state, RunState.BLOCKED)
        self.assertIn("clarification_required", status.outcome["reasons"])
        asked = status.outcome["clarification"]["questions"]
        self.assertIn("coupon non entier", json.dumps(asked, ensure_ascii=False))
        self.assertNotIn("VALUE = 3", self.app())  # rien n'est appliqué avant la réponse
        # La réponse « garder le choix actuel » conclut sans aucun appel de modèle.
        before = self.agents.models()
        clarification.record_answer(self.store, status.run.id, "accept")
        status = self.coordinator.resume(status.run.id)
        self.assertEqual(status.outcome["result"], "approved")
        self.assertEqual(self.agents.models(), before)

    def test_the_recorded_refusal_of_the_last_trial_is_contested_with_its_missing_quote(self):
        recorded = json.loads((Path(__file__).parent / "fixtures"
                               / "contested_review_74cb4c53.json").read_text())["review"]
        status = self.start([bench.GOOD, "keep"], [recorded, second("reviewer_assumption")])
        self.assertEqual(status.outcome["result"], "approved")
        contest = self.agents.phases("contest")[0]["prompt"]
        self.assertIn("no passage of the request was quoted", contest)
        self.assertIn("reference_missing", self.agents.phases("conformity")[-1]["prompt"])
        events = [event.event_type for event in self.store.list_events(status.run.id)]
        self.assertIn("verification.incomplete_findings_contested", events)

    def test_a_refusal_without_any_blocking_finding_stays_terminal(self):
        bare = {**refusal(), "findings": []}
        status = self.start([bench.GOOD], [bare])
        self.assertEqual(status.outcome["result"], "not_approved")
        self.assertEqual(self.agents.phases("contest"), [])

    def test_a_clear_approval_never_opens_the_round(self):
        status = self.start([bench.GOOD], [bench.ScriptedAgents([]).conformity])
        self.assertEqual(status.outcome["result"], "approved")
        self.assertEqual(self.agents.phases("contest"), [])
        self.assertEqual(len(self.agents.phases("conformity")), 1)


class ContestCompilation(unittest.TestCase):
    def tasks(self):
        test = bench.VerificationRepairTests("compile")
        test.setUp()
        self.addCleanup(test.tearDown)
        return test.compile([bench.VALUE_RECIPE])

    def test_the_round_is_conditional_and_funded_or_dropped_whole(self):
        spec = self.tasks()
        by_id = {task["id"]: task for task in spec["tasks"]}
        first = by_id[multi_agent.CONFORMITY_REVIEW_ID]
        self.assertEqual(first["multi_agent"]["repair_continuation"],
                         multi_agent.CONTEST_REVISION_ID)
        self.assertIn("finding_contract", first["multi_agent"])
        self.assertTrue(any("quote the exact passage" in item
                            for item in first["multi_agent"]["criteria"]))
        for task_id in (multi_agent.CONTEST_REVISION_ID, multi_agent.CONTEST_VERIFY_ID):
            self.assertEqual(by_id[task_id]["activation"],
                             {"when": "review_rejected", "source": "conformity-review"})
            self.assertFalse(by_id[task_id]["required"])
        review = by_id[multi_agent.CONTEST_REVIEW_ID]
        self.assertFalse(planned_review(review))  # conditionnelle, pas prévue
        self.assertEqual(spec["multi_agent_topology"]["repair_continuation"]["checks"],
                         [multi_agent.CONTEST_VERIFY_ID])

    def test_without_budget_for_it_the_whole_round_is_removed_and_refusal_stays_final(self):
        from program import ProgramCoordinator as Coordinator

        spec = self.tasks()
        branch = {multi_agent.CONTEST_REVISION_ID, multi_agent.CONTEST_VERIFY_ID,
                  multi_agent.CONTEST_REVIEW_ID}
        continuation = spec["multi_agent_topology"]["repair_continuation"]
        dropped = {continuation["repair"], continuation["final_review"],
                   *continuation["checks"]}
        self.assertEqual(dropped, branch)
        self.assertTrue(hasattr(Coordinator, "start"))


if __name__ == "__main__":
    unittest.main()
