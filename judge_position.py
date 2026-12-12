"""Biais de position du juge Arena, relu dans les observations enregistrées (S5).

Lecture seule : chaque base ``governor.db`` est ouverte en lecture seule et rien
n'est écrit. Un jugement compte une fois (run + rapport du juge), seulement s'il
est décisif et compare exactement deux candidats : un neutre (égalité, preuve
insuffisante, survivant unique, modèle servi différent…) ne dit rien de la
position. L'ordre présenté est tiré au hasard avant l'étiquetage A/B, donc sans
biais le gagnant est A une fois sur deux.

Règle figée (contrat de clôture V2, S5) : test binomial exact bilatéral contre
1/2, significatif si p < 0,05. Ce module mesure et affiche ; il ne change jamais
le comportement du juge.
"""

from __future__ import annotations

import json
import sqlite3
from math import comb
from pathlib import Path
from typing import Any, Iterable

from arena_outcomes import ARENA_SIGNAL

SIGNIFICANCE = 0.05
LABELS = ("candidate_A", "candidate_B")


def binomial_two_sided(successes: int, trials: int) -> float:
    """p exact bilatéral d'un test binomial contre 1/2 (somme des issues aussi rares)."""

    if trials <= 0:
        return 1.0
    weights = [comb(trials, k) for k in range(trials + 1)]
    observed = weights[successes]
    rare = sum(weight for weight in weights if weight <= observed)
    return min(1.0, rare / 2 ** trials)


def _rows(database: Path) -> list[tuple[str, str, str | None]]:
    try:
        connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    except sqlite3.Error:
        return []
    try:
        return connection.execute(
            "SELECT run_id, context_json, neutral_reason FROM outcome_observations "
            "WHERE signal = ?", (ARENA_SIGNAL,)).fetchall()
    except sqlite3.Error:
        return []
    finally:
        connection.close()


def judge_positions(databases: Iterable[str | Path]) -> dict[str, Any]:
    """Comptes A/B des jugements décisifs à deux candidats, et leur test binomial."""

    judgments: dict[tuple[str, str], str] = {}
    sources = []
    for database in databases:
        path = Path(database)
        rows = _rows(path)
        if rows:
            sources.append(str(path))
        for run_id, context_json, neutral_reason in rows:
            try:
                context = json.loads(context_json)
            except ValueError:
                continue
            judge = context.get("judge_report_artifact_id")
            winner = context.get("winner_label")
            if (neutral_reason is not None or not judge or context.get("compared_count") != 2
                    or winner not in LABELS):
                continue
            judgments.setdefault((run_id, str(judge)), winner)
    first = sum(1 for winner in judgments.values() if winner == LABELS[0])
    total = len(judgments)
    p_value = binomial_two_sided(first, total)
    return {
        "schema": "potato.judge_position.v1",
        "judgments": total,
        "candidate_A": first,
        "candidate_B": total - first,
        "share_A": (first / total) if total else None,
        "p_value": p_value,
        "significance": SIGNIFICANCE,
        "significant": total > 0 and p_value < SIGNIFICANCE,
        "sources": sources,
    }


def render(report: dict[str, Any]) -> list[str]:
    total = report["judgments"]
    if not total:
        return ["Position du juge : aucun jugement décisif à deux candidats enregistré."]
    verdict = ("biais de position SIGNIFICATIF : une contre-mesure est requise (S5)"
               if report["significant"] else
               "aucun biais de position démontré : le juge reste inchangé")
    return [
        f"Position du juge : {total} jugements décisifs à deux candidats, "
        f"A {report['candidate_A']} / B {report['candidate_B']} "
        f"(part de A {report['share_A']:.0%}).",
        f"Test binomial exact bilatéral contre 1/2 : p = {report['p_value']:.3f} "
        f"(seuil {report['significance']}) — {verdict}.",
        f"Bases relues (lecture seule) : {len(report['sources'])}.",
    ]
