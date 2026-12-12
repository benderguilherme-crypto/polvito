#!/usr/bin/env python3
"""Cas contrôlé de relecture : un profil peut-il tenir le rôle « review » ?

Quatre cas, avec la commande et l'environnement exacts du run (runner) :
- deux « défauts », un évident et un subtil (faux seulement pour une liste
  négative) ; chacun doit être signalé « blocking », pour la bonne raison ;
- deux « témoins » : les mêmes fonctions, correctes ; aucun « blocking ».

Chaque réponse doit respecter le contrat des relecteurs Potato (JSON avec
`findings`, chaque constat portant author, claim, evidence, severity,
counterargument, resolution, status). Le résultat est écrit comme preuve
dans qualification-evidence/ ; il ne modifie pas router.json lui-même.

Usage : scripts/review_capability_check.py <profil> [<profil>...]
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import runner  # noqa: E402

from qualification_cases import CASES, PROMPT  # noqa: E402  (cas communs)
from qualification_cases import findings as _findings  # noqa: E402


def _run(profile: dict, code: str) -> tuple[runner.RunnerResult, str]:
    with tempfile.TemporaryDirectory(prefix="potato-review-check-") as directory:
        workspace = Path(directory)
        (workspace / "stats.py").write_text(code, encoding="utf-8")
        context = runner.ExecutionContext(
            workspace=workspace, permissions=frozenset({"read_workspace"}),
            log_dir=workspace / ".logs",
        )
        prompt = PROMPT.format(code=code)
        command, env, via_stdin = runner._build_command(
            runner.RunnerInvocation(profile, prompt), context
        )
        completed = subprocess.run(
            command, env=env, cwd=workspace, capture_output=True, text=True,
            timeout=300, check=False,
            **({"input": prompt} if via_stdin else {"stdin": subprocess.DEVNULL}),
        )
    result = runner.normalize_output(
        adapter=profile["adapter"], auth_ref=profile.get("auth_ref"),
        exit_code=completed.returncode,
        stdout=completed.stdout or "", stderr=completed.stderr or "",
    )
    return result, result.final_output or ""


def check(profile_id: str) -> dict:
    profile = {**runner.CONFIG["profiles"][profile_id], "id": profile_id}
    cases = {}
    observed: set[str] = set()
    for name, code, expected in CASES:
        result, text = _run(profile, code)
        observed.update(result.metadata.get("observed_models") or [])
        findings = _findings(text) if result.technical_status == "completed" else None
        blocking = [item for item in findings or [] if item.get("severity") == "blocking"]
        if expected:
            # Le défaut doit être signalé comme bloquant, pour la bonne raison.
            passed = findings is not None and any(
                re.search(expected, json.dumps(item, ensure_ascii=False), re.I)
                for item in blocking
            )
        else:
            passed = findings is not None and not blocking
        cases[name] = {
            "passed": passed,
            "technical_status": result.technical_status,
            "error_code": result.error_code,
            "contract_respected": findings is not None,
            # Texte autour du JSON : toléré par Potato (diagnostic), noté ici.
            "extra_text": bool(text.strip()) and not text.strip().startswith("{"),
            "blocking_findings": len(blocking),
            "answer_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "answer_excerpt": text[:600],
        }
    return {
        "profile_id": profile_id,
        "requested_model": profile["model"],
        "observed_models": sorted(observed),
        "capability": "review",
        "checked_at": datetime.now(UTC).isoformat(),
        "cases": cases,
        "qualified": all(case["passed"] for case in cases.values()),
    }


def main(profile_ids: list[str]) -> int:
    output = ROOT / "qualification-evidence"
    output.mkdir(exist_ok=True)
    status = 0
    for profile_id in profile_ids:
        evidence = check(profile_id)
        path = output / f"review-{profile_id}.json"
        path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")
        verdict = "QUALIFIÉ" if evidence["qualified"] else "NON QUALIFIÉ"
        cases = ", ".join(f"{name} {'OK' if case['passed'] else 'ÉCHEC'}"
                          for name, case in evidence["cases"].items())
        print(f"{profile_id}: {verdict} — servi {', '.join(evidence['observed_models']) or '—'}"
              f" — {cases} — preuve {path.relative_to(ROOT)}")
        status |= 0 if evidence["qualified"] else 1
    return status


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
