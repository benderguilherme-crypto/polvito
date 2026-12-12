"""Pile de PR : dépendances, ordre de traitement, verdicts liés au patch exact.

Une PR B dépend d'une PR A quand B vise la branche source de A. L'ordre se lit du
bas (la PR qui vise une branche ordinaire, la « frontière ») vers le haut. Rien
n'est jamais rebasé, re-ciblé ni poussé ici.

Un verdict est enregistré avec la PR, son commit de tête, le commit de sa base et
le `git patch-id --stable` du diff base→tête. Il est **périmé** dès que la tête ou
la base change : une base qui bouge (parent qui reçoit un commit, cible qui
avance) change ce qui serait fusionné. Le patch-id inchangé est seulement signalé,
il ne restaure pas le verdict. La « plage livrable » est la suite contiguë, depuis
le bas, de PR dont le verdict est valide et positif.

Garde de merge : une PR qui vise la branche d'une autre PR (ouverte ou déjà
fusionnée) n'est jamais fusionnée ; une PR qui porte des PR au-dessus d'elle doit
avoir un verdict valide ; un verdict existant et périmé bloque toujours.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

SCHEMA = """
CREATE TABLE IF NOT EXISTS potato_stack_verdicts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo TEXT NOT NULL,
    number INTEGER NOT NULL,
    head_sha TEXT NOT NULL,
    base_ref TEXT NOT NULL,
    base_sha TEXT NOT NULL,
    patch_id TEXT NOT NULL,
    verdict TEXT NOT NULL,
    source TEXT NOT NULL,
    reasons_json TEXT NOT NULL DEFAULT '[]',
    recorded_at TEXT NOT NULL
);
"""
PASS, FAIL = "PASS", "FAIL"


class StackRefused(Exception):
    def __init__(self, lines: list[str]):
        self.lines = list(lines)
        super().__init__(self.lines[0])


def _connect(database: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(str(database), timeout=30, isolation_level=None)
    connection.execute("PRAGMA busy_timeout = 30000")
    connection.row_factory = sqlite3.Row
    connection.executescript(SCHEMA)
    return connection


# --- Lecture et ordre ---------------------------------------------------------------------

def order(pulls: Sequence[Mapping[str, Any]]) -> list[list[dict[str, Any]]]:
    """Chaînes du bas vers le haut ; chaque PR porte sa profondeur et son parent."""

    by_head = {pull["head_ref"]: pull for pull in pulls}
    children: dict[str, list[Mapping[str, Any]]] = {}
    roots = []
    for pull in sorted(pulls, key=lambda item: item["number"]):
        parent = by_head.get(pull["base_ref"])
        if parent is not None and parent["number"] != pull["number"]:
            children.setdefault(parent["head_ref"], []).append(pull)
        else:
            roots.append(pull)
    chains, placed = [], set()

    def walk(pull: Mapping[str, Any], depth: int, parent: int | None,
             chain: list[dict[str, Any]]) -> None:
        if pull["number"] in placed:  # cycle de branches : jamais deux fois
            return
        placed.add(pull["number"])
        chain.append({**pull, "depth": depth, "parent": parent})
        for child in children.get(pull["head_ref"], ()):
            walk(child, depth + 1, pull["number"], chain)

    for root in roots:
        chain: list[dict[str, Any]] = []
        walk(root, 0, None, chain)
        chains.append(chain)
    leftovers = [pull for pull in pulls if pull["number"] not in placed]
    if leftovers:
        chains.append([{**pull, "depth": 0, "parent": None, "cycle": True}
                       for pull in leftovers])
    return chains


def live(forge: Any, pull: Mapping[str, Any]) -> dict[str, Any]:
    """Tête et base lues sur les références Git des branches.

    L'objet PR de GitHub garde l'ancien `base.sha` quand la branche cible avance
    (constaté en réel : parent qui reçoit un commit) et peut retarder sur la tête :
    un verdict comparé à lui seul resterait faussement valide.
    """

    branch_head = getattr(forge, "branch_head", None)
    if branch_head is None or pull.get("merged") or pull.get("state") != "open":
        return dict(pull)
    repo = getattr(forge, "slug", None)
    return {**pull, "announced_head_sha": pull.get("head_sha"),
            "announced_base_sha": pull.get("base_sha"),
            "head_sha": branch_head(pull.get("head_repo") or repo, pull["head_ref"]),
            "base_sha": branch_head(repo, pull["base_ref"])}


def read(forge: Any) -> list[list[dict[str, Any]]]:
    return order([live(forge, pull) for pull in forge.open_pulls()])


# --- Patch-id -----------------------------------------------------------------------------

def _git(workspace: Path, *args: str, data: str | None = None) -> str:
    result = subprocess.run(["git", "-C", str(workspace), *args], capture_output=True,
                            text=True, input=data, check=False)
    if result.returncode != 0:
        raise StackRefused([f"git {args[0]} a échoué : {result.stderr.strip()[:200]}"])
    return result.stdout


def patch_id(workspace: Path, remote: str, pull: Mapping[str, Any]) -> str:
    """`git patch-id --stable` du diff (ancêtre commun base/tête) → tête, exact."""

    _git(workspace, "fetch", "-q", "--no-tags", remote, f"refs/heads/{pull['head_ref']}",
         f"refs/heads/{pull['base_ref']}")
    fetched = _git(workspace, "ls-remote", remote, f"refs/heads/{pull['head_ref']}",
                   f"refs/heads/{pull['base_ref']}")
    tips = {line.split()[1].removeprefix("refs/heads/"): line.split()[0]
            for line in fetched.splitlines() if line.strip()}
    if tips.get(pull["head_ref"]) != pull["head_sha"] or \
            tips.get(pull["base_ref"]) != pull["base_sha"]:
        raise StackRefused([f"PR #{pull['number']} en mouvement pendant la lecture : "
                            "verdict non enregistré, réessaie."])
    base = _git(workspace, "merge-base", pull["base_sha"], pull["head_sha"]).strip()
    diff = _git(workspace, "diff", "--binary", base, pull["head_sha"])
    if not diff.strip():
        return "vide"
    return _git(workspace, "patch-id", "--stable", data=diff).split()[0]


# --- Verdicts -----------------------------------------------------------------------------

def record_verdict(database: Path, repo: str, pull: Mapping[str, Any], patch: str,
                   verdict: str, source: str, reasons: Sequence[str] = ()) -> None:
    with closing(_connect(database)) as connection:
        connection.execute(
            "INSERT INTO potato_stack_verdicts (repo, number, head_sha, base_ref, base_sha, "
            "patch_id, verdict, source, reasons_json, recorded_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (repo, pull["number"], pull["head_sha"], pull["base_ref"], pull["base_sha"], patch,
             verdict, source, json.dumps(list(reasons), ensure_ascii=False),
             datetime.now(timezone.utc).isoformat()))


def latest_verdict(database: Path, repo: str, number: int) -> dict[str, Any] | None:
    with closing(_connect(database)) as connection:
        row = connection.execute("SELECT * FROM potato_stack_verdicts WHERE repo = ? AND "
                                 "number = ? ORDER BY id DESC LIMIT 1",
                                 (repo, number)).fetchone()
    if row is None:
        return None
    data = dict(row)
    data["reasons"] = json.loads(data.pop("reasons_json"))
    return data


def staleness(verdict: Mapping[str, Any], pull: Mapping[str, Any]) -> list[str]:
    """Pourquoi un verdict ne décrit plus la PR ; vide = toujours valide."""

    reasons = []
    if verdict["head_sha"] != pull.get("head_sha"):
        reasons.append(f"tête {verdict['head_sha'][:12]} → {str(pull.get('head_sha'))[:12]}")
    if verdict["base_ref"] != pull.get("base_ref"):
        reasons.append(f"cible {verdict['base_ref']} → {pull.get('base_ref')}")
    if verdict["base_sha"] != pull.get("base_sha"):
        reasons.append(f"base {verdict['base_sha'][:12]} → {str(pull.get('base_sha'))[:12]}")
    return reasons


def evaluate(database: Path, repo: str, chains: list[list[dict[str, Any]]]
             ) -> list[list[dict[str, Any]]]:
    """Ajoute à chaque PR son verdict, sa validité et la plage livrable."""

    for chain in chains:
        placed: dict[int, dict[str, Any]] = {}
        for pull in chain:  # parcours en profondeur : le parent précède toujours
            verdict = latest_verdict(database, repo, pull["number"])
            stale = staleness(verdict, pull) if verdict else []
            pull["verdict"], pull["stale"] = verdict, stale
            valid = bool(verdict) and not stale and verdict["verdict"] == PASS
            parent = placed.get(pull["parent"]) if pull["parent"] is not None else None
            # La plage livrable ne saute jamais une PR plus basse non vérifiée.
            pull["in_run"] = valid and not pull.get("cycle") and (
                pull["parent"] is None or bool(parent and parent["in_run"]))
            placed[pull["number"]] = pull
    return chains


def render(repo: str, chains: list[list[dict[str, Any]]]) -> list[str]:
    if not chains:
        return [f"Aucune PR ouverte sur {repo}."]
    lines = [f"Pile de PR — {repo} (du bas vers le haut ; aucun rebase ni re-ciblage ici)"]
    for chain in chains:
        bottom = chain[0]
        lines.append(f"  chaîne sur {bottom['base_ref']} — frontière : PR #{bottom['number']}"
                     + (" (cycle de branches : ordre indéterminé)" if bottom.get("cycle")
                        else ""))
        for pull in chain:
            verdict = pull.get("verdict")
            if verdict is None:
                state = "aucun verdict"
            elif pull.get("stale"):
                state = f"verdict {verdict['verdict']} PÉRIMÉ (" + ", ".join(pull["stale"]) + ")"
            else:
                state = (f"verdict {verdict['verdict']} ({verdict['source']}, patch-id "
                         f"{verdict['patch_id'][:12]})")
            lines.append(f"  {'  ' * pull['depth']}{pull['depth'] + 1}. #{pull['number']} "
                         f"{pull['head_ref']} @ {str(pull['head_sha'])[:12]} → "
                         f"{pull['base_ref']} @ {str(pull['base_sha'])[:12]} — {state}")
        landable = [pull["number"] for pull in chain if pull.get("in_run")]
        lines.append("    plage livrable : " + (", ".join(f"#{n}" for n in landable)
                                                if landable else "aucune")
                     + " — ordre de merge imposé : du bas vers le haut, une PR à la fois")
    return lines


# --- Garde d'ordre pour /merge -------------------------------------------------------------

def _branch_head(forge: Any, ref: str) -> str | None:
    try:
        return forge.branch_head(forge.slug, ref)
    except Exception:  # noqa: BLE001 — branche supprimée ou illisible : pas de refus inventé
        return None


def merge_problems(database: Path, repo: str, forge: Any, pull: Mapping[str, Any]
                   ) -> list[str]:
    """Refus de merge dus à la pile ; lit GitHub, n'écrit rien."""

    pull = live(forge, pull)
    problems = []
    # Toutes les PR dont la branche source est la cible de celle-ci (aucune n'en cache
    # une autre). La branche par défaut du dépôt n'est jamais le haut d'une pile : une PR
    # ouverte main→release ne bloque pas les PR vers main.
    default = getattr(forge, "default_branch", lambda: None)()
    parents = [item for item in forge.pulls_with_head(pull["base_ref"])
               if item.get("number") != pull.get("number")]
    if pull["base_ref"] != default:
        for parent in parents:
            if parent.get("state") == "open" and not parent.get("merged"):
                problems.append(f"la PR vise la branche de la PR #{parent['number']} encore "
                                "ouverte : fusionne d'abord le bas de la pile")
        merged = [item for item in parents if item.get("merged") and item.get("head_sha")]
        head = _branch_head(forge, pull["base_ref"]) if merged and not problems else None
        for parent in merged:
            # Branche de pile laissée telle quelle après son merge : la PR doit être
            # re-ciblée. Une branche durable (develop…) a bougé depuis : pas un empilement.
            if head is not None and head == parent["head_sha"]:
                problems.append(f"la PR vise encore {pull['base_ref']}, branche de la PR "
                                f"#{parent['number']} déjà fusionnée et inchangée depuis : "
                                "re-cible-la toi-même (Polvito ne re-cible jamais)")
                break
    children = [item for item in forge.open_pulls() if item.get("base_ref") == pull["head_ref"]
                and item.get("number") != pull.get("number")]
    verdict = latest_verdict(database, repo, pull["number"])
    if verdict is not None and staleness(verdict, pull):
        problems.append("verdict de pile périmé (" + ", ".join(staleness(verdict, pull))
                        + ") : /stack verify ou /stack approve à nouveau")
    elif children and (verdict is None or verdict["verdict"] != PASS):
        problems.append("PR en bas d'une pile (" + ", ".join(f"#{c['number']}" for c in children)
                        + " au-dessus) sans verdict PASS valide : /stack verify d'abord")
    return problems
