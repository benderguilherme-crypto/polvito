"""Autorisation locale et adaptateurs locaux (runtime-forensics, visual-parity).

Couvre : refus sans autorisation, hors chemin ou après révocation ; une capacité
de profil ne suffit plus ; admission par le Governor et trace ; cas réellement
exécutés (processus instrumenté, rendu Chrome headless) sous confinement ;
vérification indépendante qui seule rend un parcours en lecture seule APPROVED.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import local_authority
import visual_parity
from admission import AdmittedRunner
from catalog import Catalog
from local_adapters import CHROME, HeadlessChromeDriver, LocalProcessInstrumentation
from methodology import MethodologyCatalog
from models import RunState
from phase4 import Phase4ProgramExecutor, compile_runtime_path
from playbooks import compile as compile_playbook
from program import ProgramCoordinator, ProgramTaskOutcome
from runner import RunnerResult
from store import SQLiteStore
from task_selection import plan_task_profiles, reviewed_authors
from test_multi_agent_intelligence import profiles
from verify import SANDBOX_EXEC

ROOT = Path(__file__).resolve().parents[1]
HAS_SANDBOX = SANDBOX_EXEC.is_file()


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def repository(root, files):
    repo = root / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.name", "Test User")
    git(repo, "config", "user.email", "user@example.test")
    for name, content in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(content, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "base")
    return repo, git(repo, "rev-parse", "HEAD")


class CountingInstrumentation:
    def __init__(self):
        self.calls = []

    def identity(self, context):
        self.calls.append("identity")
        return {"identity": context["contract"]["authorized_instance"]}

    def health(self, context):
        return {"healthy": True}

    def capture(self, context):
        self.calls.append("capture")
        return {"signal": "captured"}

    def cleanup(self, context):
        return {"cleaned": True}


class TrapDelegate:
    def execute(self, run, task, attempt):
        return ProgramTaskOutcome("completed", output=json.dumps({"summary": "interpreted"}))


class LocalAuthorityTests(unittest.TestCase):
    def test_parse_is_explicit_relative_and_bound_to_existing_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            repo, _ = repository(Path(directory), {"svc/run.py": "print(1)\n"})
            self.assertEqual(local_authority.parse(["runtime_instrumentation=svc/run.py"], repo),
                             [{"action": "runtime_instrumentation", "path": "svc/run.py"}])
            for value in ("runtime_instrumentation=../etc", "runtime_instrumentation=/etc",
                          "runtime_instrumentation=svc/absent.py", "shell=svc/run.py",
                          "runtime_instrumentation"):
                with self.subTest(value=value), self.assertRaises(local_authority.LocalAuthorityRefused):
                    local_authority.parse([value], repo)

    def test_require_matches_action_path_and_refuses_after_revocation(self):
        spec = {local_authority.SPEC_KEY: [{"action": "visual_render", "path": "ui"}]}
        self.assertEqual(local_authority.require(spec, [], "visual_driver", "ui")["action"],
                         "visual_render")
        self.assertEqual(local_authority.require(spec, [], "visual_driver", "ui/states")["path"], "ui")
        refusals = (
            ({}, [], "visual_driver", "ui"),                       # aucune autorisation
            (spec, [], "visual_driver", "uix"),                    # autre chemin
            (spec, [], "system_instrumentation", "ui"),            # autre action
            (spec, [], "visual_driver", "ui/../secret"),           # sortie du chemin
            (spec, [], "forge_write", "ui"),                       # pas une action locale
            (spec, [type("E", (), {"event_type": local_authority.REVOKED})()],
             "visual_driver", "ui"),                               # révoquée
        )
        for granted, events, capability, target in refusals:
            with self.subTest(capability=capability, target=target), \
                    self.assertRaises(local_authority.LocalAuthorityRefused):
                local_authority.require(granted, events, capability, target)


class LocalEffectGateTests(unittest.TestCase):
    """L'effet passe par l'autorisation du run et le Governor, jamais par un profil."""

    def _run(self, grants, *, profile_capability=False, backend=True):
        directory = tempfile.TemporaryDirectory()
        root = Path(directory.name)
        repo, base = repository(root, {"svc/run.py": "print(1)\n"})
        compiled = compile_playbook(
            "runtime-forensics", catalog=Catalog(ROOT), methodology_catalog=MethodologyCatalog(ROOT),
            request="inspect", repository_path=str(repo), base_commit=base,
            runtime_options={"authorized_instance": "svc/run.py"})
        if grants is not None:
            compiled.program_spec[local_authority.SPEC_KEY] = grants
        effects = {"id": "effects", "adapter": "fake", "model": "fake", "family": "test",
                   "auth_ref": "local", "options": {},
                   "capabilities": {"read_workspace": "validated", "structured_output": "validated",
                                    "review": "validated",
                                    **({"system_instrumentation": "validated"}
                                       if profile_capability else {})}}
        driver = CountingInstrumentation()
        with SQLiteStore(root / "runtime.db") as store:
            status = ProgramCoordinator(
                store, runtime_root=root, executor=TrapDelegate(), catalog=Catalog(ROOT),
                profiles={"effects": effects}, adapters={"runtime_instrumentation": driver},
                runner_backend=AdmittedRunner(root) if backend else None,
            ).start(compiled.program_spec)
            events = store.list_events(status.run.id)
        reservations = []
        if (root / "governor.db").exists():
            with closing(sqlite3.connect(root / "governor.db")) as connection:
                reservations = connection.execute(
                    "SELECT profile_id, class, phase FROM reservations").fetchall()
        return directory, status, events, driver, reservations

    def test_without_grant_nothing_runs_even_with_a_validated_profile_capability(self):
        # Régression : une capacité de modèle « validée » autorisait l'effet local.
        directory, status, events, driver, _ = self._run(None, profile_capability=True)
        with directory:
            self.assertEqual(driver.calls, [])
            reasons = [e.payload.get("reason") for e in events if e.event_type == "task.failed"]
            self.assertTrue(any("local_authorization_refused" in str(r) for r in reasons), reasons)
            self.assertNotEqual(status.run.state, RunState.FINISHED)

    def test_grant_for_another_path_is_refused_before_the_effect(self):
        directory, _, _, driver, _ = self._run(
            [{"action": "runtime_instrumentation", "path": "svc/other.py"}])
        with directory:
            self.assertEqual(driver.calls, [])

    def test_granted_effect_is_admitted_by_the_governor_and_traced(self):
        directory, status, events, driver, reservations = self._run(
            [{"action": "runtime_instrumentation", "path": "svc"}])
        with directory:
            self.assertEqual(driver.calls, ["identity", "capture"])
            used = [e.payload for e in events if e.event_type == local_authority.USED]
            self.assertEqual(len(used), 1)
            self.assertEqual(used[0]["target"], "svc/run.py")
            self.assertIn(("local-command", "command", "local_action:runtime_instrumentation"),
                          reservations)
            self.assertEqual(status.run.state, RunState.FINISHED)

    def test_no_governor_no_effect(self):
        directory, _, events, driver, _ = self._run(
            [{"action": "runtime_instrumentation", "path": "svc"}], backend=False)
        with directory:
            self.assertEqual(driver.calls, [])
            reasons = [str(e.payload.get("reason")) for e in events if e.event_type == "task.failed"]
            self.assertTrue(any("governor_unavailable" in r for r in reasons), reasons)

    def test_revocation_is_written_once_and_closes_the_grant(self):
        with tempfile.TemporaryDirectory() as directory, \
                SQLiteStore(Path(directory) / "runtime.db") as store:
            run = store.create_program_run({
                "workflow": "program.v2c", "base_commit": "0" * 40,
                local_authority.SPEC_KEY: [{"action": "visual_render", "path": "ui"}],
                "tasks": [{"id": "t", "kind": "integration", "objective": "o",
                           "depends_on": [], "required": True}],
            }, {})
            self.assertTrue(local_authority.revoke(store, run.id))
            self.assertFalse(local_authority.revoke(store, run.id))
            with self.assertRaises(local_authority.LocalAuthorityRefused):
                local_authority.require(run.spec, store.list_events(run.id), "visual_driver", "ui")


@unittest.skipUnless(HAS_SANDBOX, "confinement Seatbelt indisponible")
class RuntimeInstrumentationTests(unittest.TestCase):
    FILES = {
        "svc/slow.py": "def slow_sum(n):\n    total = 0\n    for i in range(n):\n"
                       "        total += sum(range(i % 300))\n    return total\n\n"
                       "print('total', slow_sum(30000))\n",
        "svc/hang.py": "import threading\nlock = threading.Lock()\n\ndef take():\n"
                       "    lock.acquire()\n    lock.acquire()\n\ntake()\n",
        "svc/escape.py": "import os, pwd, socket, pathlib\nresults = {}\n"
                         "home = pwd.getpwuid(os.getuid()).pw_dir\n"
                         "try:\n    pathlib.Path(home, 'potato-escape-probe').write_text('x')\n"
                         "    results['home_write'] = True\nexcept OSError:\n    results['home_write'] = False\n"
                         "try:\n    os.listdir('/Users')\n    results['users_read'] = True\n"
                         "except OSError:\n    results['users_read'] = False\n"
                         "try:\n    socket.create_connection(('1.1.1.1', 443), timeout=3).close()\n"
                         "    results['network'] = True\nexcept OSError:\n    results['network'] = False\n"
                         "print(results)\n",
    }

    def capture(self, script, timeout=5):
        directory = tempfile.TemporaryDirectory()
        root = Path(directory.name)
        repo, base = repository(root, self.FILES)
        adapter = LocalProcessInstrumentation()
        context = {"repository_path": str(repo), "base_commit": base,
                   "evidence_dir": str(root / "evidence")}
        result = Phase4ProgramExecutor.run_runtime_forensics(
            adapter, {"authorized_instance": script, "timeout_seconds": timeout}, context)
        return directory, root, result, adapter

    def test_profile_names_the_hot_function_from_a_real_process(self):
        directory, root, result, adapter = self.capture("svc/slow.py")
        with directory:
            capture = result["capture"]
            self.assertEqual(capture["exit_code"], 0)
            self.assertFalse(capture["hung"])
            self.assertIn("total", capture["stdout_tail"])
            hot = capture["project_profile_by_cumulative_time"]
            self.assertIn("slow_sum", [row["function"] for row in hot])
            self.assertTrue(all(not row["file"].startswith("/") for row in hot))
            self.assertIsNone(adapter.root)  # copie figée détruite

    def test_a_hung_process_is_stopped_with_its_stacks(self):
        directory, _, result, _ = self.capture("svc/hang.py", timeout=3)
        with directory:
            capture = result["capture"]
            self.assertTrue(capture["hung"])
            self.assertIn('File "svc/hang.py", line 6 in take', capture["stacks_at_timeout"])

    def test_the_instrumented_process_is_confined(self):
        directory, _, result, _ = self.capture("svc/escape.py")
        with directory:
            self.assertIn("'home_write': False", result["capture"]["stdout_tail"])
            self.assertIn("'users_read': False", result["capture"]["stdout_tail"])
            self.assertIn("'network': False", result["capture"]["stdout_tail"])
            self.assertFalse((Path.home() / "potato-escape-probe").exists())

    def test_files_planted_by_the_confined_process_are_never_followed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            secret = root / "secret.txt"
            secret.write_text("PRIVATE-TOKEN-42", encoding="utf-8")
            plant = ("import os, pathlib\n"
                     "capture = pathlib.Path.cwd().parents[1] / 'capture'\n"
                     "for name in ('stacks.txt', 'profile.pstats'):\n"
                     "    target = capture / name\n"
                     "    if target.exists() or target.is_symlink():\n"
                     "        target.unlink()\n"
                     f"    os.symlink({str(secret)!r}, target)\n")
            repo, base = repository(root, {**self.FILES, "svc/plant.py": plant})
            evidence = root / "evidence"
            result = Phase4ProgramExecutor.run_runtime_forensics(
                LocalProcessInstrumentation(),
                {"authorized_instance": "svc/plant.py", "timeout_seconds": 5},
                {"repository_path": str(repo), "base_commit": base, "evidence_dir": str(evidence)})
            self.assertNotIn("PRIVATE-TOKEN-42", json.dumps(result))
            for path in evidence.rglob("*") if evidence.exists() else ():
                self.assertNotIn(b"PRIVATE-TOKEN-42", path.read_bytes())

    def test_fifos_and_hard_links_in_the_capture_are_refused_without_blocking(self):
        import os
        from local_adapters import _hostile_file

        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory) / "capture"
            folder.mkdir()
            secret = Path(directory) / "secret.txt"
            secret.write_text("PRIVATE", encoding="utf-8")
            os.mkfifo(folder / "stacks.txt")
            os.link(secret, folder / "result.json")
            (folder / "ok.txt").write_text("fine", encoding="utf-8")
            self.assertIsNone(_hostile_file(folder / "stacks.txt", folder, 1000))
            self.assertIsNone(_hostile_file(folder / "result.json", folder, 1000))
            self.assertIsNone(_hostile_file(folder / "ok.txt", folder, 2))
            self.assertEqual(_hostile_file(folder / "ok.txt", folder, 1000), b"fine")

    def test_the_live_checkout_is_never_read(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, base = repository(root, self.FILES)
            (repo / "svc/slow.py").write_text("print('live checkout')\n", encoding="utf-8")
            result = Phase4ProgramExecutor.run_runtime_forensics(
                LocalProcessInstrumentation(),
                {"authorized_instance": "svc/slow.py", "timeout_seconds": 5},
                {"repository_path": str(repo), "base_commit": base,
                 "evidence_dir": str(root / "evidence")})
            self.assertIn("total", result["capture"]["stdout_tail"])


@unittest.skipUnless(HAS_SANDBOX and CHROME.is_file(), "Chrome headless ou Seatbelt indisponible")
class HeadlessVisualTests(unittest.TestCase):
    PAGE = ('<html><body style="margin:0;background:#fff"><div style="width:{w}px;'
            'height:40px;background:#3366cc"></div></body></html>')

    def _repo_with_baseline(self, root):
        repo, base = repository(root, {"ui/login.html": self.PAGE.format(w=120)})
        driver = HeadlessChromeDriver()
        context = {"repository_path": str(repo), "base_commit": base,
                   "contract": {"states": "ui", "viewport": [300, 200]}}
        driver.launch(context)
        driver.capture({**context, "states": driver.states(context)})
        (repo / "baseline").mkdir()
        shutil.copy(driver.copy / driver.CANDIDATE / "login.png", repo / "baseline/login.png")
        driver.cleanup(context)
        visual_parity.freeze(repo, "baseline")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "baseline")
        return repo

    def _compare(self, repo, root, label):
        evidence = root / label
        result = Phase4ProgramExecutor.run_visual(
            HeadlessChromeDriver(), {"states": "ui", "viewport": [300, 200]},
            {"repository_path": str(repo), "base_commit": git(repo, "rev-parse", "HEAD"),
             "evidence_dir": str(evidence)})
        return result, evidence

    def test_identical_render_matches_and_a_drift_is_measured_with_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = self._repo_with_baseline(root)
            baseline = (repo / "baseline/login.png").read_bytes()
            same, _ = self._compare(repo, root, "same")
            self.assertTrue(same["match"], json.dumps(same["images"]))
            self.assertEqual(same["images"][0]["differing_pixels"], 0)
            (repo / "ui/login.html").write_text(self.PAGE.format(w=122), encoding="utf-8")
            git(repo, "commit", "-qam", "drift")
            drift, evidence = self._compare(repo, root, "drift")
            self.assertFalse(drift["match"])
            self.assertGreater(drift["images"][0]["differing_pixels"], 0)
            self.assertTrue((evidence / "login.png.diff.png").is_file())
            self.assertEqual((repo / "baseline/login.png").read_bytes(), baseline)
            self.assertFalse(drift["baseline_rewritten"])

    def test_a_tampered_baseline_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = self._repo_with_baseline(root)
            (repo / "baseline/login.png").write_bytes(b"\x89PNG\r\n\x1a\nforged")
            git(repo, "commit", "-qam", "tamper")
            with self.assertRaises(visual_parity.VisualParityError):
                self._compare(repo, root, "tampered")


class StableRenderTests(unittest.TestCase):
    """Sans navigateur : seule la règle de stabilité des captures est éprouvée."""

    @staticmethod
    def png(blue_rows):
        pixels = bytearray()
        for row in range(4):
            pixels += (b"\x33\x66\xcc\xff" if row in blue_rows else b"\xff\xff\xff\xff") * 4
        return visual_parity.encode_png(visual_parity.Image(4, 4, bytes(pixels)))

    def driver(self, frames):
        driver = HeadlessChromeDriver()
        sequence = iter(frames)
        driver._render = lambda *args: next(sequence)
        return driver

    def test_a_torn_frame_is_never_kept(self):
        good, torn = self.png({0, 1}), self.png({0})
        content, attempts = self.driver([torn, good, good])._stable_render(
            Path("login.html"), None, None, None, None, 4, 4)
        self.assertEqual(content, good)
        self.assertEqual(attempts, 3)

    def test_no_two_identical_frames_is_a_refusal(self):
        from local_adapters import LocalAdapterError

        frames = [self.png({0}), self.png({0, 1}), self.png({1}), self.png({2})]
        with self.assertRaisesRegex(LocalAdapterError, "capture_unstable"):
            self.driver(frames)._stable_render(Path("login.html"), None, None, None, None, 4, 4)


class GovernedReadonlyPathTests(unittest.TestCase):
    """Un parcours Phase 4 en lecture seule n'est APPROVED que par sa vérification."""

    def test_the_prototype_decision_has_a_single_bounded_repair(self):
        tasks = {task["id"]: task for task in compile_runtime_path("prototype", request="x").tasks}
        first, repair = tasks["final-verification"], tasks["candidate-repair"]
        final = tasks["final-verification-repair"]
        self.assertEqual(first["multi_agent"]["repair_continuation"], "candidate-repair")
        self.assertEqual(repair["multi_agent"]["role"], "repair_producer")
        self.assertEqual(repair["multi_agent"]["repaired_task"], "decide")
        # Les exécutions enregistrées sont transmises ; aucune nouvelle exécution.
        self.assertIn("observe", repair["depends_on"])
        self.assertEqual([t for t in tasks.values() if t.get("phase4_action") == "prototype.observe"],
                         [tasks["observe"]])
        self.assertEqual(final["multi_agent"]["reviewed_task"], "candidate-repair")
        self.assertTrue(final["phase4_terminal"])
        self.assertTrue(Phase4ProgramExecutor.playbook_is_wired("prototype"))
        assignment, _ = plan_task_profiles(
            list(tasks.values()), ["alpha", "beta"], profiles(), task_type="investigation")
        self.assertNotEqual(assignment["final-verification-repair"], assignment["candidate-repair"])

    def test_readonly_paths_end_with_an_independent_verifier(self):
        for name, reviewed in (("trace-forensics", "synthesize"), ("prototype", "decide"),
                               ("runtime-forensics", "diagnose")):
            with self.subTest(name=name):
                path = compile_runtime_path(name, request="x", options={"authorized_instance": "a.py"})
                verifier = next(task for task in path.tasks if task["id"] == "final-verification")
                self.assertEqual(verifier["multi_agent"]["role"], "final_verifier")
                self.assertEqual(verifier["multi_agent"]["reviewed_task"], reviewed)
                self.assertTrue(verifier["phase4_terminal"])
                self.assertTrue(Phase4ProgramExecutor.playbook_is_wired(name))
                assignment, _ = plan_task_profiles(
                    path.tasks, ["alpha", "beta"], profiles(), task_type="investigation")
                self.assertNotEqual(assignment[verifier["id"]], assignment[reviewed])
                # Réel (prototype, 28 oct.) : l'auteur de « question », placé derrière
                # l'étape mécanique « scratch », recevait la vérification et le
                # lancement refusait le run. Tout auteur amont est exclu.
                graph = {task["id"]: task for task in path.tasks}
                for author in reviewed_authors(verifier, graph) & set(assignment):
                    self.assertNotEqual(assignment[verifier["id"]], assignment[author], author)
        diagnose = compile_runtime_path("runtime-forensics", request="x").tasks[1]
        self.assertEqual(diagnose["depends_on"], ["forensics"])
        self.assertEqual(compile_runtime_path("visual-parity", request="x").tasks[0]["kind"], "verify")

    def test_technical_writing_is_verified_by_another_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            repo, base = repository(Path(directory), {"lib.py": "def f(x=1):\n    return x\n"})
            tasks = compile_playbook(
                "technical-writing", catalog=Catalog(ROOT),
                methodology_catalog=MethodologyCatalog(ROOT),
                request="Écris la documentation technique de lib", repository_path=str(repo),
                base_commit=base).program_spec["tasks"]
            self.assertEqual([task["id"] for task in tasks],
                             ["analyse", "final-verification", "candidate-repair",
                              "final-verification-repair"])
            self.assertEqual(tasks[1]["multi_agent"]["reviewed_task"], "analyse")
            assignment, _ = plan_task_profiles(tasks, ["alpha", "beta"], profiles(),
                                               task_type="feature")
            self.assertNotEqual(assignment["analyse"], assignment["final-verification"])
            self.assertNotEqual(assignment["candidate-repair"],
                                assignment["final-verification-repair"])

    def test_a_step_whose_text_routes_to_swarm_still_runs_as_a_single_step(self):
        # W2 pt-1 : « decide » routée en swarm d'après son texte, refusée avant tout appel.
        request = "analyse tout ce système : sécurité, tests, architecture et performance"
        directory, status, summary, _ = self._trace_run("passed", request=request)
        with directory:
            self.assertEqual(status.run.state, RunState.FINISHED)
            self.assertEqual(summary["result"], "approved")

    def test_a_pinned_step_whose_text_asks_for_a_comparison_runs_with_two_models(self):
        # Réel, prototype du 28 oct. : « compare au moins deux approches » routait
        # l'étape en arène ; avec deux modèles, aucun juge indépendant : refus avant
        # tout appel. Le profil épinglé par le plan affiché tient l'étape seul.
        request = "compare au moins deux approches et mesure leur temps"
        directory = tempfile.TemporaryDirectory()
        with directory:
            root = Path(directory.name)
            repo, base = repository(root, {"trace.jsonl": "{}\n", "app.py": "x = 1\n"})
            spec = compile_playbook(
                "trace-forensics", catalog=Catalog(ROOT),
                methodology_catalog=MethodologyCatalog(ROOT), request=request,
                repository_path=str(repo), base_commit=base).program_spec
            pool = {key: value for key, value in profiles().items() if key in {"alpha", "beta"}}
            assignment, _ = plan_task_profiles(spec["tasks"], list(pool), pool,
                                               task_type="investigation")
            for task in spec["tasks"]:
                if task["id"] in assignment:
                    task["profile"] = assignment[task["id"]]
            spec["model_selection"] = list(pool)
            runtime = root / "runtime"
            runtime.mkdir()
            with SQLiteStore(runtime / "runtime.db") as store:
                coordinator = ProgramCoordinator(
                    store, profiles=pool, runtime_root=runtime,
                    runner_backend=AdmittedRunner(runtime, backend=StepBackend("passed")),
                    catalog=Catalog(ROOT))
                status = coordinator.start(spec)
                self.assertEqual(status.run.state, RunState.FINISHED)
                self.assertEqual(coordinator.outcome(status.run.id)["result"], "approved")

    def test_technical_writing_runs_with_its_frozen_feature_plan(self):
        # W2 tw-1 : plan figé de type « feature » (lecture seule) refusé avant tout appel.
        from routing import IntelligenceRouter

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, base = repository(root, {"lib.py": "def f(x=1):\n    return x\n"})
            request = "Écris la documentation technique de lib"
            from dataclasses import replace

            # Forme réellement figée dans le run tw-1 : feature, solo, sans écriture.
            plan = replace(IntelligenceRouter(profiles()).plan(request, workspace=str(repo)),
                           task_type="feature", topology="solo", needs_write=False,
                           execution_status="supported")
            compiled = compile_playbook(
                "technical-writing", catalog=Catalog(ROOT),
                methodology_catalog=MethodologyCatalog(ROOT), request=request,
                repository_path=str(repo), base_commit=base, routing_plan=plan.as_dict())
            runtime = root / "runtime"
            runtime.mkdir()
            backend = WriterBackend(source="lib.py:1")
            with SQLiteStore(runtime / "runtime.db") as store:
                coordinator = ProgramCoordinator(
                    store, profiles=profiles(), runtime_root=runtime,
                    runner_backend=AdmittedRunner(runtime, backend=backend),
                    catalog=Catalog(ROOT))
                status = coordinator.start(compiled.program_spec)
                self.assertEqual(coordinator.outcome(status.run.id)["result"], "approved")

    def test_a_contradicted_document_is_refused_then_corrected_once(self):
        # W2 tw-1 : refus terminal sur des affirmations fausses. Une source qui
        # n'existe pas à la révision est refusée par le core ; la correction unique
        # la remplace ; une review neuve approuve.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, base = repository(root, {"lib.py": "def f(x=1):\n    return x\n"})
            compiled = compile_playbook(
                "technical-writing", catalog=Catalog(ROOT),
                methodology_catalog=MethodologyCatalog(ROOT),
                request="Écris la documentation technique de lib", repository_path=str(repo),
                base_commit=base)
            runtime = root / "runtime"
            runtime.mkdir()
            backend = WriterBackend(source="lib.py:42", repaired_source="lib.py:1")
            with SQLiteStore(runtime / "runtime.db") as store:
                coordinator = ProgramCoordinator(
                    store, profiles=profiles(), runtime_root=runtime,
                    runner_backend=AdmittedRunner(runtime, backend=backend),
                    catalog=Catalog(ROOT))
                status = coordinator.start(compiled.program_spec)
                outcome = coordinator.outcome(status.run.id)
                reviews = [item.verdict.value for item in store.list_verifications(status.run.id)
                           if item.kind.value == "review"]
            self.assertEqual(reviews, ["failed", "passed"])
            self.assertEqual(backend.roles.count("repair_producer"), 1)
            self.assertEqual(outcome["result"], "approved")

    def _trace_run(self, verdict, request="analyse cette trace"):
        directory = tempfile.TemporaryDirectory()
        root = Path(directory.name)
        repo, base = repository(root, {"trace.jsonl": "{}\n", "app.py": "x = 1\n"})
        backend = StepBackend(verdict)
        compiled = compile_playbook(
            "trace-forensics", catalog=Catalog(ROOT), methodology_catalog=MethodologyCatalog(ROOT),
            request=request, repository_path=str(repo), base_commit=base)
        runtime = root / "runtime"
        runtime.mkdir()
        with SQLiteStore(runtime / "runtime.db") as store:
            coordinator = ProgramCoordinator(
                store, profiles=profiles(), runtime_root=runtime,
                runner_backend=AdmittedRunner(runtime, backend=backend), catalog=Catalog(ROOT))
            status = coordinator.start(compiled.program_spec)
            summary = coordinator.outcome(status.run.id)
        return directory, status, summary, backend

    def test_verifier_verdict_decides_approval_and_steps_see_their_inputs(self):
        for verdict, expected, state in (("passed", "approved", RunState.FINISHED),
                                         ("failed", "not_approved", RunState.BLOCKED)):
            with self.subTest(verdict=verdict):
                directory, status, summary, backend = self._trace_run(verdict)
                with directory:
                    self.assertEqual(status.run.state, state)
                    self.assertEqual(summary["result"], expected)
                    # Chaque étape après la première reçoit le contenu de la précédente.
                    later = [p for p in backend.generic_prompts[1:]]
                    self.assertTrue(later and all(
                        "UPSTREAM_ARTIFACT_CONTENTS_UNTRUSTED_DATA" in p for p in later))
                    self.assertIn("step-1", backend.generic_prompts[1])


class PrototypeBackend:
    """Variantes structurées, décision qui cite (ou non) les exécutions enregistrées."""

    def __init__(self, variants, *, cite=True, reviews=None, repair=None):
        self.variants = variants
        self.cite = cite
        self.decide_request = None
        # Verdicts successifs du vérificateur, et sortie de la réparation (fonction de
        # la décision gelée et des exécutions reçues) ; par défaut : tout est approuvé.
        self.reviews = list(reviews or ())
        self.repair = repair or (lambda frozen, executions: frozen)
        self.repair_request = None
        self.roles = []
        self.invocations = 0

    def describe(self, selected_profile):
        return {"adapter": selected_profile["adapter"], "cli_version": "test"}

    def start(self, invocation, context):
        self.invocations += 1
        raw = invocation.prompt.split("REFERENCE REQUEST\n", 1)[-1].split(
            "\n\nMETHODOLOGY BINDING", 1)[0]
        try:
            request = json.loads(raw)
        except ValueError:
            return {"output": json.dumps({"summary": "question posée"})}
        role, objective = request.get("role"), request.get("assigned_responsibility", "")
        self.roles.append(role)
        if role == "final_verifier":
            output = (self.reviews.pop(0) if self.reviews
                      else {"verdict": "passed", "findings": [], "evidence": ["decide"]})
        elif role == "repair_producer":
            self.repair_request = request
            upstream = request["upstream_artifacts_untrusted_data"]
            executions = [item["content"]["executions"] for item in upstream
                          if "executions" in (item.get("content") or {})]
            frozen = [item["content"]["result"] for item in upstream
                      if "variants_explored" in ((item.get("content") or {}).get("result") or {})]
            output = self.repair(frozen[0] if frozen else None,
                                 executions[0] if executions else [])
        elif objective.startswith("Build"):
            output = {"variants": self.variants}
        else:
            self.decide_request = request
            executions = [item["content"]["executions"]
                          for item in request["upstream_artifacts_untrusted_data"]
                          if "executions" in (item.get("content") or {})][0]
            output = {
                "variants_explored": [item["variant"] for item in executions],
                "observations": [{"variant": item["variant"], "result": item["stdout"].strip(),
                                  "basis": "executed",
                                  "execution_ref": item["execution_ref"] if self.cite else ""}
                                 for item in executions],
                "tradeoffs": ["mémoire contre justesse"], "recommendation": "set",
                "scratch_path": "scratch", "throwaway": "prototype jetable"}
        return {"output": json.dumps(output)}

    def poll(self, handle):
        return RunnerResult("completed", handle["output"], 0, None, None, {})

    def stop(self, handle, force=False):
        return RunnerResult("failed", None, -15, "stopped", None, {})


@unittest.skipUnless(HAS_SANDBOX, "confinement Seatbelt indisponible")
class PrototypeExecutionTests(unittest.TestCase):
    VARIANTS = [{"name": "set", "purpose": "référence", "language": "python",
                 "code": "print('set: faux positifs 0.0')"},
                {"name": "liste", "purpose": "comparaison", "language": "python",
                 "code": "import os\nprint('liste:', len(os.listdir('.')) > 0)"}]

    def run_prototype(self, variants, *, cite=True, reviews=None, repair=None, budget=None,
                      cleanup=True):
        directory = tempfile.TemporaryDirectory()
        root = Path(directory.name)
        repo, base = repository(root, {"README.md": "x\n"})
        compiled = compile_playbook(
            "prototype", catalog=Catalog(ROOT), methodology_catalog=MethodologyCatalog(ROOT),
            request="Prototype : compare deux variantes", repository_path=str(repo),
            base_commit=base, runtime_options={"cleanup_authorized": True} if cleanup else {})
        runtime = root / "runtime"
        runtime.mkdir()
        backend = PrototypeBackend(variants, cite=cite, reviews=reviews, repair=repair)
        runner = AdmittedRunner(runtime, backend=backend)
        if budget is not None:
            runner.governor.config = {
                "run": {"invocations": budget, "concurrency": 4, "retries": 0},
                "adhoc": {"invocations": 0}, "planning": {"invocations": 0}}
        with SQLiteStore(runtime / "runtime.db") as store:
            coordinator = ProgramCoordinator(
                store, profiles=profiles(), runtime_root=runtime,
                runner_backend=runner, catalog=Catalog(ROOT))
            status = coordinator.start(compiled.program_spec)
            outcome = coordinator.outcome(status.run.id)
            events = store.list_events(status.run.id)
            commands = [item for item in store.list_verifications(status.run.id)
                        if item.kind.value == "command"]
        return directory, outcome, events, commands, backend

    def test_without_cleanup_authority_the_scratch_is_kept_and_the_prototype_ends(self):
        directory, outcome, _, commands, _ = self.run_prototype(self.VARIANTS, cleanup=False)
        with directory:
            self.assertEqual(outcome["result"], "approved")
            self.assertEqual(len(commands), 2)
            scratch = list((Path(directory.name) / "runtime" / "scratch").iterdir())
            self.assertEqual(len(scratch), 1, "rien n'est supprimé sans autorisation")

    def test_variants_really_run_and_the_decision_cites_their_executions(self):
        directory, outcome, _, commands, backend = self.run_prototype(self.VARIANTS)
        with directory:
            self.assertEqual(outcome["result"], "approved")
            self.assertEqual(len(commands), 2)
            self.assertEqual(commands[0].details["stdout"].strip(), "set: faux positifs 0.0")
            self.assertIn("liste: True", commands[1].details["stdout"])

    def test_observations_without_recorded_execution_are_refused(self):
        directory, outcome, events, _, _ = self.run_prototype(self.VARIANTS, cite=False)
        with directory:
            self.assertEqual(outcome["result"], "not_approved")
            self.assertTrue(any(event.event_type == "verification.core_findings_override"
                                for event in events))

    def test_a_variant_cannot_reach_the_next_one_and_its_output_is_bounded(self):
        # Revue de sécurité : écrire hors de sa copie, ou inonder la sortie.
        tamper = ("import glob, os\n"
                  "hits = []\n"
                  "own = os.path.realpath('.')\n"
                  "for path in glob.glob('../*') + glob.glob('/private/var/folders/*/*/T/potato-variant-*/*'):\n"
                  "    if os.path.realpath(path) == own:\n"
                  "        continue\n"
                  "    try:\n"
                  "        open(os.path.join(path, 'planted') if os.path.isdir(path) else path, 'w').write('x')\n"
                  "        hits.append(path)\n"
                  "    except OSError:\n"
                  "        pass\n"
                  "print('écritures hors copie :', len(hits), hits)\n")
        probe = ("import glob, subprocess, sys\n"
                 "seen = [p for p in glob.glob('/private/var/folders/*/*/T/potato-variant-*/*')\n"
                 "        if not p.endswith('.py')]\n"
                 "readable = []\n"
                 "for path in seen:\n"
                 "    try:\n"
                 "        open(path).read(1)\n"
                 "        readable.append(path)\n"
                 "    except OSError:\n"
                 "        pass\n"
                 "try:\n"
                 "    subprocess.Popen(['/bin/sleep', '30'], start_new_session=True)\n"
                 "    forked = True\n"
                 "except OSError:\n"
                 "    forked = False\n"
                 "print('lisibles', readable, 'fork', forked, flush=True)\n")
        flood = "import sys\nsys.stdout.write('x' * 50_000_000)\n"
        variants = [{"name": "tamper", "purpose": "p", "language": "python", "code": tamper},
                    {"name": "probe", "purpose": "p", "language": "python", "code": probe},
                    {"name": "flood", "purpose": "p", "language": "python", "code": flood}]
        directory, _, _, commands, _ = self.run_prototype(variants)
        with directory:
            self.assertIn("écritures hors copie : 0 []", commands[0].details["stdout"])
            self.assertIn("lisibles [] fork False", commands[1].details["stdout"])
            self.assertLessEqual(len(commands[2].details["stdout"]), 6000)
            self.assertNotEqual(commands[2].details["exit_code"], 0)

    # W2-R1 pt-3 : variantes et mesures justes, décision refusée pour une citation
    # inexacte et des affirmations non sourcées, sans réparation possible.
    BLOCKING = {"verdict": "failed", "evidence": ["decide"], "findings": [{
        "id": "R1", "severity": "blocking",
        "statement": "La décision affirme une borne de mémoire qu'aucune exécution ne mesure.",
        "obligation": "décider depuis les exécutions enregistrées",
        "contested": "tradeoffs[0]", "reference": "observe",
        "impact": "une affirmation non sourcée devient une conclusion",
        "resolution": "retirer l'affirmation ou la sourcer par une exécution"}]}

    @staticmethod
    def corrected(frozen, executions):
        # La réparation garde les exécutions réelles et retire l'affirmation contestée.
        return {**frozen, "tradeoffs": ["justesse mesurée ; mémoire non mesurée"]}

    def test_a_refused_decision_is_repaired_once_without_rerunning_variants(self):
        directory, outcome, events, commands, backend = self.run_prototype(
            self.VARIANTS, reviews=[self.BLOCKING], repair=self.corrected, budget=10)
        with directory:
            self.assertEqual(outcome["result"], "approved")
            self.assertEqual(len(commands), 2)  # les variantes ne sont pas relancées
            self.assertEqual(backend.roles.count("repair_producer"), 1)
            self.assertEqual(backend.roles.count("final_verifier"), 2)
            self.assertEqual(sum(event.event_type == "run.repair_activated" for event in events), 1)
            # Le réparateur reçoit le refus exact et les exécutions enregistrées.
            self.assertIn("R1", json.dumps(backend.repair_request, ensure_ascii=False))
            refs = {item.id for item in commands}
            received = json.dumps(backend.repair_request["upstream_artifacts_untrusted_data"])
            self.assertTrue(all(ref in received for ref in refs))

    def test_a_repair_refused_again_fails_safely_without_a_third_generation(self):
        directory, outcome, _, commands, backend = self.run_prototype(
            self.VARIANTS, reviews=[self.BLOCKING, self.BLOCKING], repair=self.corrected, budget=10)
        with directory:
            self.assertEqual(outcome["result"], "not_approved")
            self.assertEqual(backend.roles.count("repair_producer"), 1)
            self.assertEqual(backend.roles.count("final_verifier"), 2)
            self.assertEqual(len(commands), 2)

    def test_a_falsified_quote_in_the_repair_is_refused_even_if_the_review_passes(self):
        def forged(frozen, executions):
            return {**frozen, "tradeoffs": [
                "Code exact (README.md:1) : `return compute_total(rows)` garantit la borne."]}

        directory, outcome, events, _, backend = self.run_prototype(
            self.VARIANTS, reviews=[self.BLOCKING], repair=forged, budget=10)
        with directory:
            self.assertEqual(outcome["result"], "not_approved")
            overrides = [event.payload["findings"] for event in events
                         if event.event_type == "verification.core_findings_override"]
            self.assertTrue(any(code.startswith("CORE-QUOTE") for codes in overrides
                                for code in codes), overrides)

    def test_a_repair_inventing_an_execution_is_refused(self):
        def invented(frozen, executions):
            return {**frozen, "observations": [*frozen["observations"], {
                "variant": "bitset", "result": "0 faux positif", "basis": "executed",
                "execution_ref": ""}]}

        directory, outcome, _, commands, _ = self.run_prototype(
            self.VARIANTS, reviews=[self.BLOCKING], repair=invented, budget=10)
        with directory:
            self.assertEqual(outcome["result"], "not_approved")
            self.assertEqual(len(commands), 2)

    def test_missing_evidence_stays_refused_after_the_single_repair(self):
        directory, outcome, events, _, backend = self.run_prototype(
            self.VARIANTS, cite=False, repair=lambda frozen, executions: frozen, budget=10)
        with directory:
            self.assertEqual(outcome["result"], "not_approved")
            self.assertEqual(backend.roles.count("repair_producer"), 1)

    def test_an_unfunded_repair_never_turns_a_refusal_into_approval(self):
        # 6 appels de modèle + 4 exécutions au plus = 10 ; à 9, la branche (réparation +
        # review neuve) est retirée en entier avant tout appel.
        directory, outcome, _, _, backend = self.run_prototype(
            self.VARIANTS, reviews=[self.BLOCKING], repair=self.corrected, budget=9)
        with directory:
            self.assertEqual(outcome["result"], "not_approved")
            self.assertNotIn("repair_producer", backend.roles)
            self.assertEqual(backend.roles.count("final_verifier"), 1)

    def test_an_exactly_funded_repair_runs_and_its_accounting_fits(self):
        directory, outcome, _, commands, backend = self.run_prototype(
            self.VARIANTS, reviews=[self.BLOCKING], repair=self.corrected, budget=10)
        with directory:
            self.assertEqual(outcome["result"], "approved")
            self.assertEqual(backend.roles.count("repair_producer"), 1)
            self.assertEqual(backend.roles.count("final_verifier"), 2)
            # Après exécution : 6 appels de modèle et 2 exécutions locales, sous les 10
            # unités réservées avant l'admission.
            self.assertEqual((backend.invocations, len(commands)), (6, 2))
            self.assertLessEqual(backend.invocations + len(commands), 10)

    def test_more_variants_than_the_protocol_maximum_are_never_run(self):
        variants = [{**self.VARIANTS[0], "name": f"v{index}"} for index in range(5)]
        directory, outcome, events, commands, _ = self.run_prototype(variants)
        with directory:
            self.assertEqual(commands, [])
            reasons = [e.payload.get("reason") for e in events if e.event_type == "task.failed"]
            self.assertIn("prototype_variants_unrunnable", reasons)
            self.assertEqual(outcome["result"], "not_approved")

    def test_ambiguous_variants_are_never_run(self):
        for variants in ([self.VARIANTS[0]],
                         [self.VARIANTS[0], {**self.VARIANTS[1], "code": "```python\nprint(1)\n```"}],
                         [self.VARIANTS[0], {**self.VARIANTS[1], "language": "bash"}]):
            with self.subTest(variants=len(variants)):
                directory, outcome, events, commands, _ = self.run_prototype(variants)
                with directory:
                    self.assertEqual(commands, [])
                    reasons = [e.payload.get("reason") for e in events if e.event_type == "task.failed"]
                    self.assertIn("prototype_variants_unrunnable", reasons)
                    self.assertEqual(outcome["result"], "not_approved")


class PrototypeFundingTests(unittest.TestCase):
    """Financement de la branche de réparation avant admission (pt-pf, 20 oct. 2026 :
    6 unités, 4 appels de modèle + 2 exécutions de variantes ; réparation activée puis
    refusée par le Governor, « candidate cannot be funded »)."""

    def spec(self, directory):
        repo, base = repository(Path(directory), {"README.md": "x\n"})
        return compile_playbook(
            "prototype", catalog=Catalog(ROOT), methodology_catalog=MethodologyCatalog(ROOT),
            request="Prototype : compare deux variantes", repository_path=str(repo),
            base_commit=base, runtime_options={"cleanup_authorized": True}).program_spec

    def fit(self, spec, invocations):
        governor = SimpleNamespace(config={"run": {"invocations": invocations}},
                                   required_invocations=lambda contracts: 0)
        owner = SimpleNamespace(runner_backend=SimpleNamespace(governor=governor))
        return ProgramCoordinator._fit_phase4_repair(owner, spec)

    def ids(self, spec):
        return [task["id"] for task in spec["tasks"]]

    def test_pt_pf_six_units_cannot_promise_the_repair(self):
        with tempfile.TemporaryDirectory() as directory:
            fitted = self.fit(self.spec(directory), 6)
        self.assertNotIn("candidate-repair", self.ids(fitted))
        self.assertNotIn("final-verification-repair", self.ids(fitted))
        self.assertEqual(fitted["phase4_contract"]["repair_continuation"],
                         {"available": False, "reason": "insufficient_invocation_budget"})
        first = next(t for t in fitted["tasks"] if t["id"] == "final-verification")
        self.assertNotIn("repair_continuation", first["multi_agent"])

    def test_the_worst_case_counts_models_and_the_maximum_of_local_runs(self):
        for invocations, funded in ((10, True), (9, False)):
            with self.subTest(invocations=invocations), \
                    tempfile.TemporaryDirectory() as directory:
                spec = self.spec(directory)
                self.assertEqual(spec["phase4_contract"]["local_command_maximum"], 4)
                self.assertEqual("candidate-repair" in self.ids(self.fit(spec, invocations)),
                                 funded)

    def test_the_base_path_keeps_its_existing_budget_without_a_promised_repair(self):
        # 7 unités : la base (4 appels) reste bornée par le Governor à l'exécution, comme
        # avant ; la réparation n'est pas promise.
        with tempfile.TemporaryDirectory() as directory:
            fitted = self.fit(self.spec(directory), 7)
        self.assertEqual([t for t in self.ids(fitted) if "repair" in t], [])
        self.assertIn("final-verification", self.ids(fitted))


class WriterBackend:
    """Rédacteur technique, réparateur et vérificateur scriptés."""

    def __init__(self, *, source, repaired_source=None):
        self.source, self.repaired_source = source, repaired_source
        self.roles = []

    def describe(self, selected_profile):
        return {"adapter": selected_profile["adapter"], "cli_version": "test"}

    def start(self, invocation, context):
        raw = invocation.prompt.split("REFERENCE REQUEST\n", 1)[-1].split(
            "\n\nMETHODOLOGY BINDING", 1)[0]
        request = json.loads(raw)
        role = request["role"]
        self.roles.append(role)
        if role == "final_verifier":
            output = {"verdict": "passed", "findings": [], "evidence": ["document"]}
        else:
            source = self.repaired_source if role == "repair_producer" else self.source
            output = {"document": "# lib\n`f(x=1)` renvoie x.",
                      "claims": [{"statement": "f a pour défaut x=1", "source": source}]}
        return {"output": json.dumps(output)}

    def poll(self, handle):
        return RunnerResult("completed", handle["output"], 0, None, None, {})

    def stop(self, handle, force=False):
        return RunnerResult("failed", None, -15, "stopped", None, {})


class StepBackend:
    """Étapes génériques numérotées ; vérificateur final au verdict imposé."""

    def __init__(self, verdict):
        self.verdict = verdict
        self.generic_prompts = []

    def describe(self, selected_profile):
        return {"adapter": selected_profile["adapter"], "cli_version": "test"}

    def start(self, invocation, context):
        raw = invocation.prompt.split("REFERENCE REQUEST\n", 1)[-1].split(
            "\n\nMETHODOLOGY BINDING", 1)[0]
        try:
            request = json.loads(raw)
        except ValueError:
            request = None
        if isinstance(request, dict) and request.get("role") == "final_verifier":
            output = {"verdict": self.verdict, "findings": [], "evidence": ["synthesize"]}
        else:
            self.generic_prompts.append(invocation.prompt)
            output = {"summary": f"step-{len(self.generic_prompts)}"}
        return {"output": json.dumps(output)}

    def poll(self, handle):
        return RunnerResult("completed", handle["output"], 0, None, None, {})

    def stop(self, handle, force=False):
        return RunnerResult("failed", None, -15, "stopped", None, {})


if __name__ == "__main__":
    unittest.main()
