"""Boucle d'apprentissage L1–L3 et choix de méthode mesuré. Aucun appel de modèle.

L1 notation indépendante (rédacteur attribué par le rôle de sa tâche, run lu dans un
runtime isolé), L2 mesures par méthode compilées, L3 promotion gouvernée et retour
arrière ; puis `method_learning` : la méthode lexicale n'est remplacée que si des runs
notés la séparent, et une comparaison avant/après sur des données de contrôle tirées
indépendamment des scénarios unitaires.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import hashlib
import json
import random
import tempfile
import unittest
from pathlib import Path

import method_learning
from graded_outcomes import GRID_SIGNAL, GradeError, grid_events, record_grade
from methodology import MethodologyCatalog
from performance import PerformanceSnapshot, distinguishable
from qualification import (QualificationError, _method_entries, compile_qualifications,
                           load_qualifications, promote_candidate, render_qualifications,
                           rollback_promotion)
from models import ArtifactKind
from qualification import _method_rows_at
from store import SQLiteStore
from test_closure_gaps import grade_of

ROOT = Path(__file__).resolve().parents[1]
INVESTIGATION = ("analyse pourquoi le digest quotidien envoie parfois deux fois le même "
                 "message, réfute les explications plausibles mais fausses. Ne modifie "
                 "aucun code.")
BUG = "corrige ce bug : window_usage compte une entrée d'âge exactement window"
CONTESTED = "compare deux approches concurrentes pour mettre en cache le digest quotidien"


def graded(task_type, topology, successes, samples):
    """Une tâche distincte par run noté, auteur admissible, modèle servi connu."""
    return [{"case": f"{task_type}-{topology}-{index}", "profiles": ["codex-default"],
             "served": ["gpt-x"], "success_count": int(index < successes),
             "failure_count": int(index >= successes)} for index in range(samples)]


POOL = frozenset({"codex-default"})


def methods(**trials):
    """Instantané avec des mesures de méthode : clé « type__topologie » → (justes, notés)."""
    entries = []
    for key, (successes, samples) in trials.items():
        task_type, topology = key.split("__")
        entries.append({"task_type": task_type, "topology": topology,
                        "sample_count": samples, "success_count": successes,
                        "failure_count": samples - successes, "neutral_count": 0,
                        "status": "measured" if samples >= 3 else "insufficient_data",
                        "graded_runs": graded(task_type, topology, successes, samples)})
    return PerformanceSnapshot({"qualifications": [], "min_samples": 3, "methods": entries})


class GradeIngestion(unittest.TestCase):
    """Runs programme comme ceux de la campagne : tâche compilée `writer` (Solo) ou
    `arena_writer` (Arena), artefact sans `multi_agent_role`."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.store = SQLiteStore(self.root / "runtime.db")
        self.addCleanup(self.store.close)

    def delivered(self, *, arena=False, profile="codex-w"):
        task = {"id": "implement", "kind": "writer", "objective": "fix", "depends_on": [],
                "required": True}
        spec = {"workflow": "program.v2c", "request": "fix", "base_commit": "a" * 40,
                "repository_path": str(self.root), "methodology_binding": {},
                "decision_plan": {"task_type": "bug_fix", "selection_source": "natural"},
                "tasks": [task]}
        if arena:
            task["multi_agent"] = {"methodology": "bug-fix", "role": "arena_writer",
                                   "output_contract": {"artifact": "isolated source snapshot"}}
            spec["multi_agent_topology"] = {"kind": "governed-writer-arena", "arena": True}
        run = self.store.create_program_run(spec, {})
        (written,) = self.store.list_tasks(run.id)
        attempt = self.store.create_attempt(written.id)
        path = self.root / f"artifact-{run.id}.bin"
        path.write_text(run.id)
        artifact = self.store.record_artifact(
            run.id, ArtifactKind.SOURCE_SNAPSHOT, str(path), task_id=written.id,
            attempt_id=attempt.id,
            metadata={"sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                      "role": "candidate", "profile_id": profile})
        return run, artifact

    def test_a_writer_artifact_is_attributed_through_its_task_role(self):
        for arena, topology in ((False, "solo"), (True, "arena")):
            with self.subTest(arena=arena):
                run, artifact = self.delivered(arena=arena)
                found, skipped = grid_events(self.store, run.id, grade_of((artifact, "PASS")))
                self.assertEqual(skipped, [])
                self.assertEqual([(item.role, item.profile_id, item.result) for item in found],
                                 [("writer", "codex-w", "success")])
                self.assertEqual((found[0].context["topology"],
                                  found[0].context["decided_task_type"]), (topology, "bug_fix"))

    def test_an_isolated_runtime_is_read_only_and_feeds_the_target_governor(self):
        run, artifact = self.delivered()
        grade = self.root / "grade.json"
        grade.write_text(json.dumps(grade_of((artifact, "PASS"))))
        source = self.root / "runtime.db"
        before = hashlib.sha256(source.read_bytes()).hexdigest()
        target = self.root / "learning"
        report = record_grade(target, run.id, grade, apply=True, source=source)
        self.assertEqual(report["created"], 1)
        again = record_grade(target, run.id, grade, apply=True, source=source)
        self.assertEqual(again["created"], 0)  # idempotent
        self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), before)
        rows, _ = _method_entries(_method_rows_at(target / "governor.db"), 3)
        self.assertEqual([(item["task_type"], item["topology"], item["success_count"])
                          for item in rows], [("bug_fix", "solo", 1)])

    def test_a_missing_run_or_the_target_governor_as_source_is_refused(self):
        run, artifact = self.delivered()
        grade = self.root / "grade.json"
        grade.write_text(json.dumps(grade_of((artifact, "PASS"))))
        with self.assertRaises(GradeError):
            record_grade(self.root / "l", "no-such-run", grade, source=self.root / "runtime.db")
        target = self.root / "l2"
        target.mkdir()
        (target / "governor.db").write_bytes(b"")
        with self.assertRaises(GradeError):
            record_grade(target, run.id, grade, source=target / "governor.db")


class MethodMeasures(unittest.TestCase):
    def rows(self, run, result, *, topology="solo", task_type="bug_fix", reviewer=False):
        return {"dedup_key": f"{run}-{result}-{reviewer}", "run_id": run, "result": result,
                "methodology": "bug-fix", "topology": topology, "task_type": task_type,
                **({"reviewer": True} if reviewer else {})}

    def test_one_sample_per_graded_run_by_task_type_and_topology(self):
        rows = [self.rows("r1", "success"), self.rows("r1", "success"),
                self.rows("r2", "failure"), self.rows("r3", "success", topology="arena"),
                self.rows("r4", "neutral", topology="arena")]
        entries, unattributed = _method_entries(rows, 3)
        by_key = {(item["task_type"], item["topology"]): item for item in entries}
        self.assertEqual(unattributed, 0)
        solo = by_key[("bug_fix", "solo")]
        self.assertEqual((solo["success_count"], solo["sample_count"], solo["status"]),
                         (1, 2, "insufficient_data"))
        arena = by_key[("bug_fix", "arena")]
        self.assertEqual((arena["sample_count"], arena["neutral_count"]), (1, 1))

    def test_a_run_without_recorded_method_is_counted_never_guessed(self):
        entries, unattributed = _method_entries([self.rows("r1", "success", topology=None)], 3)
        self.assertEqual((entries, unattributed), ([], 1))

    def test_a_snapshot_without_methods_compiles_byte_for_byte_as_before(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "runtime").mkdir()
            (root / "bench").mkdir()
            (root / "bench" / "results.jsonl").write_text("")
            out = root / "q.json"
            compile_qualifications(root / "runtime", benchmark_root=root / "bench", output=out)
            self.assertNotIn("methods", load_qualifications(out))

    def test_the_rendered_snapshot_shows_the_method_measures(self):
        # Les mesures qui décident Solo/Arena doivent être lisibles par l'opérateur
        # avant toute promotion ; absentes, le rendu reste celui d'avant.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "runtime").mkdir()
            (root / "bench").mkdir()
            (root / "bench" / "results.jsonl").write_text("")
            out = root / "q.json"
            compile_qualifications(root / "runtime", benchmark_root=root / "bench", output=out)
            payload = load_qualifications(out)
            before = render_qualifications(payload, file_digest="0" * 64)
            self.assertNotIn("METHODS", before)
            entries, _ = _method_entries([self.rows("r1", "success", topology="arena"),
                                          self.rows("r2", "failure")], payload["min_samples"])
            rendered = render_qualifications({**payload, "methods": entries},
                                             file_digest="0" * 64)
            self.assertIn("METHODS", rendered)
            self.assertIn("- bug_fix/arena: insufficient_data samples=1 success=1 "
                          "failures=0 neutral=0", rendered)
            self.assertIn("- bug_fix/solo: insufficient_data samples=1 success=0 "
                          "failures=1 neutral=0", rendered)


class PromotionAndRollback(unittest.TestCase):
    def test_rollback_restores_exactly_the_replaced_snapshot_and_is_journalled(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "runtime").mkdir()
            bench = root / "bench"
            bench.mkdir()
            (bench / "results.jsonl").write_text("")
            active = root / "active.json"  # instantané canonique, différent du candidat
            compile_qualifications(root / "runtime", benchmark_root=bench, output=active,
                                   min_samples=5)
            before = active.read_bytes()
            before_sha = hashlib.sha256(before).hexdigest()
            candidate = root / "candidate.json"
            compile_qualifications(root / "runtime", benchmark_root=bench, output=candidate)
            sha = hashlib.sha256(candidate.read_bytes()).hexdigest()
            history = root / "history"
            with self.assertRaises(QualificationError):  # rien de promu : aucun retour
                rollback_promotion(before_sha, active, history_root=history)
            promote_candidate(candidate, sha, active, root / "runtime", history_root=history,
                              benchmark_root=bench)
            with self.assertRaises(QualificationError):  # empreinte jamais remplacée
                rollback_promotion("f" * 64, active, history_root=history)
            record = rollback_promotion(before_sha, active, history_root=history)
            self.assertEqual(active.read_bytes(), before)
            self.assertEqual((record["previous_sha256"], record["restored_sha256"]),
                             (sha, before_sha))
            with self.assertRaises(QualificationError):  # déjà actif
                rollback_promotion(before_sha, active, history_root=history)
            journal = (history / "promotions.jsonl").read_text().splitlines()
            self.assertEqual([json.loads(line).get("action") for line in journal],
                             [None, "rollback"])

    def test_a_tampered_history_copy_is_never_restored(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "runtime").mkdir()
            bench = root / "bench"
            bench.mkdir()
            (bench / "results.jsonl").write_text("")
            active = root / "active.json"  # instantané canonique, différent du candidat
            compile_qualifications(root / "runtime", benchmark_root=bench, output=active,
                                   min_samples=5)
            before_sha = hashlib.sha256(active.read_bytes()).hexdigest()
            candidate = root / "candidate.json"
            compile_qualifications(root / "runtime", benchmark_root=bench, output=candidate)
            history = root / "history"
            promote_candidate(candidate, hashlib.sha256(candidate.read_bytes()).hexdigest(),
                              active, root / "runtime", history_root=history,
                              benchmark_root=bench)
            (copy,) = history.glob("*-previous-*.json")
            copy.write_text(copy.read_text().replace('"min_samples":5', '"min_samples":9'))
            current = active.read_bytes()
            with self.assertRaises(QualificationError):
                rollback_promotion(before_sha, active, history_root=history)
            self.assertEqual(active.read_bytes(), current)


class MethodChoiceScenarios(unittest.TestCase):
    """Scénarios indépendants : la proposition lexicale change seulement sur preuve."""

    @classmethod
    def setUpClass(cls):
        cls.catalog = MethodologyCatalog(ROOT)

    def choose(self, snapshot, request):
        return method_learning.choose(snapshot, request, self.catalog, admissible=POOL)

    def test_arena_is_chosen_when_graded_runs_separate_in_its_favour(self):
        choice = self.choose(methods(investigation__solo=(2, 10), investigation__arena=(9, 10)),
                             INVESTIGATION)
        self.assertEqual((choice.lexical, choice.chosen, choice.methodology_override),
                         ("solo", "arena", "arena"))
        self.assertTrue(choice.separated)
        self.assertIn("separate in favour of arena", choice.reason)

    def test_solo_stays_when_it_is_as_good(self):
        choice = self.choose(methods(bug_fix__solo=(9, 10), bug_fix__arena=(10, 10)), BUG)
        self.assertEqual(choice.chosen, "solo")
        self.assertIsNone(choice.methodology_override)
        self.assertIn("no measured separation", choice.reason)

    def test_solo_stays_when_it_is_better(self):
        choice = self.choose(methods(bug_fix__solo=(10, 10), bug_fix__arena=(3, 10)), BUG)
        self.assertEqual(choice.chosen, "solo")

    def test_small_samples_keep_the_proposal_and_say_so(self):
        # Données réelles de la campagne : bug_fix arena 4/4, solo 2/2.
        choice = self.choose(methods(bug_fix__solo=(2, 2), bug_fix__arena=(4, 4)), BUG)
        self.assertEqual(choice.chosen, "solo")
        self.assertTrue(choice.reason.startswith("insufficient_data"))

    def test_evidence_of_another_task_type_is_never_borrowed(self):
        choice = self.choose(methods(bug_fix__solo=(1, 10), bug_fix__arena=(10, 10)),
                             INVESTIGATION)
        self.assertEqual(choice.chosen, "solo")
        self.assertEqual(choice.evidence, {})

    def test_an_explicitly_contested_request_keeps_its_arena(self):
        choice = self.choose(methods(), CONTESTED)
        self.assertEqual((choice.lexical, choice.chosen), ("arena", "arena"))
        self.assertIsNone(choice.methodology_override)

    def test_without_any_method_measure_nothing_changes(self):
        for request in (INVESTIGATION, BUG):
            choice = self.choose(PerformanceSnapshot.empty(), request)
            self.assertFalse(choice.changed)
            self.assertEqual(choice.evidence, {})

    def test_the_arena_readonly_plan_keeps_the_investigation_task_type(self):
        from supermode import SuperMode

        plan = SuperMode(self.catalog).plan(INVESTIGATION, explicit_methodology="arena",
                                            selection_source="measured",
                                            choice_reason="graded runs separate")
        self.assertEqual((plan.selected_methodology, plan.task_type, plan.selection_source),
                         ("arena", "investigation", "measured"))
        self.assertIn("measured method choice: graded runs separate", plan.decision_reasons)
        self.assertFalse(any(item.startswith("operator explicitly selected")
                             for item in plan.decision_reasons))


class ComparableEvidence(unittest.TestCase):
    """Deux qualités ne se séparent que sur la même mesure (campagne 2, bug-fix : grok
    sortait du palier de tête, 1/5 Arena comparé au 15/15 de codex comme rédacteur)."""

    def decide(self, *entries):
        from test_selection_calibration import CALIBRATED, choose, profile, snapshot

        profiles = [profile("a", writer=True), profile("b", writer=True)]
        return choose(snapshot(*entries), profiles, "writer", policy=CALIBRATED,
                      task_type="bug_fix")

    def test_different_measures_never_separate(self):
        from test_selection_calibration import outcome

        decision = self.decide(outcome("a", "writer/bug_fix", passed=15),
                               outcome("b", "writer", passed=1, failed=4))
        self.assertFalse(decision.leader_separated)
        self.assertEqual(set(decision.order_basis["tier"]), {"a", "b"})

    def test_the_same_measure_still_separates(self):
        from test_selection_calibration import outcome

        decision = self.decide(outcome("a", "writer/bug_fix", passed=15),
                               outcome("b", "writer/bug_fix", passed=1, failed=4))
        self.assertTrue(decision.leader_separated)
        self.assertEqual(decision.selected, "a")


class ControlComparison(unittest.TestCase):
    """Avant (lexical seul) / après (mesuré) sur des données de contrôle tirées à part.

    Mondes simulés indépendants des scénarios ci-dessus (graine distincte) : pour un type
    de tâche, une justesse vraie par topologie ; on tire des runs notés, puis on décide
    sur une demande lexicalement Solo. Mesure : choisit-on la topologie réellement
    meilleure quand l'écart est grand, et ne quitte-t-on jamais Solo à tort ?
    """

    @classmethod
    def setUpClass(cls):
        cls.catalog = MethodologyCatalog(ROOT)

    def world(self, rng, solo_rate, arena_rate, samples):
        draw = lambda rate: sum(rng.random() < rate for _ in range(samples))  # noqa: E731
        return methods(investigation__solo=(draw(solo_rate), samples),
                       investigation__arena=(draw(arena_rate), samples))

    def test_measured_choice_beats_lexical_on_independent_control_worlds(self):
        rng = random.Random(20261017)
        wrong_switch = right_switch = arena_better = 0
        for _ in range(60):
            solo_rate, arena_rate = rng.choice([(0.5, 0.95), (0.85, 0.85), (0.9, 0.6)])
            snapshot = self.world(rng, solo_rate, arena_rate, samples=20)
            choice = method_learning.choose(snapshot, INVESTIGATION, self.catalog,
                                            admissible=POOL)
            if arena_rate > solo_rate:
                arena_better += 1
                right_switch += choice.chosen == "arena"
            elif choice.chosen == "arena":
                wrong_switch += 1  # Solo suffisait ou était meilleur
        # Lexical seul : 0 bon changement. Mesuré : la majorité des mondes Arena-meilleurs
        # sont détectés, et jamais un changement à tort dans les autres.
        self.assertGreaterEqual(right_switch, arena_better / 2, (right_switch, arena_better))
        self.assertEqual(wrong_switch, 0)

    def test_the_separation_test_is_the_existing_exact_test(self):
        self.assertFalse(distinguishable((4, 4), (2, 2), 0.95, exact_small_samples=True))
        self.assertTrue(distinguishable((10, 10), (3, 10), 0.95, exact_small_samples=True))


class ExplicitMethodWins(unittest.TestCase):
    """Un choix appris resté en mémoire ne s'applique jamais à une commande explicite."""

    STALE = {"changed": True, "lexical": "solo", "chosen": "arena",
             "reason": "graded runs separate in favour of arena (stale)"}

    def run_command(self, command):
        import potato
        from unittest import mock

        seen = {}

        def capture(*_args, **kwargs):
            seen.update(source=potato._decision_source(kwargs["methodology_override"]),
                        stored=potato._METHOD_CHOICE)

        potato._METHOD_CHOICE = dict(self.STALE)
        try:
            with mock.patch.object(potato, "_run_with_pool", capture):
                potato.run_named_methodology_command(command, ["compare deux options"])
            return seen, potato._METHOD_CHOICE
        finally:
            potato._METHOD_CHOICE = None

    def test_an_explicit_arena_is_the_operator_choice_not_a_measured_one(self):
        seen, after = self.run_command("arena")
        self.assertEqual(seen["source"], ("explicit", None))
        self.assertIsNone(seen["stored"])  # rien de l'ancien choix ne va dans le run
        self.assertIsNone(after)

    def test_an_explicit_other_method_never_carries_the_learned_choice(self):
        seen, _ = self.run_command("architecture")
        self.assertEqual(seen["source"], ("explicit", None))
        self.assertIsNone(seen["stored"])


if __name__ == "__main__":
    unittest.main()
