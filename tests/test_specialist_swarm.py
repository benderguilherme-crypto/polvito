"""Specialist Swarm : décomposer seulement quand ça apporte quelque chose."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import copy
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

import execution_roles
import mission
import swarm
from mission import EXPLORE, MAIN, REPAIR, UNDERSTAND, MissionBudget, MissionError, compile_mission
from performance import PerformanceSnapshot
from routing import IntelligenceRouter, reduce_unit_results, SwarmUnitResult
from selection import select_profile_for_role
from swarm import (
    SwarmError, compose_briefs, decide_decomposition, units_from, validate_briefs,
)
from swarm_report import SpecialistOutput, reduce_outputs

ROOT = Path(__file__).resolve().parent.parent


def workspace(directory, files):
    root = Path(directory) / "repo"
    root.mkdir()
    for name, content in files.items():
        (root / name).write_text(content, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(
        ["git", "-c", "user.email=a@b", "-c", "user.name=t", "commit", "-q", "-m", "x"],
        cwd=root, check=True,
    )
    return root


THREE_AXES = {
    "store.py": "import sqlite3\n\n\ndef save(row):\n    sqlite3.connect('a.db')\n",
    "worker.py": "import threading\n\nLOCK = threading.Lock()\n",
    "api_client.py": "import requests\n\n\ndef fetch(u):\n    return requests.get(u)\n",
}
FIVE_AXES = {
    **THREE_AXES,
    "auth.py": "import hmac\n\nPASSWORD = 'x'\n",
    "test_all.py": "import unittest\n\n\ndef test_a():\n    assert True\n",
}
SLOW_API = "pourquoi cette api devient lente avec la base de données en concurrence ?"


def profile(profile_id, family, *, write=False, quals=None):
    state = "validated" if write else "rejected"
    return {
        "id": profile_id, "adapter": f"adapter-{family}", "model": f"model-{profile_id}",
        "family": family, "auth_ref": f"auth-{profile_id}",
        "options": {"available": True, "qualifications": dict(quals or {"general": 0.5})},
        "capabilities": {
            "read_workspace": "validated", "structured_output": "validated",
            "review": "validated", "judge": "validated",
            "write_isolated_workspace": state, "execute_commands": state,
            "write_code": state,
        },
    }


def measurement(profile_id, key, ok, task_fail, dimension="role"):
    samples = ok + task_fail
    return {
        "profile_id": profile_id, "provider_id": f"p-{profile_id}",
        "dimension": dimension, "key": key, "sample_count": samples,
        "success_count": ok, "task_failure_count": task_fail, "infra_failure_count": 0,
        "success_rate": round(ok / samples, 6), "mean_duration_seconds": 1.0,
        "status": "measured", "provenance": {"record_count": samples},
    }


class DecompositionDecisionTests(unittest.TestCase):
    """La réponse par défaut est non, et chaque non s'explique."""

    def test_a_simple_task_stays_solo(self):
        with tempfile.TemporaryDirectory() as directory:
            root = workspace(directory, THREE_AXES)
            decision = decide_decomposition("corrige cette typo dans le readme", root)
        self.assertFalse(decision.needed)
        self.assertEqual(decision.as_dict()["swarm"], "swarm_not_needed")
        self.assertEqual(decision.axes, ())

    def test_three_independent_axes_produce_three_specialists(self):
        with tempfile.TemporaryDirectory() as directory:
            root = workspace(directory, THREE_AXES)
            decision = decide_decomposition(SLOW_API, root)
        self.assertTrue(decision.needed)
        self.assertEqual([axis.axis_id for axis in decision.axes],
                         ["concurrency", "external_api", "persistence"])
        for axis in decision.axes:
            self.assertTrue(axis.files)

    def test_a_named_axis_without_material_is_rejected_not_launched(self):
        with tempfile.TemporaryDirectory() as directory:
            root = workspace(directory, THREE_AXES)
            decision = decide_decomposition(
                SLOW_API + " et la performance mémoire", root
            )
        rejected = dict(decision.rejected)
        self.assertIn("performance", rejected)
        self.assertIn("no matching material", rejected["performance"])
        self.assertNotIn("performance", [axis.axis_id for axis in decision.axes])

    def test_a_keyword_alone_never_triggers_a_swarm(self):
        with tempfile.TemporaryDirectory() as directory:
            root = workspace(directory, {"readme.md": "rien\n"})
            decision = decide_decomposition(SLOW_API, root)
        self.assertFalse(decision.needed)

    def test_axes_that_read_the_same_material_are_merged(self):
        everything = "import sqlite3\nimport threading\nimport requests\n"
        with tempfile.TemporaryDirectory() as directory:
            root = workspace(directory, {"mono.py": everything})
            decision = decide_decomposition(SLOW_API, root)
        self.assertFalse(decision.needed)
        self.assertTrue(any("already covered by" in why
                            for _, why in decision.rejected))

    def test_the_fan_out_stays_bounded_at_four(self):
        with tempfile.TemporaryDirectory() as directory:
            root = workspace(directory, FIVE_AXES)
            decision = decide_decomposition(
                "analyse la securite, les tests, la concurrence, la base de "
                "données et l'api externe de ce système", root
            )
        self.assertTrue(decision.needed)
        self.assertLessEqual(len(decision.axes), swarm.MAX_SPECIALISTS)
        self.assertGreaterEqual(len(decision.axes), swarm.MIN_SPECIALISTS)


class BriefAuthorityTests(unittest.TestCase):
    """Proposer un brief n'est jamais s'accorder un droit."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = workspace(self.directory.name, THREE_AXES)
        self.decision = decide_decomposition(SLOW_API, self.root)
        self.briefs = compose_briefs(self.decision, parent_objective=SLOW_API)

    def tearDown(self):
        self.directory.cleanup()

    def test_each_brief_carries_its_whole_contract(self):
        for brief in self.briefs:
            for field in ("specialist_id", "focus", "why_separate", "scope",
                          "evidence_needed", "exclusions",
                          "required_for_conclusion", "stop_condition"):
                self.assertIn(field, brief.as_dict())
            self.assertTrue(brief.focus.strip())
            self.assertTrue(brief.stop_condition.strip())
            self.assertTrue(brief.scope)

    def test_the_scopes_are_not_copies_of_each_other(self):
        scopes = [set(brief.scope) for brief in self.briefs]
        for index, first in enumerate(scopes):
            for second in scopes[index + 1:]:
                self.assertNotEqual(first, second)

    def test_a_brief_never_holds_more_permissions_than_its_mission(self):
        validated = validate_briefs(
            self.briefs, parent_permissions=["read_workspace", "structured_output"],
            parent_objective=SLOW_API, workspace=self.root,
        )
        for brief in validated:
            self.assertLessEqual(set(brief.capabilities),
                                 {"read_workspace", "structured_output"})

    def test_a_specialist_asking_to_write_is_refused(self):
        from dataclasses import replace

        greedy = replace(self.briefs[0],
                         capabilities=("read_workspace", "write_isolated_workspace"))
        with self.assertRaises(SwarmError):
            validate_briefs(
                [greedy, *self.briefs[1:]],
                parent_permissions=["read_workspace", "structured_output",
                                    "write_isolated_workspace"],
                parent_objective=SLOW_API, workspace=self.root,
            )

    def test_a_source_outside_the_workspace_is_refused(self):
        from dataclasses import replace

        escaping = replace(self.briefs[0], scope=("../secrets.env",))
        with self.assertRaises(SwarmError):
            validate_briefs([escaping, *self.briefs[1:]],
                            parent_permissions=["read_workspace", "structured_output"],
                            parent_objective=SLOW_API, workspace=self.root)

    def test_a_fan_out_outside_its_bounds_is_refused(self):
        with self.assertRaises(SwarmError):
            validate_briefs(self.briefs[:1],
                            parent_permissions=["read_workspace", "structured_output"],
                            parent_objective=SLOW_API, workspace=self.root)

    def test_units_stay_readonly_and_single_wave(self):
        units = units_from(self.briefs, parent_objective=SLOW_API)
        for unit in units:
            self.assertFalse(unit["write"])
            self.assertEqual(unit["wave"], 1)
            self.assertEqual(sorted(unit["required_capabilities"]),
                             ["read_workspace", "structured_output"])
            # Le brief complet accompagne l'unité, il n'est pas résumé.
            payload = json.loads(unit["objective"])
            self.assertEqual(payload["parent_objective"], SLOW_API)
            self.assertIn("exclusions", payload)


class SpecialistSelectionTests(unittest.TestCase):
    """Model Intelligence choisit chaque spécialiste, sans aucun hardcode."""

    def setUp(self):
        self.inventory = {
            item["id"]: item for item in (
                profile("profile-one", "family-one"),
                profile("profile-two", "family-two"),
                profile("profile-three", "family-three"),
            )
        }

    def _router(self, snapshot=None):
        return IntelligenceRouter(self.inventory, snapshot=snapshot)

    def _units(self, identifiers):
        return [
            {"id": item, "objective": f"focus {item}",
             "required_capabilities": ["read_workspace", "structured_output"],
             "preferred_profile": None, "write": False, "wave": 1, "required": False}
            for item in identifiers
        ]

    def test_different_specialists_can_get_different_profiles(self):
        snapshot = PerformanceSnapshot({"min_samples": 3, "qualifications": [
            measurement("profile-one", "alpha", 38, 2),
            measurement("profile-two", "alpha", 18, 22),
            measurement("profile-three", "alpha", 17, 23),
            measurement("profile-two", "beta", 38, 2),
            measurement("profile-one", "beta", 18, 22),
            measurement("profile-three", "beta", 17, 23),
        ]})
        plan = self._router(snapshot).plan_specialists(
            "req", workspace=".", units=self._units(["alpha", "beta"]),
            methodology="figure-it-out",
        )
        chosen = {unit.id: unit.preferred_profile for unit in plan.units}
        self.assertEqual(chosen, {"alpha": "profile-one", "beta": "profile-two"})
        self.assertEqual(plan.topology, "swarm")

    def test_a_forbidden_profile_is_never_selected_however_good(self):
        blocked = copy.deepcopy(self.inventory)
        blocked["profile-one"]["capabilities"]["structured_output"] = "rejected"
        snapshot = PerformanceSnapshot({"min_samples": 3, "qualifications": [
            measurement("profile-one", "alpha", 40, 0),
            measurement("profile-two", "alpha", 20, 20),
        ]})
        plan = IntelligenceRouter(blocked, snapshot=snapshot).plan_specialists(
            "req", workspace=".", units=self._units(["alpha"]) + self._units(["beta"]),
            methodology="figure-it-out",
        )
        for unit in plan.units:
            self.assertNotEqual(unit.preferred_profile, "profile-one")

    def test_a_single_admissible_family_duplicates_rather_than_violates(self):
        single = {
            "profile-one": profile("profile-one", "family-one"),
            "profile-two": profile("profile-two", "family-one"),
        }
        plan = IntelligenceRouter(single).plan_specialists(
            "req", workspace=".", units=self._units(["alpha", "beta"]),
            methodology="figure-it-out",
        )
        families = {single[unit.preferred_profile]["family"] for unit in plan.units}
        self.assertEqual(families, {"family-one"})
        self.assertEqual(len(plan.units), 2)

    def test_every_specialist_selection_is_persisted_with_its_snapshot(self):
        snapshot = PerformanceSnapshot({"min_samples": 3, "qualifications": [
            measurement("profile-one", "alpha", 38, 2),
        ]})
        plan = self._router(snapshot).plan_specialists(
            "req", workspace=".", units=self._units(["alpha", "beta"]),
            methodology="figure-it-out",
        )
        self.assertEqual(plan.selection_snapshot_id, snapshot.id)
        roles = {entry["role"] for entry in plan.selection_evidence}
        self.assertIn("alpha", roles)
        self.assertIn("beta", roles)
        for entry in plan.selection_evidence:
            self.assertIn("ranked", entry)
            self.assertIn("excluded", entry)
            self.assertTrue(entry["rationale"])
            self.assertEqual(entry["snapshot_id"], snapshot.id)

    def test_a_swarm_plan_carries_a_synthesizer_and_no_writer(self):
        plan = self._router().plan_specialists(
            "req", workspace=".", units=self._units(["alpha", "beta"]),
            methodology="figure-it-out",
        )
        self.assertIsNotNone(plan.team.synthesizer)
        self.assertIsNone(plan.team.writer)
        self.assertFalse(plan.needs_write)

    def test_specialist_units_carry_the_explorer_execution_role(self):
        self.assertEqual(
            execution_roles.resolve_role(None, "swarm", "swarm:alpha"),
            execution_roles.EXPLORER,
        )


class SwarmReportTests(unittest.TestCase):
    """Qui a trouvé quoi, seul ou non, avec ou sans preuve."""

    @staticmethod
    def _output(specialist_id, **kwargs):
        return SpecialistOutput(
            specialist_id=specialist_id, status=kwargs.pop("status", "completed"),
            required=kwargs.pop("required", False), **kwargs
        )

    def test_a_finding_with_evidence_beats_a_majority_without_evidence(self):
        report = reduce_outputs([
            self._output("a", findings=("the lock is never released",), evidence=()),
            self._output("b", findings=("the lock is never released",), evidence=()),
            self._output("c", findings=("the ttl comparison is inverted",),
                         evidence=("cache.py:21",)),
        ])
        established = [item["finding"] for item in report.established]
        unsupported = [item["finding"] for item in report.unsupported]
        self.assertEqual(established, ["the ttl comparison is inverted"])
        self.assertEqual(unsupported, ["the lock is never released"])
        self.assertEqual(report.unsupported[0]["specialists"], ["a", "b"])

    def test_unique_contributions_are_attributed(self):
        report = reduce_outputs([
            self._output("a", findings=("only a saw this",), evidence=("x.py:1",)),
            self._output("b", findings=("only b saw this",), evidence=("y.py:2",)),
        ])
        owners = {item["specialist_id"] for item in report.unique_contributions}
        self.assertEqual(owners, {"a", "b"})
        self.assertTrue(all(item["supported"] == 1
                            for item in report.unique_contributions))

    def test_two_specialists_reading_the_same_material_are_reported_as_overlap(self):
        shared = ("store.py:10", "store.py:11", "store.py:12")
        report = reduce_outputs([
            self._output("a", findings=("f1",), evidence=shared),
            self._output("b", findings=("f2",), evidence=shared),
            self._output("c", findings=("f3",), evidence=("other.py:1",)),
        ])
        self.assertEqual(len(report.overlap), 1)
        self.assertEqual(report.overlap[0]["specialists"], ["a", "b"])
        self.assertEqual(report.overlap[0]["ratio"], 1.0)

    def test_a_contradiction_between_two_specialists_stays_visible(self):
        report = reduce_outputs([
            self._output("a", findings=("the cache expires too early",),
                         evidence=("cache.py:21",)),
            self._output("b", ruled_out=("the cache expires too early",),
                         findings=("the api times out",), evidence=("api.py:5",)),
        ])
        texts = [item["contradiction"] for item in report.contradictions]
        self.assertTrue(any("ruled out" in item for item in texts))
        self.assertTrue(any("cache expires too early" in item for item in texts))

    def test_a_declared_contradiction_is_kept_as_is(self):
        report = reduce_outputs([
            self._output("a", findings=("f",), evidence=("x:1",),
                         contradictions=("b claims the opposite",)),
        ])
        self.assertEqual(report.contradictions[0]["contradiction"],
                         "b claims the opposite")

    def test_an_optional_failure_keeps_the_gap_and_allows_continuation(self):
        report = reduce_outputs([
            self._output("a", findings=("f",), evidence=("x:1",)),
            self._output("b", status="failed", required=False,
                         error_code="provider_unavailable"),
        ])
        self.assertEqual(report.coverage["failed"], ["b"])
        self.assertEqual(report.coverage["failed_required"], [])
        gaps = [item for item in report.gaps if item["specialist_id"] == "b"]
        self.assertTrue(gaps)
        self.assertFalse(gaps[0]["required"])

    def test_a_required_failure_is_reported_as_such(self):
        report = reduce_outputs([
            self._output("a", findings=("f",), evidence=("x:1",)),
            self._output("b", status="failed", required=True,
                         error_code="provider_unavailable"),
        ])
        self.assertEqual(report.coverage["failed_required"], ["b"])

    def test_evidence_lineage_survives_to_the_report(self):
        report = reduce_outputs([
            self._output("a", findings=("f",), evidence=("store.py:3",),
                         profile_id="profile-one"),
        ])
        self.assertEqual(report.evidence_lineage, ({
            "specialist_id": "a", "profile_id": "profile-one",
            "evidence": ["store.py:3"], "findings": 1,
        },))

    def test_unit_results_reduce_without_losing_their_payload(self):
        payload = json.dumps({"findings": ["f"], "evidence": ["x:1"],
                              "remaining_gap": "the retry path is untested"})
        report = reduce_unit_results((
            SwarmUnitResult("a", 1, "profile-one", "completed", True, output=payload),
            SwarmUnitResult("b", 1, "profile-two", "failed", False,
                            error_code="timeout"),
        ))
        self.assertEqual([item["finding"] for item in report.established], ["f"])
        self.assertIn("the retry path is untested",
                      [item["gap"] for item in report.gaps])
        self.assertEqual(report.coverage["failed"], ["b"])


class SwarmMissionIntegrationTests(unittest.TestCase):
    """Le swarm est une ressource de Mission Mode, pas une autre porte d'entrée."""

    def _units(self, count, required=False):
        return [
            {"id": f"axis-{index}", "objective": "{}",
             "required_capabilities": ["read_workspace", "structured_output"],
             "preferred_profile": None, "write": False, "wave": 1,
             "required": required}
            for index in range(count)
        ]

    def _plan(self, units, *, write_intent=True, budget=14, reserve=1):
        return compile_mission(
            mission_id="m", objective="o", workspace="/tmp/x", base_commit="0" * 40,
            task_type="bug_fix" if write_intent else "investigation",
            methodology="bug-fix" if write_intent else "figure-it-out",
            write_intent=write_intent,
            permissions=["read_workspace"],
            budget=MissionBudget(total_invocations=budget,
                                 verification_reserve=reserve),
            specialist_units=units,
        )

    def test_an_analysis_swarm_is_the_whole_mission(self):
        plan = self._plan(self._units(3), write_intent=False)
        self.assertEqual([stage.id for stage in plan.stages], [EXPLORE])
        self.assertEqual(len(plan.stage(EXPLORE).specialist_units), 3)
        # Trois spécialistes plus une synthèse.
        self.assertEqual(plan.stage(EXPLORE).invocation_envelope, 4)

    def test_a_writing_mission_explores_then_writes_once(self):
        plan = self._plan(self._units(3))
        self.assertEqual([stage.id for stage in plan.stages],
                         [EXPLORE, MAIN, REPAIR])
        self.assertEqual(plan.stage(MAIN).depends_on, (EXPLORE,))
        writers = [stage for stage in plan.stages if stage.write_intent]
        self.assertEqual([stage.id for stage in writers], [MAIN, REPAIR])
        self.assertFalse(plan.stage(EXPLORE).write_intent)

    def test_without_a_swarm_the_mission_keeps_its_solo_understanding(self):
        plan = self._plan([])
        self.assertEqual([stage.id for stage in plan.stages],
                         [UNDERSTAND, MAIN, REPAIR])

    def test_four_specialists_are_kept_when_the_budget_funds_them(self):
        plan = self._plan(self._units(4), budget=10, reserve=1)
        self.assertEqual(len(plan.stage(EXPLORE).specialist_units), 4)

    def test_an_optional_specialist_is_dropped_before_the_verification_reserve(self):
        plan = self._plan(self._units(4), budget=8, reserve=1)
        kept = plan.stage(EXPLORE).specialist_units
        self.assertLess(len(kept), 4)
        self.assertGreaterEqual(len(kept), swarm.MIN_SPECIALISTS)
        required = sum(stage.invocation_envelope for stage in plan.stages
                       if stage.required)
        self.assertLessEqual(required + plan.budget.verification_reserve,
                             plan.budget.total_invocations)

    def test_a_budget_that_cannot_fund_the_minimum_refuses_before_launching(self):
        with self.assertRaises(MissionError):
            self._plan(self._units(4, required=True), budget=6, reserve=2)

    def test_a_frozen_swarm_plan_round_trips_for_recovery(self):
        from mission import plan_from_dict

        plan = self._plan(self._units(3), write_intent=False)
        restored = plan_from_dict(json.loads(json.dumps(plan.as_dict())))
        self.assertEqual(restored, plan)
        self.assertEqual(restored.stage(EXPLORE).specialist_units,
                         plan.stage(EXPLORE).specialist_units)

    def test_exploration_establishes_the_cause_fact_for_the_writer(self):
        from mission import StageResult, SUCCEEDED, facts_from

        facts = facts_from((StageResult(EXPLORE, "run", SUCCEEDED, None),))
        self.assertIn(mission.EXPLORATION_COMPLETED, facts)
        self.assertIn(mission.CAUSE_ESTABLISHED, facts)


class SwarmPurityTests(unittest.TestCase):
    FORBIDDEN = ("claude", "codex", "grok", "openai", "anthropic", "xai", "cursor",
                 "gpt", "gemini", "deepseek", "llama", "mistral")

    def test_the_swarm_modules_name_no_provider(self):
        for name in ("swarm.py", "swarm_report.py"):
            text = (ROOT / name).read_text(encoding="utf-8").lower()
            for marker in self.FORBIDDEN:
                self.assertNotIn(marker, text, f"{name} mentions {marker}")


class SwarmFailureSemanticsTests(unittest.TestCase):
    """Un spécialiste facultatif qui manque laisse un trou, pas un blocage."""

    def test_a_degraded_swarm_can_still_conclude(self):
        from program import ACCEPTED_EXECUTION_STATUSES

        self.assertIn("degraded", ACCEPTED_EXECUTION_STATUSES)
        self.assertIn("completed", ACCEPTED_EXECUTION_STATUSES)
        self.assertNotIn("incomplete", ACCEPTED_EXECUTION_STATUSES)

    def test_a_terminal_exploration_is_a_required_stage(self):
        units = [
            {"id": f"axis-{index}", "objective": "{}",
             "required_capabilities": ["read_workspace", "structured_output"],
             "preferred_profile": None, "write": False, "wave": 1, "required": False}
            for index in range(2)
        ]
        analysis = compile_mission(
            mission_id="m", objective="o", workspace="/tmp/x", base_commit="0" * 40,
            task_type="investigation", methodology="figure-it-out",
            write_intent=False, permissions=["read_workspace"],
            budget=MissionBudget(total_invocations=8, verification_reserve=1),
            specialist_units=units,
        )
        self.assertTrue(analysis.stage(EXPLORE).required)

    def test_a_failed_exploration_never_concludes_done(self):
        import tempfile as temporary
        from mission_runner import MissionRunner, StageExecution
        from store import SQLiteStore

        units = [
            {"id": f"axis-{index}", "objective": "{}",
             "required_capabilities": ["read_workspace", "structured_output"],
             "preferred_profile": None, "write": False, "wave": 1, "required": False}
            for index in range(2)
        ]
        plan = compile_mission(
            mission_id="m", objective="o", workspace="/tmp/x", base_commit="0" * 40,
            task_type="investigation", methodology="figure-it-out",
            write_intent=False, permissions=["read_workspace"],
            budget=MissionBudget(total_invocations=8, verification_reserve=1),
            specialist_units=units,
        )
        blocked = {
            "execution": "blocked",
            "result": {"status": "undetermined", "why": ["run_is_not_terminal"]},
            "delivery": {"applicable": False, "status": "BLOCKED", "why": []},
        }
        with temporary.TemporaryDirectory() as directory:
            with SQLiteStore(Path(directory) / "runtime.db") as store:
                outcome = MissionRunner(
                    store,
                    stage_runner=lambda *_: StageExecution("run-x", blocked),
                ).start(plan)
        self.assertEqual(outcome.status, mission.BLOCKED)
        self.assertNotEqual(outcome.status, mission.DONE)


if __name__ == "__main__":
    unittest.main()
