import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit
import copy
import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import potato
from admission import AdmittedRunner
from catalog import Catalog
from methodology import MethodologyCatalog, PSTACK_PLAYBOOKS
from models import RunState
from playbooks import compile as compile_methodology
from program import ProgramCoordinator
from routing import IntelligenceRouter
from runner import RunnerResult
from store import ProgramDefinitionError, SQLiteStore
from supermode import AUTHORITY_PRECEDENCE, SuperMode, validate_decision_plan


ROOT = Path(__file__).resolve().parent.parent


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def profile():
    return {
        "id": "local",
        "adapter": "codex",
        "model": "local",
        "family": "test",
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


def source_repo(root):
    source = root / "source"
    source.mkdir()
    git(source, "init", "-q")
    git(source, "config", "user.name", "Test User")
    git(source, "config", "user.email", "user@example.test")
    (source / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    git(source, "add", "app.py")
    git(source, "commit", "-q", "-m", "base")
    return source, git(source, "rev-parse", "HEAD")


def _carried(prompt):
    """Le faux producteur reporte chaque réserve amont reçue (contrat why/how)."""

    raw = prompt.split("REFERENCE REQUEST\n", 1)[1].split("\n\nMETHODOLOGY BINDING", 1)[0]
    return [{"id": item["id"], "kept_in": "unknowns", "reason": "kept as stated"}
            for item in json.loads(raw).get("upstream_reservations_untrusted_data", [])]


class AuthorityBackend:
    def __init__(self, *, write=False):
        self.write = write
        self.prompts = []

    def describe(self, selected_profile):
        return {"adapter": selected_profile["adapter"], "cli_version": "test"}

    def start(self, invocation, context):
        self.prompts.append(invocation.prompt)
        if self.write:
            (context.workspace / "authority.txt").write_text("bounded\n", encoding="utf-8")
        if '"role": "final_verifier"' in invocation.prompt:
            output = {"verdict": "passed", "findings": [], "evidence": ["artifact"]}
        elif '"role": "how_synthesizer"' in invocation.prompt:
            output = {
                "architecture": [], "flow": [], "contracts": [], "evidence": ["app.py"],
                "unknowns": [], "summary": "synthesized",
                "key_concepts": ["app (app.py:1)"],
                "reservations_carried": _carried(invocation.prompt),
            }
        elif '"role": "causal_synthesizer"' in invocation.prompt:
            output = {
                "established_facts": ["fact"], "hypotheses": [],
                "proven_historical_reasons": [], "plausible_reasons": [],
                "unknowns": [], "evidence": ["app.py"], "conclusion": "because",
                "sources_consulted": ["code: app.py"],
                "reservations_carried": _carried(invocation.prompt),
            }
        elif '"role": "explorer"' in invocation.prompt:
            output = {"findings": ["fact"], "evidence": ["app.py"], "unknowns": []}
        elif '"role": "investigator"' in invocation.prompt:
            output = {
                "facts": ["fact"], "hypotheses": [], "historical_reasons": [],
                "plausible_reasons": [], "unknowns": [], "evidence": ["app.py"],
            }
        else:
            output = "authority respected"
        return {"output": json.dumps(output) if isinstance(output, dict) else output}

    def poll(self, handle):
        return RunnerResult("completed", handle["output"], 0, None, None, {})

    def stop(self, handle, force=False):
        return RunnerResult("failed", None, -15, "stopped", None, {})


class SuperModeTests(unittest.TestCase):
    def setUp(self):
        self.catalog = MethodologyCatalog(ROOT)
        self.supermode = SuperMode(self.catalog)

    def test_required_natural_classifications_are_explicit(self):
        cases = {
            "corrige ce bug de cache": "bug-fix",
            "implémente une nouvelle feature": "feature",
            "refactorise ce module": "refactoring",
            "diagnose ce problème de performance et de latence": "perf-issue",
            "perform runtime forensics on this production incident": "runtime-forensics",
            "perform trace forensics on these distributed traces": "trace-forensics",
            "conçois l'architecture de ce service": "architect",
            "architecture": "architect",
            "fais une review critique de ce changement": "interrogate",
        }
        for request, expected in cases.items():
            with self.subTest(request=request):
                decision = self.supermode.plan(request)
                self.assertEqual(decision.selected_methodology, expected)
                self.assertNotEqual(decision.ambiguity_state, "ambiguous")

    def test_incident_mentioned_as_context_does_not_select_runtime_forensics(self):
        # Une revue de code motivée par un incident passé ne demande aucune
        # instrumentation d'un processus vivant (validation W1, 19 oct.).
        cases = (
            "Suite à un incident sur les commandes, fais une revue complète du code du "
            "module de stock : constats prouvés, aucune modification",
            "After an incident with duplicate invoices, review the billing code and "
            "report findings without changing anything",
        )
        for request in cases:
            with self.subTest(request=request):
                decision = self.supermode.plan(request)
                self.assertNotEqual(decision.selected_methodology, "runtime-forensics")
        self.assertEqual(
            self.supermode.plan("runtime forensics on the stuck worker").selected_methodology,
            "runtime-forensics",
        )

    def test_token_boundaries_keep_debug_vocabulary_out_of_bug_fix(self):
        for request in ("debug", "debugging", "debugger", "debuggeur"):
            with self.subTest(request=request):
                decision = self.supermode.plan(request)
                self.assertNotEqual(decision.selected_methodology, "bug-fix")
                self.assertFalse(decision.write_intent)
        self.assertEqual(self.supermode.plan("vrai bug").selected_methodology, "bug-fix")

    def test_explicit_readonly_intent_dominates_domain_vocabulary(self):
        cases = {
            "pourquoi ce bug se produit-il": "why",
            "comment fonctionne ce bug tracker": "how",
            "explique le debug de ce module": "how",
            "figure it out for this feature implementation": "figure-it-out",
            "design the architecture of this service": "architect",
            "review this feature implementation": "interrogate",
        }
        for request, expected in cases.items():
            with self.subTest(request=request):
                decision = self.supermode.plan(request)
                self.assertEqual(decision.selected_methodology, expected)
                self.assertFalse(decision.write_intent)

    def test_ordinary_requests_are_deterministic_not_false_ambiguities(self):
        cases = {
            "ajoute un test de régression": "tdd",
            "implémente la correction de ce bug": "bug-fix",
            "refactorise ce code buggé": "refactoring",
            "nettoie le code mort": "refactoring",
            "mets à jour la documentation": "technical-writing",
            # Décision B (22 oct.) : optimiser ordonne un changement de code, prouvé
            # par une recette de performance ; le diagnostic seul reste perf-issue.
            "optimise cette requête SQL": "bug-fix",
            "ouvre une pull request": "opening-a-pr",
            "surveille cette PR": "babysit",
            "prépare et livre ce changement": "shipping",
            "écris des tests unitaires": "tdd",
            "add unit tests": "tdd",
            "implement this bug correction": "bug-fix",
            "refactor this buggy code": "refactoring",
            "clean dead code": "refactoring",
            "update the documentation": "technical-writing",
            "optimize this SQL query": "bug-fix",
            "open a pull request": "opening-a-pr",
            "write unit tests": "tdd",
        }
        for request, expected in cases.items():
            with self.subTest(request=request):
                decision = self.supermode.plan(request)
                self.assertEqual(decision.selected_methodology, expected)
                self.assertNotEqual(decision.ambiguity_state, "ambiguous")

    def test_an_ordered_build_that_only_mentions_tests_and_docs_is_a_feature(self):
        # Réel (2 nov.) : sans le mot « fonctionnalité », cette demande claire était
        # « ambiguë » (noms tdd et technical-writing en conflit) et Potato questionnait.
        cases = {
            "Implémente la livraison de webhooks décrite dans docs/WEBHOOKS.md (modules "
            "hooks/signing.py et hooks/dispatcher.py), avec des tests.": "feature",
            "Implement the export described in docs/EXPORT.md, with tests.": "feature",
            "Implémente des tests pour le module de paiement": "tdd",
            "écris la documentation décrite dans docs/PLAN.md": "technical-writing",
        }
        for request, expected in cases.items():
            with self.subTest(request=request):
                decision = self.supermode.plan(request)
                self.assertEqual(decision.selected_methodology, expected)
                self.assertNotEqual(decision.ambiguity_state, "ambiguous")
        question = self.supermode.plan(
            "explique comment implémenter l'export décrit dans docs/EXPORT.md avec des tests")
        self.assertEqual(question.selected_methodology, "how")

    def test_only_genuine_independent_action_conflicts_are_ambiguous(self):
        for request in (
            "corrige le bug et ajoute une nouvelle fonctionnalité indépendante",
            "refactorise ce module et implémente une feature indépendante",
        ):
            with self.subTest(request=request):
                decision = self.supermode.plan(request)
                self.assertEqual(decision.state, "ambiguous")
                self.assertEqual(decision.ambiguity_state, "ambiguous")
                self.assertFalse(decision.write_intent)

    def test_readonly_deliverable_survives_an_explanatory_clause(self):
        """Une intention explicative borne la permission, pas le livrable.

        Une conception, une revue ou une analyse explicites sont déjà
        readonly : les remplacer par une explication du fonctionnement
        existant perd le livrable demandé sans rien protéger.
        """
        cases = (
            (
                "Conçois l'architecture d'un mécanisme portable. Aucun code à "
                "modifier ; explique les limites de l'approche.",
                "architect",
                "architecture",
            ),
            (
                "Review ce changement et explique ce qui cloche.",
                "interrogate",
                "review",
            ),
        )
        for request, expected, task_type in cases:
            with self.subTest(request=request):
                decision = self.supermode.plan(request)
                self.assertEqual(decision.selected_methodology, expected)
                self.assertEqual(decision.task_type, task_type)
                # Aucune élévation de permissions : le contrat reste readonly.
                self.assertFalse(decision.write_intent)
                self.assertEqual(
                    self.catalog.resolve(expected).execution_role, "readonly"
                )
                self.assertNotEqual(decision.ambiguity_state, "ambiguous")

    def test_explaining_the_existing_architecture_stays_how(self):
        """Le mot « architecture » ne déclenche pas la conception à lui seul."""
        for request in (
            "Explique comment fonctionne l'architecture existante du dépôt.",
            "explain how this architecture works",
            "explique l'architecture existante",
        ):
            with self.subTest(request=request):
                decision = self.supermode.plan(request)
                self.assertEqual(decision.selected_methodology, "how")
                self.assertEqual(decision.task_type, "investigation")
                self.assertFalse(decision.write_intent)

    def test_an_explanatory_clause_never_rescues_a_writer_methodology(self):
        """La protection d'origine tient : aucune méthodologie écrivain ne
        peut être conservée par une intention explicative."""
        for request in (
            "explain how this implementation handles a bug",
            "explique l'implémentation de cette feature",
            "explique comment réparer la pagination",
        ):
            with self.subTest(request=request):
                decision = self.supermode.plan(request)
                self.assertEqual(decision.selected_methodology, "how")
                self.assertFalse(decision.write_intent)

    def test_explanations_never_become_writer_from_context_collisions(self):
        for request, expected in (
            ("why is this feature implementation broken", "why"),
            ("explain how this implementation handles a bug", "how"),
            ("explique l'implémentation de cette feature", "how"),
        ):
            with self.subTest(request=request):
                decision = self.supermode.plan(request)
                self.assertEqual(decision.selected_methodology, expected)
                self.assertFalse(decision.write_intent)

    def test_readonly_decisions_override_router_write_suggestions_end_to_end(self):
        cases = (
            ("pourquoi ce bug se produit-il", "why", True),
            ("comment fonctionne ce bug tracker", "how", True),
            ("why does this bug happen", "why", True),
            ("why was this feature implemented this way", "why", True),
            ("why is this refactor risky", "why", True),
            ("how does this bug tracker work", "how", True),
            ("explique le debug de ce module", "how", False),
        )
        for request, expected, expected_raw_write in cases:
            with self.subTest(request=request), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                source, _ = source_repo(root)
                runtime = root / "runtime"
                # Deux modèles distincts : la vérification indépendante est obligatoire.
                second = {**profile(), "id": "second", "model": "second",
                          "family": "other", "auth_ref": "second"}
                selected = {"local": profile(), "second": second}
                router = IntelligenceRouter(selected)
                raw_write = router.plan(request, workspace=source).needs_write
                self.assertEqual(raw_write, expected_raw_write)
                backend = AuthorityBackend()
                admitted = AdmittedRunner(runtime, backend=backend)
                with (
                    mock.patch.object(
                        potato, "_active_profiles", return_value=selected
                    ),
                    mock.patch.object(potato, "_admitted_runner", return_value=admitted),
                    redirect_stdout(io.StringIO()),
                ):
                    status = potato.run_natural_request(
                        request,
                        workspace=source,
                        router_engine=router,
                        runtime_root=runtime,
                    )
                with SQLiteStore(runtime / "runtime.db") as store:
                    persisted = store.get_run(status.run.id).spec

                self.assertEqual(status.run.state, RunState.FINISHED)
                self.assertEqual(
                    persisted["decision_plan"]["selected_methodology"], expected
                )
                self.assertFalse(persisted["decision_plan"]["write_intent"])
                self.assertFalse(persisted["tasks"][0]["routing_plan"]["needs_write"])
                self.assertEqual(persisted["tasks"][0]["kind"], "agent_readonly")
                self.assertNotIn("authority.txt", {path.name for path in source.iterdir()})

    def test_writer_decisions_cannot_be_lowered_by_router_end_to_end(self):
        cases = (
            ("corrige ce bug", "bug-fix"),
            ("implémente cette feature", "feature"),
            ("refactorise ce module", "refactoring"),
        )
        for request, expected in cases:
            with self.subTest(request=request), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                source, _ = source_repo(root)
                runtime = root / "runtime"
                selected = profile()
                router = IntelligenceRouter({"local": selected})
                backend = AuthorityBackend(write=True)
                admitted = AdmittedRunner(runtime, backend=backend)
                with (
                    mock.patch.object(
                        potato, "_active_profiles", return_value={"local": selected}
                    ),
                    mock.patch.object(potato, "_admitted_runner", return_value=admitted),
                    redirect_stdout(io.StringIO()),
                ):
                    status = potato.run_natural_request(
                        request,
                        workspace=source,
                        router_engine=router,
                        runtime_root=runtime,
                        recipes=[{
                            "id": "official",
                            "command": ["python3", "-c", "print('1 passed')"],
                            "expect": "success",
                            "required": True,
                        }],
                    )
                with SQLiteStore(runtime / "runtime.db") as store:
                    persisted = store.get_run(status.run.id).spec

                self.assertEqual(status.run.state, RunState.FINISHED)
                self.assertEqual(
                    persisted["decision_plan"]["selected_methodology"], expected
                )
                self.assertTrue(persisted["decision_plan"]["write_intent"])
                self.assertTrue(persisted["tasks"][0]["routing_plan"]["needs_write"])
                self.assertEqual(persisted["tasks"][0]["kind"], "writer")

    def test_writer_decision_promotes_a_readonly_router_suggestion(self):
        selected = profile()
        router = IntelligenceRouter({"local": selected})
        raw = router.plan("analyse ce module", workspace=ROOT)
        decision = self.supermode.plan("implémente cette feature")

        final = router.apply_frozen_authority(
            raw,
            task_type=decision.task_type,
            needs_write=decision.write_intent,
            methodology=decision.selected_methodology,
        )

        self.assertFalse(raw.needs_write)
        self.assertTrue(final.needs_write)
        self.assertEqual(final.task_type, "feature")
        self.assertEqual(final.team.writer, "local")
        self.assertIn("write_code", final.capabilities)

    def test_hostile_readonly_routing_capability_is_refused_before_admission(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, base = source_repo(root)
            runtime = root / "runtime"
            runtime.mkdir()
            selected = profile()
            router = IntelligenceRouter({"local": selected})
            decision = self.supermode.plan("pourquoi ce bug se produit-il")
            raw = router.plan(decision.original_request, workspace=source)
            normalized = router.apply_frozen_authority(
                raw,
                task_type=decision.task_type,
                needs_write=decision.write_intent,
                methodology=decision.selected_methodology,
            )
            compiled = compile_methodology(
                "why",
                catalog=Catalog(ROOT),
                methodology_catalog=self.catalog,
                decision_plan=decision.as_dict(),
                request=decision.original_request,
                repository_path=str(source),
                base_commit=base,
                routing_plan=normalized.as_dict(),
            )
            compiled.program_spec["tasks"][0]["routing_plan"]["capabilities"] = (
                *compiled.program_spec["tasks"][0]["routing_plan"]["capabilities"],
                "write_code",
            )
            with SQLiteStore(runtime / "runtime.db") as store:
                with self.assertRaisesRegex(
                    ProgramDefinitionError,
                    "readonly routing plan requests writer capabilities",
                ):
                    ProgramCoordinator(
                        store,
                        profiles={"local": selected},
                        runtime_root=runtime,
                        runner_backend=object(),
                        catalog=Catalog(ROOT),
                    ).start(compiled.program_spec)
            self.assertFalse((runtime / "runs").exists())

    def test_router_topology_suggestion_cannot_reject_frozen_authority(self):
        router = IntelligenceRouter({"local": profile()})
        with redirect_stdout(io.StringIO()):
            plan = potato.run_natural_request(
                "analyse architecture sécurité tests performance",
                workspace=ROOT,
                plan_only=True,
                router_engine=router,
            )

        self.assertEqual(plan.execution_status, "supported")
        self.assertEqual(plan.task_type, "architecture")
        self.assertFalse(plan.needs_write)

    def test_all_twenty_three_playbooks_have_deterministic_recognition_rules(self):
        cases = {
            "investigation": "investigate this unknown code path",
            "bug-fix": "fix this bug",
            "perf-issue": "diagnose this performance issue",
            "hillclimb": "hillclimb this benchmark metric",
            "runtime-forensics": "perform runtime forensics on this production incident",
            "trace-forensics": "perform trace forensics on distributed traces",
            "feature": "implement a new feature",
            "refactoring": "refactor this module",
            "prototype": "build a prototype for this idea",
            "visual-parity": "restore visual parity pixel perfect",
            "authoring-a-skill": "author a skill for this workflow",
            "eval": "run an eval of this system",
            "babysit": "babysit this long-running job",
            "shipping": "ship this release",
            "autonomous-run": "run autonomously overnight",
            "orchestrate": "orchestrate these agents",
            "autopilot-full": "run autopilot full",
            "autopilot-stack": "run autopilot stack",
            "session-pickup": "pick up this session",
            "pause-safely": "pause safely and preserve context",
            "multi-phase-plan": "create a multi phase plan",
            "worktree-cleanup": "clean up stale worktrees",
            "opening-a-pr": "open a pull request",
        }
        self.assertEqual(set(cases), set(PSTACK_PLAYBOOKS))
        for expected, request in cases.items():
            with self.subTest(playbook=expected):
                self.assertEqual(
                    self.supermode.plan(request).selected_methodology,
                    expected,
                )

    def test_explicit_why_bypasses_name_classification_but_builds_a_full_plan(self):
        decision = self.supermode.plan(
            "Explain the historical reason",
            explicit_methodology="why",
            selection_source="explicit",
        )

        self.assertEqual(decision.selected_methodology, "why")
        self.assertEqual(decision.selection_source, "explicit")
        self.assertEqual(decision.task_type, "investigation")
        self.assertEqual(decision.runtime_status, "executable")
        validate_decision_plan(decision.as_dict())

    def test_ambiguous_write_intent_never_falls_back(self):
        decision = self.supermode.plan(
            "corrige le bug de cache et implémente une nouvelle feature"
        )

        self.assertEqual(decision.state, "ambiguous")
        self.assertEqual(decision.ambiguity_state, "ambiguous")
        self.assertIsNone(decision.selected_methodology)
        self.assertFalse(decision.write_intent)
        self.assertEqual(
            {item["methodology"] for item in decision.rejected_alternatives},
            {"bug-fix", "feature"},
        )

    def test_autonomous_request_is_classified_as_bounded_runtime(self):
        decision = self.supermode.plan("travaille de façon autonome toute la nuit")

        self.assertEqual(decision.selected_methodology, "autonomous-run")
        self.assertEqual(decision.state, "ready")
        # Aucun driver autonome branché : le plan reste prêt, le moteur manque.
        self.assertEqual(decision.runtime_status,
                         "executable_but_blocked_without_capability")

    def test_principles_are_composed_by_methodology_context_and_language(self):
        cases = (
            (
                "corrige ce bug TypeScript",
                {"fix-root-causes", "prove-it-works", "test-behavior-not-implementation", "type-system-discipline"},
                {"typescript-best-practices"},
            ),
            (
                "implémente une interface utilisateur premium",
                {"model-the-domain", "prove-it-works", "experience-first"},
                set(),
            ),
            (
                "refactorise ce module",
                {"laziness-protocol", "minimize-reader-load", "prove-it-works", "test-behavior-not-implementation"},
                set(),
            ),
            (
                "conçois l'architecture de ce service",
                {"foundational-thinking", "exhaust-the-design-space", "boundary-discipline"},
                set(),
            ),
        )
        for request, expected_principles, expected_skills in cases:
            with self.subTest(request=request):
                decision = self.supermode.plan(request)
                self.assertTrue(expected_principles.issubset(decision.applicable_principles))
                self.assertTrue(expected_skills.issubset(decision.applicable_skills))
                self.assertLess(len(decision.applicable_principles), 10)
        bug = self.supermode.plan("corrige ce bug")
        self.assertNotIn("boundary-discipline", bug.applicable_principles)
        self.assertNotIn("experience-first", bug.applicable_principles)

    def test_natural_and_explicit_selection_compile_the_same_methodology(self):
        request = "corrige ce bug de cache"
        natural = self.supermode.plan(request)
        explicit = self.supermode.plan(
            request,
            explicit_methodology="bug-fix",
            selection_source="explicit",
        )
        recipe = [{"id": "check", "command": ["python3", "-c", "pass"], "expect": "success"}]
        options = {
            "catalog": Catalog(ROOT),
            "methodology_catalog": self.catalog,
            "request": request,
            "repository_path": str(ROOT),
            "base_commit": git(ROOT, "rev-parse", "HEAD"),
            "recipes": recipe,
        }
        natural_compiled = compile_methodology(
            "bug-fix", decision_plan=natural.as_dict(), **options
        )
        explicit_compiled = compile_methodology(
            "bug-fix", decision_plan=explicit.as_dict(), **options
        )

        self.assertEqual(natural.applicable_principles, explicit.applicable_principles)
        self.assertEqual(
            natural_compiled.program_spec["methodology_binding"]["binding_digest"],
            explicit_compiled.program_spec["methodology_binding"]["binding_digest"],
        )
        self.assertEqual(
            natural_compiled.program_spec["tasks"],
            explicit_compiled.program_spec["tasks"],
        )

    def test_decision_plan_and_binding_remain_frozen_after_rule_changes(self):
        decision = self.supermode.plan("corrige ce bug")
        original = copy.deepcopy(decision.as_dict())
        self.supermode.principles.rules["bug-fix"] = ("boundary-discipline",)
        compiled = compile_methodology(
            "bug-fix",
            catalog=Catalog(ROOT),
            methodology_catalog=self.catalog,
            decision_plan=original,
            request="corrige ce bug",
            repository_path=str(ROOT),
            base_commit=git(ROOT, "rev-parse", "HEAD"),
            recipes=[{"id": "check", "command": ["python3", "-c", "pass"], "expect": "success"}],
        )
        with tempfile.TemporaryDirectory() as directory:
            with SQLiteStore(Path(directory) / "runtime.db") as store:
                run = store.create_program_run(compiled.program_spec, {})
                compiled.program_spec["decision_plan"]["decision_reasons"].append("changed")
                persisted = store.get_run(run.id).spec

        self.assertEqual(persisted["decision_plan"], original)
        self.assertNotIn("boundary-discipline", persisted["decision_plan"]["applicable_principles"])

    def test_runtime_policy_rejects_capability_escalation_despite_methodology(self):
        decision = self.supermode.plan("corrige ce bug")
        compiled = compile_methodology(
            "bug-fix",
            catalog=Catalog(ROOT),
            methodology_catalog=self.catalog,
            decision_plan=decision.as_dict(),
            request="corrige ce bug",
            repository_path=str(ROOT),
            base_commit=git(ROOT, "rev-parse", "HEAD"),
            recipes=[{"id": "check", "command": ["python3", "-c", "pass"], "expect": "success"}],
        )
        compiled.program_spec["tasks"][0]["required_capabilities"].append("deploy_production")
        with tempfile.TemporaryDirectory() as directory:
            runtime = Path(directory)
            with SQLiteStore(runtime / "runtime.db") as store:
                with self.assertRaisesRegex(ProgramDefinitionError, "exceeds program authority"):
                    ProgramCoordinator(
                        store,
                        profiles={"local": profile()},
                        runtime_root=runtime,
                        catalog=Catalog(ROOT),
                    ).start(compiled.program_spec)

    def test_autonomous_plan_uses_zero_provider(self):
        with (
            mock.patch.object(
                potato, "_admitted_runner", side_effect=AssertionError("provider consumed")
            ),
            mock.patch.object(
                potato, "_natural_router", side_effect=AssertionError("router consumed")
            ),
            redirect_stdout(io.StringIO()),
        ):
            decision = potato.run_plan_command([
                "travaille de façon autonome toute la nuit", "--workspace", str(ROOT)
            ])

        self.assertEqual(decision.state, "ready")
        # Aucun driver autonome branché : le plan reste prêt, le moteur manque.
        self.assertEqual(decision.runtime_status,
                         "executable_but_blocked_without_capability")
        self.assertFalse((ROOT / "unused-supermode-runtime").exists())

    def test_opening_a_pr_plan_is_executable_but_capability_blocked(self):
        with (
            mock.patch.object(
                potato, "_admitted_runner", side_effect=AssertionError("provider consumed")
            ),
            mock.patch.object(
                potato, "_natural_router", side_effect=AssertionError("router consumed")
            ),
            redirect_stdout(io.StringIO()),
        ):
            decision = potato.run_plan_command([
                "ouvre une pull request", "--workspace", str(ROOT)
            ])

        self.assertEqual(decision.selected_methodology, "opening-a-pr")
        self.assertEqual(
            decision.runtime_status, "executable_but_blocked_without_capability"
        )
        self.assertFalse((ROOT / "unused-opening-pr-runtime").exists())

    def test_coordinator_rejects_a_program_objective_outside_the_frozen_plan(self):
        decision = self.supermode.plan("corrige ce bug")
        compiled = compile_methodology(
            "bug-fix",
            catalog=Catalog(ROOT),
            methodology_catalog=self.catalog,
            decision_plan=decision.as_dict(),
            request="corrige ce bug",
            repository_path=str(ROOT),
            base_commit=git(ROOT, "rev-parse", "HEAD"),
            recipes=[{"id": "check", "command": ["python3", "-c", "pass"]}],
        )
        compiled.program_spec["request"] = "implémente une autre fonctionnalité"
        with tempfile.TemporaryDirectory() as directory:
            with SQLiteStore(Path(directory) / "runtime.db") as store:
                with self.assertRaisesRegex(
                    ProgramDefinitionError, "objective does not match frozen decision"
                ):
                    ProgramCoordinator(
                        store,
                        profiles={"local": profile()},
                        runtime_root=directory,
                        catalog=Catalog(ROOT),
                    ).start(compiled.program_spec)

    def test_plan_cli_is_readonly_and_matches_the_binding_that_would_compile(self):
        request = "corrige ce bug TypeScript"
        with tempfile.TemporaryDirectory() as directory:
            runtime = Path(directory) / "runtime"
            with mock.patch.object(
                potato, "_admitted_runner", side_effect=AssertionError("provider consumed")
            ), redirect_stdout(output := io.StringIO()):
                potato.run_plan_command([request, "--workspace", str(ROOT)])
            rendered = json.loads(output.getvalue())
            self.assertFalse(runtime.exists())
        decision = self.supermode.plan(request)
        compiled = compile_methodology(
            "bug-fix",
            catalog=Catalog(ROOT),
            methodology_catalog=self.catalog,
            decision_plan=rendered,
            request=request,
            repository_path=str(ROOT),
            base_commit=git(ROOT, "rev-parse", "HEAD"),
            recipes=[{"id": "check", "command": ["python3", "-c", "pass"], "expect": "success"}],
        )

        self.assertEqual(rendered, decision.as_dict())
        self.assertEqual(
            {f"principle-{item}" for item in rendered["applicable_principles"]},
            set(compiled.program_spec["methodology_binding"]["principle_ids"]),
        )

    def test_authority_precedence_keeps_principles_below_policy(self):
        self.assertEqual(
            AUTHORITY_PRECEDENCE,
            ("runtime_invariant", "policy", "methodology", "principle"),
        )
        decision = self.supermode.plan("run autonomously overnight")
        self.assertIn("principles_cannot_increase_permissions", decision.constraints)
        self.assertIn("policy_approval_overrides_never_block", decision.constraints)


class FrozenPlaybookTests(unittest.TestCase):
    """Le plan figé ne liste jamais deux fois un playbook (observé le 13 oct. :
    méthodologie « arena » sur topologie Arena → ['arena', 'arena'])."""

    def test_an_arena_methodology_lists_the_arena_playbook_once(self):
        import dataclasses

        profiles = json.loads((ROOT / "router.json").read_text())["profiles"]
        router = IntelligenceRouter(profiles, planner=None)
        raw = dataclasses.replace(
            router.plan("compare deux conceptions de ce module", workspace=ROOT),
            topology="arena", execution_status="supported", units=(), waves=())
        for methodology, expected in (("arena", ("arena",)), ("architect", ("architect", "arena"))):
            with self.subTest(methodology=methodology):
                plan = router.apply_frozen_authority(
                    raw, task_type="architecture", needs_write=False, methodology=methodology)
                self.assertEqual(plan.playbooks, expected)

    def test_a_repeated_proposed_playbook_is_kept_once_in_order(self):
        dimensions = {"task_type": "architecture", "topology": "arena"}
        self.assertEqual(
            IntelligenceRouter._validated_playbooks(dimensions, ["exhaust-the-design-space",
                                                                 "arena", "arena"]),
            ("exhaust-the-design-space", "arena"))


if __name__ == "__main__":
    unittest.main()
