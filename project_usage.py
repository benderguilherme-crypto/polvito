"""Scénarios d'usage du projet : piloter l'application comme un utilisateur.

Équivalent Potato de `create-verification-skill` (pstack) pour une interface en
ligne de commande. Le fichier `.potato/usage.json`, écrit par le projet, décrit :

- ``prepare`` : préparation unique facultative (construction) ;
- ``doctor`` : un contrôle en lecture (« cette copie vaut-elle d'être pilotée ? ») ;
  s'il modifie un fichier, il échoue ;
- ``features`` : la carte des fonctionnalités. Chacune dit comment un utilisateur y
  accède (``reach``), comment la piloter (``drive`` : commandes réelles, sans shell)
  et l'état final observable qui prouve qu'elle marche (``end_state``) ;
- ``cleanup`` : commandes de nettoyage facultatives, dans la copie seulement.

Seule la surface ``cli`` est pilotée. Une interface web, desktop ou mobile est
déclarée « non pilotée » : Potato ne prétend pas la vérifier.

Deux états ne se confondent jamais : un scénario **enregistré** (fichier valide)
n'est **vérifié** qu'après une exécution confinée réussie de CE contenu, sur ce code.
Toute modification du fichier ou du code le repasse à non vérifié.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path, PurePosixPath
from typing import Any

import project_history as history

USAGE_PATH = ".potato/usage.json"
USAGE_VERSION = "potato-usage-1"
DRIVEN_SURFACES = {"cli"}
KNOWN_SURFACES = {"cli", "web", "desktop", "mobile", "api", "library"}
MAX_TIMEOUT = 300
MAX_STEPS = 20
_TOP_KEYS = {"version", "surface", "prepare", "doctor", "features", "cleanup"}
_FEATURE_KEYS = {"id", "title", "reach", "drive", "end_state"}
_STEP_KEYS = {"command", "expect_exit", "output_contains", "timeout_seconds"}
_END_KEYS = {"output_contains", "files"}
SHELL_TOKENS = {"&&", "||", "|", ";", ">", ">>", "<", "&", "2>", "2>&1"}


class UsageError(ValueError):
    """Fichier de scénarios refusé ; le message nomme la clé fautive."""


def _step(raw: Any, where: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) - _STEP_KEYS or "command" not in raw:
        raise UsageError(f"{where} : une étape est un objet {{command, expect_exit?, "
                         "output_contains?, timeout_seconds?}}")
    command = raw["command"]
    if (not isinstance(command, list) or not command
            or not all(isinstance(item, str) and item for item in command)):
        raise UsageError(f"{where}.command : liste d'arguments non vide (sans shell)")
    if any(item in SHELL_TOKENS for item in command):
        raise UsageError(f"{where}.command : pas d'opérateur de shell ({command})")
    expect = raw.get("expect_exit", 0)
    if not isinstance(expect, int) or isinstance(expect, bool):
        raise UsageError(f"{where}.expect_exit : entier")
    contains = raw.get("output_contains")
    if contains is not None and (not isinstance(contains, str) or not contains):
        raise UsageError(f"{where}.output_contains : texte non vide")
    timeout = raw.get("timeout_seconds", 60)
    if (not isinstance(timeout, (int, float)) or isinstance(timeout, bool)
            or not 0 < timeout <= MAX_TIMEOUT):
        raise UsageError(f"{where}.timeout_seconds : entre 1 et {MAX_TIMEOUT}")
    return {"command": list(command), "expect_exit": expect, "output_contains": contains,
            "timeout_seconds": float(timeout)}


def _relative(path: Any, where: str) -> str:
    if not isinstance(path, str) or not path:
        raise UsageError(f"{where} : chemin relatif attendu")
    pure = PurePosixPath(path)
    if pure.is_absolute() or ".." in pure.parts or "\\" in path:
        raise UsageError(f"{where} : « {path} » doit rester dans le projet")
    return str(pure)


def _steps(raw: Any, where: str, *, required: bool) -> list[dict[str, Any]]:
    if raw is None and not required:
        return []
    if not isinstance(raw, list) or (required and not raw) or len(raw) > MAX_STEPS:
        raise UsageError(f"{where} : liste de 1 à {MAX_STEPS} étapes")
    return [_step(item, f"{where}[{index}]") for index, item in enumerate(raw)]


def parse_usage(content: bytes) -> dict[str, Any]:
    """Seul analyseur de `.potato/usage.json` ; UsageError si refusé."""

    try:
        raw = json.loads(content)
    except (ValueError, UnicodeDecodeError) as error:
        raise UsageError(f"JSON invalide ({error})") from None
    if not isinstance(raw, dict):
        raise UsageError("un seul objet JSON attendu")
    unknown = sorted(set(raw) - _TOP_KEYS)
    if unknown:
        raise UsageError(f"clés non prises en charge {unknown}")
    if raw.get("version") != USAGE_VERSION:
        raise UsageError(f"version doit valoir {USAGE_VERSION!r}")
    surface = raw.get("surface")
    if surface not in KNOWN_SURFACES:
        raise UsageError(f"surface parmi {sorted(KNOWN_SURFACES)}")
    features_raw = raw.get("features")
    if not isinstance(features_raw, list) or not features_raw:
        raise UsageError("features : au moins une fonctionnalité")
    features, seen = [], set()
    for index, item in enumerate(features_raw):
        where = f"features[{index}]"
        if not isinstance(item, dict) or set(item) - _FEATURE_KEYS:
            raise UsageError(f"{where} : clés {sorted(_FEATURE_KEYS)}")
        identifier = item.get("id")
        if not isinstance(identifier, str) or not identifier.replace("-", "").isalnum():
            raise UsageError(f"{where}.id : lettres, chiffres et tirets")
        if identifier in seen:
            raise UsageError(f"{where}.id : « {identifier} » en double")
        seen.add(identifier)
        for key in ("title", "reach"):
            if not isinstance(item.get(key), str) or not item[key].strip():
                raise UsageError(f"{where}.{key} : texte non vide")
        end = item.get("end_state")
        if not isinstance(end, dict) or not end or set(end) - _END_KEYS:
            raise UsageError(f"{where}.end_state : {{output_contains?, files?}} non vide "
                             "(l'état final observable est obligatoire)")
        contains = end.get("output_contains")
        if contains is not None and (not isinstance(contains, str) or not contains):
            raise UsageError(f"{where}.end_state.output_contains : texte non vide")
        files = end.get("files", {})
        if not isinstance(files, dict) or not all(isinstance(v, str) for v in files.values()):
            raise UsageError(f"{where}.end_state.files : {{chemin: texte attendu}}")
        features.append({
            "id": identifier, "title": item["title"].strip(), "reach": item["reach"].strip(),
            "drive": _steps(item.get("drive"), f"{where}.drive", required=True),
            "end_state": {"output_contains": contains,
                          "files": {_relative(path, f"{where}.end_state.files"): text
                                    for path, text in files.items()}},
        })
    if raw.get("doctor") is None:
        raise UsageError("doctor : un contrôle en lecture est obligatoire")
    return {
        "surface": surface,
        "driven": surface in DRIVEN_SURFACES,
        "prepare": _steps(raw.get("prepare"), "prepare", required=False),
        "doctor": _step(raw["doctor"], "doctor"),
        "features": features,
        "cleanup": _steps(raw.get("cleanup"), "cleanup", required=False),
        "sha256": hashlib.sha256(content).hexdigest(),
    }


def read_usage(root: Path | str) -> dict[str, Any]:
    """{status: absent|invalid|valid, usage?, error?, sha256?, at_head}."""

    path = Path(root) / USAGE_PATH
    if path.is_symlink():
        return {"status": "invalid", "error": "lien symbolique refusé", "at_head": "unknown"}
    try:
        content = path.read_bytes() if path.is_file() else None
    except OSError as error:
        return {"status": "invalid", "error": str(error), "at_head": "unknown"}
    if content is None:
        return {"status": "absent", "at_head": "absent"}
    sha = hashlib.sha256(content).hexdigest()
    committed = history.git(root, "show", f"HEAD:{USAGE_PATH}", check=False) \
        if (Path(root) / ".git").exists() else None
    at_head = ("absent" if not committed else
               "same" if hashlib.sha256(committed.encode()).hexdigest() == sha else "differs")
    try:
        usage = parse_usage(content)
    except UsageError as error:
        return {"status": "invalid", "error": str(error), "sha256": sha, "at_head": at_head}
    return {"status": "valid", "usage": usage, "sha256": sha, "at_head": at_head}


def signature(sha256: str, head: str, features: list[str]) -> str:
    """Empreinte de ce qui sera exécuté : contenu exact, commit, fonctionnalités."""

    payload = json.dumps([sha256, head, sorted(features)])
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def code_unchanged(root: str, validated: str | None, head: str | None) -> bool:
    """Vrai si seuls les fichiers de configuration Potato ont changé depuis ``validated``."""

    if not validated or not head:
        return False
    if validated == head:
        return True
    if not history.is_ancestor(root, validated, head):
        return False
    changed = history.git(root, "diff", "--name-only", "--no-renames", validated, head,
                          check=False).split()
    return set(changed) <= {USAGE_PATH, ".potato/verification.json"}


def feature_states(read: dict[str, Any], records: list[dict[str, Any]] | None,
                   root: str, head: str | None) -> list[dict[str, Any]]:
    """État de chaque fonctionnalité : enregistré, vérifié, en échec, périmé.

    « vérifié » exige un enregistrement réussi de CE contenu (même sha256), preuve
    conservée, sur un code inchangé depuis. Rien d'autre ne l'accorde.
    """

    if read["status"] != "valid":
        return []
    usage = read["usage"]
    result = []
    for feature in usage["features"]:
        item = {"id": feature["id"], "title": feature["title"], "state": "registered",
                "detail": "enregistré, jamais exécuté avec succès : non vérifié"}
        if not usage["driven"]:
            item.update(state="not_driven", detail=f"surface « {usage['surface']} » non "
                        "pilotée par Polvito : aucune vérification possible ici")
            result.append(item)
            continue
        runs = [record for record in (records or [])
                if feature["id"] in record.get("features", {})]
        if runs:
            last = runs[-1]
            outcome = last["features"][feature["id"]]
            when = f"{str(last['head'])[:12]} ({str(last['at'])[:10]})"
            if last.get("usage_sha256") != read["sha256"]:
                item.update(state="registered", detail="le scénario a changé depuis sa "
                            "dernière exécution : non vérifié")
            elif outcome != "passed" or not last.get("evidence_kept"):
                item.update(state="failed", detail=f"en échec sur {when}")
            elif not code_unchanged(root, last["head"], head):
                item.update(state="stale", detail=f"vérifié sur {when}, le code a changé "
                            "depuis : à réexécuter")
            else:
                item.update(state="verified", detail=f"vérifié sur {when}, preuve "
                            f"{last.get('evidence_dir')}")
        result.append(item)
    return result


STATE_LABEL = {"registered": "enregistré", "verified": "VÉRIFIÉ", "failed": "en échec",
               "stale": "périmé", "not_driven": "non piloté"}


def _safe(value: Any) -> str:
    from final_report_render import terminal_safe

    return terminal_safe(str(value))


def shown_command(command: list[str]) -> str:
    """Commande affichée avant « oui » : sans ambiguïté et sans séquence de terminal."""

    import shlex

    return _safe(shlex.join(list(command)))


def step_count(usage: dict[str, Any], chosen: list[str]) -> int:
    """Nombre exact de commandes qu'une exécution lancera (annoncé dans la question)."""

    drives = sum(len(item["drive"]) for item in usage["features"] if item["id"] in chosen)
    return len(usage["prepare"]) + 1 + drives + len(usage["cleanup"])


def map_lines(read: dict[str, Any], states: list[dict[str, Any]]) -> list[str]:
    """Carte des fonctionnalités, du point de vue de l'utilisateur, avec leur état."""

    if read["status"] == "absent":
        return [f"Scénarios d'usage : aucun ({USAGE_PATH} absent). Polvito vérifie alors les "
                "recettes de test, pas l'usage réel de l'application."]
    if read["status"] == "invalid":
        return [f"Scénarios d'usage : {USAGE_PATH} refusé ({read['error']}). Rien n'est "
                "exécuté."]
    usage = read["usage"]
    by_id = {item["id"]: item for item in states}
    lines = [f"Scénarios d'usage ({USAGE_PATH}, surface {_safe(usage['surface'])}"
             + ("" if usage["driven"] else ", NON PILOTÉE") + ") — étapes dans l'ordre "
             "d'exécution :"]
    lines += [f"  préparation : {shown_command(step['command'])}" for step in usage["prepare"]]
    lines.append(f"  doctor : {shown_command(usage['doctor']['command'])} (lecture seule exigée)")
    for feature in usage["features"]:
        state = by_id.get(feature["id"], {})
        lines.append(f"  - {_safe(feature['id'])} — {_safe(feature['title'])} : "
                     f"{STATE_LABEL.get(state.get('state'), '?')} "
                     f"({_safe(state.get('detail', ''))})")
        lines.append(f"      accès utilisateur : {_safe(feature['reach'])}")
        lines += [f"      pilotage : {shown_command(step['command'])}"
                  for step in feature["drive"]]
        end = feature["end_state"]
        proof = []
        if end["output_contains"]:
            proof.append(f"sortie contient « {_safe(end['output_contains'])} »")
        proof += [f"{_safe(path)} contient « {_safe(text)} »"
                  for path, text in end["files"].items()]
        lines.append("      état final observable : " + " ; ".join(proof))
    lines += [f"  nettoyage : {shown_command(step['command'])}" for step in usage["cleanup"]]
    if read.get("at_head") in {"absent", "differs"}:
        lines.append(f"  {USAGE_PATH} n'est pas commité tel quel : les étapes ci-dessus "
                     "(version de travail) s'exécutent sur une copie du code commité.")
    return lines
