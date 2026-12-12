"""Exécution d'un commit de livraison confirmé (voir `session_commit`).

Déroulé après le « oui », chaque étape pouvant refuser sans rien laisser :
1. le plan est recalculé ; tout écart avec celui confirmé le rend périmé ;
2. un index temporaire part de HEAD et ne reçoit que les entrées livrées, avec
   leurs empreintes vérifiées ; l'arbre obtenu doit différer de HEAD
   exactement de la livraison ;
3. aucun hook ne s'exécute : un dépôt à hooks actifs est refusé dès le plan
   (`session_commit_guard`), jamais commité en les contournant ;
4. sous le verrou de l'index réel (`index.lock`, protocole de Git), tout est
   revérifié, l'état des chemins livrés dans l'index est journalisé, le commit
   est créé (`commit-tree`), puis la branche avance seulement si elle n'a pas
   bougé (`update-ref` avec ancienne valeur) ;
5. l'index réel est réécrit sous ce même verrou pour les seuls chemins livrés ;
6. relecture du commit, enregistrement de l'intégration.

Après la création du commit, plus rien n'est présenté comme « rien commité ».
Le journal (`potato_delivery_commits`) retrouve ce commit après une
interruption : sans en créer un second, et en n'alignant l'index que pour les
chemins restés dans l'état journalisé (un chemin réindexé depuis est préservé).
"""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

import session_commit as plans
import session_commit_guard as guard
import session_commit_hooks as hooks
import session_delivery as delivery
from session_commit import CommitRefused, git, git_env, git_path, out

SCHEMA = """
CREATE TABLE IF NOT EXISTS potato_delivery_commits (
    commit_sha TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    workspace TEXT NOT NULL,
    branch TEXT NOT NULL,
    parent TEXT NOT NULL,
    plan_json TEXT NOT NULL,
    state TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    index_before_json TEXT
);
"""
ZERO = "0" * 40
UNFINISHED = ("created", "branch_updated", "index_aligned")


@dataclass
class CommitResult:
    status: str  # refused | committed | incomplete
    lines: list[str]
    commit: str | None = None
    run_id: str | None = None


# --- Journal ----------------------------------------------------------------------

def _journal(database: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(str(database), timeout=30, isolation_level=None)
    connection.execute("PRAGMA busy_timeout = 30000")
    connection.executescript(SCHEMA)
    return connection


def _write_journal(database: Path, commit: str, plan: plans.CommitPlan, state: str) -> None:
    with closing(_journal(database)) as connection:
        connection.execute(
            "INSERT INTO potato_delivery_commits VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL) "
            "ON CONFLICT(commit_sha) DO UPDATE SET state = excluded.state, "
            "updated_at = excluded.updated_at",
            (commit, plan.run_id, plan.workspace, plan.branch, plan.head,
             json.dumps(plan.signature(), sort_keys=True), state,
             datetime.now(timezone.utc).isoformat()))


def _write_index_before(database: Path, commit: str, entries: Mapping[str, str]) -> None:
    """État des chemins livrés dans l'index réel juste avant l'alignement."""

    with closing(_journal(database)) as connection:
        connection.execute("UPDATE potato_delivery_commits SET index_before_json = ? "
                           "WHERE commit_sha = ?", (json.dumps(dict(entries)), commit))


# --- Contrôles ----------------------------------------------------------------------

def _tree_changes(workspace: Path, old: str, new: str) -> dict[str, Any]:
    """Chemin -> [mode, empreinte] écrits, ou None supprimés, entre deux arbres."""

    raw = git(workspace, "diff-tree", "-r", "-z", "--no-renames", old, new).stdout.split(b"\0")
    changes: dict[str, Any] = {}
    for meta, path in zip(raw[0::2], raw[1::2]):
        if not meta.startswith(b":"):
            continue
        _, mode, _, oid, status = meta.decode().split()
        changes[path.decode("utf-8", "surrogateescape")] = None if status == "D" else [mode, oid]
    return changes


def _committed_meta(plan: plans.CommitPlan) -> dict[str, str | None]:
    """Entrée d'index attendue après alignement (None : chemin supprimé)."""

    return {path: (f"H {wanted[0]} {wanted[1]} 0" if wanted else None)
            for path, wanted in plan.expected.items()}


# --- Exécution ----------------------------------------------------------------------

def execute(database: Path, confirmed: Mapping[str, Any]) -> CommitResult:
    """Commit confirmé ; aucun effet si un refus intervient avant sa création."""

    database, workspace = Path(database), Path(confirmed["workspace"])
    try:
        plan = plans.prepare(database, workspace, [confirmed["run_id"]],
                             run_id=confirmed["run_id"], message=confirmed["message"])
        stale = plans.stale_fields(confirmed, plan)
        if stale:
            raise CommitRefused([f"La confirmation est périmée : {', '.join(stale)} "
                                 "changé(s) depuis la proposition. Redemande /commit."])
        return _commit(database, workspace, plan)
    except CommitRefused as refused:
        return CommitResult("refused", refused.lines, run_id=confirmed.get("run_id"))


def _commit(database: Path, workspace: Path, plan: plans.CommitPlan) -> CommitResult:
    token = uuid.uuid4().hex[:12]
    temporary_index = git_path(workspace, f"potato-commit-{token}.index")
    message_file = git_path(workspace, f"potato-commit-{token}.msg")
    try:
        tree = _staged_tree(workspace, plan, git_env(GIT_INDEX_FILE=str(temporary_index)))
        before = hooks.snapshot(workspace)
        message_file.write_text(plan.message + "\n", encoding="utf-8")
        message = _clean_message(workspace, plan, message_file)
        result = _locked_commit(database, workspace, plan, tree, message_file, before)
        return _conclude(database, workspace, plan, result, before, message)
    finally:
        for path in (temporary_index, message_file,
                     temporary_index.with_name(temporary_index.name + ".lock")):
            path.unlink(missing_ok=True)


def _staged_tree(workspace: Path, plan: plans.CommitPlan, environment) -> str:
    """Arbre de HEAD plus la seule livraison, contrôlé avant le commit."""

    git(workspace, "read-tree", plan.head, env=environment)
    entries = []
    for path, wanted in plan.expected.items():
        if wanted is None:
            entries.append(f"0 {ZERO}\t{path}")
            continue
        oid = out(workspace, "hash-object", "-w", f"--path={path}", "--", str(workspace / path))
        if oid != wanted[1]:
            raise CommitRefused([f"{path} a changé pendant la préparation du commit."])
        entries.append(f"{wanted[0]} {oid}\t{path}")
    git(workspace, "update-index", "-z", "--index-info", env=environment,
        data=b"".join(entry.encode("utf-8", "surrogateescape") + b"\0" for entry in entries))
    tree = out(workspace, "write-tree", env=environment)
    if _tree_changes(workspace, plan.head, tree) != plan.expected:
        raise CommitRefused(["L'arbre préparé ne correspond pas exactement à la livraison."])
    return tree


def _clean_message(workspace: Path, plan: plans.CommitPlan, message_file: Path) -> str:
    cleaned = out(workspace, "stripspace", "--strip-comments", data=message_file.read_bytes())
    if cleaned != out(workspace, "stripspace", data=plan.message.encode("utf-8")):
        raise CommitRefused(["Le message de commit préparé diffère de celui confirmé : Polvito "
                             "commite seulement le message que tu as validé."])
    message_file.write_text(cleaned + "\n", encoding="utf-8")
    return cleaned


def _locked_commit(database: Path, workspace: Path, plan: plans.CommitPlan, tree: str,
                   message_file: Path, before: Mapping[str, str]) -> CommitResult:
    index = git_path(workspace, "index")
    lock = index.with_name(index.name + ".lock")
    try:
        descriptor = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        raise CommitRefused(["L'index Git est verrouillé (index.lock) : une autre commande "
                             "Git est en cours."]) from None
    renamed = False
    try:
        _recheck(workspace, plan, before)
        entries = plans.index_meta(workspace, sorted(plan.expected))
        signing = out(workspace, "config", "--bool", "--default", "false", "commit.gpgSign")
        commit = out(workspace, "commit-tree", tree, "-p", plan.head, "-F", str(message_file),
                     *(["-S"] if signing == "true" else []))
        _write_journal(database, commit, plan, "created")
        _write_index_before(database, commit, entries)
        moved = git(workspace, "update-ref", "-m", "potato: commit de livraison",
                    f"refs/heads/{plan.branch}", commit, plan.head, check=False)
        if moved.returncode != 0:
            _write_journal(database, commit, plan, "abandoned")
            return CommitResult("refused", [
                f"La branche {plan.branch} a bougé au dernier moment : le commit préparé "
                f"{commit[:12]} ne lui a pas été ajouté. Branche, index et fichiers sont "
                "inchangés. Redemande /commit."], run_id=plan.run_id)
        _write_journal(database, commit, plan, "branch_updated")
        try:
            _write_index(workspace, index, descriptor, plan.expected)
            os.close(descriptor)
            descriptor = None
            os.replace(lock, index)  # protocole de Git : index.lock remplace l'index
            renamed = True
            _write_journal(database, commit, plan, "index_aligned")
        except Exception as error:  # noqa: BLE001 — le commit existe : jamais « rien commité »
            problem = ("le journal n'a pas pu être mis à jour" if renamed
                       else "l'index n'a pas pu être aligné")
            return _incomplete(plan, commit, f"{problem} ({error})", pending_index=not renamed)
        return CommitResult("committed", [], commit, plan.run_id)
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if not renamed:
            lock.unlink(missing_ok=True)


def _recheck(workspace: Path, plan: plans.CommitPlan, before: Mapping[str, str]) -> None:
    """Sous le verrou : rien n'a bougé depuis la confirmation."""

    head = out(workspace, "rev-parse", "HEAD")
    branch = out(workspace, "symbolic-ref", "-q", "HEAD", check=False)
    if head != plan.head or branch != f"refs/heads/{plan.branch}":
        raise CommitRefused(["HEAD ou la branche a changé depuis la confirmation."])
    guard.current(workspace, plan)  # aucun hook apparu depuis la confirmation
    changed = hooks.differences(before, hooks.snapshot(workspace))
    if changed or plans.index_digest(workspace) != plan.index_digest:
        raise CommitRefused(["L'index ou des fichiers du dépôt ont changé depuis la "
                             f"confirmation ({', '.join(changed) or 'index'}). Redemande "
                             "/commit."])


def _write_index(workspace: Path, index: Path, descriptor: int,
                 updates: Mapping[str, Any]) -> None:
    """Nouvel index réel écrit dans index.lock : seules les entrées données changent."""

    copy = index.with_name(f"{index.name}.potato-{uuid.uuid4().hex[:8]}")
    try:
        copy.write_bytes(index.read_bytes() if index.exists() else b"")
        environment = git_env(GIT_INDEX_FILE=str(copy))
        entries = [(f"0 {ZERO}" if wanted is None else f"{wanted[0]} {wanted[1]}") + f"\t{path}"
                   for path, wanted in updates.items()]
        git(workspace, "update-index", "-z", "--index-info", env=environment,
            data=b"".join(item.encode("utf-8", "surrogateescape") + b"\0" for item in entries))
        if plans.index_entries(workspace, sorted(updates), env=environment) != {
                path: (wanted[0], wanted[1], "0") for path, wanted in updates.items() if wanted}:
            raise RuntimeError("entrées livrées incohérentes dans l'index préparé")
        os.write(descriptor, copy.read_bytes())
        os.fsync(descriptor)
    finally:
        copy.unlink(missing_ok=True)


def _conclude(database: Path, workspace: Path, plan: plans.CommitPlan, result: CommitResult,
              before: Mapping[str, str], message: str) -> CommitResult:
    """Relecture, intégration, puis ce qui a été vérifié de tes autres modifications.

    Un commit présent dans la branche est relu et son intégration enregistrée,
    même si l'index reste à aligner (le journal garde alors l'étape pour la reprise).
    """

    if result.status == "refused" or result.commit is None:
        return result
    commit = result.commit
    if (out(workspace, "rev-parse", f"{commit}^") != plan.head
            or _tree_changes(workspace, plan.head, commit) != plan.expected):
        result = _incomplete(plan, commit, "le commit relu ne correspond pas exactement à la "
                             "livraison")
    else:
        try:
            delivery.record_integration(database, plan.run_id, workspace, plan.artifact_id,
                                        plan.artifact_sha256, commit)
            if result.status == "committed":
                _write_journal(database, commit, plan, "recorded")
        except Exception as error:  # noqa: BLE001
            result = _incomplete(plan, commit, "l'intégration n'a pas pu être enregistrée "
                                 f"({error})")
    others = hooks.differences(before, hooks.snapshot(workspace), ignore=plan.expected)
    preserved = (["Tes autres modifications sont restées en place (vérifié)."] if not others
                 else ["Attention : hors livraison, ces entrées ont changé depuis la "
                       f"confirmation : {', '.join(others)}. Polvito n'a rien restauré."])
    if result.status == "committed":
        subject = message.splitlines()[0] if message else ""
        lines = [f"Commit {commit[:12]} créé sur {plan.branch} : {subject}",
                 f"{len(plan.expected)} chemin(s) livré(s) commité(s)."]
        return CommitResult("committed", [*lines, *preserved], commit, plan.run_id)
    return CommitResult(result.status, [*result.lines, *preserved], commit, plan.run_id)


def _incomplete(plan: plans.CommitPlan, commit: str, problem: str, *,
                pending_index: bool = False) -> CommitResult:
    lines = [f"Commit {commit} créé sur {plan.branch}, mais {problem}.",
             "Le commit est bien dans la branche ; ne relance pas le commit."]
    if pending_index:
        lines.append("Polvito alignera l'index sur ce commit à la prochaine ouverture de "
                     "session ou au prochain /commit, seulement pour les chemins que tu "
                     "n'auras pas réindexés d'ici là.")
    return CommitResult("incomplete", lines, commit, plan.run_id)
