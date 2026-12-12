"""Le lancement réel doit refuser ou accepter exactement ce que le pré-vol a compilé.

Validation de robustesse (17 oct.) : deux Arena forcées sur des audits ont échoué au
lancement alors que le pré-vol les avait compilées :
- un audit est devenu le type « review » (intention d'évaluation), que la méthodologie
  `arena` n'accepte pas au catalogue : ProgramCoordinator.start refusait le programme
  après les contrôles de connexion et un appel au planner ;
- avec un budget de planification à 0, le planner du routeur levait BudgetRefused, non
  rattrapé, après les contrôles de connexion ; le pré-vol (sans planner) passait.
Les demandes ci-dessous sont écrites pour ces tests ; aucune ne vient de l'évaluation.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import contextlib
import copy
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import potato
from governor import BudgetRefused, ConcurrencyLimitReached
from methodology import METHODOLOGY_TASK_TYPES, MethodologyCatalog
from routing import IntelligenceRouter
from supermode import SuperMode

try:
    from supermode import methodology_accepts
except ImportError:  # code antérieur au correctif : même règle, lue au catalogue
    def methodology_accepts(catalog, methodology, task_type):
        accepted = set(catalog.resolve(methodology).compatible_task_types)
        return "all" in accepted or task_type in accepted

ROOT = Path(__file__).resolve().parents[1]

READONLY_REQUESTS = (
    "Avant la reprise du module de paie, fais-en un audit complet : sécurité, justesse "
    "des calculs par rapport au README, performance et qualité des tests. Le code ne doit "
    "pas être modifié. Rends des constats vérifiables avec fichier et fonction.",
    "Fais une revue complète du paquet billing par rapport à son contrat. Lecture seule.",
    "Analyse pourquoi le rapport mensuel arrive parfois en double. Ne modifie aucun code.",
    "Explique comment le cache des sessions est invalidé.",
    "Examine le module d'export : erreurs d'arrondi et cas limites. Sans modifier le code.",
)


def catalog():
    return MethodologyCatalog(ROOT)


class ExplicitArenaTaskTypeTests(unittest.TestCase):
    def test_a_forced_arena_on_a_readonly_request_has_a_type_the_catalog_accepts(self):
        for request in READONLY_REQUESTS:
            with self.subTest(request=request[:40]):
                plan = SuperMode(catalog()).plan(request, explicit_methodology="arena")
                self.assertEqual(plan.state, "ready")
                self.assertTrue(methodology_accepts(catalog(), plan.selected_methodology,
                                                    plan.task_type), plan.task_type)

    def test_the_natural_decision_of_an_audit_stays_an_interrogate_review(self):
        plan = SuperMode(catalog()).plan(READONLY_REQUESTS[0])
        self.assertEqual((plan.selected_methodology, plan.task_type), ("interrogate", "review"))

    def test_every_natural_decision_is_accepted_by_its_methodology(self):
        requests = (*READONLY_REQUESTS, "corrige ce bug : total() arrondit mal les négatifs",
                    "Ajoute une fonction slugify(text) dans textkit/slug.py.")
        for request in requests:
            for explicit in (None, "arena"):
                plan = SuperMode(catalog()).plan(request, explicit_methodology=explicit)
                if plan.state != "ready":
                    continue
                with self.subTest(request=request[:30], explicit=explicit):
                    self.assertTrue(methodology_accepts(
                        catalog(), plan.selected_methodology, plan.task_type))

    def test_default_task_types_agree_with_the_catalog(self):
        cat = catalog()
        disagree = []
        for methodology, task_type in METHODOLOGY_TASK_TYPES.items():
            try:
                entry = cat.resolve(methodology)
            except Exception:  # noqa: BLE001 — absente du catalogue : hors de cette règle
                continue
            if entry.execution_mode in {"catalogued/not_implemented_runtime",
                                        "native_superseded", "native_entrypoint_only",
                                        "composable_component"}:
                continue
            if not methodology_accepts(cat, methodology, task_type):
                disagree.append((methodology, task_type, entry.compatible_task_types))
        self.assertEqual(disagree, [])


class RefusedBeforeAnyConnectionCheckTests(unittest.TestCase):
    def test_an_incompatible_type_is_refused_before_probes(self):
        probed = []
        original = SuperMode._task_type

        def incompatible_for_arena(self, selected, objective):
            return "runtime_forensics" if selected == "arena" else original(self, selected, objective)

        with mock.patch.object(SuperMode, "_task_type", incompatible_for_arena), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(potato.PotatoRoutingError) as caught:
                potato._prepare_models(
                    READONLY_REQUESTS[1], "arena", "codex-default,grok-default,claude-default",
                    ".", None, interactive=False, verify=True,
                    probe=lambda *a, **k: probed.append(a))
        self.assertEqual(caught.exception.code, "methodology_task_type_incompatible")
        self.assertEqual(probed, [])


class CompiledProgramModelAdmissionTests(unittest.TestCase):
    REQUEST = "corrige ce bug : total() arrondit mal les nombres négatifs"

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.workspace = root / "project"
        self.runtime = root / "runtime"
        (self.workspace / ".potato").mkdir(parents=True)
        (self.workspace / "app.py").write_text("def total(value):\n    return value\n")
        approval = {
            "version": potato.PROJECT_VERIFICATION_VERSION,
            "recipes": [{
                "id": "tests", "command": ["python3", "-m", "unittest"],
                "expect": "success", "required": True,
            }],
            "acceptance_reference": [],
            "change_scope": ["**"],
        }
        (self.workspace / ".potato" / "verification.json").write_text(
            json.dumps(approval) + "\n")
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.workspace,
                       check=True)
        subprocess.run(["git", "config", "user.email", "potato@example.test"],
                       cwd=self.workspace, check=True)
        subprocess.run(["git", "config", "user.name", "Potato Tests"],
                       cwd=self.workspace, check=True)
        subprocess.run(["git", "add", "."], cwd=self.workspace, check=True)
        subprocess.run(["git", "commit", "-qm", "fixture"], cwd=self.workspace,
                       check=True)

    def preflight(self, *extra):
        arguments = [self.REQUEST, "--workspace", str(self.workspace),
                     "--runtime-root", str(self.runtime), *extra]
        return potato.preflight_method(
            "bug-fix", self.REQUEST, workspace=self.workspace,
            runtime_root=self.runtime, models=None, raw_arguments=arguments)

    def test_no_explicit_models_is_refused_before_any_probe(self):
        probed = []
        with mock.patch.object(potato, "_interactive_terminal", return_value=False), \
                mock.patch.object(potato, "_probe_profiles",
                                  side_effect=lambda *a, **k: probed.append((a, k))):
            result = self.preflight()
            with self.assertRaises(potato.ModelChoiceRefused) as launch:
                potato._guard_program_spec(
                    {"tasks": [
                        {"id": "write", "kind": "agent_readonly"},
                        {"id": "review", "kind": "agent_readonly"},
                    ]}, source="bug-fix", interactive=False,
                    probe=lambda *a, **k: probed.append((a, k)))
        self.assertEqual(result["status"], "refused", result)
        self.assertIn("sans choix explicite", result["reason"])
        self.assertIn("--models", result["reason"])
        self.assertEqual(launch.exception.code, "explicit_models_required")
        self.assertEqual(probed, [])

    def test_explicit_models_still_compile(self):
        with mock.patch.object(potato, "_interactive_terminal", return_value=False):
            result = self.preflight("--models", "codex-default,grok-default")
        self.assertEqual(result["status"], "compiled", result)
        self.assertGreaterEqual(result["model_tasks"], 2)

    def test_one_capable_profile_still_compiles_without_a_choice(self):
        only_codex = {"codex-default": copy.deepcopy(
            potato.CONFIG["profiles"]["codex-default"])}
        with mock.patch.object(potato, "_PROFILE_OVERRIDE", only_codex), \
                mock.patch.object(potato, "_interactive_terminal", return_value=False):
            result = self.preflight()
        self.assertEqual(result["status"], "compiled", result)
        self.assertGreaterEqual(result["model_tasks"], 2)


class UnfundedPlannerTests(unittest.TestCase):
    class Refusing:
        def __init__(self, error):
            self.error, self.calls = error, 0

        def propose(self, request, context):
            self.calls += 1
            raise self.error

    def profiles(self):
        return copy.deepcopy(potato.CONFIG["profiles"])

    def routed(self):
        """Texte que `potato arena` donne au routeur (préfixe de topologie compris) :
        les règles ne le classent pas, le planner est consulté."""
        request = potato.MODERN_METHOD_COMMANDS["arena"][1] + READONLY_REQUESTS[0]
        import routing
        self.assertIsNone(routing._rule_dimensions(request))
        return request

    def test_an_unfunded_planner_is_unavailable_like_in_the_preflight(self):
        request = self.routed()
        planner = self.Refusing(BudgetRefused("candidate cannot be funded"))
        router = IntelligenceRouter(self.profiles(), planner=planner)
        with contextlib.redirect_stdout(io.StringIO()):
            with_refusal = potato._route_with_available_planner(router, request, ".")
        self.assertEqual(planner.calls, 1)
        self.assertIs(router.planner, planner)  # rendu après le routage
        without_planner = IntelligenceRouter(self.profiles()).plan(request, workspace=".")
        self.assertEqual(with_refusal.task_type, without_planner.task_type)
        self.assertEqual(with_refusal.topology, without_planner.topology)

    def test_a_full_pool_is_not_mistaken_for_an_unavailable_planner(self):
        router = IntelligenceRouter(self.profiles(),
                                    planner=self.Refusing(ConcurrencyLimitReached("pool full")))
        with self.assertRaises(ConcurrencyLimitReached):
            potato._route_with_available_planner(router, self.routed(), ".")


if __name__ == "__main__":
    unittest.main()


class TestsAsDeliverableTests(unittest.TestCase):
    """`tdd` seulement quand des tests sont l'objet du verbe (règle annoncée par 8b2fdcf)."""

    def test_a_repair_citing_a_contract_and_the_project_tests_stays_a_bug_fix(self):
        request = ("corrige ce bug : remise(total, 10) renvoie un montant négatif. Le README dit "
                   "qu'une remise n'ajoute aucun centime et ne compte jamais deux fois la même "
                   "ligne. Corrige billing.py, ne modifie aucun autre fichier, et vérifie avec "
                   "les tests du projet.")
        plan = SuperMode(catalog()).plan(request)
        self.assertEqual((plan.state, plan.selected_methodology), ("ready", "bug-fix"))

    def test_tests_as_the_object_of_the_verb_are_still_tdd(self):
        for request in ("Ajoute des tests unitaires pour textkit/slug.py.",
                        "Écris les tests manquants du module billing."):
            with self.subTest(request=request):
                self.assertEqual(SuperMode(catalog()).plan(request).selected_methodology, "tdd")
