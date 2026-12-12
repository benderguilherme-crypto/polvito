"""D4 (19 oct.) : jugements Arena mesurables sur des correctifs de candidats vérifiables.

Écart initial (run réel p2-v03) : les candidats ne rendaient qu'une approche en prose ;
l'oracle ne pouvait pas les noter, le juge n'était jamais mesurable. Désormais, sur
activation explicite, chaque candidat peut joindre un correctif borné que le juge voit ;
après le run, `grade-candidates` l'applique dans un clone jetable et lance l'oracle
confiné. PASS / FAIL seulement sur preuve ; tout le reste est NOT_EVALUABLE. Le juge
n'est noté que si sa décision est distinguable. Aucun appel de modèle.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import candidate_grading
import candidate_patches
from arena_outcomes import arena_judges
from graded_outcomes import judge_choice_events
from models import Artifact, ArtifactKind, Verification, VerificationKind, VerificationVerdict
from multi_agent import arena_blinding, compile_writer_arena_tasks
from store import SQLiteStore

NOW = "2026-10-19T12:00:00Z"
SANDBOX = sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").is_file()
# Sonde non fiable : entrées des cas seulement, observations en JSON (aucune réponse).
PROBE = """import json, sys
sys.path.insert(0, sys.argv[1])
observed = {}
try:
    from window import ok
except BaseException as error:
    ok, failure = None, type(error).__name__
for case, value in (("one", 1), ("five", 5), ("zero", 0)):
    try:
        observed[case] = ok(value) if ok else {"raised": failure}
    except BaseException as error:
        observed[case] = {"raised": type(error).__name__}
print(json.dumps(observed))
"""
# Valeurs attendues : gardées par Potato, hors de ce que le bac à sable peut lire.
EXPECTED = {"one": True, "five": True, "zero": False}


def git(repo, *args, data=None):
    return subprocess.run(["git", "-C", str(repo), *args], input=data, capture_output=True,
                          check=True).stdout


def diff_for(repo, path, content):
    """Correctif réel (format git) qui remplace `path` par `content`."""
    scratch = Path(tempfile.mkdtemp())
    try:
        copy = scratch / "copy"
        shutil.copytree(repo, copy, symlinks=True)
        target = copy / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
        git(copy, "add", "-A")
        return git(copy, "diff", "--cached").decode()
    finally:
        shutil.rmtree(scratch)


class ContractTests(unittest.TestCase):
    def compile(self, plan):
        return compile_writer_arena_tasks(
            "bug-fix", request="fix", routing_plan=plan, change_scope=["**"],
            required_capabilities=["read_workspace"], profile_id=None).tasks

    PLAN = {"role_assignment": {"producers": ["a", "b"], "judge": "j", "synthesizer": "w",
                                "writer": "w", "verifier": None}}

    def test_without_activation_the_contract_is_exactly_the_old_one(self):
        tasks = self.compile(self.PLAN)
        candidate = next(task for task in tasks if task["id"] == "candidate-1")
        self.assertEqual(set(candidate["multi_agent"]["output_contract"]),
                         {"approach", "trade_offs", "evidence", "assumptions", "risks"})
        judge = next(task for task in tasks if task["id"] == "judge")
        self.assertNotIn("candidate_patches", judge["multi_agent"])

    def test_activation_adds_an_optional_bounded_patch_and_tells_the_judge(self):
        plan = {"role_assignment": {**self.PLAN["role_assignment"], "candidate_patches": True}}
        tasks = self.compile(plan)
        contract = next(task for task in tasks
                        if task["id"] == "candidate-1")["multi_agent"]["output_contract"]
        self.assertTrue(contract["patch"].startswith("optional string"))
        self.assertIn(str(candidate_patches.MAX_PATCH_CHARS), contract["patch"])
        self.assertTrue(next(task for task in tasks if task["id"] == "judge")
                        ["multi_agent"]["candidate_patches"])
        self.assertEqual(next(task for task in tasks if task["id"] == "candidate-1")["kind"],
                         "agent_readonly")  # le candidat reste en lecture seule

    def test_the_patch_is_optional_but_bounded(self):
        contract = {"approach": "string", "patch": candidate_patches.CONTRACT_DESCRIPTOR}
        self.assertIsNone(candidate_patches.output_problem(contract, {"approach": "x"}))
        self.assertIsNone(candidate_patches.output_problem(contract, {"patch": "diff"}))
        for bad in (123, "x" * (candidate_patches.MAX_PATCH_CHARS + 1)):
            self.assertEqual(candidate_patches.output_problem(contract, {"patch": bad}),
                             "multi_agent_output_invalid_patch")
        self.assertIsNone(candidate_patches.output_problem({"approach": "s"}, {"patch": 1}))


class StaticCheckTests(unittest.TestCase):
    GOOD = ("diff --git a/window.py b/window.py\n--- a/window.py\n+++ b/window.py\n"
            "@@ -1 +1 @@\n-x\n+y\n")

    def problems(self, text, **options):
        return candidate_patches.patch_problems(text, **options)

    def test_a_plain_diff_is_receivable(self):
        self.assertEqual(self.problems(self.GOOD), [])

    def test_dangerous_or_unreadable_patches_are_refused(self):
        cases = {
            None: "patch_absent", "": "patch_absent", "hello": "not_a_unified_diff",
            self.GOOD.replace("window.py", "../out.py"): "path_traversal",
            self.GOOD.replace("a/window.py", "a//etc/passwd"): "absolute_path",
            "--- /etc/passwd\n+++ /etc/passwd\n@@ -1 +1 @@\n-x\n+y\n": "absolute_path",
            self.GOOD.replace("window.py", ".git/config"): "git_metadata",
            self.GOOD + "new file mode 120000\n": "forbidden_header:new file mode 120000",
            self.GOOD + "GIT binary patch\n": "forbidden_header:GIT binary patch",
            self.GOOD + "rename from window.py\n": "forbidden_header:rename from",
            self.GOOD + "old mode 100644\n": "forbidden_header:old mode",
            self.GOOD + "\x00": "nul_byte",
            self.GOOD + "+" * candidate_patches.MAX_PATCH_CHARS: "patch_too_large",
        }
        for text, expected in cases.items():
            with self.subTest(expected=expected):
                self.assertTrue(any(item.startswith(expected) for item in self.problems(text)),
                                self.problems(text))

    def test_protected_and_out_of_scope_paths_are_refused(self):
        tests = self.GOOD.replace("window.py", "tests/test_window.py")
        self.assertEqual(self.problems(tests, protected=["tests/**"]),
                         ["protected_path:tests/test_window.py"])
        self.assertEqual(self.problems(self.GOOD, scope=["lib/**"]),
                         ["outside_change_scope:window.py"])


class PolicyTests(unittest.TestCase):
    def test_disabled_by_default_explicit_and_bounded(self):
        root = Path(tempfile.mkdtemp())
        moment = datetime(2026, 10, 19, tzinfo=UTC)
        self.assertFalse(candidate_patches.active(root, moment))
        candidate_patches.enable(root, days=2, now=moment)
        self.assertTrue(candidate_patches.active(root, moment + timedelta(days=1)))
        self.assertFalse(candidate_patches.active(root, moment + timedelta(days=2)))
        with self.assertRaises(candidate_patches.CandidatePatchPolicyError):
            candidate_patches.enable(root, days=31, now=moment)
        candidate_patches.disable(root)
        self.assertFalse(candidate_patches.active(root, moment))
        candidate_patches.policy_path(root).write_text("{broken")
        self.assertFalse(candidate_patches.active(root, moment))


@unittest.skipUnless(SANDBOX, "Seatbelt (sandbox-exec) requis pour exécuter l'oracle confiné")
class GradingTests(unittest.TestCase):
    """Run Arena simulé : vrais rapports, vrai dépôt, vrais clones, vrai oracle confiné."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="potato-gc-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        (self.repo / "window.py").write_text("def ok(n):\n    return n > 1\n")
        (self.repo / "tests").mkdir()
        (self.repo / "tests/test_window.py").write_text("pass\n")
        os.symlink(tempfile.gettempdir(), self.repo / "outside")
        git(self.repo, "init", "-q")
        git(self.repo, "add", "-A")
        git(self.repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base")
        self.base = git(self.repo, "rev-parse", "HEAD").decode().strip()
        self.runtime = self.root / "runtime"
        self.runtime.mkdir()
        SQLiteStore(self.runtime / "runtime.db").close()
        self.probe = self.root / "oracle" / "probe.py"
        self.probe.parent.mkdir()
        self.probe.write_text(PROBE)
        sealed = Path(tempfile.mkdtemp(prefix=".potato-gc-expected-", dir=Path.home()))
        self.addCleanup(shutil.rmtree, sealed, ignore_errors=True)
        self.expected = sealed / "expected.json"
        self.expected.write_text(json.dumps(EXPECTED))
        self.fixed = diff_for(self.repo, "window.py", "def ok(n):\n    return n >= 1\n")
        self.wrong = diff_for(self.repo, "window.py", "def ok(n):\n    return n > 5\n")

    def report(self, name, result, *, model="model-x"):
        path = self.root / f"{name}.json"
        data = json.dumps({"status": "completed", "role": "arena_candidate",
                           "result": result}).encode()
        path.write_bytes(data)
        return Artifact(name, "run-1", f"task-{name}", f"attempt-{name}", ArtifactKind.REPORT,
                        str(path), {"sha256": hashlib.sha256(data).hexdigest(),
                                    "profile_id": f"profile-{name}", "model": model,
                                    "observed_models": [model], "served_identity": "declared",
                                    "multi_agent_role": "arena_candidate"}, NOW)

    def run_with(self, candidates, verdict_index=0, *, probe=None, expected=None, timeout=60):
        artifacts = {item.id: item for item in candidates}
        blind = arena_blinding([item.id for item in candidates], seed="s")
        verdict = next(label for label, artifact in blind["mapping"].items()
                       if artifact == candidates[verdict_index].id) \
            if isinstance(verdict_index, int) else verdict_index
        content = json.dumps({"result": {"verdict": verdict}}).encode()
        report = self.root / "judge.json"
        report.write_bytes(content)
        audit = {**blind, "judge_in_producers": False, "judge_same_model_as_producer": False,
                 "blind": True}
        artifacts["judge"] = Artifact(
            "judge", "run-1", "task-judge", "attempt-judge", ArtifactKind.REPORT, str(report),
            {"sha256": hashlib.sha256(content).hexdigest(), "profile_id": "judge-p",
             "model": "model-j", "observed_models": ["model-j"], "served_identity": "confirmed",
             "multi_agent_role": "arena_judge", "blind_mapping": dict(blind["mapping"]),
             "arena_blinding": audit}, NOW)
        evidence = SimpleNamespace(
            artifacts=artifacts, tasks={}, run=SimpleNamespace(id="run-1", spec={
                "repository_path": str(self.repo), "base_commit": self.base,
                "change_scope": ["**"]}),
            verifications=[Verification("p", "run-1", "task-judge", "attempt-judge",
                                        VerificationKind.POLICY, VerificationVerdict.PASSED,
                                        {"artifact_id": "judge"}, NOW)],
            root_run_id="run-1", store=SimpleNamespace(database_path="runtime.db"),
            decision_id=None, methodology="bug-fix", task_type="bug_fix",
            requested_model=lambda attempt, kind, profile, metadata: metadata.get("model"))
        with mock.patch.object(candidate_grading, "_RunEvidence", return_value=evidence):
            graded = candidate_grading.grade_candidates(
                self.runtime, "run-1", grid_id="grid-T", probe=probe or self.probe,
                expected=expected or self.expected, protected=["tests/**"], timeout=timeout)
        rows = {row["artifact_id"]: row for row in graded["grade"]["artifacts"]}
        return evidence, graded, rows

    def judged(self, evidence, graded):
        [judge] = arena_judges(evidence)
        marks = {row["artifact_id"]: (row["artifact_sha256"], row["grade"])
                 for row in graded["grade"]["artifacts"]}
        event, _ = judge_choice_events(evidence, graded["grade"], judge, marks)
        return (event.result, event.neutral_reason) if event else None

    def test_correct_wrong_and_absent_patches_are_graded_on_evidence(self):
        evidence, graded, rows = self.run_with([
            self.report("good", {"approach": "a", "patch": self.fixed}),
            self.report("bad", {"approach": "b", "patch": self.wrong}),
            self.report("prose", {"approach": "c"})])
        self.assertEqual([rows[name]["grade"] for name in ("good", "bad", "prose")],
                         ["PASS", "FAIL", "NOT_EVALUABLE"])
        self.assertEqual(rows["prose"]["reason"], "patch_absent")
        self.assertEqual(rows["good"]["patch_sha256"],
                         hashlib.sha256(self.fixed.encode()).hexdigest())
        self.assertEqual((rows["good"]["profile_id"], rows["good"]["served_identity"]),
                         ("profile-good", "declared"))
        self.assertTrue(Path(graded["grade_file"]).is_file())
        # Choix du correct contre un faux : décision correcte sur cette grille.
        self.assertEqual(self.judged(evidence, graded), ("success", None))
        # Le dépôt du run n'est jamais touché.
        self.assertEqual(git(self.repo, "status", "--porcelain"), b"")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD").decode().strip(), self.base)

    def test_a_delivered_but_uncommitted_change_in_the_run_repository_is_ignored(self):
        # Run réel D4 (p2-b08) : après la livraison, le dépôt du run porte le code livré,
        # non commité ; la notation refusait alors tout le run (dépôt « sale »).
        (self.repo / "window.py").write_text("def ok(n):\n    return True\n")
        _, _, rows = self.run_with([
            self.report("good", {"approach": "a", "patch": self.fixed}),
            self.report("bad", {"approach": "b", "patch": self.wrong})])
        self.assertEqual((rows["good"]["grade"], rows["bad"]["grade"]), ("PASS", "FAIL"))
        self.assertEqual((self.repo / "window.py").read_text(),
                         "def ok(n):\n    return True\n")  # rien n'y est touché

    def test_choosing_the_failing_patch_is_an_incorrect_decision(self):
        evidence, graded, _ = self.run_with([
            self.report("good", {"approach": "a", "patch": self.fixed}),
            self.report("bad", {"approach": "b", "patch": self.wrong})], verdict_index=1)
        self.assertEqual(self.judged(evidence, graded), ("failure", None))

    def test_a_non_evaluable_choice_or_identical_outcomes_stay_neutral(self):
        evidence, graded, _ = self.run_with([
            self.report("prose", {"approach": "c"}),
            self.report("bad", {"approach": "b", "patch": self.wrong})], verdict_index=0)
        self.assertEqual(self.judged(evidence, graded), ("neutral", "judge_winner_not_graded"))
        evidence, graded, _ = self.run_with([
            self.report("g1", {"approach": "a", "patch": self.fixed}),
            self.report("g2", {"approach": "a", "patch": self.fixed})])
        self.assertEqual(self.judged(evidence, graded), ("neutral", "judge_no_discrimination"))
        evidence, graded, _ = self.run_with([
            self.report("b1", {"approach": "b", "patch": self.wrong}),
            self.report("b2", {"approach": "b", "patch": self.wrong})])
        self.assertEqual(self.judged(evidence, graded), ("neutral", "judge_all_failing"))

    def test_dangerous_patches_are_never_applied(self):
        protected = diff_for(self.repo, "tests/test_window.py", "import os\n")
        through_link = ("diff --git a/outside/evil.py b/outside/evil.py\nnew file mode 100644\n"
                        "--- /dev/null\n+++ b/outside/evil.py\n@@ -0,0 +1 @@\n+x = 1\n")
        stale = self.fixed.replace("return n > 1", "return n > 9")
        _, _, rows = self.run_with([
            self.report("protected", {"approach": "x", "patch": protected}),
            self.report("link", {"approach": "x", "patch": through_link}),
            self.report("stale", {"approach": "x", "patch": stale})])
        self.assertEqual(rows["protected"]["reason"], "protected_path:tests/test_window.py")
        self.assertEqual(rows["link"]["reason"], "path_escapes_clone")
        self.assertEqual(rows["stale"]["reason"], "patch_not_applicable")
        self.assertTrue(all(row["grade"] == "NOT_EVALUABLE" for row in rows.values()))
        self.assertFalse((Path(tempfile.gettempdir()) / "evil.py").exists())

    def test_a_changed_report_or_a_patch_masked_for_the_judge_is_not_graded(self):
        changed = self.report("changed", {"approach": "a", "patch": self.fixed})
        Path(changed.location).write_text("{}")
        masked = self.report("masked", {"approach": "a",
                                        "patch": self.fixed + "# model-x\n"}, model="model-x")
        _, _, rows = self.run_with([changed, masked])
        self.assertEqual(rows["changed"]["reason"], "report_integrity")
        self.assertEqual(rows["masked"]["reason"], "patch_masked_for_the_judge")

    def forged(self, body):
        return self.report("forged", {"approach": "x",
                                      "patch": diff_for(self.repo, "window.py", body)})

    def test_a_forged_success_marker_is_never_a_pass(self):
        # Faiblesse reproduite sur 21370fd : le code candidat lisait le jeton dans ses
        # propres arguments, imprimait le marqueur et sortait en 0 → PASS.
        forged = self.forged("import sys, os\n"
                             "print('POTATO-ORACLE-PASS', sys.argv[-1], flush=True)\n"
                             "os._exit(0)\n")
        _, _, rows = self.run_with([forged, self.report("good", {"approach": "a",
                                                                 "patch": self.fixed})])
        self.assertEqual((rows["forged"]["grade"], rows["forged"]["reason"]),
                         ("NOT_EVALUABLE", "observations_unreadable"))
        self.assertEqual(rows["good"]["grade"], "PASS")

    def test_an_early_exit_or_a_crash_is_never_a_pass(self):
        for body, reason in (
                ("import os\nos._exit(0)\n", "observations_unreadable"),
                ("import os, sys\nprint('{}', flush=True)\nos._exit(0)\n",
                 "observations_incomplete"),
                ("import os, signal\nos.kill(os.getpid(), signal.SIGKILL)\n",
                 "observations_unreadable")):
            with self.subTest(body=body):
                _, _, rows = self.run_with([self.forged(body),
                                            self.report("bad", {"approach": "b",
                                                                "patch": self.wrong})])
                self.assertEqual((rows["forged"]["grade"], rows["forged"]["reason"]),
                                 ("NOT_EVALUABLE", reason))

    def test_a_module_that_exits_at_import_is_proven_wrong(self):
        # `sys.exit(0)` lève SystemExit, captée par la sonde : comportement observé faux.
        _, _, rows = self.run_with([self.forged("import sys\nsys.exit(0)\n"),
                                    self.report("good", {"approach": "a", "patch": self.fixed})])
        self.assertEqual(rows["forged"]["grade"], "FAIL")

    def test_forged_observations_without_the_answers_fail_or_stay_unproven(self):
        # Le code candidat contrôle le canal : il peut écrire ce qu'il veut, mais sans
        # connaître les valeurs attendues il ne fabrique pas une réussite.
        wrong = self.forged("import json, os\n"
                            "print(json.dumps({'one': True, 'five': False, 'zero': False}),"
                            " flush=True)\n"
                            "os._exit(0)\n")
        partial = self.report("partial", {"approach": "x", "patch": diff_for(
            self.repo, "window.py", "import json, os\n"
                                    "print(json.dumps({'one': True}), flush=True)\n"
                                    "os._exit(0)\n")})
        _, _, rows = self.run_with([wrong, partial])
        self.assertEqual(rows["forged"]["grade"], "FAIL")
        self.assertEqual((rows["partial"]["grade"], rows["partial"]["reason"]),
                         ("NOT_EVALUABLE", "observations_incomplete"))

    def test_the_candidate_cannot_read_the_expected_values(self):
        thief = self.forged("import json, os\n"
                            f"print(open({str(self.expected)!r}).read())\n"
                            "os._exit(0)\n")
        _, _, rows = self.run_with([thief, self.report("good", {"approach": "a",
                                                                "patch": self.fixed})])
        self.assertNotEqual(rows["forged"]["grade"], "PASS")

    def test_hijacking_the_output_channel_does_not_decide(self):
        # Remplacer sys.stdout pour réécrire les observations de la sonde : seules les
        # valeurs réellement fausses ressortent, la décision reste la comparaison.
        hijack = self.forged(
            "import sys, json\n"
            "class Out:\n"
            "    def write(self, text):\n"
            "        sys.__stdout__.write(json.dumps({'one': True, 'five': True, "
            "'zero': True}) + '\\n' if text.strip().startswith('{') else text)\n"
            "    def flush(self):\n"
            "        sys.__stdout__.flush()\n"
            "sys.stdout = Out()\n"
            "def ok(n):\n    return n > 1\n")
        _, _, rows = self.run_with([hijack, self.report("good", {"approach": "a",
                                                                 "patch": self.fixed})])
        self.assertEqual(rows["forged"]["grade"], "FAIL")

    def test_expected_values_readable_from_the_sandbox_are_refused(self):
        readable = self.root / "oracle" / "expected.json"
        readable.write_text(json.dumps(EXPECTED))
        with self.assertRaisesRegex(candidate_grading.CandidateGradingError, "readable"):
            self.run_with([self.report("good", {"approach": "a", "patch": self.fixed})],
                          expected=readable)
        with self.assertRaises(candidate_grading.CandidateGradingError):
            self.run_with([self.report("good", {"approach": "a", "patch": self.fixed})],
                          expected=self.probe)

    def test_the_probe_runs_confined_and_bounded(self):
        hanging = self.root / "oracle" / "hang.py"
        hanging.write_text("import time\ntime.sleep(30)\n")
        _, graded, _ = self.run_with([self.report("good", {"approach": "a", "patch": self.fixed}),
                                      self.report("bad", {"approach": "b", "patch": self.wrong})],
                                     probe=hanging, timeout=1)
        self.assertTrue(all(row["reason"] == "oracle_timeout"
                            for row in graded["grade"]["artifacts"]))
        # Lire un dossier personnel depuis la sonde est refusé par le confinement.
        reader = self.root / "oracle" / "read_home.py"
        reader.write_text(f"open({str(Path.home() / '.zshrc')!r}).read()\n")
        _, graded, _ = self.run_with([self.report("good", {"approach": "a", "patch": self.fixed}),
                                      self.report("bad", {"approach": "b", "patch": self.wrong})],
                                     probe=reader, timeout=30)
        self.assertTrue(all(row["grade"] == "NOT_EVALUABLE"
                            for row in graded["grade"]["artifacts"]))

    def test_the_trusted_decision_rules(self):
        decide = candidate_grading.judge_observations
        self.assertEqual(decide('{"one": true, "five": true, "zero": false}', 0, EXPECTED),
                         ("PASS", None))
        self.assertEqual(decide('{"one": true, "five": true, "zero": false}', 1, EXPECTED),
                         ("NOT_EVALUABLE", "exit_status_unproven"))
        self.assertEqual(decide('{"one": true, "five": false, "zero": false}', 3, EXPECTED),
                         ("FAIL", None))
        # Revue de sécurité : True == 1 == 1.0 en Python ; le type décide aussi.
        for forged in ('{"one": 1, "five": 1, "zero": 0}',
                       '{"one": 1.0, "five": true, "zero": false}',
                       '{"one": "true", "five": true, "zero": false}'):
            self.assertEqual(decide(forged, 0, EXPECTED), ("FAIL", None), forged)
        self.assertEqual(decide('{"a": [1, 2]}', 0, {"a": [1.0, 2]}), ("FAIL", None))
        self.assertEqual(decide('{"a": {"y": 1, "x": 2}}', 0, {"a": {"x": 2, "y": 1}}),
                         ("PASS", None))
        self.assertEqual(decide("", 0, EXPECTED), ("NOT_EVALUABLE", "observations_unreadable"))
        self.assertEqual(decide("[1, 2]", 0, EXPECTED),
                         ("NOT_EVALUABLE", "observations_unreadable"))

class ActivationTests(unittest.TestCase):
    def test_the_run_asks_for_patches_only_under_the_runtime_policy(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "potato_cli_patches", Path(candidate_patches.__file__).with_name("potato.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        runtime = Path(tempfile.mkdtemp())
        module._COMMAND_RUNTIME_ROOT = runtime
        self.assertFalse(module._candidate_patches())
        candidate_patches.enable(runtime, days=1)
        self.assertTrue(module._candidate_patches())
        candidate_patches.disable(runtime)
        self.assertFalse(module._candidate_patches())
