"""Instantané candidat préparé automatiquement après des résultats vérifiés.

L'instantané actif ne change jamais ici. Après l'enregistrement de résultats
vérifiés (notes d'une grille indépendante, outcomes officiels rattrapés), la même
compilation que `potato qualification status --candidate-output` est rejouée dans
`<runtime>/snapshot-candidates/`, puis comparée à l'actif :

* mesures : ce qui apparaît, disparaît ou change (effectif, succès, statut) ;
* décisions : pour chaque rôle principal, le classement du moteur de sélection sur
  les profils actifs, avec l'actif puis avec le candidat ;
* promotion : commande exacte (empreinte du fichier examiné) et commande de retour
  (empreinte de l'actif remplacé), ou motifs de refus.

La promotion reste explicite (`potato qualification promote`) et refuse d'elle-même
un candidat non reproductible ou qui mélange des versions de modèle. Ici, en plus,
un candidat sans preuve nouvelle n'est pas gardé, et un candidat qui perd une preuve
brute de l'actif (`qualification.evidence_integrity`) est déclaré non promouvable.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

CANDIDATE_DIR = "snapshot-candidates"
REPORT_SCHEMA = "potato.snapshot_candidate_report.v1"
_BASE = ("read_workspace", "structured_output")
_WRITE = ("read_workspace", "write_isolated_workspace", "execute_commands", "write_code")
# (clé de rôle, capacités exigées, rôle d'exécution lu en premier)
ROLE_VIEWS: tuple[tuple[str, tuple[str, ...], str | None], ...] = (
    ("judge", (*_BASE, "judge"), None),
    ("review", ("read_workspace", "review"), None),
    ("bug_fix", _BASE, None),
    ("architecture", _BASE, None),
    ("investigation", _BASE, None),
    ("bug_fix", _WRITE, "writer"),
    ("feature", _WRITE, "writer"),
)


def _file_sha(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def _entries(payload: Mapping[str, Any]) -> dict[tuple[str, str, str], Mapping[str, Any]]:
    index: dict[tuple[str, str, str], Mapping[str, Any]] = {}
    for entry in payload.get("qualifications", ()):
        key = (str(entry["profile_id"]), str(entry["dimension"]), str(entry["key"]))
        current = index.get(key)
        if current is None or entry.get("sample_count", 0) > current.get("sample_count", 0):
            index[key] = entry
    return index


def entry_changes(active: Mapping[str, Any], candidate: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Mesures qui changent entre l'actif et le candidat (rien n'est interprété)."""
    before, after = _entries(active), _entries(candidate)

    def view(entry: Mapping[str, Any] | None) -> dict[str, Any] | None:
        if entry is None:
            return None
        return {"status": entry.get("status"), "sample_count": entry.get("sample_count"),
                "success_count": entry.get("success_count")}

    changes = []
    for key in sorted(set(before) | set(after)):
        old, new = view(before.get(key)), view(after.get(key))
        if old != new:
            changes.append({"profile_id": key[0], "measure": f"{key[1]}/{key[2]}",
                            "active": old, "candidate": new})
    return changes


def decision_changes(active: Mapping[str, Any], candidate: Mapping[str, Any],
                     profiles: Mapping[str, Mapping[str, Any]], *,
                     policy: Any = None) -> list[dict[str, Any]]:
    """Classement de chaque rôle principal avec l'actif puis avec le candidat."""
    from execution_roles import evidence_keys
    from performance import PerformanceSnapshot
    from selection import select_profile_for_role

    inventory = {key: {**value, "id": key} for key, value in profiles.items()
                 if (value.get("options") or {}).get("available", True)}
    views = (PerformanceSnapshot(dict(active)), PerformanceSnapshot(dict(candidate)))
    rows = []
    for key, capabilities, role in ROLE_VIEWS:
        decisions = [select_profile_for_role(
            inventory, role=key, required_capabilities=capabilities,
            evidence_keys=evidence_keys(key, role=role), declared_key=key,
            snapshot=view, policy=policy, count=len(inventory) or 1) for view in views]
        before, after = decisions
        rows.append({
            "role": key if role is None else f"{key}:{role}",
            "active": {"ranked": list(before.ranked), "confidence": before.confidence},
            "candidate": {"ranked": list(after.ranked), "confidence": after.confidence},
            "changed": (list(before.ranked), before.confidence)
                       != (list(after.ranked), after.confidence),
        })
    return rows


def prepare_candidate(active_path: str | Path, runtime_root: str | Path, *,
                      profiles: Mapping[str, Mapping[str, Any]],
                      evidence_since: Mapping[str, str] | None = None,
                      max_evidence_age_days: int | None = None,
                      benchmark_root: str | Path | Sequence[str | Path] | None = None,
                      policy: Any = None, now: datetime | None = None) -> dict[str, Any]:
    """Compile un candidat, le compare à l'actif et prépare promotion et retour."""
    from qualification import compile_qualifications, load_qualifications, snapshot_freshness

    active_file = Path(active_path)
    root = Path(runtime_root)
    folder = root / CANDIDATE_DIR
    folder.mkdir(parents=True, exist_ok=True)
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%S%fZ")
    candidate_file = folder / f"candidate-{stamp}.json"
    if active_file.is_file():
        active = load_qualifications(active_file)
        status = snapshot_freshness(
            active_file, root, benchmark_root=benchmark_root, evidence_since=evidence_since,
            candidate_output=candidate_file, profiles=profiles,
            max_evidence_age_days=max_evidence_age_days)
        stale, conflicts = status["stale"], status["version_conflicts"]
    else:
        active = {"qualifications": [], "sources": {}}
        compile_qualifications(root, benchmark_root=benchmark_root, min_samples=3,
                               output=candidate_file, evidence_since=evidence_since,
                               max_evidence_age_days=max_evidence_age_days)
        from qualification import version_conflicts

        stale = True
        conflicts = version_conflicts(load_qualifications(candidate_file), profiles)
    candidate = load_qualifications(candidate_file)
    from qualification import evidence_integrity, integrity_reasons

    integrity = evidence_integrity(active if active_file.is_file() else None, candidate)
    reasons = []
    if not stale:
        reasons.append("no_new_evidence")
    if conflicts:
        reasons.append("version_conflicts")
    reasons += integrity_reasons(integrity)
    active_sha = _file_sha(active_file)
    report: dict[str, Any] = {
        "schema": REPORT_SCHEMA, "prepared_at": stamp,
        "active_path": str(active_file.resolve()), "active_sha256": active_sha,
        "candidate_path": None, "candidate_sha256": None,
        "promotable": not reasons, "refusal_reasons": reasons,
        "version_conflicts": conflicts, "evidence_integrity": integrity,
        "measure_changes": entry_changes(active, candidate),
        "decision_changes": decision_changes(active, candidate, profiles, policy=policy),
        "promote_command": None, "rollback_command": None,
    }
    if not stale:
        # Rien de nouveau : aucun fichier gardé.
        candidate_file.unlink()
        return report
    sha = _file_sha(candidate_file)
    runtime = f" --runtime-root {root}"
    benchmarks = "".join(f" --benchmark-root {item}" for item in (
        [benchmark_root] if isinstance(benchmark_root, (str, Path)) else benchmark_root or ()))
    report.update(candidate_path=str(candidate_file), candidate_sha256=sha)
    if not reasons:
        report["promote_command"] = (
            f"potato qualification promote --candidate {candidate_file} --sha256 {sha} "
            f"--input {active_file}{runtime}{benchmarks}")
        if active_sha is not None:
            report["rollback_command"] = (
                f"potato qualification rollback --sha256 {active_sha} "
                f"--input {active_file}{runtime}")
    report_file = candidate_file.with_suffix(".report.json")
    report_file.write_text(json.dumps(report, ensure_ascii=False, indent=1, sort_keys=True)
                           + "\n", encoding="utf-8")
    report["report_path"] = str(report_file)
    return report


def render_report(report: Mapping[str, Any]) -> list[str]:
    lines = ["INSTANTANÉ CANDIDAT (l'actif est inchangé)"]
    if report.get("candidate_path") is None:
        lines.append("  Aucune preuve nouvelle : aucun candidat gardé.")
        return lines
    lines.append(f"  Candidat : {report['candidate_path']}")
    changed = [row for row in report["decision_changes"] if row["changed"]]
    lines.append(f"  Mesures modifiées : {len(report['measure_changes'])} ; "
                 f"décisions modifiées : {len(changed)}")
    for row in changed:
        lines.append(f"    {row['role']} : {' > '.join(row['active']['ranked'])} "
                     f"({row['active']['confidence']}) → "
                     f"{' > '.join(row['candidate']['ranked'])} "
                     f"({row['candidate']['confidence']})")
    if report["promotable"]:
        lines.append(f"  Promotion (explicite) : {report['promote_command']}")
        if report.get("rollback_command"):
            lines.append(f"  Retour après promotion : {report['rollback_command']}")
    else:
        lines.append("  Promotion refusée : " + ", ".join(report["refusal_reasons"]))
    return lines
