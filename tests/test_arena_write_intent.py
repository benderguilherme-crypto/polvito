"""Régression : `potato arena` ne doit pas effacer l'intention d'écriture.

Le choix explicite `arena` fixe la topologie de travail. La nature de la
tâche (task_type, write_intent) reste celle de la demande : une demande
d'écriture passe par le writer arena existant, une comparaison reste readonly.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import io
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import potato
from catalog import Catalog
from methodology import MethodologyCatalog
from playbooks import compile as compile_methodology
from routing import IntelligenceRouter
from supermode import SuperMode


ROOT = Path(__file__).resolve().parent.parent

FEATURE = "Implémente cette fonctionnalité d'export CSV"
BUG_FIX = "Corrige ce bug de parsing des dates"
ARCHITECTURE = "Compare deux architectures pour le cache"
# Demande réelle (anonymisée) qui a révélé le bug (task_type architecture, writer null).
REAL_REQUEST = (
    "Implémente uniquement un parser générique ONE Draft/Final pour TW dans "
    "ACME BL, sans commit/push/deploy, avec tests synthétiques, sans toucher "
    "au comportement BL existant ; inspecte d’abord le repo puis arrête après "
    "implémentation + tests + review du diff."
)


def profile(name, family):
    return {
        "id": name,
        "adapter": "codex",
        "model": name,
        "family": family,
        "auth_ref": "local",
        "options": {"available": True, "qualifications": {"general": 1.0}},
        "capabilities": {
            "read_workspace": "validated",
            "write_isolated_workspace": "validated",
            "execute_commands": "validated",
            "structured_output": "validated",
            "write_code": "validated",
            "review": "validated",
            "judge": "validated",
        },
    }


def arena_profiles():
    return {
        name: profile(name, family)
        for name, family in (("alpha", "fa"), ("beta", "fb"), ("gamma", "fc"))
    }


class ExplicitArenaDecisionTests(unittest.TestCase):
    """Chemin de décision réel : SuperMode.plan avec arena explicite."""

    def setUp(self):
        self.supermode = SuperMode(MethodologyCatalog(ROOT))

    def plan(self, request):
        return self.supermode.plan(
            request, explicit_methodology="arena", selection_source="explicit",
        )

    def assert_arena_topology(self, decision):
        self.assertEqual(decision.state, "ready")
        self.assertEqual(decision.topology_proposed, "arena")
        self.assertIn("arena", decision.applicable_skills)
        self.assertIn("operator explicitly selected arena", decision.decision_reasons)

    def test_feature_request_keeps_write_intent_under_arena(self):
        decision = self.plan(FEATURE)
        self.assert_arena_topology(decision)
        self.assertEqual(decision.selected_methodology, "feature")
        self.assertEqual(decision.task_type, "feature")
        self.assertTrue(decision.write_intent)

    def test_bug_fix_request_keeps_write_intent_under_arena(self):
        decision = self.plan(BUG_FIX)
        self.assert_arena_topology(decision)
        self.assertEqual(decision.selected_methodology, "bug-fix")
        self.assertEqual(decision.task_type, "bug_fix")
        self.assertTrue(decision.write_intent)

    def test_refactoring_request_keeps_write_intent_under_arena(self):
        decision = self.plan("Refactorise le module de parsing")
        self.assert_arena_topology(decision)
        self.assertEqual(decision.task_type, "refactoring")
        self.assertTrue(decision.write_intent)

    def test_architecture_comparison_stays_readonly_arena(self):
        decision = self.plan(ARCHITECTURE)
        self.assert_arena_topology(decision)
        self.assertEqual(decision.selected_methodology, "arena")
        self.assertEqual(decision.task_type, "architecture")
        self.assertFalse(decision.write_intent)

    def test_real_french_request_is_recognized_as_write_intent(self):
        decision = self.plan(REAL_REQUEST)
        self.assert_arena_topology(decision)
        self.assertEqual(decision.task_type, "feature")
        self.assertTrue(decision.write_intent)

    def test_write_intent_wins_over_secondary_explanation(self):
        for request, method, task_type in (
            ("Implémente l'export CSV puis explique comment ça fonctionne",
             "feature", "feature"),
            ("Corrige ce bug et explique pourquoi il arrivait", "bug-fix", "bug_fix"),
            ("Refactorise le parser puis explique comment il fonctionne",
             "refactoring", "refactoring"),
        ):
            with self.subTest(request=request):
                decision = self.plan(request)
                self.assert_arena_topology(decision)
                self.assertEqual(decision.selected_methodology, method)
                self.assertEqual(decision.task_type, task_type)
                self.assertTrue(decision.write_intent)

    def test_explanatory_intent_alone_keeps_arena_readonly(self):
        for request in (
            "Explique comment fonctionne le cache",
            "explique comment implémenter le cache",
            "explain how to implement the cache",
            "pourquoi le fix échoue-t-il",
        ):
            with self.subTest(request=request):
                decision = self.plan(request)
                self.assertEqual(decision.selected_methodology, "arena")
                self.assertEqual(decision.topology_proposed, "arena")
                self.assertFalse(decision.write_intent)

    def test_conflicting_write_intents_with_explanation_stay_ambiguous(self):
        decision = self.plan("corrige le bug et refactorise le module puis explique pourquoi")
        self.assertEqual(decision.state, "ambiguous")
        self.assertFalse(decision.write_intent)

    def test_conflicting_write_intents_require_clarification(self):
        # Ni readonly silencieux, ni choix arbitraire d'un writer.
        decision = self.plan("corrige le bug et refactorise le module")
        self.assertEqual(decision.state, "ambiguous")
        self.assertIsNone(decision.selected_methodology)
        self.assertFalse(decision.write_intent)

    def test_explicit_writer_methodologies_are_unchanged(self):
        for method, task_type in (
            ("bug-fix", "bug_fix"), ("feature", "feature"),
            ("refactoring", "refactoring"),
        ):
            with self.subTest(method=method):
                decision = self.supermode.plan(
                    "compare deux approches", explicit_methodology=method,
                    selection_source="explicit",
                )
                self.assertEqual(decision.selected_methodology, method)
                self.assertEqual(decision.task_type, task_type)
                self.assertTrue(decision.write_intent)


class ArenaCommandRoutingTests(unittest.TestCase):
    """De la commande `potato arena` jusqu'au plan appliqué par le routeur."""

    def run_arena_command(self, request):
        """Exécute `potato arena` en plan seul, avec le vrai routeur."""
        router = IntelligenceRouter(arena_profiles())
        real = potato.run_natural_request
        captured = {}

        def plan_only(*args, **kwargs):
            captured.update(kwargs)
            # Le garde multi-modèles est couvert ailleurs : ici, seul le plan
            # issu de la commande compte.
            kwargs.update(plan_only=True, router_engine=router,
                          require_explicit_models=False)
            return real(*args, **kwargs)

        with tempfile.TemporaryDirectory() as runtime, \
                mock.patch.dict(os.environ, {"POTATO_RUNTIME_ROOT": runtime}), \
                mock.patch.object(potato, "_prepare_models", return_value=None), \
                mock.patch.object(potato, "run_natural_request", side_effect=plan_only), \
                redirect_stdout(io.StringIO()):
            plan = potato.run_named_methodology_command(
                "arena", [request, "--workspace", str(ROOT)],
            )
        return plan, captured

    def test_feature_through_arena_command_gets_a_writer_arena(self):
        plan, captured = self.run_arena_command(FEATURE)
        self.assertEqual(captured["methodology_override"], "arena")
        # Le préfixe de routage ne réinterprète plus la tâche en architecture.
        self.assertNotIn("architecture", captured["routing_request"])
        self.assertEqual(plan.task_type, "feature")
        self.assertTrue(plan.needs_write)
        self.assertIsNotNone(plan.team.writer)
        self.assertIn("write_code", plan.capabilities)
        self.assertEqual(plan.topology, "arena")
        self.assertIn("arena", plan.playbooks)

    def test_real_request_through_arena_command_gets_a_writer(self):
        plan, _ = self.run_arena_command(REAL_REQUEST)
        self.assertEqual(plan.task_type, "feature")
        self.assertTrue(plan.needs_write)
        self.assertIsNotNone(plan.team.writer)
        self.assertEqual(plan.topology, "arena")

    def test_bug_fix_through_arena_command_gets_a_writer_arena(self):
        plan, _ = self.run_arena_command(BUG_FIX)
        self.assertEqual(plan.task_type, "bug_fix")
        self.assertTrue(plan.needs_write)
        self.assertIsNotNone(plan.team.writer)
        self.assertEqual(plan.topology, "arena")

    def test_architecture_through_arena_command_stays_readonly(self):
        plan, _ = self.run_arena_command(ARCHITECTURE)
        self.assertEqual(plan.task_type, "architecture")
        self.assertFalse(plan.needs_write)
        self.assertIsNone(plan.team.writer)
        self.assertNotIn("write_code", plan.capabilities)
        self.assertEqual(plan.topology, "arena")

    def test_feature_decision_compiles_to_the_existing_writer_arena(self):
        plan, _ = self.run_arena_command(FEATURE)
        catalog = MethodologyCatalog(ROOT)
        # Même replanification que run_natural_request avant compilation.
        decision = SuperMode(catalog).plan(
            FEATURE, explicit_methodology="arena", selection_source="explicit",
            topology_hint=plan.topology,
        )
        compiled = compile_methodology(
            decision.selected_methodology,
            catalog=Catalog(ROOT),
            methodology_catalog=catalog,
            decision_plan=decision.as_dict(),
            request=FEATURE,
            repository_path=str(ROOT),
            base_commit=subprocess.run(
                ["git", "-C", str(ROOT), "rev-parse", "HEAD"],
                check=True, capture_output=True, text=True,
            ).stdout.strip(),
            recipes=[{"id": "check", "command": ["true"], "expect": "success"}],
            profile_id=plan.team.writer,
            routing_plan=plan.as_dict(),
            selection_source="explicit",
        )
        spec = compiled.program_spec
        roles = [(task.get("multi_agent") or {}).get("role") for task in spec["tasks"]]
        self.assertEqual(spec["methodology_binding"]["execution_role"], "writer")
        self.assertEqual(spec["multi_agent_topology"]["kind"], "governed-writer-arena")
        self.assertEqual(roles.count("arena_candidate"), 2)
        self.assertIn("arena_judge", roles)
        self.assertIn("arena_writer", roles)


def setUpModule():
    # Le vrai cache Codex de Potato n'est jamais lu : la découverte hors ligne
    # voit ici un cache absent (chemin impossible à créer), sous-processus compris.
    from unittest import mock
    global _CODEX_CACHE_ISOLATION
    _CODEX_CACHE_ISOLATION = mock.patch.dict(
        "os.environ", {"POTATO_CODEX_MODELS_CACHE": "/dev/null.potato-tests-absent"})
    _CODEX_CACHE_ISOLATION.start()


def tearDownModule():
    _CODEX_CACHE_ISOLATION.stop()


if __name__ == "__main__":
    unittest.main()
