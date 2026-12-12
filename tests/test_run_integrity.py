"""Intégrité d'un run : entrées figées, causes d'échec lisibles, verdict séparé.

Le run 011b0cfd a montré trois défauts : un candidat Codex en 401 réduit à
« failed » sans cause, un juge et une synthèse qui lisaient un workspace
modifié après le départ des candidats, et un état d'exécution qu'on pouvait
prendre pour une approbation. Ces tests fixent le comportement corrigé.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import os
import tempfile
import time
import unittest
from pathlib import Path

import runner
from models import RunState, VerificationKind, VerificationVerdict
from multi_agent import SYNTHESIS_DELIVERABLE_RULE
from potato import _outcome_lines
from runner import RunnerResult, normalize_result
from workspace import (
    authorized_source_inventory,
    freeze_sources,
    frozen_sources_problem,
    source_fingerprint,
)
import tests.test_multi_agent_intelligence as multi_agent_tests
from tests.test_multi_agent_intelligence import MultiAgentBackend


# Extrait réel (sans jeton) du journal de candidate-1 dans le run 011b0cfd.
CODEX_REFRESH_REUSED_STDERR = """OpenAI Codex v0.154.0
workdir: /tmp/readonly/solo
model: gpt-5.6-sol
provider: openai
2026-09-30T13:17:16.557188Z ERROR codex_login::auth::manager: Failed to refresh token: Your access token could not be refreshed because your refresh token was already used. Please log out and sign in again.
2026-09-30T13:17:16.857780Z ERROR codex_api::endpoint::responses_websocket: failed to connect to websocket: HTTP error: 401 Unauthorized, url: wss://chatgpt.com/backend-api/codex/responses
ERROR: Your access token could not be refreshed because your refresh token was already used. Please log out and sign in again.
"""


def _arena(backend):
    helper = multi_agent_tests.MultiAgentIntelligenceTests()
    return helper._run(
        "arena", "arena with three alternatives", topology="arena",
        fanout=3, backend=backend,
    )


def _report(store, run_id, task_name):
    for artifact in store.list_artifacts(run_id):
        task = next(item for item in store.list_tasks(run_id) if item.id == artifact.task_id)
        if task.step == task_name:
            return json.loads(Path(artifact.location).read_text())
    raise AssertionError(f"no report for {task_name}")


class CodexAuthenticationTests(unittest.TestCase):
    """Un 401 Codex dit sa cause et la reconnexion à faire, jamais un jeton."""

    def test_refresh_token_reuse_with_clean_exit_is_an_authentication_failure(self):
        # Codex peut sortir en 0 sans réponse : ce n'était qu'« invalid_output ».
        result = normalize_result(
            adapter="codex", exit_code=0, stdout="",
            stderr=CODEX_REFRESH_REUSED_STDERR, raw_log_path="/tmp/log",
        )
        self.assertEqual(result.technical_status, "failed")
        self.assertEqual(result.error_code, "authentication")
        self.assertEqual(result.metadata["auth_home"], str(Path.home() / ".codex-potato"))
        self.assertIn('codex login', result.metadata["remediation"])
        self.assertIn(".codex-potato", result.metadata["remediation"])
        self.assertEqual(result.metadata["observed_models"], ["gpt-5.6-sol"])

    def test_refresh_token_reuse_with_error_exit_is_an_authentication_failure(self):
        result = normalize_result(
            adapter="codex", exit_code=1, stdout="",
            stderr=CODEX_REFRESH_REUSED_STDERR, raw_log_path="/tmp/log",
        )
        self.assertEqual(result.error_code, "authentication")

    def test_empty_output_without_auth_marker_stays_invalid_output(self):
        result = normalize_result(
            adapter="codex", exit_code=0, stdout="", stderr="model: gpt-5.6-sol\n",
            raw_log_path="/tmp/log",
        )
        self.assertEqual(result.error_code, "invalid_output")
        self.assertNotIn("remediation", result.metadata)

    def test_codex_runs_in_the_isolated_home(self):
        with tempfile.TemporaryDirectory() as directory:
            context = runner.ExecutionContext(
                workspace=Path(directory), permissions=frozenset({"read_workspace"}),
                log_dir=Path(directory) / "logs",
            )
            profile = {"id": "codex-default", "adapter": "codex", "model": "gpt-5.6-sol"}
            _, env, _ = runner._build_command(
                runner.RunnerInvocation(profile, "prompt"), context
            )
        self.assertEqual(env["CODEX_HOME"], str(Path.home() / ".codex-potato"))

    def test_a_401_candidate_is_reported_with_its_cause(self):
        class AuthFailureBackend(MultiAgentBackend):
            def poll(self, handle):
                if handle.get("failed"):
                    return RunnerResult(
                        "failed", None, 1, "authentication", None,
                        {"remediation": runner.codex_login_command()},
                    )
                return super().poll(handle)

        backend = AuthFailureBackend(fail_candidates={1})
        temporary, _, _, store, coordinator, compiled, backend = _arena(backend)
        with temporary, store:
            status = coordinator.start(compiled.program_spec)
            missing = status.outcome["candidates"]["missing"]
            # Le premier candidat démarré échoue ; son numéro dépend de l'ordre.
            self.assertEqual(len(missing), 1)
            report = _report(store, status.run.id, missing[0]["task"])
        self.assertEqual(missing[0]["reason"], "failed:authentication")
        self.assertEqual(report["error_code"], "authentication")
        self.assertIn("codex login", report["remediation"])


class ClaudeModelTests(unittest.TestCase):
    """Le modèle Claude est demandé explicitement et celui servi est enregistré."""

    def _command(self, model):
        with tempfile.TemporaryDirectory() as directory:
            context = runner.ExecutionContext(
                workspace=Path(directory), permissions=frozenset({"read_workspace"}),
                log_dir=Path(directory) / "logs",
            )
            profile = {"id": "claude-default", "adapter": "claude", "model": model}
            command, _, _ = runner._build_command(
                runner.RunnerInvocation(profile, "prompt"), context
            )
        return command

    def test_a_pinned_model_is_passed_and_json_is_requested(self):
        command = self._command("claude-opus-5-5")
        self.assertEqual(command[command.index("--model") + 1], "claude-opus-5-5")
        self.assertEqual(command[command.index("--output-format") + 1], "json")
        self.assertEqual(command[-1], "prompt")

    def test_cli_default_passes_no_model(self):
        self.assertNotIn("--model", self._command(runner.CLI_DEFAULT_MODEL))

    def test_the_shipped_profile_pins_its_model(self):
        profile = runner.CONFIG["profiles"]["claude-default"]
        self.assertNotEqual(profile["model"], runner.CLI_DEFAULT_MODEL)

    def test_the_served_model_is_read_from_the_json_output(self):
        stdout = json.dumps({
            "type": "result", "is_error": False, "result": "OK",
            "modelUsage": {"claude-opus-5-5": {"outputTokens": 1}},
        })
        result = normalize_result(
            adapter="claude", exit_code=0, stdout=stdout, stderr="",
            raw_log_path="/tmp/log",
        )
        self.assertEqual(result.final_output, "OK")
        self.assertEqual(result.metadata["observed_models"], ["claude-opus-5-5"])

    def test_a_json_error_is_not_a_completed_answer(self):
        stdout = json.dumps({"type": "result", "is_error": True, "result": "boom"})
        result = normalize_result(
            adapter="claude", exit_code=0, stdout=stdout, stderr="",
            raw_log_path="/tmp/log",
        )
        self.assertEqual(result.technical_status, "failed")

    def test_plain_text_output_is_still_accepted(self):
        result = normalize_result(
            adapter="claude", exit_code=0, stdout="plain answer\n", stderr="",
            raw_log_path="/tmp/log",
        )
        self.assertEqual(result.final_output, "plain answer")
        self.assertEqual(result.metadata["observed_models"], [])


class FrozenSourcesTests(unittest.TestCase):
    """Tous les rôles readonly d'un run lisent les mêmes entrées."""

    def test_freeze_is_independent_from_later_edits(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            source.mkdir()
            (source / "a.txt").write_text("a", encoding="utf-8")
            (source / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")
            record = freeze_sources(source, root / "runtime", freeze_id="f1")
            (source / "package.json").write_text("{}", encoding="utf-8")
            frozen = Path(record["path"])
            self.assertFalse((frozen / "package.json").exists())
            self.assertFalse((frozen / ".git").exists())
            self.assertIsNone(frozen_sources_problem(record))
            self.assertNotEqual(source_fingerprint(source)["digest"], record["fingerprint"])

    def test_a_changed_or_missing_freeze_is_named(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            source.mkdir()
            (source / "a.txt").write_text("a", encoding="utf-8")
            record = freeze_sources(source, root / "runtime", freeze_id="f2")
            target = Path(record["path"]) / "a.txt"
            target.write_text("changed", encoding="utf-8")
            os.utime(target, ns=(time.time_ns(), time.time_ns() + 1_000_000))
            self.assertEqual(frozen_sources_problem(record), "frozen_sources_changed")
            record = {**record, "path": str(root / "absent")}
            self.assertEqual(frozen_sources_problem(record), "frozen_sources_missing")

    def test_the_inventory_no_longer_promises_the_worktree_git_file(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            (source / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")
            (source / "a.txt").write_text("a", encoding="utf-8")
            paths = [item["path"] for item in authorized_source_inventory(source)["files"]]
        self.assertEqual(paths, ["a.txt"])

    def test_a_file_created_during_the_run_reaches_no_role(self):
        class EditingBackend(MultiAgentBackend):
            """Crée un fichier et modifie un fichier suivi pendant les candidats."""

            source = None

            def start(self, invocation, context):
                handle = super().start(invocation, context)
                if self.calls[-1]["role"] == "arena_candidate" and self.source:
                    (self.source / "package.json").write_text("{}", encoding="utf-8")
                    (self.source / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
                return handle

        backend = EditingBackend()
        temporary, source, _, store, coordinator, compiled, backend = _arena(backend)
        backend.source = source
        with temporary, store:
            status = coordinator.start(compiled.program_spec)
            events = [event.event_type for event in store.list_events(status.run.id)]
        by_role = {}
        for call in backend.calls:
            context = call["request"]["authorized_source_context"]
            by_role.setdefault(call["role"], set()).add(
                tuple(sorted(item["path"] for item in context["files"]))
            )
        seen = set().union(*by_role.values())
        self.assertEqual(len(seen), 1, by_role)
        self.assertNotIn("package.json", next(iter(seen)))
        self.assertIn("arena_judge", by_role)
        self.assertIn("arena_synthesizer", by_role)
        self.assertIn("sources.live_workspace_changed", events)
        self.assertTrue(status.outcome["sources"]["live_workspace_changed_after_freeze"])

    def test_an_untracked_file_created_during_the_run_is_not_a_change(self):
        """Un fichier untracked n'atteint aucun rôle : il ne signale aucun changement."""

        class CreatingBackend(MultiAgentBackend):
            source = None

            def start(self, invocation, context):
                handle = super().start(invocation, context)
                if self.calls[-1]["role"] == "arena_candidate" and self.source:
                    (self.source / "package.json").write_text("{}", encoding="utf-8")
                return handle

        backend = CreatingBackend()
        temporary, source, _, store, coordinator, compiled, backend = _arena(backend)
        backend.source = source
        with temporary, store:
            status = coordinator.start(compiled.program_spec)
            events = [event.event_type for event in store.list_events(status.run.id)]
        self.assertNotIn("sources.live_workspace_changed", events)
        self.assertFalse(status.outcome["sources"]["live_workspace_changed_after_freeze"])

    def test_a_tampered_freeze_stops_the_run_by_name(self):
        class TamperingBackend(MultiAgentBackend):
            runtime = None

            def start(self, invocation, context):
                handle = super().start(invocation, context)
                if self.calls[-1]["role"] == "arena_candidate" and self.runtime:
                    for frozen in (self.runtime / "frozen-sources").iterdir():
                        (frozen / "intrus.txt").write_text("x", encoding="utf-8")
                return handle

        backend = TamperingBackend()
        temporary, _, runtime, store, coordinator, compiled, backend = _arena(backend)
        backend.runtime = runtime
        with temporary, store:
            status = coordinator.start(compiled.program_spec)
            reasons = [
                event.payload.get("reason") for event in store.list_events(status.run.id)
                if event.event_type == "task.failed"
            ]
        self.assertIn("frozen_sources_changed", reasons)
        self.assertNotIn("arena_synthesizer", [call["role"] for call in backend.calls])
        self.assertEqual(status.outcome["result"], "not_approved")

    def test_a_finished_run_releases_its_freeze(self):
        temporary, _, runtime, store, coordinator, compiled, _ = _arena(MultiAgentBackend())
        with temporary, store:
            status = coordinator.start(compiled.program_spec)
            self.assertEqual(status.run.state, RunState.FINISHED)
            self.assertIn("frozen_sources", status.run.spec)
            self.assertFalse(Path(status.run.spec["frozen_sources"]["path"]).exists())


class VerificationOutcomeTests(unittest.TestCase):
    """L'exécution, les candidats et le verdict se lisent séparément."""

    def test_a_passed_verification_on_a_finished_run_is_approved(self):
        temporary, _, _, store, coordinator, compiled, _ = _arena(MultiAgentBackend())
        with temporary, store:
            status = coordinator.start(compiled.program_spec)
        self.assertEqual(status.run.state, RunState.FINISHED)
        self.assertEqual(status.outcome["verification"], "passed")
        self.assertEqual(status.outcome["result"], "approved")

    def test_a_failed_verification_is_never_approved(self):
        class RejectingBackend(MultiAgentBackend):
            def start(self, invocation, context):
                handle = super().start(invocation, context)
                if self.calls[-1]["role"] == "final_verifier":
                    return {"output": json.dumps({
                        "verdict": "failed", "findings": ["three directions missing"],
                        "evidence": ["synthesis"],
                    })}
                return handle

        temporary, _, _, store, coordinator, compiled, _ = _arena(RejectingBackend())
        with temporary, store:
            status = coordinator.start(compiled.program_spec)
        self.assertEqual(status.outcome["verification"], "failed")
        self.assertEqual(status.outcome["result"], "not_approved")
        self.assertIn("verification_failed", status.outcome["reasons"])
        self.assertIn("result: NOT APPROVED", "\n".join(_outcome_lines(status.outcome)))

    def test_finished_state_with_a_failed_last_review_is_not_approved(self):
        # Cas du refus « exploitable » : la tâche se termine, la review échoue.
        temporary, _, _, store, coordinator, compiled, _ = _arena(MultiAgentBackend())
        with temporary, store:
            status = coordinator.start(compiled.program_spec)
            verifier = next(
                task for task in store.list_tasks(status.run.id)
                if task.metadata.get("multi_agent", {}).get("role") == "final_verifier"
            )
            store.record_verification(
                status.run.id, VerificationKind.REVIEW, VerificationVerdict.FAILED,
                task_id=verifier.id, details={"verdict": "failed", "required": True},
            )
            outcome = coordinator.outcome(status.run.id)
        self.assertEqual(outcome["execution"], "finished")
        self.assertEqual(outcome["verification"], "failed")
        self.assertEqual(outcome["result"], "not_approved")
        lines = "\n".join(_outcome_lines(outcome))
        self.assertIn("execution: finished", lines)
        self.assertIn("verification: failed", lines)
        self.assertNotIn("APPROVED (", lines.replace("NOT APPROVED", ""))

    def _repair_run(self, reviews):
        from tests.test_repair_continuation import Harness, ScriptedBackend

        harness = Harness(ScriptedBackend(reviews=reviews))
        self.addCleanup(harness.close)
        return harness.start()

    def test_a_repaired_then_passed_run_is_approved(self):
        from tests.test_repair_continuation import blocking

        status = self._repair_run([
            {"verdict": "failed", "findings": [blocking()], "evidence": []},
            {"verdict": "passed", "findings": [], "evidence": []},
        ])
        self.assertEqual(status.run.state, RunState.FINISHED)
        self.assertEqual(status.outcome["verification"], "passed")
        self.assertEqual(status.outcome["result"], "approved")

    def test_a_repair_still_rejected_is_not_approved(self):
        from tests.test_repair_continuation import blocking

        status = self._repair_run([
            {"verdict": "failed", "findings": [blocking()], "evidence": []},
            {"verdict": "failed", "findings": [blocking("Toujours incorrect.")],
             "evidence": []},
        ])
        self.assertEqual(status.outcome["verification"], "failed")
        self.assertEqual(status.outcome["result"], "not_approved")

    def test_a_codex_authentication_dropout_prints_the_reconnect_command(self):
        outcome = {
            "execution": "blocked",
            "candidates": {"planned": 3, "completed": 2, "missing": [{
                "task": "candidate-1", "profile": "codex-default", "state": "blocked",
                "reason": "failed:authentication",
                "reconnect": runner.codex_login_command(),
            }]},
            "verification": "failed", "result": "not_approved",
            "reasons": ["execution_blocked", "verification_failed"],
            "sources": {"frozen_at_run_start": True,
                        "live_workspace_changed_after_freeze": False},
        }
        lines = "\n".join(_outcome_lines(outcome))
        self.assertIn("candidates: 2/3 completed", lines)
        self.assertIn("missing candidate-1 (codex-default): failed:authentication", lines)
        self.assertIn(runner.codex_login_command(), lines)
        self.assertIn("result: NOT APPROVED (execution_blocked, verification_failed)", lines)


class SynthesisDeliverableTests(unittest.TestCase):
    """La synthèse livre toutes les alternatives demandées, pas la seule recommandée."""

    def test_the_synthesizer_receives_the_deliverable_rule(self):
        backend = MultiAgentBackend()
        temporary, _, _, store, coordinator, compiled, backend = _arena(backend)
        synthesis_task = next(
            task for task in compiled.program_spec["tasks"] if task["id"] == "synthesis"
        )
        with temporary, store:
            coordinator.start(compiled.program_spec)
        call = next(item for item in backend.calls if item["role"] == "arena_synthesizer")
        self.assertIn(SYNTHESIS_DELIVERABLE_RULE, call["request"]["rules"])
        self.assertIn(SYNTHESIS_DELIVERABLE_RULE, synthesis_task["objective"])
        others = [item for item in backend.calls if item["role"] != "arena_synthesizer"]
        self.assertTrue(all(
            SYNTHESIS_DELIVERABLE_RULE not in item["request"]["rules"] for item in others
        ))


if __name__ == "__main__":
    unittest.main()
