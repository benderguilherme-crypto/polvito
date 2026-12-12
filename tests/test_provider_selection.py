"""Autorisation par fournisseur, sélection interne par profil.

L'utilisateur choisit des fournisseurs ; le pool autorisé devient leurs profils
qualifiés, puis le moteur actuel choisit le profil de chaque rôle. Aucun
modèle n'est appelé.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import argparse
import contextlib
import io
import unittest
from unittest import mock

import potato
import runner
from execution_roles import evidence_keys
from model_selection import (
    SelectionError, interactive_selection, parse_selection, plan_roles, resolve_selection,
)
from performance import PerformanceSnapshot
from provider_selection import (
    expand_providers, interactive_provider_selection, parse_providers, providers,
)
from selection import select_profile_for_role

QUALIFIED = {"read_workspace": "validated", "structured_output": "validated",
             "judge": "validated", "review": "validated"}


def profile(model, family, *, label=None, model_label=None, qualified=True,
            available=True, provider=None, adapter="cli", declared=0.5):
    options = {"available": available, "qualifications": {
        "architecture": declared, "judge": declared, "review": declared,
        "synthesis": declared, "bug_fix": declared, "feature": declared}}
    if label:
        options["provider_label"] = label
    if model_label:
        options["model_label"] = model_label
    item = {"adapter": adapter, "model": model, "family": family, "options": options,
            "capabilities": dict(QUALIFIED) if qualified else {
                "read_workspace": "untested", "structured_output": "untested"}}
    if provider:
        item["provider"] = provider
    return item


def catalog():
    return {
        "opus": profile("claude-opus", "anthropic", label="Claude", model_label="Opus 5.5",
                        adapter="claude"),
        "fable": profile("claude-fable", "anthropic", label="Claude",
                         model_label="Fable 5.1", adapter="claude"),
        "sonnet": profile("claude-sonnet", "anthropic", label="Claude", qualified=False,
                          adapter="claude"),
        "sol": profile("gpt-sol", "openai", label="OpenAI", model_label="GPT-5.6 Sol",
                       adapter="codex"),
        "grok": profile("grok-high", "xai", label="Grok", model_label="Grok 4.6 High",
                        adapter="cursor"),
    }


def payload(*entries):
    rows = []
    for profile_id, dimension, key, successes, failures in entries:
        rows.append({"profile_id": profile_id, "dimension": dimension, "key": key,
                     "sample_count": successes + failures, "success_count": successes,
                     "task_failure_count": failures, "infra_failure_count": 0,
                     "status": "measured", "mean_duration_seconds": None})
    return {"qualifications": rows, "min_samples": 3}


class ResolutionTests(unittest.TestCase):
    def test_claude_gives_opus_and_fable_but_never_the_unqualified_profile(self):
        self.assertEqual(expand_providers(["Claude", "OpenAI"], catalog())[:2],
                         ["fable", "opus"])
        claude = next(group for group in providers(catalog()) if group["key"] == "anthropic")
        self.assertEqual(claude["profiles"], ["fable", "opus"])
        self.assertNotIn("sonnet", parse_providers("anthropic,openai,xai", catalog()))

    def test_openai_gives_sol(self):
        openai = next(group for group in providers(catalog()) if group["label"] == "OpenAI")
        self.assertEqual((openai["profiles"], openai["models"]), (["sol"], ["GPT-5.6 Sol"]))

    def test_profiles_of_one_provider_stay_distinct(self):
        pool = parse_providers("claude", catalog())
        self.assertEqual(pool, ["fable", "opus"])

    def test_a_provider_added_only_by_configuration_appears(self):
        profiles = {**catalog(),
                    "alexia": profile("alexia-1", "sophie-labs", provider="sophie"),
                    "francine": profile("francine-2", "sophie-labs", provider="sophie")}
        sophie = next(group for group in providers(profiles) if group["key"] == "sophie")
        self.assertEqual(sophie["profiles"], ["alexia", "francine"])
        self.assertEqual(parse_providers("sophie", profiles), ["alexia", "francine"])

    def test_a_provider_without_qualified_profile_is_not_offered(self):
        profiles = {**catalog(), "mute": profile("m", "nobody", qualified=False),
                    "off": profile("o", "away", available=False)}
        keys = {group["key"] for group in providers(profiles)}
        self.assertEqual(keys, {"anthropic", "openai", "xai"})
        with self.assertRaisesRegex(SelectionError, "inconnu"):
            parse_providers("nobody,openai", profiles)

    def test_provider_choice_equals_the_same_profiles_passed_by_hand(self):
        profiles = catalog()
        by_provider = parse_providers("Claude,OpenAI,Grok", profiles)
        self.assertEqual(by_provider, parse_selection(",".join(by_provider), profiles))
        self.assertEqual(by_provider, parse_selection("fable,grok,opus,sol", profiles))

    def test_one_provider_can_authorize_one_model(self):
        self.assertEqual(parse_providers("openai", catalog()), ["sol"])

    def test_real_configuration_groups_by_family(self):
        shipped = {key: dict(value) for key, value in runner.CONFIG["profiles"].items()}
        grouped = {group["label"]: group["profiles"] for group in providers(shipped)}
        # claude-writer qualifié (17 oct.) : il rejoint la famille Claude.
        self.assertEqual(grouped["Claude"], ["claude-default", "claude-fable-5-1", "claude-writer"])
        self.assertEqual(grouped["OpenAI"], ["codex-default"])
        self.assertEqual(grouped["Grok"], ["grok-default"])


class InteractiveTests(unittest.TestCase):
    def test_menu_lists_providers_then_prints_the_pool(self):
        shown = []
        answers = iter(["1,2,3"])
        pool = interactive_provider_selection(
            catalog(), read=lambda prompt: next(answers), write=shown.append)
        self.assertEqual(pool, ["fable", "grok", "opus", "sol"])
        self.assertEqual(shown[0], "Quels fournisseurs Polvito peut-il utiliser pour ce run ?")
        self.assertIn("[1] Claude", shown)
        self.assertIn("    Fable 5.1, Opus 5.5", shown)
        self.assertNotIn("sonnet", " ".join(shown))
        self.assertEqual(shown[-4:], ["Pool autorisé :", "- Claude: Fable 5.1, Opus 5.5",
                                      "- Grok: Grok 4.6 High", "- OpenAI: GPT-5.6 Sol"])

    def test_resolve_selection_asks_for_individual_models(self):
        shown = []
        answers = iter(["9", "1,3"])
        pool = resolve_selection(None, catalog(), interactive=True,
                                 read=lambda prompt: next(answers), write=shown.append)
        self.assertEqual(pool, ["fable", "opus"])
        self.assertEqual(sum(line.startswith("Sélection refusée") for line in shown), 1)
        self.assertIn("Quels profils", shown[0])

    def test_models_argument_keeps_its_exact_historical_behaviour(self):
        forbidden = mock.Mock(side_effect=AssertionError("no menu with --models"))
        self.assertEqual(resolve_selection("sol,opus", catalog(), interactive=True,
                                           read=forbidden), ["sol", "opus"])
        self.assertEqual(resolve_selection("sol,sonnet", catalog(), interactive=False),
                         ["sol", "sonnet"])
        # L'ancien menu par profils reste disponible et inchangé.
        answers = iter(["1,2"])
        self.assertEqual(len(interactive_selection(
            catalog(), read=lambda prompt: next(answers), write=lambda line: None)), 2)

    def test_non_interactive_refusal_mentions_both_options(self):
        with self.assertRaisesRegex(SelectionError, "--models .* ou --providers anthropic"):
            resolve_selection(None, catalog(), interactive=False)


class CommandLineTests(unittest.TestCase):
    def parser(self):
        parser = argparse.ArgumentParser()
        potato._add_pool_arguments(parser, "profils")
        return parser

    def test_providers_option_becomes_the_same_models_value(self):
        with mock.patch.object(potato, "_active_profiles", return_value=catalog()), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            args = self.parser().parse_args(["--providers", "claude,openai"])
        self.assertEqual(args.models, "fable,opus,sol")
        self.assertIn("Pool autorisé", output.getvalue())
        self.assertEqual(self.parser().parse_args(["--models", "a,b"]).models, "a,b")

    def test_models_and_providers_are_mutually_exclusive(self):
        with mock.patch.object(potato, "_active_profiles", return_value=catalog()), \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.parser().parse_args(["--models", "sol,opus", "--providers", "claude"])

    def test_unknown_provider_is_a_clean_usage_error(self):
        with mock.patch.object(potato, "_active_profiles", return_value=catalog()), \
                contextlib.redirect_stderr(io.StringIO()) as errors, \
                self.assertRaises(SystemExit):
            self.parser().parse_args(["--providers", "unknown"])
        self.assertIn("inconnu", errors.getvalue())


class EngineTests(unittest.TestCase):
    def choose(self, pool, key, snapshot, *, task_type=None, role=None):
        inventory = {profile_id: {**value, "id": profile_id}
                     for profile_id, value in catalog().items()}
        return select_profile_for_role(
            inventory, role=key, required_capabilities={"read_workspace"},
            evidence_keys=evidence_keys(key, task_type=task_type, role=role),
            declared_key=key, snapshot=PerformanceSnapshot(snapshot), policy="quality_first",
            constraints={"allowed_profiles": pool}, count=len(inventory))

    def test_quality_first_still_picks_the_best_precise_profile(self):
        pool = parse_providers("claude,openai", catalog())
        snapshot = payload(("opus", "outcome", "reviewer", 2, 18),
                           ("fable", "outcome", "reviewer", 18, 2),
                           ("sol", "outcome", "reviewer", 10, 10))
        decision = self.choose(pool, "review", snapshot)
        self.assertEqual(decision.selected, "fable")

    def test_task_type_outcomes_still_drive_the_choice(self):
        pool = parse_providers("claude,openai", catalog())
        snapshot = payload(("opus", "outcome", "writer/bug_fix", 18, 2),
                           ("opus", "outcome", "writer/feature", 2, 18),
                           ("sol", "outcome", "writer/bug_fix", 2, 18),
                           ("sol", "outcome", "writer/feature", 18, 2))
        self.assertEqual(self.choose(pool, "bug_fix", snapshot, task_type="bug_fix",
                                     role="writer").selected, "opus")
        self.assertEqual(self.choose(pool, "feature", snapshot, task_type="feature",
                                     role="writer").selected, "sol")

    def test_a_profile_outside_the_authorized_providers_is_never_selected(self):
        pool = parse_providers("claude,openai", catalog())
        # Grok est de loin le meilleur, mais son fournisseur n'est pas autorisé.
        snapshot = payload(("grok", "outcome", "reviewer", 20, 0),
                           ("opus", "outcome", "reviewer", 5, 15))
        decision = self.choose(pool, "review", snapshot)
        self.assertNotIn("grok", decision.ranked)
        self.assertIn(("grok", "not_in_allowlist"), [(item[0], item[1].split(":")[0])
                                                for item in decision.excluded])

    def test_judge_stays_independent_of_producers(self):
        pool = parse_providers("claude,openai,grok", catalog())
        plan = plan_roles(pool, catalog(), task_type="architecture", methodology="arena")
        self.assertTrue(set(plan.used) <= set(pool))
        self.assertNotIn(plan.judge, plan.producers)
        self.assertTrue(plan.independent)


if __name__ == "__main__":
    unittest.main()
