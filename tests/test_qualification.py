import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit
import copy
import hashlib
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from dataclasses import asdict
from pathlib import Path
from unittest import mock

import potato
from benchmark import SystemOutput
from qualification import (
    INFRA_ERRORS, QualificationError, compile_qualifications,
    load_qualifications, render_qualifications,
)
from ranking import rank_profiles
from registry import compile_legacy_profile, load_registry
from routing import IntelligenceRouter


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def _digest(records):
    hashes = sorted(hashlib.sha256(_canonical(row)).hexdigest() for row in records)
    return hashlib.sha256("\n".join(hashes).encode("ascii")).hexdigest()


def _result(result_id, *, status="completed", success=True, error=None,
            duration=1.0, supersedes=None):
    row = {
        "result_id": result_id, "case_id": "bug-tenant-cache", "category": "bug",
        "status": status, "verified_success": success,
        "error_category": error, "duration_seconds": duration,
    }
    if supersedes is not None:
        row["supersedes_result_id"] = supersedes
    return row


def _observation(status="completed", error=None, duration=1.0):
    return {
        "profile_id": "profile-a", "provider_id": "provider-a",
        "access_binding_id": "binding-a", "technical_status": status,
        "error_code": error, "exit_code": 0 if status == "completed" else 7,
        "duration_seconds": duration,
    }


def _write_results(root, rows, *, sort_keys=True):
    benchmark = root / "benchmark"
    benchmark.mkdir(exist_ok=True)
    (benchmark / "results.jsonl").write_text(
        "".join(json.dumps(row, sort_keys=sort_keys) + "\n" for row in rows),
        encoding="utf-8",
    )


def _write_audit(root, result_id, launched=("profile-a",), *, provider="provider-a"):
    evidence = root / "benchmark" / "executions" / result_id / "evidence"
    evidence.mkdir(parents=True)
    audit = {
        "agents_launched": list(launched),
        "invocations": [
            {"profile_id": profile_id, "provider": provider, "launched": True}
            for profile_id in launched
        ],
    }
    (evidence / "raw_output.json").write_text(
        json.dumps({"status": "completed", "audit": audit}), encoding="utf-8"
    )


def _write_observations(root, observations):
    with closing(sqlite3.connect(root / "governor.db")) as connection, connection:
        connection.execute(
            "CREATE TABLE provider_observations ("
            "id INTEGER PRIMARY KEY, provider_id TEXT, access_binding_id TEXT, "
            "observation_json TEXT, observed_at TEXT)"
        )
        for index, item in enumerate(observations):
            connection.execute(
                "INSERT INTO provider_observations "
                "(provider_id,access_binding_id,observation_json,observed_at) "
                "VALUES (?,?,?,?)",
                (item["provider_id"], item["access_binding_id"],
                 json.dumps({key: value for key, value in item.items()
                             if key not in {"provider_id", "access_binding_id"}}),
                 f"2026-01-01T00:00:{index:02d}Z"),
            )


def _show_payload():
    return {
        "schema": "potato.qualifications.v1",
        "min_samples": 3,
        "sources": {
            "benchmark_results": {"record_count": 3, "digest": "benchmark-digest"},
            "provider_observations": {"record_count": 2, "digest": "technical-digest"},
        },
        "excluded": {
            "missing_audit": 1, "non_authoritative": 0,
            "superseded": 0, "unattributed_multi_profile": 0,
        },
        "qualifications": [
            {
                "profile_id": "profile-a", "provider_id": "provider-a",
                "dimension": "benchmark_category", "key": "bug",
                "sample_count": 3, "success_count": 2,
                "task_failure_count": 1, "infra_failure_count": 0,
                "success_rate": 0.666667, "mean_duration_seconds": None,
                "status": "measured",
                "provenance": {
                    "result_ids": ["result-a", "result-b", "result-c"],
                    "case_ids": ["case-a", "case-b", "case-c"],
                },
            },
            {
                "profile_id": "profile-b", "provider_id": "provider-b",
                "access_binding_id": "binding-b", "dimension": "technical",
                "key": "launch", "sample_count": 2, "success_count": 2,
                "failure_counts": {}, "success_rate": 1.0,
                "mean_duration_seconds": 1.25, "status": "insufficient_data",
                "provenance": {"record_count": 2, "digest": "launch-digest"},
            },
        ],
    }


def _write_qualification_payload(path, payload, *, canonical=True):
    encoded = _canonical(payload) + b"\n"
    path.write_bytes(encoded if canonical else json.dumps(payload, indent=2).encode("utf-8"))


class QualificationTests(unittest.TestCase):
    def test_infrastructure_categories_match_benchmark_reporting(self):
        from benchmark import INFRA_ERRORS as benchmark_infra_errors

        self.assertEqual(INFRA_ERRORS, benchmark_infra_errors)

    def test_empty_sources_have_stable_digest_and_no_database_creation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "qualifications.json"
            first = compile_qualifications(root, output=output)
            encoded = output.read_bytes()
            self.assertEqual(first["schema"], "potato.qualifications.v1")
            self.assertEqual(first["min_samples"], 3)
            self.assertEqual(first["qualifications"], [])
            self.assertEqual(first["excluded"], {
                "superseded": 0, "non_authoritative": 0,
                "unattributed_multi_profile": 0, "missing_audit": 0,
            })
            for source in first["sources"].values():
                self.assertEqual(source, {"record_count": 0, "digest": _digest([])})
            self.assertEqual(encoded, _canonical(first) + b"\n")
            self.assertEqual(compile_qualifications(root, output=output), first)
            self.assertEqual(output.read_bytes(), encoded)
            self.assertFalse((root / "governor.db").exists())

    def test_exact_determinism_order_independence_counts_and_provenance(self):
        results = [
            _result("result-c", success=False, error="verification_failure", duration=5.0),
            _result("result-a", success=True, duration=1.0),
            _result("result-b", status="failed", success=False,
                    error="timeout", duration=None),
        ]
        observations = [
            _observation("failed", "process_exit_7", 2.0),
            _observation("completed", None, 1.0),
            _observation("failed", "rate_limit", 3.0),
        ]
        outputs = []
        for index in range(2):
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                ordered_results = results if index == 0 else list(reversed(results))
                ordered_observations = observations if index == 0 else list(reversed(observations))
                _write_results(root, ordered_results, sort_keys=index == 0)
                for row in results:
                    _write_audit(root, row["result_id"])
                _write_observations(root, ordered_observations)
                output = root / "qualifications.json"
                payload = compile_qualifications(root, output=output)
                outputs.append(output.read_bytes())
                self.assertEqual(compile_qualifications(root, output=output), payload)
                self.assertEqual(output.read_bytes(), outputs[-1])
                self.assertEqual(payload["sources"]["benchmark_results"], {
                    "record_count": 3, "digest": _digest(results),
                })
                self.assertEqual(payload["sources"]["provider_observations"], {
                    "record_count": 3, "digest": _digest(observations),
                })
                # La dimension role s'ajoute aux deux précédentes : on choisit
                # par dimension plutôt que par position dans la liste.
                by_dimension = {row["dimension"]: row for row in payload["qualifications"]}
                self.assertEqual(sorted(by_dimension),
                                 ["benchmark_category", "role", "technical"])
                benchmark = by_dimension["benchmark_category"]
                technical = by_dimension["technical"]
                self.assertEqual((benchmark["dimension"], benchmark["key"]),
                                 ("benchmark_category", "bug"))
                self.assertEqual((benchmark["sample_count"], benchmark["success_count"],
                                  benchmark["infra_failure_count"],
                                  benchmark["task_failure_count"]), (3, 1, 1, 1))
                self.assertEqual(benchmark["success_rate"], round(1 / 3, 6))
                self.assertEqual(benchmark["mean_duration_seconds"], 3.0)
                self.assertEqual(benchmark["status"], "measured")
                self.assertEqual(benchmark["provenance"], {
                    "result_ids": ["result-a", "result-b", "result-c"],
                    "case_ids": ["bug-tenant-cache"] * 3,
                })
                self.assertEqual((technical["dimension"], technical["key"]),
                                 ("technical", "launch"))
                self.assertEqual((technical["sample_count"], technical["success_count"]),
                                 (3, 1))
                self.assertEqual(technical["failure_counts"], {
                    "internal_error": 1, "rate_limited": 1,
                })
                self.assertEqual(technical["mean_duration_seconds"], 2.0)
                self.assertEqual(technical["provenance"], {
                    "record_count": 3, "digest": _digest(observations),
                })
                self.assertNotIn(b"validated", outputs[-1])
                self.assertEqual(compile_qualifications(root, min_samples=4,
                                                        output=output)["qualifications"][0]["status"],
                                 "insufficient_data")
        self.assertEqual(outputs[0], outputs[1])

    def test_authority_attribution_and_negative_measurements(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            rows = [
                _result("old", status="EXTERNAL_REQUIRED", success=False),
                _result("replacement", supersedes="old"),
                _result("nonaudit", status="NON_AUDITABLE", success=False),
                _result("pending", status="EXTERNAL_REQUIRED", success=False),
                _result("timeout", status="failed", success=False,
                        error="timeout", duration=4),
                _result("failed", status="failed", success=False,
                        error="verification_failure", duration=6),
                _result("multi", success=True),
                _result("none", success=False),
                _result("missing", success=True),
            ]
            _write_results(root, rows)
            for result_id in ("replacement", "timeout", "failed"):
                _write_audit(root, result_id)
            _write_audit(root, "multi", ("profile-a", "profile-b"))
            _write_audit(root, "none", ())
            payload = compile_qualifications(root, output=root / "out.json")
            self.assertEqual(payload["excluded"], {
                "superseded": 1, "non_authoritative": 2,
                "unattributed_multi_profile": 2, "missing_audit": 1,
            })
            benchmark = payload["qualifications"][0]
            self.assertEqual((benchmark["sample_count"], benchmark["success_count"],
                              benchmark["infra_failure_count"], benchmark["task_failure_count"]),
                             (3, 1, 1, 1))
            self.assertEqual(benchmark["provenance"]["result_ids"],
                             ["failed", "replacement", "timeout"])

    def test_harness_audit_without_attributable_profiles(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            rows = [_result("missing-key", success=False),
                    _result("empty-list", success=False)]
            _write_results(root, rows)
            for result_id, audit in (("missing-key", {}),
                                     ("empty-list", {"agents_launched": []})):
                evidence = root / "benchmark" / "executions" / result_id / "evidence"
                evidence.mkdir(parents=True)
                raw = asdict(SystemOutput(
                    "failed", error_code="provider_unavailable", audit=audit
                ))
                (evidence / "raw_output.json").write_text(
                    json.dumps(raw), encoding="utf-8"
                )
            payload = compile_qualifications(root, output=root / "out.json")
            self.assertEqual(payload["qualifications"], [])
            self.assertEqual(payload["excluded"]["unattributed_multi_profile"], 2)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_results(root, [_result("invalid-type", success=False)])
            evidence = root / "benchmark" / "executions" / "invalid-type" / "evidence"
            evidence.mkdir(parents=True)
            raw = asdict(SystemOutput(
                "failed", error_code="provider_unavailable",
                audit={"agents_launched": "profile-a"},
            ))
            (evidence / "raw_output.json").write_text(
                json.dumps(raw), encoding="utf-8"
            )
            with self.assertRaisesRegex(QualificationError, "invalid agents_launched"):
                compile_qualifications(root, output=root / "out.json")

    def test_standalone_audit_provider_and_duplicate_observations(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_results(root, [_result("standalone")])
            evidence = root / "benchmark" / "executions" / "standalone" / "evidence"
            evidence.mkdir(parents=True)
            (evidence / "raw_output.json").write_text(json.dumps({
                "audit": {"agents_launched": ["profile-a"],
                          "profile_id": "profile-a", "provider": "provider-a"}
            }), encoding="utf-8")
            repeated = _observation()
            _write_observations(root, [repeated, repeated])
            payload = compile_qualifications(root, output=root / "out.json")
            by_dimension = {row["dimension"]: row for row in payload["qualifications"]}
            benchmark = by_dimension["benchmark_category"]
            technical = by_dimension["technical"]
            self.assertEqual(benchmark["provider_id"], "provider-a")
            self.assertEqual(technical["sample_count"], 2)
            self.assertEqual(technical["provenance"]["digest"],
                             _digest([repeated, repeated]))

    def test_malformed_sources_and_threshold_preserve_old_output(self):
        cases = (
            ("invalid benchmark JSON", lambda root: _write_results(root, [_result("one")])
             or (root / "benchmark" / "results.jsonl").write_text("{broken\n")),
            ("duplicate result_id", lambda root: _write_results(
                root, [_result("same"), _result("same")]
            )),
            ("missing benchmark field", lambda root: _write_results(
                root, [{"result_id": "one"}]
            )),
            ("unknown benchmark category", lambda root: _write_results(
                root, [{**_result("one"), "category": "invented"}]
            )),
            ("invalid observation_json", lambda root: _broken_observation(root, "{broken")),
            ("missing observation field", lambda root: _broken_observation(root, "{}")),
        )
        for name, setup in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                output = root / "out.json"
                output.write_bytes(b"old output\n")
                setup(root)
                with self.assertRaises(QualificationError):
                    compile_qualifications(root, output=output)
                self.assertEqual(output.read_bytes(), b"old output\n")
                self.assertEqual(sorted(root.glob(".out.json.*")), [])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "out.json"
            output.write_bytes(b"old output\n")
            with self.assertRaisesRegex(QualificationError, "min_samples"):
                compile_qualifications(root, min_samples=0, output=output)
            self.assertEqual(output.read_bytes(), b"old output\n")

    def test_atomic_replace_failure_preserves_old_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "out.json"
            output.write_bytes(b"old output\n")
            with mock.patch("qualification.os.replace", side_effect=OSError("replace failed")):
                with self.assertRaisesRegex(OSError, "replace failed"):
                    compile_qualifications(root, output=output)
            self.assertEqual(output.read_bytes(), b"old output\n")
            self.assertEqual(sorted(root.glob(".out.json.*")), [])

    def test_compilation_has_no_effect_on_ranking_routing_or_governor_db(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_observations(root, [_observation()])
            database = root / "governor.db"
            before_db = (hashlib.sha256(database.read_bytes()).hexdigest(),
                         database.stat().st_mtime_ns)
            profiles = potato.CONFIG["profiles"]
            before_rank = [row["id"] for row in rank_profiles(list(profiles.values()), "general")]
            router = IntelligenceRouter(profiles)
            before_route = router.plan("Analyse la sécurité de ce projet", workspace=root)
            compile_qualifications(root, output=root / "out.json")
            after_db = (hashlib.sha256(database.read_bytes()).hexdigest(),
                        database.stat().st_mtime_ns)
            after_rank = [row["id"] for row in rank_profiles(list(profiles.values()), "general")]
            after_route = router.plan("Analyse la sécurité de ce projet", workspace=root)
            self.assertEqual(after_db, before_db)
            self.assertEqual(after_rank, before_rank)
            self.assertEqual(after_route, before_route)

    def test_cli_compile_json_does_not_launch_provider(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "out.json"
            captured = io.StringIO()
            with mock.patch.object(sys, "argv", ["potato", "qualification", "compile",
                                                 "--runtime-root", str(root),
                                                 "--output", str(output), "--json"]), \
                 mock.patch("subprocess.Popen", side_effect=AssertionError("provider launched")), \
                 redirect_stdout(captured):
                potato.main()
            self.assertEqual(json.loads(captured.getvalue()), json.loads(output.read_text()))
            self.assertEqual(json.loads(output.read_text())["qualifications"], [])

    def test_load_and_show_json_roundtrip_compiled_artifact(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            rows = [_result(f"result-{index}") for index in range(3)]
            _write_results(root, rows)
            for row in rows:
                _write_audit(root, row["result_id"])
            artifact = root / "qualifications.json"
            compiled = compile_qualifications(root, output=artifact)
            self.assertEqual(load_qualifications(artifact), compiled)
            captured = io.StringIO()
            with mock.patch.object(
                sys, "argv",
                ["potato", "qualification", "show", "--input", str(artifact), "--json"],
            ), redirect_stdout(captured):
                potato.main()
            self.assertEqual(captured.getvalue().encode("utf-8"), artifact.read_bytes())

    def test_render_qualifications_covers_both_dimensions(self):
        payload = _show_payload()
        output = render_qualifications(payload, file_digest="file-digest")
        self.assertIn(
            "MEASURED QUALIFICATIONS schema=potato.qualifications.v1 "
            "min_samples=3 file=sha256:file-digest", output,
        )
        self.assertIn(
            "- benchmark_category/bug: measured samples=3 success=2 "
            "task_failures=1 infra_failures=0 rate=0.666667 "
            "mean=unknown cases=case-a,case-b,case-c", output,
        )
        self.assertIn(
            "- technical/launch provider=provider-b binding=binding-b: "
            "insufficient_data samples=2 success=2 failures=none rate=1.0 "
            "mean=1.25s digest=launch-digest", output,
        )
        self.assertNotIn("validated", output)

    def test_show_profile_filter_and_missing_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            artifact = Path(directory) / "qualifications.json"
            _write_qualification_payload(artifact, _show_payload())
            for profile_id, expected in (("profile-a", ["profile-a"]), ("absent", [])):
                captured = io.StringIO()
                with mock.patch.object(
                    sys, "argv",
                    ["potato", "qualification", "show", "--input", str(artifact),
                     "--profile", profile_id, "--json"],
                ), redirect_stdout(captured):
                    potato.main()
                shown = json.loads(captured.getvalue())
                self.assertEqual(
                    [item["profile_id"] for item in shown["qualifications"]], expected
                )
                self.assertEqual(shown["sources"], _show_payload()["sources"])
                self.assertEqual(shown["excluded"], _show_payload()["excluded"])

    def test_load_rejects_missing_malformed_and_noncanonical_artifacts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            missing = root / "missing.json"
            with self.assertRaisesRegex(
                QualificationError, "qualifications file missing.*potato qualification compile"
            ):
                load_qualifications(missing)

            cases = []
            invalid_json = root / "invalid-json.json"
            invalid_json.write_text("{broken", encoding="utf-8")
            cases.append(("invalid JSON", invalid_json))

            mutations = {
                "schema absent": lambda value: value.pop("schema"),
                "schema unknown": lambda value: value.update(schema="potato.qualifications.v2"),
                "top-level missing": lambda value: value.pop("sources"),
                "entry invalid": lambda value: value["qualifications"][0].pop("profile_id"),
                "dimension unknown": lambda value: value["qualifications"][0].update(
                    dimension="unknown"
                ),
                "status unknown": lambda value: value["qualifications"][0].update(
                    status="unknown"
                ),
                "status inconsistent": lambda value: value["qualifications"][1].update(
                    status="measured"
                ),
            }
            for name, mutate in mutations.items():
                payload = copy.deepcopy(_show_payload())
                mutate(payload)
                path = root / f"{name.replace(' ', '-')}.json"
                _write_qualification_payload(path, payload)
                cases.append((name, path))
            noncanonical = root / "noncanonical.json"
            _write_qualification_payload(noncanonical, _show_payload(), canonical=False)
            cases.append(("noncanonical", noncanonical))

            for name, path in cases:
                with self.subTest(name=name), self.assertRaises(QualificationError):
                    load_qualifications(path)

    def test_show_cli_is_strictly_read_only(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            artifact = root / "qualifications.json"
            database = root / "governor.db"
            _write_qualification_payload(artifact, _show_payload())
            database.write_bytes(b"database sentinel")
            before_entries = sorted(path.name for path in root.iterdir())
            before = {
                path.name: (hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns)
                for path in (artifact, database)
            }
            captured = io.StringIO()
            with mock.patch.object(
                sys, "argv", ["potato", "qualification", "show", "--input", str(artifact)]
            ), mock.patch(
                "subprocess.Popen", side_effect=AssertionError("provider launched")
            ), redirect_stdout(captured):
                potato.main()
            after = {
                path.name: (hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns)
                for path in (artifact, database)
            }
            self.assertEqual(after, before)
            self.assertEqual(sorted(path.name for path in root.iterdir()), before_entries)
            self.assertIn("MEASURED QUALIFICATIONS", captured.getvalue())

    def test_artifact_does_not_change_registry_ranking_or_routing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "router.json").write_bytes((Path(potato.ROOT) / "router.json").read_bytes())
            (root / "registry.json").write_bytes((Path(potato.ROOT) / "registry.json").read_bytes())
            before = load_registry(root)
            before_profiles = [
                compile_legacy_profile(before, profile_id)
                for profile_id in sorted(before.profiles)
            ]
            before_rank = rank_profiles(before_profiles, "general")
            before_plan = IntelligenceRouter(
                {item["id"]: item for item in before_profiles}, registry=before
            ).plan("Analyse la sécurité du projet", workspace=root)

            _write_qualification_payload(root / "qualifications.json", _show_payload())
            after = load_registry(root)
            after_profiles = [
                compile_legacy_profile(after, profile_id)
                for profile_id in sorted(after.profiles)
            ]
            after_rank = rank_profiles(after_profiles, "general")
            after_plan = IntelligenceRouter(
                {item["id"]: item for item in after_profiles}, registry=after
            ).plan("Analyse la sécurité du projet", workspace=root)

            self.assertEqual(after.profiles, before.profiles)
            self.assertEqual(
                {name: profile.qualification_source for name, profile in after.profiles.items()},
                {name: profile.qualification_source for name, profile in before.profiles.items()},
            )
            self.assertEqual(
                {name: profile.role_qualifications for name, profile in after.profiles.items()},
                {name: profile.role_qualifications for name, profile in before.profiles.items()},
            )
            self.assertEqual(after_rank, before_rank)
            self.assertEqual(after_plan, before_plan)


def _broken_observation(root, encoded):
    with closing(sqlite3.connect(root / "governor.db")) as connection, connection:
        connection.execute("CREATE TABLE provider_observations "
                           "(provider_id TEXT,access_binding_id TEXT,observation_json TEXT)")
        connection.execute("INSERT INTO provider_observations VALUES (?,?,?)",
                           ("provider-a", "binding-a", encoded))
