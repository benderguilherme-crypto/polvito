"""Lot 1 (19 oct.) : identité réelle Claude, instrumentée sans changer la règle.

Phase 2 : 7 contrôles de connexion de Fable sur 10 ont rapporté
« claude-fable-5-1, claude-opus-4-8 », alors que les 10 appels réels du juge n'ont
rapporté que Fable. `modelUsage` est le cumul de la session du CLI Claude, par modèle,
appels internes compris : un modèle mentionné n'est pas forcément celui qui a répondu.
La sortie brute du contrôle n'était pas conservée ; la cause reste à établir sur un
futur run. Le contrôle garde donc sa règle (tout modèle contraire refuse) et relève
désormais les compteurs par modèle, sans aucun texte. Aucun appel de modèle.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import subprocess
import unittest

import model_probe
from tests.probe_fixtures import fake_isolation
import runner

FABLE = {**runner.CONFIG["profiles"]["claude-fable-5-1"], "id": "claude-fable-5-1"}


def claude_stdout(usage, **extra):
    return json.dumps({"type": "result", "result": "OK", "is_error": False,
                       "modelUsage": usage, **extra})


def probe(profile, stdout):
    def execute(command, **options):
        return subprocess.CompletedProcess(command, 0, stdout, "")

    with fake_isolation():  # lancement isolé réel, trousseau factice
        return model_probe.probe_profile(profile, execute=execute)


PHASE2_SHAPE = {
    "claude-fable-5-1": {"inputTokens": 12, "outputTokens": 3, "cacheReadInputTokens": 0,
                         "cacheCreationInputTokens": 4100, "costUSD": 0.01},
    "claude-opus-4-8": {"inputTokens": 340, "outputTokens": 0, "cacheReadInputTokens": 0,
                        "cacheCreationInputTokens": 0, "costUSD": 0.0},
}


class ProbeKeepsPerModelCountersTests(unittest.TestCase):
    def test_the_probe_now_carries_the_counters_of_each_mentioned_model(self):
        # Écart initial : le contrôle ne gardait que les noms, la preuve était perdue.
        result = probe(FABLE, claude_stdout(PHASE2_SHAPE))
        self.assertEqual(result.model_usage["claude-opus-4-8"],
                         {"input_tokens": 340, "output_tokens": 0, "cache_read_tokens": 0,
                          "cache_creation_tokens": 0})
        self.assertEqual(result.model_usage["claude-fable-5-1"]["output_tokens"], 3)

    def test_the_identity_rule_is_unchanged_whatever_the_counters(self):
        # Un modèle sans jeton de sortie reste un modèle contraire : aucune exception.
        result = probe(FABLE, claude_stdout(PHASE2_SHAPE))
        self.assertFalse(result.ok)
        self.assertIn("claude-opus-4-8", result.detail)
        metadata = runner.normalize_output(adapter="claude", auth_ref=None, exit_code=0,
                                           stdout=claude_stdout(PHASE2_SHAPE), stderr="")
        self.assertEqual(model_probe.served_identity(FABLE, metadata.metadata),
                         model_probe.SERVED_MISMATCH)

    def test_requested_mentioned_and_output_are_kept_apart(self):
        rows = model_probe.identity_breakdown(
            "claude-fable-5-1", ("claude-fable-5-1", "claude-opus-4-8"),
            probe(FABLE, claude_stdout(PHASE2_SHAPE)).model_usage)
        self.assertEqual([(row["model"], row["requested"], row["produced_output"])
                          for row in rows],
                         [("claude-fable-5-1", True, True), ("claude-opus-4-8", False, False)])

    def test_the_rendered_check_shows_the_evidence_to_collect(self):
        lines = model_probe.render_probe_results([probe(FABLE, claude_stdout(PHASE2_SHAPE))])
        usage = [line for line in lines if "usage par modèle" in line]
        self.assertEqual(len(usage), 1)
        self.assertIn("claude-opus-4-8 [autre modèle] entrée 340 · sortie 0", usage[0])
        self.assertIn("claude-fable-5-1 [demandé]", usage[0])

    def test_a_single_requested_model_adds_no_line(self):
        result = probe(FABLE, claude_stdout({"claude-fable-5-1": {"outputTokens": 2}}))
        self.assertTrue(result.ok, result.detail)
        self.assertFalse(any("usage par modèle" in line
                             for line in model_probe.render_probe_results([result])))


class UsageSummaryIsSafeTests(unittest.TestCase):
    def test_only_numeric_counters_are_kept(self):
        usage = runner.claude_model_usage(claude_stdout({
            "claude-fable-5-1": {"inputTokens": 5, "outputTokens": "secret", "note": "texte",
                                 "cacheReadInputTokens": True, "webSearchRequests": 2},
        }))
        self.assertEqual(usage, {"claude-fable-5-1": {"input_tokens": 5}})

    def test_an_unsafe_model_name_is_never_recorded(self):
        usage = runner.claude_model_usage(claude_stdout({
            "claude-fable-5-1": {"outputTokens": 1}, "x\nInjected: line": {"outputTokens": 1},
            "a" * 200: {"outputTokens": 1},
        }))
        self.assertEqual(list(usage), ["claude-fable-5-1"])

    def test_the_answer_text_never_enters_the_summary(self):
        stdout = claude_stdout({"claude-fable-5-1": {"outputTokens": 1}},
                               result="PROMPT-OR-SECRET-123")
        self.assertNotIn("PROMPT-OR-SECRET-123", json.dumps(runner.claude_model_usage(stdout)))

    def test_a_run_call_records_the_same_counters(self):
        metadata = runner.normalize_output(adapter="claude", auth_ref=None, exit_code=0,
                                           stdout=claude_stdout(PHASE2_SHAPE), stderr="")
        self.assertEqual(set(metadata.metadata["model_usage"]),
                         {"claude-fable-5-1", "claude-opus-4-8"})
        self.assertEqual(metadata.metadata["observed_models"],
                         ["claude-fable-5-1", "claude-opus-4-8"])

    def test_other_adapters_and_text_output_record_nothing(self):
        self.assertEqual(runner.claude_model_usage("plain text"), {})
        metadata = runner.normalize_output(adapter="cursor", auth_ref=None, exit_code=0,
                                           stdout='{"model": "Grok 4.6 High"}', stderr="")
        self.assertNotIn("model_usage", metadata.metadata)


if __name__ == "__main__":
    unittest.main()
