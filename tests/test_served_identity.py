"""Identité du modèle réellement servi, contrôlée pendant le run et pas seulement au
contrôle de connexion.

Validation de robustesse (17 oct.) : sur bf-c6, le rédacteur grok-default demandait
« cursor-grok-4.6-high » ; le flux de Cursor a nommé « Grok 4.6 ». Le contrôle de
connexion refuse cet écart, le run l'acceptait sans rien dire. Un modèle différent n'est
jamais une preuve du modèle demandé ; une identité non rapportée reste non vérifiée.
Aucun appel de modèle : catalogue du fournisseur simulé, processus simulés.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import model_probe
import runner
from arena_outcomes import arena_events, arena_judges
from graded_outcomes import GRID_SIGNAL, grid_events
from governor import ResourceGovernor
from models import ArtifactKind, VerificationVerdict
from outcomes import (FALSE_ACCEPT_SIGNAL, SERVED_MODEL_MISMATCH, WRITER_SIGNAL)
from qualification import _method_entries, _method_rows_at
from store import SQLiteStore
from test_arena_outcomes import JudgementFixture
from test_closure_gaps import grade_of
from test_outcomes import OutcomeFixture
from tests.probe_fixtures import fake_isolation

GROK = {"id": "grok-default", "adapter": "cursor", "model": "cursor-grok-4.6-high",
        "family": "xai", "auth_ref": "auth-x", "options": {}, "capabilities": {}}
CLAUDE = {"id": "claude-default", "adapter": "claude", "model": "claude-opus-5-5",
          "family": "anthropic"}
CODEX = {"id": "codex-default", "adapter": "codex", "model": "gpt-5.6-sol", "family": "openai"}
CURSOR_SOURCE = runner.SERVED_IDENTITY_SOURCES["cursor"]
CLAUDE_SOURCE = runner.SERVED_IDENTITY_SOURCES["claude"]


def identity(profile, observed=(), *, source=None, catalog=None, **extra):
    metadata = {"observed_models": list(observed), **extra}
    if source:
        metadata["served_identity_source"] = source
    with mock.patch.object(runner, "cursor_model_catalog", return_value=catalog or {}):
        return model_probe.served_identity(profile, metadata)


def claude_probe(profile, models):
    """Contrôle de connexion réel simulé : sortie JSON du CLI Claude, `modelUsage` exact."""
    usage = {name: {"inputTokens": 1, "outputTokens": 1} for name in models}
    stdout = json.dumps({"type": "result", "result": "OK", "is_error": False,
                         "modelUsage": usage})

    def execute(command, **options):
        return subprocess.CompletedProcess(command, 0, stdout, "")

    with fake_isolation():  # lancement isolé réel, trousseau factice
        return model_probe.probe_profile(profile, execute=execute)


class ProbeIdentityConsistencyTests(unittest.TestCase):
    """Phase 2 : le contrôle de connexion de Fable a déclaré conforme
    « servi claude-fable-5-1, claude-opus-4-8 ». Le contrôle et l'identité des appels
    d'un run appliquent désormais la même règle : un seul modèle contraire refuse."""

    FABLE = {**runner.CONFIG["profiles"]["claude-fable-5-1"], "id": "claude-fable-5-1"}

    def test_the_phase2_fable_probe_with_two_served_models_is_refused(self):
        result = claude_probe(self.FABLE, ["claude-fable-5-1", "claude-opus-4-8"])
        self.assertFalse(result.ok)
        self.assertIn("claude-opus-4-8", result.detail)
        self.assertEqual(result.observed_models, ("claude-fable-5-1", "claude-opus-4-8"))

    def test_the_same_report_on_a_run_call_is_a_mismatch(self):
        self.assertEqual(identity(self.FABLE, ["claude-fable-5-1", "claude-opus-4-8"],
                                  source=CLAUDE_SOURCE), model_probe.SERVED_MISMATCH)

    def test_only_the_requested_model_served_still_passes(self):
        result = claude_probe(self.FABLE, ["claude-fable-5-1"])
        self.assertTrue(result.ok, result.detail)

    def test_a_dated_variant_of_the_requested_model_still_passes(self):
        result = claude_probe(CLAUDE, ["claude-opus-5-5[1m]"])
        self.assertTrue(result.ok, result.detail)

    def test_no_served_model_reported_is_still_refused(self):
        result = claude_probe(self.FABLE, [])
        self.assertFalse(result.ok)

    def test_a_probe_never_passes_what_a_run_call_would_call_a_mismatch(self):
        for models in (["claude-fable-5-1", "claude-opus-4-8"],
                       ["claude-opus-4-8", "claude-fable-5-1"],
                       ["claude-opus-4-8"], ["claude-fable-5-1", "claude-fable-5"]):
            with self.subTest(models=models):
                probe = claude_probe(self.FABLE, models)
                status = identity(self.FABLE, models, source=CLAUDE_SOURCE)
                if status == model_probe.SERVED_MISMATCH:
                    self.assertFalse(probe.ok)


class IdentityStatusTests(unittest.TestCase):
    def test_the_observed_grok_substitution_is_a_mismatch(self):
        self.assertEqual(identity(GROK, ["Grok 4.6"], source=CURSOR_SOURCE), "mismatch")

    def test_the_requested_grok_named_by_the_client_is_declared_not_confirmed(self):
        self.assertEqual(identity(GROK, ["Grok 4.6 High"], source=CURSOR_SOURCE), "declared")

    def test_a_provider_declaration_of_the_requested_model_is_confirmed(self):
        self.assertEqual(identity(CLAUDE, ["claude-opus-5-5"], source=CLAUDE_SOURCE),
                         "confirmed")
        # Suffixe de contexte ou de date : correspondance canonique déjà admise au probe.
        self.assertEqual(identity(CLAUDE, ["claude-opus-5-5[1m]"], source=CLAUDE_SOURCE),
                         "confirmed")

    def test_nothing_reported_is_unconfirmed_never_assumed(self):
        self.assertEqual(identity(GROK, [], source=None), "unconfirmed")
        self.assertEqual(identity(CODEX, []), "unconfirmed")

    def test_a_look_alike_model_is_never_the_requested_one(self):
        self.assertEqual(identity(CODEX, ["gpt-5.6-sol-mini"],
                                  source="client_echo:session_header"), "mismatch")
        self.assertEqual(identity(CLAUDE, ["claude-opus-5"], source=CLAUDE_SOURCE), "mismatch")

    def test_one_contrary_declaration_among_several_is_enough(self):
        self.assertEqual(identity(CLAUDE, ["claude-opus-5-5", "claude-haiku-5-5"],
                                  source=CLAUDE_SOURCE), "mismatch")
        # Déclaration du fournisseur contraire, même sans modèle retenu dans le flux.
        self.assertEqual(identity(CODEX, [], provider_declared_models=["gpt-5.6-sol-mini"]),
                         "mismatch")
        self.assertEqual(identity(CODEX, ["gpt-5.6-sol"], source="client_echo:session_header",
                                  provider_confirmed_models=["gpt-5.5"]), "mismatch")

    def test_a_display_name_maps_only_through_a_unique_provider_catalog_entry(self):
        profile = {**GROK, "model": "grok-x-pro"}
        unique = {"grok-x-pro": "Grok X", "grok-x": "Grok Lite"}
        self.assertEqual(identity(profile, ["Grok X"], source=CURSOR_SOURCE, catalog=unique),
                         "declared")
        ambiguous = {"grok-x-pro": "Grok X", "grok-x": "Grok X"}
        self.assertEqual(identity(profile, ["Grok X"], source=CURSOR_SOURCE,
                                  catalog=ambiguous), "mismatch")
        self.assertEqual(identity(profile, ["Grok X"], source=CURSOR_SOURCE), "mismatch")

    def test_the_cli_default_names_no_model_to_contradict(self):
        profile = {**CODEX, "model": runner.CLI_DEFAULT_MODEL}
        self.assertEqual(identity(profile, ["gpt-5.6-sol"], source="client_echo:x"), "declared")
        self.assertEqual(identity(profile, []), "unconfirmed")


class RunnerPollTests(unittest.TestCase):
    """Chaque appel du run (Solo, Arena, Interrogate, Swarm, réparation) passe par
    runner.poll : le statut y est établi, avant toute mise en cache."""

    def poll(self, profile, stdout):
        process = mock.Mock()
        process.poll.return_value = 0
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryFile() as out, \
                tempfile.TemporaryFile() as err, \
                mock.patch.object(runner, "_cli_version", return_value="test"), \
                mock.patch.object(runner, "cursor_model_catalog", return_value={}):
            out.write(stdout.encode())
            out.flush()
            handle = runner.RunnerHandle(
                profile=profile, process=process, stdout_path=Path(directory) / "out.log",
                stderr_path=Path(directory) / "err.log", stdout_stream=out, stderr_stream=err)
            return runner.poll(handle)

    @staticmethod
    def cursor_stream(model):
        return "\n".join(json.dumps(event) for event in (
            {"type": "system", "model": model},
            {"type": "result", "result": "done"})) + "\n"

    def test_a_substituted_model_is_recorded_on_the_call_itself(self):
        result = self.poll(GROK, self.cursor_stream("Grok 4.6"))
        self.assertEqual(result.technical_status, "completed")
        self.assertEqual(result.metadata["observed_models"], ["Grok 4.6"])
        self.assertEqual(result.metadata["served_identity"], "mismatch")

    def test_the_requested_model_keeps_its_degree_of_proof(self):
        self.assertEqual(self.poll(GROK, self.cursor_stream("Grok 4.6 High"))
                         .metadata["served_identity"], "declared")
        claude = json.dumps({"result": "ok", "modelUsage": {"claude-opus-5-5": {}}})
        self.assertEqual(self.poll(CLAUDE, claude).metadata["served_identity"], "confirmed")
        self.assertEqual(self.poll(CLAUDE, "plain text").metadata["served_identity"],
                         "unconfirmed")


class WriterAndReviewerAttributionTests(OutcomeFixture):
    def reviewed_by(self, artifact, verdict, profile, identity_status):
        """Relecture dont le rapport porte le statut d'identité établi par le runner."""
        from models import VerificationKind

        task_id = self.tasks["review"].id
        attempt = self.store.create_attempt(task_id)
        self.store.append_event(self.run.id, "review.attempt_created",
                                {"profile_id": profile, "model": "model-r"},
                                task_id=task_id, attempt_id=attempt.id)
        location, sha = self._file(f"review-{profile}")
        report = self.store.record_artifact(
            self.run.id, ArtifactKind.REPORT, location, task_id=task_id, attempt_id=attempt.id,
            metadata={"sha256": sha, "role": "review_report", "input_artifacts": [],
                      "observed_models": ["other-model"], "served_identity": identity_status})
        self.store.record_verification(
            self.run.id, VerificationKind.REVIEW, verdict, task_id=task_id,
            attempt_id=attempt.id,
            details={"writer_profile": artifact.metadata.get("profile_id"),
                     "reviewer_profile": profile, "report_artifact_id": report.id,
                     "candidate_artifact_id": artifact.id,
                     "candidate_artifact_sha256": artifact.metadata["sha256"]})
        self._close(self.store.get_attempt(attempt.id))

    def test_a_writer_served_by_another_model_is_credited_to_nobody(self):
        artifact = self.snapshot("grok-default", observed=["Grok 4.6"],
                                 extra={"served_identity": "mismatch"})
        self.checks(artifact, {"functional": VerificationVerdict.PASSED,
                               "tests": VerificationVerdict.PASSED})
        [event] = self.events(WRITER_SIGNAL)
        self.assertEqual((event.profile_id, event.result, event.neutral_reason),
                         ("grok-default", "neutral", SERVED_MODEL_MISMATCH))
        # Le modèle réellement servi reste écrit : rien n'est effacé ni réécrit.
        self.assertEqual(event.model_served, ("Grok 4.6",))

    def test_a_repair_of_substituted_code_is_not_credited_either(self):
        first = self.snapshot("grok-default", observed=["Grok 4.6"],
                              extra={"served_identity": "mismatch"})
        repaired = self.snapshot("grok-default", inputs=[first], observed=["Grok 4.6 High"],
                                 extra={"served_identity": "declared"})
        self.checks(repaired, {"functional": VerificationVerdict.PASSED,
                               "tests": VerificationVerdict.PASSED})
        results = {(event.artifact_id, event.result, event.neutral_reason)
                   for event in self.events(WRITER_SIGNAL)}
        self.assertIn((repaired.id, "neutral", SERVED_MODEL_MISMATCH), results)

    def test_a_declared_or_confirmed_writer_is_still_measured(self):
        for status in ("declared", "confirmed", None):
            with self.subTest(status=status):
                self.setUp()
                artifact = self.snapshot("codex-default", observed=["gpt-5.6-sol"],
                                         extra={"served_identity": status} if status else {})
                self.checks(artifact, {"functional": VerificationVerdict.PASSED,
                                       "tests": VerificationVerdict.PASSED})
                [event] = self.events(WRITER_SIGNAL)
                self.assertEqual((event.result, event.neutral_reason), ("success", None))

    def test_a_false_accept_by_a_substituted_reviewer_stays_visible_but_unattributed(self):
        artifact = self.snapshot("codex-default", observed=["gpt-5.6-sol"])
        self.checks(artifact, {"functional": VerificationVerdict.FAILED,
                               "tests": VerificationVerdict.PASSED})
        self.reviewed_by(artifact, VerificationVerdict.PASSED, "grok-default", "mismatch")
        self.reviewed_by(artifact, VerificationVerdict.PASSED, "claude-default", "confirmed")
        found = {event.profile_id: (event.result, event.neutral_reason)
                 for event in self.events(FALSE_ACCEPT_SIGNAL)}
        self.assertEqual(found, {"grok-default": ("neutral", SERVED_MODEL_MISMATCH),
                                 "claude-default": ("failure", None)})


class ArenaAttributionTests(JudgementFixture):
    def judged(self, mismatched):
        evidence = self.build(verdict="candidate_A")
        evidence.artifacts[mismatched].metadata["served_identity"] = "mismatch"
        [judge] = arena_judges(evidence)
        return arena_events(evidence, judge)

    def test_a_substituted_candidate_voids_the_whole_comparison(self):
        events = self.judged("cand-1")
        self.assertEqual(len(events), 3)
        self.assertEqual({(event.result, event.neutral_reason) for event in events},
                         {("neutral", SERVED_MODEL_MISMATCH)})

    def test_a_substituted_judge_voids_it_too(self):
        events = self.judged("judge-report")
        self.assertEqual({event.result for event in events}, {"neutral"})

    def test_without_substitution_the_comparison_still_counts(self):
        events = self.events(verdict="candidate_A")
        self.assertEqual(sorted(event.result for event in events),
                         ["failure", "failure", "success"])


class GridAndMethodTests(unittest.TestCase):
    """Runs programme comme ceux de la campagne (fixture de test_learning_loop)."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.store = SQLiteStore(self.root / "runtime.db")
        self.addCleanup(self.store.close)
        self.governor = ResourceGovernor(self.root / "target")

    def method_run(self, *, author_identity="declared", substituted=False):
        task = {"id": "implement", "kind": "writer", "objective": "fix", "depends_on": [],
                "required": True}
        run = self.store.create_program_run(
            {"workflow": "program.v2c", "request": "fix", "base_commit": "a" * 40,
             "repository_path": str(self.root), "methodology_binding": {},
             "decision_plan": {"task_type": "bug_fix", "selection_source": "natural"},
             "tasks": [task]}, {})
        (written,) = self.store.list_tasks(run.id)
        attempt = self.store.create_attempt(written.id)

        def artifact(profile, served, status):
            path = self.root / f"artifact-{run.id}-{profile}.bin"
            path.write_text(f"{run.id}-{profile}")
            return self.store.record_artifact(
                run.id, ArtifactKind.SOURCE_SNAPSHOT, str(path), task_id=written.id,
                attempt_id=attempt.id,
                metadata={"sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                          "role": "candidate", "profile_id": profile,
                          "observed_models": [served], "served_identity": status})

        author = artifact("codex-default", "gpt-5.6-sol", author_identity)
        if substituted:
            artifact("grok-default", "Grok 4.6", "mismatch")
        events, _ = grid_events(self.store, run.id, grade_of((author, "PASS")))
        return events

    def test_the_author_grade_keeps_its_profile_but_the_run_is_flagged(self):
        [event] = self.method_run(substituted=True)
        self.assertEqual((event.signal, event.profile_id, event.result),
                         (GRID_SIGNAL, "codex-default", "success"))
        self.assertEqual(event.context["served_mismatch_profiles"], ["grok-default"])

    def test_a_substituted_author_grade_is_credited_to_nobody(self):
        [event] = self.method_run(author_identity="mismatch")
        self.assertEqual((event.result, event.neutral_reason),
                         ("neutral", SERVED_MODEL_MISMATCH))
        self.assertEqual(event.context["grade"], "PASS")  # la note elle-même est gardée

    def test_a_run_with_a_substituted_model_is_no_sample_of_its_method(self):
        self.governor.record_outcomes(self.method_run())
        self.governor.record_outcomes(self.method_run(substituted=True))
        entries, _ = _method_entries(_method_rows_at(self.governor.database_path), 3)
        [entry] = entries
        self.assertEqual((entry["sample_count"], entry["success_count"],
                          entry["neutral_count"]), (1, 1, 1))


if __name__ == "__main__":
    unittest.main()
