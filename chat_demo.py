"""Exécutants déterministes de démonstration, sans accès à un fournisseur."""
from __future__ import annotations

import hashlib
import json
import subprocess
import time
from pathlib import Path

from branding import GIT_NAME
from runner import RunnerResult


def profiles(count=6):
    # Le format est celui du registre Potato ; aucun nom de fournisseur imposé.
    return {f"demo-{i}": {
        "id": f"demo-{i}", "adapter": "simulation", "model": f"Simulateur {i}",
        "family": f"simulation-{i}", "auth_ref": "none",
        "options": {"available": True, "qualifications": {"general": 1.0}},
        "capabilities": {name: "validated" for name in
                         ("read_workspace", "structured_output", "review", "judge")},
    } for i in range(1, count + 1)}


def create_project(root: Path) -> Path:
    # Le projet de démonstration est créé uniquement dans le runtime privé.
    source = root / "projet de démonstration"
    if source.exists():
        return source
    source.mkdir()
    (source / "receipt.py").write_text(
        '"""Calcul du prix moyen d’un panier."""\n\ndef average(prices):\n'
        '    return sum(prices) / len(prices)\n', encoding="utf-8")
    (source / "README.md").write_text(
        '# Boutique de démonstration\nUn panier peut être vide.\n', encoding="utf-8")
    for args in (("init", "-q"), ("add", "receipt.py", "README.md"),
                 ("-c", f"user.name={GIT_NAME}", "-c", "user.email=demo@potato.invalid",
                  "-c", "commit.gpgsign=false", "commit", "-qm", "Démonstration locale")):
        subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-C", str(source), *args],
                       check=True, capture_output=True)
    (source / ".env").write_text("PASSWORD=demo-secret-never-send\n", encoding="utf-8")
    return source


class DemoBackend:
    def __init__(self, delay=0.8):
        self.delay = delay

    def describe(self, profile):
        return {"adapter": "simulation", "cli_version": "potato-chat-demo-1"}

    def start(self, invocation, context):
        request = json.loads(invocation.prompt.split("REFERENCE REQUEST\n", 1)[1]
                             .split("\n\nMETHODOLOGY BINDING", 1)[0])
        files = request["authorized_source_context"]["files"]
        if not files:
            raise ValueError("La simulation a reçu une copie vide")
        # Chaque exécutant contrôle les octets reçus dans sa copie isolée.
        for entry in files:
            data = (context.workspace / entry["path"]).read_bytes()
            if hashlib.sha256(data).hexdigest() != entry["sha256"]:
                raise ValueError("Empreinte de source différente")
        evidence = [f"{entry['path']}:1" for entry in files]
        problems = []
        for entry in files:
            text = (context.workspace / entry["path"]).read_text(errors="replace")
            if "sum(prices) / len(prices)" in text and "if not prices" not in text:
                line = next(i for i, value in enumerate(text.splitlines(), 1)
                            if "sum(prices) / len(prices)" in value)
                problems.append({"author": invocation.profile["id"],
                    "claim": "Un panier vide provoque une division par zéro. Prévoir un traitement explicite du panier vide.",
                    "evidence": [f"{entry['path']}:{line}"], "severity": "important",
                    "counterargument": None, "resolution": None, "status": "open"})
        role = request["role"]
        summary = (problems[0]["claim"] if problems else
                   "Aucun problème reconnu par les règles limitées de cette simulation. Cela ne prouve pas l’absence de défauts.")
        outputs = {
            "reviewer": {"findings": problems},
            "review_reconciler": {"findings": [dict(item, id=f"F{i}",
                epistemic_status="secondary_observation") for i, item in enumerate(problems, 1)],
                "contradictions": [], "resolutions": [], "unresolved": [],
                "coverage": [{"requirement": "Rechercher les problèmes importants",
                              "status": "examined", "evidence": evidence}],
                "verdict": "changes_requested" if problems else "limited_simulation"},
            "explorer": {"findings": [summary], "evidence": evidence, "unknowns": []},
            "how_synthesizer": {"architecture": ["Petit module de calcul"],
                "flow": ["Les prix du panier sont additionnés puis divisés par leur nombre."],
                "contracts": [], "evidence": evidence, "unknowns": [], "summary": summary,
                "key_concepts": ["Calcul de moyenne"], "reservations_carried": []},
            "investigator": {"facts": [summary], "hypotheses": [],
                "historical_reasons": [], "plausible_reasons": [], "unknowns": [], "evidence": evidence},
            "causal_synthesizer": {"established_facts": [summary], "hypotheses": [],
                "proven_historical_reasons": [], "plausible_reasons": [], "unknowns": [],
                "evidence": evidence, "conclusion": summary, "sources_consulted": evidence,
                "reservations_carried": []},
        }
        if role == "final_verifier":
            upstream = request.get("upstream_artifacts_untrusted_data", [])
            valid = bool(upstream) and all(entry["sha256"] for entry in files)
            output = {"verdict": "passed" if valid else "failed",
                      "findings": [] if valid else ["Livrable amont absent"], "evidence": evidence}
        else:
            output = outputs[role]
        return {"ready": time.monotonic() + self.delay, "output": json.dumps(output, ensure_ascii=False)}

    def poll(self, handle):
        if time.monotonic() < handle["ready"]:
            return RunnerResult("running", None, None, None, None, {})
        return RunnerResult("completed", handle["output"], 0, None, None, {})

    def stop(self, handle, force=False):
        return RunnerResult("failed", None, -15, "stopped", None, {})
