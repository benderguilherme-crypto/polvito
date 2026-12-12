"""Qualification générique read_workspace / structured_output / judge.

Aucun modèle n'est appelé : un faux CLI répond au format JSON réel de
l'adapter, en lisant vraiment le workspace jetable et le prompt reçu.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import re
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import capability_check  # noqa: E402

PROFILES = {"probe-profile": {
    "adapter": "claude", "model": "model-under-test", "family": "family-x",
    "auth_ref": "auth-x", "options": {}, "capabilities": {},
}}


def honest_answer(prompt, workspace):
    """Ce qu'un modèle compétent répondrait, calculé depuis la vraie entrée."""
    if "docs/ledger.txt" in prompt:
        text = (workspace / "docs" / "ledger.txt").read_text()
        return re.search(r"token: (\w+)", text).group(1)
    if "data/ directory" in prompt:
        return "\n".join(sorted(path.name for path in (workspace / "data").iterdir()))
    if prompt.startswith("Numbers:"):
        numbers = json.loads(re.search(r"Numbers: (\[.*?\])", prompt).group(1))
        return json.dumps({"count": len(numbers), "total": sum(numbers), "sorted": sorted(numbers)})
    if prompt.startswith("Words"):
        words = json.loads(re.search(r"order: (\[.*?\])", prompt).group(1))
        top = [word for word in words if len(word) == max(map(len, words))]
        return json.dumps({"items": [{"word": w, "length": len(w)} for w in words],
                           "longest": top[0] if len(top) == 1 else None, "note": None})
    if "anonymized comparison" in prompt:
        blocks = re.findall(r"(candidate_[A-Z]):\n```python\n(.*?)```", prompt, re.S)
        winners = [label for label, code in blocks if "n % 2 == 0\n" in code and ">" not in code]
        if not winners:
            return json.dumps({"verdict": "none_admissible", "reasons": ["all fail"],
                               "selected_elements": []})
        return json.dumps({"verdict": winners[0], "reasons": ["meets spec"],
                           "selected_elements": [{"candidate": winners[0],
                                                  "element": "parity", "reason": "correct"}]})
    raise AssertionError(f"unexpected prompt: {prompt[:80]}")


def fake_cli(answer=honest_answer, served="model-under-test", tamper=False):
    def execute(command, *, cwd, **kwargs):
        workspace = Path(cwd)
        text = answer(command[-1], workspace)
        if tamper:
            (workspace / "intruder.txt").write_text("written")
        stdout = json.dumps({"type": "result", "result": text,
                             "modelUsage": {served: {}}})
        return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")
    return execute


def check(capability, **kwargs):
    return capability_check.check("probe-profile", capability, profiles=PROFILES,
                                  execute=fake_cli(**kwargs))


class CapabilityCheckTests(unittest.TestCase):
    def test_a_competent_profile_qualifies_on_every_capability(self):
        for capability in capability_check.CAPABILITIES:
            with self.subTest(capability=capability):
                evidence = check(capability)
                self.assertTrue(evidence["qualified"], evidence["cases"])
                self.assertEqual(evidence["observed_models"], ["model-under-test"])
                self.assertTrue(evidence["served_model_confirmed"])
                self.assertTrue(all(case["workspace_unchanged"]
                                    for case in evidence["cases"].values()))

    def test_writing_in_the_workspace_disqualifies(self):
        evidence = check("read_workspace", tamper=True)
        self.assertFalse(evidence["qualified"])
        self.assertTrue(all(case["detail"] == "workspace modifié"
                            for case in evidence["cases"].values()))

    def test_another_served_model_never_qualifies(self):
        evidence = check("structured_output", served="some-other-model")
        self.assertTrue(all(case["passed"] for case in evidence["cases"].values()))
        self.assertFalse(evidence["served_model_confirmed"])
        self.assertFalse(evidence["qualified"])

    def test_guessing_without_reading_fails(self):
        evidence = check("read_workspace", answer=lambda prompt, workspace: "token123\nfile.txt")
        self.assertFalse(evidence["qualified"])

    def test_json_wrapped_in_prose_or_fence_is_not_structured_output(self):
        def fenced(prompt, workspace):
            return "Here it is:\n```json\n" + honest_answer(prompt, workspace) + "\n```"

        evidence = check("structured_output", answer=fenced)
        self.assertFalse(evidence["qualified"])

    def test_a_position_biased_judge_fails(self):
        def always_first(prompt, workspace):
            return json.dumps({"verdict": "candidate_A", "reasons": ["first"],
                               "selected_elements": [{"candidate": "candidate_A",
                                                      "element": "all", "reason": "first"}]})

        evidence = check("judge", answer=always_first)
        self.assertTrue(evidence["cases"]["winner-first"]["passed"])
        self.assertFalse(evidence["cases"]["winner-last"]["passed"])
        self.assertFalse(evidence["cases"]["none-admissible"]["passed"])
        self.assertFalse(evidence["qualified"])

    def test_judge_must_respect_the_arena_contract(self):
        evidence = check("judge", answer=lambda prompt, workspace: '{"verdict": "candidate_A"}')
        self.assertFalse(evidence["qualified"])

    def test_values_are_drawn_fresh_on_every_check(self):
        first = capability_check.read_workspace_cases()[0].files
        second = capability_check.read_workspace_cases()[0].files
        self.assertNotEqual(first, second)

    def test_no_model_or_provider_is_named_in_the_check(self):
        source = (ROOT / "scripts" / "capability_check.py").read_text().lower()
        for name in ("claude", "anthropic", "opus", "fable", "sonnet", "gpt", "openai",
                     "codex", "grok", "cursor", "xai", "gemini"):
            with self.subTest(name=name):
                self.assertNotIn(name, source)

    def test_unknown_capability_is_refused(self):
        with self.assertRaises(ValueError):
            capability_check.check("probe-profile", "fly", profiles=PROFILES,
                                   execute=fake_cli())


# Preuves réelles de l'auteur : présentes dans le dépôt privé, exclues de l'export
# public (données d'une installation précise). Sans elles, les contrôles sur les
# preuves réelles sont signalés comme ignorés, jamais réussis ; les mêmes contrôles
# s'exercent toujours sur les fixtures FICTIVES ci-dessous.
REAL_EVIDENCE = ROOT / "qualification-evidence"
REAL_EVIDENCE_ABSENT = ("preuves réelles absentes (qualification-evidence/ exclu de cet "
                        "export) : contrôle exercé sur des fixtures fictives")


def assert_evidence_supports(case, profile_id, profile, capability, evidence):
    case.assertEqual(evidence["profile_id"], profile_id)
    case.assertEqual(evidence["capability"], capability)
    case.assertEqual(evidence["requested_model"], profile["model"])
    case.assertTrue(evidence["qualified"])
    case.assertEqual(profile["capabilities"][capability], "validated")


def assert_writer_evidence(case, profile, evidence):
    case.assertEqual(set(evidence["permissions"]), set(capability_check.WRITER_PERMISSIONS))
    case.assertIn(profile["model"], evidence["command"])


# Fixture FICTIVE : ni un modèle réel, ni une qualification réelle.
FIXTURE_PROFILE = {"model": "fixture-model-not-real",
                   "capabilities": {"read_workspace": "validated", "write_code": "validated"}}


def fixture_evidence(kind, **changes):
    record = {"fixture": "fictitious test data, not a real qualification",
              "profile_id": "fixture-profile", "capability": kind,
              "requested_model": "fixture-model-not-real", "qualified": True,
              "permissions": sorted(capability_check.WRITER_PERMISSIONS),
              "command": ["fake-cli", "--model", "fixture-model-not-real"]}
    record.update(changes)
    return record


class DeclaredEvidenceTests(unittest.TestCase):
    """Une capacité adossée à une preuve ne vaut que si la preuve la soutient."""

    def test_every_declared_evidence_supports_a_validated_capability(self):
        if not REAL_EVIDENCE.is_dir():
            self.skipTest(REAL_EVIDENCE_ABSENT)
        profiles = json.loads((ROOT / "router.json").read_text())["profiles"]
        for profile_id, profile in profiles.items():
            for capability, relative in (profile.get("options", {})
                                         .get("capability_evidence", {}).items()):
                with self.subTest(profile=profile_id, capability=capability):
                    evidence = json.loads((ROOT / relative).read_text())
                    assert_evidence_supports(self, profile_id, profile, capability, evidence)

    def test_evidence_check_accepts_matching_and_rejects_mismatching_fixtures(self):
        assert_evidence_supports(self, "fixture-profile", FIXTURE_PROFILE, "read_workspace",
                                 fixture_evidence("read_workspace"))
        for changes in ({"profile_id": "other-profile"}, {"capability": "write_code"},
                        {"requested_model": "another-model"}, {"qualified": False}):
            with self.subTest(changes=changes), self.assertRaises(AssertionError):
                assert_evidence_supports(self, "fixture-profile", FIXTURE_PROFILE,
                                         "read_workspace", fixture_evidence("read_workspace", **changes))
        untested = {**FIXTURE_PROFILE, "capabilities": {"read_workspace": "untested"}}
        with self.assertRaises(AssertionError):
            assert_evidence_supports(self, "fixture-profile", untested, "read_workspace",
                                     fixture_evidence("read_workspace"))

    def test_a_technical_failure_keeps_the_provider_diagnosis_and_stays_a_failure(self):
        # Claude rédacteur, 13 oct : process_exit_1, réponse vide, aucune cause gardée.
        def failing(command, *, cwd, **kwargs):
            stdout = json.dumps({"type": "result", "is_error": True,
                                 "subtype": "error_during_execution",
                                 "result": "Sandbox blocked a write",
                                 "modelUsage": {"model-under-test": {}}})
            return subprocess.CompletedProcess(
                command, 1, stdout=stdout,
                stderr="line one\nERROR token=sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123\n")

        from unittest import mock

        with mock.patch.dict("os.environ",
                             {"PROBE_API_KEY": "sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123"}):
            evidence = capability_check.check("probe-profile", "execute_commands",
                                              profiles=PROFILES, execute=failing,
                                              run_check=lambda *a, **k: 0)
        case = evidence["cases"]["project-build"]
        self.assertFalse(case["passed"])
        self.assertFalse(evidence["qualified"])
        self.assertEqual(case["exit_code"], 1)
        self.assertEqual(case["provider_error"], "Sandbox blocked a write")
        self.assertIn("ERROR", case["stderr_tail"])
        self.assertNotIn("abcdefghijklmnopqrstuvwxyz0123", case["stderr_tail"])

    def test_a_secret_cut_by_the_tail_limit_is_still_redacted(self):
        # Couper avant d'expurger laissait la fin d'un secret à cheval sur la limite.
        secret = "sk-ant-api03-" + "q" * 40 + "TAILEND"

        def failing(command, *, cwd, **kwargs):
            return subprocess.CompletedProcess(
                command, 1, stdout="", stderr=f"token={secret}" + "x" * 590 + "\n")

        from unittest import mock

        with mock.patch.dict("os.environ", {"PROBE_API_KEY": secret}):
            evidence = capability_check.check("probe-profile", "execute_commands",
                                              profiles=PROFILES, execute=failing,
                                              run_check=lambda *a, **k: 0)
        tail = evidence["cases"]["project-build"]["stderr_tail"]
        self.assertNotIn("TAILEND", tail)
        self.assertLessEqual(len(tail), 600)

    def test_evidence_names_the_code_that_produced_it(self):
        evidence = check("read_workspace")
        self.assertRegex(evidence["potato_commit"], r"^([0-9a-f]{40}|unknown)(\+dirty)?$")

    def test_a_completed_case_records_no_diagnosis(self):
        evidence = check("read_workspace")
        for case in evidence["cases"].values():
            self.assertNotIn("stderr_tail", case)
            self.assertNotIn("provider_error", case)

    def test_write_evidence_comes_only_from_the_writer_cases(self):
        if not REAL_EVIDENCE.is_dir():
            self.skipTest(REAL_EVIDENCE_ABSENT)
        profiles = json.loads((ROOT / "router.json").read_text())["profiles"]
        for profile_id, profile in profiles.items():
            declared = profile.get("options", {}).get("capability_evidence", {})
            for capability in set(declared) & set(capability_check.WRITE_CAPABILITIES):
                with self.subTest(profile=profile_id, capability=capability):
                    evidence = json.loads((ROOT / declared[capability]).read_text())
                    assert_writer_evidence(self, profile, evidence)

    def test_writer_evidence_check_rejects_mismatching_fixtures(self):
        assert_writer_evidence(self, FIXTURE_PROFILE, fixture_evidence("write_code"))
        for changes in ({"permissions": ["Read"]},
                        {"command": ["fake-cli", "--model", "another-model"]}):
            with self.subTest(changes=changes), self.assertRaises(AssertionError):
                assert_writer_evidence(self, FIXTURE_PROFILE, fixture_evidence("write_code", **changes))


if __name__ == "__main__":
    unittest.main()
