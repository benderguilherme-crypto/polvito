"""Campagne complète, modèles scriptés : 9 cas v2 × 3 systèmes sous plafond de 27 appels.

Vrais composants : `CampaignBudget` (ResourceGovernor), `BenchmarkHarness.run`
(fixtures, preuves, grille v2), `compile_qualifications`, `load_qualifications`,
`PerformanceSnapshot`, `select_profile_for_role` en lecture calibrée. Seule la
réponse du modèle est scriptée. Runtime temporaire isolé, aucun appel réel.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from benchmark import BenchmarkHarness, CampaignBudget, CampaignBudgetExceeded, SystemOutput, get_case, served_identity
from benchmark_cases_v2 import ARCHITECTURE_V2
from execution_roles import evidence_keys
from performance import PerformanceSnapshot
from qualification import compile_qualifications, load_qualifications
from selection import calibrated_policy, select_profile_for_role

from test_selection_calibration import profile

REPO = Path(__file__).resolve().parents[1]
CASES = [get_case(item["id"]) for item in ARCHITECTURE_V2]
MODELS = {"codex": ("codex-default", "gpt-5.6-sol"), "claude": ("claude-default", "claude-opus-5-5"),
          "grok": ("grok-default", "cursor-grok-4.6-high")}


def wrong(case):
    """Réponse bien formée mais fausse sur une seule vérification."""
    answer = json.loads(json.dumps(case.rubric["passing_example"]))
    key = case.rubric["checks"][0]["path"].split(".")[0]
    answer[key] = "wrong" if not isinstance(answer[key], dict) else {"x": "wrong"}
    return json.dumps(answer)


class ScriptedModel:
    """Même audit que l'adaptateur réel ; issue par cas : pass, fail, quota ou mismatch."""

    def __init__(self, system, plan):
        self.system, self.plan, self.calls = system, plan, 0

    def run(self, case, fixture, runtime_root, system):
        self.calls += 1
        profile_id, model = MODELS[system]
        outcome = self.plan[case.id]
        served = {"mismatch": ["another-model"], "pass": [model], "fail": [model]}.get(outcome, [])
        audit = {"profile_id": profile_id, "provider": system, "model_requested": model,
                 "agents_launched": [profile_id],
                 "identity": served_identity(system, model, served if system != "grok" else
                                             (["another-model"] if outcome == "mismatch" else []))}
        if outcome == "quota":
            return SystemOutput("failed", error_code="rate_limited", notes="quota", audit=audit)
        text = json.dumps(case.rubric["passing_example"]) if outcome in {"pass", "mismatch"} else wrong(case)
        return SystemOutput("completed", final_output=text, audit=audit)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


class FrozenCampaign(unittest.TestCase):
    ACTIVE = (REPO / "router.json", REPO / "qualifications.json")

    def setUp(self):
        self.before = {path: digest(path) for path in self.ACTIVE}
        self.temporary = tempfile.TemporaryDirectory(prefix="potato-campaign-e2e-")
        self.addCleanup(self.temporary.cleanup)
        self.runtime = Path(self.temporary.name)
        self.bench = self.runtime / "benchmark"
        ids = [case.id for case in CASES]
        self.plans = {
            "codex": dict.fromkeys(ids, "pass"),
            "claude": {case_id: "pass" if index < 3 else "fail" for index, case_id in enumerate(ids)},
            # Grok : 2 erreurs de quota (infra), 1 identité contraire, 2 réussites, 4 échecs.
            "grok": {case_id: ["quota", "quota", "mismatch", "pass", "pass", "fail", "fail", "fail", "fail"][index]
                     for index, case_id in enumerate(ids)},
        }
        self.models = {system: ScriptedModel(system, plan) for system, plan in self.plans.items()}

    def tearDown(self):
        self.assertEqual({path: digest(path) for path in self.ACTIVE}, self.before)

    def campaign(self):
        budget = CampaignBudget(self.bench / "campaign", "arch-v2", 27)
        harness = BenchmarkHarness(self.bench, adapters=self.models)
        for case in CASES:
            for system in ("codex", "claude", "grok"):
                harness.run(case, system, budget=budget)
        return budget, harness

    def entries(self):
        output = self.runtime / "candidate-qualifications.json"
        compile_qualifications(self.runtime, benchmark_root=self.bench, output=output)
        payload = load_qualifications(output)
        return payload, {item["profile_id"]: item for item in payload["qualifications"]
                         if item["dimension"] == "benchmark_category"}, PerformanceSnapshot.load(output)

    def test_campaign_budget_results_identity_compilation_and_calibrated_choice(self):
        budget, harness = self.campaign()
        # Plafond : exactement 27 lancements facturés, plus aucun possible.
        self.assertEqual(sum(model.calls for model in self.models.values()), 27)
        self.assertEqual(budget.ledger(), {"committed": 27})
        with self.assertRaises(CampaignBudgetExceeded):
            harness.run(CASES[0], "codex", budget=budget)
        self.assertEqual(self.models["codex"].calls, 9)

        rows = [json.loads(line) for line in (self.bench / "results.jsonl").read_text().splitlines()]
        self.assertEqual(len(rows), 27)
        grok = [row for row in rows if row["system"] == "grok"]
        self.assertEqual(sum(row["error_category"] == "rate_limited" for row in grok), 2)
        self.assertEqual(sum(row["verified_success"] for row in grok), 3)  # dont l'identité contraire

        payload, entries, view = self.entries()
        self.assertEqual(payload["excluded"]["served_mismatch"], 1)
        codex, claude, grok_entry = (entries[name] for name in ("codex-default", "claude-default", "grok-default"))
        self.assertEqual((codex["success_count"], codex["sample_count"]), (9, 9))
        self.assertEqual((claude["success_count"], claude["sample_count"]), (3, 9))
        self.assertEqual((grok_entry["success_count"], grok_entry["task_failure_count"],
                          grok_entry["infra_failure_count"], grok_entry["sample_count"]), (2, 4, 2, 8))
        self.assertEqual(sorted(codex["provenance"]["case_ids"]), sorted(case.id for case in CASES))
        self.assertEqual(claude["provenance"]["served_identity"], "confirmed")
        self.assertEqual(codex["provenance"]["served_identity"], "non confirmé")
        self.assertEqual(codex["provenance"]["model_requested"], "gpt-5.6-sol")
        self.assertEqual({item["key"] for item in entries.values()}, {"architecture"})

        inventory = {item["id"]: item for item in
                     (profile("codex-default"), profile("claude-default"), profile("grok-default"))}
        decision = select_profile_for_role(
            inventory, role="architecture", required_capabilities={"read_workspace"},
            evidence_keys=evidence_keys("architecture"), declared_key="architecture", snapshot=view,
            policy=calibrated_policy("quality_first"), count=3)
        self.assertEqual(decision.ranked[0], "codex-default")
        self.assertTrue(decision.leader_separated)
        merit = next(item for item in decision.merits if item.profile_id == "grok-default")
        self.assertEqual(merit.evidence.absolute_trial, (2, 6))  # quota hors des essais

        # Une autre catégorie ne contamine pas l'architecture.
        review = select_profile_for_role(
            inventory, role="review", required_capabilities={"read_workspace"},
            evidence_keys=evidence_keys("review"), declared_key="review", snapshot=view,
            policy=calibrated_policy("quality_first"), count=3)
        self.assertFalse(any(item.evidence and item.evidence.dimension == "benchmark_category"
                             for item in review.merits))

        # Rejeu : chaque verdict se recalcule depuis les octets conservés.
        for row in rows:
            if row["status"] == "completed":
                harness.replay_qualitative(get_case(row["case_id"]), row["result_id"])


if __name__ == "__main__":
    unittest.main()
