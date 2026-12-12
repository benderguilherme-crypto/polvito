"""Outillage des tests d'écriture parallèle : vrai dépôt, vrai runtime, agents scriptés.

Aucun modèle : les rédacteurs scriptés écrivent réellement dans leur clone, les
recettes sont de vraies commandes exécutées par le vérificateur officiel, le
governor facture chaque lancement comme en production.
"""

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import potato
from runner import RunnerResult

PY = sys.executable
TESTS_RECIPE = {"id": "tests", "expect": "success",
                "command": [PY, "-m", "unittest", "discover", "-s", ".", "-p", "test_*.py"]}
ALPHA = {"alpha.py": "def alpha():\n    return 'a'\n",
         "test_alpha.py": "import unittest\nfrom alpha import alpha\n\n"
                          "class T(unittest.TestCase):\n    def test(self):\n"
                          "        self.assertEqual(alpha(), 'a')\n"}
BETA = {"beta.py": "def beta():\n    return 'b'\n",
        "test_beta.py": "import unittest\nfrom beta import beta\n\n"
                        "class T(unittest.TestCase):\n    def test(self):\n"
                        "        self.assertEqual(beta(), 'b')\n"}
PROPOSAL = {"parallel": True, "reason": "two independent modules", "units": [
    {"id": "alpha", "objective": "UNIT-ALPHA add alpha() with its test",
     "paths": ["alpha.py", "test_alpha.py"]},
    {"id": "beta", "objective": "UNIT-BETA add beta() with its test",
     "paths": ["beta.py", "test_beta.py"]},
]}


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def profile(name, *, writer=True, concurrency=4):
    state = "validated" if writer else "rejected"
    return {
        "id": name, "adapter": "codex", "model": f"model-{name}", "family": name,
        "auth_ref": f"auth-{name}",
        "options": {"available": True, "qualifications": {"general": 1.0, "planning": 0.5},
                    "quota": {"max_concurrency": concurrency,
                              "account_max_concurrency": concurrency}},
        "capabilities": {
            "read_workspace": "validated", "structured_output": "validated",
            "review": "validated", "judge": "validated",
            "write_isolated_workspace": state, "execute_commands": state, "write_code": state,
        },
    }


class Handle(dict):
    process = None


class Agents:
    """Préparation, rédacteurs, réparation et diagnostic scriptés.

    ``writes`` : unité → {chemin: contenu} | "provider_fail" ; ``repairs`` : liste
    d'actions de réparation. ``barrier`` : les rédacteurs ne rendent la main que
    lorsque tous sont en cours d'écriture — un ordonnancement séquentiel échoue.
    """

    def __init__(self, writes, *, proposal=PROPOSAL, repairs=(), barrier=None, on_write=None):
        self.writes, self.proposal, self.repairs = dict(writes), proposal, list(repairs)
        self.barrier, self.on_write = barrier, on_write
        self.calls, self.lock = [], threading.Lock()

    def describe(self, selected):
        return {"adapter": selected["adapter"], "cli_version": "test"}

    def start(self, invocation, context):
        handle = Handle(self._start(invocation, context))
        handle.process = SimpleNamespace(pid=os.getpid())
        return handle

    def _record(self, **call):
        with self.lock:
            self.calls.append({**call, "at": time.monotonic()})

    def _start(self, invocation, context):
        prompt, who = invocation.prompt, invocation.profile["id"]
        workspace = Path(context.workspace)
        if "Potato parallel-write planner" in prompt:
            self._record(phase="planner", profile=who)
            return {"status": "completed", "output": json.dumps(self.proposal)}
        if '"role": "repair_diagnostician"' in prompt:
            self._record(phase="diagnosis", profile=who)
            return {"status": "completed", "output": json.dumps({
                "root_cause": "incompatible", "evidence": [], "recommended_changes": [],
                "persisting_failures": []})}
        if '"role": "verification_repair"' in prompt:
            action = self.repairs.pop(0) if self.repairs else "provider_fail"
            self._record(phase="repair", profile=who)
            return self._apply(workspace, action)
        unit = next((key for key in self.writes if f"UNIT-{key.upper()}" in prompt), None)
        if unit is None:
            raise AssertionError("unexpected prompt: " + prompt[:200])
        self._record(phase="writer", unit=unit, profile=who, workspace=str(workspace))
        if self.on_write is not None:
            self.on_write(unit)
        if self.barrier is not None:
            self.barrier.wait(timeout=20)  # BrokenBarrierError si personne n'écrit en même temps
        return self._apply(workspace, self.writes[unit])

    def _apply(self, workspace, action):
        if action == "provider_fail":
            return {"status": "provider_fail"}
        for path, content in action.items():
            (workspace / path).write_text(content)
        return {"status": "completed", "output": "done"}

    def poll(self, handle):
        if handle["status"] == "provider_fail":
            return RunnerResult("failed", None, 1, "provider_unavailable", None, {})
        return RunnerResult("completed", handle["output"], 0, None, None, {})

    def stop(self, handle, force=False):
        return RunnerResult("failed", None, -15, "stopped", None, {})

    def phase(self, name):
        return [call for call in self.calls if call["phase"] == name]


class Fixture:
    """Dépôt utilisateur réel + runtime temporaire + profils de test visibles seuls."""

    profiles = None

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        git(self.repo, "config", "user.name", "Test User")
        git(self.repo, "config", "user.email", "user@example.test")
        (self.repo / ".potato").mkdir()
        (self.repo / ".potato" / "verification.json").write_text(json.dumps({
            "version": "potato-verification-1", "recipes": [TESTS_RECIPE]}))
        (self.repo / "shared.py").write_text("def base():\n    return 1\n")
        (self.repo / "test_shared.py").write_text(
            "import unittest\nfrom shared import base\n\nclass T(unittest.TestCase):\n"
            "    def test(self):\n        self.assertEqual(base(), 1)\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "base")
        self.base = git(self.repo, "rev-parse", "HEAD")
        self.runtime = self.root / "runtime"
        self.runtime.mkdir()
        self.budget_file(24)
        self.profiles = self.profiles or {
            "writer-a": profile("writer-a"), "reader-r": profile("reader-r", writer=False),
            "reader-s": profile("reader-s", writer=False)}
        for patcher in (mock.patch.object(potato, "_PROFILE_OVERRIDE", dict(self.profiles)),
                        potato._command_runtime(str(self.runtime))):
            patcher.__enter__()
            self.addCleanup(patcher.__exit__, None, None, None)

    def tearDown(self):
        self.temporary.cleanup()

    def budget_file(self, invocations, concurrency=4):
        (self.runtime / "governor.json").write_text(json.dumps({
            "run": {"invocations": invocations, "concurrency": concurrency, "retries": 4},
            "adhoc": {"invocations": 1}, "planning": {"invocations": 2}}))

    def repo_state(self):
        files = {path.relative_to(self.repo).as_posix(): path.read_bytes()
                 for path in self.repo.rglob("*") if path.is_file() and ".git" not in path.parts}
        return git(self.repo, "rev-parse", "HEAD"), git(self.repo, "status", "--porcelain"), files

    def ok_probe(self, profile_, **_):
        from model_probe import ProbeResult

        return ProbeResult(profile_["id"], "codex", str(profile_.get("model")), (), True, "ok")

    def prepare(self, agents, *, budget=24, models="writer-a,reader-r", plan_id=None):
        import uuid

        import parallel_write_command as command
        from admission import AdmittedRunner

        return command.prepare(
            objective="Add alpha() and beta() in separate files with their tests",
            workspace=self.repo, runtime_root=self.runtime, models=models, budget=budget,
            plan_id=plan_id or str(uuid.uuid4()), expected_base=self.base,
            probe=self.ok_probe, say=lambda _line: None,
            runner_backend=AdmittedRunner(self.runtime, backend=agents))

    def execute(self, plan, agents):
        import parallel_write_command as command
        from admission import AdmittedRunner

        with mock.patch("builtins.print"):
            try:
                command.run(plan.plan_id, self.runtime,
                            runner_backend=AdmittedRunner(self.runtime, backend=agents))
            except SystemExit:
                pass
        from store import SQLiteStore

        store = SQLiteStore(self.runtime / "runtime.db")
        self.addCleanup(store.close)
        return store, store.get_run(plan.plan_id)
