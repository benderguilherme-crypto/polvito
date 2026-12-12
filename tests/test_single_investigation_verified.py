"""Enquête en lecture seule vérifiée et réponse consultable (essai B, 7 nov., run a1df95a8).

Réel : « Analyse en lecture seule … pourquoi … Réponds uniquement en JSON, avec exactement
les champs cause, correctif et risques » partait en figure-it-out à un seul modèle,
« FINISHED WITHOUT VERIFICATION », et sa réponse (JSON valide, 12 risques) n'était affichée
ni par le lancement ni par `potato report`.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import potato
import session_synthesis
from routing import PlanValidationError, SwarmUnit, TaskPlan, TeamPlan
from store import SQLiteStore

REQUEST = ("Analyse en lecture seule, sans rien modifier, pourquoi des clients ont été "
           "débités deux ou trois fois (voir docs/INCIDENT.md). Réponds uniquement en JSON, "
           "avec exactement les champs cause, correctif et risques ; risques est une liste "
           "d'au moins huit risques distincts du correctif proposé.")
ANSWER = {"cause": "relance après délai dépassé sans clé d'idempotence",
          "correctif": "clé d'idempotence stable, persistée avant le premier débit",
          "risques": [f"risque {index}" for index in range(1, 13)]}


def plan(topology="solo", *, needs_write=False, reviewer=None, synthesizer=None, units=()):
    return TaskPlan(
        task_type="investigation", complexity="medium", risk="medium", topology=topology,
        needs_write=needs_write, playbooks=("figure-it-out",),
        team=TeamPlan(candidates=("codex-default",), writer=None, reviewer=reviewer,
                      judge=None, synthesizer=synthesizer),
        capabilities=("read_workspace", "structured_output"), reason="test", units=units)


VERIFIED = plan("swarm", reviewer="claude-default", synthesizer="grok-default", units=(
    SwarmUnit(id="investigation", objective=REQUEST,
              required_capabilities=("read_workspace", "structured_output"),
              preferred_profile="codex-default", write=False),))


class Router:
    def __init__(self, result=VERIFIED):
        self.result, self.calls = result, []

    def plan_specialists(self, request, **options):
        self.calls.append((request, options))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class SoloInvestigationIsVerified(unittest.TestCase):
    POOL = ("claude-default", "codex-default", "grok-default")

    def convert(self, current, *, router=None, methodology="figure-it-out", pool=POOL):
        router = router or Router()
        with mock.patch.object(potato, "_MODEL_SELECTION", pool):
            return potato._verified_single_investigation(
                current, router, REQUEST, Path("."), methodology, "investigation"), router

    def test_a_solo_read_only_investigation_gets_a_specialist_synthesis_and_verifier(self):
        converted, router = self.convert(plan())
        self.assertIs(converted, VERIFIED)
        request, options = router.calls[0]
        self.assertEqual(request, REQUEST)
        # La question seule : le format exigé revient à la synthèse (run 0b4a43e6, 8 nov.).
        self.assertEqual(options["units"], [{"id": "investigation", "write": False,
                                             "objective": REQUEST.split(" Réponds")[0]}])
        self.assertEqual(options["methodology"], "figure-it-out")
        # Le relecteur vient de la sélection existante, distinct de la synthèse.
        self.assertNotEqual(converted.team.reviewer, converted.team.synthesizer)

    def test_the_converted_plan_compiles_as_a_verified_swarm(self):
        import multi_agent

        converted, _ = self.convert(plan())
        payload = {"topology": converted.topology, "needs_write": converted.needs_write,
                   "units": [unit.__dict__ for unit in converted.units]}
        self.assertTrue(multi_agent.is_verified_swarm("figure-it-out", payload))

    def test_writes_other_methods_swarms_and_single_model_pools_are_untouched(self):
        for current, methodology, pool in (
                (plan(needs_write=True), "figure-it-out", self.POOL),
                (plan(), "how", self.POOL),
                (VERIFIED, "figure-it-out", self.POOL),
                (plan(), "figure-it-out", ("codex-default",))):
            with self.subTest(methodology=methodology, topology=current.topology):
                converted, router = self.convert(current, methodology=methodology, pool=pool)
                self.assertIs(converted, current)
                self.assertEqual(router.calls, [])

    def test_without_an_independent_verifier_the_router_plan_stays_and_it_is_said(self):
        same = plan("swarm", reviewer="grok-default", synthesizer="grok-default",
                    units=VERIFIED.units)
        for router in (Router(same), Router(PlanValidationError("no validated profile"))):
            with self.subTest(result=type(router.result).__name__), \
                    mock.patch("builtins.print") as said:
                converted, _ = self.convert(plan(), router=router)
            self.assertEqual(converted.topology, "solo")
            self.assertIn("non vérifiée", " ".join(str(call) for call in said.call_args_list))


class TheRequiredFormatBelongsToTheSynthesis(unittest.TestCase):
    """Réel (8 nov., run 0b4a43e6) : l'enquêteur a rendu cause/correctif/risques au lieu
    de son contrat (findings, evidence, unknowns) ; le run a été bloqué."""

    def rule(self, role, request=REQUEST):
        import program
        from types import SimpleNamespace

        return program._producer_format_rule(SimpleNamespace(spec={"request": request}), role)

    def test_producers_are_told_to_keep_their_own_contract(self):
        for role in ("investigator", "explorer"):
            with self.subTest(role=role):
                rule = " ".join(self.rule(role))
                self.assertIn("cause, correctif, risques", rule)
                self.assertIn("return your own output contract", rule)

    def test_the_synthesis_verifier_and_free_requests_get_no_such_rule(self):
        for role in ("swarm_synthesizer", "final_verifier", "repair_producer"):
            self.assertEqual(self.rule(role), [])
        self.assertEqual(self.rule("investigator", "Pourquoi le cache expire-t-il ?"), [])

    def test_the_specialist_objective_keeps_a_free_request_whole(self):
        free = "Pourquoi le cache expire-t-il trop tôt ? Cite les fichiers."
        self.assertEqual(potato._investigation_focus(free), free)


class TheFormatBriefMatchesTheAlignedContract(unittest.TestCase):
    """Réel (8 nov., run db5d389b) : contrat aligné sur la demande (cause, correctif,
    risques à la racine) mais consigne « mets l'objet dans conclusion » ; la synthèse a
    suivi la consigne et son propre contrat l'a refusée. Une seule règle désormais."""

    TEMPLATE = ("Conçois l'architecture du cache. Réponds uniquement par un objet JSON de la "
                'forme exacte {"choice": "...", "reason": "..."}.')

    def brief(self, role, request=REQUEST):
        import program
        from types import SimpleNamespace

        run = SimpleNamespace(spec={"request": request}, id="run")
        # Une réparation reçoit la synthèse qu'elle corrige, comme dans un run réel.
        inputs = [{"role": "swarm_synthesizer"}] if role == "repair_producer" else []
        return program.DefaultProgramExecutor._required_format_checks(
            run, role, {"methodology": "figure-it-out", "role": role}, inputs)[0][
                "required_output_format"]

    def test_the_aligned_contract_and_every_instruction_agree_on_the_top_level(self):
        import multi_agent

        tasks = multi_agent.compile_multi_agent_tasks(
            "figure-it-out", request=REQUEST, repository_path=".",
            routing_plan={"topology": "swarm", "needs_write": False,
                          "units": [{"id": "investigation", "objective": "pourquoi",
                                     "write": False, "preferred_profile": "codex-default",
                                     "required_capabilities": ["read_workspace"]}],
                          "team": {"synthesizer": "grok-default",
                                   "reviewer": "claude-default"}})
        synthesis = next(task for task in tasks.tasks
                         if task["multi_agent"].get("role") == "swarm_synthesizer")
        contract = synthesis["multi_agent"]["output_contract"]
        self.assertTrue({"cause", "correctif", "risques"} <= set(contract))
        self.assertNotIn("conclusion", contract)
        for role in ("swarm_synthesizer", "repair_producer"):
            with self.subTest(role=role):
                brief = self.brief(role)
                self.assertIn("TOP LEVEL", brief)
                self.assertIn("never nested in `conclusion`", brief)

    def test_the_core_finding_asks_for_the_top_level_too(self):
        import explanation_checks

        self.assertEqual(explanation_checks.output_format_findings(ANSWER, REQUEST), [])
        [finding] = explanation_checks.output_format_findings(
            {"summary": "s", "conclusion": "prose"}, REQUEST)
        text = json.dumps(finding, ensure_ascii=False)
        self.assertIn("top level", text)
        self.assertNotIn("Put the required JSON object in `conclusion`", text)

    def test_a_template_only_format_keeps_the_conclusion_placement(self):
        self.assertIn("in a TOP-LEVEL field `conclusion`",
                      self.brief("architecture_synthesizer", self.TEMPLATE))


class TheRepairedReviewDecidesTheReport(unittest.TestCase):
    """Réel (8 nov., run aeda0339) : premier refus, réparation, vérification neuve réussie ;
    run APPROVED mais rapport détaillé « not_verified » (le premier refus comptait)."""

    def tasks(self, final_state="completed"):
        from types import SimpleNamespace

        def task(step, role, state="completed", **multi):
            return SimpleNamespace(step=step, kind="agent_readonly",
                                   state=SimpleNamespace(value=state),
                                   metadata={"multi_agent": {"role": role, **multi}})
        return [task("synthesize", "swarm_synthesizer"),
                task("final-verification", "final_verifier", reviewed_task="synthesize",
                     repair_continuation="candidate-repair"),
                task("candidate-repair", "repair_producer"),
                task("final-verification-repair", "final_verifier", final_state,
                     reviewed_task="candidate-repair")]

    def superseded(self, tasks):
        from verification_repair import superseded_verifications

        return superseded_verifications(tasks, lambda task: task.step)

    def test_the_first_review_is_superseded_by_the_repair_review(self):
        self.assertEqual(self.superseded(self.tasks()), {"final-verification"})

    def test_without_a_finished_repair_review_the_first_verdict_still_decides(self):
        self.assertEqual(self.superseded(self.tasks("pending")), set())
        self.assertEqual(self.superseded(self.tasks()[:2]), set())


def runtime(synthesis, verdict):
    temporary = tempfile.TemporaryDirectory()
    root = Path(temporary.name)
    with SQLiteStore(root / "runtime.db") as store:
        run = store.create_run({"workflow": "program.v2c", "request": REQUEST}, {})
        for name, payload in (("synthesis", {"role": "swarm_synthesizer", "result": synthesis}),
                              ("verifier", {"role": "final_verifier",
                                            "result": {"verdict": verdict, "findings": []}})):
            location = root / f"{name}.json"
            location.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            store.record_artifact(run.id, "report", str(location))
    return temporary, root, run.id


class InvestigationAnswerIsConsultable(unittest.TestCase):
    def answer(self, synthesis, result, verdict="passed"):
        temporary, root, run_id = runtime(synthesis, verdict)
        with temporary:
            lines = session_synthesis.answer_lines(
                root, {"kind": "read", "id": run_id, "result": result})
            return lines, str(root / "synthesis.json")

    def test_an_approved_answer_is_the_whole_required_object(self):
        lines, location = self.answer(ANSWER, "approved")
        shown = lines[lines.index(session_synthesis.REQUIRED_ANSWER_TITLE) + 1]
        self.assertEqual(json.loads(shown), ANSWER)  # 12 risques, aucun coupé
        self.assertEqual(sorted(json.loads(shown)), ["cause", "correctif", "risques"])
        self.assertIn(f"{session_synthesis.FULL_ANSWER_LABEL} : {location}", lines)

    def test_an_unapproved_answer_stays_readable_with_its_status_never_as_certified(self):
        lines, location = self.answer(ANSWER, "not_approved", verdict="failed")
        self.assertNotIn(session_synthesis.REQUIRED_ANSWER_TITLE, lines)
        self.assertTrue(lines[1].startswith("RÉPONSE NON APPROUVÉE (résultat not_approved)"))
        shown = lines[lines.index(session_synthesis.UNAPPROVED_ANSWER_TITLE) + 1]
        self.assertEqual(json.loads(shown), ANSWER)
        self.assertIn(f"{session_synthesis.FULL_ANSWER_LABEL} : {location}", lines)

    def test_cuts_in_the_field_view_are_announced(self):
        lines, _ = self.answer(ANSWER, "approved")
        self.assertIn("- risques : (+6 autre(s) : voir potato report)", lines)
        long = dict(ANSWER, cause="x" * 5000)
        lines, _ = self.answer(long, "approved")
        self.assertTrue(any(line.endswith("…") for line in lines))
        self.assertIn("(éléments abrégés « … » : voir réponse intégrale (fichier du run))",
                      lines)
        shown = lines[lines.index(session_synthesis.REQUIRED_ANSWER_TITLE) + 1]
        self.assertEqual(json.loads(shown)["cause"], "x" * 5000)  # l'objet, jamais coupé

    def test_a_swarm_synthesis_in_its_own_shape_is_rendered(self):
        lines, _ = self.answer({"summary": "double débit par relance", "findings": [
            {"statement": "pas de clé", "location": "payments/checkout.py:15"}],
            "unknowns": ["contribution de la file"]}, "approved")
        self.assertIn("Conclusion : double débit par relance", lines)
        self.assertIn("- Inconnu : contribution de la file", lines)


if __name__ == "__main__":
    unittest.main()
