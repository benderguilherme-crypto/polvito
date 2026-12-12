"""Identité du modèle mesuré : fournisseur, profil, modèle demandé et modèle servi séparés.

Une déclaration contraire au modèle demandé n'est attribuée à aucun profil ;
sans preuve, la mesure reste celle du profil, marquée « non confirmé ».
Aucun appel de modèle.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import tempfile
import unittest
from pathlib import Path

from benchmark import BenchmarkHarness, SystemOutput, _answer_and_reported_models, get_case, served_identity
from qualification import QualificationError, compile_qualifications, load_qualifications

CASE = get_case("architecture-v2-fencing")
GOOD = json.dumps(CASE.rubric["passing_example"])


class IdentityRules(unittest.TestCase):
    def test_claude_model_usage_confirms_only_the_requested_model(self):
        self.assertEqual(served_identity("claude", "claude-opus-5-5", ["claude-opus-5-5[1m]"])["status"],
                         "confirmed")
        self.assertEqual(served_identity("claude", "claude-opus-5-5", ["claude-opus-4-8"])["status"],
                         "mismatch")
        mixed = served_identity("claude", "claude-opus-5-5", ["claude-opus-5-5", "claude-haiku-4-5"])
        self.assertEqual(mixed["status"], "unconfirmed")  # un autre modèle a aussi servi
        self.assertEqual(served_identity("claude", "claude-opus-5-5", [])["status"], "unconfirmed")

    def test_a_client_echo_is_never_a_confirmation(self):
        echo = served_identity("codex", "gpt-5.6-sol", ["gpt-5.6-sol"])
        self.assertEqual((echo["status"], echo["source"]), ("unconfirmed", "codex_cli:session_header"))
        self.assertEqual(served_identity("codex", "gpt-5.6-sol", ["gpt-5.5"])["status"], "mismatch")
        grok = served_identity("grok", "cursor-grok-4.6-high", [])
        self.assertEqual((grok["status"], grok["source"], grok["provider"]), ("unconfirmed", None, "cursor"))

    def test_provider_profile_requested_and_served_are_kept_apart(self):
        record = served_identity("claude", "claude-opus-5-5", ["claude-opus-5-5"])
        self.assertEqual(set(record), {"provider", "model_requested", "models_reported", "source",
                                       "status", "fallback_disabled"})
        self.assertTrue(record["fallback_disabled"])
        self.assertFalse(served_identity("codex", "gpt-5.6-sol", [])["fallback_disabled"])

    def test_the_production_readers_extract_answer_and_models(self):
        stdout = json.dumps({"result": GOOD, "modelUsage": {"claude-opus-5-5": {}}})
        self.assertEqual(_answer_and_reported_models("claude", stdout, ""), (GOOD, ["claude-opus-5-5"]))
        self.assertEqual(_answer_and_reported_models("claude", "plain", ""), ("plain", []))
        self.assertEqual(_answer_and_reported_models("codex", GOOD, "model: gpt-5.6-sol\n"),
                         (GOOD, ["gpt-5.6-sol"]))


class IdentityAgent:
    def __init__(self, profile_id, requested, statuses):
        self.profile_id, self.requested, self.statuses = profile_id, requested, list(statuses)

    def run(self, case, fixture, runtime_root, system):
        status = self.statuses.pop(0)
        served = {"confirmed": [self.requested], "mismatch": ["other-model"], "unconfirmed": []}[status]
        identity = served_identity("claude", self.requested, served)
        return SystemOutput("completed", final_output=GOOD, audit={
            "profile_id": self.profile_id, "provider": "claude", "model_requested": self.requested,
            "agents_launched": [self.profile_id], "identity": identity})


class CompiledIdentity(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="potato-identity-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.bench = self.root / "benchmark"

    def run_agent(self, statuses, requested="claude-opus-5-5"):
        harness = BenchmarkHarness(self.bench, adapters={
            "claude": IdentityAgent("claude-default", requested, statuses)})
        return harness.run(CASE, "claude", repetitions=len(statuses))

    def compiled(self):
        output = self.root / "qualifications.json"
        compile_qualifications(self.root, benchmark_root=self.bench, output=output)
        payload = load_qualifications(output)
        entry = next(item for item in payload["qualifications"]
                     if item["dimension"] == "benchmark_category")
        return payload, entry

    def test_a_contrary_declaration_is_attributed_to_nobody(self):
        self.run_agent(["confirmed", "mismatch", "confirmed"])
        payload, entry = self.compiled()
        self.assertEqual(payload["excluded"]["served_mismatch"], 1)
        self.assertEqual(entry["sample_count"], 2)
        self.assertEqual(entry["provenance"]["served_identity"], "confirmed")
        self.assertEqual(entry["provenance"]["model_requested"], "claude-opus-5-5")

    def test_without_proof_the_measure_stays_unconfirmed(self):
        self.run_agent(["confirmed", "unconfirmed", "confirmed"])
        _, entry = self.compiled()
        self.assertEqual(entry["sample_count"], 3)
        self.assertEqual(entry["provenance"]["served_identity"], "non confirmé")
        self.assertEqual(entry["provenance"]["served_confirmed_count"], 2)

    def test_unreadable_answers_are_visible_without_changing_counts(self):
        class Unreadable(IdentityAgent):
            def run(self, case, fixture, runtime_root, system):
                output = super().run(case, fixture, runtime_root, system)
                return SystemOutput("completed", final_output="<invoke name=\"Write\">" + GOOD,
                                    audit=output.audit)

        harness = BenchmarkHarness(self.bench, adapters={
            "claude": Unreadable("claude-default", "claude-opus-5-5", ["confirmed"])})
        harness.run(CASE, "claude")
        self.run_agent(["confirmed", "confirmed"])
        _, entry = self.compiled()
        # Règle en vigueur inchangée (échec de tâche) ; la provenance la rend visible.
        self.assertEqual((entry["success_count"], entry["task_failure_count"]), (2, 1))
        self.assertEqual(entry["provenance"]["invalid_output_count"], 1)

    def test_two_requested_versions_are_never_merged(self):
        self.run_agent(["confirmed"], requested="claude-opus-5-5")
        self.run_agent(["confirmed"], requested="claude-opus-5-6")
        with self.assertRaisesRegex(QualificationError, "several requested models"):
            self.compiled()


if __name__ == "__main__":
    unittest.main()
