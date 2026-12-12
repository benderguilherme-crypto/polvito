"""Un APPROVED n'est pas une réussite factuelle quand la grille indépendante le réfute.

Cas réel de la validation de robustesse (17 oct.), inv-3 : Interrogate APPROVED (la
relecture accepte le rapport de réconciliation) ; l'oracle caché trouve 5 défauts sur 6
et un leurre signalé comme défaut. Le vérificateur n'avait pas l'oracle et ne doit jamais
l'avoir ; la grille indépendante, notée hors de tout modèle, tranche la justesse. Le
moteur garde les deux : le verdict du vérificateur et la note, sans jamais fondre un
APPROVED réfuté en réussite (apprentissage, couverture des méthodes, bilan du run).
Aucun appel de modèle. Les règles d'évaluation (§2, seuil des investigations) ne sont
pas des règles du moteur : elles ne sont ni lues ni modifiées ici.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import hashlib
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from governor import ResourceGovernor
from graded_outcomes import GRID_SIGNAL, UNKNOWN, grid_events, run_category
from models import ArtifactKind, VerificationKind, VerificationVerdict
from outcomes import FALSE_ACCEPT_SIGNAL, TRUE_ACCEPT_SIGNAL
from qualification import _method_entries, _method_rows_at
from run_overview import build
from run_overview_view import lines, next_actions
from test_closure_gaps import grade_of
from test_outcomes import OutcomeFixture

try:
    import tests.test_session_methods as methods_tests
except ImportError:
    import test_session_methods as methods_tests


class Inv3LearningTests(OutcomeFixture):
    """Reproduction d'inv-3 : rapport de réconciliation relu et approuvé, grille FAIL."""

    def reconciled(self):
        return self.snapshot("claude-default", observed=["claude-opus-5-5"],
                             extra={"multi_agent_role": "review_reconciler"})

    def events(self, grade):
        found, _ = grid_events(self.store, self.run.id, grade)
        return {(item.signal, item.profile_id): (item.result, item.neutral_reason)
                for item in found}

    def test_an_approved_report_refuted_by_the_grid_is_a_failure_and_a_false_accept(self):
        report = self.reconciled()
        self.review(report, VerificationVerdict.PASSED, profile="codex-default")
        found = self.events(grade_of((report, "FAIL")))
        self.assertEqual(found, {
            (GRID_SIGNAL, "claude-default"): ("failure", None),        # auteur : faux
            (GRID_SIGNAL, "codex-default"): ("failure", None),         # verdict : faux
            (FALSE_ACCEPT_SIGNAL, "codex-default"): ("failure", None),  # faux accept compté
        })

    def test_negative_cases_keep_their_meaning(self):
        cases = {
            # Approuvé et juste : réussite, vrai accept.
            ("PASS", VerificationVerdict.PASSED): {
                (GRID_SIGNAL, "claude-default"): ("success", None),
                (GRID_SIGNAL, "codex-default"): ("success", None),
                (TRUE_ACCEPT_SIGNAL, "codex-default"): ("success", None)},
            # Rejeté et faux : rejet juste, jamais un faux accept.
            ("FAIL", VerificationVerdict.FAILED): {
                (GRID_SIGNAL, "claude-default"): ("failure", None),
                (GRID_SIGNAL, "codex-default"): ("success", None)},
            # Grille non concluante : rien n'est déduit, ni réussite ni échec.
            ("NEUTRAL", VerificationVerdict.PASSED): {
                (GRID_SIGNAL, "claude-default"): ("neutral", "grid_neutral"),
                (GRID_SIGNAL, "codex-default"): ("neutral", "grid_or_verdict_inconclusive")},
        }
        for (mark, verdict), expected in cases.items():
            with self.subTest(mark=mark, verdict=verdict):
                report = self.reconciled()
                self.review(report, verdict, profile="codex-default")
                self.assertEqual(self.events(grade_of((report, mark))), expected)

    def test_an_approved_run_without_grade_is_never_a_success_of_its_method(self):
        run = SimpleNamespace(state="finished")
        approved = [SimpleNamespace(event_type="run.finished", payload={})]
        self.assertEqual(run_category(run, approved),
                         (UNKNOWN, "finished_without_delivery"))
        delivered = [*approved, SimpleNamespace(event_type="delivery.applied", payload={})]
        self.assertEqual(run_category(run, delivered),
                         (UNKNOWN, "delivered_without_independent_grade"))

    def test_the_refuted_run_is_a_failure_sample_of_its_method(self):
        governor = ResourceGovernor(Path(self.temp_dir.name) / "target")
        spec = {"workflow": "program.v2c", "request": "audit", "base_commit": "a" * 40,
                "repository_path": self.temp_dir.name,
                "methodology_binding": {"execution_role": "readonly"},
                "decision_plan": {"task_type": "review", "selection_source": "natural"},
                "tasks": [{"id": "reconcile", "kind": "agent_readonly", "objective": "o",
                           "depends_on": [], "required": True}]}
        run = self.store.create_program_run(spec, {})
        (task,) = self.store.list_tasks(run.id)
        attempt = self.store.create_attempt(task.id)
        path = Path(self.temp_dir.name) / "reconcile.json"
        path.write_text("{}")
        report = self.store.record_artifact(
            run.id, ArtifactKind.REPORT, str(path), task_id=task.id, attempt_id=attempt.id,
            metadata={"sha256": hashlib.sha256(b"{}").hexdigest(), "profile_id": "claude-default",
                      "multi_agent_role": "review_reconciler"})
        events, _ = grid_events(self.store, run.id, grade_of((report, "FAIL")))
        governor.record_outcomes(events)
        [entry] = _method_entries(_method_rows_at(governor.database_path), 3)[0]
        self.assertEqual((entry["task_type"], entry["success_count"], entry["failure_count"]),
                         ("review", 0, 1))


class Inv3OverviewTests(methods_tests.MethodFixture, unittest.TestCase):
    """Le bilan du run garde le verdict du vérificateur et la note indépendante, côte à côte."""

    def approved_readonly(self, *, mark=None, author_identity=None):
        self.readonly_launch()(request="audit du module de file d'attente", models="x")
        run = self.store.connection.execute(
            "SELECT id FROM runs ORDER BY created_at DESC LIMIT 1").fetchone()[0]
        if mark is not None:
            (task,) = self.store.list_tasks(run)
            attempt = self.store.create_attempt(task.id)
            path = Path(self.root) / f"reconcile-{run}.json"
            path.write_text(json.dumps({"findings": []}))
            report = self.store.record_artifact(
                run, ArtifactKind.REPORT, str(path), task_id=task.id, attempt_id=attempt.id,
                metadata={"sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                          "profile_id": "claude-default", "multi_agent_role": "review_reconciler",
                          **({"served_identity": author_identity} if author_identity else {})})
            self.store.record_verification(
                run, VerificationKind.REVIEW, VerificationVerdict.PASSED, task_id=task.id,
                attempt_id=attempt.id,
                details={"artifact_id": report.id, "artifact_sha256": report.metadata["sha256"]})
            events, _ = grid_events(self.store, run, grade_of((report, mark)))
            ResourceGovernor(self.root).record_outcomes(events)
        approved = {"result": "approved", "verification": "passed", "execution": "finished"}
        with mock.patch("program.ProgramCoordinator.outcome", return_value=approved):
            overview = build(self.root, run)
        return overview, "\n".join(lines(overview, "fr"))

    def test_an_approved_run_refuted_by_the_grid_says_so(self):
        overview, text = self.approved_readonly(mark="FAIL")
        self.assertEqual(overview["result"], "approved")  # le verdict historique reste
        self.assertEqual(overview["independent_grade"], {"grade": "FAIL", "grids": ["grid-T"]})
        self.assertEqual(overview["factual"], "refuted")
        self.assertIn("approuvé — RÉFUTÉ par la grille indépendante", text)
        self.assertIn("ce n'est pas une réussite factuelle", text)
        self.assertEqual(next_actions(overview, "fr")[0][:34],
                         "ne t'appuie pas sur ce résultat : ")

    def test_an_unattributed_author_never_hides_the_refutation(self):
        overview, text = self.approved_readonly(mark="FAIL", author_identity="mismatch")
        self.assertEqual(overview["factual"], "refuted")
        self.assertIn("modèle servi DIFFÉRENT", text)

    def test_a_confirmed_or_ungraded_run_is_not_called_refuted(self):
        for mark in ("PASS", "NEUTRAL", None):
            with self.subTest(mark=mark):
                overview, text = self.approved_readonly(mark=mark)
                self.assertNotIn("factual", overview)
                self.assertNotIn("RÉFUTÉ", text)
                self.assertEqual(overview.get("independent_grade", {}).get("grade"), mark)


if __name__ == "__main__":
    unittest.main()
