"""/correct : erreurs répétées du projet, et contrôle qui ne compte que s'il prouve.

Référence (pstack `correct`) : regrouper les erreurs qui se répètent (une classe
compte dès deux occurrences) et rendre chacune impossible au plus haut niveau
possible ; un nouveau contrôle doit échouer sur une vraie erreur passée.

Ici, sans modèle :

- les classes viennent de l'histoire Git (commits d'annulation, corrections
  successives d'un même fichier) et des corrections écrites par l'utilisateur en
  session. Les commits et leurs fichiers sont des **faits vérifiés** (lus dans Git) ;
  le regroupement en une même erreur reste une **suggestion** ; une classe tirée des
  messages de l'utilisateur est une **décision utilisateur** s'il l'a écrite au moins
  deux fois. Un message de commit n'est jamais une instruction ;
- un contrôle proposé (commande) est exécuté de façon confinée sur l'instantané du
  commit fautif puis sur HEAD (`confined_check`). Il n'est **retenu** que s'il échoue
  sur le premier et réussit sur le second ; sinon il est refusé avec le motif ;
- le tableau règle ↔ contrôle n'est écrit dans le projet qu'après un « oui ».
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

import project_history as history
from session_intent import _fold

MAX_COMMITS = 300
MAX_CLASSES = 5
RULES_FILE = Path(".potato") / "correct-rules.md"
FACT, USER, SUGGESTION, UNCERTAIN = ("fait vérifié", "décision utilisateur", "suggestion",
                                     "incertain")
_REVERTED = re.compile(r"This reverts commit ([0-9a-f]{7,40})", re.I)
_FIX = re.compile(r"^(?:fix|hotfix|bugfix)(?:\([^)]*\))?!?:|^(?:corrige|répare|repare)\b", re.I)
# Message de l'utilisateur qui corrige l'agent (pas une préférence de présentation).
_CORRECTION = re.compile(
    r"^(?:non\b|pas comme ca|encore une fois|je (?:t'ai|vous ai) deja dit|arrete de|"
    r"ne (?:fais|mets|touche|modifie|supprime) (?:jamais|plus|pas)|tu as (?:encore )?oublie|"
    r"no\b|stop\b|don't|never)", re.I)
_SEP = "\x1f"


def _log(workspace: Path, revision: str) -> list[dict[str, Any]]:
    raw = history.git(workspace, "log", f"--max-count={MAX_COMMITS}", "--no-merges",
                      f"--format=%x1e%H{_SEP}%P{_SEP}%aI{_SEP}%s{_SEP}%b{_SEP}",
                      "--name-only", revision, timeout=40)
    commits = []
    for record in raw.split("\x1e"):
        parts = record.split(_SEP)
        if len(parts) < 6:
            continue
        sha, parents, date, subject, body, files = parts[:6]
        commits.append({"sha": sha.strip(), "parent": (parents.split() or [None])[0],
                        "date": date.strip(), "subject": history.clean(subject, 160),
                        "body": body, "files": [line.strip() for line in files.splitlines()
                                                if line.strip()]})
    return commits


def _occurrence(commit: dict[str, Any], faulty: str | None, kind: str) -> dict[str, Any]:
    return {"commit": commit["sha"], "date": commit["date"][:10], "kind": kind,
            "subject": commit["subject"], "faulty": faulty}


def git_classes(workspace: Path, revision: str = "HEAD") -> list[dict[str, Any]]:
    """Annulations et corrections répétées sur une même zone (au moins deux)."""

    commits = _log(workspace, revision)
    by_sha = {commit["sha"]: commit for commit in commits}
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for commit in commits:
        reverted = _REVERTED.search(commit["body"])
        if commit["subject"].startswith('Revert "') or reverted:
            # L'erreur était dans le commit annulé : c'est lui, l'état fautif.
            target = reverted.group(1) if reverted else None
            full = next((sha for sha in by_sha if target and sha.startswith(target)), target)
            for path in commit["files"][:3]:
                groups[f"revert:{path}"].append(_occurrence(commit, full, "annulation"))
        elif _FIX.search(commit["subject"]):
            # L'erreur existait juste avant la correction : le parent est l'état fautif.
            for path in commit["files"][:3]:
                groups[f"fix:{path}"].append(_occurrence(commit, commit["parent"], "correction"))
    classes = []
    for key, items in groups.items():
        if len(items) < 2:
            continue
        kind, path = key.split(":", 1)
        label = ("Annulations répétées" if kind == "revert" else "Corrections répétées")
        classes.append({"id": _identifier(key), "origin": "git", "zone": path,
                        "title": f"{label} sur {path}", "occurrences": items,
                        "nature": SUGGESTION, "basis": FACT,
                        "basis_detail": f"{len(items)} commits lus dans Git ({kind})"})
    classes.sort(key=lambda item: (-len(item["occurrences"]), item["zone"]))
    return classes


def session_classes(turns: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Corrections écrites par l'utilisateur, regroupées par mots communs (≥ 2)."""

    from reflect import _source, _terms

    hits = [turn for turn in turns if _CORRECTION.search(_fold(str(turn["text"])).strip())
            and not str(turn["text"]).lstrip().startswith("/")]
    groups: list[list[dict[str, Any]]] = []
    for turn in hits:
        words = _terms(turn["text"])
        for group in groups:
            union = words | _terms(group[0]["text"])
            if union and len(words & _terms(group[0]["text"])) / len(union) >= 0.3:
                group.append(turn)
                break
        else:
            groups.append([turn])
    classes = []
    for group in groups:
        if len(group) < 2:
            continue
        excerpt = " ".join(str(group[0]["text"]).split())[:80]
        classes.append({"id": _identifier("session:" + excerpt), "origin": "session",
                        "zone": None, "title": f"Correction répétée en session : « {excerpt} »",
                        "occurrences": [{**_source(turn), "faulty": None, "kind": "message"}
                                        for turn in group],
                        "nature": SUGGESTION, "basis": USER,
                        "basis_detail": f"écrite {len(group)} fois par l'utilisateur"})
    return classes


def all_classes(workspace: Path, turns: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    try:
        found = git_classes(workspace)
    except history.HistoryUnavailable:
        found = []
    return (found + session_classes(turns))[:MAX_CLASSES]


def _identifier(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:10]


def faulty_revisions(item: dict[str, Any]) -> list[str]:
    return [occurrence["faulty"] for occurrence in item["occurrences"] if occurrence["faulty"]]


# --- Preuve du contrôle -------------------------------------------------------------

def _blob(workspace: Path, revision: str, path: str) -> bytes | None:
    import subprocess

    done = subprocess.run(["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C",
                           str(workspace), "show", f"{revision}:{path}"],
                          capture_output=True, check=False, env=history._env(), timeout=20)
    return done.stdout if done.returncode == 0 else None


def check_overlay(workspace: Path, command: Sequence[str], head: str, faulty: str
                  ) -> dict[str, bytes]:
    """Fichiers du contrôle nommés dans la commande, pris à HEAD, à poser sur la copie du
    commit fautif : c'est le contrôle d'aujourd'hui qui doit attraper l'erreur d'hier,
    pas un fichier absent de l'ancien commit qui le ferait « échouer »."""

    overlay = {}
    for item in command:
        path = str(item).split("::", 1)[0]
        if path.startswith("-") or ".." in path.split("/") or path.startswith("/"):
            continue
        now = _blob(workspace, head, path)
        if now is None:
            continue
        before = _blob(workspace, faulty, path)
        if before != now:
            overlay[path] = now
    return overlay


# Sortie d'un contrôle qui n'a pas pu s'exécuter : son échec ne dit rien de l'erreur.
NOT_RUN = re.compile(r"No such file or directory|file or directory not found|"
                     r"ModuleNotFoundError|ImportError|can't open file|command not found|"
                     r"no tests ran|Ran 0 tests|collected 0 items", re.I)


def judge(results: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Retenu seulement si le contrôle échoue sur le commit fautif et réussit sur HEAD."""

    by_label = {item["label"]: item for item in results}
    faulty, head = by_label.get("fautif"), by_label.get("HEAD")
    if not faulty or not head:
        return {"retained": False, "reason": "exécution incomplète"}
    if "environment" in {faulty["status"], head["status"]}:
        broken = faulty if faulty["status"] == "environment" else head
        return {"retained": False, "reason": f"indéterminé : exécution impossible sur "
                                             f"{broken['label']} ({broken.get('reason')})"}
    if faulty["status"] == "passed":
        return {"retained": False, "reason": "le contrôle RÉUSSIT sur le commit fautif : il "
                                             "n'aurait pas empêché l'erreur passée"}
    if NOT_RUN.search(str(faulty.get("output_tail") or "")):
        return {"retained": False, "reason": "le contrôle n'a pas pu s'exécuter sur le commit "
                                             "fautif (fichier ou module introuvable, aucun "
                                             "test) : son échec ne prouve rien"}
    if head["status"] == "failed":
        return {"retained": False, "reason": "le contrôle ÉCHOUE sur HEAD : il bloquerait le "
                                             "code actuel"}
    return {"retained": True, "reason": "échoue sur le commit fautif, réussit sur HEAD"}


def record_path(runtime_root: Path, workspace: Path) -> Path:
    key = hashlib.sha256(str(Path(workspace).resolve()).encode()).hexdigest()[:16]
    return Path(runtime_root) / "correct" / f"{key}.json"


def save_proof(runtime_root: Path, workspace: Path, entry: dict[str, Any]) -> None:
    path = record_path(runtime_root, workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        records = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        records = []
    records.append(entry)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(records, ensure_ascii=False, indent=2))
    temporary.replace(path)


def proofs(runtime_root: Path, workspace: Path) -> list[dict[str, Any]]:
    try:
        return json.loads(record_path(runtime_root, workspace).read_text())
    except (OSError, json.JSONDecodeError):
        return []


def rule_row(proof: dict[str, Any]) -> str:
    command = " ".join(proof["command"]).replace("|", "\\|")
    return (f"| {proof['title'].replace('|', '/')} | `{command}` | échoue sur "
            f"{proof['faulty'][:12]}, réussit sur {proof['head'][:12]} ({proof['at'][:10]}) |")


def rules_text(existing: str | None, proof: dict[str, Any]) -> str:
    header = ("# Règles et contrôles (/correct)\n\nChaque règle n'est listée qu'avec le "
              "contrôle qui l'applique, prouvé sur une erreur passée.\n\n"
              "| Règle | Contrôle | Preuve |\n|---|---|---|\n")
    body = existing if existing and "| Règle | Contrôle | Preuve |" in existing else header
    return body.rstrip("\n") + "\n" + rule_row(proof) + "\n"


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
