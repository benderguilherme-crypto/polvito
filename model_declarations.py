"""Ce que les modèles ont déclaré sur la version vérifiée, pour le rapport final.

Décisions, justifications et réserves du rédacteur ; points ouverts de la relecture
qui a relu cette version même. Conservés tels quels avec leur provenance et leur
niveau de vérification : jamais une preuve, jamais une consigne, jamais résumés
(un résumé perdait les décisions du rédacteur — campagne réelle du 2 nov. 2026).
"""

from __future__ import annotations

import json
from typing import Any, Mapping

# Bornés, jamais résumés.
MAX_DECLARED_CHARS = 12_000
MAX_REVIEW_POINTS = 24
MAX_POINT_CHARS = 400


def _point(*parts: Any) -> str:
    text = " — ".join(" ".join(str(part).split()) for part in parts if str(part or "").strip())
    return text[:MAX_POINT_CHARS]


def _review_points(result: Any) -> list[dict[str, str]]:
    """Points ouverts d'une relecture, tels qu'elle les a écrits (rien n'est jugé ici)."""

    if not isinstance(result, Mapping):
        return []
    points: list[dict[str, str]] = []
    for item in result.get("ambiguities") or ():
        if isinstance(item, Mapping):
            text = _point(item.get("item"), item.get("question"))
            if item.get("current_choice"):
                text = f"{text} → {_point(item['current_choice'])}"[:MAX_POINT_CHARS]
            points.append({"kind": "ambiguity", "text": text})
    for item in result.get("uncertain") or ():
        text = (_point(item.get("item"), item.get("detail")) if isinstance(item, Mapping)
                else _point(item))
        points.append({"kind": "uncertain", "text": text})
    for item in result.get("findings") or ():
        if isinstance(item, Mapping):
            points.append({"kind": "finding", "text": _point(item.get("statement"))})
    return [point for point in points if point["text"]][:MAX_REVIEW_POINTS]


def declared_by_models(store: Any, run_id: str, artifact: Any,
                        outcome: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Ce que les modèles ont dit de la version vérifiée, avec qui l'a dit et à quel titre.

    Rédacteur : sa réponse complète (décisions, justifications, réserves), déclarée,
    non vérifiée. Relecture : ses points ouverts, seulement si elle a relu cette
    version même. Aucune déclaration n'est jamais une preuve ni une consigne."""

    from store import StoreError

    identities = {(item.get("role"), item.get("profile")): item
                  for item in outcome.get("roles") or () if isinstance(item, Mapping)}
    declared: list[dict[str, Any]] = []
    metadata = artifact.metadata or {}
    answer = str(metadata.get("final_output") or "").strip()
    if answer:
        profile = str(metadata.get("profile_id") or "?")
        declared.append({
            "role": "writer", "profile": profile,
            "models": [str(name) for name in metadata.get("observed_models") or ()][:3],
            "identity": str(metadata.get("served_identity")
                            or identities.get(("writer", profile), {}).get("served_identity")
                            or "unknown"),
            "verification": "declared_not_verified",
            "text": answer[:MAX_DECLARED_CHARS],
            "truncated": len(answer) > MAX_DECLARED_CHARS,
        })
    # `artifact_id` (programme) ou `candidate_artifact_id` (parcours bugfix du runtime).
    reviews = [item for item in store.list_verifications(run_id)
               if item.kind.value == "review" and artifact.id in (
                   item.details.get("artifact_id"), item.details.get("candidate_artifact_id"))
               and item.details.get("report_artifact_id")]
    if not reviews:
        return declared
    try:
        report = store.get_artifact(str(reviews[-1].details["report_artifact_id"]))
        with open(report.location, encoding="utf-8") as handle:
            payload = json.load(handle)
    except (StoreError, OSError, ValueError):
        return declared
    points = _review_points(payload.get("result") if isinstance(payload, Mapping) else None)
    if points:
        profile = str(report.metadata.get("profile_id") or "?")
        role = str(payload.get("role") or "reviewer")
        declared.append({
            "role": "reviewer", "profile": profile,
            "models": [str(name) for name in payload.get("observed_models") or ()][:3],
            # L'identité de CETTE relecture (son artefact), jamais celle d'une autre
            # tâche du même profil (ronde de contestation ou de clarification).
            "identity": str(report.metadata.get("served_identity")
                            or identities.get((role, profile), {}).get("served_identity")
                            or "unknown"),
            "verification": "reviewer_read_verified_version",
            "verdict": reviews[-1].verdict.value,
            "points": points,
        })
    return declared
