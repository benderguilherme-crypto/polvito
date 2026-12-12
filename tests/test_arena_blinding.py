"""Arena à l'aveugle : le juge ne peut ni identifier ni favoriser un auteur.

Aucun modèle n'est appelé : le backend simulé laisse volontairement fuiter
l'identité de chaque candidat (texte, champ `author`, modèle servi) pour
prouver qu'aucune ne traverse jusqu'au juge.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from multi_agent import arena_blinding, blind_candidate_content
from program import DefaultProgramExecutor
from runner import RunnerResult
import tests.test_multi_agent_intelligence as harness
from tests.test_multi_agent_intelligence import MultiAgentBackend

IDENTITIES = ("alpha", "beta", "gamma", "model-", "served-")


class LeakyBackend(MultiAgentBackend):
    """Chaque candidat se nomme dans son texte, son champ `author` et son modèle servi."""

    def start(self, invocation, context):
        handle = super().start(invocation, context)
        if self.calls[-1]["role"] == "arena_candidate" and not handle.get("failed"):
            output = json.loads(handle["output"])
            identity = invocation.profile
            output["approach"] += f" drafted by {identity['id']} on {identity['model']}"
            output["author"] = identity["id"]
            handle["output"] = json.dumps(output)
        handle["served"] = [f"served-{invocation.profile['id']}-x"]
        return handle

    def poll(self, handle):
        result = super().poll(handle)
        if result.technical_status != "completed":
            return result
        return RunnerResult(result.technical_status, result.final_output, result.exit_code,
                            result.error_code, result.raw_log_path,
                            {"observed_models": handle["served"]})


class BlindArenaRunTests(unittest.TestCase):
    """Parcours Arena réel (simulé) de bout en bout."""

    # Le harnais existant, sans réimporter sa classe de tests (elle serait rejouée).
    _run = harness.MultiAgentIntelligenceTests._run
    _compiled = harness.MultiAgentIntelligenceTests._compiled

    def _arena(self, verdict="candidate_B", fanout=3, seed=None):
        backend = LeakyBackend(judge_verdict=verdict)
        if seed is not None:
            patcher = mock.patch("multi_agent.secrets.token_hex", return_value=seed)
            patcher.start()
            self.addCleanup(patcher.stop)
        temporary, _, _, store, coordinator, compiled, backend = self._run(
            "arena", f"arena with {fanout} alternatives", topology="arena",
            fanout=fanout, backend=backend)
        with temporary, store:
            status = coordinator.start(compiled.program_spec)
            artifacts = store.list_artifacts(status.run.id)
            self.reports = {item.id: json.loads(Path(item.location).read_text())
                            for item in artifacts if item.kind.value == "report"}
        return status, artifacts, backend

    def test_the_judge_receives_no_model_profile_provider_or_artifact_id(self):
        status, artifacts, backend = self._arena()
        self.assertEqual(status.run.state.value, "finished")
        candidates = [item for item in artifacts
                      if item.metadata.get("multi_agent_role") == "arena_candidate"]
        # La fuite existe bien côté candidats…
        self.assertTrue(all(item.metadata.get("observed_models") for item in candidates))
        judge = next(call for call in backend.calls if call["role"] == "arena_judge")
        visible = json.dumps(judge["request"]["upstream_artifacts_untrusted_data"],
                             ensure_ascii=False)
        # … et rien n'en passe au juge.
        for marker in (*IDENTITIES, "observed_models", "artifact_id", '"author"',
                       '"status"', *(item.id for item in candidates)):
            self.assertNotIn(marker, visible)
        self.assertIn("[auteur masqué]", visible)
        self.assertNotIn("dropouts", judge["request"])
        self.assertEqual(judge["request"]["dropped_candidate_count"], 0)
        self.assertTrue(any("Ignore any authorship" in rule for rule in judge["request"]["rules"]))
        candidate_call = next(call for call in backend.calls if call["role"] == "arena_candidate")
        self.assertTrue(any("judged anonymously" in rule
                            for rule in candidate_call["request"]["rules"]))
        prompt = judge["prompt"]
        for item in candidates:
            self.assertNotIn(item.id, prompt)
            self.assertNotIn(item.metadata["profile_id"], prompt)

    def test_the_audit_maps_the_verdict_to_the_real_candidate(self):
        status, artifacts, backend = self._arena(verdict="candidate_B")
        judge = next(item for item in artifacts
                     if item.metadata.get("multi_agent_role") == "arena_judge")
        audit = judge.metadata["arena_blinding"]
        by_id = {item.id: item for item in artifacts}
        candidates = [item.id for item in artifacts
                      if item.metadata.get("multi_agent_role") == "arena_candidate"]
        self.assertEqual(sorted(audit["original_order"]), sorted(candidates))
        self.assertEqual(sorted(audit["presented_order"]), sorted(candidates))
        self.assertEqual(judge.metadata["blind_mapping"], audit["mapping"])
        self.assertEqual(list(audit["mapping"].values()), audit["presented_order"])
        winner = by_id[audit["mapping"]["candidate_B"]]
        self.assertEqual(audit["candidate_profiles"][winner.id], winner.metadata["profile_id"])
        # Le tirage se rejoue à l'identique depuis la graine enregistrée.
        replay = arena_blinding(audit["original_order"], seed=audit["seed"])
        self.assertEqual(replay["presented_order"], audit["presented_order"])
        # La graine et le mapping restent hors du prompt du juge.
        judge_call = next(call for call in backend.calls if call["role"] == "arena_judge")
        self.assertNotIn(audit["seed"], judge_call["prompt"])
        self.assertTrue(audit["blind"])
        self.assertEqual(audit["judge_profile"], judge.metadata["profile_id"])
        self.assertEqual(audit["independent"], not audit["judge_in_producers"])
        # La synthèse reçoit la correspondance exacte, pas un ordre recalculé.
        synthesis = next(call for call in backend.calls if call["role"] == "arena_synthesizer")
        self.assertEqual(synthesis["request"]["arena_candidate_labels"], audit["mapping"])

    def test_a_real_permutation_is_remapped_to_the_right_candidate(self):
        original = ["x1", "x2", "x3"]
        seed = next(f"perm-{n}" for n in range(100)
                    if arena_blinding(original, seed=f"perm-{n}")["presented_order"][0] != "x1")
        status, artifacts, backend = self._arena(verdict="candidate_A", seed=seed)
        judge = next(item for item in artifacts
                     if item.metadata.get("multi_agent_role") == "arena_judge")
        audit = judge.metadata["arena_blinding"]
        self.assertEqual(audit["seed"], seed)
        self.assertNotEqual(audit["presented_order"], audit["original_order"])
        # « candidate_A » n'est pas le premier candidat produit : le juge a vu
        # l'ordre mélangé, et c'est bien ce candidat-là qui est désigné.
        self.assertNotEqual(audit["mapping"]["candidate_A"], audit["original_order"][0])
        judge_call = next(call for call in backend.calls if call["role"] == "arena_judge")
        shown_first = judge_call["request"]["upstream_artifacts_untrusted_data"][0]["content"]
        winner = self.reports[audit["mapping"]["candidate_A"]]
        self.assertEqual(shown_first["alternative"], winner["result"]["alternative"])

    def test_the_writer_receives_the_recorded_labels(self):
        from tests.test_multi_agent_intelligence import (
            AdmittedRunner, Catalog, MethodologyCatalog, ProgramCoordinator, ROOT,
            SQLiteStore, SuperMode, compile_methodology, routing_plan, source_repo,
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, base = source_repo(root)
            runtime = root / "runtime"
            runtime.mkdir()
            plan = routing_plan("bug-fix", topology="arena", fanout=3, write=True)
            decision = SuperMode(MethodologyCatalog(ROOT)).plan(
                "fix this bug by comparing three approaches", explicit_methodology="bug-fix",
                selection_source="explicit", topology_hint="arena")
            compiled = compile_methodology(
                "bug-fix", catalog=Catalog(ROOT), methodology_catalog=MethodologyCatalog(ROOT),
                decision_plan=decision.as_dict(), request=decision.original_request,
                repository_path=str(source), base_commit=base,
                recipes=[{"id": "diff-check", "command": ["git", "diff", "--check"],
                          "expect": "success", "required": True}],
                routing_plan=plan)
            backend = LeakyBackend(judge_verdict="candidate_B")
            with SQLiteStore(runtime / "runtime.db") as store:
                status = ProgramCoordinator(
                    store, profiles=harness.profiles(), runtime_root=runtime,
                    runner_backend=AdmittedRunner(runtime, backend=backend),
                    catalog=Catalog(ROOT)).start(compiled.program_spec)
                judge = next(item for item in store.list_artifacts(status.run.id)
                             if item.metadata.get("multi_agent_role") == "arena_judge")
        writer = next(call for call in backend.calls if call["role"] == "arena_writer")
        labels = writer["request"]["graft_contract"]["candidate_labels"]
        self.assertEqual(labels, judge.metadata["blind_mapping"])
        self.assertEqual(writer["request"]["graft_contract"]["judge_verdict"], "candidate_B")

    def test_existing_arena_paths_still_finish_for_two_and_three_candidates(self):
        for fanout, verdict in ((2, "candidate_A"), (2, "tie"), (3, "candidate_C")):
            with self.subTest(fanout=fanout, verdict=verdict):
                status, _, _ = self._arena(verdict=verdict, fanout=fanout)
                self.assertEqual(status.run.state.value, "finished")


class ShuffleTests(unittest.TestCase):
    IDS = ["artifact-1", "artifact-2", "artifact-3"]

    def test_the_same_seed_reproduces_the_same_order(self):
        self.assertEqual(arena_blinding(self.IDS, seed="fixed"),
                         arena_blinding(self.IDS, seed="fixed"))

    def test_different_seeds_can_produce_different_orders(self):
        orders = {tuple(arena_blinding(self.IDS, seed=f"seed-{n}")["presented_order"])
                  for n in range(40)}
        self.assertGreater(len(orders), 1)
        self.assertTrue(any(order != tuple(self.IDS) for order in orders))

    def test_labels_are_given_after_shuffling(self):
        blind = arena_blinding(self.IDS, seed="seed-3")
        self.assertEqual(list(blind["mapping"]), ["candidate_A", "candidate_B", "candidate_C"])
        self.assertEqual(list(blind["mapping"].values()), blind["presented_order"])
        self.assertEqual(blind["original_order"], self.IDS)

    def test_a_fresh_seed_is_drawn_when_none_is_given(self):
        self.assertNotEqual(arena_blinding(self.IDS)["seed"], arena_blinding(self.IDS)["seed"])


class ContentTests(unittest.TestCase):
    def test_ordinary_technical_content_is_never_corrupted(self):
        content = {"result": {
            "code": "import openai; client = openai.OpenAI(); key = ANTHROPIC_API_KEY",
            "path": "config/claude-default/router.json", "env": "PROVIDER_XAI=1",
            "model": "User table", "provider": "stripe", "agent": "cron worker",
            "note": "drafted by codex-default on gpt-5.6-sol."}}
        blind = blind_candidate_content(content, ["codex-default", "gpt-5.6-sol",
                                                  "claude-default"])
        self.assertEqual(blind["code"], content["result"]["code"])
        self.assertEqual(blind["path"], content["result"]["path"])
        self.assertEqual(blind["env"], "PROVIDER_XAI=1")
        self.assertEqual((blind["model"], blind["provider"], blind["agent"]),
                         ("User table", "stripe", "cron worker"))
        self.assertEqual(blind["note"], "drafted by [auteur masqué] on [auteur masqué].")

    def test_only_the_comparable_result_reaches_the_judge(self):
        content = {"status": "completed", "observed_models": ["claude-opus-5-5"],
                   "raw_output": "I am claude-opus-5-5", "diagnostics": ["x"],
                   "result": {"plan": "Proposed by codex-default", "author": "codex-default",
                              "observed_models": ["gpt-5.6-sol"]}}
        blind = blind_candidate_content(content, ["claude-opus-5-5", "codex-default"])
        self.assertEqual(blind, {"plan": "Proposed by [auteur masqué]"})
        envelope = blind_candidate_content(
            {"status": "completed", "raw_output": "x", "observed_models": ["m"], "plan": "p"})
        self.assertEqual(envelope, {"plan": "p"})


class IndependenceTests(unittest.TestCase):
    class Store:
        def __init__(self, authors):
            self.authors = authors

        def get_artifact(self, artifact_id):
            profile_id, family = self.authors[artifact_id]
            return type("Artifact", (), {"metadata": {
                "profile_id": profile_id, "family": family, "model": f"m-{profile_id}",
                "observed_models": [f"served-{profile_id}"]}})

    def _audit(self, judge, family, model="judge-model", served=()):
        blind = arena_blinding(["a1", "a2"], seed="s")
        store = self.Store({"a1": ("alpha", "family-a"), "a2": ("beta", "family-b")})
        return DefaultProgramExecutor._arena_audit(
            None, store, blind, judge, {"family": family, "model": model}, served)

    def test_a_judge_that_produced_a_candidate_is_marked_not_independent(self):
        audit = self._audit("alpha", "family-a")
        self.assertTrue(audit["judge_in_producers"])
        self.assertFalse(audit["independent"])

    def test_an_independent_judge_stays_usable(self):
        audit = self._audit("judge", "family-j")
        self.assertFalse(audit["judge_in_producers"])
        self.assertTrue(audit["independent"])
        self.assertFalse(audit["judge_same_family_as_producer"])
        self.assertTrue(audit["blind"])
        self.assertEqual(audit["candidate_profiles"], {"a1": "alpha", "a2": "beta"})

    def test_a_same_family_judge_is_flagged_for_audit(self):
        self.assertTrue(self._audit("other", "family-b")["judge_same_family_as_producer"])

    def test_a_judge_served_by_a_producer_model_is_not_independent(self):
        audit = self._audit("other", "family-j", served=["served-alpha"])
        self.assertTrue(audit["judge_same_model_as_producer"])
        self.assertFalse(audit["independent"])
        self.assertFalse(self._audit("other", "family-j", model="m-beta")["independent"])


class LabelMappingTests(unittest.TestCase):
    class Store:
        def __init__(self, mapping):
            self.mapping = mapping

        def get_artifact(self, artifact_id):
            return type("Artifact", (), {"metadata": {"blind_mapping": self.mapping}})

    def _labels(self, mapping):
        payloads = [{"artifact_id": "c1", "role": "arena_candidate"},
                    {"artifact_id": "c2", "role": "arena_candidate"},
                    {"artifact_id": "j", "role": "arena_judge"}]
        return DefaultProgramExecutor._arena_labels(None, self.Store(mapping), payloads)

    def test_the_recorded_mapping_is_used_as_is(self):
        self.assertEqual(self._labels({"candidate_A": "c2", "candidate_B": "c1"}),
                         {"candidate_A": "c2", "candidate_B": "c1"})

    def test_a_mapping_that_does_not_match_the_candidates_is_refused(self):
        self.assertIsNone(self._labels({"candidate_A": "c1", "candidate_B": "other"}))


if __name__ == "__main__":
    unittest.main()
