#!/usr/bin/env python3
"""Préflight du Model Intelligence : le parcours complet, zéro fournisseur.

Simule, sans lancer un seul processus fournisseur :

    requête naturelle
    → méthodologie
    → rôles
    → admissibilité des candidats
    → classement mesuré
    → sélection
    → governor
    → admission
    → liaison d'exécution
    → provenance persistée

Le programme couvre plusieurs rôles dans un même parcours : il doit pouvoir
désigner des profils différents pour des rôles différents sans aucune règle
propre à un fournisseur. Le catalogue d'entrée est fictif : si la sélection
avait besoin de reconnaître un nom réel, ce préflight échouerait.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import runner  # noqa: E402
from admission import AdmittedRunner  # noqa: E402
from governor import ResourceGovernor  # noqa: E402
from performance import PerformanceSnapshot  # noqa: E402
from routing import IntelligenceRouter  # noqa: E402
from store import SQLiteStore  # noqa: E402


FAMILIES = ("family-north", "family-south", "family-east")


def _profile(profile_id, family, quals, *, writer=False, cost=None):
    options = {
        "available": True, "qualifications": dict(quals),
        "quota": {"max_concurrency": 2, "account_max_concurrency": 2},
    }
    if cost is not None:
        options["cost_per_invocation"] = cost
    write_state = "validated" if writer else "rejected"
    return {
        "id": profile_id, "adapter": f"adapter-{family}", "model": f"model-{profile_id}",
        "family": family, "auth_ref": f"auth-{profile_id}", "options": options,
        "capabilities": {
            "read_workspace": "validated", "structured_output": "validated",
            "review": "validated", "judge": "validated",
            "write_isolated_workspace": write_state, "execute_commands": write_state,
            "write_code": write_state,
        },
    }


def _inventory():
    roles = ("investigation", "review", "judge", "synthesis", "architecture",
             "bug_fix", "feature", "general")
    catalogue = {}
    for index, (name, family) in enumerate((
        ("profile-alpha", FAMILIES[0]), ("profile-bravo", FAMILIES[1]),
        ("profile-charlie", FAMILIES[2]), ("profile-delta", FAMILIES[0]),
    )):
        catalogue[name] = _profile(
            name, family, {role: 0.5 for role in roles},
            writer=index in (1, 3), cost=1.0 + index,
        )
    return catalogue


def _measurement(profile_id, key, ok, task_fail, mean):
    samples = ok + task_fail
    return {
        "profile_id": profile_id, "provider_id": f"provider-{profile_id}",
        "dimension": "role", "key": key, "sample_count": samples,
        "success_count": ok, "task_failure_count": task_fail,
        "infra_failure_count": 0,
        "success_rate": round(ok / samples, 6), "mean_duration_seconds": mean,
        "status": "measured",
        "provenance": {"record_count": samples, "digest": "0" * 64},
    }


def _snapshot():
    """Mesures fictives : chaque rôle a un gagnant différent."""
    return PerformanceSnapshot({"min_samples": 3, "qualifications": [
        _measurement("profile-alpha", "investigation", 38, 2, 12.0),
        _measurement("profile-bravo", "investigation", 18, 22, 4.0),
        _measurement("profile-charlie", "investigation", 20, 20, 6.0),
        _measurement("profile-delta", "investigation", 19, 21, 5.0),
        _measurement("profile-alpha", "review", 16, 24, 9.0),
        _measurement("profile-bravo", "review", 17, 23, 8.0),
        _measurement("profile-charlie", "review", 37, 3, 7.0),
        _measurement("profile-delta", "review", 18, 22, 6.0),
        _measurement("profile-alpha", "judge", 15, 25, 9.0),
        _measurement("profile-bravo", "judge", 36, 4, 8.0),
        _measurement("profile-charlie", "judge", 16, 24, 7.0),
        _measurement("profile-delta", "judge", 17, 23, 6.0),
    ]})


def _plan(request, inventory, snapshot):
    from methodology import MethodologyCatalog
    from supermode import SuperMode

    decision = SuperMode(MethodologyCatalog(ROOT)).plan(request)
    router = IntelligenceRouter(inventory, planner=None, snapshot=snapshot)
    raw = router.plan(request, workspace=str(ROOT))
    plan = router.apply_frozen_authority(
        raw, task_type=decision.task_type, needs_write=decision.write_intent,
        methodology=decision.selected_methodology,
    )
    return decision, plan, router


def _bind(root, inventory, snapshot, profile_id, role):
    """Governor → admission → liaison d'exécution, sans lancer de processus."""
    admitted = AdmittedRunner(root, default_scope="adhoc", snapshot=snapshot)
    context = runner.ExecutionContext(
        root, frozenset({"read_workspace"}), root / "logs",
        admission={"scope": "adhoc", "role": role},
    )
    invocation = runner.RunnerInvocation(inventory[profile_id], "preflight")
    bound = admitted.prepare(invocation, context)
    token = bound.admission_token
    admitted.cancel_prepared(bound)
    return {
        "profile_id": token.profile_id, "role": role,
        "permissions": sorted(token.permissions),
        "reservation": bool(token.reservation_id),
    }


def main() -> int:
    inventory = _inventory()
    snapshot = _snapshot()
    failures: list[str] = []
    lines: list[str] = []

    requests = {
        "investigation": "analyse ce comportement inattendu du cache",
        "review": "fais une code review de ce module",
        "architecture": "compare deux approches pour ce choix d'architecture",
        "bug_fix": "corrige ce bug de cache",
    }
    per_role: dict[str, str] = {}
    for label, request in requests.items():
        decision, plan, router = _plan(request, inventory, snapshot)
        lines.append(f"=== {label} ===")
        lines.append(f"  requête       : {request}")
        lines.append(f"  méthodologie  : {decision.selected_methodology}")
        lines.append(f"  topologie     : {plan.topology} (task_type={plan.task_type})")
        lines.append(f"  instantané    : {plan.selection_snapshot_id}")
        if plan.selection_snapshot_id != snapshot.id:
            failures.append(f"{label}: le plan ne porte pas l'instantané utilisé")
        if not plan.selection_evidence:
            failures.append(f"{label}: aucune provenance de sélection persistée")
        for entry in plan.selection_evidence:
            per_role.setdefault(entry["role"], entry["selected"] or "-")
            lines.append(
                f"   - rôle {entry['role']:14s} → {entry['selected'] or '-':16s} "
                f"[{entry['confidence']}] exclus="
                f"{[item['reason'] for item in entry['excluded']] or 'aucun'}"
            )
            if not entry["rationale"]:
                failures.append(f"{label}/{entry['role']}: décision sans justification")
            if entry["snapshot_id"] != snapshot.id:
                failures.append(f"{label}/{entry['role']}: instantané incohérent")
        # La reprise doit rejouer exactement la même décision.
        from routing import task_plan_from_dict

        restored = task_plan_from_dict(json.loads(json.dumps(plan.as_dict())))
        if restored.team != plan.team or restored.selection_evidence != plan.selection_evidence:
            failures.append(f"{label}: la reprise ne rejoue pas la même décision")
        lines.append("")

    lines.append("=== rôles et profils retenus ===")
    for role in sorted(per_role):
        lines.append(f"  {role:16s} → {per_role[role]}")
    distinct = {value for value in per_role.values() if value != "-"}
    if len(distinct) < 2:
        failures.append(
            "un seul profil pour tous les rôles : la mesure ne différencie rien"
        )
    lines.append("")

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "logs").mkdir()
        lines.append("=== governor / admission / liaison ===")
        for role, profile_id in sorted(per_role.items()):
            if profile_id == "-":
                continue
            try:
                bound = _bind(root, inventory, snapshot, profile_id, role)
            except Exception as error:  # blocker déterministe du chemin
                failures.append(f"admission {role}/{profile_id}: {error}")
                continue
            lines.append(
                f"  {role:16s} {bound['profile_id']:16s} "
                f"permissions={bound['permissions']} réservation={bound['reservation']}"
            )
            if bound["permissions"] != ["read_workspace"]:
                failures.append(f"{role}: l'admission a élargi les permissions")
        governor = ResourceGovernor(root)
        observations = governor.database_path
        lines.append(f"  governor      : {Path(observations).name}")

    print("\n".join(lines))
    if failures:
        print("PREFLIGHT BLOQUÉ")
        for item in failures:
            print(f"  - {item}")
        return 1
    print("PREFLIGHT OK — aucune invocation fournisseur")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
