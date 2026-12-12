"""Une livraison approuvée ne couvre que le contenu vérifié, jamais une retouche postérieure.

Réel (29 oct., essai ORCA, run e7b7507a) : livraison APPROVED appliquée à 11:07:17,
puis l'agent hôte a relu et « amélioré » tasks.py et test_tasks.py deux minutes plus
tard ; il a annoncé 12 tests réussis alors que Potato en avait vérifié 10, et le
statut comme le compte rendu final disaient encore APPROVED — APPLIED. Les vues
relisent désormais le disque contre l'empreinte de l'artefact vérifié : toute
retouche y est dite, la prochaine étape devient de la faire vérifier ou de
rétablir la version vérifiée.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import io
import os
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest import mock

import potato
import session_delivery
from final_report import collect_evidence, deterministic_report, with_current_facts
from final_report_render import render_final_report
from program import ProgramCoordinator
from run_overview import build
from run_overview_view import lines, next_actions
from session_context import delivery_text, gather

try:
    from tests.session_commit_fixtures import CommitFixture
except ImportError:
    from session_commit_fixtures import CommitFixture

EDITED = "app/existing.py"


class DeliveryIntegrityTests(CommitFixture):
    def setUp(self):
        super().setUp()
        self.delivered_session("non")
        self.run_id = self.runs[-1]
        self.run = self.store.get_run(self.run_id)

    def drift(self):
        return session_delivery.modified_since_delivery(self.store, self.run)

    def report(self):
        outcome = ProgramCoordinator(self.store, runtime_root=self.root).outcome(self.run_id)
        evidence = collect_evidence(self.store, self.run_id, outcome)
        # Un rapport conservé au moment de la livraison, relu plus tard.
        return with_current_facts(deterministic_report(evidence, "fr"), evidence)

    def status_text(self):
        status = SimpleNamespace(
            run=self.run, outcome=ProgramCoordinator(self.store, runtime_root=self.root)
            .outcome(self.run_id))
        return "\n".join(potato._outcome_lines(
            status.outcome, modified_since=potato._modified_since(status, self.root)))

    def test_an_intact_delivery_stays_approved_everywhere(self):
        self.assertEqual(self.drift(), [])
        text = render_final_report(self.report())
        self.assertIn("APPROVED — APPLIED", text)
        self.assertNotIn("MODIFIÉ", text)
        self.assertNotIn("MODIFIED SINCE", self.status_text())
        self.assertNotIn("MODIFIÉ", "\n".join(lines(build(self.root, self.run_id))))

    def test_a_retouch_after_delivery_reopens_the_certification_in_every_view(self):
        (self.repo / EDITED).write_text("improved by the host\n")
        self.assertEqual(self.drift(), [f"{EDITED} (contenu modifié depuis la livraison)"])

        report = self.report()
        text = render_final_report(report)
        self.assertIn("APPROVED — APPLIED — MODIFIÉ DEPUIS LA VÉRIFICATION", text)
        self.assertIn(f"≠ {EDITED}", text)
        self.assertIn("cet état n'est pas approuvé", report.next_step)
        self.assertIn(f"potato apply {self.run_id}", report.next_step)

        self.assertIn("delivery: MODIFIED SINCE VERIFICATION", self.status_text())

        overview = build(self.root, self.run_id)
        shown = "\n".join(lines(overview))
        self.assertIn("MODIFIÉ DEPUIS (état actuel non vérifié)", shown)
        self.assertIn("APPROUVÉ ne couvre que la version vérifiée", shown)
        self.assertIn("retouches non vérifiées", next_actions(overview, "fr")[0])

        facts = gather(self.root, self.run_id)
        self.assertIn("MODIFIÉE après la vérification", delivery_text(facts, "fr"))

    def test_a_mode_change_or_a_resurrected_file_is_a_retouch_too(self):
        (self.repo / "bin" / "run.sh").chmod(0o644)
        (self.repo / "app" / "obsolete.py").write_text("back\n")
        self.assertEqual(self.drift(), [
            "app/obsolete.py (supprimé par la livraison, présent à nouveau)",
            "bin/run.sh (mode modifié depuis la livraison)"])

    def test_restoring_the_verified_bytes_restores_the_certification(self):
        target = self.repo / EDITED
        verified = target.read_bytes()
        target.write_text("edited\n")
        self.assertTrue(self.drift())
        target.write_bytes(verified)
        self.assertEqual(self.drift(), [])

    def test_unreadable_proof_is_never_reported_intact(self):
        failure = session_delivery.DeliveryUnverifiable("artefact vérifié illisible")
        with mock.patch.object(session_delivery, "_expected", side_effect=failure):
            self.assertEqual(self.drift(),
                             ["livraison invérifiable (artefact vérifié illisible)"])
        os.rename(self.repo, f"{self.repo}-moved")
        self.addCleanup(os.rename, f"{self.repo}-moved", self.repo)
        self.assertIn("dépôt livré introuvable", self.drift()[0])

    def test_json_status_carries_the_retouch_for_hosts(self):
        (self.repo / EDITED).write_text("improved by the host\n")
        status = SimpleNamespace(
            run=self.run, outcome=ProgramCoordinator(self.store, runtime_root=self.root)
            .outcome(self.run_id), frontier=SimpleNamespace(**{name: () for name in (
                "completed", "running", "runnable", "blocked", "failed_incomplete", "stale",
                "ready_to_integrate")}), last_events=[])
        printed = io.StringIO()
        with redirect_stdout(printed):
            potato._print_program_status(status, as_json=True, runtime_root=self.root)
        self.assertIn(f'"delivery_modified_since": ["{EDITED} (contenu modifié', printed.getvalue())


if __name__ == "__main__":
    unittest.main()
