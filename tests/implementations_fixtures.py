"""Outillage des implémentations concurrentes : vrai dépôt, vrai runtime, vraies
recettes confinées ; rédacteurs et juge scriptés (aucun modèle).

Le test d'acceptation `test_text.py` est une référence protégée : il échoue sur la
base (slug absent) et départage mécaniquement une variante juste d'une fausse.
"""

import json
import os
import re
import threading
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from parallel_write_fixtures import PY, Fixture, Handle, git, profile  # noqa: F401
from runner import RunnerResult

ACCEPTANCE = ("import unittest\nfrom text import slug\n\n\nclass T(unittest.TestCase):\n"
              "    def test(self):\n        self.assertEqual(slug('Hello World'), 'hello-world')\n"
              "        self.assertEqual(slug('  A  b! '), 'a-b')\n")
REGEX = {"text.py": "import re\n\n\ndef slug(text):  # variant-regex\n"
                    "    return re.sub(r'[^a-z0-9]+', '-', text.lower()).strip('-')\n"}
SPLIT = {"text.py": "def slug(text):  # variant-split\n"
                    "    kept = ''.join(c if c.isalnum() else ' ' for c in text.lower())\n"
                    "    return '-'.join(kept.split())\n"}
WRONG = {"text.py": "def slug(text):  # variant-wrong\n    return text.lower()\n"}
TAMPER = {"text.py": "def slug(text):\n    return text\n",
          "test_text.py": "import unittest\n\n\nclass T(unittest.TestCase):\n"
                          "    def test(self):\n        pass\n"}
OBJECTIVE = "Ajoute slug(text) dans text.py : minuscules, mots séparés par des tirets"


def references(prompt):
    found = re.search(r'\\?"allowed_references\\?": \[([^\]]*)\]', prompt)
    return re.findall(r'\\?"([a-z]+:[^"\\]+)\\?"', found.group(1)) if found else []


def labels_with(prompt, marker):
    """Étiquettes anonymes dont le diff contient ``marker`` (lecture du prompt du juge)."""

    payload = json.loads(prompt[prompt.index("{"):prompt.rindex("}") + 1])
    candidates = payload["candidates_untrusted_data"]
    return [label for label, value in candidates.items() if marker in value["diff"]]


def favour(marker):
    """Juge qui retient la variante contenant ``marker``, critères cités."""

    def judge(prompt):
        label = labels_with(prompt, marker)[0]
        refs = [ref for ref in references(prompt) if ref == f"diff:{label}"
                or ref.startswith("verification:")]
        return {"verdict": label, "missing_information": ["aucun test de performance"],
                "criteria": [{"criterion": name, "favours": label, "assessment": "plus clair",
                              "evidence": refs[:2]}
                             for name in ("objective_fit", "simplicity", "risk")]}
    return judge


class Agents:
    """Rédacteurs scriptés par profil (ou dans l'ordre d'arrivée), juge scripté.

    ``writes`` : {profil: action} ou liste d'actions ; action = {chemin: contenu} |
    "provider_fail". ``barrier`` : chaque rédacteur attend que tous écrivent en même
    temps (BrokenBarrierError si l'ordonnancement est séquentiel).
    """

    def __init__(self, writes, *, judge=None, barrier=None, on_write=None):
        self.writes, self.judge = writes, judge
        self.barrier, self.on_write = barrier, on_write
        self.calls, self.lock = [], threading.Lock()

    def describe(self, selected):
        return {"adapter": selected["adapter"], "cli_version": "test"}

    def start(self, invocation, context):
        handle = Handle(self._start(invocation, context))
        handle.process = SimpleNamespace(pid=os.getpid())
        return handle

    def _start(self, invocation, context):
        prompt, who = invocation.prompt, invocation.profile["id"]
        workspace = Path(context.workspace)
        if "Potato arena implementations judge" in prompt:
            with self.lock:
                self.calls.append({"phase": "judge", "profile": who, "prompt": prompt})
            if self.judge is None:
                return {"status": "provider_fail"}
            return {"status": "completed", "output": json.dumps(self.judge(prompt))}
        if "competing_implementation_writer" not in prompt:
            raise AssertionError("unexpected prompt: " + prompt[:200])
        seen = sorted(path.relative_to(workspace).as_posix() for path in workspace.rglob("*.py")
                      if ".git" not in path.parts)
        with self.lock:
            index = len([call for call in self.calls if call["phase"] == "writer"])
            self.calls.append({"phase": "writer", "profile": who, "seen": seen,
                               "workspace": str(workspace), "prompt": prompt})
            action = (self.writes.get(who) if isinstance(self.writes, dict)
                      else self.writes[index] if index < len(self.writes) else "provider_fail")
        if self.on_write is not None:
            self.on_write(index + 1)
        if self.barrier is not None:
            self.barrier.wait(timeout=20)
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


class ImplementationsFixture(Fixture):
    models = "writer-a,writer-b,reader-r"

    def setUp(self):
        self.profiles = {"writer-a": profile("writer-a"), "writer-b": profile("writer-b"),
                         "reader-r": profile("reader-r", writer=False)}
        super().setUp()
        self.budget_file(64)
        (self.repo / "test_text.py").write_text(ACCEPTANCE)
        (self.repo / ".potato" / "verification.json").write_text(json.dumps({
            "version": "potato-verification-1", "acceptance_reference": ["test_text.py"],
            "recipes": [{"id": "tests", "expect": "success", "command":
                         [PY, "-m", "unittest", "discover", "-s", ".", "-p", "test_*.py"]}]}))
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "acceptance test for slug")
        self.base = git(self.repo, "rev-parse", "HEAD")
        self.probes = []

    def probe(self, profile_, **options):
        self.probes.append(profile_["id"])
        return self.ok_probe(profile_, **options)

    def prepare(self, *, budget=8, count=2, models=None, plan_id=None, preferences=None):
        import implementations_command as command

        return command.prepare(objective=OBJECTIVE, workspace=self.repo,
                               runtime_root=self.runtime, models=models or self.models,
                               budget=budget, count=count, plan_id=plan_id or str(uuid.uuid4()),
                               expected_base=self.base, probe=self.probe,
                               say=lambda _line: None, preferences=preferences)

    def launch(self, plan, agents):
        import autonomous_command as command
        from admission import AdmittedRunner

        with mock.patch("builtins.print"):
            command.run(plan.plan_id, self.runtime,
                        runner_backend=AdmittedRunner(self.runtime, backend=agents))
        return self.open_store(plan.plan_id)

    def resume(self, run_id, agents):
        import autonomous_command as command
        from admission import AdmittedRunner

        with mock.patch("builtins.print"):
            command.resume(run_id, self.runtime, probe=self.probe, say=lambda _line: None,
                           runner_backend=AdmittedRunner(self.runtime, backend=agents))
        return self.open_store(run_id)

    def open_store(self, run_id):
        from store import SQLiteStore

        store = SQLiteStore(self.runtime / "runtime.db")
        self.addCleanup(store.close)
        return store, store.get_run(run_id)
