"""Reprise d'un commit de livraison interrompu (journal `potato_delivery_commits`).

Un commit journalisé mais pas finalisé est constaté, jamais recréé ni annulé :
- absent de l'histoire de HEAD : il n'a jamais été ajouté à la branche (ou en a
  été retiré) ; aucune intégration n'est enregistrée ;
- présent : l'intégration est enregistrée, puis l'index est aligné sur ce
  commit pour les seuls chemins livrés restés dans l'état journalisé juste
  avant l'incident. Un chemin réindexé depuis est laissé tel quel et signalé :
  aucune commande proposée ne peut faire perdre ce qui y a été indexé.
"""

from __future__ import annotations

import json
import os
from contextlib import closing
from pathlib import Path
from typing import Any, Mapping

import session_commit as plans
import session_delivery as delivery
from session_commit import git, git_path, out
from session_commit_git import (UNFINISHED, CommitResult, _committed_meta, _journal,
                                _write_index, _write_journal)


def recover(database: Path, workspace: Path) -> list[CommitResult]:
    database, workspace = Path(database), Path(workspace).resolve()
    if not database.is_file():
        return []
    with closing(_journal(database)) as connection:
        rows = connection.execute(
            "SELECT commit_sha, plan_json, state, index_before_json FROM "
            f"potato_delivery_commits WHERE workspace = ? AND state IN "
            f"({', '.join('?' * len(UNFINISHED))}) ORDER BY updated_at",
            (str(workspace), *UNFINISHED)).fetchall()
    results = []
    for commit, plan_json, state, before_json in rows:
        plan = plans.CommitPlan(**json.loads(plan_json))
        head = out(workspace, "rev-parse", "HEAD", check=False)
        if not head or git(workspace, "merge-base", "--is-ancestor", commit, head,
                           check=False).returncode != 0:
            _write_journal(database, commit, plan, "abandoned")
            if state != "created":
                results.append(CommitResult("incomplete", [
                    f"Le commit de livraison {commit[:12]} n'est plus dans l'histoire de HEAD "
                    "(branche déplacée ou réécrite) : Polvito ne le recrée pas."], commit,
                    plan.run_id))
            continue
        delivery.record_integration(database, plan.run_id, workspace, plan.artifact_id,
                                    plan.artifact_sha256, commit)
        before = json.loads(before_json) if before_json else None
        aligned, preserved, busy = _align(workspace, plan, before)
        if not busy:
            _write_journal(database, commit, plan, "recorded")
        lines = [f"Commit de livraison {commit[:12]} retrouvé sur {plan.branch} après une "
                 "interruption ; intégration enregistrée, aucun nouveau commit créé."]
        if aligned:
            lines.append(f"Index aligné sur ce commit pour : {', '.join(aligned)}.")
        if preserved:
            lines.append(
                f"Laissé(s) tel(s) quel(s) dans l'index : {', '.join(preserved)} (réindexé(s) "
                "depuis l'incident, ou état d'avant inconnu). Intervention nécessaire : l'index "
                "de ce(s) chemin(s) ne correspond pas au commit ; compare sans rien modifier "
                f"(git diff --cached -- {' '.join(preserved)}) avant de décider.")
        if busy:
            lines.append("L'index est verrouillé par une autre commande : alignement reporté "
                         "à la prochaine ouverture de session ou au prochain /commit.")
        results.append(CommitResult("incomplete" if preserved or busy else "committed", lines,
                                    commit, plan.run_id))
    return results


def _decide(workspace: Path, plan: plans.CommitPlan,
            before: Mapping[str, str] | None) -> tuple[dict[str, Any], list[str]]:
    """Chemins à aligner (encore dans l'état journalisé) et chemins à préserver."""

    paths = sorted(plan.expected)
    committed = _committed_meta(plan)
    current = plans.index_meta(workspace, paths)
    todo, preserved = {}, []
    for path in paths:
        if current.get(path) == committed[path]:
            continue
        if before is not None and current.get(path) == before.get(path):
            todo[path] = plan.expected[path]
        else:
            preserved.append(path)
    return todo, preserved


def _align(workspace: Path, plan: plans.CommitPlan,
           before: Mapping[str, str] | None) -> tuple[list[str], list[str], bool]:
    todo, preserved = _decide(workspace, plan, before)
    if not todo:
        return [], preserved, False
    index = git_path(workspace, "index")
    lock = index.with_name(index.name + ".lock")
    try:
        descriptor = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        return [], preserved, True
    renamed = False
    try:
        todo, preserved = _decide(workspace, plan, before)  # relu sous le verrou
        if todo:
            _write_index(workspace, index, descriptor, todo)
        os.close(descriptor)
        descriptor = None
        if todo:
            os.replace(lock, index)
            renamed = True
        return sorted(todo), preserved, False
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if not renamed:
            lock.unlink(missing_ok=True)
