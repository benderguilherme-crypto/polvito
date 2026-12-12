"""Compte rendu final : faits du run seulement, narration contrôlée, repli sûr."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import potato
from final_report import (
    FinalReport,
    ReportUnavailable,
    _test_summary,
    build_final_report,
    collect_evidence,
    detect_language,
    narration_prompt,
    validate_narration,
)
from final_report_render import keep_report, render_final_report, stored_report
from program import ProgramCoordinator
try:  # module importé, pas sa classe : unittest ne relance pas ses tests ici
    import tests.test_verified_delivery as fixtures
except ImportError:
    import test_verified_delivery as fixtures

ENGINE = b'''"""Moteur de comparaison des documents."""

RULES = ("booking", "seal")


def evaluate(documents):
    """Compare chaque paire de documents, sans verdict global."""
    return [rule for rule in RULES if rule in documents]
'''
TESTS = b'''def test_booking_mismatch_is_reported():
    assert True


def test_missing_document_gives_missing():
    assert True
'''


def item(text, source, quote):
    return {"text": text, "evidence": [{"source": source, "quote": quote}]}


class FinalReportTests(unittest.TestCase):
    def setUp(self):
        self.helper = fixtures.VerifiedDeliveryTests("test_check_only_writes_nothing_and_records_nothing")
        self.helper.setUp()
        self.store = self.helper.store
        self.run_id = self.helper.make_run({"app/engine.py": ENGINE, "tests/test_engine.py": TESTS})
        # Texte de modèle du rédacteur : jamais une preuve du rapport.
        self.coordinator = ProgramCoordinator(self.store, runtime_root=self.helper.root)

    def tearDown(self):
        self.helper.tearDown()

    def evidence(self):
        return collect_evidence(self.store, self.run_id, self.coordinator.outcome(self.run_id))

    def good_narration(self):
        return {
            "requested": [item("Ajouter un moteur de comparaison.", "app/engine.py",
                                "Moteur de comparaison des documents")],
            "built": [item("Un moteur qui compare booking et seal.", "app/engine.py",
                           'RULES = ("booking", "seal")')],
            "how_it_works": [item("Le moteur ne donne aucun verdict global.", "app/engine.py",
                                  "sans verdict global")],
            "rules": [item("Le `seal` est comparé.", "app/engine.py", '"booking", "seal"')],
            "examples": [], "not_done": [],
            "next_step": "Relire le moteur.",
            "validation": {"verdict": "REJECTED"},  # ignoré : le modèle ne décide rien
        }

    # --- faits ----------------------------------------------------------------

    def test_evidence_is_the_verified_artifact_only(self):
        evidence = self.evidence()
        self.assertEqual(evidence["created"], ["app/engine.py", "tests/test_engine.py"])
        self.assertIn("def evaluate(documents):", evidence["added"]["app/engine.py"])
        self.assertEqual(evidence["artifact_sha256"], self.helper.frozen.sha256)
        prompt = narration_prompt(evidence, "fr")
        self.assertNotIn("final_output", prompt)
        self.assertNotIn("arena", prompt.lower())

    def test_unapproved_run_has_no_final_report(self):
        helper = fixtures.VerifiedDeliveryTests("test_check_only_writes_nothing_and_records_nothing")
        helper.setUp()
        try:
            run_id = helper.make_run(verdict="failed")
            coordinator = ProgramCoordinator(helper.store, runtime_root=helper.root)
            with self.assertRaises(ReportUnavailable):
                collect_evidence(helper.store, run_id, coordinator.outcome(run_id))
        finally:
            helper.tearDown()

    def test_pytest_summary_is_read_from_the_recorded_output(self):
        self.assertEqual(_test_summary("....\n===== 1552 passed in 106.46s (0:01:46) ====="),
                         "1552 passed")
        self.assertEqual(_test_summary("== 3 failed, 9 passed in 1.0s =="), "3 failed, 9 passed")

    # --- rapport déterministe -----------------------------------------------------

    def test_deterministic_report_uses_only_declared_code(self):
        report = build_final_report(self.evidence())
        self.assertEqual(report.source, "deterministic")
        self.assertIn("Moteur de comparaison des documents.", report.built[0])
        self.assertIn("2 tests", report.built[1])
        self.assertTrue(any("evaluate" in line for line in report.how_it_works))
        self.assertEqual(report.validation.verdict, "APPROVED")

    # --- narration contrôlée ---------------------------------------------------------

    def test_supported_narration_is_kept_and_cannot_touch_the_verdict(self):
        evidence = self.evidence()
        report = build_final_report(evidence, narrator=lambda _: json.dumps(self.good_narration()),
                                    profile_id="reader")
        self.assertEqual(report.source, "model:reader")
        self.assertEqual(report.built, ["Un moteur qui compare booking et seal."])
        self.assertEqual(report.validation.verdict, "APPROVED")
        self.assertEqual(report.notes, [])

    def test_invented_quote_file_identifier_or_number_is_removed(self):
        evidence = self.evidence()
        narration = self.good_narration()
        narration["how_it_works"] += [
            item("Il lit aussi les factures.", "app/engine.py", "def parse_invoice(doc)"),
        ]
        narration["rules"] += [item("Voir aussi app/missing.py.", "app/engine.py", "def evaluate")]
        narration["examples"] = [
            item("`Matcher` compare.", "app/engine.py", "def evaluate"),
            item("12 champs sont comparés.", "app/engine.py", "def evaluate"),
        ]
        narration["built"] += [item("Un moteur.", "app/engine.py", "def evaluate"),
                               item("Des tests.", "tests/test_engine.py", "def test_booking"),
                               item("Un module.", "app/engine.py", "documents):"),
                               item("Une liste de règles.", "app/engine.py", "RULES = ("),
                               item("Un test de MISSING.", "tests/test_engine.py",
                                    "def test_missing_document")]
        report = validate_narration(narration, evidence, "fr", "reader")
        joined = " ".join(report.how_it_works + report.rules + report.examples)
        for invented in ("factures", "missing.py", "Matcher", "12 champs"):
            self.assertNotIn(invented, joined)
        self.assertEqual(report.notes, ["4 unsupported item(s) removed"])

    def test_mostly_invented_narration_falls_back_to_deterministic(self):
        narration = {"built": [item("Une API REST.", "app/engine.py", "class RestApi:"),
                               item("Un moteur.", "app/engine.py", "def evaluate")],
                     "rules": [item("Une DB.", "REQUEST", "postgres database")]}
        report = build_final_report(self.evidence(), narrator=lambda _: json.dumps(narration))
        self.assertEqual(report.source, "deterministic")
        self.assertIn("model narration rejected", report.notes[0])

    def test_narrator_failure_falls_back_to_deterministic(self):
        def broken(_):
            raise TimeoutError("slow")
        report = build_final_report(self.evidence(), narrator=broken)
        self.assertEqual(report.source, "deterministic")
        self.assertIn("TimeoutError", report.notes[0])

    def test_garbage_output_falls_back(self):
        report = build_final_report(self.evidence(), narrator=lambda _: "not json at all")
        self.assertEqual(report.source, "deterministic")

    def test_request_cannot_prove_what_was_built(self):
        evidence = self.evidence()
        narration = self.good_narration()
        narration["built"].append(item("La fonctionnalité est livrée.", "REQUEST", "bounded program"))
        narration["built"].append(item("Tous les tests passent.", "TESTS", '"verdict": "passed"'))
        report = validate_narration(narration, evidence, "fr", "reader")
        self.assertEqual(report.built, ["Un moteur qui compare booking et seal."])

    def test_numbers_match_whole_tokens_in_the_items_own_quotes(self):
        evidence = self.evidence()
        narration = self.good_narration()
        narration["rules"] = [
            item("Le moteur compare 2 règles.", "app/engine.py", 'RULES = ("booking", "seal")'),
            item("Le `seal` est comparé.", "app/engine.py", '"booking", "seal"'),
            item("Le `booking` est comparé.", "app/engine.py", '"booking", "seal"'),
        ]
        report = validate_narration(narration, evidence, "fr", "reader")
        self.assertNotIn("Le moteur compare 2 règles.", report.rules)

    def test_unknown_paths_and_bare_identifiers_are_rejected(self):
        evidence = self.evidence()
        for text in ("Voir src/Reset.tsx.", "Voir helpers/engine.py.",
                     "Appelle reset_password() au besoin.", "Utilise parseInvoice."):
            narration = self.good_narration()
            narration["rules"].append(item(text, "app/engine.py", "def evaluate"))
            report = validate_narration(narration, evidence, "fr", "reader")
            self.assertNotIn(text, report.rules, text)
        narration = self.good_narration()
        narration["rules"].append(item("Voir app/engine.py et `evaluate`.", "app/engine.py",
                                       "def evaluate"))
        self.assertIn("Voir app/engine.py et `evaluate`.",
                      validate_narration(narration, evidence, "fr", "reader").rules)

    def test_next_step_must_be_backed_by_code(self):
        evidence = self.evidence()
        narration = self.good_narration()
        narration["next_step"] = item("Déployer en production.", "REQUEST", "bounded program")
        report = validate_narration(narration, evidence, "fr", "reader")
        self.assertIn("Résoudre la livraison", report.next_step)  # run non livré ici

    def test_control_characters_are_stripped(self):
        evidence = self.evidence()
        narration = self.good_narration()
        narration["built"] = [item("Un moteur\x1b\x07 rouge.", "app/engine.py", "def evaluate")]
        report = validate_narration(narration, evidence, "fr", "reader")
        self.assertEqual(report.built, ["Un moteur rouge."])

    def test_stored_report_never_shows_stale_delivery(self):
        self.coordinator.deliver(self.run_id)
        report = potato._final_report(self.store, self.helper.root, self.run_id,
                                      self.coordinator.outcome(self.run_id), use_model=False)
        self.assertEqual(report.validation.delivery, "applied")
        self.store.append_event(self.run_id, "delivery.human_required",
                                {"reason": "applied_files_changed_since"})
        again = potato._final_report(self.store, self.helper.root, self.run_id,
                                     self.coordinator.outcome(self.run_id), use_model=False)
        self.assertEqual(again.validation.delivery, "human_required")
        self.assertIn("Résoudre la livraison", again.next_step)

    def test_report_of_an_unapplied_run_is_not_kept(self):
        potato._final_report(self.store, self.helper.root, self.run_id,
                             self.coordinator.outcome(self.run_id), use_model=False)
        self.assertIsNone(stored_report(self.store, self.run_id))

    def test_report_command_falls_back_to_technical_on_broken_evidence(self):
        self.coordinator.deliver(self.run_id)
        self.helper.frozen.package_path.chmod(0o644)
        self.helper.frozen.package_path.unlink()
        with redirect_stdout(output := io.StringIO()):
            potato.run_runtime_command("report", [self.run_id, "--runtime-root",
                                                  str(self.helper.root)])
        self.assertIn("final report unavailable", output.getvalue())
        self.assertIn("RUN", output.getvalue().upper())

    def test_report_command_calls_a_model_only_with_narrate(self):
        self.coordinator.deliver(self.run_id)
        with mock.patch.object(potato, "_report_narrator",
                               side_effect=AssertionError("model called")), \
                redirect_stdout(output := io.StringIO()):
            potato.run_runtime_command("report", [self.run_id, "--runtime-root",
                                                  str(self.helper.root)])
        self.assertIn("rapport déterministe", output.getvalue())
        narrated = json.dumps(self.good_narration())
        with mock.patch.object(potato, "_report_profile", return_value={"id": "reader"}), \
                mock.patch.object(potato, "_report_narrator",
                                  return_value=lambda _prompt: narrated), \
                redirect_stdout(output := io.StringIO()):
            potato.run_runtime_command("report", [self.run_id, "--narrate", "--runtime-root",
                                                  str(self.helper.root)])
        self.assertIn("rédigé par reader", output.getvalue())

    # --- rendu, conservation, CLI -------------------------------------------------------

    def test_render_is_compact_and_in_the_request_language(self):
        report = build_final_report(self.evidence())
        text = render_final_report(report)
        self.assertEqual(report.language, "fr")  # « feature » : neutre, donc français
        self.assertIn("7. Validation", text)
        self.assertIn("verdict : APPROVED — NOT_APPLIED", text)
        self.assertIn("PAS dans le dépôt", text)
        self.assertLess(len(text.splitlines()), 60)
        self.assertNotIn("{", text)

    def test_language_detection(self):
        self.assertEqual(detect_language("Objectif : construire le moteur avec des règles"), "fr")
        self.assertEqual(detect_language("Build the engine and the rules for the team"), "en")

    def test_report_is_kept_and_reread_without_a_model(self):
        report = build_final_report(self.evidence())
        keep_report(self.store, report)
        self.assertEqual(stored_report(self.store, self.run_id), report)
        self.assertEqual(FinalReport.from_dict(report.as_dict()), report)

    def test_shown_after_applied_delivery_and_never_raises(self):
        self.coordinator.deliver(self.run_id)
        status = self.coordinator.status(self.run_id)
        with mock.patch.object(potato, "_report_profile", return_value=None), \
                redirect_stdout(output := io.StringIO()):
            potato._show_final_report(self.coordinator, status)
        self.assertIn("FINAL REPORT", output.getvalue())
        self.assertIn("APPROVED — APPLIED", output.getvalue())
        with mock.patch.object(potato, "_final_report", side_effect=RuntimeError("boom")), \
                redirect_stdout(output := io.StringIO()):
            potato._show_final_report(self.coordinator, status)
        self.assertIn("delivery above is unaffected", output.getvalue())

    def test_not_shown_before_delivery(self):
        status = self.coordinator.status(self.run_id)
        with redirect_stdout(output := io.StringIO()):
            potato._show_final_report(self.coordinator, status)
        self.assertEqual(output.getvalue(), "")

    def test_report_command_rereads_without_touching_the_workspace(self):
        self.coordinator.deliver(self.run_id)
        before = self.helper.snapshot()
        with mock.patch.object(potato, "_report_profile", return_value=None), \
                redirect_stdout(output := io.StringIO()):
            potato.run_runtime_command("report", [self.run_id, "--runtime-root",
                                                  str(self.helper.root)])
        self.assertIn("FINAL REPORT", output.getvalue())
        self.assertEqual(self.helper.snapshot(), before)
        with mock.patch.object(potato, "_report_narrator",
                               side_effect=AssertionError("model called")), \
                redirect_stdout(io.StringIO()):
            potato.run_runtime_command("report", [self.run_id, "--runtime-root",
                                                  str(self.helper.root)])
        with redirect_stdout(output := io.StringIO()):
            potato.run_runtime_command("report", [self.run_id, "--technical", "--runtime-root",
                                                  str(self.helper.root)])
        self.assertNotIn("FINAL REPORT", output.getvalue())

    def test_deterministic_command_does_not_overwrite_the_kept_report(self):
        with redirect_stdout(io.StringIO()):
            potato.run_runtime_command("report", [self.run_id, "--deterministic",
                                                  "--runtime-root", str(self.helper.root)])
        self.assertIsNone(stored_report(self.store, self.run_id))

    def test_unapproved_run_keeps_the_technical_report(self):
        helper = fixtures.VerifiedDeliveryTests("test_check_only_writes_nothing_and_records_nothing")
        helper.setUp()
        try:
            run_id = helper.make_run(verdict="failed")
            with redirect_stdout(output := io.StringIO()):
                potato.run_runtime_command("report", [run_id, "--runtime-root",
                                                      str(helper.root)])
            self.assertNotIn("FINAL REPORT", output.getvalue())
        finally:
            helper.tearDown()


if __name__ == "__main__":
    unittest.main()
