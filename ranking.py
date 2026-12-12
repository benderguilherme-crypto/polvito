"""Pure V1.4 ranking rule shared by planning and admission."""

from __future__ import annotations

from typing import Any, Mapping, Sequence


def rank_profiles(
    profiles: Sequence[Mapping[str, Any]], qualification: str, *,
    judge_families: set[str] | None = None,
    secondary_qualification: str | None = None,
) -> list[Mapping[str, Any]]:
    def score(profile: Mapping[str, Any], key: str) -> float:
        return float(profile.get("options", {}).get("qualifications", {}).get(key, 0))

    if judge_families is not None:
        return sorted(
            profiles,
            key=lambda profile: (
                score(profile, qualification),
                profile["family"] not in judge_families,
                score(profile, secondary_qualification or "general"),
            ),
            reverse=True,
        )
    return sorted(
        profiles,
        key=lambda profile: (
            score(profile, qualification), score(profile, "general"), profile["id"]
        ),
        reverse=True,
    )


def prefer_distinct_families(
    profiles: Sequence[Mapping[str, Any]], count: int,
) -> list[Mapping[str, Any]]:
    """Étale les familles de modèles sur une liste déjà classée et admissible.

    Cette règle ne qualifie, n'admet et n'autorise personne : elle reçoit les
    profils que la permission, la qualification et l'admission ont déjà
    retenus, et ne fait que choisir l'ordre dans lequel un fan-out les prend.
    Un candidat dont la famille n'a pas encore servi passe devant un candidat
    d'une famille déjà prise ; à égalité de nouveauté, le classement existant
    tranche. Quand une seule famille est admissible, l'ordre reste celui du
    classement et la sélection reste homogène plutôt que bloquée.
    """

    ordered = list(profiles)
    if count <= 0 or not ordered:
        return []
    selected: list[int] = []
    families: set[Any] = set()
    while len(selected) < min(count, len(ordered)):
        available = [index for index in range(len(ordered)) if index not in selected]
        fresh = [
            index for index in available
            if ordered[index].get("family") not in families
        ]
        position = (fresh or available)[0]
        selected.append(position)
        families.add(ordered[position].get("family"))
    return [ordered[index] for index in selected]
