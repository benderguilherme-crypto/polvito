"""Publier une livraison commitée sur GitHub et ouvrir sa PR, depuis `potato session`.

Règles (avant toute écriture distante) :
- un seul dépôt GitHub de destination, sans ambiguïté (`origin`, ou l'unique remote
  GitHub ; URL de push identique) ;
- chaque commit publié (entre la branche cible distante et HEAD) est un commit de
  livraison de session relu (`potato_delivery_commits`, état `recorded`), dont le
  changement est exactement la livraison vérifiée, et dont l'intégration est
  prouvée (`potato_delivery_integrations`) ; aucun commit de fusion, rien d'autre ;
- jamais de force : la branche source distante doit être absente, égale à HEAD ou
  un ancêtre de HEAD.

Le plan affiché est la confirmation : il est recalculé après le « oui » et doit
être identique. Le journal (`potato_forge_actions`) garde chaque étape : après une
interruption, la PR déjà créée est retrouvée (`ForgeAdapter.find_existing`, via
`Phase4ProgramExecutor.reconcile_pr`), jamais rouverte.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
from contextlib import closing
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from github_forge import ForgeError, GitHubForge, repository_slug

SCHEMA = """
CREATE TABLE IF NOT EXISTS potato_forge_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace TEXT NOT NULL,
    repo TEXT NOT NULL,
    kind TEXT NOT NULL,
    source_branch TEXT NOT NULL,
    target TEXT NOT NULL,
    head_sha TEXT NOT NULL,
    pr_number INTEGER,
    pr_url TEXT,
    state TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""
NOTHING = "Rien n'a été envoyé à GitHub."
ForgeFactory = Callable[[str], Any]


class ForgeRefused(Exception):
    def __init__(self, lines: list[str], *, sent: bool = False):
        self.lines = [*lines] + ([] if sent else [NOTHING])
        super().__init__(self.lines[0])


# --- Git local --------------------------------------------------------------------------

def _git(workspace: Path, *args: str, check: bool = True) -> str:
    result = subprocess.run(["git", "-C", str(workspace), *args], capture_output=True,
                            text=True, check=False)
    if check and result.returncode != 0:
        raise ForgeRefused([f"git {args[0]} a échoué : {result.stderr.strip()[:200]}"])
    return result.stdout.strip()


def github_remote(workspace: Path) -> tuple[str, str]:
    """(remote, owner/repo) ; refus si aucun ou plusieurs dépôts GitHub possibles.

    Une seule URL de lecture et une seule de push, qui résolvent (réécritures
    `insteadOf`/`pushInsteadOf` comprises) vers la même destination.
    """

    names = _git(workspace, "remote").split()
    found = {}
    for name in names:
        raw = _git(workspace, "config", "--get-all", f"remote.{name}.url",
                   check=False).splitlines()
        slug = repository_slug(raw[0]) if len(raw) == 1 else None
        if not slug:
            continue
        reads = _git(workspace, "remote", "get-url", "--all", name, check=False).splitlines()
        pushes = _git(workspace, "remote", "get-url", "--push", "--all", name,
                      check=False).splitlines()
        pushurls = _git(workspace, "config", "--get-all", f"remote.{name}.pushurl",
                        check=False).splitlines()
        if (len(reads) != 1 or pushes != reads
                or any(repository_slug(url) != slug for url in pushurls)):
            raise ForgeRefused([f"Le remote {name} lit {slug} mais peut pousser ailleurs "
                                f"({', '.join(pushes) or '?'}) : destination ambiguë."])
        found[name] = slug
    if "origin" in found:
        return "origin", found["origin"]
    if len(found) == 1:
        return next(iter(found.items()))
    raise ForgeRefused(["Aucun remote GitHub." if not found else
                        "Plusieurs remotes GitHub et aucun « origin » : destination ambiguë "
                        f"({', '.join(sorted(found))})."])


def remote_sha(workspace: Path, remote: str, branch: str) -> str | None:
    listed = _git(workspace, "ls-remote", remote, f"refs/heads/{branch}")
    return listed.split()[0] if listed else None


def _is_ancestor(workspace: Path, older: str, newer: str) -> bool:
    return subprocess.run(["git", "-C", str(workspace), "merge-base", "--is-ancestor",
                           older, newer], capture_output=True).returncode == 0


# --- Journal ----------------------------------------------------------------------------

def _journal(database: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(str(database), timeout=30, isolation_level=None)
    connection.execute("PRAGMA busy_timeout = 30000")
    connection.row_factory = sqlite3.Row
    connection.executescript(SCHEMA)
    return connection


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def record(database: Path, *, workspace: str, repo: str, kind: str, source_branch: str,
           target: str, head_sha: str, state: str, pr_number: int | None = None,
           pr_url: str | None = None, detail: Mapping[str, Any] | None = None) -> int:
    with closing(_journal(database)) as connection:
        cursor = connection.execute(
            "INSERT INTO potato_forge_actions (workspace, repo, kind, source_branch, target, "
            "head_sha, pr_number, pr_url, state, detail_json, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (workspace, repo, kind, source_branch, target, head_sha, pr_number, pr_url,
             state, json.dumps(dict(detail or {}), ensure_ascii=False), _now(), _now()))
        return int(cursor.lastrowid)


def update(database: Path, action_id: int, *, state: str, **fields: Any) -> None:
    detail = fields.pop("detail", None)
    assignments, values = ["state = ?", "updated_at = ?"], [state, _now()]
    for key in ("pr_number", "pr_url", "head_sha"):
        if key in fields:
            assignments.append(f"{key} = ?")
            values.append(fields[key])
    if detail is not None:
        assignments.append("detail_json = ?")
        values.append(json.dumps(dict(detail), ensure_ascii=False))
    with closing(_journal(database)) as connection:
        connection.execute(f"UPDATE potato_forge_actions SET {', '.join(assignments)} "
                           "WHERE id = ?", (*values, action_id))


def latest(database: Path, workspace: Path, kind: str, *states: str) -> dict[str, Any] | None:
    query = "SELECT * FROM potato_forge_actions WHERE workspace = ? AND kind = ?"
    arguments: list[Any] = [str(workspace), kind]
    if states:
        query += f" AND state IN ({', '.join('?' * len(states))})"
        arguments += list(states)
    with closing(_journal(database)) as connection:
        row = connection.execute(query + " ORDER BY id DESC LIMIT 1", arguments).fetchone()
    if row is None:
        return None
    item = dict(row)
    item["detail"] = json.loads(item.pop("detail_json") or "{}")
    return item


# --- Couverture : chaque commit publié est une livraison vérifiée -------------------------

def covered_commits(database: Path, workspace: Path, base: str, head: str
                    ) -> tuple[list[dict[str, Any]], list[str]]:
    """Commits de ``base`` (exclu) à ``head`` : (couverts, refus nommés)."""

    from session_commit_git import SCHEMA as COMMITS_SCHEMA, _tree_changes
    from session_delivery import SCHEMA as INTEGRATIONS_SCHEMA

    listed = _git(workspace, "rev-list", "--reverse", "--parents", f"{base}..{head}")
    commits, problems = [], []
    with closing(_journal(database)) as connection:
        connection.executescript(COMMITS_SCHEMA + INTEGRATIONS_SCHEMA)
        for line in listed.splitlines():
            sha, *parents = line.split()
            subject = _git(workspace, "log", "-1", "--format=%s", sha)
            short = f"{sha[:12]} « {subject[:60]} »"
            if len(parents) != 1:
                problems.append(f"{short} est un commit de fusion")
                continue
            row = connection.execute(
                "SELECT run_id, parent, plan_json, state FROM potato_delivery_commits "
                "WHERE commit_sha = ? AND workspace = ?", (sha, str(workspace))).fetchone()
            if row is None or row["state"] != "recorded":
                problems.append(f"{short} n'est pas un commit de livraison de session vérifié")
                continue
            expected = json.loads(row["plan_json"]).get("expected")
            integrated = connection.execute(
                "SELECT 1 FROM potato_delivery_integrations WHERE run_id = ? AND workspace = ? "
                "AND integration_commit = ?", (row["run_id"], str(workspace), sha)).fetchone()
            if row["parent"] != parents[0] or _tree_changes(
                    workspace, parents[0], sha) != expected or integrated is None:
                problems.append(f"{short} ne contient plus exactement sa livraison vérifiée")
                continue
            commits.append({"sha": sha, "subject": subject, "run_id": row["run_id"]})
    return commits, problems


# --- Plan de publication ------------------------------------------------------------------

@dataclass(frozen=True)
class PublishPlan:
    workspace: str
    remote: str
    repo: str
    target: str
    target_sha: str
    source_branch: str
    head: str
    remote_branch_sha: str | None
    commits: tuple[tuple[str, str, str], ...]
    files: tuple[str, ...]
    existing_pr: int | None = None
    title: str = ""
    body: str = field(default="", compare=False)

    def signature(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("body")
        return json.loads(json.dumps(data))


def plan_publish(database: Path, workspace: Path, forge_factory: ForgeFactory,
                 target: str | None = None) -> PublishPlan:
    workspace = Path(workspace).resolve()
    remote, slug = github_remote(workspace)
    branch = _git(workspace, "symbolic-ref", "-q", "--short", "HEAD", check=False)
    if not branch:
        raise ForgeRefused(["HEAD est détaché : publie depuis une branche."])
    head = _git(workspace, "rev-parse", "HEAD")
    if target is not None and subprocess.run(
            ["git", "check-ref-format", "--branch", target], capture_output=True).returncode:
        raise ForgeRefused([f"« {target} » n'est pas un nom de branche valide."])
    forge = forge_factory(slug)
    try:
        inspected = forge.inspect({"target": target})
    except ForgeError as error:
        raise ForgeRefused([f"GitHub ne répond pas pour {slug} : {error}"]) from None
    target = str(inspected["target"])
    target_sha = remote_sha(workspace, remote, target)
    if not target_sha or target_sha != inspected.get("base_commit"):
        raise ForgeRefused([f"La branche cible {target} de {slug} est introuvable ou change "
                            "pendant la lecture : destination incertaine."])
    _git(workspace, "fetch", "-q", "--no-tags", remote, f"refs/heads/{target}")
    if not _is_ancestor(workspace, target_sha, head):
        raise ForgeRefused([f"HEAD ne descend pas de {remote}/{target} ({target_sha[:12]}) : "
                            "mets ta branche à jour avant de publier."])
    if head == target_sha:
        raise ForgeRefused([f"Rien à publier : HEAD est déjà {remote}/{target}."])
    commits, problems = covered_commits(database, workspace, target_sha, head)
    if problems:
        raise ForgeRefused(["Changements non couverts par une livraison vérifiée :",
                            *[f"  {item}" for item in problems],
                            "Seuls les commits faits par /commit (livraison relue) sont "
                            "publiés ; publie le reste toi-même."])
    source = branch if branch != target else f"potato/{head[:12]}"
    existing = remote_sha(workspace, remote, source)
    if existing and existing != head:
        _git(workspace, "fetch", "-q", "--no-tags", remote, f"refs/heads/{source}", check=False)
        if not _is_ancestor(workspace, existing, head):
            raise ForgeRefused([f"La branche {source} de {slug} contient des commits absents "
                                f"d'ici ({existing[:12]}) : Polvito ne force jamais un push."])
    try:
        pull = forge.find_existing({"head_ref": source, "target": target})
    except ForgeError as error:
        raise ForgeRefused([f"Lecture des PR de {slug} impossible : {error}"]) from None
    if pull and pull.get("merged"):
        raise ForgeRefused([f"La PR #{pull['number']} de {source} est déjà fusionnée."])
    files = tuple(_git(workspace, "diff", "--name-status", f"{target_sha}..{head}").splitlines())
    title = commits[-1]["subject"] if len(commits) == 1 else \
        f"Livraisons Polvito vérifiées ({len(commits)} commits)"
    body = "\n".join(["Livraisons vérifiées par Polvito (une par commit) :", "",
                      *[f"- {item['sha'][:12]} {item['subject']} — run {item['run_id']}"
                        for item in commits]])
    return PublishPlan(str(workspace), remote, slug, target, target_sha, source, head, existing,
                       tuple((item["sha"], item["subject"], item["run_id"]) for item in commits),
                       files, pull["number"] if pull else None, title, body)


def describe_publish(plan: PublishPlan) -> list[str]:
    lines = [f"Publication GitHub — dépôt {plan.repo} (remote {plan.remote})",
             f"  branche source : {plan.source_branch} → {plan.head[:12]}"
             + (f" (déjà publiée jusqu'à {plan.remote_branch_sha[:12]})"
                if plan.remote_branch_sha else " (nouvelle branche distante)"),
             f"  branche cible  : {plan.target} ({plan.target_sha[:12]})",
             f"  commits ({len(plan.commits)}) :"]
    lines += [f"    {sha[:12]} {subject}  [run {run[:8]}]" for sha, subject, run in plan.commits]
    lines.append(f"  contenu ({len(plan.files)} fichier(s)) :")
    lines += [f"    {item}" for item in plan.files[:30]]
    action = (f"pousser la branche, la PR #{plan.existing_pr} existe déjà" if plan.existing_pr
              else "pousser la branche puis ouvrir la PR « " + plan.title + " »")
    lines += [f"Action : {action}. Aucun force-push. Ce « oui » n'autorise PAS le merge.",
              "Je publie ? (oui/non)"]
    return lines


def execute_publish(database: Path, confirmed: Mapping[str, Any],
                    forge_factory: ForgeFactory) -> list[str]:
    """Recalcule, compare, pousse (sans force), retrouve ou ouvre la PR."""

    from phase4 import Phase4ProgramExecutor, RuntimeContractError

    workspace = Path(confirmed["workspace"])
    plan = plan_publish(database, workspace, forge_factory, confirmed["target"])
    stale = sorted(key for key, value in plan.signature().items() if confirmed.get(key) != value)
    if stale:
        raise ForgeRefused([f"La confirmation est périmée ({', '.join(stale)} changé). "
                            "Redemande /publish."])
    action = record(database, workspace=plan.workspace, repo=plan.repo, kind="publish",
                    source_branch=plan.source_branch, target=plan.target, head_sha=plan.head,
                    state="pushing", detail={"target_sha": plan.target_sha})
    if plan.remote_branch_sha != plan.head:
        pushed = subprocess.run(["git", "-C", plan.workspace, "push", "--porcelain",
                                 "--no-follow-tags", plan.remote,
                                 f"{plan.head}:refs/heads/{plan.source_branch}"],
                                capture_output=True, text=True)
        if pushed.returncode != 0:
            update(database, action, state="push_refused")
            raise ForgeRefused([f"Push refusé par {plan.repo} : "
                                f"{(pushed.stderr or pushed.stdout).strip()[-300:]}"])
    try:
        landed = remote_sha(Path(plan.workspace), plan.remote, plan.source_branch)
    except ForgeRefused:
        landed = None  # relecture impossible : le push a peut-être eu lieu
    if landed != plan.head:
        update(database, action, state="push_unknown")
        raise ForgeRefused([f"Après le push, {plan.source_branch} n'est pas à "
                            f"{plan.head[:12]} sur {plan.repo} : résultat indéterminé. "
                            "/publish relira l'état distant."], sent=True)
    update(database, action, state="pushed")
    forge = forge_factory(plan.repo)
    context = {"head_ref": plan.source_branch, "target": plan.target, "title": plan.title,
               "body": plan.body}
    try:
        pull = Phase4ProgramExecutor.reconcile_pr(
            forge, {"expected_base_commit": plan.target_sha}, context)
    except RuntimeContractError:
        update(database, action, state="pushed")
        raise ForgeRefused([f"Branche {plan.source_branch} poussée, mais {plan.target} a "
                            "avancé entre-temps : PR non ouverte. Redemande /publish."],
                           sent=True) from None
    except ForgeError as error:
        raise ForgeRefused([f"Branche {plan.source_branch} poussée ; ouverture de la PR "
                            f"impossible ({error}). /publish la retrouvera ou l'ouvrira."],
                           sent=True) from None
    update(database, action, state="pr_open", pr_number=pull["number"], pr_url=pull["url"])
    verb = "retrouvée (aucune seconde PR)" if plan.existing_pr else "ouverte"
    return [f"Branche {plan.source_branch} publiée sur {plan.repo} ({plan.head[:12]}).",
            f"PR #{pull['number']} {verb} : {pull['url']}",
            "/pr pour suivre ses vérifications ; le merge demandera une confirmation à part."]
