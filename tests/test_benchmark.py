import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit
import io
import json
import os
import sqlite3
import time
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from dataclasses import replace
from prompt_builder import announced_workspace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import potato
import runner
from benchmark import (
    CampaignBudget,
    BenchmarkHarness,
    PotatoAdapter,
    SystemOutput,
    load_pilot_cases,
    materialize_fixture,
    report_summary,
    render_summary,
    verify_submission,
    _AuditedRunnerBackend,
    _run_external_command,
    _check_output,
    _case_brief,
    AgentAloneAdapter,
)
from bounded_output import MAX_STREAM_BYTES
from redaction import redact_sensitive
from workspace import create_writer_clone, freeze_candidate, inspect_changes
from runner import ExecutionContext, RunnerInvocation, RunnerResult
from store import SQLiteStore


class FakeSystem:
    def __init__(self, output):
        self.output = output
        self.calls = []

    def run(self, case, fixture, runtime_root, system):
        self.calls.append((case.id, fixture.base_commit, system))
        return self.output(case, fixture, runtime_root, system)


class BenchmarkTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.cases = load_pilot_cases()

    def _admitted_run(self, adapter, case, fixture, runtime, system):
        """Appel direct de l'adaptateur réel, sous une réservation de campagne revendiquée."""
        budget = CampaignBudget(self.root / "direct-campaign", f"direct-{system}", 50)
        reservation = budget.reserve(system=system, profile_id=f"{system}-default",
                                     result_id=runtime.name, case_id=case.id)
        try:
            with budget.admitted(reservation):
                return adapter.run(case, fixture, runtime, system)
        finally:
            budget.settle(reservation, outcome_known=True)

    def _budget(self, name="test", invocations=20):
        return CampaignBudget(self.root / f"campaign-{name}", name, invocations)

    def tearDown(self):
        self.temporary.cleanup()

    def _fake_codex(self, body: str) -> Path:
        binary_dir = self.root / "fake-cli"
        binary_dir.mkdir(exist_ok=True)
        binary = binary_dir / "codex"
        binary.write_text(f"#!{sys.executable}\n" + body, encoding="utf-8")
        binary.chmod(0o755)
        return binary_dir

    def test_external_verification_truncation_is_never_a_pass(self):
        outcome = _run_external_command(
            ("python3", "-c", f"import sys; sys.stdout.write('x'*{MAX_STREAM_BYTES + 1} + ' 1 passed')"),
            self.root,
            5,
        )
        self.assertEqual(outcome["verdict"], "failed")
        self.assertEqual(outcome["reason"], "output_truncated")

    def test_secret_redaction_before_persisted_audit_and_scoring(self):
        case = next(case for case in self.cases if case.id == "review-auth-cache")
        secret = "fake-test-token-123456789"
        answer = json.dumps(case.rubric["passing_example"], ensure_ascii=False)
        adapter = FakeSystem(lambda *_: SystemOutput(
            "completed", final_output=answer + " " + secret + " " + secret,
            audit={"stdout": "before " + secret, "stderr": secret + " after", "nested": {"final_output": secret}},
        ))
        harness = BenchmarkHarness(self.root / "redacted", adapters={"codex": adapter})
        with mock.patch.dict(os.environ, {"POTATO_TEST_TOKEN": secret}):
            result = harness.run(case, "codex", budget=self._budget())[0]
        evidence = harness.root / "executions" / result.result_id / "evidence"
        raw_text = (evidence / "raw_output.json").read_text()
        evaluation_text = (evidence / "evaluation.json").read_text()
        results_text = harness.results_path.read_text()
        self.assertNotIn(secret, raw_text + evaluation_text + results_text)
        self.assertEqual(raw_text.count("[REDACTED]"), 5)
        self.assertEqual(json.loads(raw_text)["audit"]["stdout"], "before [REDACTED]")
        self.assertEqual(json.loads(evaluation_text)["evaluated_text"], json.loads(raw_text)["final_output"])
        self.assertEqual(redact_sensitive(None, {"APIKEY": secret}), None)
        self.assertEqual(redact_sensitive("normal abc", {"PASSWORD": "abc"}), "normal abc")
        self.assertEqual(redact_sensitive("ordinary", {"TOKEN": secret}), "ordinary")

    def test_audit_handles_are_distinct_and_cleaned_after_terminal_results(self):
        class FakeBackend:
            def __init__(self):
                self.number = 0

            def start(self, invocation, context):
                self.number += 1
                path = context.log_dir / f"{self.number}.log"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(f"handle-{self.number}")
                return SimpleNamespace(path=path)

            def poll(self, handle):
                return RunnerResult("completed", None, 0, None, str(handle.path), {})

            def stop(self, handle, force=False):
                status = "timeout" if force else "cancelled"
                return RunnerResult(status, None, -15, status, str(handle.path), {})

        audited = _AuditedRunnerBackend()
        audited.backend = FakeBackend()
        profile = potato.CONFIG["profiles"]["codex-default"]
        invocation = RunnerInvocation(profile, "local fake")
        context = ExecutionContext(self.root, frozenset({"read_workspace"}), self.root / "logs")
        first = audited.start(invocation, context)
        audited.poll(first)
        self.assertFalse(audited.handles)
        second = audited.start(invocation, context)
        audited.stop(second)
        self.assertFalse(audited.handles)
        third = audited.start(invocation, context)
        audited.stop(third, force=True)
        self.assertFalse(audited.handles)
        self.assertNotEqual(first.audit_id, second.audit_id)
        self.assertNotEqual(second.audit_id, third.audit_id)
        snapshot = audited.snapshot()
        self.assertEqual(snapshot["stdout"], ["handle-1", "handle-2", "handle-3"])
        self.assertEqual([record["technical_status"] for record in snapshot["invocations"]],
                         ["completed", "cancelled", "timeout"])

    @unittest.skipUnless(os.name == "posix", "process groups require POSIX")
    def test_agent_alone_timeout_kills_child_process_group_and_keeps_partial_logs(self):
        case = replace(next(case for case in self.cases if case.id == "review-auth-cache"), timeout=2)
        marker = self.root / "orphan-marker"
        ready = self.root / "child-ready"
        child = (
            "import signal,time,pathlib; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            f"pathlib.Path({str(ready)!r}).write_text('ready'); "
            f"time.sleep(3); pathlib.Path({str(marker)!r}).write_text('orphan')"
        )
        binary_dir = self._fake_codex(
            "import subprocess,sys,time\n"
            "if '--version' in sys.argv: print('fake-codex'); raise SystemExit(0)\n"
            "sys.stdin.read()\n"
            f"subprocess.Popen([sys.executable, '-c', {child!r}])\n"
            f"while not __import__('pathlib').Path({str(ready)!r}).exists(): time.sleep(.005)\n"
            "print('partial stdout', flush=True)\n"
            "print('partial stderr', file=sys.stderr, flush=True)\n"
            "time.sleep(10)\n"
        )
        with mock.patch.dict(os.environ, {"PATH": str(binary_dir) + os.pathsep + os.environ["PATH"]}):
            output = self._admitted_run(
                AgentAloneAdapter(potato.CONFIG["profiles"]),
                case, materialize_fixture(case, self.root / "timeout-fixture"), self.root / "timeout-runtime", "codex")
        self.assertEqual(output.error_code, "timeout")
        self.assertIn("partial stdout", output.audit["stdout"])
        self.assertEqual(output.audit["stderr"], "")  # journaux du chemin dédié jamais conservés
        self.assertTrue(ready.exists(), "child did not start before timeout")
        # Le groupe doit être mort après la fenêtre où le child aurait écrit.
        deadline = time.monotonic() + 3.5
        while time.monotonic() < deadline:
            self.assertFalse(marker.exists(), "child process survived the CLI timeout")
            time.sleep(0.02)
        self.assertFalse(marker.exists(), "child process survived the CLI timeout")

    def test_agent_alone_claude_pins_the_profile_model_without_fallback(self):
        case = next(case for case in self.cases if case.id == "review-auth-cache")
        answer = json.dumps(case.rubric["passing_example"], ensure_ascii=False)
        seen = self.root / "claude-call.json"
        binary_dir = self._fake_codex("")
        claude = binary_dir / "claude"
        claude.write_text(
            f"#!{sys.executable}\n"
            "import json,os,sys\n"
            "if '--version' in sys.argv: print('fake-claude'); raise SystemExit(0)\n"
            f"open({str(seen)!r}, 'w').write(json.dumps({{'argv': sys.argv[1:], "
            "'fallback': os.environ.get('CLAUDE_CODE_NO_MODEL_FALLBACK')}))\n"
            "model = sys.argv[sys.argv.index('--model') + 1]\n"
            f"print(json.dumps({{'result': {answer!r}, 'modelUsage': {{model: {{'outputTokens': 9}}}}}}))\n",
            encoding="utf-8")
        claude.chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": str(binary_dir) + os.pathsep + os.environ["PATH"]}):
            output = self._admitted_run(
                AgentAloneAdapter(potato.CONFIG["profiles"]),
                case, materialize_fixture(case, self.root / "claude-fixture"),
                self.root / "claude-runtime", "claude")
        call = json.loads(seen.read_text())
        model = potato.CONFIG["profiles"]["claude-default"]["model"]
        self.assertEqual(call["argv"][call["argv"].index("--model") + 1], model)
        self.assertEqual(call["fallback"], "1")
        self.assertEqual(output.audit["model"], model)
        self.assertEqual(output.status, "completed")
        self.assertEqual(call["argv"][call["argv"].index("--output-format") + 1], "json")
        self.assertEqual(output.final_output, answer)
        self.assertEqual(output.audit["identity"]["status"], "confirmed")
        self.assertEqual(output.audit["identity"]["models_reported"], [model])

    def test_agent_alone_readonly_real_local_cli_capture(self):
        case = next(case for case in self.cases if case.id == "review-auth-cache")
        answer = json.dumps(case.rubric["passing_example"], ensure_ascii=False)
        binary_dir = self._fake_codex(
            "import sys\n"
            "if '--version' in sys.argv:\n"
            "    print('fake-codex 1.2')\n"
            "    raise SystemExit(0)\n"
            "prompt = sys.stdin.read()\n"
            "assert 'Review sécurité du changement' in prompt\n"
            "import json, os\n"
            "assert '--json' in sys.argv and '-s' not in sys.argv, sys.argv\n"
            "assert os.environ['CODEX_HOME'].endswith('.codex-potato-qual')\n"
            f"print(json.dumps({{'type': 'item.completed', 'item': {{'type': 'agent_message', 'text': {answer!r}}}}}))\n"
            "print('fake stderr readonly', file=sys.stderr)\n"
        )
        harness = BenchmarkHarness(self.root / "alone-readonly")
        with mock.patch.dict(os.environ, {"PATH": str(binary_dir) + os.pathsep + os.environ["PATH"]}):
            result = harness.run(case, "codex", budget=self._budget())[0]
        raw = json.loads((harness.root / "executions" / result.result_id /
                          "evidence" / "raw_output.json").read_text())
        audit = raw["audit"]
        profile = potato.CONFIG["profiles"]["codex-default"]
        self.assertEqual(audit["prompt"], _case_brief(case) +
                         "\nReturn only one JSON object matching the requested fields.")
        self.assertEqual((audit["profile_id"], audit["provider"], audit["family"], audit["model"]),
                         (profile["id"], profile["adapter"], profile["family"], profile["model"]))
        self.assertIn("read_workspace", audit["capabilities"])
        self.assertEqual(audit["permissions"], ["read_workspace"])
        self.assertEqual(audit["agents_launched"], [profile["id"]])
        # Chemin dédié : réponse finale et erreurs hors journaux du client, rien de brut.
        self.assertEqual(audit["confinement"], "codex_qual_permissions")
        self.assertEqual(audit["stdout"], answer)
        self.assertEqual(audit["stderr"], "fake stderr readonly")
        self.assertEqual(raw["final_output"], answer)
        self.assertEqual(audit["identity"]["status"], "unconfirmed")
        self.assertEqual(audit["cli_version"], "fake-codex 1.2")
        self.assertIsNone(raw["run_id"])
        self.assertTrue(result.verified_success)
        ledger_path = harness.root / "executions" / result.result_id / "runtime" / "governor.db"
        with closing(sqlite3.connect(ledger_path)) as ledger:
            state, pool_id = ledger.execute(
                "SELECT state,pool_id FROM external_reservations"
            ).fetchone()
            self.assertEqual((state, pool_id), ("committed", "codex:account"))
            self.assertEqual(ledger.execute("SELECT COUNT(*) FROM budgets").fetchone()[0], 0)

    def test_agent_alone_writer_real_local_cli_freezes_off_source(self):
        case = next(case for case in self.cases if case.id == "bug-tenant-cache")
        binary_dir = self._fake_codex(
            "import pathlib, sys\n"
            "if '--version' in sys.argv:\n"
            "    print('fake-codex 1.2')\n"
            "    raise SystemExit(0)\n"
            "sys.stdin.read()\n"
            "target = pathlib.Path('cache.py')\n"
            "target.write_text(target.read_text() + '\\n# fake isolated edit\\n')\n"
            "print('fake writer answer')\n"
            "print('fake stderr writer', file=sys.stderr)\n"
        )
        harness = BenchmarkHarness(self.root / "alone-writer")
        with mock.patch.dict(os.environ, {"PATH": str(binary_dir) + os.pathsep + os.environ["PATH"]}):
            result = harness.run(case, "codex", budget=self._budget())[0]
        execution = harness.root / "executions" / result.result_id
        raw = json.loads((execution / "evidence" / "raw_output.json").read_text())
        audit = raw["audit"]
        self.assertEqual(raw["status"], "completed")
        self.assertTrue(Path(raw["artifact_path"]).is_file())
        self.assertIn("write_isolated_workspace", audit["permissions"])
        self.assertEqual((execution / "fixture" / "cache.py").read_text(), case.files["cache.py"])
        self.assertEqual(audit["stdout"], "fake writer answer\n")
        self.assertEqual(audit["stderr"], "fake stderr writer\n")
        self.assertEqual(raw["final_output"], "fake writer answer")
        self.assertEqual(audit["profile_id"], "codex-default")
        self.assertEqual(audit["model"], potato.CONFIG["profiles"]["codex-default"]["model"])
        self.assertEqual(audit["cli_version"], "fake-codex 1.2")
        self.assertIsNone(raw["run_id"])
        self.assertNotIn("attempt_ids", audit)  # Agent seul : pas d'Attempt Potato.

    def test_agent_alone_missing_cli_has_no_fabricated_execution(self):
        case = next(case for case in self.cases if case.id == "review-auth-cache")
        empty_bin = self.root / "git-only"
        empty_bin.mkdir()
        (empty_bin / "git").symlink_to(Path(shutil.which("git")).resolve())
        harness = BenchmarkHarness(self.root / "alone-unavailable")
        with mock.patch.dict(os.environ, {"PATH": str(empty_bin)}):
            result = harness.run(case, "codex", budget=self._budget())[0]
        raw = json.loads((harness.root / "executions" / result.result_id /
                          "evidence" / "raw_output.json").read_text())
        self.assertEqual(result.error_category, "provider_unavailable")
        self.assertEqual(raw["audit"]["agents_launched"], [])
        self.assertIsNone(raw["final_output"])
        self.assertIsNone(raw["audit"]["stdout"])
        self.assertIsNone(raw["audit"]["stderr"])

    def test_twelve_cases_have_requested_categories_and_distinct_fixtures(self):
        # Les douze pilotes v1 sont inchangés ; les cas d'architecture v2 s'y ajoutent.
        pilots = [case for case in self.cases if not case.id.startswith("architecture-v2-")]
        self.assertEqual(len(pilots), 12)
        self.assertEqual(
            {category: sum(case.category == category for case in pilots)
             for category in {case.category for case in pilots}},
            {"bug": 3, "feature": 3, "architecture": 2, "review": 2, "program": 2},
        )
        self.assertEqual(len(self.cases), 21)
        self.assertEqual(len({case.repository_fixture for case in self.cases}), 21)
        self.assertTrue(all(case.repetitions >= 1 for case in self.cases))

    def test_empty_or_entirely_skipped_external_suite_is_not_success(self):
        self.assertFalse(_check_output("Ran 0 tests\nOK", 0))
        self.assertFalse(_check_output("Ran 1 test\nOK (skipped=1)", 0))
        self.assertFalse(_check_output("1 skipped", 0))
        self.assertTrue(_check_output("Ran 10 tests\nOK", 0))

    def test_review_keywords_without_structured_evidence_do_not_pass(self):
        case = next(case for case in self.cases if case.id == "review-auth-cache")
        fixture = materialize_fixture(case, self.root / "fixture")
        verdict = verify_submission(
            case, fixture,
            SystemOutput(
                "completed",
                final_output=json.dumps({"findings": ["tenant cache service.py"]}),
            ),
            self.root / "verification",
        )
        self.assertFalse(verdict.verified_success)

    def test_qualitative_evidence_survives_restart_and_replays_without_provider(self):
        case = next(case for case in self.cases if case.id == "review-auth-cache")
        answer = json.dumps(case.rubric["passing_example"], ensure_ascii=False)
        adapter = FakeSystem(lambda *_: SystemOutput(
            "completed", final_output=answer,
            audit={
                "prompt": "exact prompt sent to fake",
                "stdout": "transport prelude\n" + answer,
                "stderr": "warning from provider\n",
                "profile_id": "fake-reviewer", "provider": "fake",
                "family": "fake", "model": "fake-v1",
                "topology_selected": "solo", "topology_executed": "solo",
                "agents_launched": ["fake-reviewer"],
                "capabilities": ["read_workspace"],
            },
        ))
        harness = BenchmarkHarness(self.root / "auditable", adapters={"claude": adapter})
        result = harness.run(case, "claude")[0]
        evidence = self.root / "auditable" / "executions" / result.result_id / "evidence"
        inputs = json.loads((evidence / "inputs.json").read_text())
        raw = json.loads((evidence / "raw_output.json").read_text())
        graded = json.loads((evidence / "evaluation.json").read_text())
        self.assertEqual(inputs["request"], case.request)
        self.assertEqual(raw["final_output"], answer)
        self.assertNotEqual(raw["audit"]["stdout"], answer)
        self.assertEqual(raw["audit"]["stderr"], "warning from provider\n")
        self.assertEqual(raw["audit"]["prompt"], "exact prompt sent to fake")
        self.assertEqual(graded["evaluated_text"], answer)
        self.assertTrue(result.verified_success)
        reopened = BenchmarkHarness(self.root / "auditable")
        with mock.patch.object(reopened, "_adapter", side_effect=AssertionError("no provider")):
            replayed = reopened.replay_qualitative(case, result.result_id)
        self.assertEqual(replayed.verified_success, result.verified_success)
        self.assertEqual(replayed.verification_results, result.verification_results)

    def test_invalid_output_and_crash_keep_raw_evidence(self):
        case = next(case for case in self.cases if case.id == "review-auth-cache")
        outputs = iter((
            SystemOutput("completed", final_output="not-json", audit={"stdout": "not-json", "stderr": ""}),
            SystemOutput("failed", error_code="provider_unavailable", audit={"stdout": "partial", "stderr": "crashed"}),
        ))
        harness = BenchmarkHarness(
            self.root / "incidents", adapters={"codex": FakeSystem(lambda *_: next(outputs))}
        )
        invalid = harness.run(case, "codex")[0]
        crash = harness.run(case, "codex")[0]
        first = json.loads((self.root / "incidents" / "executions" / invalid.result_id / "evidence" / "raw_output.json").read_text())
        second = json.loads((self.root / "incidents" / "executions" / crash.result_id / "evidence" / "raw_output.json").read_text())
        self.assertEqual(first["final_output"], "not-json")
        self.assertEqual(invalid.error_category, "invalid_output")
        self.assertIsNone(second["final_output"])
        self.assertEqual(second["audit"]["stdout"], "partial")
        self.assertEqual(second["audit"]["stderr"], "crashed")
        self.assertEqual(crash.error_category, "provider_unavailable")
        self.assertFalse(crash.verified_success)

    def test_missing_final_answer_is_non_auditable_and_replay_detects_tampering(self):
        case = next(case for case in self.cases if case.id == "review-auth-cache")
        adapter = FakeSystem(lambda *_: SystemOutput(
            "completed", final_output=None, audit={"stdout": "transport only", "stderr": ""}
        ))
        harness = BenchmarkHarness(self.root / "missing-answer", adapters={"grok": adapter})
        result = harness.run(case, "grok")[0]
        self.assertEqual(result.status, "NON_AUDITABLE")
        self.assertEqual(result.error_category, "internal_error")
        self.assertFalse(result.verified_success)
        raw_path = harness.root / "executions" / result.result_id / "evidence" / "raw_output.json"
        self.assertIsNone(json.loads(raw_path.read_text())["final_output"])

        answer = json.dumps(case.rubric["passing_example"])
        valid = BenchmarkHarness(self.root / "tamper", adapters={"grok": FakeSystem(
            lambda *_: SystemOutput("completed", final_output=answer)
        )}).run(case, "grok")[0]
        evidence = self.root / "tamper" / "executions" / valid.result_id / "evidence"
        raw = json.loads((evidence / "raw_output.json").read_text())
        raw["final_output"] = "{}"
        (evidence / "raw_output.json").write_text(json.dumps(raw))
        with self.assertRaisesRegex(Exception, "evaluated text"):
            BenchmarkHarness(self.root / "tamper").replay_qualitative(case, valid.result_id)

    def test_runner_capture_preserves_prompt_logs_and_actual_launch_status(self):
        stdout = self.root / "stdout.log"
        stderr = self.root / "stderr.log"
        stdout.write_text("transport line\nraw answer\n")
        stderr.write_text("warning\n")
        handle = object()
        result = RunnerResult("completed", "raw answer", 0, None, str(stdout),
                              {"stderr_log_path": str(stderr), "cli_version": "fake-cli 1"})
        audited = _AuditedRunnerBackend()
        audited.backend = SimpleNamespace(start=lambda *_: handle, poll=lambda _: result)
        profile = potato.CONFIG["profiles"]["codex-default"]
        invocation = RunnerInvocation(profile, "exact agent prompt")
        context = ExecutionContext(self.root, frozenset({"read_workspace"}), self.root)
        started = audited.start(invocation, context)
        audited.poll(started)
        record = audited.snapshot()["invocations"][0]
        self.assertEqual(record["prompt"], "exact agent prompt")
        self.assertEqual(record["stdout"], "transport line\nraw answer\n")
        self.assertEqual(record["stderr"], "warning\n")
        self.assertEqual(record["cli_version"], "fake-cli 1")
        self.assertEqual(audited.snapshot()["agents_launched"], [profile["id"]])

        failed = _AuditedRunnerBackend()
        failed.backend = SimpleNamespace(start=mock.Mock(side_effect=OSError("fake crash")))
        with self.assertRaises(OSError):
            failed.start(invocation, context)
        self.assertEqual(failed.snapshot()["agents_launched"], [])

    def test_audited_runner_is_wired_through_real_readonly_execution_and_persisted(self):
        case = next(case for case in self.cases if case.id == "review-auth-cache")
        answer = json.dumps(case.rubric["passing_example"], ensure_ascii=False)

        class FakeLowLevelRunner:
            def __init__(self):
                self.calls = []

            def start(self, invocation, context):
                runner.validate_admission_token(
                    context.admission_token,
                    invocation.profile["id"],
                    context.permissions,
                    context.governor_path,
                )
                context.log_dir.mkdir(parents=True)
                stdout = context.log_dir / "stdout.log"
                stderr = context.log_dir / "stderr.log"
                stdout.write_text("transport prelude\n" + answer, encoding="utf-8")
                stderr.write_text("fake warning\n", encoding="utf-8")
                self.calls.append((invocation, context))
                return SimpleNamespace(stdout=stdout, stderr=stderr)

            def poll(self, handle):
                return RunnerResult("completed", answer, 0, None, str(handle.stdout),
                                    {"stderr_log_path": str(handle.stderr), "cli_version": "fake-cli 2"})

        for system in ("potato", "potato-solo"):
            with self.subTest(system=system):
                low_level = FakeLowLevelRunner()
                audited = _AuditedRunnerBackend()
                audited.backend = low_level
                harness = BenchmarkHarness(self.root / f"wired-capture-{system}", adapters={
                    system: PotatoAdapter(potato.CONFIG["profiles"]),
                })
                with mock.patch("benchmark._AuditedRunnerBackend", return_value=audited):
                    result = harness.run(case, system)[0]
                self.assertEqual(len(low_level.calls), 1)
                self.assertTrue(result.verified_success)
                invocation, context = low_level.calls[0]
                self.assertIsInstance(context.admission_token, runner.AdmissionToken)
                self.assertEqual(context.admission_token.profile_id, invocation.profile["id"])
                raw = json.loads((harness.root / "executions" / result.result_id /
                                  "evidence" / "raw_output.json").read_text())
                governor_path = harness.root / "executions" / result.result_id / "runtime" / "governor.db"
                record = raw["audit"]["invocations"][0]
                self.assertEqual(raw["audit"]["agents_launched"], [invocation.profile["id"]])
                self.assertEqual(raw["audit"]["profiles_selected"], [invocation.profile["id"]])
                self.assertIn("attempt_ids", raw["audit"])
                with closing(sqlite3.connect(governor_path)) as governor:
                    self.assertEqual(
                        governor.execute("SELECT COUNT(*) FROM reservations").fetchone()[0], 1
                    )
                    self.assertEqual(
                        governor.execute("SELECT COUNT(*) FROM provider_observations").fetchone()[0], 1
                    )
                self.assertFalse((harness.root / "governor.db").exists())
                self.assertEqual(record["stdout"], "transport prelude\n" + answer)
                self.assertEqual(record["stderr"], "fake warning\n")
                self.assertEqual(record["cli_version"], "fake-cli 2")
                self.assertEqual(raw["final_output"], answer)
                self.assertIn(case.request, record["prompt"])
                self.assertEqual(record["permissions"], ["read_workspace"])

    def test_audited_raw_runner_still_refuses_missing_admission(self):
        audited = _AuditedRunnerBackend()
        profile = potato.CONFIG["profiles"]["codex-default"]
        invocation = RunnerInvocation(profile, "must be admitted")
        context = ExecutionContext(
            self.root, frozenset({"read_workspace"}), self.root / "raw-logs"
        )
        with mock.patch.object(runner.subprocess, "Popen") as popen:
            with self.assertRaisesRegex(PermissionError, "live AdmissionToken"):
                audited.start(invocation, context)
        popen.assert_not_called()
        self.assertEqual(audited.snapshot()["agents_launched"], [])

    def test_writer_path_aligns_workspace_and_persists_final_output(self):
        """Chemin WRITER réel, sans provider (bug-cursor-ties, 16/09/2026).

        Deux défauts y avaient été isolés : le prompt annonçait la fixture
        source en lecture seule au lieu du clone inscriptible, et la
        réponse finale du runner n'était persistée nulle part."""
        case = next(case for case in self.cases if case.id == "bug-cursor-ties")
        reponse_finale = "Correction appliquee: curseur composite (created_at, id)."
        corrige = (
            "def page(events, cursor=None, limit=2):\n"
            "    key = lambda row: (row['created_at'], row['id'])\n"
            "    ordered = sorted(events, key=key)\n"
            "    if cursor is not None:\n"
            "        ordered = [row for row in ordered if key(row) > cursor]\n"
            "    selected = ordered[:limit]\n"
            "    return selected, (key(selected[-1]) if selected else None)\n"
        )

        class FakeWriterRunner:
            def __init__(self):
                self.calls = []

            def describe(self, profile):
                return {"adapter": profile["adapter"]}

            def start(self, invocation, context):
                context.log_dir.mkdir(parents=True, exist_ok=True)
                stdout = context.log_dir / "stdout.log"
                stderr = context.log_dir / "stderr.log"
                stdout.write_text("STDOUT BRUT DU WRITER\n", encoding="utf-8")
                stderr.write_text("STDERR BRUT DU WRITER\n", encoding="utf-8")
                # Le writer écrit là où il a réellement le droit d'écrire.
                (Path(context.workspace) / "feed.py").write_text(corrige)
                self.calls.append((invocation, context))
                return SimpleNamespace(stdout=stdout, stderr=stderr)

            def poll(self, handle):
                return RunnerResult(
                    "completed", reponse_finale, 0, None, str(handle.stdout),
                    {"stderr_log_path": str(handle.stderr),
                     "cli_version": "fake-cli 3"})

            def stop(self, handle):
                return self.poll(handle)

        low_level = FakeWriterRunner()
        audited = _AuditedRunnerBackend()
        audited.backend = low_level
        harness = BenchmarkHarness(self.root / "wired-writer", adapters={
            "potato": PotatoAdapter(potato.CONFIG["profiles"]),
        })
        with mock.patch("benchmark._AuditedRunnerBackend", return_value=audited):
            result = harness.run(case, "potato")[0]

        self.assertEqual(len(low_level.calls), 1)     # une seule invocation
        invocation, context = low_level.calls[0]
        annonce = announced_workspace(invocation.prompt)

        execution = harness.root / "executions" / result.result_id
        raw = json.loads((execution / "evidence" / "raw_output.json").read_text())

        # 1. le prompt annonce le clone writer, jamais la fixture source
        self.assertIsNotNone(annonce)
        self.assertEqual(Path(annonce).resolve(),
                         Path(context.workspace).resolve())
        self.assertNotEqual(Path(annonce).resolve(),
                            (execution / "fixture").resolve())
        # 2. la fixture source n'a pas été rendue inscriptible ni modifiée
        self.assertIn("def page(events, cursor=None, limit=2):",
                      (execution / "fixture" / "feed.py").read_text())
        self.assertNotIn("created_at'], row['id']",
                         (execution / "fixture" / "feed.py").read_text())
        # 3. le freeze a bien inspecté ce clone : patch non vide, test privé vert
        self.assertTrue(result.verified_success, result.verification_results)
        # 4. stdout, stderr et final_output persistés SÉPARÉMENT sur disque
        record = raw["audit"]["invocations"][0]
        self.assertEqual(record["stdout"], "STDOUT BRUT DU WRITER\n")
        self.assertEqual(record["stderr"], "STDERR BRUT DU WRITER\n")
        self.assertEqual(raw["final_output"], reponse_finale)
        self.assertNotEqual(raw["final_output"], record["stdout"])
        self.assertEqual(record["profile_id"], invocation.profile["id"])
        self.assertEqual(record["model"], invocation.profile["model"])
        self.assertEqual(record["cli_version"], "fake-cli 3")
        self.assertIn("write_isolated_workspace", record["permissions"])
        self.assertEqual(record["workspace"], str(context.workspace))
        with SQLiteStore(execution / "runtime" / "intelligence.db") as store:
            candidate = next(item for item in store.list_artifacts(result.run_id)
                             if item.location == raw["artifact_path"])
        self.assertIn(candidate.attempt_id, raw["audit"]["attempt_ids"])

    def test_evidence_write_failure_never_launches_or_fabricates_a_qualitative_fail(self):
        case = next(case for case in self.cases if case.id == "review-auth-cache")
        adapter = FakeSystem(lambda *_: SystemOutput("completed", final_output="{}"))
        harness = BenchmarkHarness(self.root / "no-evidence", adapters={"claude": adapter})
        with mock.patch.object(harness, "_prepare_evidence", side_effect=OSError("disk full")):
            result = harness.run(case, "claude")[0]
        self.assertEqual(adapter.calls, [])
        self.assertEqual(result.status, "NON_AUDITABLE")
        self.assertEqual(result.error_category, "internal_error")
        self.assertFalse(result.verified_success)

        with mock.patch.object(harness, "_persist_observation", side_effect=OSError("disk full")):
            after_launch = harness.run(case, "claude")[0]
        self.assertEqual(len(adapter.calls), 1)
        self.assertEqual(after_launch.status, "NON_AUDITABLE")
        self.assertEqual(after_launch.error_category, "internal_error")
        self.assertFalse(after_launch.verified_success)

    def test_forced_solo_changes_topology_but_preserves_intention_and_write_need(self):
        from routing import IntelligenceExecutor, IntelligenceRouter

        bug = replace(next(case for case in self.cases if case.category == "bug"),
                      request="Répare la pagination lorsque plusieurs événements partagent le même timestamp")
        architecture = replace(next(case for case in self.cases if case.category == "architecture"),
                               request="compare deux approches contestées pour cette architecture")
        captured = []

        def fake_execute(_executor, plan, prompt, workspace):
            captured.append(plan)
            return SimpleNamespace(status="completed", artifact=None, winner=None,
                                   outputs={plan.team.candidates[0]: "{}"}, synthesis=None)

        harness = BenchmarkHarness(self.root / "solo-topology")
        with mock.patch.object(IntelligenceExecutor, "execute", fake_execute):
            bug_result = harness.run(bug, "potato-solo")[0]
            architecture_result = harness.run(architecture, "potato-solo")[0]
        self.assertEqual((captured[0].task_type, captured[0].needs_write, captured[0].topology),
                         ("bug_fix", True, "solo"))
        self.assertIsNotNone(captured[0].team.writer)
        self.assertEqual(IntelligenceRouter(potato.CONFIG["profiles"]).plan(
            architecture.request, workspace=".").topology, "arena")
        self.assertEqual((captured[1].task_type, captured[1].needs_write, captured[1].topology),
                         ("architecture", False, "solo"))
        self.assertEqual(len(captured[1].team.candidates), 1)
        raw = json.loads((harness.root / "executions" / architecture_result.result_id / "evidence" / "raw_output.json").read_text())
        self.assertEqual(raw["audit"]["topology_selected"], "arena")
        self.assertEqual(raw["audit"]["topology_executed"], "solo")
        self.assertNotEqual(bug_result.error_category, "permission_denied")

    def test_all_code_cases_fail_their_private_baseline(self):
        for case in self.cases:
            if not case.private_test:
                continue
            with self.subTest(case=case.id):
                compile(case.private_test, f"{case.id}/private_test.py", "exec")
                for name, source in case.files.items():
                    if name.endswith(".py"):
                        compile(source, f"{case.id}/{name}", "exec")
                fixture = materialize_fixture(case, self.root / case.id)
                checks = fixture.path / "_benchmark_checks"
                checks.mkdir()
                (checks / "test_contract.py").write_text(case.private_test)
                result = _run_external_command(
                    case.verification_commands[0], fixture.path, 10
                )
                self.assertEqual(result["verdict"], "failed")

    def test_same_case_materializes_the_same_exact_git_base(self):
        case = self.cases[0]
        first = materialize_fixture(case, self.root / "one")
        second = materialize_fixture(case, self.root / "two")
        self.assertEqual(first.base_commit, second.base_commit)
        self.assertEqual(first.base_commit, case.base_commit)
        self.assertNotEqual(first.path, second.path)

    def test_external_verification_does_not_trust_agent_claim_or_wrong_patch(self):
        case = next(case for case in self.cases if case.category == "bug")
        fixture = materialize_fixture(case, self.root / "fixture")
        claimed = SystemOutput(status="completed", final_output="done")
        no_patch = verify_submission(case, fixture, claimed, self.root / "verify-1")
        self.assertFalse(no_patch.verified_success)

        wrong_file = self.root / "wrong.diff"
        wrong_file.write_text("not a diff")
        wrong = verify_submission(
            case,
            fixture,
            SystemOutput(status="completed", patch_path=str(wrong_file)),
            self.root / "verify-2",
        )
        self.assertFalse(wrong.verified_success)

    def test_real_patch_is_checked_only_in_fresh_clone_and_fixture_is_untouched(self):
        case = next(case for case in self.cases if case.id == "bug-tenant-cache")
        fixture = materialize_fixture(case, self.root / "fixture")
        self.assertFalse((fixture.path / "_benchmark_checks").exists())
        writer = create_writer_clone(
            fixture.path, fixture.base_commit, self.root / "writer",
            run_id="pilot", attempt_id="one",
        )
        source = writer.path / "cache.py"
        corrected = source.read_text().replace("self.entries.get(key)", "self.entries.get((tenant, key))")
        corrected = corrected.replace("self.entries[key] =", "self.entries[(tenant, key)] =")
        corrected = corrected.replace("self.entries.pop(key, None)", "self.entries.pop((tenant, key), None)")
        source.write_text(corrected)
        frozen = freeze_candidate(writer, inspect_changes(writer), self.root / "artifacts")
        # Une exécution réelle peut salir la fixture avec un cache Python.
        (fixture.path / "__pycache__").mkdir()
        (fixture.path / "__pycache__" / "cache.pyc").write_bytes(b"ephemeral")
        verdict = verify_submission(
            case, fixture,
            SystemOutput("completed", artifact_path=str(frozen.package_path), artifact_hash=frozen.sha256),
            self.root / "verification",
        )
        self.assertTrue(verdict.verified_success)
        self.assertEqual(verdict.artifact_hash, frozen.sha256)
        self.assertEqual((fixture.path / "cache.py").read_text(), case.files["cache.py"])
        self.assertFalse((fixture.path / "_benchmark_checks").exists())

    def test_applicable_patch_that_misses_acceptance_is_not_success(self):
        case = next(case for case in self.cases if case.id == "bug-tenant-cache")
        fixture = materialize_fixture(case, self.root / "fixture")
        writer = create_writer_clone(
            fixture.path, fixture.base_commit, self.root / "writer",
            run_id="pilot", attempt_id="wrong",
        )
        source = writer.path / "cache.py"
        source.write_text(source.read_text().replace("ttl=60", "ttl=30"))
        frozen = freeze_candidate(writer, inspect_changes(writer), self.root / "artifacts")
        verdict = verify_submission(
            case, fixture,
            SystemOutput("completed", artifact_path=str(frozen.package_path), artifact_hash=frozen.sha256),
            self.root / "verification",
        )
        self.assertFalse(verdict.verified_success)
        self.assertEqual(verdict.error_category, "verification_failure")
        self.assertEqual(verdict.verification_results[0]["verdict"], "failed")

    def test_repetitions_are_separate_and_report_compares_routed_to_solo(self):
        case = next(case for case in self.cases if case.category == "architecture")
        answer = json.dumps(case.rubric["passing_example"])
        adapter = FakeSystem(
            lambda *_: SystemOutput(status="completed", final_output=answer)
        )
        harness = BenchmarkHarness(self.root / "harness", adapters={
            "potato": adapter, "potato-solo": adapter,
        })
        first = harness.run(case, "potato", repetitions=2)
        second = harness.run(case, "potato-solo", repetitions=2)
        self.assertEqual(len(first), 2)
        self.assertEqual(len(second), 2)
        self.assertEqual(len({result.result_id for result in first + second}), 4)
        self.assertEqual({call[1] for call in adapter.calls}, {case.base_commit})
        summary = report_summary(harness.results_path)
        self.assertEqual(summary["by_system"]["potato"]["executions"], 2)
        self.assertEqual(summary["by_system"]["potato-solo"]["executions"], 2)
        self.assertEqual(summary["potato_vs_solo"]["same_cases"], 1)
        self.assertEqual(summary["potato_vs_solo"]["paired_executions"], 2)
        self.assertEqual(summary, report_summary(harness.results_path))

    def test_provider_failure_remains_visible_and_never_becomes_success(self):
        case = self.cases[0]
        adapter = FakeSystem(lambda *_: SystemOutput(
            status="failed", error_code="rate_limited", retries=1,
        ))
        harness = BenchmarkHarness(self.root / "harness", adapters={"codex": adapter})
        result = harness.run(case, "codex")[0]
        self.assertFalse(result.verified_success)
        self.assertEqual(result.error_category, "rate_limited")
        self.assertEqual(report_summary(harness.results_path)["by_system"]["codex"]["infrastructure_errors"], 1)

    def test_summary_counts_non_auditable_without_changing_historical_success(self):
        case = next(case for case in self.cases if case.id == "review-auth-cache")
        answers = iter((
            SystemOutput("completed", final_output=json.dumps(case.rubric["passing_example"])),
            SystemOutput("completed", final_output=None),
        ))
        harness = BenchmarkHarness(self.root / "audit-summary", adapters={
            "codex": FakeSystem(lambda *_: next(answers)),
        })
        harness.run(case, "codex", repetitions=2)
        summary = report_summary(harness.results_path)
        data = summary["by_system"]["codex"]
        self.assertEqual((summary["auditable_executions"], summary["non_auditable"]), (1, 1))
        self.assertEqual((data["executions"], data["verified_success"]), (2, 1))
        self.assertEqual((data["auditable_executions"], data["non_auditable"]), (1, 1))
        self.assertIn("auditable=1", render_summary(summary))
        self.assertIn("non_auditable=1", render_summary(summary))

    def test_pstack_is_external_required_not_a_simulated_result(self):
        case = self.cases[0]
        harness = BenchmarkHarness(self.root / "harness")
        result = harness.run(case, "pstack-original")[0]
        self.assertEqual(result.status, "EXTERNAL_REQUIRED")
        self.assertFalse(result.verified_success)
        self.assertIsNone(result.duration_seconds)
        self.assertTrue(result.notes)
        manifest = self.root / "harness" / "external" / result.result_id / "manifest.json"
        self.assertEqual(json.loads(manifest.read_text())["base_commit"], case.base_commit)

    def test_external_pstack_import_uses_same_verifier_and_supersedes_placeholder(self):
        case = next(case for case in self.cases if case.category == "architecture")
        harness = BenchmarkHarness(self.root / "harness")
        pending = harness.run(case, "pstack-original")[0]
        exported_fixture = self.root / "harness" / "external" / pending.result_id / "fixture"
        (exported_fixture / "cursor-notes.txt").write_text("Cursor working copy is dirty")
        answer = self.root / "cursor-answer.json"
        answer.write_text(json.dumps(case.rubric["passing_example"]))
        completed = harness.import_external(pending.result_id, answer_path=answer)
        self.assertTrue(completed.verified_success)
        self.assertEqual(completed.human_intervention, 1)
        summary = report_summary(harness.results_path)
        self.assertEqual(summary["total"], 1)
        self.assertEqual(summary["by_system"]["pstack-original"]["verified_success"], 1)

    def test_pstack_patch_is_judged_from_pristine_base_not_cursor_worktree(self):
        case = next(case for case in self.cases if case.id == "bug-tenant-cache")
        harness = BenchmarkHarness(self.root / "harness")
        pending = harness.run(case, "pstack-original")[0]
        exported_fixture = self.root / "harness" / "external" / pending.result_id / "fixture"
        source = exported_fixture / "cache.py"
        corrected = source.read_text().replace("self.entries.get(key)", "self.entries.get((tenant, key))")
        corrected = corrected.replace("self.entries[key] =", "self.entries[(tenant, key)] =")
        corrected = corrected.replace("self.entries.pop(key, None)", "self.entries.pop((tenant, key), None)")
        source.write_text(corrected)
        patch = self.root / "cursor.patch"
        patch.write_bytes(subprocess.check_output(["git", "-C", str(exported_fixture), "diff", "--binary"]))
        result = harness.import_external(pending.result_id, artifact_path=patch)
        self.assertTrue(result.verified_success)

    def test_program_adapter_creates_database_parent_before_coordinator(self):
        from admission import AdmittedRunner

        case = next(case for case in self.cases if case.id == "program-order-flow")
        fixture = materialize_fixture(case, self.root / "program-fixture")
        runtime_root = self.root / "new-program-runtime"
        with mock.patch("program.ProgramCoordinator") as coordinator:
            coordinator.return_value.start.return_value = SimpleNamespace(
                run=SimpleNamespace(id="benchmark-test-run")
            )
            result = PotatoAdapter({}).run(case, fixture, runtime_root, "potato")
        self.assertTrue((runtime_root / "runtime.db").is_file())
        admitted = coordinator.call_args.kwargs["runner_backend"]
        self.assertIsInstance(admitted, AdmittedRunner)
        self.assertIsInstance(admitted.backend, _AuditedRunnerBackend)
        self.assertEqual(admitted.governor.database_path,
                         admitted.command_admission.governor.database_path)
        self.assertEqual(result.error_code, "verification_failure")

    def test_cli_run_and_report_do_not_launch_pstack(self):
        runtime_root = self.root / "cli"
        run_output = io.StringIO()
        with mock.patch("sys.argv", [
            "potato", "benchmark", "run", self.cases[0].id,
            "--system", "pstack-original", "--runtime-root", str(runtime_root),
        ]), redirect_stdout(run_output):
            potato.main()
        self.assertEqual(json.loads(run_output.getvalue())["status"], "EXTERNAL_REQUIRED")

        report_output = io.StringIO()
        with mock.patch("sys.argv", [
            "potato", "benchmark", "report", "--runtime-root", str(runtime_root),
            "--json",
        ]), redirect_stdout(report_output):
            potato.main()
        self.assertEqual(json.loads(report_output.getvalue())["total"], 1)


if __name__ == "__main__":
    unittest.main()
