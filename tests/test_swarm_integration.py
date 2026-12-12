"""Les spécialistes du MissionPlan remplacent le fan-out natif, sans le doubler."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import tempfile
import unittest
from pathlib import Path

import execution_roles
import multi_agent
from multi_agent import SWARM_COMPATIBLE_METHODS, compile_multi_agent_tasks
from swarm_report import SpecialistOutput, reduce_outputs

ROOT = Path(__file__).resolve().parent.parent
WORKSPACE = str(ROOT)


def unit(specialist_id, scope, *, required=False, capabilities=None, write=False,
         profile=None):
    return {
        "id": specialist_id,
        "objective": json.dumps({
            "specialist_id": specialist_id,
            "focus": f"question about {specialist_id}",
            "why_separate": "its own material",
            "scope": list(scope),
            "evidence_needed": ["file and line references"],
            "exclusions": ["do not change any file"],
            "stop_condition": "stop once explained or ruled out",
        }, ensure_ascii=False, sort_keys=True),
        "required_capabilities": list(
            capabilities or ["read_workspace", "structured_output"]
        ),
        "preferred_profile": profile, "write": write, "wave": 1,
        "required": required,
    }


def compiled(methodology, units, *, request="pourquoi ce défaut", complexity="high"):
    plan = {"topology": "swarm" if units else "solo", "complexity": complexity}
    if units:
        plan["units"] = units
    return compile_multi_agent_tasks(
        methodology, request=request, repository_path=WORKSPACE, routing_plan=plan,
    )


def ids(compilation):
    return [task["id"] for task in compilation.tasks]


class NoSwarmKeepsHistoryTests(unittest.TestCase):
    """A — sans spécialistes, le comportement des méthodologies ne bouge pas."""

    def test_why_without_specialists_keeps_its_native_fanout(self):
        result = compiled("why", [])
        self.assertTrue(any(item.startswith("investigate-") for item in ids(result)))
        self.assertFalse(any(item.startswith("specialist-") for item in ids(result)))
        self.assertIn("causal-synthesis", ids(result))
        self.assertIn("final-verification", ids(result))
        self.assertFalse(result.topology["swarm_planned"])
        self.assertTrue(result.topology["fallback_generic_fanout"])

    def test_how_without_specialists_keeps_its_native_fanout(self):
        result = compiled("how", [], request="comment fonctionne ce module")
        self.assertTrue(any(item.startswith("explore-") for item in ids(result)))
        self.assertFalse(any(item.startswith("specialist-") for item in ids(result)))


class SpecialistsReplaceTheFanoutTests(unittest.TestCase):
    """B, C — les spécialistes prennent la place, ils ne s'ajoutent pas."""

    UNITS = [unit("concurrency", ["worker.py"]), unit("external_api", ["notifier.py"])]

    def test_why_runs_exactly_the_planned_specialists(self):
        result = compiled("why", self.UNITS)
        acquisition = [item for item in ids(result)
                       if item not in {"causal-synthesis", "final-verification",
                                       "candidate-repair", "final-verification-repair"}]
        self.assertEqual(acquisition,
                         ["specialist-concurrency", "specialist-external_api"])

    def test_no_generic_investigator_survives_beside_a_specialist(self):
        result = compiled("why", self.UNITS)
        self.assertFalse(any(item.startswith("investigate-") for item in ids(result)))
        self.assertEqual(result.topology["fanout"], 2)

    def test_how_applies_the_same_substitution(self):
        result = compiled("how", self.UNITS, request="comment fonctionne ce module")
        acquisition = [item for item in ids(result)
                       if item not in {"synthesize", "final-verification",
                                       "candidate-repair", "final-verification-repair"}]
        self.assertEqual(acquisition,
                         ["specialist-concurrency", "specialist-external_api"])
        self.assertFalse(any(item.startswith("explore-") for item in ids(result)))

    def test_the_methodology_keeps_its_synthesis_and_its_verification(self):
        result = compiled("why", self.UNITS)
        synthesis = next(t for t in result.tasks if t["id"] == "causal-synthesis")
        verification = next(t for t in result.tasks if t["id"] == "final-verification")
        self.assertEqual(synthesis["multi_agent"]["role"], "causal_synthesizer")
        self.assertEqual(verification["multi_agent"]["role"], "final_verifier")
        # La synthèse ne dépend que des spécialistes réellement compilés.
        self.assertEqual(sorted(synthesis["depends_on"]),
                         ["specialist-concurrency", "specialist-external_api"])
        # Le contrat de la méthodologie est conservé mot pour mot, et la
        # synthèse reçoit en plus les deux décisions que seule elle peut
        # prendre : le statut global des hypothèses, et ce qui est réellement
        # obligatoire pour conclure.
        self.assertEqual(
            sorted(synthesis["multi_agent"]["output_contract"]),
            ["conclusion", "established_facts", "evidence", "global_hypotheses",
             "hypotheses", "plausible_reasons", "proven_historical_reasons",
             "required_questions", "reservations_carried", "sources_consulted",
             "unknowns"],
        )
        # Sans spécialistes, le contrat ne bouge pas d'un champ.
        solo = next(t for t in compiled("why", []).tasks
                    if t["id"] == "causal-synthesis")
        self.assertEqual(
            sorted(solo["multi_agent"]["output_contract"]),
            ["conclusion", "established_facts", "evidence", "hypotheses",
             "plausible_reasons", "proven_historical_reasons", "reservations_carried",
             "sources_consulted", "unknowns"],
        )

    def test_the_budget_matches_the_real_number_of_tasks(self):
        with_specialists = compiled("why", self.UNITS)
        without = compiled("why", [])
        # Parcours prévu : la correction conditionnelle n'est engagée qu'après un refus.
        model_tasks = lambda item: [
            task for task in item.tasks if task["kind"] == "agent_readonly"
            and not isinstance(task.get("activation"), dict)
        ]
        # Exactement les spécialistes, plus la synthèse et la vérification.
        self.assertEqual(len(model_tasks(with_specialists)), len(self.UNITS) + 2)
        # Et jamais plus cher que le fan-out générique qu'ils remplacent.
        self.assertLessEqual(len(model_tasks(with_specialists)),
                             len(model_tasks(without)))

    def test_four_specialists_stay_four_tasks(self):
        units = [unit(f"axis-{index}", [f"file-{index}.py"]) for index in range(4)]
        result = compiled("why", units)
        acquisition = [item for item in ids(result) if item.startswith("specialist-")]
        self.assertEqual(len(acquisition), 4)


class IncompatibleMethodologyTests(unittest.TestCase):
    """D — aucun branchement silencieux sur une méthodologie non compatible."""

    UNITS = [unit("concurrency", ["worker.py"]), unit("external_api", ["notifier.py"])]

    def test_the_compatible_set_is_explicit(self):
        self.assertEqual(SWARM_COMPATIBLE_METHODS, {"how", "why"})

    def test_a_review_methodology_keeps_its_own_reviewers(self):
        result = compiled("interrogate", self.UNITS, request="review ce changement")
        self.assertFalse(any(item.startswith("specialist-") for item in ids(result)))
        self.assertTrue(any(item.startswith("review-") for item in ids(result)))

    def test_the_fallback_is_recorded_with_its_reason(self):
        result = compiled("interrogate", self.UNITS, request="review ce changement")
        self.assertTrue(result.topology["swarm_planned"])
        self.assertFalse(result.topology["swarm_executed"])
        self.assertTrue(result.topology["fallback_generic_fanout"])
        self.assertIn("fallback_reason", result.topology)
        self.assertEqual(result.topology["specialists_executed"], [])

    def test_an_architecture_methodology_is_not_hijacked(self):
        result = compiled("architect", self.UNITS,
                          request="compare deux approches d'architecture")
        self.assertFalse(any(item.startswith("specialist-") for item in ids(result)))
        self.assertFalse(result.topology["swarm_executed"])


class SpecialistAuthorityTests(unittest.TestCase):
    """E, F — le compilateur applique le brief, il ne l'élargit jamais."""

    def test_a_specialist_asking_to_write_is_refused(self):
        with self.assertRaises(ValueError):
            compiled("why", [unit("a", ["x.py"], write=True), unit("b", ["y.py"])])

    def test_a_specialist_asking_extra_capabilities_is_refused(self):
        greedy = unit("a", ["x.py"],
                      capabilities=["read_workspace", "execute_commands"])
        with self.assertRaises(ValueError):
            compiled("why", [greedy, unit("b", ["y.py"])])

    def test_every_specialist_task_stays_readonly(self):
        result = compiled("why", [unit("a", ["x.py"]), unit("b", ["y.py"])])
        for task in result.tasks:
            if task["id"].startswith("specialist-"):
                self.assertEqual(sorted(task["required_capabilities"]),
                                 ["read_workspace", "structured_output"])

    def test_a_required_specialist_stays_required(self):
        result = compiled("why", [unit("a", ["x.py"], required=True),
                                  unit("b", ["y.py"])])
        by_id = {task["id"]: task for task in result.tasks}
        self.assertTrue(by_id["specialist-a"]["required"])
        self.assertFalse(by_id["specialist-b"]["required"])
        self.assertTrue(
            by_id["specialist-a"]["multi_agent"]["specialist"]["required_for_conclusion"]
        )

    def test_a_preselected_profile_is_carried_not_replaced(self):
        result = compiled("why", [unit("a", ["x.py"], profile="profile-chosen"),
                                  unit("b", ["y.py"])])
        by_id = {task["id"]: task for task in result.tasks}
        self.assertEqual(by_id["specialist-a"]["profile"], "profile-chosen")

    def test_the_brief_travels_unchanged_to_the_task(self):
        source = unit("a", ["x.py", "y.py"])
        result = compiled("why", [source, unit("b", ["z.py"])])
        task = next(t for t in result.tasks if t["id"] == "specialist-a")
        self.assertEqual(task["objective"], source["objective"])
        brief = task["multi_agent"]["specialist"]
        self.assertEqual(brief["specialist_id"], "a")
        self.assertEqual(brief["scope"], ["x.py", "y.py"])
        self.assertEqual(task["multi_agent"]["execution_role"],
                         execution_roles.INVESTIGATOR)
        self.assertEqual(
            execution_roles.resolve_role(task, task["kind"]),
            execution_roles.INVESTIGATOR,
        )


class ProvenanceTests(unittest.TestCase):
    """J — aucune revendication de swarm sans tâches spécialistes compilées."""

    def test_planned_and_executed_are_reported_separately(self):
        units = [unit("concurrency", ["worker.py"]), unit("external_api", ["n.py"])]
        result = compiled("why", units)
        self.assertEqual(result.topology["specialists_planned"],
                         ["concurrency", "external_api"])
        self.assertEqual(result.topology["specialists_executed"],
                         ["concurrency", "external_api"])
        self.assertEqual(result.topology["specialist_tasks"],
                         ["specialist-concurrency", "specialist-external_api"])
        self.assertTrue(result.topology["swarm_executed"])

    def test_nothing_planned_claims_nothing(self):
        result = compiled("why", [])
        self.assertEqual(result.topology["specialists_planned"], [])
        self.assertEqual(result.topology["specialists_executed"], [])
        self.assertFalse(result.topology["swarm_planned"])
        self.assertFalse(result.topology["swarm_executed"])


class MechanicalReportOnExecutedTasksTests(unittest.TestCase):
    """I — le rapport décrit ce qui a tourné, pas ce qui était prévu."""

    def test_a_missing_specialist_is_a_gap_never_a_contribution(self):
        report = reduce_outputs([
            SpecialistOutput.from_payload(
                "concurrency", "completed", False,
                {"facts": ["the lock is released too early"],
                 "evidence": ["worker.py:8"]},
            ),
            SpecialistOutput(
                specialist_id="external_api", status="failed", required=False,
                error_code="specialist_produced_no_authoritative_output",
            ),
        ])
        self.assertEqual([item["finding"] for item in report.established],
                         ["the lock is released too early"])
        self.assertEqual(report.coverage["failed"], ["external_api"])
        self.assertEqual(report.coverage["completed"], 1)
        self.assertNotIn("external_api",
                         [item["specialist_id"] for item in report.unique_contributions])

    def test_a_required_specialist_loss_is_visible(self):
        report = reduce_outputs([
            SpecialistOutput.from_payload("a", "completed", False,
                                          {"facts": ["f"], "evidence": ["x:1"]}),
            SpecialistOutput(specialist_id="b", status="failed", required=True,
                             error_code="provider_unavailable"),
        ])
        self.assertEqual(report.coverage["failed_required"], ["b"])

    def test_a_methodology_contract_is_reduced_without_loss(self):
        report = reduce_outputs([
            SpecialistOutput.from_payload(
                "persistence", "completed", False,
                {"facts": ["claim() never commits"], "evidence": ["queue_store.py:22"],
                 "hypotheses": [], "unknowns": ["how many processes run"],
                 "ruled_out": ["the retry duplicates the call"]},
            ),
            SpecialistOutput.from_payload(
                "external_api", "completed", False,
                {"facts": ["the retry duplicates the call"], "evidence": ["n.py:17"]},
            ),
        ])
        self.assertEqual(len(report.established), 2)
        texts = [item["contradiction"] for item in report.contradictions]
        self.assertTrue(any("ruled out" in item for item in texts))
        self.assertIn("how many processes run", [item["gap"] for item in report.gaps])


class IntegrationPurityTests(unittest.TestCase):
    FORBIDDEN = ("claude", "codex", "grok", "openai", "anthropic", "xai", "cursor",
                 "gpt", "gemini", "deepseek", "llama", "mistral")

    def test_the_integration_names_no_provider(self):
        text = (ROOT / "multi_agent.py").read_text(encoding="utf-8").lower()
        for marker in self.FORBIDDEN:
            self.assertNotIn(marker, text)

    def test_the_mission_outcome_fix_is_untouched(self):
        import mission

        self.assertEqual(mission.DELIVERY_NOT_READY, "delivery_not_ready")
        stage = mission.MissionStage(
            id="main", methodology="m", task_type="t", write_intent=True,
            objective="o", mandatory_verification=True,
        )
        verdict, cause = mission.evaluate_stage(stage, {
            "execution": "finished",
            "result": {"status": "verified",
                       "why": ["all_required_business_verifications_passed"]},
            "delivery": {"applicable": True, "status": "NOT_READY", "why": []},
        })
        self.assertEqual(verdict, mission.PENDING_APPROVAL)
        self.assertEqual(cause, mission.DELIVERY_NOT_READY)


if __name__ == "__main__":
    unittest.main()
