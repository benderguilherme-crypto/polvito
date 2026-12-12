"""/reflect et /automate-me : propositions tirées de l'historique du projet, sans modèle.

Seuls les messages écrits par l'utilisateur comptent comme expression d'une préférence.
Les sorties de modèles, rapports, fichiers et journaux ne deviennent jamais une
instruction : ils ne sont pas lus comme des souhaits.

Chaque proposition dit d'où elle vient (tours, dates, extraits), son statut —
comportement répété, événement unique, hypothèse à confirmer, préférence déjà
exprimée —, ce qui changerait et sa portée. Rien n'est enregistré ni lancé ici :
une proposition acceptée passe par la confirmation habituelle (/preferences, ou la
préparation /orchestrate et son « oui » avec budget).
"""

from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from session_intent import _fold

MAX_PROPOSALS = 3
REPEATED, UNIQUE, HYPOTHESIS, EXPRESSED = ("comportement répété", "événement unique",
                                           "hypothèse à confirmer",
                                           "préférence déjà exprimée")
# Signal dans un message de l'utilisateur -> préférence proposée (texte exact).
SIGNALS = (
    (r"--court\b|\bplus court\b|\ben bref\b|\bresume\w* en \d+ lignes\b|\bconcis",
     "Explications courtes par défaut : l'essentiel d'abord, en peu de lignes."),
    (r"\bsans jargon\b|\bplus simple(?:ment)?\b|\bexplique simplement\b",
     "Explications en langage simple, sans jargon technique."),
    (r"\ben anglais\b|\bin english\b", "Réponds en anglais."),
    (r"\ben francais\b|\bin french\b", "Réponds en français."),
    (r"\bavec (?:un )?exemple\b|\bdonne(?:-moi)? un exemple\b",
     "Inclure un exemple concret tiré du code dans chaque explication."),
    (r"\bavec (?:des |les )?tests\b|\bajoute (?:des |les )?tests\b",
     "Accompagner chaque modification de tests unitaires."),
)


@dataclass
class Proposal:
    text: str
    status: str
    sources: list[dict[str, Any]]
    change: str
    scope: str = "projet"
    extra: dict[str, Any] = field(default_factory=dict)


def user_turns(database: Path, workspace: str) -> list[dict[str, Any]]:
    """Messages de l'utilisateur dans toutes les sessions de ce workspace (lecture seule)."""

    if not database.is_file():
        return []
    try:
        with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                "SELECT t.id, t.session_id, t.text, t.created_at FROM potato_session_turns t "
                "JOIN potato_sessions s ON s.id = t.session_id WHERE s.workspace = ? AND "
                "t.role = 'user' ORDER BY t.id", (workspace,)).fetchall()
    except sqlite3.Error:
        return []
    return [dict(row) for row in rows]


def _source(turn: dict[str, Any]) -> dict[str, Any]:
    return {"turn": turn["id"], "session": str(turn["session_id"])[:8],
            "date": str(turn["created_at"])[:16].replace("T", " "),
            "excerpt": " ".join(str(turn["text"]).split())[:100]}


def reflect(turns: Sequence[dict[str, Any]], active: Sequence[str]) -> list[Proposal]:
    """Au plus trois propositions, les plus étayées d'abord."""

    known = {_fold(text) for text in active}
    proposals = []
    for pattern, text in SIGNALS:
        hits = [turn for turn in turns
                if not str(turn["text"]).lstrip().startswith(("/preferences", "/correct"))
                and re.search(pattern, _fold(str(turn["text"])))]
        if not hits:
            continue
        expressed = _fold(text) in known
        status = (EXPRESSED if expressed else REPEATED if len(hits) >= 2 else UNIQUE)
        proposals.append(Proposal(
            text, status, [_source(turn) for turn in hits[:5]],
            "aucun changement : déjà active" if expressed else
            "les prochains /why, /teach, /how et runs lancés depuis la session recevront "
            "cette préférence de présentation ; les runs passés ne changent pas"))
    order = {REPEATED: 0, UNIQUE: 1, EXPRESSED: 2}
    proposals.sort(key=lambda item: (order[item.status], -len(item.sources)))
    for proposal in proposals:
        if proposal.status == UNIQUE:
            proposal.status = f"{UNIQUE} — {HYPOTHESIS}"
    return proposals[:MAX_PROPOSALS]


# --- /automate-me -----------------------------------------------------------------

READ_METHODS = {"how", "why", "teach", "architecture", "review", "arena"}


def _terms(text: str) -> set[str]:
    return {word for word in re.findall(r"[a-z0-9_./-]{4,}", _fold(text))}


def automations(works: Sequence[Any], invocations: dict[str, int]) -> list[Proposal]:
    """Travaux répétés (même méthode, objectifs proches) -> parcours existant proposé."""

    groups: list[list[Any]] = []
    for work in works:
        if not work.run_id or not work.methodology:
            continue
        for group in groups:
            head = group[0]
            common = _terms(head.title) & _terms(work.title)
            union = _terms(head.title) | _terms(work.title)
            if head.methodology == work.methodology and union and \
                    len(common) / len(union) >= 0.4:
                group.append(work)
                break
        else:
            groups.append([work])
    proposals = []
    for group in sorted((group for group in groups if len(group) >= 2), key=len,
                        reverse=True)[:MAX_PROPOSALS]:
        method = group[0].methodology
        spent = [invocations[work.run_id] for work in group if work.run_id in invocations]
        budget = (f"{max(spent)} invocation(s) au plus observée(s) par run" if spent
                  else "inconnu : fixe --budget N")
        # Un ancien titre est une donnée : aucun de ses mots ne devient une option.
        objective = " ".join(word for word in group[-1].title.split()
                             if not word.startswith(("-", "/")))
        command = (f"/orchestrate add /{'how' if method == 'teach' else method} "
                   f"{objective}" if method in READ_METHODS else
                   f"/autonomous-run --budget N {objective}")
        proposals.append(Proposal(
            f"Regrouper les {len(group)} travaux « {method} » répétés dans un parcours "
            "préparé à l'avance.", REPEATED,
            [{"run": work.run_id[:8], "date": work.when[:16].replace("T", " "),
              "excerpt": work.title[:90]} for work in group],
            f"commande existante : {command} (puis /orchestrate start --budget N pour une "
            "lecture) ; rien n'est lancé sans ta confirmation",
            extra={"method": method, "command": command, "budget": budget,
                   "parameters": ["objectif exact à jour", "--budget N (plafond commun)"],
                   "decisions": ["confirmer le contrat préparé (« oui »)",
                                 "valider ou refuser le résultat"],
                   "limits": ["proposition fondée sur des titres proches : à confirmer",
                              "aucune tâche de fond, aucune planification automatique"]}))
    return proposals
