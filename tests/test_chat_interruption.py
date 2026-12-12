"""Interruption après deux réponses : arrêt explicable, preuves et budget préservés."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from chat_engine import render_result
from chat_reports import saved_reports, recovery_limits
from scripts.reproduce_chat_interruption import reproduce


class InterruptionTests(unittest.TestCase):
    def test_timeout_after_two_answers_preserves_reports_and_budget(self):
        with tempfile.TemporaryDirectory() as root:
            state, events = reproduce(root)
            self.assertEqual(state["steps"][-1]["exit_code"], 143)
            self.assertEqual(state["steps"][-1]["timeout_seconds"], 1.2)
            self.assertIn("Polvito a interrompu cet appel", state["last_result"])
            self.assertEqual(sum(e["kind"] == "call_finished" for e in events), 3)

    def test_same_exit_code_without_deadline_is_not_called_timeout(self):
        with tempfile.TemporaryDirectory() as root:
            state, _ = reproduce(root, external=True)
            self.assertIn("L’origine de cet arrêt n’est pas établie", state["last_result"])
            self.assertNotIn("Polvito a interrompu cet appel", state["last_result"])

    def test_null_failed_synthesis_never_crashes_renderer(self):
        text = render_result(None, finished=False, demo=False, sources=1)
        self.assertIn("Vérification incomplète", text)

    def test_changed_saved_report_is_not_reused_as_verified_evidence(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "report.json"
            raw = json.dumps({"status": "completed", "result": {"findings": []}}).encode()
            path.write_bytes(raw)
            artifact = SimpleNamespace(id="report", location=str(path), metadata={
                "multi_agent_role": "reviewer", "sha256": hashlib.sha256(raw).hexdigest()})
            store = Mock()
            store.list_artifacts.return_value = [artifact]
            self.assertEqual(len(saved_reports(store, "run")), 1)
            path.write_text('{"status":"completed","result":{"findings":["altered"]}}')
            with self.assertRaises(ValueError):
                saved_reports(store, "run")

    def test_failed_synthesis_needs_room_for_replacement_and_independent_review(self):
        self.assertFalse(recovery_limits(used=3, maximum=4, synthesis_failed=True)["can_retry_and_verify"])
        self.assertTrue(recovery_limits(used=3, maximum=5, synthesis_failed=True)["can_retry_and_verify"])


if __name__ == "__main__":
    unittest.main()
