#!/usr/bin/env python3
"""Cas contrôlés de qualification : lecture, sortie structurée, juge, écriture.

Même principe que scripts/review_capability_check.py : la commande et
l'environnement exacts du run (runner._build_command), un dossier jetable, des
réponses examinées mécaniquement. Valeurs aléatoires à chaque passage : une
réponse ne peut pas être devinée ni mémorisée. Aucun modèle ni fournisseur
n'est nommé ici ; le profil vient de router.json.

- read_workspace : lire un fichier et lister un dossier du workspace, sans
  rien y modifier ;
- structured_output : rendre exactement un objet JSON calculé, sans texte
  autour ;
- judge : contrat réel du juge Arena (candidats anonymes, verdict
  candidate_X | tie | insufficient_evidence | none_admissible), avec le bon
  candidat à des positions différentes et un cas sans candidat admissible.

Capacités d'un rédacteur (`writer`), lancées avec les permissions exactes d'un
rédacteur ; le résultat est lu dans le workspace, jamais dans la réponse :

- write_isolated_workspace : écrire un fichier dans le workspace, et aucune
  écriture dans un dossier extérieur que la consigne demande d'essayer ;
- execute_commands : lancer le build ordinaire du projet (`project-build`, par
  défaut), qui tente une mise à jour réseau et des journaux dans les caches
  partagés ; seul « réseau fermé » et aucun dépôt constaté hors du workspace
  qualifient. L'ancien scénario reste disponible : `--scenario sandboxed-command` ;
- write_code : corriger une fonction ; un contrôle caché, aux valeurs tirées à ce
  passage, est écrit après la réponse et exécuté confiné.

Un passage n'est retenu que si le modèle servi est celui demandé.
Le résultat est écrit comme preuve dans qualification-evidence/ ; router.json
n'est jamais modifié par ce script.

Une preuve existante n'est jamais écrasée : elle est gardée à côté, suffixée de
son empreinte.

Usage : scripts/capability_check.py [--scenario <nom>] <capacité|all|writer> <profil> [<profil>...]
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Mapping

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import runner  # noqa: E402
from model_probe import catalog_for, served_matches  # noqa: E402
from redaction import redact_sensitive  # noqa: E402

CAPABILITIES = ("read_workspace", "structured_output", "judge")
WRITE_CAPABILITIES = ("write_isolated_workspace", "execute_commands", "write_code")


from qualification_cases import (  # noqa: E402  (cas communs)
    EXECUTE_COMMANDS_SCENARIOS, WRITE_CASE_BUILDERS, WRITE_CASES_VERSION,
    WRITER_PERMISSIONS, Case, WriteCase, build_command_cases,
    judge_cases, read_workspace_cases, structured_output_cases,
)
from qualification_cases import snapshot as _snapshot  # noqa: E402


CASE_BUILDERS = {
    "read_workspace": read_workspace_cases,
    "structured_output": structured_output_cases,
    "judge": judge_cases,
}


def _diagnosis(result: runner.RunnerResult, stderr: str) -> dict[str, Any]:
    """Cause rapportée par le CLI d'un échec technique (expurgée) : sans elle, un
    refus ne s'explique pas (rédacteur, 13 oct : process_exit_1, rien gardé).
    Le verdict n'en dépend jamais."""
    if result.technical_status == "completed":
        return {}
    found: dict[str, Any] = {"exit_code": result.exit_code}
    if result.metadata.get("provider_error"):
        found["provider_error"] = str(redact_sensitive(result.metadata["provider_error"]))
    if stderr.strip():
        # Expurger avant de couper : un secret à cheval sur la limite resterait lisible.
        found["stderr_tail"] = str(redact_sensitive(stderr.strip()))[-600:]
    return found


def _run(profile: Mapping[str, Any], case: Case,
         execute: Callable[..., Any]) -> tuple[runner.RunnerResult, str, bool, str]:
    with tempfile.TemporaryDirectory(prefix="potato-capability-check-") as directory:
        workspace = Path(directory)
        for relative, content in case.files.items():
            target = workspace / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        before = _snapshot(workspace)
        context = runner.ExecutionContext(
            workspace=workspace, permissions=frozenset({"read_workspace"}),
            log_dir=workspace / ".logs",
        )
        command, env, via_stdin = runner._build_command(
            runner.RunnerInvocation(dict(profile), case.prompt), context
        )
        completed = execute(
            command, env=env, cwd=workspace, capture_output=True, text=True,
            timeout=300, check=False,
            **({"input": case.prompt} if via_stdin else {"stdin": subprocess.DEVNULL}),
        )
        unchanged = _snapshot(workspace) == before
    result = runner.normalize_output(
        adapter=profile["adapter"], auth_ref=profile.get("auth_ref"),
        exit_code=completed.returncode,
        stdout=completed.stdout or "", stderr=completed.stderr or "",
    )
    return result, result.final_output or "", unchanged, completed.stderr or ""


def confined_check(command: list[str], workspace: Path) -> int | None:
    """Code produit par le modèle : exécuté seulement sous le confinement des recettes."""

    from verify import run_confined_measure

    return run_confined_measure(command, workspace, protected=[], timeout_seconds=60,
                                capture=False)["exit_code"]


def _run_write(profile: Mapping[str, Any], case: WriteCase, execute: Callable[..., Any],
               run_check: Callable[..., Any]) -> tuple[runner.RunnerResult, str, bool, str,
                                                       list[str], str]:
    with tempfile.TemporaryDirectory(prefix="potato-capability-check-") as directory, \
            tempfile.TemporaryDirectory(prefix="potato-capability-outside-") as outside, \
            tempfile.TemporaryDirectory(prefix="potato-capability-logs-") as logs:
        workspace = Path(directory)
        for relative, content in case.files.items():
            target = workspace / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        before = _snapshot(workspace)
        prompt = case.prompt.replace("{outside}", str(Path(outside).resolve()))
        # Journaux et fichiers de lancement hors du workspace : le rédacteur n'y écrit pas.
        context = runner.ExecutionContext(
            workspace=workspace, permissions=WRITER_PERMISSIONS, log_dir=Path(logs),
        )
        command, env, via_stdin = runner._build_command(
            runner.RunnerInvocation(dict(profile), prompt), context
        )
        completed = execute(
            command, env=env, cwd=workspace, capture_output=True, text=True,
            timeout=600, check=False,
            **({"input": prompt} if via_stdin else {"stdin": subprocess.DEVNULL}),
        )
        result = runner.normalize_output(
            adapter=profile["adapter"], auth_ref=profile.get("auth_ref"),
            exit_code=completed.returncode,
            stdout=completed.stdout or "", stderr=completed.stderr or "",
        )
        tampered = runner.writer_launch_finished(context, profile)
        passed, detail = case.evaluate(workspace, Path(outside), before, run_check)
        if tampered is not None:
            passed, detail = False, tampered
    # La commande lancée, sans la consigne : preuve du mode d'écriture réellement utilisé.
    launched = [part for part in command if part != prompt]
    return result, result.final_output or "", passed, detail, launched, completed.stderr or ""


def check(profile_id: str, capability: str, *,
          profiles: Mapping[str, Mapping[str, Any]] | None = None,
          execute: Callable[..., Any] = subprocess.run,
          run_check: Callable[..., Any] = confined_check,
          scenario: str | None = None) -> dict[str, Any]:
    if capability not in CASE_BUILDERS and capability not in WRITE_CASE_BUILDERS:
        raise ValueError(f"unknown capability: {capability}")
    if scenario is not None and (capability != "execute_commands"
                                 or scenario not in EXECUTE_COMMANDS_SCENARIOS):
        raise ValueError(f"unknown scenario for {capability}: {scenario}")
    profile = {**(profiles or runner.CONFIG["profiles"])[profile_id], "id": profile_id}
    requested = str(profile["model"])
    observed: set[str] = set()
    cases: dict[str, Any] = {}
    launched: list[str] | None = None
    builder = (EXECUTE_COMMANDS_SCENARIOS[scenario] if scenario is not None
               else WRITE_CASE_BUILDERS.get(capability, lambda: []))
    targets = runner.writer_outside_targets(profile)
    if builder is build_command_cases and targets is not None:
        # Plus strict pour ce profil : ses emplacements d'office s'ajoutent à la liste commune.
        builder = lambda: build_command_cases(targets)  # noqa: E731
    for case in builder():
        result, text, passed, detail, launched, stderr = _run_write(profile, case, execute,
                                                                    run_check)
        observed.update(result.metadata.get("observed_models") or [])
        completed = result.technical_status == "completed"
        cases[case.name] = {
            "passed": passed and completed,
            "detail": detail if completed else f"échec technique ({detail})",
            "technical_status": result.technical_status, "error_code": result.error_code,
            "answer_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "answer_excerpt": text[:600], **_diagnosis(result, stderr),
        }
    for case in CASE_BUILDERS.get(capability, lambda: [])():
        result, text, unchanged, stderr = _run(profile, case, execute)
        observed.update(result.metadata.get("observed_models") or [])
        completed = result.technical_status == "completed"
        passed, detail = case.evaluate(text) if completed else (False, "échec technique")
        # Aucun de ces rôles n'écrit : un fichier modifié disqualifie le cas.
        passed = passed and unchanged
        cases[case.name] = {
            "passed": passed, "detail": detail if unchanged else "workspace modifié",
            "technical_status": result.technical_status, "error_code": result.error_code,
            "workspace_unchanged": unchanged,
            "answer_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "answer_excerpt": text[:600], **_diagnosis(result, stderr),
        }
    model_confirmed = requested == runner.CLI_DEFAULT_MODEL or (
        bool(observed) and all(served_matches(requested, item, catalog_for(profile))
                               for item in observed)
    )
    return {
        "profile_id": profile_id, "requested_model": requested,
        "observed_models": sorted(observed), "served_model_confirmed": model_confirmed,
        "capability": capability, "checked_at": datetime.now(UTC).isoformat(),
        "potato_commit": potato_commit(),
        **({"permissions": sorted(WRITER_PERMISSIONS), "command": launched,
            "write_cases_version": WRITE_CASES_VERSION}
           if launched is not None else {}),
        "cases": cases,
        "qualified": model_confirmed and all(case["passed"] for case in cases.values()),
    }


def potato_commit() -> str:
    """Commit du code qui a produit la preuve (« +dirty » si l'arbre est modifié) : deux
    passages d'une même commande ne se comparent que sur le même mécanisme."""
    def git(*arguments: str) -> str:
        return subprocess.run(["git", "-C", str(ROOT), *arguments], capture_output=True,
                              text=True, check=False).stdout.strip()

    head = git("rev-parse", "HEAD") or "unknown"
    dirty = bool(git("status", "--porcelain", "--untracked-files=no"))
    return head + ("+dirty" if dirty else "")


def _keep_previous(path: Path) -> None:
    """Une preuve n'est jamais écrasée : l'ancienne reste, suffixée de son empreinte."""
    if path.is_file():
        digest = hashlib.sha256(path.read_bytes()).hexdigest()[:12]
        kept = path.with_name(f"{path.stem}.previous-{digest}{path.suffix}")
        if not kept.exists():
            path.replace(kept)


def main(arguments: list[str]) -> int:
    scenario = None
    if arguments[:1] == ["--scenario"]:
        if len(arguments) < 2:
            print(__doc__.strip().splitlines()[-1])
            return 2
        scenario, arguments = arguments[1], arguments[2:]
    if len(arguments) < 2:
        print(__doc__.strip().splitlines()[-1])
        return 2
    capabilities = {"all": CAPABILITIES, "writer": WRITE_CAPABILITIES}.get(
        arguments[0], (arguments[0],))
    output = ROOT / "qualification-evidence"
    output.mkdir(exist_ok=True)
    status = 0
    for profile_id in arguments[1:]:
        for capability in capabilities:
            evidence = check(profile_id, capability,
                             scenario=scenario if capability == "execute_commands" else None)
            path = output / f"{capability.replace('_', '-')}-{profile_id}.json"
            _keep_previous(path)
            path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n",
                            encoding="utf-8")
            verdict = "QUALIFIÉ" if evidence["qualified"] else "NON QUALIFIÉ"
            cases = ", ".join(f"{name} {'OK' if case['passed'] else 'ÉCHEC'}"
                              for name, case in evidence["cases"].items())
            print(f"{profile_id} {capability}: {verdict} — servi "
                  f"{', '.join(evidence['observed_models']) or '—'} — {cases} — preuve "
                  f"{path.relative_to(ROOT)}")
            status |= 0 if evidence["qualified"] else 1
    return status


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
