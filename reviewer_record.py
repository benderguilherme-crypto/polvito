"""Constats des relecteurs recopiés par le core dans un livrable d'interrogate.

Le core recopie mot pour mot les constats des relecteurs (`reviewer_findings`) dans
la réconciliation, puis dans sa réparation : un réparateur ne peut ni en ajouter ni
en réécrire. Réception V3, inv-v3c (run ef6a4c39) : un relecteur avait écrit
« Preuve exécutée : … » pour des commandes lancées dans son bac à sable, qu'aucune
vérification de commande de ce run n'enregistre. Le réparateur les a retirées de sa
voix propre, mais le core les a recopiées à l'identique ; le vérificateur a refusé un
livrable qui présentait encore ces affirmations comme des preuves.

Le réparateur peut désormais RETIRER une preuve ou un constat recopié qu'il ne peut
pas fonder ; il ne peut toujours rien ajouter ni réécrire. Le retrait est inscrit
dans le livrable (`withdrawn_by_repair`) ; l'original reste dans l'artefact du
relecteur, nommé par `artifact_id`. Une proposition qui sort de ce cadre est ignorée
en bloc : la recopie du core est gardée telle quelle, et le vérificateur juge.
"""

from __future__ import annotations

import copy
from typing import Any, Mapping, Sequence

WITHDRAWN_FIELD = "withdrawn_by_repair"


def _subsequence(kept: Any, original: Sequence[Any]) -> list[int] | None:
    """Indices retirés si `kept` est `original` privé de certains éléments, sinon None."""

    if not isinstance(kept, list):
        return None
    removed: list[int] = []
    position = 0
    for index, item in enumerate(original):
        if position < len(kept) and kept[position] == item:
            position += 1
        else:
            removed.append(index)
    return removed if position == len(kept) else None


def apply_repair_withdrawals(
    carried: Sequence[Mapping[str, Any]], proposed: Any,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str | None]:
    """Recopie du core après les retraits du réparateur.

    `proposed` est le champ `reviewer_findings` rendu par le réparateur (absent :
    None). Il doit reprendre chaque entrée dans le même ordre, avec le même
    `artifact_id`, et chaque constat à la même place : identique, privé de certaines
    preuves, ou `null` pour le retirer en entier.

    Retourne (recopie, retraits, motif de refus de la proposition).
    """

    kept = [copy.deepcopy(dict(entry)) for entry in carried]
    if proposed is None:
        return kept, [], None
    if not isinstance(proposed, list) or len(proposed) != len(carried):
        return kept, [], "entries_changed"
    result: list[dict[str, Any]] = []
    withdrawn: list[dict[str, Any]] = []
    for entry, mine in zip(carried, proposed):
        if not isinstance(mine, Mapping) or mine.get("artifact_id") != entry.get(
                "artifact_id") or set(mine) - {"artifact_id", "findings", WITHDRAWN_FIELD}:
            return kept, [], "entry_rewritten"
        findings = entry.get("findings") if isinstance(entry.get("findings"), list) else []
        theirs = mine.get("findings")
        if not isinstance(theirs, list) or len(theirs) != len(findings):
            return kept, [], "findings_changed"
        remaining: list[Any] = []
        removed_here: list[dict[str, Any]] = []
        for index, (finding, own) in enumerate(zip(findings, theirs)):
            if own is None:
                removed_here.append({"finding": index})
                continue
            if not isinstance(own, Mapping) or not isinstance(finding, Mapping):
                return kept, [], "finding_rewritten"
            if {key: value for key, value in own.items() if key != "evidence"} != {
                    key: value for key, value in finding.items() if key != "evidence"}:
                return kept, [], "finding_rewritten"
            original = finding.get("evidence") if isinstance(
                finding.get("evidence"), list) else []
            gone = _subsequence(own.get("evidence"), original)
            if gone is None:
                return kept, [], "evidence_rewritten"
            removed_here.extend({"finding": index, "evidence": item} for item in gone)
            remaining.append(dict(finding, evidence=list(own.get("evidence"))))
        repaired = {"artifact_id": entry.get("artifact_id"), "findings": remaining}
        if removed_here:
            repaired[WITHDRAWN_FIELD] = removed_here
            withdrawn.extend(dict(item, artifact_id=entry.get("artifact_id"))
                             for item in removed_here)
        result.append(repaired)
    return result, withdrawn, None
