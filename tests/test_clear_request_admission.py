"""Demandes claires admises, demandes réellement ambiguës toujours bloquées (après W3).

W3 (22 oct.) : trois demandes claires refusées « ambiguous » avant tout travail. Un audit
sans le mot « audit » (« vérifie chaque règle du README. Aucune modification du code : un
rapport … ») et une demande de performance (« trop lente … vérifie avec les tests ») : les
tests et le README cités comme sujet comptaient comme deux livrables concurrents.

Décision B (22 oct.) : un ordre d'améliorer la performance est une correction de code
(parcours writer existant), approuvable seulement sur une recette déclarée
`proves: performance` ; un diagnostic reste en lecture seule.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import io
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

import potato
from catalog import Catalog
from methodology import MethodologyCatalog
from playbooks import compile as compile_methodology
from program import ProgramCoordinator
from store import SQLiteStore
from supermode import SuperMode
from tests.test_supermode import profile, source_repo


ROOT = Path(__file__).resolve().parent.parent
WRITE_CAPABILITIES = {"write_code", "write_isolated_workspace", "execute_commands"}

# Formulations des tâches refusées (I1, I3, W1), puis des formulations nouvelles.
AUDITS = (
    "throttle limite le nombre de requêtes par clé d'API de notre service. Avant de "
    "l'activer en production, vérifie chaque règle du README, y compris la solidité des "
    "tests. Aucune modification du code : un rapport qui liste les vrais problèmes "
    "(fichier, fonction, preuve) et sépare ce qui est conforme, règle par règle.",
    "session-kit gère les connexions de notre application web. Avant un test d'intrusion "
    "externe, vérifie chaque règle du README. Aucune modification du code : un rapport qui "
    "liste les vrais problèmes (fichier, fonction, preuve) et sépare ce qui est conforme.",
    "Contrôle chaque exigence de SPEC.md dans le module de paiement, tests compris. Aucune "
    "modification de code : remets un rapport des écarts avec preuves.",
    "Vérifie que la gestion des mots de passe respecte la documentation de sécurité, sans "
    "rien modifier, et donne-moi un rapport.",
    "Check every rule in the README against the implementation, including test quality. "
    "No code changes: a report listing the real problems with file and function.",
    "Read-only: verify the cache invalidation rules described in the docs and list your "
    "findings.",
    "Optimise la requête, aucune modification du code : un rapport des lenteurs.",
)
PERFORMANCE_CHANGES = (
    "La déduplication des contacts de crmlite est devenue trop lente : `python3 bench.py` "
    "dépasse largement l'objectif du README. Rends-la conforme à cet objectif sans changer "
    "son résultat, sans modifier bench.py, les données ni les tests existants. Montre le "
    "temps mesuré avant et après, et vérifie avec les tests du projet.",
    "Corrige la lenteur de cet export.",
    "Optimise cette fonction pour atteindre l'objectif de performance indiqué dans le "
    "README.",
    "Accélère le calcul des totaux puis vérifie avec les tests du projet.",
    "Réduis le temps de réponse de /search sans changer ses résultats.",
    "Speed up the CSV import; the project tests must pass.",
    "Can you make the parser faster? Check with the tests.",
    "Reduce the latency of the checkout endpoint below the target in the README.",
)
DIAGNOSES = (
    "Analyse pourquoi cet export est lent.",
    "Pourquoi la recherche est-elle devenue lente ?",
    "Diagnostique la latence de l'API.",
    "Mesure la lenteur de l'export, ne change rien.",
    "Make a report on the slow export.",
    "Explain why the import got slower.",
    # Une question d'évaluation sous interdiction explicite d'écrire : une lecture seule.
    "Par rapport aux tests, le README est-il à jour ? Aucune modification du code.",
)
STILL_AMBIGUOUS = (
    "vérifie les tests et le README",
    "vérifie avec les tests du projet",
    "Vérifie chaque règle du README et la solidité des tests.",
    "Un rapport sur les tests et la documentation.",
    "Rends la fonction conforme au README sans modifier les tests existants, et fais un "
    "rapport.",
    "le bug rend l'export lent",
    "the bug makes the export slow",
    "corrige le bug et ajoute une nouvelle fonctionnalité indépendante, aucune "
    "modification du code des tests, puis un rapport",
    "optimise la requête et ajoute une nouvelle fonctionnalité indépendante",
)
TESTS = {"id": "tests", "command": ["python3", "-m", "unittest"], "expect": "success"}
BENCH = {"id": "bench", "command": ["python3", "check_bench.py"], "expect": "success",
         "proves": "performance"}


def git(*args):
    return subprocess.run(["git", "-C", str(ROOT), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def performance_required(decision):
    return decision.write_intent and potato.performance_proof_required(
        decision.normalized_objective, decision.selected_methodology)


class ClearRequestAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.catalog = MethodologyCatalog(ROOT)
        self.supermode = SuperMode(self.catalog)

    def test_report_under_a_global_no_change_constraint_is_a_readonly_audit(self):
        for request in AUDITS:
            with self.subTest(request=request[:50]):
                decision = self.supermode.plan(request)
                self.assertEqual(decision.selected_methodology, "interrogate")
                self.assertEqual(decision.task_type, "review")
                self.assertEqual(decision.ambiguity_state, "resolved")
                self.assertFalse(decision.write_intent)
                self.assertEqual(self.catalog.resolve("interrogate").execution_role,
                                 "readonly")

    def test_an_ordered_performance_change_writes_and_requires_a_performance_proof(self):
        for request in PERFORMANCE_CHANGES:
            with self.subTest(request=request[:50]):
                decision = self.supermode.plan(request)
                self.assertEqual(decision.selected_methodology, "bug-fix")
                self.assertEqual(decision.ambiguity_state, "resolved")
                self.assertTrue(decision.write_intent)
                self.assertTrue(performance_required(decision))

    def test_a_diagnosis_never_gets_write_authority(self):
        for request in DIAGNOSES:
            with self.subTest(request=request):
                decision = self.supermode.plan(request)
                self.assertFalse(decision.write_intent)
                self.assertIsNotNone(decision.selected_methodology)
                self.assertEqual(
                    self.catalog.resolve(decision.selected_methodology).execution_role,
                    "readonly")
                self.assertFalse(performance_required(decision))

    def test_genuine_ambiguities_stay_blocked(self):
        for request in STILL_AMBIGUOUS:
            with self.subTest(request=request):
                decision = self.supermode.plan(request)
                self.assertEqual(decision.state, "ambiguous")
                self.assertIsNone(decision.selected_methodology)
                self.assertFalse(decision.write_intent)

    def test_a_bug_fix_mentioning_slowness_stays_a_plain_bug_fix(self):
        for request in ("Corrige le bug d'arrondi de l'export, qui est lent.",
                        "Fix the crash in the slow report generator."):
            with self.subTest(request=request):
                decision = self.supermode.plan(request)
                self.assertEqual(decision.selected_methodology, "bug-fix")
                self.assertEqual(decision.ambiguity_state, "resolved")
                # La lenteur n'est pas l'objet de la correction : pas de preuve exigée.
                self.assertFalse(performance_required(decision))

    def test_an_ordered_write_is_never_turned_into_an_audit(self):
        cases = {
            "Ajoute des tests unitaires. Aucune modification du code existant ; un rapport "
            "à la fin.": "tdd",
            "Corrige le bug de cache sans rien modifier d'autre et fais un rapport.": "bug-fix",
            "Fix the parser bug, no code changes elsewhere, and report.": "bug-fix",
        }
        for request, expected in cases.items():
            with self.subTest(request=request):
                self.assertEqual(self.supermode.plan(request).selected_methodology, expected)

    def test_a_named_file_constraint_does_not_make_a_write_readonly(self):
        decision = self.supermode.plan(
            "Rends l'export conforme au README sans modifier bench.py et fais un rapport.")
        self.assertNotEqual(decision.selected_methodology, "interrogate")

    def test_tests_or_docs_as_the_object_still_select_their_methodology(self):
        cases = {
            "ajoute un test de régression pour le parseur lent": "tdd",
            "mets à jour la documentation de la fonction lente": "technical-writing",
        }
        for request, expected in cases.items():
            with self.subTest(request=request):
                self.assertEqual(self.supermode.plan(request).selected_methodology, expected)

    def test_explicit_methodologies_keep_their_own_routes(self):
        self.assertEqual(self.supermode.plan("hillclimb ce benchmark").selected_methodology,
                         "hillclimb")
        explicit = self.supermode.plan("optimise cette requête",
                                       explicit_methodology="bug-fix",
                                       selection_source="explicit")
        self.assertTrue(performance_required(explicit))

    def test_admitted_audit_compiles_without_any_write_capability(self):
        request = AUDITS[0]
        decision = self.supermode.plan(request)
        compiled = compile_methodology(
            "interrogate", catalog=Catalog(ROOT), methodology_catalog=self.catalog,
            decision_plan=decision.as_dict(), request=request,
            repository_path=str(ROOT), base_commit=git("rev-parse", "HEAD"),
        )
        for task in compiled.program_spec["tasks"]:
            self.assertFalse(WRITE_CAPABILITIES.intersection(
                task.get("required_capabilities", ())), task.get("id"))


class PerformanceVerificationTests(unittest.TestCase):
    def setUp(self):
        self.supermode = SuperMode(MethodologyCatalog(ROOT))

    def test_functional_tests_alone_never_admit_a_performance_change(self):
        decision = self.supermode.plan(PERFORMANCE_CHANGES[0])
        refused = potato._performance_verification(
            decision.normalized_objective, decision.selected_methodology, [TESTS])
        self.assertEqual(refused["status"], "refused")
        self.assertEqual(refused["code"], "performance_verification_absent")
        optional = {**BENCH, "required": False}
        self.assertIsNotNone(potato._performance_verification(
            decision.normalized_objective, decision.selected_methodology, [TESTS, optional]))

    def test_a_required_performance_recipe_admits_it(self):
        decision = self.supermode.plan(PERFORMANCE_CHANGES[0])
        self.assertIsNone(potato._performance_verification(
            decision.normalized_objective, decision.selected_methodology, [TESTS, BENCH]))

    def test_other_writers_are_not_asked_for_a_performance_proof(self):
        decision = self.supermode.plan("corrige ce bug de cache")
        self.assertIsNone(potato._performance_verification(
            decision.normalized_objective, decision.selected_methodology, [TESTS]))

    def test_the_launch_refuses_before_any_model_call(self):
        decision = self.supermode.plan(PERFORMANCE_CHANGES[1])
        output = io.StringIO()
        with redirect_stdout(output):
            result = potato._execute_compiled_plan(
                PERFORMANCE_CHANGES[1], decision, None, ROOT, ROOT / "unused-runtime",
                MethodologyCatalog(ROOT), recipes=[TESTS])
        self.assertEqual(result["code"], "performance_verification_absent")
        self.assertFalse((ROOT / "unused-runtime").exists())

    def test_proves_is_a_closed_vocabulary(self):
        self.assertEqual(potato._validate_recipes([BENCH], "test"), [BENCH])
        with self.assertRaises(SystemExit):
            potato._validate_recipes([{**BENCH, "proves": "anything"}], "test")

    def test_the_performance_recipe_becomes_a_required_approval_contract(self):
        request = PERFORMANCE_CHANGES[1]
        decision = self.supermode.plan(request)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, base = source_repo(root)
            compiled = compile_methodology(
                "bug-fix", catalog=Catalog(ROOT),
                methodology_catalog=MethodologyCatalog(ROOT),
                decision_plan=decision.as_dict(), request=request,
                repository_path=str(source), base_commit=base,
                recipes=[TESTS, BENCH],
            )
            contracts = {item["requirement_id"]: item
                         for item in compiled.evidence_contracts}
            self.assertTrue(contracts["check:bench"]["required"])
            self.assertEqual(contracts["check:bench"]["required_kind"], "executed")
            # Le plan reste égal à son binding de catalogue : le coordinateur le démarre.
            runtime = root / "runtime"
            runtime.mkdir()
            with SQLiteStore(runtime / "runtime.db") as store:
                status = ProgramCoordinator(
                    store, profiles={"local": profile()}, runtime_root=runtime,
                    catalog=Catalog(ROOT),
                ).start(compiled.program_spec)
            self.assertIsNotNone(status)

    def test_hillclimb_keeps_its_own_protocol(self):
        decision = self.supermode.plan("optimise ce benchmark",
                                       explicit_methodology="hillclimb",
                                       selection_source="explicit")
        self.assertFalse(potato.performance_proof_required(
            decision.normalized_objective, decision.selected_methodology))


if __name__ == "__main__":
    unittest.main()
