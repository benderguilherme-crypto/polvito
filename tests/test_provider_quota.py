"""Quota fournisseur explicite : reconnu, tracé, jamais déduit du seul code de sortie.

Trace réelle (pilote A/B du 13 oct, T3, grok-default via le CLI Cursor) : le
processus sort en code 1 et écrit sur stderr « RetriableError: [resource_exhausted]
Error ». Potato l'enregistrait comme `process_exit_1` (catégorie `internal_error`).
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

import runner
from admission import AdmittedRunner, _LiveLaunch
from observability import ErrorCategory, categorize_error
from qualification import INFRA_ERRORS, _technical_rows_at

# Contenu exact de runtime/T3-current/logs/192250c2-…/stderr.log.
CURSOR_QUOTA_STDERR = "RetriableError: [resource_exhausted] Error\n"


def _normalize(stderr, *, exit_code=1, stdout="", auth_ref=None):
    return runner.normalize_output(adapter="cursor", auth_ref=auth_ref, exit_code=exit_code,
                                   stdout=stdout, stderr=stderr)


class CursorQuotaClassificationTests(unittest.TestCase):
    def test_real_cursor_quota_trace_is_rate_limited_with_its_evidence(self):
        result = _normalize(CURSOR_QUOTA_STDERR)
        self.assertEqual(result.technical_status, "failed")
        self.assertEqual(result.error_code, "rate_limited")
        self.assertEqual(result.metadata["error_evidence"], {
            "source": "stderr", "marker": "[resource_exhausted]",
            "excerpt": "RetriableError: [resource_exhausted] Error"})
        self.assertEqual(categorize_error(result.error_code), ErrorCategory.RATE_LIMITED.value)
        self.assertIn(categorize_error(result.error_code), INFRA_ERRORS)

    def test_exit_code_one_alone_is_never_a_quota(self):
        result = _normalize("Error: something went wrong\n")
        self.assertEqual(result.error_code, "process_exit_1")
        self.assertNotIn("error_evidence", result.metadata)
        self.assertEqual(categorize_error(result.error_code), ErrorCategory.INTERNAL_ERROR.value)

    def test_only_the_exact_provider_code_counts(self):
        # Le mot seul (consigne recopiée, texte libre) ne prouve pas un quota.
        result = _normalize("the prompt mentions resource_exhausted handling\n")
        self.assertEqual(result.error_code, "process_exit_1")

    def test_authentication_still_wins_over_quota(self):
        result = _normalize("Not logged in\n" + CURSOR_QUOTA_STDERR)
        self.assertEqual(result.error_code, "authentication")
        self.assertNotIn("error_evidence", result.metadata)

    def test_a_completed_answer_is_untouched(self):
        result = _normalize(CURSOR_QUOTA_STDERR, exit_code=0,
                            stdout=json.dumps({"type": "result", "result": "ok"}))
        self.assertEqual(result.technical_status, "completed")
        self.assertIsNone(result.error_code)
        self.assertNotIn("error_evidence", result.metadata)

    def test_qualification_path_never_quotes_raw_lines(self):
        result = runner.normalize_output(adapter="codex", auth_ref=runner.QUAL_AUTH_REF,
                                         exit_code=1, stdout="", stderr=CURSOR_QUOTA_STDERR)
        self.assertEqual(result.error_code, "rate_limited")
        self.assertEqual(result.metadata["error_evidence"],
                         {"source": "stderr", "marker": "[resource_exhausted]"})

    def test_existing_markers_keep_their_category_and_now_their_provenance(self):
        result = _normalize("HTTP 429: too many requests\n")
        self.assertEqual(result.error_code, "rate_limited")
        self.assertEqual(result.metadata["error_evidence"]["source"], "stderr")

    def test_text_classifier_recognises_the_probe_message(self):
        # Message tel qu'affiché par la vérification de connexion de T3-calibrated.
        text = "process_exit_1 : RetriableError: [resource_exhausted] Error"
        self.assertEqual(categorize_error(text), ErrorCategory.RATE_LIMITED.value)
        self.assertEqual(categorize_error("process_exit_1"), ErrorCategory.INTERNAL_ERROR.value)


class QuotaObservationTests(unittest.TestCase):
    def _settle(self, result):
        with tempfile.TemporaryDirectory() as directory:
            admitted = AdmittedRunner(Path(directory))
        governor = mock.Mock()
        admitted.governor = governor
        handle = object()
        admitted._live[id(handle)] = _LiveLaunch(
            "reservation", "grok-default", "cursor", "grok-default:access", 0.0,
            "architect_candidate", model_requested="cursor-grok-4.6-high")
        admitted._settle_if_finished(handle, result)
        return governor.observe_provider.call_args.args[2]

    def test_observation_keeps_category_and_provenance(self):
        observation = self._settle(_normalize(CURSOR_QUOTA_STDERR))
        self.assertEqual(observation["error_code"], "rate_limited")
        self.assertEqual(observation["error_evidence"]["marker"], "[resource_exhausted]")

    def test_unexplained_failure_has_no_invented_provenance(self):
        observation = self._settle(_normalize("boom\n"))
        self.assertEqual(observation["error_code"], "process_exit_1")
        self.assertNotIn("error_evidence", observation)

    def test_compiled_records_and_digests_ignore_the_provenance_field(self):
        observation = self._settle(_normalize(CURSOR_QUOTA_STDERR))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "governor.db"
            with closing(sqlite3.connect(path)) as db:
                db.execute("CREATE TABLE provider_observations (id INTEGER PRIMARY KEY, "
                           "provider_id TEXT, access_binding_id TEXT, observation_json TEXT, "
                           "observed_at TEXT)")
                db.execute("INSERT INTO provider_observations (provider_id,access_binding_id,"
                           "observation_json,observed_at) VALUES (?,?,?,?)",
                           ("cursor", None, json.dumps(observation), "2026-10-13T22:47:46Z"))
                db.commit()
            [(record, _)] = _technical_rows_at(path)
        self.assertNotIn("error_evidence", record)
        self.assertEqual(record["error_code"], "rate_limited")


if __name__ == "__main__":
    unittest.main()
