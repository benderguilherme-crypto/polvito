"""Une commande locale exécutée sur l'instantané d'un commit, confinée et budgétée.

Même chemin que /setup (`project_setup_run.execute`) : chaque commande est admise
dans un budget du governor (classe « command », jamais un appel de modèle), lancée
par `verify.run_confined_measure` sur une copie en lecture seule du commit visé,
puis la copie est détruite. Le projet de l'utilisateur n'est jamais touché.

Utilisé par /correct (le contrôle doit échouer sur le commit fautif et passer sur
HEAD) et par /blast-radius --prove (un fait prouvé en exécutant du code).
Le résultat dit ce qui s'est passé, rien de plus : « passed » = code de sortie 0,
« failed » = code non nul, « environment » = confinement, budget ou délai.
"""

from __future__ import annotations

import shlex
import uuid
from pathlib import Path
from typing import Any, Callable, Sequence

DEFAULT_TIMEOUT = 120
OUTPUT_TAIL = 1200


def parse_command(text: str) -> list[str]:
    """Commande tapée par l'utilisateur, découpée sans shell ; vide = refus."""

    try:
        return shlex.split(text)
    except ValueError:
        return []


def run_at_commits(runtime_root: Path, workspace: Path, command: Sequence[str],
                   commits: Sequence[tuple[str, str]], *, purpose: str,
                   runner: Callable[..., dict[str, Any]] | None = None,
                   timeout: float = DEFAULT_TIMEOUT,
                   overlays: dict[str, dict[str, bytes]] | None = None
                   ) -> list[dict[str, Any]]:
    """Exécute ``command`` sur chaque (étiquette, commit), dans l'ordre donné.

    ``runner`` remplace l'exécution confinée en test seulement (contrat de
    `verify.run_confined_measure`). ``overlays`` : par étiquette, fichiers écrits dans la
    copie avant exécution (le contrôle de HEAD posé sur l'ancien code)."""

    from governor import BudgetRefused, ResourceGovernor
    from redaction import redact_sensitive
    from verify import run_confined_measure
    from workspace import create_readonly_snapshot, destroy_readonly_snapshot

    import potato

    runtime_root = Path(runtime_root)
    root_id = f"{purpose}:{uuid.uuid4()}"
    potato._admitted_runner(runtime_root).admit_run(root_id, [],
                                                    invocation_limit=len(commits))
    governor = ResourceGovernor(runtime_root)
    snapshots = runtime_root / f"{purpose}-snapshots"
    execute = runner or run_confined_measure
    results = []
    for label, commit in commits:
        entry: dict[str, Any] = {"label": label, "commit": commit, "command": list(command),
                                 "governor_root": root_id}
        candidate = {"profile_id": "local-command", "access_binding_id": "local-process"}
        try:
            if not governor.can_fund(candidate, root_run_id=root_id):
                raise BudgetRefused(f"{purpose} command cannot be funded")
            reservation = governor.reserve(
                candidate, root_run_id=root_id, run_id=root_id, store_path="",
                anchor_kind="adhoc", anchor_id=f"{purpose}:{label}:{uuid.uuid4()}",
                phase=purpose, role="verifier", execution_class="command",
                expected_contribution=label)
        except BudgetRefused as error:
            results.append({**entry, "status": "environment", "reason": f"budget : {error}"})
            continue
        try:
            copy = create_readonly_snapshot(workspace, snapshots,
                                            execution_id=f"{purpose}-{uuid.uuid4().hex[:12]}",
                                            source_commit=commit)
        except Exception as error:  # noqa: BLE001 — commit illisible : rien n'est exécuté
            governor.settle(reservation.id)
            results.append({**entry, "status": "environment",
                            "reason": f"instantané impossible : {error}"})
            continue
        for relative, data in ((overlays or {}).get(label) or {}).items():
            target = (copy / relative).resolve()
            if target.is_relative_to(copy.resolve()):
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
        if (overlays or {}).get(label):
            entry["overlay"] = sorted(overlays[label])
        try:
            outcome = execute(list(command), copy, protected=[runtime_root],
                              timeout_seconds=float(timeout),
                              on_started=lambda pid: governor.process_started(
                                  reservation.id, pid))
        finally:
            governor.settle(reservation.id)
            destroy_readonly_snapshot(copy, snapshots)
        output = str(redact_sensitive(outcome.get("output") or ""))
        entry.update(exit_code=outcome.get("exit_code"), output_tail=output[-OUTPUT_TAIL:])
        if outcome.get("problem"):
            entry.update(status="environment", reason=str(outcome["problem"])[:200])
        else:
            entry["status"] = "passed" if outcome.get("exit_code") == 0 else "failed"
        results.append(entry)
    return results
