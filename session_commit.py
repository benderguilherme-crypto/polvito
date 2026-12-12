"""Commit vérifié d'une livraison, depuis `potato session`.

Après un run APPROVED dont la livraison est APPLIED, Potato peut commiter cette
livraison, et elle seule, après un « oui » explicite. Seules des preuves
structurées servent : le bilan du run, l'événement de livraison et l'artefact
vérifié qu'il désigne (`session_delivery._expected`). Le contenu commité est
l'empreinte Git vérifiée de chaque fichier livré, jamais « ce qu'il y a sur le
disque » : un fichier retouché depuis la livraison bloque la proposition.

Configurations prises en charge : dépôt SHA-1, sur une branche, sans
sparse-checkout ni drapeau d'index (skip-worktree, assume-unchanged) sur un
chemin livré, sans hook de commit actif (`session_commit_guard`). Le reste est
refusé avant toute exécution.

Ce module prépare un plan (`CommitPlan`) et le décrit ; `session_commit_git`
l'exécute. La confirmation porte sur tout le plan (branche, HEAD, état de
l'index, livraison, message) : il est recalculé après le « oui » et doit être
identique, sinon la confirmation est périmée.
"""

from __future__ import annotations

import hashlib
import os
import stat
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

import session_delivery as delivery

ACTIVE_STATES = {"pending", "running", "blocked"}
COMMIT_TYPES = {"feature": "feat", "bug-fix": "fix", "refactoring": "refactor"}
SUBJECT_LIMIT = 60
NOTHING = "Rien n'a été commité."
# Opérations Git pendant lesquelles un commit à côté serait incohérent.
IN_PROGRESS = (("MERGE_HEAD", "merge"), ("CHERRY_PICK_HEAD", "cherry-pick"),
               ("REVERT_HEAD", "revert"), ("rebase-merge", "rebase"),
               ("rebase-apply", "rebase"), ("BISECT_LOG", "bisect"))
HOOKS = ("pre-commit", "prepare-commit-msg", "commit-msg", "post-commit")


class CommitRefused(Exception):
    """Refus avant toute création de commit ; ``lines`` l'explique.

    ``quiet`` : rien à commiter (pas de livraison, run non approuvé) ; la
    proposition automatique se tait alors, `/commit` l'explique.
    """

    def __init__(self, lines: Iterable[str], *, quiet: bool = False):
        self.lines = [*lines, NOTHING]
        self.quiet = quiet
        super().__init__(self.lines[0])


@dataclass(frozen=True)
class CommitPlan:
    run_id: str
    workspace: str
    branch: str
    head: str
    base: str
    index_digest: str
    artifact_id: str
    artifact_sha256: str
    expected: dict[str, Any]  # chemin -> [mode, empreinte] ou None (suppression)
    message: str
    hooks: str = ""  # empreinte des hooks de commit (session_commit_guard)

    def signature(self) -> dict[str, Any]:
        return asdict(self)


# --- Git ------------------------------------------------------------------------

def git_env(**extra: str) -> dict[str, str]:
    """Environnement sans redirection héritée ; aucune écriture opportuniste de l'index."""

    environment = {key: value for key, value in os.environ.items()
                   if key not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")}
    environment.update(GIT_OPTIONAL_LOCKS="0", **extra)
    return environment


def git(workspace: Path, *args: str, env: Mapping[str, str] | None = None,
        data: bytes | None = None, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(["git", "-C", str(workspace), *args], capture_output=True,
                            input=data, env=dict(env or git_env()), check=False)
    if check and result.returncode != 0:
        raise CommitRefused([f"git {args[0]} a échoué : "
                             f"{result.stderr.decode(errors='replace').strip()[:300]}"])
    return result


def out(workspace: Path, *args: str, **options: Any) -> str:
    return git(workspace, *args, **options).stdout.decode("utf-8", "surrogateescape").strip()


def git_path(workspace: Path, name: str) -> Path:
    return Path(out(workspace, "rev-parse", "--path-format=absolute", "--git-path", name))


def index_digest(workspace: Path, env: Mapping[str, str] | None = None) -> str:
    """Contenu de l'index (drapeaux, modes, empreintes, étapes, chemins), pas ses dates."""

    return hashlib.sha256(git(workspace, "ls-files", "-s", "-v", "-z", env=env).stdout
                          ).hexdigest()


def index_meta(workspace: Path, paths: list[str]) -> dict[str, str]:
    """Chemin -> « drapeau mode empreinte étape » dans l'index réel."""

    entries = {}
    for item in git(workspace, "ls-files", "-s", "-v", "-z", "--", *paths).stdout.split(b"\0"):
        if item:
            meta, path = item.split(b"\t", 1)
            entries[path.decode("utf-8", "surrogateescape")] = meta.decode()
    return entries


def index_entries(workspace: Path, paths: list[str],
                  env: Mapping[str, str] | None = None) -> dict[str, tuple[str, str, str]]:
    entries = {}
    for item in git(workspace, "ls-files", "-s", "-z", "--", *paths, env=env).stdout.split(b"\0"):
        if item:
            meta, path = item.split(b"\t", 1)
            mode, oid, stage = meta.decode().split()
            entries[path.decode("utf-8", "surrogateescape")] = (mode, oid, stage)
    return entries


def file_mode(workspace: Path, path: Path) -> str:
    if out(workspace, "config", "--bool", "--default", "true", "core.fileMode") == "false":
        return "*"  # Git ignore le bit exécutable : on ne le compare pas
    return "100755" if path.stat().st_mode & stat.S_IXUSR else "100644"


# --- Contrôles ------------------------------------------------------------------

def _pick_run(store: Any, workspace: Path, run_ids: Iterable[str], run_id: str | None):
    """Dernière livraison écrite (ou partielle) de la session sur ce workspace."""

    candidates = [run_id] if run_id else list(run_ids)
    for run in delivery._session_writers(store, candidates, workspace):
        state, applied = delivery._delivery_state(store, run.id)
        if state != "none":
            return run, state, applied
    raise CommitRefused(["Aucune livraison appliquée à commiter dans cette session."],
                        quiet=True)


def _repository(workspace: Path) -> tuple[str, str]:
    """Branche et HEAD, ou refus si une opération Git rend le commit incohérent."""

    if Path(out(workspace, "rev-parse", "--show-toplevel")).resolve() != workspace:
        raise CommitRefused([f"{workspace} n'est pas la racine du dépôt Git."])
    branch = git(workspace, "symbolic-ref", "-q", "HEAD", check=False)
    if branch.returncode != 0:
        raise CommitRefused(["HEAD est détaché : Polvito ne commite que sur une branche. "
                             "Repasse sur une branche (git switch <branche>)."])
    for marker, operation in IN_PROGRESS:
        if git_path(workspace, marker).exists():
            raise CommitRefused([f"Une opération Git est en cours ({operation}) : "
                                 "termine-la ou annule-la avant de commiter."])
    if out(workspace, "rev-parse", "--show-object-format") != "sha1":
        raise CommitRefused(["Ce dépôt utilise des empreintes SHA-256 : le commit de livraison "
                             "n'y est pas encore pris en charge. Commite les fichiers livrés "
                             "toi-même."])
    if out(workspace, "config", "--bool", "--default", "false", "core.sparseCheckout") == "true":
        raise CommitRefused(["Ce dépôt utilise un sparse-checkout : le commit de livraison n'y "
                             "est pas encore pris en charge. Commite les fichiers livrés "
                             "toi-même."])
    if git_path(workspace, "index.lock").exists():
        raise CommitRefused(["L'index Git est verrouillé (index.lock) : une autre commande "
                             "Git est en cours, ou s'est interrompue."])
    if git(workspace, "ls-files", "-u", "-z").stdout:
        raise CommitRefused(["L'index contient des conflits non résolus : résous-les avant "
                             "de commiter."])
    for kind in ("name", "email"):
        if not (os.environ.get(f"GIT_AUTHOR_{kind.upper()}")
                or out(workspace, "config", "--default", "", f"user.{kind}")):
            raise CommitRefused([f"Identité Git manquante (user.{kind}) : configure-la "
                                 f"(git config user.{kind} …) puis redemande /commit."])
    return out(workspace, "symbolic-ref", "HEAD").removeprefix("refs/heads/"), \
        out(workspace, "rev-parse", "HEAD")


def _worktree_gaps(workspace: Path, expected: Mapping[str, Any]) -> list[str]:
    """Fichiers du disque qui ne sont plus exactement ceux livrés."""

    from verified_delivery import _git_oid

    gaps = []
    for path, wanted in sorted(expected.items()):
        target = workspace / path
        if wanted is None:
            if os.path.lexists(target):
                gaps.append(f"{path} (supprimé par la livraison, présent à nouveau)")
            continue
        if target.is_symlink() or not target.is_file():
            gaps.append(f"{path} (absent ou n'est plus un fichier)")
        elif _git_oid(workspace, path, target) != wanted[1]:
            gaps.append(f"{path} (contenu modifié depuis la livraison)")
        elif file_mode(workspace, target) not in ("*", wanted[0]):
            gaps.append(f"{path} (mode modifié depuis la livraison)")
    return gaps


def _index_gaps(workspace: Path, head: str, expected: Mapping[str, Any]) -> list[str]:
    """Chemins livrés que l'index porte avec un autre contenu que HEAD ou la livraison."""

    paths = sorted(expected)
    staged = index_entries(workspace, paths)
    tree = delivery._tree(workspace, head, paths)
    gaps = []
    for path in paths:
        entry = staged.get(path)
        current = (entry[0], entry[1]) if entry else None
        before = (tree[path][0], tree[path][2]) if path in tree else None
        wanted = tuple(expected[path]) if expected[path] else None
        if current not in (before, wanted):
            gaps.append(path)
    return gaps


def prepare(database: Path, workspace: Path, run_ids: Iterable[str], *,
            run_id: str | None = None, message: str | None = None,
            labels: Mapping[str, tuple[str, str]] | None = None) -> CommitPlan:
    """Plan de commit de la dernière livraison, ou CommitRefused (aucun effet).

    ``labels`` : run -> (demande de l'opérateur, méthodologie), pour le message
    proposé par défaut.
    """

    from program import ProgramCoordinator
    from store import SQLiteStore

    database, workspace = Path(database), Path(workspace).resolve()
    with SQLiteStore(database) as store:
        run, state, applied = _pick_run(store, workspace, run_ids, run_id)
        short = run.id[:8]
        if run.state.value in ACTIVE_STATES:
            raise CommitRefused([f"Le run {short} n'est pas terminé ({run.state.value})."])
        if state == "partial":
            raise CommitRefused([f"La livraison du run {short} a peut-être été écrite en partie "
                                 f"({applied.get('reason')}) : Polvito ne sait pas ce qu'il "
                                 "faudrait commiter. Inspecte le dépôt (git status)."])
        outcome = ProgramCoordinator(store, runtime_root=database.parent).outcome(run.id)
        if outcome.get("result") != "approved":
            raise CommitRefused([f"Le run {short} n'est pas APPROVED : sa livraison n'est "
                                 "pas commitable."], quiet=True)
        try:
            expected, artifact_id, artifact_sha = delivery._expected(store, run, applied)
        except delivery.DeliveryUnverifiable as error:
            raise CommitRefused([f"Livraison du run {short} invérifiable : {error}."]) from None
    base = str(run.spec.get("base_commit") or "")
    from session_commit_guard import inspect as inspect_hooks

    # Avant toute commande Git qui lit l'index (fsmonitor) ou l'écrit (hooks) :
    # aucun hook actif, aucun hook touché par la livraison.
    hooks_print = inspect_hooks(workspace, base, expected)
    branch, head = _repository(workspace)
    try:
        commit, _ = delivery._integrated(database, workspace, head, run, expected,
                                         artifact_id, artifact_sha, applied.get("applied_at"))
    except delivery.HistoryRewritten:
        raise CommitRefused([f"La base du run {short} ({base[:12]}) n'est plus dans "
                             f"l'histoire de HEAD ({head[:12]}) : l'histoire a été réécrite."]
                            ) from None
    except delivery.DeliveryUnverifiable as error:
        raise CommitRefused([f"Livraison du run {short} invérifiable : {error}."]) from None
    if commit is not None:
        raise CommitRefused([f"La livraison du run {short} est déjà intégrée dans le commit "
                             f"{commit[:12]} : rien à commiter."])
    touched = out(workspace, "diff", "--name-only", base, head, "--", *sorted(expected))
    if touched:
        raise CommitRefused([f"Depuis la base du run ({base[:12]}), des commits ont modifié des "
                             f"chemins livrés : {', '.join(touched.splitlines())}. Commiter la "
                             "livraison par-dessus écraserait ces changements."])
    gaps = _worktree_gaps(workspace, expected)
    if gaps:
        raise CommitRefused(["Des fichiers ne correspondent plus à la livraison vérifiée : "
                             + "; ".join(gaps) + ". Polvito ne commite pas un contenu "
                             "qu'il n'a pas vérifié."])
    flagged = [f"{path} ({'skip-worktree' if meta[0] in 'Ss' else 'assume-unchanged'})"
               for path, meta in index_meta(workspace, sorted(expected)).items()
               if meta[0] in "Ss" or meta[0].islower()]
    if flagged:
        raise CommitRefused(["Des chemins livrés portent un drapeau d'index que Polvito ne sait "
                             f"pas préserver : {', '.join(flagged)}. Retire le drapeau (git "
                             "update-index --no-skip-worktree / --no-assume-unchanged) ou "
                             "commite toi-même."])
    staged = _index_gaps(workspace, head, expected)
    if staged:
        raise CommitRefused(["Des chemins livrés sont indexés avec un autre contenu : "
                             f"{', '.join(staged)}. Retire-les de l'index (git restore "
                             "--staged <chemin>) ou commite-les toi-même."])
    subject, methodology = (labels or {}).get(run.id, ("", ""))
    text = (message or "").strip() or default_message(run.id, artifact_sha, subject, methodology)
    if "\0" in text or any(ord(char) < 32 and char not in "\n\t" for char in text):
        raise CommitRefused(["Le message de commit contient des caractères de contrôle."])
    return CommitPlan(run.id, str(workspace), branch, head, base, index_digest(workspace),
                      artifact_id, artifact_sha,
                      {path: (list(value) if value else None)
                       for path, value in sorted(expected.items())}, text, hooks_print)


def default_message(run_id: str, artifact_sha: str, subject: str, methodology: str) -> str:
    line = " ".join((subject or "").split())
    if len(line) > SUBJECT_LIMIT:
        line = line[:SUBJECT_LIMIT - 1].rstrip() + "…"
    kind = COMMIT_TYPES.get(methodology, "feat")
    return (f"{kind}: {line or f'livraison du run {run_id[:8]}'}\n\n"
            f"Run Potato : {run_id}\nArtefact vérifié : {artifact_sha}")


def describe(plan: CommitPlan) -> list[str]:
    """Proposition affichée avant le « oui » : fichiers, message, branche, base."""

    workspace = Path(plan.workspace)
    tree = delivery._tree(workspace, plan.head, sorted(plan.expected))
    lines = [f"Livraison du run {plan.run_id[:8]} prête à être commitée sur la branche "
             f"{plan.branch} (HEAD {plan.head[:12]}) :"]
    for path, wanted in plan.expected.items():
        label = "supprimé" if wanted is None else ("modifié" if path in tree else "créé")
        lines.append(f"  {label:9} {path}")
    lines.append("Message :")
    lines += [f"  {line}" for line in plan.message.splitlines()]
    if plan.head != plan.base:
        lines.append(f"HEAD a avancé depuis la base du run ({plan.base[:12]}) : les tests de la "
                     f"livraison ont été exécutés sur cette base, pas sur {plan.head[:12]}.")
    lines.append("Seuls ces fichiers entrent dans le commit ; tes autres modifications, "
                 "indexées ou non, restent en place.")
    lines.append("Je commite cette livraison ? (oui/non)")
    return lines


def stale_fields(confirmed: Mapping[str, Any], plan: CommitPlan) -> list[str]:
    labels = {"branch": "branche", "head": "HEAD", "index_digest": "index",
              "artifact_sha256": "livraison", "expected": "fichiers livrés",
              "message": "message", "run_id": "run", "workspace": "dépôt", "base": "base",
              "hooks": "hooks de commit"}
    current = plan.signature()
    return [label for key, label in labels.items() if confirmed.get(key) != current.get(key)]
