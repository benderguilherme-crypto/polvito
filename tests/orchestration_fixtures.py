"""Outillage des tests d'orchestration : vrais dépôts, vrai runtime, vrais runs enfants.

Chaque enfant est la vraie commande de méthode (`potato feature …`) avec ses vrais
contrôles (base attendue, vérification officielle, livraison, governor) ; seuls les
modèles sont scriptés. Les enfants s'exécutent l'un après l'autre dans le processus
de test (variables globales de la CLI) : le parallélisme vérifié ici est celui de
l'ordonnanceur, le chevauchement réel des processus relève de l'essai réel.
"""

import json
import os
import subprocess
import threading
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import orchestration_driver
import potato
from admission import AdmittedRunner
from parallel_write_fixtures import PY, TESTS_RECIPE, Fixture, git, profile  # noqa: F401

ALPHA = {"alpha.py": "def alpha():\n    return 'a'\n",
         "test_alpha.py": "import unittest\nfrom alpha import alpha\n\n"
                          "class T(unittest.TestCase):\n    def test(self):\n"
                          "        self.assertEqual(alpha(), 'a')\n"}
BETA = {"beta.py": "def beta():\n    return 'b'\n",
        "test_beta.py": "import unittest\nfrom beta import beta\n\n"
                        "class T(unittest.TestCase):\n    def test(self):\n"
                        "        self.assertEqual(beta(), 'b')\n"}
GAMMA = {"gamma.py": "def gamma():\n    return 'g'\n",
         "test_gamma.py": "import unittest\nfrom gamma import gamma\n\n"
                          "class T(unittest.TestCase):\n    def test(self):\n"
                          "        self.assertEqual(gamma(), 'g')\n"}
BROKEN = {"broken.py": "def broken():\n    return 1\n",
          "test_broken.py": "import unittest\n\nclass T(unittest.TestCase):\n"
                            "    def test(self):\n        self.fail('always red')\n"}


class Writers:
    """Rédacteurs scriptés : la demande porte un marqueur UNIT-<NOM> ; ils écrivent
    réellement dans leur clone et notent ce qu'ils y voient."""

    def __init__(self, writes):
        self.writes, self.calls, self.lock = dict(writes), [], threading.Lock()

    def describe(self, selected):
        return {"adapter": selected["adapter"], "cli_version": "test"}

    @staticmethod
    def _role(prompt):
        marker = "REFERENCE REQUEST\n"
        if marker not in prompt:
            return None
        raw = prompt.split(marker, 1)[1].split("\n\nMETHODOLOGY BINDING", 1)[0]
        try:
            return json.loads(raw).get("role")
        except ValueError:
            return None

    def start(self, invocation, context):
        prompt = invocation.prompt
        role = self._role(prompt)
        if role == "final_verifier":
            # Relecture de conformité du changement livré : exigences remplies.
            output = {"verdict": "passed", "findings": [], "evidence": ["diff"],
                      "requirements": [{"requirement": "the requested module and its test",
                                        "status": "met", "evidence": "diff"}],
                      "uncertain": []}
            with self.lock:
                self.calls.append({"unit": None, "role": role, "prompt": prompt, "seen": []})
            result = SimpleNamespace(status="completed", output=json.dumps(output))
            result.process = SimpleNamespace(pid=os.getpid())
            return result
        if role in {"arena_candidate", "arena_judge"}:
            # Écriture à deux profils (comme /feature en session) : approche puis jugement.
            output = ({"alternative": "direct", "approach": "write the module and its test",
                       "constraints": ["bounded"], "trade_offs": ["none"],
                       "evidence": ["request"], "assumptions": [], "open_questions": [],
                       "risks": []}
                      if role == "arena_candidate" else
                      {"reasons": ["simplest"], "verdict": "candidate_A",
                       "selected_elements": [{"candidate": "candidate_A", "element": "core"}]})
            with self.lock:
                self.calls.append({"unit": None, "role": role, "prompt": prompt, "seen": []})
            result = SimpleNamespace(status="completed", output=json.dumps(output))
            result.process = SimpleNamespace(pid=os.getpid())
            return result
        unit = next((key for key in self.writes if f"UNIT-{key.upper()}" in prompt), None)
        workspace = Path(context.workspace)
        with self.lock:
            self.calls.append({"unit": unit, "prompt": prompt,
                               "seen": sorted(path.name for path in workspace.glob("*.py"))})
        action = self.writes.get(unit, "provider_fail")
        handle = {"status": "provider_fail"}
        if action != "provider_fail":
            for path, content in action.items():
                (workspace / path).write_text(content)
            handle = {"status": "completed", "output": "done"}
        result = SimpleNamespace(**handle)
        result.process = SimpleNamespace(pid=os.getpid())
        return result

    def poll(self, handle):
        from runner import RunnerResult

        if handle.status == "provider_fail":
            return RunnerResult("failed", None, 1, "provider_unavailable", None, {})
        return RunnerResult("completed", handle.output, 0, None, None, {})

    def stop(self, handle, force=False):
        from runner import RunnerResult

        return RunnerResult("failed", None, -15, "stopped", None, {})

    def units(self):
        return [call["unit"] for call in self.calls if call["unit"]]


class Child:
    """Processus enfant simulé : la vraie commande potato, dans un fil du test."""

    def __init__(self, target, log_path):
        self.code, self.log_path = None, Path(log_path)
        self.pid = 0  # identité absente : jamais pris pour un processus vivant après crash
        self.thread = threading.Thread(target=self._run, args=(target,), daemon=True)
        self.thread.start()

    def _run(self, target):
        import traceback

        try:
            target()
            self.code = 0
        except SystemExit as stop:
            self.code = stop.code if isinstance(stop.code, int) else (0 if stop.code is None
                                                                      else 1)
        except BaseException:  # noqa: BLE001 — un enfant planté sort en erreur
            self.code = 1
            with self.log_path.open("a") as log:  # comme la sortie d'erreur d'un processus
                log.write(traceback.format_exc())

    def poll(self):
        return None if self.thread.is_alive() else self.code


class OrchestrationFixture(Fixture):
    # Trois modèles compatibles : une arène d'écriture exige deux producteurs
    # distincts et un garant indépendant (vérification indépendante obligatoire).
    models = "reader-r,writer-a,reader-s"

    def setUp(self):
        super().setUp()
        self.budget_file(64)
        self.other = self.root / "other"
        self.other.mkdir()
        git(self.other, "init", "-q")
        git(self.other, "config", "user.name", "Test User")
        git(self.other, "config", "user.email", "user@example.test")
        (self.other / ".potato").mkdir()
        (self.other / ".potato" / "verification.json").write_text(json.dumps({
            "version": "potato-verification-1", "recipes": [TESTS_RECIPE]}))
        (self.other / "base.py").write_text("X = 1\n")
        (self.other / "test_base.py").write_text(
            "import unittest\nimport base\n\nclass T(unittest.TestCase):\n"
            "    def test(self):\n        self.assertEqual(base.X, 1)\n")
        git(self.other, "add", "-A")
        git(self.other, "commit", "-q", "-m", "base")
        self.writers = Writers({"alpha": ALPHA, "beta": BETA, "gamma": GAMMA,
                                "broken": BROKEN})
        self.serial = threading.Lock()  # globals de la CLI : un enfant à la fois
        self.launched = []
        self.hooks = {}
        for patcher in (
                mock.patch.object(orchestration_driver, "LAUNCHER", self.launch),
                mock.patch.object(orchestration_driver, "POLL_SECONDS", 0.05),
                mock.patch.object(potato, "_admitted_runner", self.admitted),
                mock.patch("model_probe.probe_profile", self.ok_probe),
                mock.patch("builtins.print")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def admitted(self, runtime_root, **_options):
        return AdmittedRunner(runtime_root, backend=self.writers)

    def launch(self, arguments, log_path):
        self.launched.append(list(arguments))
        command, rest = arguments[0], arguments[1:]

        def target():
            hook = self.hooks.get(command)
            if hook:
                hook(arguments)
            with self.serial:
                if command == "resume" or command == "cancel":
                    potato.run_runtime_command(command, rest)
                elif command == "pause":
                    potato.run_pause_command(rest)
                elif command == "apply":
                    potato.run_apply_command(rest)
                else:
                    potato.run_named_methodology_command(command, rest)

        return Child(target, log_path)

    def prepare(self, objectives, *, budget=60, parallel=2, guidance=""):
        import orchestration_command as command

        return command.prepare(objectives=objectives, workspace=self.repo,
                               runtime_root=self.runtime, models=self.models, cap=budget,
                               parallel=parallel, guidance=guidance,
                               plan_id=str(uuid.uuid4()))

    def execute(self, plan):
        import orchestration_command as command

        command.run(plan.plan_id, self.runtime)
        return self.state(plan.plan_id)

    def resume(self, plan_id):
        import orchestration_command as command

        command.resume(plan_id, self.runtime)
        return self.state(plan_id)

    def state(self, plan_id):
        from orchestration_view import objective_states
        from store import SQLiteStore

        store = SQLiteStore(self.runtime / "runtime.db")
        self.addCleanup(store.close)
        run = store.get_run(plan_id)
        return store, run, {row["id"]: row for row in
                            objective_states(store, run, self.runtime)}

    def events(self, store, plan_id, kind):
        return [event.payload for event in store.list_events(plan_id)
                if event.event_type == kind]

    def tracked(self, repo):
        return subprocess.run(["git", "-C", str(repo), "ls-files"], capture_output=True,
                              text=True).stdout.split()
