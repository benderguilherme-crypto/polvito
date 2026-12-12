"""Citations de sources non UTF-8 : une citation exacte se vérifie, une citation fausse
reste refusée, un encodage inconnu est signalé, une panne du contrôle n'est jamais un
verdict et interdit l'approbation. Aucun modèle appelé."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import subprocess
import tempfile
import unittest
from pathlib import Path

import explanation_checks as checks
from program import CORE_CHECKS_NOT_RUN_EVENT


def repo(files):
    root = Path(tempfile.mkdtemp())
    for path, raw in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_bytes(raw)
    for args in (["init", "-q"], ["add", "."],
                 ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base"]):
        subprocess.run(["git", "-C", str(root), *args], check=True)
    base = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()
    return str(root), base


CSV = "id;client;ville\n1;Zoë Lefèvre;Besançon\n2;José Núñez;Málaga\n"


class LegacyEncodedSources(unittest.TestCase):
    def setUp(self):
        self.root, self.base = repo({
            "data/clients.csv": CSV.encode("cp1252"),
            "data/notes.txt": "Café crème\n".encode("utf-8"),
            # 0x81 n'existe pas en cp1252 et n'est pas de l'UTF-8 valide.
            "data/blob.bin": b"ok\n\x81\x8d\xff\n",
        })

    def mismatches(self, literal, location):
        read, undecodable = checks.revision_reader(self.root, self.base)
        found = checks.literal_mismatches(
            {"evidence": [{"literal": literal, "location": location}]}, read)
        return checks.undecodable_uncertainty(found, sorted(undecodable))

    def test_exact_cp1252_and_utf8_citations_are_verified(self):
        self.assertEqual(self.mismatches("2;José Núñez;Málaga", "data/clients.csv:3-3"), [])
        self.assertEqual(self.mismatches("Café crème", "data/notes.txt:1-1"), [])

    def test_wrong_citation_of_a_cp1252_file_stays_blocking(self):
        found = self.mismatches("2;Jose Nunez;Malaga", "data/clients.csv:3-3")
        self.assertEqual([item["severity"] for item in found], ["blocking"])

    def test_unknown_encoding_is_an_uncertainty_never_a_false_error(self):
        found = self.mismatches("ok", "data/blob.bin:1-1")
        self.assertTrue(found)
        self.assertNotIn("blocking", [item["severity"] for item in found])
        self.assertIn("CORE-SOURCE-ENCODING", [item["id"] for item in found])

    def test_an_undecodable_file_never_softens_another_file_finding(self):
        finding = {"id": "CORE-LITERAL-0", "severity": "blocking", "statement": "faux",
                   "reference": "src/webapp.py:3-3"}
        kept = checks.undecodable_uncertainty([finding], ["app.py"])
        self.assertEqual(kept[0]["severity"], "blocking")
        softened = checks.undecodable_uncertainty(
            [{**finding, "reference": "app.py:3-3"}], ["app.py"])
        self.assertEqual(softened[0]["severity"], "observation")

    def test_missing_file_stays_a_blocking_false_citation(self):
        found = self.mismatches("x", "data/absent.csv:1-1")
        self.assertEqual([item["severity"] for item in found], ["blocking"])


class CheckFailureIsNotAVerdict(unittest.TestCase):
    def test_failure_finding_is_an_observation_that_names_the_failure(self):
        finding = checks.checks_not_run(UnicodeDecodeError("utf-8", b"\xe9", 0, 1, "bad"))
        self.assertEqual(finding["severity"], "observation")
        self.assertIn("UnicodeDecodeError", finding["statement"])
        self.assertIn("ne peut pas être approuvé", finding["impact"])


class CheckFailureOnTheRealProgram(unittest.TestCase):
    """Parcours `how` réel (agents scriptés) : une panne du contrôle laisse le
    vérificateur travailler, mais le run n'est jamais approuvé."""

    from tests.test_explain_lot_a import LotATests as _Lot

    execute = _Lot.execute
    requests = _Lot.requests
    _compiled = _Lot._compiled
    _run = _Lot._run

    def outputs(self):
        from tests.test_explain_lot_a import HOW_BASE, HOW_THEORETICAL

        return {"how_synthesizer": {**HOW_BASE, **HOW_THEORETICAL}}

    def test_control_run_without_failure_is_approved(self):
        _, outcome, events, _, _ = self.execute("how", self.outputs())
        self.assertEqual(outcome["result"], "approved")
        self.assertNotIn(CORE_CHECKS_NOT_RUN_EVENT, events)

    def test_check_failure_keeps_the_verifier_but_blocks_approval(self):
        from unittest import mock

        def broken(*_args, **_kwargs):
            raise UnicodeDecodeError("utf-8", b"\xe9", 0, 1, "invalid continuation byte")

        with mock.patch.object(checks, "revision_reader", broken):
            _, outcome, events, reviews, backend = self.execute("how", self.outputs())
        self.assertIn(CORE_CHECKS_NOT_RUN_EVENT, events)
        self.assertTrue(self.requests(backend, "final_verifier"))  # vérification poursuivie
        self.assertTrue(reviews)
        self.assertNotEqual(outcome["result"], "approved")
        self.assertIn("core_checks_not_run", outcome["reasons"])


if __name__ == "__main__":
    unittest.main()
