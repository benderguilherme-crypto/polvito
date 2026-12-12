"""Indépendance de la vérification : identité des auteurs et du vérificateur, fermée
par défaut (alertes de sécurité du 27 oct. sur `cli-default` et les auteurs)."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import unittest
from types import SimpleNamespace

from task_selection import author_identities, served_identity_models

PROFILES = {
    "claude-writer": {"model": "claude-opus-5-5"},
    "codex-default": {"model": "gpt-5.6-sol"},
    "unnamed": {"model": "cli-default"},
}


def task(task_id, kind="writer", profile=None):
    return SimpleNamespace(id=task_id, kind=kind,
                           metadata={"profile": profile} if profile else {})


def artifact(task_id, **metadata):
    return SimpleNamespace(task_id=task_id, metadata=metadata)


class AuthorIdentityTests(unittest.TestCase):
    def test_a_writer_artifact_without_model_is_identified_by_its_profile(self):
        # L'artefact d'un rédacteur n'enregistre que son profil et les modèles servis :
        # sans modèle servi déclaré, il n'avait aucune identité et passait le contrôle.
        _, models, unknown = author_identities(
            [task("w")], [artifact("w", profile_id="claude-writer", observed_models=[])],
            PROFILES)
        self.assertEqual(models, {"claude-opus-5-5"})
        self.assertFalse(unknown)

    def test_an_author_without_artifact_keeps_its_declared_profile(self):
        profiles, models, unknown = author_identities(
            [task("w", profile="codex-default")], [], PROFILES)
        self.assertEqual(profiles, {"codex-default"})
        self.assertEqual(models, {"gpt-5.6-sol"})
        self.assertFalse(unknown)

    def test_an_unnamed_model_without_served_model_is_unknown(self):
        _, models, unknown = author_identities(
            [task("w", profile="unnamed")], [artifact("w", profile_id="unnamed")], PROFILES)
        self.assertEqual(models, set())
        self.assertTrue(unknown)

    def test_an_artifact_without_any_profile_is_unknown(self):
        self.assertTrue(author_identities([task("w")], [artifact("w")], PROFILES)[2])

    def test_a_served_model_identifies_an_unnamed_profile(self):
        _, models, unknown = author_identities(
            [task("w", profile="unnamed")],
            [artifact("w", profile_id="unnamed", observed_models=["Claude-Opus-5-5"])], PROFILES)
        self.assertEqual(models, {"claude-opus-5-5"})
        self.assertFalse(unknown)

    def test_non_model_steps_and_idle_authors_are_not_identities(self):
        _, models, unknown = author_identities(
            [task("v", kind="verify"), task("idle", kind="review")],
            [artifact("v")], PROFILES)
        self.assertEqual(models, set())
        self.assertFalse(unknown)


class ServedIdentityTests(unittest.TestCase):
    def test_cli_default_without_served_model_names_nothing(self):
        # Le contrôle refuse alors la vérification : rien ne prouve l'indépendance.
        self.assertEqual(served_identity_models("cli-default", []), set())

    def test_requested_and_served_models_both_count(self):
        self.assertEqual(served_identity_models("cli-default", ["GPT-5.6-Sol"]), {"gpt-5.6-sol"})
        self.assertEqual(served_identity_models("claude-opus-5-5", ["claude-opus-5-5"]),
                         {"claude-opus-5-5"})


if __name__ == "__main__":
    unittest.main()
