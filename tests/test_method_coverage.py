"""Biais du survivant : les runs tentés sans livrable noté comptent comme couverture.

Campagne 2 : B1 et B2 (refus ProtectedPathError) et revalidation-b1-2 (Arena sans
résultat comparatif admissible) n'avaient aucun artefact noté ; ils disparaissaient de
la mesure des méthodes. Ici, leur catégorie se lit dans leurs enregistrements, n'est
jamais un échec de justesse, et une méthode ne gagne plus parce que ses runs non jugés
disparaissent des statistiques.
"""

from __future__ import annotations

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import method_learning
from graded_outcomes import (RUN_SIGNAL, SECURITY_REFUSAL, TECHNICAL_FAILURE, UNKNOWN,
                             GradeError, record_grade, record_run_coverage, run_category)
from methodology import MethodologyCatalog
from models import ArtifactKind
from performance import PerformanceSnapshot
from qualification import (QualificationError, _method_entries, _method_rows_at,
                           _validate_qualifications_payload, compile_qualifications,
                           load_qualifications, render_qualifications)
from store import SQLiteStore
from test_closure_gaps import grade_of
from test_learning_loop import INVESTIGATION

ROOT = Path(__file__).resolve().parents[1]


def event(kind, **payload):
    return SimpleNamespace(event_type=kind, payload=payload)


def run(state):
    return SimpleNamespace(state=state)


class Categories(unittest.TestCase):
    """Catégorie tirée des seuls enregistrements, motifs réels de la campagne 2."""

    def test_a_protection_refusal_is_a_security_refusal_not_a_quality_failure(self):
        # campaign-2 B2 13ee5485 : writer.change_scope_rejected puis task.failed.
        found = run_category(run("blocked"), [
            event("writer.change_scope_rejected", error_type="ProtectedPathError",
                  error="changes touch the frozen acceptance reference: tests/test_more.py"),
            event("task.failed", reason="ProtectedPathError: changes touch the frozen ..."),
            event("task.blocked", reason="dependency_not_ready")])
        self.assertEqual(found[0], SECURITY_REFUSAL)
        self.assertIn("ProtectedPathError", found[1])

    def test_a_refusal_recorded_only_in_the_task_failure_is_still_a_refusal(self):
        found = run_category(run("blocked"), [
            event("task.failed", reason="DirtySourceRepositoryError: source has changes")])
        self.assertEqual(found[0], SECURITY_REFUSAL)

    def test_a_protocol_failure_is_technical(self):
        # revalidation-b1-2 32242a98 : JSON invalide d'un candidat, Arena sans comparaison.
        found = run_category(run("blocked"), [
            event("task.failed", reason="arena_has_no_admissible_comparative_result"),
            event("run.blocked")])
        self.assertEqual(found, (TECHNICAL_FAILURE,
                                 "task.failed:arena_has_no_admissible_comparative_result"))

    def test_unfinished_cancelled_or_ungraded_runs_are_unknown(self):
        self.assertEqual(run_category(run("running"), [])[0], UNKNOWN)
        self.assertEqual(run_category(run("cancelled"), [event("run.cancelled")])[0], UNKNOWN)
        self.assertEqual(run_category(run("blocked"), [event("attempt.interrupted")])[0],
                         UNKNOWN)
        # Livré mais jamais noté : pas un succès (seule une grille juge).
        self.assertEqual(run_category(run("finished"), [event("delivery.applied")]),
                         (UNKNOWN, "delivered_without_independent_grade"))


def blocked_run(store, root, *, arena=False, events=()):
    task = {"id": "implement", "kind": "writer", "objective": "fix", "depends_on": [],
            "required": True}
    spec = {"workflow": "program.v2c", "request": "fix", "base_commit": "a" * 40,
            "repository_path": str(root), "methodology_binding": {},
            "decision_plan": {"task_type": "bug_fix", "selection_source": "natural"},
            "tasks": [task]}
    if arena:
        task["multi_agent"] = {"methodology": "bug-fix", "role": "arena_writer",
                               "output_contract": {"artifact": "isolated source snapshot"}}
        spec["multi_agent_topology"] = {"kind": "governed-writer-arena", "arena": True}
    created = store.create_program_run(spec, {})
    for kind, payload in events:
        store.append_event(created.id, kind, payload)
    store.set_run_state(created.id, "running")
    store.set_run_state(created.id, "blocked")
    return created


class RunCoverageRecording(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.source = self.root / "runtime.db"
        self.store = SQLiteStore(self.source)
        self.addCleanup(self.store.close)

    def delivered(self):
        task = {"id": "implement", "kind": "writer", "objective": "fix", "depends_on": [],
                "required": True}
        spec = {"workflow": "program.v2c", "request": "fix", "base_commit": "a" * 40,
                "repository_path": str(self.root), "methodology_binding": {},
                "decision_plan": {"task_type": "bug_fix", "selection_source": "natural"},
                "tasks": [task]}
        created = self.store.create_program_run(spec, {})
        (written,) = self.store.list_tasks(created.id)
        attempt = self.store.create_attempt(written.id)
        path = self.root / f"artifact-{created.id}.bin"
        path.write_text(created.id)
        artifact = self.store.record_artifact(
            created.id, ArtifactKind.SOURCE_SNAPSHOT, str(path), task_id=written.id,
            attempt_id=attempt.id,
            metadata={"sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                      "role": "candidate", "profile_id": "codex-w"})
        return created, artifact

    def test_a_run_without_artifact_is_recorded_once_read_only_from_its_source(self):
        refused = blocked_run(self.store, self.root, events=[
            ("writer.change_scope_rejected", {"error_type": "ProtectedPathError"})])
        before = hashlib.sha256(self.source.read_bytes()).hexdigest()
        target = self.root / "learning"
        dry = record_run_coverage(target, refused.id, source=self.source)
        self.assertEqual((dry["mode"], dry["category"], dry["topology"], dry["task_type"],
                          dry["created"]), ("dry_run", SECURITY_REFUSAL, "solo", "bug_fix", 0))
        self.assertEqual(record_run_coverage(target, refused.id, source=self.source,
                                             apply=True)["created"], 1)
        self.assertEqual(record_run_coverage(target, refused.id, source=self.source,
                                             apply=True)["created"], 0)  # append-only, une fois
        self.assertEqual(hashlib.sha256(self.source.read_bytes()).hexdigest(), before)
        with self.assertRaises(GradeError):
            record_run_coverage(target, refused.id, source=target / "governor.db")
        with self.assertRaises(GradeError):
            record_run_coverage(target, "no-such-run", source=self.source)

    def test_coverage_never_becomes_a_profile_quality_and_grades_take_precedence(self):
        target = self.root / "learning"
        run_a, artifact = self.delivered()
        grade = self.root / "grade.json"
        grade.write_text(json.dumps(grade_of((artifact, "PASS"))))
        record_grade(target, run_a.id, grade, apply=True, source=self.source)
        (target / "bench").mkdir()
        (target / "bench" / "results.jsonl").write_text("")
        plain = compile_qualifications(target, benchmark_root=target / "bench",
                                       output=self.root / "plain.json")
        technical = blocked_run(self.store, self.root, arena=True, events=[
            ("task.failed", {"reason": "arena_has_no_admissible_comparative_result"})])
        record_run_coverage(target, technical.id, source=self.source, apply=True)
        # Le run noté reçoit aussi une couverture : sa note de grille prime.
        record_run_coverage(target, run_a.id, source=self.source, apply=True)
        covered = compile_qualifications(target, benchmark_root=target / "bench",
                                         output=self.root / "covered.json")
        # Qualités de profils et sources d'outcomes : identiques.
        self.assertEqual(plain["qualifications"], covered["qualifications"])
        self.assertEqual(plain["sources"]["outcome_observations"],
                         covered["sources"]["outcome_observations"])
        self.assertEqual(covered["sources"]["method_coverage"]["record_count"], 2)
        methods = {(item["task_type"], item["topology"]): item for item in covered["methods"]}
        solo, arena = methods[("bug_fix", "solo")], methods[("bug_fix", "arena")]
        self.assertEqual((solo["success_count"], solo["sample_count"]), (1, 1))
        self.assertNotIn("coverage", solo)  # la note a primé : rien de non jugé
        self.assertEqual((arena["sample_count"], arena["failure_count"]), (0, 0))
        self.assertEqual(arena["coverage"], {"attempted": 1, "judged": 0,
                                             "security_refusal": 0, "technical_failure": 1,
                                             "unknown": 0})
        rendered = render_qualifications(covered, file_digest="0" * 64)
        self.assertIn("- bug_fix/arena: insufficient_data samples=0 success=0 failures=0 "
                      "neutral=0 coverage attempted=1 judged=0 security_refusal=0 "
                      "technical_failure=1 unknown=0", rendered)
        self.assertNotIn("coverage", rendered.split("- bug_fix/solo")[1].splitlines()[0])
        load_qualifications(self.root / "covered.json")  # instantané valide et canonique


def graded(task_type, topology, successes, samples):
    """Une tâche distincte par run noté, auteur admissible, modèle servi connu."""
    return [{"case": f"{task_type}-{topology}-{index}", "profiles": ["codex-default"],
             "served": ["gpt-x"], "success_count": int(index < successes),
             "failure_count": int(index >= successes)} for index in range(samples)]


POOL = frozenset({"codex-default"})


def entry(task_type, topology, successes, samples, *, attempted=None, technical=0,
          refused=0, unknown=0, neutral=0):
    found = {"task_type": task_type, "topology": topology, "sample_count": samples,
             "success_count": successes, "failure_count": samples - successes,
             "neutral_count": neutral,
             "status": "measured" if samples >= 3 else "insufficient_data",
             "graded_runs": graded(task_type, topology, successes, samples)}
    if attempted is not None:
        found["coverage"] = {"attempted": attempted, "judged": samples,
                             "security_refusal": refused, "technical_failure": technical,
                             "unknown": unknown}
    return found


def snapshot(*entries):
    return PerformanceSnapshot({"qualifications": [], "min_samples": 3,
                                "methods": list(entries)})


class EntriesAndSchema(unittest.TestCase):
    def rows(self, run_id, result="success", *, coverage=None, topology="solo"):
        row = {"dedup_key": f"{run_id}-{result}-{coverage}", "run_id": run_id,
               "result": result, "methodology": "bug-fix", "topology": topology,
               "task_type": "bug_fix"}
        if coverage:
            row.update(result="neutral", coverage=coverage)
        return row

    def test_without_coverage_an_entry_is_exactly_the_previous_one(self):
        rows = [self.rows("r1"), self.rows("r2", "failure"), self.rows("r3", "neutral")]
        (found,), _ = _method_entries(rows, 3)
        self.assertEqual(set(found), {"task_type", "topology", "sample_count",
                                      "success_count", "failure_count", "neutral_count",
                                      "status", "methodologies", "provenance",
                                      "graded_runs"})
        self.assertEqual((found["sample_count"], found["neutral_count"]), (2, 1))

    def test_categories_are_counted_never_as_failures(self):
        rows = [self.rows("r1"), self.rows("r2", coverage="security_refusal"),
                self.rows("r3", coverage="technical_failure"),
                self.rows("r4", coverage="unknown"), self.rows("r5", "neutral")]
        (found,), _ = _method_entries(rows, 3)
        self.assertEqual((found["success_count"], found["failure_count"],
                          found["sample_count"], found["neutral_count"]), (1, 0, 1, 1))
        self.assertEqual(found["coverage"], {"attempted": 5, "judged": 1,
                                             "security_refusal": 1, "technical_failure": 1,
                                             "unknown": 1})

    def test_inconsistent_coverage_is_refused(self):
        base = {"schema": "potato.qualifications.v1", "min_samples": 3, "sources": {},
                "excluded": {}, "qualifications": []}
        good = entry("bug_fix", "arena", 4, 4, attempted=6, technical=1, refused=1)
        _validate_qualifications_payload({**base, "methods": [good]}, "t")
        bad = entry("bug_fix", "arena", 4, 4, attempted=7, technical=1, refused=1)
        with self.assertRaises(QualificationError):
            _validate_qualifications_payload({**base, "methods": [bad]}, "t")


class CoverageAwareChoice(unittest.TestCase):
    """Même demande naturelle que les scénarios de method_learning (Solo lexical)."""

    def setUp(self):
        self.catalog = MethodologyCatalog(ROOT)

    def choose(self, *entries):
        return method_learning.choose(snapshot(*entries), INVESTIGATION, self.catalog,
                                      admissible=POOL)

    def test_arena_still_wins_when_its_runs_are_all_judged(self):
        choice = self.choose(entry("investigation", "arena", 10, 10),
                             entry("investigation", "solo", 3, 10))
        self.assertEqual(choice.chosen, "arena")

    def test_arena_does_not_win_because_its_failed_runs_vanished(self):
        # Avant la couverture : 10/10 contre 3/10 → Arena. Mais 10 runs Arena sur 20
        # n'ont rien livré (techniques ou refusés) et le Solo a tout livré.
        choice = self.choose(
            entry("investigation", "arena", 10, 10, attempted=20, technical=6, refused=4),
            entry("investigation", "solo", 3, 10, attempted=10))
        self.assertEqual(choice.chosen, "solo")
        self.assertTrue(choice.reason.startswith("coverage:"), choice.reason)
        self.assertEqual(choice.coverage, {"arena": (10, 20), "solo": (10, 10)})
        self.assertEqual(choice.as_dict()["coverage"]["arena"],
                         {"judged": 10, "attempted": 20})
        # Rien n'a été converti en échec de justesse : les essais restent ceux notés.
        self.assertEqual(choice.evidence, {"arena": (10, 10), "solo": (3, 10)})

    def test_a_small_unjudged_excess_does_not_hide_a_real_separation(self):
        choice = self.choose(
            entry("investigation", "arena", 10, 10, attempted=11, technical=1),
            entry("investigation", "solo", 3, 10, attempted=10))
        self.assertEqual(choice.chosen, "arena")
        self.assertIn("attempted: solo 10, arena 11", choice.reason)

    def test_equal_unjudged_shares_are_not_held_against_arena(self):
        choice = self.choose(
            entry("investigation", "arena", 10, 10, attempted=15, technical=5),
            entry("investigation", "solo", 3, 10, attempted=15, refused=5))
        self.assertEqual(choice.chosen, "arena")

    def test_solo_stays_when_judged_runs_do_not_separate_whatever_the_coverage(self):
        choice = self.choose(entry("investigation", "arena", 4, 4, attempted=6, technical=1,
                                   refused=1),
                             entry("investigation", "solo", 2, 3, attempted=4, refused=1))
        self.assertEqual(choice.chosen, "solo")
        self.assertIn("attempted: solo 4, arena 6", choice.reason)

    def test_an_old_snapshot_without_coverage_decides_as_before(self):
        choice = self.choose(entry("investigation", "arena", 10, 10),
                             entry("investigation", "solo", 3, 10))
        self.assertEqual(choice.coverage, {})
        self.assertNotIn("coverage", choice.as_dict())

    def test_control_worlds_never_switch_on_vanished_failures(self):
        import random

        rng = random.Random(20261017)
        wrong_before = wrong_after = 0
        for _ in range(60):
            # Arena : 40 % des runs n'aboutissent pas (refus/technique) ; quand ils
            # aboutissent, ils sont justes. Solo : tous jugés, justes à 60 %. Sur les
            # tentés, l'Arena livre juste ~60 % : aucune supériorité à montrer.
            attempted = 20
            delivered = sum(rng.random() > 0.4 for _ in range(attempted))
            solo = sum(rng.random() < 0.6 for _ in range(attempted))
            survivors_only = self.choose(
                entry("investigation", "arena", delivered, delivered),
                entry("investigation", "solo", solo, attempted))
            covered = self.choose(
                entry("investigation", "arena", delivered, delivered, attempted=attempted,
                      technical=attempted - delivered),
                entry("investigation", "solo", solo, attempted, attempted=attempted))
            wrong_before += survivors_only.chosen == "arena"
            wrong_after += covered.chosen == "arena"
        # Sans couverture, le biais fait choisir l'Arena dans la plupart des mondes
        # (44 sur 60 avec cette graine) ; avec, il ne reste que le risque d'erreur du
        # test exact (≤ 5 %, ici au plus 3 mondes sur 60).
        self.assertGreaterEqual(wrong_before, 40, wrong_before)
        self.assertLessEqual(wrong_after, 3, wrong_after)


if __name__ == "__main__":
    unittest.main()
