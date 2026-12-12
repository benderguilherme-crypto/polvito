"""Outcomes des candidats Arena, lus dans l'audit du juge à l'aveugle.

Lecture seule, comme `outcomes` : rien n'est écrit ici. Un verdict ne devient
une mesure que s'il est aveugle, indépendant, exploitable et désigne un
candidat précis parmi au moins deux réellement comparés. Tout le reste est
neutre — jamais un échec.

L'attribution passe uniquement par le mapping enregistré (étiquette →
artefact réel → profil réel) : l'ordre de production n'intervient jamais.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Mapping

import execution_roles
from models import Artifact, VerificationKind, VerificationVerdict

ARENA_SIGNAL = "arena_comparison"
BLINDING_SCHEMA = "potato.arena_blinding.v1"
NEUTRAL_VERDICTS = frozenset({"tie", "insufficient_evidence", "none_admissible"})


def _models(metadata: Mapping[str, Any]) -> set[str]:
    return {
        str(model).lower()
        for model in (metadata.get("model"), *(metadata.get("observed_models") or ()))
        if isinstance(model, str) and model and model != "cli-default"
    }


def _verdict(judge: Artifact) -> tuple[Mapping[str, Any] | None, str | None]:
    """Résultat du juge relu dans son rapport, refusé si le fichier a changé."""
    try:
        content = Path(judge.location).read_bytes()
    except OSError:
        return None, "judge_report_unreadable"
    if hashlib.sha256(content).hexdigest() != judge.metadata.get("sha256"):
        return None, "judge_report_integrity"
    try:
        report = json.loads(content)
    except ValueError:
        return None, "judge_report_unreadable"
    result = report.get("result") if isinstance(report, Mapping) else None
    return (result if isinstance(result, Mapping) else None), None


def _judgement(evidence: Any, judge: Artifact) -> dict[str, Any]:
    """Décide si ce jugement est exploitable ; rend aussi ce qu'il faut pour l'audit."""
    audit = judge.metadata.get("arena_blinding")
    mapping = judge.metadata.get("blind_mapping")
    if not isinstance(mapping, Mapping):
        return {"reason": "not_blind", "mapping": {}}
    mapping = {str(label): str(artifact) for label, artifact in mapping.items()}
    found = {label: evidence.artifacts.get(artifact) for label, artifact in mapping.items()}
    if not isinstance(audit, Mapping):
        # Ancien juge : le mapping enregistré nomme les candidats comparés,
        # mais sans audit d'aveuglement rien ne prouve un jugement exploitable.
        # Chaque candidat reçoit un neutre, jamais un succès ni un échec.
        return {"audit": {}, "mapping": mapping, "candidates": found, "reason": "not_blind"}
    base = {"audit": audit, "mapping": mapping, "candidates": found}
    presented = audit.get("presented_order")
    expected = (
        {f"candidate_{chr(65 + index)}": str(item) for index, item in enumerate(presented)}
        if isinstance(presented, list) else None
    )
    if (
        audit.get("schema") != BLINDING_SCHEMA or audit.get("blind") is not True
        or audit.get("mapping") != mapping or expected != mapping
        or sorted(mapping.values()) != sorted(map(str, audit.get("original_order") or []))
        or any(item is None for item in found.values())
    ):
        return {**base, "reason": "invalid_blind_mapping"}
    if len(mapping) < 2:
        return {**base, "reason": "single_survivor"}
    profiles = {label: item.metadata.get("profile_id") for label, item in found.items()}
    if any(not isinstance(value, str) or not value for value in profiles.values()):
        return {**base, "reason": "ambiguous_attribution"}
    if len(set(profiles.values())) != len(profiles):
        # Un profil opposé à lui-même ne dit rien de sa qualité relative.
        return {**base, "reason": "duplicate_candidate_profile"}
    judge_profile = judge.metadata.get("profile_id")
    # L'indépendance enregistrée doit être confirmée, jamais seulement crue.
    producer_models = set().union(*(_models(item.metadata) for item in found.values()))
    if audit.get("judge_in_producers") is not False or judge_profile in profiles.values():
        return {**base, "reason": "judge_in_producers"}
    if (audit.get("judge_same_model_as_producer") is not False
            or _models(judge.metadata) & producer_models):
        return {**base, "reason": "judge_same_model_as_producer"}
    accepted = [
        row for row in evidence.verifications
        if row.kind is VerificationKind.POLICY and row.details.get("artifact_id") == judge.id
    ]
    if not accepted or any(row.verdict is not VerificationVerdict.PASSED for row in accepted):
        return {**base, "reason": "judge_output_rejected"}
    result, problem = _verdict(judge)
    if problem is not None or result is None:
        return {**base, "reason": problem or "invalid_verdict"}
    if result.get("comparison_status") == "single_survivor":
        return {**base, "reason": "single_survivor"}
    verdict = result.get("verdict")
    if verdict in NEUTRAL_VERDICTS:
        return {**base, "reason": str(verdict)}
    if verdict not in mapping:
        return {**base, "reason": "invalid_verdict"}
    return {**base, "reason": None, "winner": verdict}


def arena_events(evidence: Any, judge: Artifact) -> list[Any]:
    from outcomes import (SERVED_MODEL_MISMATCH, OutcomeEvent, _served, dedup_key,
                          served_mismatch, unverified_identity)

    decision = _judgement(evidence, judge)
    compared = [item for item in (decision.get("candidates") or {}).values() if item is not None]
    if decision["reason"] is None and any(
            served_mismatch(item.metadata) for item in (judge, *compared)):
        # Un candidat ou le juge servi par un autre modèle que celui demandé : la
        # comparaison n'est pas celle des profils annoncés, personne n'est crédité.
        decision = {**decision, "reason": SERVED_MODEL_MISMATCH}
    elif decision["reason"] is None and unverified_identity(judge.metadata) is not None:
        # Juge sans modèle servi rapporté : son verdict n'est la preuve de rien.
        decision = {**decision, "reason": unverified_identity(judge.metadata)}
    audit = decision.get("audit") or {}
    winner = decision.get("winner")
    events = []
    for label, candidate in sorted((decision.get("candidates") or {}).items()):
        if candidate is None:
            continue
        task = evidence.tasks.get(candidate.task_id or "")
        role = execution_roles.resolve_role(
            task.metadata if task is not None else None,
            task.kind if task is not None else None,
        )
        profile_id = candidate.metadata.get("profile_id")
        profile_id = profile_id if isinstance(profile_id, str) and profile_id else None
        if decision["reason"] is None and unverified_identity(candidate.metadata) is not None:
            # Candidat sans modèle servi rapporté : son résultat reste visible, neutre ;
            # ceux des candidats d'identité établie comptent.
            result, reason = "neutral", unverified_identity(candidate.metadata)
        elif decision["reason"] is None:
            result, reason = ("success" if label == winner else "failure"), None
        else:
            result, reason = "neutral", decision["reason"]
        sha = candidate.metadata.get("sha256")
        policy_ids = sorted(
            row.id for row in evidence.verifications
            if row.kind is VerificationKind.POLICY and row.details.get("artifact_id") == judge.id
        )
        events.append(OutcomeEvent(
            # Une série par jugement : le juge (son rapport) et le candidat la fixent.
            dedup_key=dedup_key(
                run_id=evidence.run.id, signal=ARENA_SIGNAL, profile_id=profile_id,
                role=role, artifact_id=candidate.id, artifact_sha256=sha,
                anchors=(candidate.attempt_id, judge.id),
            ),
            signal=ARENA_SIGNAL, result=result, neutral_reason=reason, role=role,
            profile_id=profile_id, runtime_db=evidence.store.database_path,
            run_id=evidence.run.id, root_run_id=evidence.root_run_id,
            task_id=candidate.task_id, attempt_id=candidate.attempt_id,
            artifact_id=candidate.id, artifact_sha256=sha,
            verification_ids=tuple(policy_ids), decision_id=evidence.decision_id,
            model_requested=(str(candidate.metadata["model"])
                             if candidate.metadata.get("model") else None),
            model_served=_served(candidate.metadata),
            methodology=candidate.metadata.get("methodology") or evidence.methodology,
            task_type=evidence.task_type,
            context={
                "candidate_label": label, "winner_label": winner,
                "compared_count": len(decision.get("mapping") or {}),
                "blind": audit.get("blind") is True,
                "label_seed": audit.get("seed"),
                "mapping": dict(decision.get("mapping") or {}),
                "judge_profile": judge.metadata.get("profile_id"),
                "judge_same_family_as_producer": audit.get("judge_same_family_as_producer"),
                "judge_report_artifact_id": judge.id,
                "judge_task_id": judge.task_id, "judge_attempt_id": judge.attempt_id,
            },
        ))
    return events


def arena_judges(evidence: Any) -> list[Artifact]:
    return sorted(
        (item for item in evidence.artifacts.values()
         if item.metadata.get("multi_agent_role") == "arena_judge"),
        key=lambda item: item.id,
    )
