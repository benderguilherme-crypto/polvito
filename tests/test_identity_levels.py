"""Identités Codex / Grok (19 oct.) : déclarées par le client, admises, jamais « confirmées ».

Écart initial (run réel p2-v03) : le bilan affichait « servi gpt-5.6-sol » et « servi Grok
4.6 High » sans qualificatif, alors que seul le client les nommait ; la mention n'existait
que pour une identité absente ou différente. Les quatre niveaux restent distincts :
confirmed (fournisseur), declared (client, admis et compté), unconfirmed (rien rapporté,
neutralisé par D3), mismatch (autre modèle). Aucun appel de modèle.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import importlib.util
import tempfile
import unittest
from pathlib import Path

import runner
from model_probe import ProbeResult, render_probe_results
from outcomes import unverified_identity
from qualification import compile_qualifications
from test_unconfirmed_identity import HistoryTests

ROOT = Path(__file__).resolve().parent.parent


def cli():
    spec = importlib.util.spec_from_file_location("potato_cli_identity", ROOT / "potato.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def role(status, served):
    return {"task": "candidate-1", "role": "arena_candidate", "profile": "p",
            "requested_model": "m", "observed_models": served, "state": "completed",
            "served_identity": status}


class SummaryTests(unittest.TestCase):
    def lines(self, status, served):
        outcome = {"execution": "finished", "candidates": {"planned": 0},
                   "verification": "passed", "roles": [role(status, served)],
                   "result": "approved"}
        return [line for line in cli()._outcome_lines(outcome) if "candidate-1" in line][0]

    def test_each_level_is_named_and_never_confused(self):
        self.assertIn("identité déclarée par le client, non confirmée par le fournisseur",
                      self.lines("declared", ["gpt-5.6-sol"]))
        self.assertIn("identité confirmée par le fournisseur",
                      self.lines("confirmed", ["claude-opus-5-5"]))
        self.assertIn("identité non confirmée", self.lines("unconfirmed", []))
        self.assertIn("MODÈLE SERVI DIFFÉRENT", self.lines("mismatch", ["other"]))
        self.assertNotIn("| identité confirmée par le fournisseur",
                         self.lines("declared", ["x"]))


class ProbeTests(unittest.TestCase):
    def line(self, adapter, observed, detail="réponse reçue"):
        return render_probe_results([ProbeResult("p", adapter, "m", observed, True, detail)])[1]

    def test_the_check_names_who_reported_the_model(self):
        self.assertIn("servi gpt-5.6-sol (déclaré par le client)",
                      self.line("codex", ("gpt-5.6-sol",)))
        self.assertIn("servi Grok 4.6 High (déclaré par le client)",
                      self.line("cursor", ("Grok 4.6 High",)))
        self.assertIn("servi claude-opus-5-5 (confirmé par le fournisseur)",
                      self.line("claude", ("claude-opus-5-5",)))
        self.assertIn("servi — |", self.line("codex", ()))
        # Chemin de qualification : son propre libellé, jamais un niveau inventé.
        qual = self.line("codex", (), "réponse reçue — modèle demandé : m ; identité "
                                      "fournisseur non confirmée")
        self.assertNotIn("(déclaré", qual)
        self.assertEqual(runner.SERVED_IDENTITY_SOURCES["codex"].split(":")[0], "client_echo")


class MeasureTests(HistoryTests):
    def test_declared_results_count_and_the_level_is_kept_in_provenance(self):
        self.assertIsNone(unverified_identity({"served_identity": "declared"}))
        declared = self.snapshot("auto-luna", observed=["gpt-5.6-luna"],
                                 extra={"served_identity": "declared"})
        unconfirmed = self.snapshot("auto-luna", observed=[],
                                    extra={"served_identity": "unconfirmed"})
        self.governor.record_outcomes([self.legacy_failure(declared, "d-1"),
                                       self.legacy_failure(unconfirmed, "u-1")])
        with tempfile.TemporaryDirectory() as scratch:
            payload = compile_qualifications(Path(self.root) / "runtime",
                                             output=Path(scratch) / "q.json", min_samples=1)
        entry = next(item for item in payload["qualifications"]
                     if item["key"] == "architect_candidate")
        self.assertEqual(entry["sample_count"], 1)  # le déclaré compte, l'absent non
        self.assertEqual(entry["provenance"]["by_served_identity"], {"declared": 1})
        self.assertEqual(payload["excluded"]["outcome_identity_unconfirmed"], 1)


if __name__ == "__main__":
    unittest.main()
