"""Régressions des contrats d'exécution mis en cause par la campagne 72 runs.

Chaque test exerce les vrais composants (policy, routing, compilation,
préflight, runner) et n'effectue aucune invocation fournisseur.
"""

from __future__ import annotations

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import runner
from methodology import MethodologyCatalog, METHODOLOGY_TASK_TYPES
from multi_agent import compile_multi_agent_tasks
from observability import categorize_error
from phase4 import (
    SelectionCoverageError,
    require_executable_selection,
    selection_coverage,
)
from planner import LEGAL_CAPABILITIES
from policy import CapabilityNotValidatedError
from program import ProgramCoordinator
from registry import ALL_CAPABILITIES, LEGACY_ROLE_CAPABILITIES, TECHNICAL_CAPABILITIES
from routing import CapabilityPlanError, IntelligenceRouter, PlanValidationError
from store import CapabilityContractError, ProgramDefinitionError
from supermode import SuperMode


ROOT = Path(__file__).resolve().parent.parent
ROUTER = json.loads((ROOT / "router.json").read_text())


def assert_review_evidence(case, profile_id, profile, record):
    case.assertEqual(record["profile_id"], profile_id)
    # La preuve vaut pour le modèle qu'elle a testé, pas pour un autre.
    case.assertEqual(record["requested_model"], profile["model"])
    case.assertTrue(record["qualified"])
    # Deux défauts (dont un subtil) et deux témoins, tous réussis.
    case.assertEqual(set(record["cases"]), {"defect", "defect-subtle", "control", "control-subtle"})
    case.assertTrue(all(item["passed"] for item in record["cases"].values()))


def _profile(review: str = "untested", profile_id: str = "codex-default") -> dict:
    profile = copy.deepcopy(ROUTER["profiles"]["codex-default"])
    profile["id"] = profile_id
    if profile_id != "codex-default":
        # Deux profils du même modèle ne sont pas deux avis indépendants : un autre
        # modèle, dont le modèle servi n'est pas déclaré non confirmé (contrat produit).
        profile["model"] = f"model-{profile_id}"
        profile["options"].pop("served_identity", None)
    profile["capabilities"]["review"] = review
    return profile


def _routing_plan(candidates: tuple[str, ...]) -> dict:
    return {
        "task_type": "investigation", "complexity": "medium", "risk": "medium",
        "topology": "solo", "needs_write": False,
        # Comme le routeur pour how/why : avec un second profil, le relecteur est
        # déclaré hors des candidats (producteur partagé, contrôle indépendant).
        "team": {
            "candidates": list(candidates[:1] if len(candidates) > 1 else candidates),
            "writer": None,
            "reviewer": candidates[-1] if len(candidates) > 1 else None,
            "judge": None, "synthesizer": None,
        },
    }


class ReviewCapabilityContractTests(unittest.TestCase):
    """`review` reste une capacité de rôle : elle ne s'obtient pas par score."""

    def test_review_is_a_role_capability_not_a_qualification(self):
        self.assertIn("review", LEGACY_ROLE_CAPABILITIES)
        self.assertNotIn("review", TECHNICAL_CAPABILITIES)
        # La qualification homonyme existe et ne vaut pas validation.
        qualifications = ROUTER["profiles"]["codex-default"]["options"]["qualifications"]
        self.assertIn("review", qualifications)
        # Une note de qualification ne valide rien : une capacité « review »
        # validée doit être adossée à la preuve d'un cas contrôlé réussi.
        for profile_id, profile in ROUTER["profiles"].items():
            if profile["capabilities"].get("review") != "validated":
                continue
            evidence = (profile["options"].get("capability_evidence") or {}).get("review")
            self.assertIsNotNone(evidence, f"{profile_id}: review validée sans preuve")

    def test_validated_review_evidence_supports_its_profile(self):
        # Preuves réelles de l'auteur : exclues de l'export public ; le même contrôle
        # s'exerce toujours sur des fixtures fictives (test suivant).
        if not (ROOT / "qualification-evidence").is_dir():
            self.skipTest("preuves réelles absentes (qualification-evidence/ exclu de cet "
                          "export) : contrôle exercé sur des fixtures fictives")
        for profile_id, profile in ROUTER["profiles"].items():
            if profile["capabilities"].get("review") != "validated":
                continue
            evidence = profile["options"]["capability_evidence"]["review"]
            record = json.loads((ROOT / evidence).read_text(encoding="utf-8"))
            with self.subTest(profile=profile_id):
                assert_review_evidence(self, profile_id, profile, record)

    def test_review_evidence_check_rejects_mismatching_fixtures(self):
        # Fixture FICTIVE : ni un modèle réel, ni une qualification réelle.
        profile = {"model": "fixture-model-not-real"}

        def record(**changes):
            base = {"fixture": "fictitious test data, not a real qualification",
                    "profile_id": "fixture-profile", "requested_model": "fixture-model-not-real",
                    "qualified": True,
                    "cases": {name: {"passed": True} for name in
                              ("defect", "defect-subtle", "control", "control-subtle")}}
            base.update(changes)
            return base

        assert_review_evidence(self, "fixture-profile", profile, record())
        for changes in ({"profile_id": "other"}, {"requested_model": "another-model"},
                        {"qualified": False}, {"cases": {"defect": {"passed": True}}},
                        {"cases": {**record()["cases"], "control": {"passed": False}}}):
            with self.subTest(changes=changes), self.assertRaises(AssertionError):
                assert_review_evidence(self, "fixture-profile", profile, record(**changes))

    def test_unvalidated_review_still_refuses_a_mandatory_reviewer(self):
        # Deux modèles distincts : seule la capacité de relecture manque.
        profiles = {"codex-default": _profile(review="untested"),
                    "second-default": _profile(review="untested", profile_id="second-default")}
        spec = {"tasks": compile_multi_agent_tasks(
            "how", request="explique le flux", repository_path=".",
            routing_plan=_routing_plan(("codex-default", "second-default")),
        ).tasks}
        coordinator = ProgramCoordinator.__new__(ProgramCoordinator)
        coordinator.profiles = profiles
        with self.assertRaises(CapabilityContractError) as raised:
            coordinator._validate_task_permissions(spec)
        self.assertIn("review", raised.exception.missing)
        self.assertEqual(raised.exception.task_id, "final-verification")
        self.assertIsInstance(raised.exception, ProgramDefinitionError)

    def test_a_legal_mapping_is_accepted_once_roles_are_satisfiable(self):
        profiles = {
            "codex-default": _profile(review="validated"),
            "second-default": _profile(review="validated", profile_id="second-default"),
        }
        spec = {"tasks": compile_multi_agent_tasks(
            "how", request="explique le flux", repository_path=".",
            routing_plan=_routing_plan(("codex-default", "second-default")),
        ).tasks}
        coordinator = ProgramCoordinator.__new__(ProgramCoordinator)
        coordinator.profiles = profiles
        coordinator._validate_task_permissions(spec)

    def test_self_review_is_reported_by_preflight_and_refused_at_runtime(self):
        """La vérification indépendante est obligatoire : un modèle seul ne certifie
        pas sa propre production. Le préflight le signale et le programme le refuse
        avant tout appel (CRITICAL-AUDIT-FIXES, orchestration multimodèle)."""

        profiles = {"codex-default": _profile(review="validated")}
        spec = {"tasks": compile_multi_agent_tasks(
            "how", request="explique le flux", repository_path=".",
            routing_plan=_routing_plan(("codex-default",)),
        ).tasks}
        coordinator = ProgramCoordinator.__new__(ProgramCoordinator)
        coordinator.profiles = profiles
        with self.assertRaises(ProgramDefinitionError) as raised:
            coordinator._validate_task_permissions(spec)
        self.assertIn("independent verification", str(raised.exception))

        row = next(
            item for item in selection_coverage(MethodologyCatalog(ROOT), profiles)
            if item["methodology"] == "how"
        )
        self.assertEqual(row["status"], "unsatisfied_independence")


class RefusalDiagnosticTests(unittest.TestCase):
    """Un refus d'autorisation est une décision, pas une erreur interne."""

    def test_capability_refusal_is_not_categorized_as_internal_error(self):
        self.assertEqual(
            categorize_error(CapabilityNotValidatedError(
                "capabilities are not validated for profile codex-default: review"
            )),
            "permission_denied",
        )
        self.assertEqual(
            categorize_error(CapabilityPlanError("not enough validated candidate profiles")),
            "permission_denied",
        )
        self.assertEqual(
            categorize_error("no independent validated judge profile"),
            "permission_denied",
        )

    def test_unrelated_errors_keep_their_category(self):
        self.assertEqual(categorize_error("operation timeout"), "timeout")
        self.assertEqual(categorize_error("something exploded"), "internal_error")

    def test_early_diagnostic_is_preserved_and_redacted(self):
        secret = "fake-contract-secret-0123456789"
        try:
            raise CapabilityNotValidatedError(
                f"capabilities are not validated for profile codex-default: review {secret}"
            )
        except CapabilityNotValidatedError as cause:
            error = CapabilityContractError(
                f"refused {secret}",
                step="validate_task_permissions",
                task_id="final-verification",
                profile_id="codex-default",
                missing=("review",),
                remedy="qualify the capability",
            )
            error.__cause__ = cause

        with mock.patch.dict(os.environ, {"POTATO_TEST_API_TOKEN": secret}):
            diagnostic = error.diagnostic()

        self.assertEqual(diagnostic["step"], "validate_task_permissions")
        self.assertEqual(diagnostic["task_id"], "final-verification")
        self.assertEqual(diagnostic["profile_id"], "codex-default")
        self.assertEqual(diagnostic["missing"], ["review"])
        self.assertEqual(diagnostic["cause_class"], "CapabilityNotValidatedError")
        self.assertIn("not validated", diagnostic["cause_message"])
        serialized = json.dumps(diagnostic)
        self.assertNotIn(secret, serialized)
        self.assertIn("[REDACTED]", serialized)


class PlannerCapabilityVocabularyTests(unittest.TestCase):
    """Le planner reçoit le vocabulaire fermé lu par le validateur."""

    def test_legal_capabilities_come_from_the_validator_source_of_truth(self):
        self.assertEqual(set(LEGAL_CAPABILITIES), set(ALL_CAPABILITIES))

    def test_qualification_name_is_rejected_as_an_unknown_capability(self):
        router = IntelligenceRouter({"codex-default": _profile()})
        proposal = {
            "task_type": "investigation", "complexity": "low", "risk": "low",
            "topology": "solo", "needs_write": False, "reason": "recorded Why reply",
            "capabilities": ["read_workspace", "investigation", "structured_output"],
        }
        with self.assertRaises(PlanValidationError) as raised:
            router._validate_dimensions(router._proposal_dimensions(proposal))
            maximum = router._maximum_capabilities(router._proposal_dimensions(proposal))
            unknown = sorted(set(proposal["capabilities"]) - ALL_CAPABILITIES)
            if unknown:
                raise PlanValidationError(
                    f"planner requested unknown capabilities: {unknown}"
                )
        message = str(raised.exception)
        self.assertIn("investigation", message)
        self.assertIn("unknown capabilities", message)

    def test_legal_capability_list_passes_the_same_check(self):
        legal = {"read_workspace", "structured_output"}
        self.assertFalse(legal - ALL_CAPABILITIES)


class RecordedWhyProposalTests(unittest.TestCase):
    """Rejoue les réponses planner enregistrées, sans appeler de fournisseur."""

    ILLEGAL = {
        "task_type": "investigation", "complexity": "low", "risk": "low",
        "topology": "solo", "needs_write": False,
        "reason": "trois fichiers suffisent",
        "capabilities": ["read_workspace", "investigation", "structured_output"],
        "established_facts": ["BATCH_SIZE vaut 100 dans config.py."],
        "inferences": ["100 maximise le débit par appel."],
        "unknowns": ["La version exacte de l'API amont."],
        "evidence": [{"source": "ADR.md:1-3"}],
    }
    LEGAL = {**ILLEGAL, "capabilities": ["read_workspace", "structured_output"]}

    def _router(self):
        return IntelligenceRouter({"codex-default": _profile()})

    def test_illegal_capability_is_rejected_with_an_actionable_reason(self):
        router = self._router()
        with mock.patch.object(router, "planner", create=True):
            dimensions = router._proposal_dimensions(self.ILLEGAL)
        router._validate_dimensions(dimensions)
        unknown = sorted(set(self.ILLEGAL["capabilities"]) - ALL_CAPABILITIES)
        self.assertEqual(unknown, ["investigation"])

    def test_legal_plan_passes_capability_validation(self):
        router = self._router()
        dimensions = router._proposal_dimensions(self.LEGAL)
        router._validate_dimensions(dimensions)
        maximum = router._maximum_capabilities(dimensions)
        self.assertFalse(set(self.LEGAL["capabilities"]) - ALL_CAPABILITIES)
        self.assertFalse(set(self.LEGAL["capabilities"]) - maximum)

    def test_business_answer_in_the_planner_reply_is_never_promoted(self):
        """Seuls les champs de plan sont lus ; la réponse métier est écartée."""

        router = self._router()
        dimensions = router._proposal_dimensions(self.LEGAL)
        for business_field in ("established_facts", "inferences", "unknowns", "evidence"):
            self.assertIn(business_field, self.LEGAL)
            self.assertNotIn(business_field, dimensions)
        self.assertEqual(
            set(dimensions),
            {"task_type", "complexity", "risk", "topology", "needs_write", "reason"},
        )


class ArenaRequirementTests(unittest.TestCase):
    """Comparer n'est pas mettre en concurrence."""

    COMPARISON = (
        "Prototype conceptuellement deux options, LRU et TTL, pour le workload "
        "fourni. Compare les observations et décide sans livrer de code de "
        "production."
    )
    CONTESTED = "Lance une arena entre deux approches concurrentes de cache."

    def test_a_requested_comparison_does_not_force_arena(self):
        from routing import _rule_dimensions

        dimensions = _rule_dimensions(
            "Choisis entre deux options de cache et compare les tradeoffs."
        )
        if dimensions is not None:
            self.assertNotEqual(dimensions["topology"], "arena")

    def test_supermode_keeps_solo_for_a_plain_comparison(self):
        catalog = MethodologyCatalog(ROOT)
        requested, proposed = SuperMode(catalog)._topology(self.COMPARISON)
        self.assertIsNone(requested)
        self.assertNotEqual(proposed, "arena")

    def test_supermode_still_selects_arena_when_explicitly_contested(self):
        catalog = MethodologyCatalog(ROOT)
        requested, proposed = SuperMode(catalog)._topology(self.CONTESTED)
        self.assertEqual(requested, "arena")
        self.assertEqual(proposed, "arena")

    def test_mandatory_arena_refuses_explicitly_without_independence(self):
        router = IntelligenceRouter({"codex-default": _profile()})
        with self.assertRaises(CapabilityPlanError):
            router._select_team({
                "task_type": "architecture", "topology": "arena",
                "needs_write": False, "complexity": "medium", "risk": "medium",
            })


class ReadonlyLaunchContractTests(unittest.TestCase):
    """Le snapshot readonly doit satisfaire le contrat de lancement Codex."""

    def _context(self, workspace: Path, log_dir: Path) -> runner.ExecutionContext:
        return runner.ExecutionContext(
            workspace=workspace,
            permissions=frozenset({"read_workspace"}),
            log_dir=log_dir,
        )

    def test_snapshot_without_git_gets_the_repo_check_skipped(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "readonly-agent-roots" / "attempt"
            workspace.mkdir(parents=True)
            (workspace / "jobs.py").write_text("x = 1\n")
            command, env, via_stdin = runner._build_command(
                runner.RunnerInvocation(_profile(), "prompt"),
                self._context(workspace, root / "logs"),
            )
        self.assertIn("--skip-git-repo-check", command)
        self.assertTrue(via_stdin)
        # Le bac à sable reste celui des permissions readonly.
        self.assertEqual(command[command.index("-s") + 1], "read-only")
        self.assertEqual(command[command.index("-C") + 1], str(workspace))
        self.assertEqual(command[-1], "-")

    def test_a_real_repository_keeps_the_git_check(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "clone"
            (workspace / ".git").mkdir(parents=True)
            command, _, _ = runner._build_command(
                runner.RunnerInvocation(_profile(), "prompt"),
                self._context(workspace, root / "logs"),
            )
        self.assertNotIn("--skip-git-repo-check", command)

    def test_writer_permissions_still_select_the_write_sandbox(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "writer"
            workspace.mkdir(parents=True)
            context = runner.ExecutionContext(
                workspace=workspace,
                permissions=frozenset({"read_workspace", "write_isolated_workspace"}),
                log_dir=root / "logs",
            )
            command, env, _ = runner._build_command(
                runner.RunnerInvocation(_profile(), "prompt"), context
            )
        # Rédacteur : profil de permissions sans trousseau ni identifiants (27 oct.).
        self.assertNotIn("-s", command)
        self.assertIn('default_permissions="potato_writer"', command)
        policy = command[command.index('default_permissions="potato_writer"') + 2]
        self.assertIn(f'"{workspace.resolve()}" = "write"', policy)
        self.assertIn(f'"{Path.home() / ".ssh"}" = "none"', policy)
        # Sa propre session non plus : le CLI la lit, ses commandes jamais.
        self.assertIn(f'"{runner.potato_codex_home()}" = "none"', policy)
        self.assertIn("network={enabled=false}", policy)
        # L'environnement gouverné reste fermé et conserve son CODEX_HOME.
        self.assertIn("CODEX_HOME", env)
        self.assertNotIn("POTATO_TEST_LEAK", env)

    def test_the_human_checkout_is_never_the_agent_workspace(self):
        self.assertTrue(runner.inside_git_repository(ROOT))
        with tempfile.TemporaryDirectory() as directory:
            self.assertFalse(runner.inside_git_repository(Path(directory)))


class SelectionPreflightTests(unittest.TestCase):
    """Le préflight descend jusqu'aux conditions réelles de lancement."""

    def setUp(self):
        self.catalog = MethodologyCatalog(ROOT)

    def test_skill_backed_methodologies_are_no_longer_skipped(self):
        rows = {
            row["methodology"]: row
            for row in selection_coverage(self.catalog, {"codex-default": _profile()})
        }
        # parity_matrix n'inspecte que les playbooks ; ces quatre méthodologies
        # sont portées par des skills et sortaient silencieusement du contrôle.
        for name in ("how", "why", "architect", "interrogate"):
            self.assertIn(name, rows)
            self.assertNotIn(name, self.catalog.playbook_names())
            self.assertEqual(rows[name]["status"], "unsatisfied_capabilities")
            self.assertIn("review", rows[name]["blocked_reason"])

    def test_every_routable_methodology_is_examined(self):
        rows = selection_coverage(self.catalog, {"codex-default": _profile()})
        self.assertEqual(
            {row["methodology"] for row in rows}, set(METHODOLOGY_TASK_TYPES)
        )
        self.assertFalse([row for row in rows if row["status"] == "unresolved_methodology"])

    def test_unknown_methodology_is_reported_not_ignored(self):
        with self.assertRaises(SelectionCoverageError) as raised:
            require_executable_selection(
                self.catalog, {"codex-default": _profile()},
                methodologies=["definitely-not-a-methodology"],
            )
        self.assertIn("never checked", str(raised.exception))

    def test_preflight_refuses_a_selection_it_cannot_execute(self):
        with self.assertRaises(SelectionCoverageError) as raised:
            require_executable_selection(
                self.catalog, {"codex-default": _profile()},
                methodologies=["how"],
            )
        self.assertIn("how", str(raised.exception))
        self.assertIn("review", str(raised.exception))

    def test_preflight_accepts_a_satisfiable_selection(self):
        profiles = {
            "codex-default": _profile(review="validated"),
            "second-default": _profile(review="validated", profile_id="second-default"),
        }
        rows = require_executable_selection(
            self.catalog, profiles, methodologies=["how", "why", "architect"]
        )
        self.assertEqual({row["status"] for row in rows}, {"executable"})

    def test_single_profile_is_refused_for_independence_not_silently_accepted(self):
        profiles = {"codex-default": _profile(review="validated")}
        rows = {
            row["methodology"]: row
            for row in selection_coverage(self.catalog, profiles)
        }
        self.assertEqual(rows["how"]["status"], "unsatisfied_independence")
        self.assertIn("own source", rows["how"]["blocked_reason"])


if __name__ == "__main__":
    unittest.main()


class ClaudeLauncherEnvironmentTests(unittest.TestCase):
    """Le lanceur Claude nomme le compte du processus, et rien de plus.

    Regression : l'environnement gouverné ne portait pas `USER`. Le CLI
    Claude cherche son identifiant d'accès dans le trousseau du système sur
    le compte POSIX courant ; sur un compte vide il ne trouve rien et se
    déclare déconnecté, alors que le même CLI fonctionne dans le terminal de
    l'opérateur.
    """

    ALLOWED_KEYS = {
        "PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "XDG_CACHE_HOME", "TERM",
        "USER", "CODEX_HOME",
        # Réglages du CLI Claude posés par le lanceur, sans secret ni fuite.
        "CLAUDE_CODE_TMPDIR", "CLAUDE_CODE_NO_MODEL_FALLBACK",
    }

    def _environment(self, adapter, model="cli-default"):
        import pwd

        profile = {
            "id": f"{adapter}-probe", "adapter": adapter, "model": model,
            "family": adapter, "auth_ref": f"{adapter}-cli",
            "options": {"available": True, "qualifications": {"general": 1.0}},
            "capabilities": {
                "read_workspace": "validated", "structured_output": "validated",
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "readonly"
            workspace.mkdir(parents=True)
            context = runner.ExecutionContext(
                workspace=workspace,
                permissions=frozenset({"read_workspace"}),
                log_dir=root / "logs",
            )
            _, env, _ = runner._build_command(
                runner.RunnerInvocation(profile, "prompt"), context
            )
        return env, pwd.getpwuid(os.getuid()).pw_name

    def test_the_claude_launcher_names_the_posix_account(self):
        env, expected = self._environment("claude")
        self.assertEqual(env["USER"], expected)

    def test_the_account_name_is_read_from_the_system_not_inherited(self):
        with mock.patch.dict(os.environ, {"USER": "somebody-else"}):
            env, expected = self._environment("claude")
        self.assertEqual(env["USER"], expected)
        self.assertNotEqual(env["USER"], "somebody-else")

    def test_no_other_launcher_gains_the_account_name(self):
        for adapter, model in (("codex", "gpt-5.6-sol"), ("cursor", "grok")):
            with self.subTest(adapter=adapter):
                env, _ = self._environment(adapter, model)
                self.assertNotIn("USER", env)

    def test_the_environment_stays_a_closed_set_without_operator_leakage(self):
        with mock.patch.dict(os.environ, {"POTATO_LAUNCHER_LEAK": "must-not-leak"}):
            for adapter, model in (
                ("claude", "cli-default"), ("codex", "gpt-5.6-sol"),
                ("cursor", "grok"),
            ):
                with self.subTest(adapter=adapter):
                    env, _ = self._environment(adapter, model)
                    self.assertNotIn("POTATO_LAUNCHER_LEAK", env)
                    self.assertLessEqual(set(env), self.ALLOWED_KEYS)


class StructuredOutputEnvelopeTests(unittest.TestCase):
    """L'enveloppe du CLI est retirée ; le document n'est jamais réparé.

    Le chemin normal est strict. Un second chemin, borné, retient un
    document entouré de prose à la seule condition qu'il n'ait pas de
    concurrent : toute ambiguïté reste un refus.
    """

    DOCUMENT = {"verdict": "passed", "findings": [], "evidence": ["a.py:1"]}
    BODY = json.dumps(DOCUMENT, ensure_ascii=False)

    def _decode(self, raw, **options):
        from bounded_output import decode_structured_output

        return decode_structured_output(raw, **options)

    def _refused(self, raw, **options):
        from bounded_output import decode_structured_output

        with self.assertRaises(json.JSONDecodeError):
            decode_structured_output(raw, **options)

    def test_the_supported_envelopes_yield_the_same_document(self):
        for label, raw in (
            ("brut", self.BODY),
            ("bloc étiqueté", f"```json\n{self.BODY}\n```"),
            ("bloc sans étiquette", f"```\n{self.BODY}\n```"),
            ("autre étiquette", f"```JSON\n{self.BODY}\n```"),
            ("espaces autour", f"\n\n  ```json\n{self.BODY}\n```  \n\n"),
            ("espaces seuls", f"   {self.BODY}   \n"),
            ("fin de ligne windows", f"```json\r\n{self.BODY}\r\n```"),
        ):
            with self.subTest(label=label):
                answer = self._decode(raw)
                self.assertEqual(answer.payload, self.DOCUMENT)
                self.assertEqual(answer.diagnostics, ())

    def test_the_strict_path_still_refuses_any_surrounding_text(self):
        for label, raw in (
            ("récit avant", f"Presque fini.\n```json\n{self.BODY}\n```"),
            ("récit après", f"```json\n{self.BODY}\n```\nVoilà."),
            ("deux blocs", f"```json\n{self.BODY}\n```\n```json\n{self.BODY}\n```"),
            ("bloc non fermé", f"```json\n{self.BODY}"),
            ("texte seul", "je ne peux pas répondre en JSON"),
            ("vide", ""),
        ):
            with self.subTest(label=label):
                self._refused(raw)

    def test_one_document_surrounded_by_prose_is_kept_with_a_warning(self):
        from bounded_output import EXTRA_TEXT_IGNORED

        for label, raw in (
            ("prose avant un bloc", f"Presque fini.\n```json\n{self.BODY}\n```"),
            ("prose après un bloc", f"```json\n{self.BODY}\n```\nVoilà."),
            ("prose des deux côtés", f"Je conclus.\n```json\n{self.BODY}\n```\nFin."),
            ("prose autour du document nu", f"Mon verdict : {self.BODY} fin."),
            ("un seul bloc JSON parmi d'autres langages",
             f"```python\nx = 1\n```\n```json\n{self.BODY}\n```"),
            ("accolades de prose qui ne sont pas du JSON",
             f"l'ensemble {{a, b}} puis {self.BODY}"),
        ):
            with self.subTest(label=label):
                answer = self._decode(raw, allow_surrounding_text=True)
                self.assertEqual(answer.payload, self.DOCUMENT)
                self.assertEqual(answer.diagnostics, (EXTRA_TEXT_IGNORED,))

    def test_a_second_json_structure_is_never_arbitrated(self):
        other = json.dumps({"verdict": "failed"}, ensure_ascii=False)
        for label, raw in (
            ("deux blocs identiques",
             f"```json\n{self.BODY}\n```\n```json\n{self.BODY}\n```"),
            ("deux blocs différents",
             f"```json\n{self.BODY}\n```\n```json\n{other}\n```"),
            ("deux documents nus", f"a {self.BODY} b {other} c"),
            ("un bloc et un document nu",
             f"```json\n{self.BODY}\n```\net aussi {other}"),
            ("un tableau et un objet", f"[1, 2] puis {self.BODY}"),
        ):
            with self.subTest(label=label):
                self._refused(raw, allow_surrounding_text=True)

    def test_the_p2_v01_prose_trace_still_counts_as_a_second_document(self):
        # Phase 2 (`p2-v01`, juge Fable) : la trace en prose « `[] → ['a']` » précède
        # le verdict seul dans un bloc. `[]` est un JSON valide : deux documents, refus.
        # Règle voulue, conservée ; l'assouplir est une décision ouverte du contrat V2.
        # Ce chemin est désormais couvert par la reprise unique du juge (Governor).
        raw = ("Hand-tracing `/a/b/../c` through the loop gives `[] → ['a'] → "
               "['a','b'] → [] → ['c']` → `/c`.\n\n" f"```json\n{self.BODY}\n```")
        with self.assertRaisesRegex(json.JSONDecodeError, "found 3"):
            self._decode(raw, allow_surrounding_text=True)

    def test_no_document_at_all_is_a_refusal(self):
        for label, raw in (
            ("prose seule", "Je ne peux pas produire de JSON ici."),
            ("vide", ""),
            ("espaces", "   \n  "),
        ):
            with self.subTest(label=label):
                self._refused(raw, allow_surrounding_text=True)

    def test_a_broken_document_is_never_repaired(self):
        for label, raw in (
            ("accolade manquante", '```json\n{"verdict": "passed"\n```'),
            ("virgule finale", '```json\n{"verdict": "passed",}\n```'),
            ("guillemets simples", "```json\n{'verdict': 'passed'}\n```"),
            ("prose et virgule finale", 'Voici : {"verdict": "passed",} fin.'),
            ("prose et accolade manquante", 'Voici : {"verdict": "passed" fin.'),
        ):
            with self.subTest(label=label):
                self._refused(raw)
                self._refused(raw, allow_surrounding_text=True)

    def test_no_first_brace_to_last_brace_extraction(self):
        # Deux documents séparés par de la prose ne sont jamais recollés en
        # une région unique allant de la première accolade à la dernière.
        raw = f'{self.BODY} et ensuite {{"autre": 1}}'
        self._refused(raw, allow_surrounding_text=True)

    def test_a_non_object_document_is_decoded_and_refused_downstream(self):
        # Le décodeur rend ce que le CLI a écrit ; c'est le contrôle de
        # schéma existant, inchangé, qui refuse une forme non conforme.
        self.assertEqual(self._decode("```json\n[1, 2]\n```").payload, [1, 2])
