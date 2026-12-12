"""Reproduit deux réponses puis une synthèse interrompue, sans fournisseur ni serveur."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import runner
import chat_engine
from chat_demo import DemoBackend, create_project, profiles
from chat_engine import Conversation
from chat_trial import TrialPolicy


class InterruptedModels(DemoBackend):
    """Deux résultats déterministes puis un vrai processus local interrompu."""
    def __init__(self, external=False):
        super().__init__(0)
        self.calls = []
        self.external = external
        self.child = None

    def start(self, invocation, context):
        request = json.loads(invocation.prompt.split("REFERENCE REQUEST\n", 1)[1].split("\n\nMETHODOLOGY BINDING", 1)[0])
        self.calls.append((invocation.profile["id"], request["role"]))
        if request["role"] != "review_reconciler":
            result = super().start(invocation, context)
            result["model"] = invocation.profile["model"]
            return result
        context.log_dir.mkdir(parents=True, exist_ok=True)
        stdout = tempfile.TemporaryFile(mode="w+b", dir=context.log_dir)
        stderr = tempfile.TemporaryFile(mode="w+b", dir=context.log_dir)
        # Le code 143 vient ici d'un gestionnaire SIGTERM, comme un client CLI.
        script = "import signal,sys,time; signal.signal(signal.SIGTERM,lambda *_:sys.exit(143)); time.sleep(300)"
        if self.external:
            script = "import time,sys; time.sleep(0.1); sys.exit(143)"
        self.child = subprocess.Popen([sys.executable, "-I", "-c", script], cwd=context.workspace,
            env={"PATH": os.defpath}, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr, start_new_session=True)
        return runner.RunnerHandle(invocation.profile, self.child, context.log_dir / "stdout.log",
                                   context.log_dir / "stderr.log", stdout, stderr)

    def poll(self, handle):
        if isinstance(handle, runner.RunnerHandle):
            return runner.poll(handle)
        result = super().poll(handle)
        result.metadata.update(served_identity="declared", observed_models=[handle["model"]])
        return result

    def stop(self, handle, force=False):
        return runner.stop(handle, force=force)


def reproduce(root, *, external=False):
    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    source = create_project(root)
    before = hashlib.sha256((source / "receipt.py").read_bytes()).hexdigest()
    catalog = profiles(3)
    backend = InterruptedModels(external=external)
    policy = TrialPolicy({"models": list(catalog), "paths": ["receipt.py"], "max_calls": 4}, root / "runtime")
    chat = Conversation(source, root / "runtime", demo=False, profiles=catalog, backend=backend, trial=policy)
    compile_original = chat_engine.compile_methodology

    def compile_short(*args, **kwargs):
        compiled = compile_original(*args, **kwargs)
        for task in compiled.program_spec["tasks"]:
            task["timeout_seconds"] = 1.2 if task.get("multi_agent", {}).get("role") == "review_reconciler" else 10
        return compiled

    observations = []
    with patch("runner.start", side_effect=AssertionError("Fournisseur réel interdit")), \
         patch("chat_engine.compile_methodology", side_effect=compile_short):
        state = chat.message("Analyse mon projet et trouve les problèmes importants.", list(catalog), ["receipt.py"])
        chat.confirm(state["plan"]["id"], True, True)
        deadline = time.monotonic() + 20
        while chat.worker.is_alive() and time.monotonic() < deadline:
            observations.append(chat.snapshot())
            chat.worker.join(0.1)
        if chat.worker.is_alive():
            if backend.child and backend.child.poll() is None:
                backend.child.kill()
            raise AssertionError("La reproduction locale dépasse son délai")
    state = chat.snapshot()
    assert state["phase"] == "blocked", state
    assert len(backend.calls) == 3 and policy.calls == 3
    assert backend.child.poll() == 143
    assert [step["status"] for step in state["steps"]] == ["completed", "completed", "failed"]
    assert state["steps"][-1]["error_code"] == ("process_exit_143" if external else "timeout")
    assert len(state["saved_reports"]) == 2
    assert "Résultats partiels conservés : 2" in state["last_result"]
    assert "division par zéro" in state["last_result"]
    assert "Vérification finale non réalisée" in state["last_result"]
    assert state["recovery"]["remaining"] == 1 and not state["recovery"]["can_retry_and_verify"]
    assert before == hashlib.sha256((source / "receipt.py").read_bytes()).hexdigest()
    events = [json.loads(line) for line in (chat.runtime / "chat-events.jsonl").read_text().splitlines()]
    assert not any(event["kind"] == "execution_error" for event in events)
    if not external:
        assert any(event["kind"] == "deadline_exceeded" for event in events)
        assert any(event["kind"] == "stop_requested" and event["data"]["signal"] == "SIGTERM" for event in events)
        assert any(step.get("elapsed_seconds", 0) >= 1 for snap in observations for step in snap["steps"])
    else:
        assert not any(event["kind"] == "deadline_exceeded" for event in events)
    (root / "progression.json").write_text(json.dumps(observations, ensure_ascii=False, indent=2))
    (root / "preuve.md").write_text(
        "# Reproduction locale — aucun modèle réel\n\n"
        "Deux réponses simulées conservées, puis un processus Python local terminé avec le code 143.\n\n"
        + ("Interruption externe simulée, jamais présentée comme un dépassement de délai.\n\n" if external else
           "SIGTERM demandé par Potato après 1,2 seconde, processus arrêté et cause timeout visible.\n\n")
        + "Trois appels simulés sur quatre ; aucun quatrième appel lancé, car refaire une synthèse puis la vérifier exige deux appels.\n\n"
        + state["last_result"], encoding="utf-8")
    return state, events


if __name__ == "__main__":
    output = Path(tempfile.mkdtemp(prefix="potato-interruption-proof-"))
    reproduce(output)
    print("Reproduction réussie : deux analyses préservées, interruption expliquée, aucun fournisseur appelé.")
    print(output / "preuve.md")
