"""Outillage des tests du mode autonome : vrai dépôt, vrai runtime, agents scriptés.

Aucun modèle : le rédacteur scripté écrit réellement dans son clone et note ce
qu'il y a trouvé (preuve du point de départ). Recettes et critères sont de vraies
commandes exécutées par le vérificateur officiel ; le governor facture tout.
"""

import json
import os
import re
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from parallel_write_fixtures import PY, Fixture, Handle, git, profile  # noqa: F401
from runner import RunnerResult

DURATION = {"duration.py": "def parse(text):\n    if 'h' not in text:\n"
                           "        return int(text)\n"
                           "    hours, _, minutes = text.partition('h')\n"
                           "    return int(hours) * 60 + int(minutes or 0)\n"}
BROKEN = {"duration.py": "def parse(text):\n    return 0\n"}
REPORT = {"report.py": "from duration import parse\n\n\ndef total(items):\n"
                       "    return sum(parse(item) for item in items)\n"}
NOISE = {"notes.py": "NOTE = 'unrelated'\n"}
CRITERIA = {"evaluable": True, "reason": "two dependent steps", "criteria": [
    {"id": "parse", "description": "parse('1h30') renvoie 90",
     "command": [PY, "-c", "from duration import parse; assert parse('1h30') == 90"]},
    {"id": "total", "description": "total(['1h', '30']) renvoie 90 en réutilisant parse",
     "command": [PY, "-c", "from report import total; assert total(['1h', '30']) == 90"]},
]}
TARGET = re.compile(r'\\?"target_criterion\\?": \\?"([a-z0-9-]+)\\?"')


class Agents:
    """Préparateur + rédacteurs de cycle scriptés, dans l'ordre des cycles.

    ``actions`` : une entrée par rédacteur lancé — {chemin: contenu} ou
    "provider_fail". ``on_write(n)`` est appelé au n-ième rédacteur.
    """

    def __init__(self, actions, *, proposal=CRITERIA, on_write=None):
        self.actions, self.proposal, self.on_write = list(actions), proposal, on_write
        self.calls = []

    def describe(self, selected):
        return {"adapter": selected["adapter"], "cli_version": "test"}

    def start(self, invocation, context):
        prompt, workspace = invocation.prompt, Path(context.workspace)
        if "Potato autonomous-run preparer" in prompt:
            self.calls.append({"phase": "preparer", "profile": invocation.profile["id"]})
            handle = Handle({"status": "completed", "output": json.dumps(self.proposal)})
        else:
            match = TARGET.search(prompt)
            if match is None:
                raise AssertionError("unexpected prompt: " + prompt[:200])
            seen = {path.relative_to(workspace).as_posix(): path.read_text()
                    for path in workspace.rglob("*.py") if ".git" not in path.parts}
            self.calls.append({"phase": "writer", "target": match.group(1), "seen": seen,
                               "profile": invocation.profile["id"]})
            if self.on_write is not None:
                self.on_write(len(self.writers()))
            action = self.actions.pop(0) if self.actions else "provider_fail"
            if action == "provider_fail":
                handle = Handle({"status": "provider_fail"})
            else:
                for path, content in action.items():
                    (workspace / path).write_text(content)
                handle = Handle({"status": "completed", "output": "done"})
        handle.process = SimpleNamespace(pid=os.getpid())
        return handle

    def poll(self, handle):
        if handle["status"] == "provider_fail":
            return RunnerResult("failed", None, 1, "provider_unavailable", None, {})
        return RunnerResult("completed", handle["output"], 0, None, None, {})

    def stop(self, handle, force=False):
        return RunnerResult("failed", None, -15, "stopped", None, {})

    def writers(self):
        return [call for call in self.calls if call["phase"] == "writer"]


class AutonomousFixture(Fixture):
    models = "reader-r,writer-a"

    def setUp(self):
        super().setUp()
        self.budget_file(64)  # runtime de test : enveloppe du run assez large

    def prepare(self, agents, *, budget=24, cycles=3, minutes=20, proposal=None):
        import autonomous_command as command
        from admission import AdmittedRunner

        if proposal is not None:
            agents.proposal = proposal
        self.probes = []

        def probe(profile_, **options):
            self.probes.append(profile_["id"])
            return self.ok_probe(profile_, **options)

        return command.prepare(
            objective="Ajoute parse() dans duration.py puis total() dans report.py qui "
                      "réutilise parse()",
            workspace=self.repo, runtime_root=self.runtime, models=self.models, budget=budget,
            cycles=cycles, minutes=minutes, plan_id=str(uuid.uuid4()),
            expected_base=self.base, probe=probe, say=lambda _line: None,
            runner_backend=AdmittedRunner(self.runtime, backend=agents))

    def launch(self, plan, agents, **options):
        import autonomous_command as command
        from admission import AdmittedRunner
        from store import SQLiteStore

        with mock.patch("builtins.print"):
            command.run(plan.plan_id, self.runtime,
                        runner_backend=AdmittedRunner(self.runtime, backend=agents), **options)
        return self.open_store(plan.plan_id)

    def resume(self, run_id, agents):
        import autonomous_command as command
        from admission import AdmittedRunner

        def probe(profile_, **options):
            self.probes.append(profile_["id"])
            return self.ok_probe(profile_, **options)

        with mock.patch("builtins.print"):
            command.resume(run_id, self.runtime, probe=probe, say=lambda _line: None,
                           runner_backend=AdmittedRunner(self.runtime, backend=agents))
        return self.open_store(run_id)

    def open_store(self, run_id):
        from store import SQLiteStore

        store = SQLiteStore(self.runtime / "runtime.db")
        self.addCleanup(store.close)
        return store, store.get_run(run_id)

    def tasks(self, store, run_id):
        return {task.step if isinstance(task.step, str) else task.metadata.get("id"): task
                for task in store.list_tasks(run_id)}

    def attempts(self, store, run_id):
        from program import _logical_id

        return {_logical_id(task): len(store.list_attempts(task.id))
                for task in store.list_tasks(run_id)}
