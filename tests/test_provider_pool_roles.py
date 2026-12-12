"""D1 (19 oct.) : un pool par fournisseurs écarte seuls les profils incapables du parcours.

Pré-vol du run réel p2-v03 : `--providers anthropic,openai,xai` contenait `claude-writer`
(rédacteur sans `structured_output` validée), et tout le pool était refusé. Désormais,
pour un pool venu d'un choix par fournisseurs, un profil qui ne peut tenir aucun rôle du
parcours est écarté seul, avec son motif, sans capacité accordée ; le lancement est
refusé si les profils restants ne couvrent pas les rôles exigés. Un choix nommé
explicitement suit la même règle. Aucun appel de modèle.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import contextlib
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path

import runner
from model_selection import ProbeResult, SelectionError, plan_roles
from performance import PerformanceSnapshot
from provider_selection import ProvidersArgument

ROOT = Path(__file__).resolve().parent.parent
ALL = ["claude-default", "claude-fable-5-1", "claude-writer", "codex-default", "grok-default"]


def shipped():
    return json.loads(json.dumps(runner.CONFIG["profiles"]))


def plan(pool, *, drop, methodology="bug-fix", task_type="bug_fix"):
    return plan_roles(pool, shipped(), task_type=task_type, methodology=methodology,
                      snapshot=PerformanceSnapshot.empty(), drop_roleless=drop)


class PlanTests(unittest.TestCase):
    def test_a_provider_pool_keeps_its_compatible_profiles(self):
        # Écart initial : SelectionError « claude-writer ne peut tenir aucun rôle ».
        result = plan(ALL, drop=True, methodology="arena", task_type="architecture")
        self.assertNotIn("claude-writer", result.used)
        self.assertIn("claude-writer", result.allowed)
        # Deux modèles Anthropic restent utilisables, rôles choisis par le moteur ; à
        # qualité non mesurée, codex-default (crédits limités, déclaré) passe après.
        self.assertEqual(result.judge, "claude-fable-5-1")
        self.assertIn("claude-default", result.producers)
        self.assertEqual(result.synthesizer, "claude-default")
        [excluded] = result.trace["excluded_from_method"]
        self.assertIn("claude-writer", excluded)
        self.assertIn("structured_output (untested)", excluded)
        self.assertTrue(any(line.startswith("Exclu de ce parcours : claude-writer")
                            for line in result.explanation))

    def test_an_explicit_choice_keeps_the_compatible_profiles(self):
        result = plan(ALL, drop=False, methodology="arena", task_type="architecture")
        self.assertNotIn("claude-writer", result.used)
        self.assertIn("claude-writer", result.allowed)
        self.assertTrue(any("claude-writer" in line for line in result.explanation))

    def test_no_capability_is_ever_granted(self):
        for methodology, task_type in (("bug-fix", "bug_fix"), ("arena", "architecture"),
                                       ("how", "investigation")):
            with self.subTest(methodology=methodology):
                result = plan(ALL, drop=True, methodology=methodology, task_type=task_type)
                if methodology == "bug-fix":
                    # Rédacteur seulement : ses capacités d'écriture sont validées, et
                    # à qualité non mesurée il passe devant les crédits Codex limités.
                    self.assertEqual(result.as_assignment()["writer"], "claude-writer")
                    self.assertNotIn("claude-writer", (*result.producers, result.judge,
                                                       result.verifier))
                    continue
                self.assertNotIn("claude-writer", result.used)

    def test_too_few_compatible_profiles_refuse_with_the_reason(self):
        with self.assertRaises(SelectionError) as refused:
            plan(["claude-writer", "codex-default"], drop=True,
                 methodology="arena", task_type="architecture")
        self.assertIn("après exclusion de claude-writer", str(refused.exception))
        self.assertIn("il reste 1 profil", str(refused.exception))

    def test_a_missing_mandatory_role_still_refuses(self):
        # Sans rédacteur autorisé, les deux autres profils ne gagnent aucun droit d'écriture.
        with self.assertRaises(SelectionError) as refused:
            plan(["claude-default", "claude-fable-5-1"], drop=True)
        self.assertIn("write_code", str(refused.exception))


class LaunchTests(unittest.TestCase):
    """Chemin réel de la CLI, contrôles de connexion simulés."""

    def choose(self, models):
        spec = importlib.util.spec_from_file_location("potato_cli_providers", ROOT / "potato.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module._PROFILE_OVERRIDE = {key: {**value, "id": key} for key, value in shipped().items()}
        probed = []

        def probe(item, **options):
            probed.append(item["id"])
            return ProbeResult(item["id"], item["adapter"], item["model"], (item["model"],),
                               True, "ok", None)

        with tempfile.TemporaryDirectory() as runtime, \
                contextlib.redirect_stdout(io.StringIO()) as output, \
                contextlib.redirect_stderr(io.StringIO()) as errors:
            try:
                choice = module._select_verify_and_plan(
                    [("arena", "architecture")], models, str(ROOT), runtime, interactive=False,
                    probe=probe)
            except SystemExit as stop:
                return None, probed, output.getvalue() + errors.getvalue(), stop.code
        return choice, probed, output.getvalue(), None

    def test_providers_launch_without_the_incompatible_profile(self):
        choice, probed, output, code = self.choose(ProvidersArgument(",".join(ALL)))
        self.assertIsNone(code, output)
        self.assertNotIn("claude-writer", probed)  # ni vérifié ni appelé
        self.assertNotIn("claude-writer", choice.selection)
        self.assertIn("Exclu de ce parcours : claude-writer", output)

    def test_the_same_profiles_named_explicitly_launch_without_the_incompatible_one(self):
        choice, probed, output, code = self.choose(",".join(ALL))
        self.assertIsNone(code, output)
        self.assertNotIn("claude-writer", probed)
        self.assertNotIn("claude-writer", choice.selection)
        self.assertIn("claude-writer", choice.allowed)
        self.assertIn("Exclu de ce parcours : claude-writer", output)


if __name__ == "__main__":
    unittest.main()
