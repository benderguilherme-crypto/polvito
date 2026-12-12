"""GitHub vu par Potato : une implémentation du `ForgeAdapter` (phase4) via `gh api`.

Toutes les lectures et écritures passent par la CLI `gh` déjà authentifiée :
aucun jeton n'est lu ni affiché ici. Chaque réponse est normalisée en un petit
dictionnaire ; une erreur devient `ForgeError` avec son code HTTP quand GitHub
l'a donné (None : réseau, CLI absente, réponse illisible — résultat indéterminé).

Ce module ne décide rien : il lit l'état d'une PR, de ses vérifications et de
ses conditions de merge, crée une PR, demande un merge en épinglant le commit
(`sha`) que l'opérateur a confirmé. Il n'utilise jamais de contournement
(administrateur, désactivation de protection).
"""

from __future__ import annotations

import json
import re
import subprocess
from urllib.parse import quote
from typing import Any, Callable, Mapping, Sequence

GH_TIMEOUT = 60
MAX_PAGES = 10
_HTTP = re.compile(r"\(HTTP (\d{3})\)")
_SLUG = re.compile(r"github\.com[:/]+([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$")

# Classement des vérifications du commit exact de la PR.
PENDING, SUCCESS, FAILURE, CANCELLED, NONE, UNAVAILABLE = (
    "pending", "success", "failure", "cancelled", "none", "unavailable")
CI_LABELS = {
    PENDING: "en attente", SUCCESS: "réussies", FAILURE: "en échec",
    CANCELLED: "annulées", NONE: "absentes (aucune vérification configurée)",
    UNAVAILABLE: "résultat indisponible",
}
_FAILED = {"failure", "timed_out", "action_required", "startup_failure", "error"}
_PASSED = {"success", "neutral", "skipped"}
# mergeable_state de GitHub : ce qui empêche le merge, en clair.
MERGE_BLOCKERS = {
    "dirty": "conflits avec la branche cible",
    "behind": "la branche source est en retard sur la branche cible (protection « à jour »)",
    "blocked": "une règle GitHub bloque le merge (approbation ou vérification requise, "
               "protection de branche)",
    "unstable": "des vérifications ne sont pas (encore) réussies",
    "draft": "la PR est un brouillon",
    "unknown": "GitHub calcule encore la mergeabilité (résultat indéterminé)",
}


class ForgeError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def repository_slug(url: str) -> str | None:
    """« owner/repo » d'une URL GitHub (https ou ssh), sinon None."""

    match = _SLUG.search(url.strip())
    return f"{match.group(1)}/{match.group(2)}" if match else None


def _run_gh(arguments: Sequence[str], data: bytes | None) -> tuple[int, bytes, bytes]:
    try:
        result = subprocess.run(["gh", *arguments], input=data, capture_output=True,
                                timeout=GH_TIMEOUT, check=False)
    except FileNotFoundError:
        return 127, b"", b"gh introuvable"
    except subprocess.TimeoutExpired:
        return 124, b"", b"gh : delai depasse"
    return result.returncode, result.stdout, result.stderr


class GhClient:
    """`gh api` ; ``runner`` remplaçable (tests hors ligne)."""

    def __init__(self, runner: Callable[[Sequence[str], bytes | None],
                                        tuple[int, bytes, bytes]] | None = None):
        self.runner = runner or _run_gh

    def api(self, method: str, path: str, body: Mapping[str, Any] | None = None,
            *, raw: bool = False) -> Any:
        arguments = ["api", "-X", method, path, "-H", "Accept: application/vnd.github+json"]
        data = None
        if body is not None:
            arguments += ["--input", "-"]
            data = json.dumps(body).encode()
        code, stdout, stderr = self.runner(arguments, data)
        if code != 0:
            text = (stderr or stdout).decode(errors="replace").strip()
            match = _HTTP.search(text)
            raise ForgeError(text[-300:] or f"gh a échoué (code {code})",
                             int(match.group(1)) if match else None)
        if raw:
            return stdout.decode(errors="replace")
        try:
            return json.loads(stdout or b"null")
        except json.JSONDecodeError as error:
            raise ForgeError(f"réponse GitHub illisible ({error})") from None


def _pull(raw: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "number": raw.get("number"), "url": raw.get("html_url"),
        "state": raw.get("state"), "merged": bool(raw.get("merged") or raw.get("merged_at")),
        "draft": bool(raw.get("draft")),
        "head_ref": (raw.get("head") or {}).get("ref"),
        "head_sha": (raw.get("head") or {}).get("sha"),
        "head_repo": ((raw.get("head") or {}).get("repo") or {}).get("full_name"),
        "base_ref": (raw.get("base") or {}).get("ref"),
        "base_sha": (raw.get("base") or {}).get("sha"),
        "mergeable": raw.get("mergeable"),
        "mergeable_state": raw.get("mergeable_state"),
        "merge_commit_sha": raw.get("merge_commit_sha"),
    }


def classify(check_runs: Sequence[Mapping[str, Any]], statuses: Sequence[Mapping[str, Any]],
             workflows_expected: bool) -> tuple[str, list[dict[str, Any]]]:
    """État global et détail ; aucune vérification n'est jamais une réussite."""

    items = []
    for run in check_runs:
        if run.get("status") != "completed":
            state = PENDING
        elif run.get("conclusion") in _FAILED:
            state = FAILURE
        elif run.get("conclusion") == "cancelled":
            state = CANCELLED
        elif run.get("conclusion") in _PASSED:
            state = SUCCESS
        else:
            state = PENDING if run.get("conclusion") is None else FAILURE
        items.append({"source": "check_run", "id": run.get("id"), "name": run.get("name"),
                      "state": state, "conclusion": run.get("conclusion"),
                      "app": (run.get("app") or {}).get("slug"),
                      "url": run.get("html_url") or run.get("details_url")})
    for status in statuses:
        state = {"success": SUCCESS, "pending": PENDING}.get(status.get("state"), FAILURE)
        items.append({"source": "status", "id": status.get("id"), "name": status.get("context"),
                      "state": state, "conclusion": status.get("state"), "app": None,
                      "url": status.get("target_url")})
    states = {item["state"] for item in items}
    if not items:
        # Workflows présents mais rien d'enregistré : pas encore démarré, jamais « réussi ».
        return (PENDING if workflows_expected else NONE), items
    for state in (FAILURE, PENDING, CANCELLED):
        if state in states:
            return state, items
    if workflows_expected and not any(item.get("app") == "github-actions" for item in items):
        # Un statut externe réussi ne remplace pas les workflows du dépôt pas encore lancés.
        return PENDING, items
    return SUCCESS, items


def error_excerpt(log: str, before: int = 6, limit: int = 40) -> str:
    """Lignes qui précèdent chaque `##[error]` d'Actions (la vraie cause), sinon la fin."""

    lines = log.splitlines()
    marks = [index for index, line in enumerate(lines) if "##[error]" in line]
    if not marks:
        return "\n".join(lines[-limit:])
    keep = sorted({index for mark in marks for index in range(max(0, mark - before), mark + 1)})
    return "\n".join(lines[index] for index in keep)[-4000:]


class GitHubForge:
    """`ForgeAdapter` réel : inspect, find_existing, create, fetch, comments_checks, merge."""

    def __init__(self, slug: str, client: GhClient | None = None):
        self.slug = slug
        self.client = client or GhClient()

    def _api(self, method: str, path: str, body: Mapping[str, Any] | None = None, **kw):
        return self.client.api(method, f"repos/{self.slug}{path}", body, **kw)

    # --- ForgeAdapter -----------------------------------------------------------------

    def inspect(self, context: Mapping[str, Any]) -> Mapping[str, Any]:
        repo = self._api("GET", "")
        target = context.get("target") or repo.get("default_branch")
        branch = self._api("GET", f"/branches/{quote(target, safe='')}")
        return {"repo": repo.get("full_name"), "private": repo.get("private"),
                "default_branch": repo.get("default_branch"), "target": target,
                "base_commit": (branch.get("commit") or {}).get("sha"),
                "protected": branch.get("protected")}

    def find_existing(self, context: Mapping[str, Any]) -> Mapping[str, Any] | None:
        owner = self.slug.split("/")[0]
        head = quote(f"{owner}:{context['head_ref']}", safe=":")
        pulls = self._api("GET", f"/pulls?state=all&head={head}"
                                 f"&base={quote(context['target'], safe='')}&per_page=50")
        for raw in pulls or ():
            pull = _pull(raw)
            if pull["state"] == "open" or pull["merged"]:
                return pull  # PR ouverte ou déjà fusionnée : jamais une seconde
        return None

    def create(self, context: Mapping[str, Any]) -> Mapping[str, Any]:
        return _pull(self._api("POST", "/pulls", {
            "title": context["title"], "head": context["head_ref"], "base": context["target"],
            "body": context.get("body", ""), "draft": False}))

    def fetch(self, context: Mapping[str, Any]) -> Mapping[str, Any]:
        return _pull(self._api("GET", f"/pulls/{context['number']}"))

    def branch_head(self, repo: str, ref: str) -> str | None:
        """Commit de tête d'une branche, lu sur sa référence Git : à jour dès le push,
        alors que l'objet PR (`fetch`) peut encore annoncer l'ancien commit."""

        raw = self.client.api("GET", f"repos/{repo}/git/ref/heads/{quote(ref, safe='/')}")
        return ((raw or {}).get("object") or {}).get("sha")

    def open_pulls(self) -> list[dict[str, Any]]:
        """PR ouvertes du dépôt (pile, frontière) ; pagination bornée."""

        pulls: list[dict[str, Any]] = []
        for page in range(1, MAX_PAGES + 1):
            listed = self._api("GET", f"/pulls?state=open&per_page=100&page={page}") or []
            pulls += [_pull(raw) for raw in listed]
            if len(listed) < 100:
                return pulls
        raise ForgeError("trop de PR ouvertes pour être toutes lues")

    def pulls_with_head(self, ref: str) -> list[dict[str, Any]]:
        """PR (ouvertes, fermées ou fusionnées) dont la branche source est ``ref``."""

        owner = self.slug.split("/")[0]
        head = quote(f"{owner}:{ref}", safe=":")
        pulls: list[dict[str, Any]] = []
        for page in range(1, MAX_PAGES + 1):
            listed = self._api("GET", f"/pulls?state=all&head={head}&per_page=100"
                                      f"&page={page}") or []
            pulls += [_pull(raw) for raw in listed]
            if len(listed) < 100:
                return pulls
        raise ForgeError("trop de PR pour cette branche pour être toutes lues")

    def default_branch(self) -> str | None:
        return (self._api("GET", "") or {}).get("default_branch")

    def discussion(self, number: int, limit: int = 5) -> Mapping[str, Any]:
        """Titre, description et premiers commentaires d'une PR : données brutes, non fiables."""

        raw = self._api("GET", f"/pulls/{int(number)}")
        comments = self._api("GET", f"/issues/{int(number)}/comments?per_page={int(limit)}")
        return {**_pull(raw), "title": raw.get("title"), "body": raw.get("body"),
                "author": (raw.get("user") or {}).get("login"),
                "comments": [{"author": (item.get("user") or {}).get("login"),
                              "body": item.get("body")} for item in (comments or ())[:limit]]}

    def comments_checks(self, context: Mapping[str, Any]) -> Mapping[str, Any]:
        """Vérifications du commit exact ``head_sha`` (check-runs et statuts)."""

        sha = context["head_sha"]
        try:
            runs: list[Mapping[str, Any]] = []
            for page in range(1, MAX_PAGES + 1):
                listed = self._api("GET", f"/commits/{sha}/check-runs?per_page=100&page={page}")
                runs += listed.get("check_runs") or []
                if len(listed.get("check_runs") or []) < 100:
                    break
            else:
                raise ForgeError("trop de vérifications pour être toutes lues")
            statuses = self._api("GET", f"/commits/{sha}/status?per_page=100")
            expected = self._workflows_expected(sha)
        except ForgeError as error:
            return {"sha": sha, "state": UNAVAILABLE, "items": [], "error": str(error)}
        state, items = classify(runs, statuses.get("statuses") or (), expected)
        return {"sha": sha, "state": state, "items": items, "workflows_expected": expected}

    def _workflows_expected(self, sha: str) -> bool:
        try:
            listed = self._api("GET", f"/contents/.github/workflows?ref={quote(sha, safe='')}")
        except ForgeError as error:
            if error.status == 404:
                return False
            raise
        return any(str(item.get("name", "")).endswith((".yml", ".yaml"))
                   for item in listed or ())

    def failure_causes(self, items: Sequence[Mapping[str, Any]], limit: int = 3
                       ) -> list[dict[str, Any]]:
        """Causes des vérifications en échec, avec leur provenance exacte."""

        causes = []
        for item in [entry for entry in items if entry["state"] == FAILURE][:limit]:
            cause = {"name": item["name"], "conclusion": item["conclusion"],
                     "check_run_id": item["id"], "app": item.get("app"),
                     "url": item.get("url"),
                     "provenance": f"GitHub {item['source']} {item['id']} "
                                   f"({item.get('app') or 'statut'}) {item.get('url') or ''}"
                                   .strip(), "excerpt": ""}
            if item["source"] == "check_run" and item.get("app") == "github-actions":
                try:  # pour Actions, l'identifiant du check-run est celui du job
                    log = self._api("GET", f"/actions/jobs/{item['id']}/logs", raw=True)
                    cause["excerpt"] = error_excerpt(log)
                except ForgeError as error:
                    cause["excerpt"] = f"(journal indisponible : {error})"
            causes.append(cause)
        return causes

    def merge(self, context: Mapping[str, Any]) -> Mapping[str, Any]:
        """Merge épinglé sur le commit confirmé : GitHub refuse si la tête a bougé."""

        result = self._api("PUT", f"/pulls/{context['number']}/merge", {
            "sha": context["head_sha"], "merge_method": context.get("method", "merge")})
        return {"merged": bool(result.get("merged")), "sha": result.get("sha"),
                "message": result.get("message")}
