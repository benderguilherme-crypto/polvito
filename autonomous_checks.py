"""Contrôles comptés du mode autonome, hors des tâches du programme.

- contrôles de connexion (un appel de modèle par profil) ;
- critères exécutés sur la base au lancement, après le « oui » qui les a montrés,
  confinés comme la vérification officielle : un critère déjà satisfait avant
  tout travail ne prouve rien, et rien n'est lancé.

Chacun est réservé dans le governor sur le budget du mode, puis déclaré lancé
avec le PID réel : rien n'échappe au plafond.
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import Any, Callable

BASELINE_TIMEOUT_SECONDS = 120


def _candidate(profile_id: str) -> dict[str, Any]:
    """Candidat du governor tel que l'AdmittedRunner le construit (pools compris)."""

    import potato

    candidate: dict[str, Any] = {"profile_id": profile_id,
                                 "access_binding_id": f"{profile_id}:access"}
    registry = potato._active_registry()
    if registry is not None and profile_id in registry.profiles:
        binding = registry.bindings[registry.profiles[profile_id].access_binding_id]
        candidate.update(access_binding_id=binding.id, pool_ids=binding.pool_ids,
                         pool_limits={pool: registry.pools[pool].limits
                                      for pool in binding.pool_ids})
    return candidate


def governed_probes(runtime_root: Path, root_id: str, profile_ids: list[str],
                    profiles: dict[str, Any], *, writers: list[str],
                    probe: Callable[..., Any] | None = None) -> list[Any]:
    """Contrôles de connexion facturés sur le budget du mode, un par profil.

    Sans financement, aucun contrôle ne part (BudgetRefused). Le processus réel
    est déclaré au governor dès son lancement : un contrôle lancé est compté.
    """

    from governor import ResourceGovernor
    from model_probe import WRITE_PERMISSIONS, probe_profile, run_probe_process

    governor = ResourceGovernor(runtime_root)
    results = []
    for profile_id in profile_ids:
        candidate = _candidate(profile_id)
        if not governor.can_fund(candidate, root_run_id=root_id):
            from governor import BudgetRefused

            raise BudgetRefused("connection check cannot be funded")
        reservation = governor.reserve(
            candidate, root_run_id=root_id, run_id=root_id, store_path="",
            anchor_kind="adhoc", anchor_id=f"connection-check:{uuid.uuid4()}",
            phase="connection_check", role="probe", execution_class="adhoc")

        def execute(command, **kwargs):
            # Même exécuteur que tout contrôle (groupe de processus arrêté en entier) ;
            # le processus réel est déclaré au governor dès son lancement.
            return run_probe_process(
                command, on_start=lambda pid: governor.process_started(reservation.id, pid),
                **kwargs)

        profile = {**profiles[profile_id], "id": profile_id}
        options = {"permissions": WRITE_PERMISSIONS} if profile_id in writers else {}
        try:
            result = (probe or probe_profile)(profile, execute=execute, **options)
            # Un contrôle qui a rendu une réponse a consommé un appel, même simulé.
            governor.process_started(reservation.id, os.getpid())
        finally:
            governor.settle(reservation.id)
        results.append(result)
    return results


def _confined_run(command: list[str], workspace: Path, runtime_root: Path, governor: Any,
                  reservation_id: str, project: Path | None = None) -> str:
    """Même confinement que la vérification officielle (verify.run_confined_check)."""

    from verify import run_confined_check

    code, problem = run_confined_check(
        command, workspace, protected=[Path(runtime_root)],
        timeout_seconds=BASELINE_TIMEOUT_SECONDS, project=project,
        on_started=lambda pid: governor.process_started(reservation_id, pid))
    if problem is not None:
        return "environment"
    return "passed" if code == 0 else "failed"


def baseline_results(runtime_root: Path, root_id: str, workspace: Path, base_commit: str,
                     criteria: list[dict[str, Any]]) -> dict[str, str]:
    """Chaque critère sur la base, après le « oui » qui a montré ses commandes :
    « failed » attendu ; « passed » ou « environment » rendent le contrat inévaluable."""

    from governor import BudgetRefused, ResourceGovernor
    from workspace import create_readonly_snapshot, destroy_readonly_snapshot

    governor = ResourceGovernor(runtime_root)
    candidate = {"profile_id": "local-command", "access_binding_id": "local-process"}
    snapshot = create_readonly_snapshot(workspace, Path(runtime_root) / "autonomous-baseline",
                                        execution_id=f"baseline-{uuid.uuid4().hex[:12]}",
                                        source_commit=base_commit)
    results: dict[str, str] = {}
    try:
        for item in criteria:
            if not governor.can_fund(candidate, root_run_id=root_id):
                raise BudgetRefused("baseline criterion cannot be funded")
            reservation = governor.reserve(
                candidate, root_run_id=root_id, run_id=root_id, store_path="",
                anchor_kind="adhoc", anchor_id=f"baseline:{item['id']}:{uuid.uuid4()}",
                phase="baseline", role="verifier", execution_class="command",
                expected_contribution=item["id"])
            try:
                # Runtimes du projet source (``workspace``), jamais de l'instantané.
                results[item["id"]] = _confined_run(item["command"], snapshot, runtime_root,
                                                    governor, reservation.id,
                                                    project=workspace)
            finally:
                governor.settle(reservation.id)
    finally:
        destroy_readonly_snapshot(snapshot, Path(runtime_root) / "autonomous-baseline")
    return results
