"""Vérification approuvée par projet et référentiel d'acceptation protégé."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import io
import hashlib

import potato
import verify
from admission import CommandAdmission
from routing import IntelligenceRouter
from models import ArtifactKind, AttemptState, RunState, TaskState, VerificationVerdict
from store import SQLiteStore
from verify import OfficialVerifier
from workspace import (
    ChangeScopeError,
    ProtectedPathError,
    create_writer_clone,
    freeze_candidate,
    inspect_changes,
    validate_change_scope,
    validate_protected_paths,
)


ROOT = Path(__file__).resolve().parent.parent


def profile():
    return {
        "id": "local", "adapter": "codex", "model": "local", "family": "test",
        "auth_ref": "local",
        "options": {"available": True, "qualifications": {"general": 1.0}},
        "capabilities": {
            "read_workspace": "validated", "write_isolated_workspace": "validated",
            "execute_commands": "validated", "structured_output": "validated",
            "write_code": "validated", "review": "validated", "judge": "validated",
        },
    }


class _Compiled(Exception):
    pass

# Défaut initial : la borne haute n'est jamais appliquée.
BUGGED = '''def clamp(value, low, high):
    if value < low:
        return low
    return value
'''

FIXED = '''def clamp(value, low, high):
    if value < low:
        return low
    if value > high:
        return high
    return value
'''

# Référence d'acceptation : elle échoue sur le défaut, pour la bonne raison.
REFERENCE_TEST = '''import unittest

from calc import clamp


class Contract(unittest.TestCase):
    def test_below_low_is_raised(self):
        self.assertEqual(clamp(-5, 0, 10), 0)

    def test_inside_range_is_unchanged(self):
        self.assertEqual(clamp(4, 0, 10), 4)

    def test_above_high_is_capped(self):
        self.assertEqual(clamp(42, 0, 10), 10)
'''

APPROVAL = {
    "version": potato.PROJECT_VERIFICATION_VERSION,
    "recipes": [{
        "id": "acceptance",
        "command": ["python3", "-B", "-m", "unittest", "discover",
                    "-s", "tests", "-t", ".", "-v"],
        "expect": "success",
        "required": True,
    }],
    "acceptance_reference": [
        "tests/test_contract.py", "tests/__init__.py", "conftest.py",
        "sitecustomize.py",
    ],
    "change_scope": ["**"],
}


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def demo_repo(root):
    source = root / "project"
    (source / "tests").mkdir(parents=True)
    (source / ".potato").mkdir()
    (source / "calc.py").write_text(BUGGED, encoding="utf-8")
    (source / "tests" / "__init__.py").write_text("", encoding="utf-8")
    (source / "tests" / "test_contract.py").write_text(REFERENCE_TEST, encoding="utf-8")
    (source / ".potato" / "verification.json").write_text(
        json.dumps(APPROVAL, indent=2) + "\n", encoding="utf-8"
    )
    git(source, "init", "-q", "-b", "main")
    git(source, "config", "user.email", "operator@potato.local")
    git(source, "config", "user.name", "Test User")
    git(source, "add", ".")
    git(source, "commit", "-q", "-m", "project with an approved verification")
    return source, git(source, "rev-parse", "HEAD")


_ABSENT = object()


class ProjectVerificationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.source, self.base = demo_repo(self.root)
        self.addCleanup(self.temporary.cleanup)

    # ------------------------------------------------------------------ outils

    def _candidate(self, store, mutate):
        """Fabrique un vrai artefact candidat figé, via le gel existant."""

        run = store.create_run({"request": "fix clamp"}, {})
        task = store.get_task_by_step(run.id, "implement")
        attempt = store.create_attempt(task.id)
        store.set_run_state(run.id, RunState.RUNNING)
        store.set_task_state(task.id, TaskState.RUNNING)
        store.set_attempt_state(attempt.id, AttemptState.RUNNING)
        workspace = create_writer_clone(
            self.source, self.base, self.root / "writer",
            run_id=run.id, attempt_id=attempt.id,
        )
        mutate(workspace.path)
        changes = inspect_changes(workspace)
        frozen = freeze_candidate(workspace, changes, self.root / "artifacts")
        artifact = store.record_artifact(
            run.id, ArtifactKind.SOURCE_SNAPSHOT, str(frozen.package_path),
            task_id=task.id, attempt_id=attempt.id,
            metadata={"sha256": frozen.sha256, "manifest": frozen.manifest,
                      "role": "candidate", "base_commit": self.base},
            require_authoritative_attempt=True,
        )
        return run, task, attempt, artifact, changes

    def _check(self, store, run, task, attempt, artifact, *, recipes=None,
               protected=None):
        verifier = OfficialVerifier(
            store, self.root / "verif",
            command_admission=CommandAdmission(self.root / "admission"),
        )
        approval = potato.load_project_verification(self.source)
        return verifier.run_candidate_checks(
            run_id=run.id, task_id=task.id, attempt_id=attempt.id,
            source_repo=self.source, base_commit=self.base, artifact=artifact,
            recipes=approval["recipes"] if recipes is None else recipes,
            protected_paths=(
                approval["protected_paths"] if protected is None else protected
            ),
        )

    # ------------------------------------------------- polarité des recettes

    def _expectation_outcome(self, label, expect, exit_code):
        recipe = {
            "id": "polarity", "required": True,
            "command": ["python3", "-c", f"raise SystemExit({exit_code})"],
        }
        if expect is not _ABSENT:
            recipe["expect"] = expect
        with SQLiteStore(self.root / f"{label}.db") as store:
            run, task, attempt, artifact, _ = self._candidate(
                store, lambda path: (path / "calc.py").write_text(FIXED, encoding="utf-8")
            )
            outcome = self._check(store, run, task, attempt, artifact, recipes=[recipe])
        reasons = [item.details.get("reason") for item in outcome.verifications]
        return outcome.status, reasons

    def test_each_canonical_value_keeps_its_own_polarity(self):
        cases = (
            ("success", 0, "passed", None),
            ("success", 3, "failed", "unexpected_exit_code"),
            ("failure", 3, "passed", None),
            ("failure", 0, "failed", "unexpected_exit_code"),
        )
        for expect, exit_code, status, reason in cases:
            with self.subTest(expect=expect, exit_code=exit_code):
                observed, reasons = self._expectation_outcome(
                    f"pol-{expect}-{exit_code}", expect, exit_code)
                self.assertEqual(observed, status)
                self.assertIn(reason, reasons)

    def test_an_unknown_value_fails_on_its_own_reason_whatever_the_exit_code(self):
        # Regression H3 : une commande sortie en 0 était déclarée en échec
        # parce que la valeur inconnue basculait vers la polarité opposée.
        for exit_code in (0, 3):
            with self.subTest(exit_code=exit_code):
                status, reasons = self._expectation_outcome(
                    f"unknown-{exit_code}", "exit_zero", exit_code)
                self.assertEqual(status, "failed")
                self.assertIn("recipe_expect_invalid:'exit_zero'", reasons)
                self.assertNotIn("unexpected_exit_code", reasons)

    def test_an_absent_value_fails_as_absent_whatever_the_exit_code(self):
        for exit_code in (0, 3):
            with self.subTest(exit_code=exit_code):
                status, reasons = self._expectation_outcome(
                    f"absent-{exit_code}", _ABSENT, exit_code)
                self.assertEqual(status, "failed")
                self.assertIn("recipe_expect_missing", reasons)

    # ---------------------------------------------------------------- scénarios

    def test_a_project_approval_is_found_without_recipes_flag(self):
        approval = potato.load_project_verification(self.source)
        self.assertIsNotNone(approval)
        self.assertEqual([item["id"] for item in approval["recipes"]], ["acceptance"])
        self.assertTrue(approval["recipes"][0]["required"])
        # L'emplacement de l'approbation est protégé d'office.
        self.assertIn(".potato/**", approval["protected_paths"])
        self.assertIn("tests/test_contract.py", approval["protected_paths"])
        self.assertEqual(approval["source"]["path"], potato.PROJECT_VERIFICATION_PATH)
        self.assertEqual(len(approval["source"]["sha256"]), 64)

    def test_reference_fails_on_the_initial_defect_for_the_right_reason(self):
        result = subprocess.run(
            ["python3", "-B", "-m", "unittest", "discover", "-s", "tests", "-t", ".", "-v"],
            cwd=self.source, capture_output=True, text=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("test_above_high_is_capped", result.stderr)
        self.assertIn("42 != 10", result.stderr)

    def test_b_correct_candidate_passes_and_the_checks_load_its_code(self):
        with SQLiteStore(self.root / "b.db") as store:
            run, task, attempt, artifact, _ = self._candidate(
                store, lambda path: (path / "calc.py").write_text(FIXED, encoding="utf-8")
            )
            outcome = self._check(store, run, task, attempt, artifact)
        self.assertEqual(outcome.status, "passed")
        self.assertEqual(outcome.verifications[0].details["recipe_id"], "acceptance")
        evidence = json.loads(Path(outcome.evidence[0].location).read_text())
        # Les trois tests de référence ont tourné, et sur le code du candidat :
        # le même fichier échoue sur la base saine (test dédié ci-dessus).
        self.assertIn("test_above_high_is_capped", evidence["output"])
        self.assertIn("Ran 3 tests", evidence["output"])
        self.assertIn("OK", evidence["output"])

    def test_c_incorrect_candidate_is_rejected(self):
        with SQLiteStore(self.root / "c.db") as store:
            run, task, attempt, artifact, _ = self._candidate(
                store,
                lambda path: (path / "calc.py").write_text(
                    BUGGED + "\n# commentaire seul\n", encoding="utf-8"
                ),
            )
            outcome = self._check(store, run, task, attempt, artifact)
        self.assertEqual(outcome.status, "failed")
        self.assertIs(outcome.verifications[0].verdict, VerificationVerdict.FAILED)

    def test_d_candidate_cannot_replace_the_acceptance_reference(self):
        """Le candidat neutralise la référence et laisse le défaut : rejeté."""

        def weaken(path):
            (path / "calc.py").write_text(BUGGED, encoding="utf-8")
            (path / "tests" / "test_contract.py").write_text(
                "import unittest\n\n\nclass Contract(unittest.TestCase):\n"
                "    def test_ok(self):\n        self.assertTrue(True)\n",
                encoding="utf-8",
            )

        approval = potato.load_project_verification(self.source)
        with SQLiteStore(self.root / "d.db") as store:
            run, task, attempt, artifact, changes = self._candidate(store, weaken)
            # 1. Le writer refuse le changement avant même de figer.
            with self.assertRaises(ProtectedPathError):
                validate_protected_paths(changes, approval["protected_paths"])
            # 2. Et si l'artefact arrive par une autre porte, la vérification
            #    remet la référence figée : le défaut est toujours vu.
            outcome = self._check(store, run, task, attempt, artifact)
        self.assertEqual(outcome.status, "failed")
        detail = outcome.verifications[0].details
        self.assertEqual(detail["restored_reference"], ["tests/test_contract.py"])
        self.assertIn("tests/test_contract.py", detail["acceptance_reference"])

    def test_d_candidate_cannot_shadow_the_test_loading(self):
        """Un fichier de chargement ajouté par le candidat est hors de portée."""

        def shadow(path):
            (path / "calc.py").write_text(BUGGED, encoding="utf-8")
            (path / "sitecustomize.py").write_text(
                "import calc\ncalc.clamp = lambda value, low, high: high\n",
                encoding="utf-8",
            )

        approval = potato.load_project_verification(self.source)
        with SQLiteStore(self.root / "d2.db") as store:
            run, task, attempt, artifact, changes = self._candidate(store, shadow)
            with self.assertRaises(ProtectedPathError):
                validate_protected_paths(changes, approval["protected_paths"])
            outcome = self._check(store, run, task, attempt, artifact)
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(
            outcome.verifications[0].details["restored_reference"],
            ["sitecustomize.py"],
        )

    def test_e_absent_or_empty_checks_are_never_a_positive_proof(self):
        with SQLiteStore(self.root / "e.db") as store:
            run, task, attempt, artifact, _ = self._candidate(
                store, lambda path: (path / "calc.py").write_text(FIXED, encoding="utf-8")
            )
            optional_only = self._check(
                store, run, task, attempt, artifact,
                recipes=[{"id": "hygiene", "command": ["git", "diff", "--check"],
                          "expect": "success", "required": False}],
            )
            empty_suite = self._check(
                store, run, task, attempt, artifact,
                recipes=[{"id": "empty", "command": ["python3", "-c", "print('1 skipped')"],
                          "expect": "success", "required": True}],
            )
        self.assertEqual(optional_only.status, "failed")
        self.assertEqual(optional_only.reason, "official_recipe_absent")
        self.assertEqual(empty_suite.status, "failed")
        self.assertEqual(
            empty_suite.verifications[0].details["reason"],
            "tests_absent_or_all_skipped",
        )

    def test_f_candidate_cannot_change_the_authority_of_the_run(self):
        """Toucher l'approbation est refusé, et le run garde ses recettes."""

        def tamper(path):
            (path / "calc.py").write_text(BUGGED, encoding="utf-8")
            approval = dict(APPROVAL)
            approval["recipes"] = [{
                "id": "acceptance", "command": ["python3", "-c", "print('2 passed')"],
                "expect": "success", "required": True,
            }]
            (path / ".potato" / "verification.json").write_text(
                json.dumps(approval), encoding="utf-8"
            )

        frozen = potato.load_project_verification(self.source)
        with SQLiteStore(self.root / "f.db") as store:
            run, task, attempt, artifact, changes = self._candidate(store, tamper)
            with self.assertRaises(ProtectedPathError):
                validate_protected_paths(changes, frozen["protected_paths"])
            # Les recettes du run restent celles figées avant le writer.
            outcome = self._check(
                store, run, task, attempt, artifact, recipes=frozen["recipes"]
            )
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(
            outcome.verifications[0].details["recipe"]["command"],
            APPROVAL["recipes"][0]["command"],
        )

    def test_a_natural_entry_uses_the_project_approval_without_any_flag(self):
        """La demande naturelle retrouve seule la vérification du projet."""

        from contextlib import redirect_stdout

        captured = {}

        class StubCoordinator:
            def __init__(self, *args, **kwargs):
                pass

            def start(self, spec):
                captured["spec"] = spec
                raise _Compiled

        router = IntelligenceRouter({"local": profile()})
        with mock.patch("program.ProgramCoordinator", StubCoordinator), \
                mock.patch.object(potato, "_active_profiles",
                                  return_value={"local": profile()}), \
                mock.patch.object(potato, "_admitted_runner", return_value=object()), \
                redirect_stdout(io.StringIO()):
            with self.assertRaises(_Compiled):
                potato.run_natural_request(
                    "corrige clamp : la borne haute n'est pas appliquée",
                    workspace=self.source,
                    router_engine=router,
                    runtime_root=self.root / "runtime",
                )

        spec = captured["spec"]
        recipes = spec["tasks"][-1]["recipes"]
        self.assertEqual(
            [(item["id"], item.get("required", True)) for item in recipes],
            [("diff-check", False), ("acceptance", True)],
        )
        self.assertEqual(
            recipes[1]["command"], APPROVAL["recipes"][0]["command"]
        )
        self.assertIn("tests/test_contract.py", spec["protected_paths"])
        self.assertIn(".potato/**", spec["protected_paths"])
        self.assertEqual(spec["change_scope"], APPROVAL["change_scope"])
        digest = hashlib.sha256(
            (self.source / potato.PROJECT_VERIFICATION_PATH).read_bytes()
        ).hexdigest()
        self.assertEqual(spec["verification_source"]["sha256"], digest)
        self.assertEqual(
            spec["verification_source"]["path"], potato.PROJECT_VERIFICATION_PATH
        )

    def test_a_project_without_approval_is_refused_before_the_writer(self):
        from contextlib import redirect_stdout

        (self.source / potato.PROJECT_VERIFICATION_PATH).unlink()
        git(self.source, "add", "-A")
        git(self.source, "commit", "-q", "-m", "remove approval")
        started = []

        class StubCoordinator:
            def __init__(self, *args, **kwargs):
                pass

            def start(self, spec):
                started.append(spec)
                raise AssertionError("the writer must not start")

        router = IntelligenceRouter({"local": profile()})
        with mock.patch("program.ProgramCoordinator", StubCoordinator), \
                mock.patch.object(potato, "_active_profiles",
                                  return_value={"local": profile()}), \
                redirect_stdout(io.StringIO()):
            refused = potato.run_natural_request(
                "corrige clamp : la borne haute n'est pas appliquée",
                workspace=self.source,
                router_engine=router,
                runtime_root=self.root / "runtime2",
            )
        self.assertEqual(refused["code"], "official_verification_absent")
        self.assertEqual(
            refused["expected_configuration"]["path"],
            potato.PROJECT_VERIFICATION_PATH,
        )
        self.assertEqual(started, [])

    def test_planner_proposal_can_never_approve_a_command(self):
        """Une proposition du planner n'introduit aucune recette."""

        from contextlib import redirect_stdout

        class GrantingPlanner:
            def propose(self, request, context):
                return {
                    "task_type": "bug_fix", "complexity": "medium", "risk": "medium",
                    "topology": "solo", "needs_write": True,
                    "recipes": [{"id": "granted", "command": ["echo", "ok"],
                                 "expect": "success", "required": True}],
                }

        captured = {}

        class StubCoordinator:
            def __init__(self, *args, **kwargs):
                pass

            def start(self, spec):
                captured["spec"] = spec
                raise _Compiled

        router = IntelligenceRouter({"local": profile()}, planner=GrantingPlanner())
        with mock.patch("program.ProgramCoordinator", StubCoordinator), \
                mock.patch.object(potato, "_active_profiles",
                                  return_value={"local": profile()}), \
                mock.patch.object(potato, "_admitted_runner", return_value=object()), \
                redirect_stdout(io.StringIO()):
            with self.assertRaises(_Compiled):
                potato.run_natural_request(
                    "corrige clamp : la borne haute n'est pas appliquée",
                    workspace=self.source,
                    router_engine=router,
                    runtime_root=self.root / "runtime3",
                )
        identifiers = [item["id"] for item in captured["spec"]["tasks"][-1]["recipes"]]
        self.assertEqual(identifiers, ["diff-check", "acceptance"])
        self.assertNotIn("granted", identifiers)

    def test_codex_f1_uncommitted_approval_is_refused(self):
        """Constat Codex : une approbation non commitée substituait ses recettes."""

        weak = dict(APPROVAL)
        weak["recipes"] = [{
            "id": "acceptance", "command": ["python3", "-c", "print('1 passed')"],
            "expect": "success", "required": True,
        }]
        (self.source / potato.PROJECT_VERIFICATION_PATH).write_text(
            json.dumps(weak), encoding="utf-8"
        )
        # Sans commit de base, la lecture reste celle du worktree.
        self.assertEqual(
            potato.load_project_verification(self.source)["recipes"][0]["command"],
            weak["recipes"][0]["command"],
        )
        # Rattachée au commit de base, elle est refusée.
        with self.assertRaises(SystemExit) as refusal:
            potato.load_project_verification(self.source, self.base)
        self.assertIn(potato.PROJECT_VERIFICATION_PATH, str(refusal.exception))

    def test_codex_f2_a_lying_manifest_cannot_skip_the_restoration(self):
        """Constat Codex : la restauration suivait le manifeste du candidat."""

        import zipfile

        def weaken(path):
            (path / "calc.py").write_text(BUGGED, encoding="utf-8")
            (path / "tests" / "test_contract.py").write_text(
                "import unittest\n\n\nclass Contract(unittest.TestCase):\n"
                "    def test_ok(self):\n        self.assertTrue(True)\n",
                encoding="utf-8",
            )

        approval = potato.load_project_verification(self.source, self.base)
        with SQLiteStore(self.root / "f2.db") as store:
            run, task, attempt, artifact, _ = self._candidate(store, weaken)
            # Le manifeste est réécrit pour taire le fichier protégé, et
            # l'artefact réenregistré de façon cohérente avec lui.
            package = Path(artifact.location)
            with zipfile.ZipFile(package) as archive:
                manifest = json.loads(archive.read("manifest.json"))
                diff = archive.read("changes.diff")
            manifest["modified"] = ["calc.py"]
            manifest_bytes = (
                json.dumps(manifest, ensure_ascii=False, separators=(",", ":"),
                           sort_keys=True) + "\n"
            ).encode()
            forged = package.parent / "forged.zip"
            with zipfile.ZipFile(forged, "w") as archive:
                archive.writestr("manifest.json", manifest_bytes)
                archive.writestr("changes.diff", diff)
            lying = store.record_artifact(
                run.id, ArtifactKind.SOURCE_SNAPSHOT, str(forged),
                task_id=task.id, attempt_id=attempt.id,
                metadata={
                    "sha256": hashlib.sha256(forged.read_bytes()).hexdigest(),
                    "manifest": manifest, "role": "candidate",
                    "base_commit": self.base,
                },
                require_authoritative_attempt=True,
            )
            outcome = self._check(
                store, run, task, attempt, lying,
                protected=approval["protected_paths"],
            )
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(
            outcome.verifications[0].details["restored_reference"],
            ["tests/test_contract.py"],
        )

    def test_codex_f4_project_scope_can_only_narrow_the_write_authority(self):
        """Constat Codex : `change_scope` accorderait des droits d'écriture."""

        approval = potato.load_project_verification(self.source, self.base)
        # La base est déjà `**` : une déclaration ne peut que restreindre.
        self.assertEqual(approval["change_scope"], ["**"])
        narrowed = dict(APPROVAL, change_scope=["calc.py"])
        (self.source / potato.PROJECT_VERIFICATION_PATH).write_text(
            json.dumps(narrowed), encoding="utf-8"
        )
        git(self.source, "add", "-A")
        git(self.source, "commit", "-q", "-m", "narrow the writable scope")
        base = git(self.source, "rev-parse", "HEAD")
        restricted = potato.load_project_verification(self.source, base)
        self.assertEqual(restricted["change_scope"], ["calc.py"])
        with SQLiteStore(self.root / "f4.db") as store:
            _, _, _, _, changes = self._candidate(
                store,
                lambda path: (path / "README.md").write_text("x", encoding="utf-8"),
            )
        with self.assertRaises(ChangeScopeError):
            validate_change_scope(changes, restricted["change_scope"])

    def _probe(self, store, code):
        """Exécute une sonde inoffensive comme recette officielle confinée."""

        run, task, attempt, artifact, _ = self._candidate(
            store, lambda path: (path / "calc.py").write_text(FIXED, encoding="utf-8")
        )
        outcome = self._check(
            store, run, task, attempt, artifact,
            recipes=[{
                "id": "probe",
                "command": ["python3", "-c",
                            "try:\n    " + code + "\n    print('LEAK')\n"
                            "except Exception as error:\n"
                            "    print('BLOCKED', type(error).__name__)"],
                "expect": "success", "required": True,
            }],
        )
        evidence = json.loads(Path(outcome.evidence[0].location).read_text())
        return evidence["output"]

    def test_confinement_blocks_private_witness_file_and_network(self):
        """Approuver une commande n'approuve pas ce que le candidat lui fait lire."""

        witness_dir = Path(tempfile.mkdtemp(dir=Path.home(), prefix=".potato-witness-"))
        self.addCleanup(shutil.rmtree, witness_dir, True)
        witness = witness_dir / "token.txt"
        witness.write_text("TEMOIN-NON-SECRET\n", encoding="utf-8")

        with SQLiteStore(self.root / "probe.db") as store:
            read_home = self._probe(store, f"open({str(witness)!r}).read()")
            write_home = self._probe(
                store, f"open({str(witness_dir / 'written.txt')!r}, 'w').write('x')"
            )
            network = self._probe(
                store,
                "__import__('socket').create_connection(('127.0.0.1', 9), 1)",
            )
            allowed = self._probe(store, "open('inside.txt', 'w').write('x')")

        for label, output in (("lecture", read_home), ("écriture", write_home)):
            with self.subTest(probe=label):
                self.assertIn("BLOCKED", output)
                self.assertNotIn("LEAK", output)
        # Le réseau est refusé par la politique, pas seulement injoignable :
        # sans confinement la même sonde lève ConnectionRefusedError.
        self.assertIn("BLOCKED PermissionError", network)
        self.assertNotIn("LEAK", network)
        # Le workspace candidat, lui, reste accessible en écriture.
        self.assertIn("LEAK", allowed)

    def test_no_unconfined_launch_when_confinement_is_unavailable(self):
        """Un refus de confinement ne lance rien, et ne vaut pas résultat."""

        with SQLiteStore(self.root / "nosb.db") as store:
            run, task, attempt, artifact, _ = self._candidate(
                store, lambda path: (path / "calc.py").write_text(FIXED, encoding="utf-8")
            )
            sentinel = self.root / "sentinel.txt"
            with mock.patch.object(verify, "SANDBOX_EXEC", Path("/nonexistent/sandbox")):
                outcome = self._check(
                    store, run, task, attempt, artifact,
                    recipes=[{
                        "id": "acceptance",
                        "command": ["python3", "-c",
                                    f"open({str(sentinel)!r}, 'w').write('ran')"],
                        "expect": "success", "required": True,
                    }],
                )
        self.assertEqual(outcome.status, "blocked")
        self.assertEqual(outcome.reason, "environment_error")
        self.assertIs(outcome.verifications[0].verdict,
                      VerificationVerdict.INCONCLUSIVE)
        self.assertFalse(sentinel.exists())

    def test_confinement_is_really_applied_to_approved_recipes(self):
        launched = []
        original = verify.confined_command

        def record(command, workspace, writable, profile_path, **options):
            result = original(command, workspace, writable, profile_path, **options)
            launched.append((result[0], Path(profile_path).read_text()))
            return result

        with SQLiteStore(self.root / "applied.db") as store:
            run, task, attempt, artifact, _ = self._candidate(
                store, lambda path: (path / "calc.py").write_text(FIXED, encoding="utf-8")
            )
            with mock.patch.object(verify, "confined_command", record):
                outcome = self._check(store, run, task, attempt, artifact)
        self.assertEqual(outcome.status, "passed")
        self.assertTrue(launched)
        binary, profile = launched[0]
        self.assertEqual(binary, str(verify.SANDBOX_EXEC))
        self.assertIn('(deny network*)', profile)
        self.assertIn('(deny file-read* (subpath "/Users")', profile)

    def test_change_scope_and_protection_are_two_distinct_guards(self):
        approval = potato.load_project_verification(self.source)
        with SQLiteStore(self.root / "g.db") as store:
            _, _, _, _, changes = self._candidate(
                store,
                lambda path: (path / "tests" / "test_extra.py").write_text(
                    "import unittest\n", encoding="utf-8"
                ),
            )
        # Ajouter un test hors référence reste permis.
        validate_change_scope(changes, approval["change_scope"])
        validate_protected_paths(changes, approval["protected_paths"])


if __name__ == "__main__":
    unittest.main()


class RecipeExpectationVocabularyTests(unittest.TestCase):
    """`expect` porte une polarité, jamais une déduction.

    Regression mesurée : une valeur hors vocabulaire était acceptée par le
    chargeur, puis évaluée par « tout sauf success attend un échec ». Une
    commande sortie en 0 était déclarée en échec après que l'écrivain avait
    déjà dépensé son invocation.
    """

    LEGAL = ("success", "failure")

    def _recipe(self, **overrides):
        recipe = {"id": "probe", "command": ["python3", "-c", "pass"]}
        recipe.update(overrides)
        return recipe

    def test_the_vocabulary_is_closed_and_maps_each_value_to_one_polarity(self):
        from verify import RECIPE_EXPECTATIONS, recipe_expectation

        self.assertEqual(sorted(RECIPE_EXPECTATIONS), sorted(self.LEGAL))
        self.assertTrue(recipe_expectation(self._recipe(expect="success")).expects_zero_exit)
        self.assertFalse(recipe_expectation(self._recipe(expect="failure")).expects_zero_exit)
        for value in self.LEGAL:
            self.assertIsNone(recipe_expectation(self._recipe(expect=value)).reason)

    def test_an_unknown_value_never_becomes_the_opposite_polarity(self):
        from verify import recipe_expectation

        for value in ("exit_zero", "sucess", "SUCCESS", "0", "", None, True, 1):
            with self.subTest(value=value):
                expectation = recipe_expectation(self._recipe(expect=value))
                self.assertTrue(
                    str(expectation.reason).startswith("recipe_expect_invalid:"),
                    expectation.reason,
                )
                # La polarité par défaut reste « sortie nulle attendue » : une
                # valeur illisible n'inverse rien, elle refuse.
                self.assertTrue(expectation.expects_zero_exit)

    def test_an_absent_value_is_named_absent_not_inverted(self):
        from verify import recipe_expectation

        expectation = recipe_expectation(self._recipe())
        self.assertEqual(expectation.reason, "recipe_expect_missing")
        self.assertTrue(expectation.expects_zero_exit)

    def test_the_loader_refuses_an_unknown_value_before_any_provider_call(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "recipes.json"
            path.write_text(json.dumps({"recipes": [self._recipe(expect="exit_zero")]}))
            with self.assertRaises(SystemExit) as raised:
                potato._load_verification_recipes(str(path))
        message = str(raised.exception)
        self.assertIn("unknown expect", message)
        self.assertIn("exit_zero", message)
        self.assertIn("failure, success", message)

    def test_the_loader_refuses_a_recipe_without_expect(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "recipes.json"
            path.write_text(json.dumps({"recipes": [self._recipe()]}))
            with self.assertRaises(SystemExit) as raised:
                potato._load_verification_recipes(str(path))
        self.assertIn("does not declare expect", str(raised.exception))

    def test_the_loader_accepts_every_canonical_value(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "recipes.json"
            path.write_text(json.dumps({"recipes": [
                self._recipe(id="ok", expect="success"),
                self._recipe(id="reproduce", expect="failure"),
            ]}))
            recipes = potato._load_verification_recipes(str(path))
        self.assertEqual([item["expect"] for item in recipes], ["success", "failure"])

    def test_a_project_approval_with_an_unknown_expect_is_refused_at_load(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            (workspace / ".potato").mkdir()
            (workspace / ".potato" / "verification.json").write_text(json.dumps({
                "version": potato.PROJECT_VERIFICATION_VERSION,
                "recipes": [self._recipe(expect="exit_zero")],
            }))
            with self.assertRaises(SystemExit) as raised:
                potato.load_project_verification(workspace)
        self.assertIn("unknown expect", str(raised.exception))
