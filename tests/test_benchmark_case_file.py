"""`potato benchmark run --case-file` : un cas neuf hors du catalogue, même schéma."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import tempfile
import unittest
from pathlib import Path

from unittest import mock

import potato
from benchmark import BenchmarkError, CASE_DEFINITIONS, get_case, load_case_file


class CaseFileTests(unittest.TestCase):
    def _write(self, directory, **changes):
        raw = {"id": "eval-new-case", "category": "bug",
               "request": "Corrige la somme.", "acceptance_criteria": ["somme juste"],
               "files": {"calc.py": "def add(a, b):\n    return a - b\n"},
               "private_test": "from calc import add\nassert add(2, 3) == 5\n", **changes}
        path = Path(directory) / "case.json"
        path.write_text(json.dumps(raw), encoding="utf-8")
        return path

    def test_a_case_file_builds_like_a_catalog_case(self):
        with tempfile.TemporaryDirectory() as directory:
            case = load_case_file(self._write(directory))
            catalog = get_case(CASE_DEFINITIONS[0]["id"])
            self.assertEqual(case.id, "eval-new-case")
            self.assertEqual(len(case.base_commit), 40)
            self.assertEqual(case.verification_commands, catalog.verification_commands)
            self.assertEqual(case.forbidden_changes, catalog.forbidden_changes)
            self.assertIn("assert add(2, 3) == 5", case.private_test)
            # Déterministe : même fichier, même commit de base.
            self.assertEqual(load_case_file(self._write(directory)).base_commit, case.base_commit)

    def test_incomplete_or_shadowing_case_files_are_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            for changes in ({"files": None}, {"id": CASE_DEFINITIONS[0]["id"]}):
                path = self._write(directory, **changes)
                if changes.get("files", 1) is None:
                    raw = json.loads(path.read_text())
                    del raw["files"]
                    path.write_text(json.dumps(raw))
                with self.subTest(changes=changes), self.assertRaises(BenchmarkError):
                    load_case_file(path)


class RefusedBeforeAnyProbe(unittest.TestCase):
    """W2 ev-1 : trois sondes dépensées avant un refus certain dès les arguments."""

    def refused(self, argv):
        with mock.patch.object(potato, "_select_verify_and_plan",
                               side_effect=AssertionError("sonde lancée")) as probe, \
                self.assertRaises(SystemExit) as stop:
            potato.run_benchmark_command(argv)
        self.assertEqual(stop.exception.code, 2)
        probe.assert_not_called()

    def test_campaign_budget_for_the_potato_system_is_refused_without_a_call(self):
        self.refused(["run", "x", "--system", "potato", "--models", "a,b",
                      "--campaign", "c", "--budget", "3"])

    def test_an_invalid_case_file_is_refused_without_a_call(self):
        with tempfile.TemporaryDirectory() as directory:
            broken = Path(directory) / "case.json"
            broken.write_text("{}", encoding="utf-8")
            self.refused(["run", "x", "--case-file", str(broken), "--system", "potato",
                          "--models", "a,b"])
            CaseFileTests()._write(directory)
            self.refused(["run", "other-id", "--case-file", str(Path(directory) / "case.json"),
                          "--system", "potato", "--models", "a,b"])


if __name__ == "__main__":
    unittest.main()


class EvalPathWithACaseFile(unittest.TestCase):
    """Parcours eval réel (banc + adaptateur potato + rédacteur), sans fournisseur : un
    cas neuf chargé par fichier, jugé par son test privé, verdict rejoué à l'identique."""

    CASE = {"id": "eval-offline-half-up", "category": "bug",
            "request": "Corrige line_cents pour arrondir le demi-centime vers le haut.",
            "acceptance_criteria": ["2,5 -> 3"],
            "files": {"invoice.py": "def line_cents(value):\n    return round(value)\n"},
            "private_test": ("import unittest\nfrom invoice import line_cents\n\n"
                             "class T(unittest.TestCase):\n"
                             "    def test_half_up(self):\n"
                             "        self.assertEqual(line_cents(2.5), 3)\n"
                             "        self.assertEqual(line_cents(3.5), 4)\n")}

    def run_case(self, fixed_source):
        from types import SimpleNamespace

        from benchmark import (BenchmarkHarness, PotatoAdapter, _AuditedRunnerBackend,
                               materialize_fixture, verify_submission)
        from runner import RunnerResult

        class Writer:
            def describe(self, profile):
                return {"adapter": profile["adapter"]}

            def start(self, invocation, context):
                context.log_dir.mkdir(parents=True, exist_ok=True)
                (context.log_dir / "o").write_text("", encoding="utf-8")
                (Path(context.workspace) / "invoice.py").write_text(fixed_source)
                return SimpleNamespace(stdout=context.log_dir / "o", stderr=context.log_dir / "o")

            def poll(self, handle):
                return RunnerResult("completed", "corrigé", 0, None, str(handle.stdout), {})

            def stop(self, handle, force=False):
                return self.poll(handle)

        directory = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, directory, True)
        path = Path(directory) / "case.json"
        path.write_text(json.dumps(self.CASE), encoding="utf-8")
        case = load_case_file(path)
        audited = _AuditedRunnerBackend()
        audited.backend = Writer()
        harness = BenchmarkHarness(Path(directory) / "bench", adapters={
            "potato": PotatoAdapter(potato.CONFIG["profiles"])})
        with mock.patch("benchmark._AuditedRunnerBackend", return_value=audited):
            result = harness.run(case, "potato")[0]
        return case, result, Path(directory)

    def test_a_correct_fix_is_verified_and_the_verdict_is_reproduced(self):
        case, result, root = self.run_case(
            "import math\n\ndef line_cents(value):\n    return math.floor(value + 0.5)\n")
        self.assertTrue(result.verified_success, result.verification_results)
        self.assertIsNotNone(result.artifact_hash)

    def test_an_unfixed_submission_is_refused(self):
        _, result, _ = self.run_case("def line_cents(value):\n    return round(value)\n")
        self.assertFalse(result.verified_success)
