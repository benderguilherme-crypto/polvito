"""Verified Engineering Memory : ce qui est prouvé se garde, le reste non."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import ast
import os
import subprocess
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from memory import (
    ACTIVE, INVALIDATED, REFUTED_HYPOTHESIS, STALE, SUCCESSFUL_DIAGNOSTIC,
    SUPERSEDED, VERIFIED_FINDING, MemoryEntry, MemoryQuery, MemoryScope,
    WorkspaceProbe, evaluate_validity,
)
from memory_promotion import (
    LOCAL_ONLY_REFUTATION, NO_GLOBAL_CAUSE, MissionEvidence, StageEvidence,
    eligible_entries, extract_paths,
)
from memory_store import MemoryStore

ROOT = Path(__file__).resolve().parent.parent
GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "potato", "GIT_AUTHOR_EMAIL": "potato@example.invalid",
    "GIT_COMMITTER_NAME": "potato", "GIT_COMMITTER_EMAIL": "potato@example.invalid",
}


def make_repo(root: Path, files: dict[str, str]) -> str:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    for relative, content in files.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=root, check=True, env=GIT_ENV)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=root, check=True,
        capture_output=True, text=True,
    ).stdout.strip()


def established(finding, evidence, specialists=("persistence",)):
    return {"finding": finding, "evidence": list(evidence),
            "specialists": list(specialists), "status": "established"}


def verified_synthesis(conclusion="the boundary truncates the window", *,
                       refuted=(), facts=()):
    """Synthèse globale faisant autorité : vérifiée, non contestée, sourcée."""
    return {
        "conclusion": conclusion, "verified": True, "contested": False,
        "evidence_refs": ["orders/window.py:2"], "artifact_ids": (),
        "established_facts": list(facts),
        "global_hypotheses": [
            {"hypothesis": item, "status": "refuted", "mechanism": "broken link",
             "evidence_for": [], "evidence_against": ["orders/window.py:2"],
             "remaining_gap": ""}
            for item in refuted
        ],
        "required_questions": [],
    }


def stage(**overrides):
    base = dict(
        stage_id="explore", verdict="succeeded", run_id="run-1",
        methodology="why", mandatory_verification=False,
        conclusion={"execution": "finished",
                    "result": {"status": "not_verified", "why": []}},
        findings={}, artifacts=(), verifications=(), errors=(),
    )
    base.update(overrides)
    return StageEvidence(**base)


class MemoryFixture(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.repo = self.root / "repo"
        self.commit = make_repo(self.repo, {
            "orders/window.py": "def window(start, end):\n    return start, end\n",
            "api/client.py": "import http.client\n",
        })
        self.probe = WorkspaceProbe(self.repo)
        self.scope = MemoryScope(self.probe.repo_id(), str(self.repo))
        self.store = MemoryStore(self.root / "memory.db")
        self.addCleanup(self.store.close)

    def evidence(self, *stages, state="done", task_type="investigation"):
        return MissionEvidence(
            mission_id="mission-1", objective="why does the import fail",
            task_type=task_type, scope=self.scope, base_commit=self.commit,
            state=state, stages=tuple(stages),
            known_paths=("orders/window.py", "api/client.py"),
        )


class PromotionRules(MemoryFixture):
    def test_verified_finding_is_promoted(self):
        outcome = eligible_entries(self.evidence(stage(findings={
            "established": [established(
                "the import window drops records written at the boundary",
                ["orders/window.py:2"],
            )],
        })))
        kinds = {item.kind for item in outcome.entries}
        self.assertIn(VERIFIED_FINDING, kinds)
        promoted = self.store.promote(outcome.entries)
        self.assertEqual(len(promoted), len(outcome.entries))

    def test_a_local_finding_alone_establishes_no_cause(self):
        """Observer n'est pas expliquer : sans décision globale, pas de cause."""
        outcome = eligible_entries(self.evidence(stage(findings={
            "established": [established(
                "the import window drops records written at the boundary",
                ["orders/window.py:2"],
            )],
        })))
        self.assertNotIn(SUCCESSFUL_DIAGNOSTIC,
                         {item.kind for item in outcome.entries})
        self.assertIn(NO_GLOBAL_CAUSE, [item["why"] for item in outcome.rejected])

    def test_an_authoritative_synthesis_still_promotes_its_diagnostic(self):
        outcome = eligible_entries(self.evidence(stage(
            findings={"established": [established(
                "the import window drops records written at the boundary",
                ["orders/window.py:2"],
            )]},
            synthesis=verified_synthesis(),
        )))
        self.assertIn(SUCCESSFUL_DIAGNOSTIC,
                      {item.kind for item in outcome.entries})

    def test_finding_without_evidence_is_not_promoted(self):
        outcome = eligible_entries(self.evidence(stage(findings={
            "unsupported": [{"finding": "the cache is probably guilty",
                             "evidence": [], "specialists": ["persistence"]}],
        })))
        self.assertEqual(outcome.entries, ())
        self.assertIn("no evidence supports this statement",
                      [item["why"] for item in outcome.rejected])

    def test_refuted_hypothesis_becomes_a_memory(self):
        """Une réfutation globale, portée par une synthèse vérifiée, se garde."""
        hypothesis = "two workers interleave on the same row"
        outcome = eligible_entries(self.evidence(stage(
            findings={"ruled_out": [{"specialist_id": "concurrency",
                                     "hypothesis": hypothesis,
                                     "evidence": ["orders/window.py:2"]}]},
            synthesis=verified_synthesis(refuted=(hypothesis,)),
        )))
        self.assertIn(REFUTED_HYPOTHESIS, [item.kind for item in outcome.entries])

    def test_a_local_refutation_alone_is_not_a_refuted_hypothesis(self):
        """Écarter une piste dans sa propre matière n'est pas la réfuter."""
        outcome = eligible_entries(self.evidence(stage(findings={
            "ruled_out": [{"specialist_id": "concurrency",
                           "hypothesis": "two workers interleave on the same row",
                           "evidence": ["orders/window.py:2"]}],
        })))
        self.assertEqual(outcome.entries, ())
        self.assertIn(LOCAL_ONLY_REFUTATION,
                      [item["why"] for item in outcome.rejected])

    def test_stale_artifact_produces_no_memory(self):
        outcome = eligible_entries(self.evidence(stage(
            artifacts=({"id": "a", "stale": True, "authoritative": True},),
            findings={"established": [established("x", ["orders/window.py:2"])]},
        )))
        self.assertEqual(outcome.entries, ())
        self.assertEqual([item["why"] for item in outcome.rejected],
                         ["the authoritative artifact of this stage is stale"])

    def test_blocked_stage_before_its_evidence_produces_no_memory(self):
        outcome = eligible_entries(self.evidence(stage(
            verdict="failed", cause="evidence_insufficient",
            conclusion={"execution": "blocked", "result": {"status": "undetermined"}},
            findings={"established": [established("x", ["orders/window.py:2"])]},
        ), state="blocked"))
        self.assertEqual(outcome.entries, ())

    def test_open_question_and_contradiction_stay_out(self):
        outcome = eligible_entries(self.evidence(stage(findings={
            "gaps": [{"specialist_id": "external_api", "gap": "the retry path "
                      "is not covered", "required": False}],
            "contradictions": [{"specialist_id": "tests",
                                "contradiction": "a rules out what b reports",
                                "evidence": []}],
        })))
        self.assertEqual(outcome.entries, ())
        self.assertEqual(
            sorted(item["why"] for item in outcome.rejected),
            ["a contradiction that nobody resolved is not established knowledge",
             "an open question is not established knowledge"],
        )

    def test_provider_failure_is_not_engineering_memory(self):
        outcome = eligible_entries(self.evidence(stage(
            errors=("provider_unavailable",),
            findings={"established": [established("x", ["orders/window.py:2"])]},
        )))
        self.assertEqual(outcome.entries, ())
        self.assertEqual(
            [item["why"] for item in outcome.rejected],
            ["a provider failure says nothing about the engineering subject"],
        )

    def test_mandatory_verification_that_did_not_pass_blocks_promotion(self):
        outcome = eligible_entries(self.evidence(stage(
            mandatory_verification=True,
            conclusion={"execution": "finished",
                        "result": {"status": "not_verified", "why": []}},
            findings={"established": [established("x", ["orders/window.py:2"])]},
        )))
        self.assertEqual(outcome.entries, ())

    def test_passed_required_check_becomes_a_verification_pattern(self):
        outcome = eligible_entries(self.evidence(stage(
            mandatory_verification=True,
            conclusion={"execution": "finished",
                        "result": {"status": "verified", "why": []}},
            verifications=({"id": "v1", "kind": "command", "verdict": "passed",
                            "applicable": True, "required": True,
                            "check": "pytest"},),
        )))
        self.assertEqual([item.kind for item in outcome.entries],
                         ["verification_pattern"])

    def test_extract_paths_keeps_only_repository_material(self):
        self.assertEqual(
            extract_paths(["see orders/window.py:2 and ghost/none.py"],
                          ("orders/window.py",)),
            ("orders/window.py",),
        )


class StorageRules(MemoryFixture):
    def entry(self, statement="the import window drops boundary records",
              evidence=("orders/window.py:2",), paths=("orders/window.py",),
              kind=VERIFIED_FINDING, conditions=()):
        return MemoryEntry(
            kind=kind, statement=statement, scope=self.scope,
            evidence_refs=tuple(evidence), source_run_id="run-1",
            source_mission_id="mission-1", source_commit=self.commit,
            invalidation_conditions=tuple(conditions),
            tags={"paths": list(paths), "components": ["persistence"],
                  "task_category": "investigation"},
        )

    def test_same_evidence_writes_one_logical_memory(self):
        self.store.promote([self.entry()])
        self.store.promote([self.entry()])
        self.assertEqual(len(self.store.all_entries(self.scope)), 1)

    def test_promotion_is_idempotent_after_a_crash(self):
        self.store.promote([self.entry()])
        crashed = MemoryStore(self.root / "memory.db")
        self.addCleanup(crashed.close)
        crashed.promote([self.entry()])
        self.assertEqual(len(crashed.all_entries(self.scope)), 1)

    def test_a_newer_memory_supersedes_without_erasing(self):
        self.store.promote([self.entry()])
        self.store.promote([self.entry(
            statement="the import window drops records only at DST boundaries",
            evidence=("orders/window.py:7",),
        )])
        entries = self.store.all_entries(self.scope)
        self.assertEqual(len(entries), 2)
        self.assertEqual([item.status for item in entries], [SUPERSEDED, ACTIVE])
        lookup = self.store.search(
            MemoryQuery(scope=self.scope, paths=("orders/window.py",)),
            probe=self.probe,
        )
        self.assertEqual([item.entry.status for item in lookup.used], [ACTIVE])

    def test_memory_is_never_deleted(self):
        self.store.promote([self.entry()])
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.connection.execute("DELETE FROM memories")

    def test_scope_of_one_repository_never_leaks_into_another(self):
        self.store.promote([self.entry()])
        other = MemoryScope("git:0000000000000000000000000000000000000000", "/tmp/x")
        lookup = self.store.search(
            MemoryQuery(scope=other, paths=("orders/window.py",)), probe=self.probe,
        )
        self.assertEqual(lookup.considered, ())
        self.assertEqual(lookup.used, ())

    def test_search_finds_an_entry_by_path_and_by_symbol(self):
        self.store.promote([self.entry()])
        by_path = self.store.search(
            MemoryQuery(scope=self.scope, paths=("orders/window.py",)),
            probe=self.probe,
        )
        self.assertEqual(len(by_path.used), 1)
        self.assertIn("subject match: orders/window.py", by_path.used[0].reasons)
        by_text = self.store.search(
            MemoryQuery(scope=self.scope, keywords=("boundary", "records")),
            probe=self.probe,
        )
        self.assertEqual(len(by_text.used), 1)

    def test_ranking_puts_subject_above_category_above_text(self):
        subject = self.store._rank(self.entry(), MemoryQuery(
            scope=self.scope, paths=("orders/window.py",)))[0]
        category = self.store._rank(self.entry(), MemoryQuery(
            scope=self.scope, task_category="investigation"))[0]
        text = self.store._rank(self.entry(), MemoryQuery(
            scope=self.scope, keywords=("boundary",)))[0]
        self.assertGreater(subject, category)
        self.assertGreater(category, text)

    def test_secrets_never_reach_the_memory(self):
        environment = {"POTATO_API_KEY": "super-secret-token-value"}
        with mock.patch.dict(os.environ, environment, clear=False):
            self.store.promote([self.entry(
                statement="the client sends super-secret-token-value in a header",
                evidence=("api/client.py:1",), paths=("api/client.py",),
            )])
        stored = self.store.all_entries(self.scope)[0]
        self.assertNotIn("super-secret-token-value", stored.statement)
        self.assertIn("[REDACTED]", stored.statement)

    def test_an_entry_without_evidence_is_refused(self):
        with self.assertRaises(Exception):
            MemoryEntry(kind=VERIFIED_FINDING, statement="a free recollection",
                        scope=self.scope)


class ValidityRules(MemoryFixture):
    def entry(self, **overrides):
        base = dict(
            kind=VERIFIED_FINDING, statement="the window drops boundary records",
            scope=self.scope, evidence_refs=("orders/window.py:2",),
            source_commit=self.commit,
            tags={"paths": ["orders/window.py"], "components": ["persistence"]},
        )
        base.update(overrides)
        return MemoryEntry(**base)

    def test_an_unchanged_repository_keeps_the_memory_active(self):
        self.assertEqual(evaluate_validity(self.entry(), self.probe), ACTIVE)

    def test_an_unknown_commit_makes_the_memory_a_lead(self):
        entry = self.entry(source_commit="0" * 40)
        self.assertEqual(evaluate_validity(entry, self.probe), STALE)

    def test_a_satisfied_invalidation_condition_invalidates(self):
        entry = self.entry(invalidation_conditions=(
            {"type": "path_absent", "path": "orders/gone.py"},
        ))
        self.assertEqual(evaluate_validity(entry, self.probe), INVALIDATED)

    def test_a_missing_symbol_invalidates(self):
        entry = self.entry(invalidation_conditions=(
            {"type": "symbol_absent", "path": "orders/window.py",
             "symbol": "def rebalance"},
        ))
        self.assertEqual(evaluate_validity(entry, self.probe), INVALIDATED)

    def test_material_changed_since_the_proof_becomes_a_lead(self):
        (self.repo / "orders" / "window.py").write_text(
            "def window(start, end):\n    return end, start\n", encoding="utf-8")
        subprocess.run(["git", "commit", "-aqm", "change"], cwd=self.repo,
                       check=True, env=GIT_ENV)
        probe = WorkspaceProbe(self.repo)
        self.assertEqual(evaluate_validity(self.entry(), probe), STALE)

    def test_a_stale_memory_is_never_authoritative(self):
        self.store.promote([self.entry(source_commit="0" * 40)])
        lookup = self.store.search(
            MemoryQuery(scope=self.scope, paths=("orders/window.py",)),
            probe=self.probe,
        )
        self.assertEqual(lookup.used, ())
        self.assertEqual([item.validity for item in lookup.considered], [STALE])
        self.assertEqual([item.as_dict()["label"] for item in lookup.considered],
                         ["STALE HISTORICAL LEAD"])

    def test_a_durable_invalidation_keeps_the_entry_readable(self):
        written = self.store.promote([self.entry()])[0]
        self.store.invalidate(written.memory_id, "the module was removed")
        again = self.store.get(written.memory_id)
        self.assertEqual(again.status, INVALIDATED)
        self.assertEqual(evaluate_validity(again, self.probe), INVALIDATED)


class NoProviderInvolved(MemoryFixture):
    MODULES = ("memory.py", "memory_store.py", "memory_promotion.py")
    FORBIDDEN = {"runner", "routing", "admission", "program", "multi_agent",
                 "governor", "phase4"}

    def test_memory_modules_cannot_reach_a_provider(self):
        for name in self.MODULES:
            tree = ast.parse((ROOT / name).read_text(encoding="utf-8"))
            imported = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imported.update(alias.name.split(".")[0] for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imported.add(node.module.split(".")[0])
            self.assertEqual(imported & self.FORBIDDEN, set(), name)

    def test_promotion_invokes_no_provider(self):
        import runner

        with mock.patch.object(runner, "start") as launch:
            outcome = eligible_entries(self.evidence(stage(findings={
                "established": [established("a fact", ["orders/window.py:2"])],
            })))
            self.store.promote(outcome.entries)
        launch.assert_not_called()
        self.assertEqual(outcome.provider_calls, 0)

    def test_search_invokes_no_provider(self):
        import runner

        self.store.promote([MemoryEntry(
            kind=VERIFIED_FINDING, statement="a fact", scope=self.scope,
            evidence_refs=("orders/window.py:2",), source_commit=self.commit,
            tags={"paths": ["orders/window.py"]},
        )])
        with mock.patch.object(runner, "start") as launch:
            lookup = self.store.search(
                MemoryQuery(scope=self.scope, paths=("orders/window.py",)),
                probe=self.probe,
            )
        launch.assert_not_called()
        self.assertEqual(lookup.provider_calls, 0)
        self.assertEqual(self.store.provider_calls, 0)


class FinalConclusionPromotion(MemoryFixture):
    """La cause finale vérifiée est une connaissance, pas un sous-produit."""

    CAUSE = ("the batch window ends one minute early, so orders created in the "
             "last minute of the day are never requested")

    def synthesis(self, **overrides):
        base = {
            "conclusion": self.CAUSE,
            "established_facts": ["the upper bound is start + 23h59"],
            "evidence_refs": ["orders/window.py:6"],
            "artifact_ids": ("artifact-1",),
            "verifier_verdict": "passed",
            "verified": True,
            "contested": False,
        }
        base.update(overrides)
        return base

    def test_a_verified_final_conclusion_is_promoted(self):
        outcome = eligible_entries(self.evidence(
            stage(synthesis=self.synthesis())))
        kinds = [item.kind for item in outcome.entries]
        self.assertIn(SUCCESSFUL_DIAGNOSTIC, kinds)
        diagnostic = next(item for item in outcome.entries
                          if item.kind == SUCCESSFUL_DIAGNOSTIC)
        self.assertEqual(diagnostic.statement, self.CAUSE)
        self.assertIn("orders/window.py:6", diagnostic.evidence_refs)
        self.assertEqual(diagnostic.tags["source"], "final_conclusion")
        self.assertIn(VERIFIED_FINDING, kinds)

    def test_an_unverified_conclusion_is_not_promoted(self):
        outcome = eligible_entries(self.evidence(
            stage(synthesis=self.synthesis(verified=False))))
        self.assertEqual(outcome.entries, ())
        self.assertIn(
            "the final conclusion was not accepted by an independent verification",
            [item["why"] for item in outcome.rejected],
        )

    def test_a_contested_conclusion_is_not_promoted(self):
        outcome = eligible_entries(self.evidence(
            stage(synthesis=self.synthesis(contested=True))))
        self.assertEqual(outcome.entries, ())
        self.assertIn(
            "a blocking contradiction on the final conclusion is still unresolved",
            [item["why"] for item in outcome.rejected],
        )

    def test_a_conclusion_without_evidence_is_not_promoted(self):
        outcome = eligible_entries(self.evidence(
            stage(synthesis=self.synthesis(evidence_refs=[]))))
        self.assertEqual(outcome.entries, ())
        self.assertIn("the final conclusion cites no authoritative evidence",
                      [item["why"] for item in outcome.rejected])

    def test_promoting_the_same_conclusion_twice_writes_one_memory(self):
        outcome = eligible_entries(self.evidence(
            stage(synthesis=self.synthesis())))
        self.store.promote(outcome.entries)
        self.store.promote(outcome.entries)
        diagnostics = [item for item in self.store.all_entries(self.scope)
                       if item.kind == SUCCESSFUL_DIAGNOSTIC]
        self.assertEqual(len(diagnostics), 1)

    def test_a_later_mission_finds_the_final_cause(self):
        outcome = eligible_entries(self.evidence(
            stage(synthesis=self.synthesis())))
        self.store.promote(outcome.entries)
        lookup = self.store.search(
            MemoryQuery(scope=self.scope, task_category="investigation",
                        keywords=("batch", "window", "minute")),
            probe=self.probe,
        )
        statements = [item.entry.statement for item in lookup.used]
        self.assertTrue(any(self.CAUSE == item for item in statements), statements)
        self.assertTrue(all(item.authoritative for item in lookup.used))

    def test_the_generic_diagnostic_yields_to_the_real_cause(self):
        outcome = eligible_entries(self.evidence(stage(
            synthesis=self.synthesis(),
            findings={"established": [established(
                "a descriptive fact", ["orders/window.py:2"])]},
        )))
        diagnostics = [item.statement for item in outcome.entries
                       if item.kind == SUCCESSFUL_DIAGNOSTIC]
        self.assertEqual(diagnostics, [self.CAUSE])


if __name__ == "__main__":
    unittest.main()
