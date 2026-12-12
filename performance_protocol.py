"""Protocole de mesure de performance : contrat figé, intégrité, décision.

Un protocole dit ce qui est mesuré et comment, avant toute mesure :
- la commande de mesure (code exécuté : toujours confinée, jamais avant un « oui ») ;
- la métrique (lue dans la sortie par un motif, ou durée du processus) et son sens ;
- les fichiers figés (script de mesure, données, tests) : hors du périmètre d'écriture,
  contrôlés par empreinte dans chaque environnement mesuré ;
- répétitions, échauffement, délai par mesure, seuil d'annonce d'un gain ;
- des contrôles fonctionnels optionnels, en plus de la vérification officielle.

Source : `.potato/performance.json` commité (acte d'opérateur, comme la vérification),
ou une proposition de modèle affichée puis acceptée (programmes restreints à
l'outillage déclaré par la vérification officielle).

Ce qui classe les variantes est toujours la durée officielle (TIMING) : temps mural
pris par Potato autour du processus confiné, du lancement à la fin observée. Une
valeur imprimée par le programme (`metric.source` = « output ») est relevée comme
« déclarée par le programme » : non vérifiée, jamais utilisée pour classer ; son
absence rend seulement la mesure illisible (le script figé n'a pas fini son travail).

La décision compare des médianes mesurées en alternance (référence, variante,
référence…) : un gain n'est annoncé que s'il dépasse le seuil ET si les deux séries ne
se recouvrent pas. Recouvrement ou bruit supérieur au seuil : non concluant. Le seuil
et le protocole ne changent jamais après le « oui ».
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import statistics
import subprocess
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, Sequence

PROTOCOL_PATH = ".potato/performance.json"
VERSION = "potato-performance-1"
KEYS = frozenset({"version", "command", "metric", "frozen_paths", "repetitions", "warmup",
                  "timeout_seconds", "threshold_percent", "checks", "description"})
METRIC_KEYS = frozenset({"name", "source", "pattern", "direction", "unit"})
DEFAULTS = {"repetitions": 5, "warmup": 1, "timeout_seconds": 120, "threshold_percent": 10}
LIMITS = {"repetitions": (3, 15), "warmup": (0, 3), "timeout_seconds": (1, 600),
          "threshold_percent": (1, 90)}
MAX_CHECKS = 4

# Protocole de chronométrage officiel. Une décision ou une série qui ne le porte pas
# vient d'un protocole antérieur (valeur éventuellement lue dans la sortie) : elle ne se
# compare pas aux nouvelles mesures ; une nouvelle référence est toujours remesurée.
TIMING = "potato-supervisor-wall-1"
OFFICIAL_UNIT = "s"
RANKING_DIRECTION = "lower"
TIMING_LINES = (
    "  chronométrage officiel (classement) : temps mural pris par Potato, hors du "
    "processus mesuré, du lancement de la commande à sa fin observée — confinement, "
    "démarrage de l'interpréteur, imports et sortie compris ; même protocole pour "
    "référence et variantes ; une valeur imprimée par le programme ne le remplace jamais",
    "  conditions : espace de fichiers neuf à chaque mesure ; caches du système (fichiers, "
    "disque, processeur) non vidés — mesure « tiède », jamais présentée comme à froid",
)

IMPROVEMENT, NO_GAIN, INCONCLUSIVE = "improvement", "no_gain", "inconclusive"
IMPOSSIBLE, INCORRECT, TAMPERED = "measurement_impossible", "incorrect", "protocol_tampered"
STATUS_LABELS = {
    IMPROVEMENT: "amélioration mesurée selon le protocole",
    NO_GAIN: "aucun gain",
    INCONCLUSIVE: "non concluant (mesures qui se recouvrent ou bruit supérieur au seuil)",
    IMPOSSIBLE: "mesure impossible (échec, délai dépassé ou sortie illisible)",
    INCORRECT: "variante fonctionnellement incorrecte",
    TAMPERED: "protocole modifié : fichiers figés différents de la référence",
}


class ProtocolRefused(ValueError):
    pass


# --- lecture et validation -----------------------------------------------------------

def _git(workspace: Path, *arguments: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "--no-optional-locks", "-C", str(workspace), *arguments],
                          capture_output=True, check=False)


def base_files(workspace: str | Path, base_commit: str) -> list[str]:
    listed = _git(Path(workspace), "ls-tree", "-r", "--name-only", base_commit)
    return [line for line in listed.stdout.decode().splitlines() if line]


def load_declared(workspace: str | Path, base_commit: str) -> dict[str, Any] | None:
    """Protocole déclaré, lu dans le commit de base (une copie de travail ne compte pas)."""

    shown = _git(Path(workspace), "show", f"{base_commit}:{PROTOCOL_PATH}")
    if shown.returncode != 0:
        return None
    try:
        raw = json.loads(shown.stdout)
    except json.JSONDecodeError as error:
        raise ProtocolRefused(f"{PROTOCOL_PATH} : JSON invalide ({error})") from None
    if not isinstance(raw, dict):
        raise ProtocolRefused(f"{PROTOCOL_PATH} : un objet JSON est attendu")
    return raw


def _matches(path: str, patterns: Sequence[str]) -> bool:
    from workspace import _path_is_allowed

    return _path_is_allowed(path, patterns)


def _argv(value: Any, label: str, reasons: list[str]) -> list[str] | None:
    if (not isinstance(value, list) or not 1 <= len(value) <= 32
            or not all(isinstance(part, str) and 0 < len(part) <= 1000 for part in value)):
        reasons.append(f"{label} : liste d'arguments attendue (sans shell)")
        return None
    return list(value)


def validate(raw: Any, *, files: Sequence[str], recipes: Sequence[Mapping[str, Any]],
             proposed: bool) -> tuple[dict[str, Any] | None, list[str]]:
    """(protocole normalisé, raisons). ``proposed`` : venu d'un modèle — ses programmes
    sont restreints à l'outillage des recettes officielles."""

    from autonomous import FORBIDDEN_PROGRAMS, _program, allowed_programs
    from session_store import contains_secret

    reasons: list[str] = []
    if not isinstance(raw, Mapping):
        return None, ["protocole illisible (objet JSON attendu)"]
    unknown = sorted(set(raw) - KEYS)
    if unknown:
        reasons.append(f"clés inconnues : {', '.join(unknown)}")
    if not proposed and raw.get("version") != VERSION:
        reasons.append(f"version attendue : {VERSION}")
    programs = allowed_programs(recipes)
    commands: list[tuple[str, list[str]]] = []
    command = _argv(raw.get("command"), "command", reasons)
    if command:
        commands.append(("command", command))
    checks: list[list[str]] = []
    raw_checks = raw.get("checks", [])
    if not isinstance(raw_checks, list) or len(raw_checks) > MAX_CHECKS:
        reasons.append(f"checks : au plus {MAX_CHECKS} commandes")
        raw_checks = []
    for index, item in enumerate(raw_checks, 1):
        argv = _argv(item, f"checks[{index}]", reasons)
        if argv:
            checks.append(argv)
            commands.append((f"checks[{index}]", argv))
    for label, argv in commands:
        if _program(argv) in FORBIDDEN_PROGRAMS:
            reasons.append(f"{label} : programme « {argv[0]} » interdit")
        elif proposed and argv[0] not in programs:
            reasons.append(f"{label} : programme « {argv[0]} » hors de l'outillage déclaré "
                           f"({', '.join(sorted(programs)) or 'aucun'})")
        elif proposed and (len(argv) < 2 or argv[1].removeprefix("./") not in files
                           or any(part.startswith("-") for part in argv[1:])):
            # Proposée par un modèle : elle exécute un fichier du dépôt (figé, relu par
            # l'utilisateur), jamais du code écrit dans la commande elle-même.
            reasons.append(f"{label} : une commande proposée a la forme [programme, fichier "
                           "du dépôt, arguments sans option] — jamais de code en ligne ni "
                           "d'option (-c, -m, --eval=…)")
        if contains_secret(" ".join(argv)):
            reasons.append(f"{label} : contient une valeur sensible")
    metric = raw.get("metric")
    normalized_metric: dict[str, Any] = {}
    if not isinstance(metric, Mapping) or set(metric) - METRIC_KEYS:
        reasons.append("metric : objet {name, source, pattern?, direction, unit?} attendu")
    else:
        name = metric.get("name")
        source = metric.get("source")
        direction = metric.get("direction")
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,40}", name):
            reasons.append("metric.name : identifiant court attendu")
        if source not in {"output", "elapsed"}:
            reasons.append("metric.source : « output » (motif dans la sortie) ou "
                           "« elapsed » (durée du processus)")
        if direction not in {"lower", "higher"}:
            reasons.append("metric.direction : « lower » ou « higher » (sens d'amélioration)")
        pattern = metric.get("pattern")
        if source == "output":
            try:
                compiled = re.compile(str(pattern)) if isinstance(pattern, str) else None
            except re.error:
                compiled = None
            if compiled is None or compiled.groups != 1 or len(str(pattern)) > 200:
                reasons.append("metric.pattern : expression régulière à un seul groupe "
                               "capturant le nombre")
        normalized_metric = {"name": name, "source": source, "direction": direction,
                             "unit": str(metric.get("unit") or "")[:20],
                             **({"pattern": pattern} if source == "output" else {})}
    numbers: dict[str, int] = {}
    for key, (low, high) in LIMITS.items():
        value = raw.get(key, DEFAULTS[key])
        if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
            reasons.append(f"{key} : entier de {low} à {high}")
        else:
            numbers[key] = value
    frozen = raw.get("frozen_paths")
    if (not isinstance(frozen, list) or not frozen
            or not all(isinstance(item, str) and item.strip() for item in frozen)):
        reasons.append("frozen_paths : liste non vide des fichiers du protocole (script, "
                       "données, tests)")
        frozen = []
    frozen = [item.strip().removeprefix("./") for item in frozen]
    for pattern in frozen:
        if PurePosixPath(pattern).is_absolute() or ".." in PurePosixPath(pattern).parts:
            reasons.append(f"frozen_paths : chemin hors du dépôt refusé ({pattern})")
        elif not any(_matches(path, [pattern]) for path in files):
            reasons.append(f"frozen_paths : « {pattern} » ne désigne aucun fichier de la base")
    # Un fichier du dépôt nommé par une commande en fait partie : il est figé aussi.
    for _label, argv in commands:
        for part in argv[1:]:
            candidate = part.removeprefix("./")
            if candidate in files and not _matches(candidate, frozen):
                frozen.append(candidate)
    if reasons:
        return None, reasons
    protocol = {"version": VERSION, "command": command, "metric": normalized_metric,
                "frozen_paths": sorted(dict.fromkeys(frozen)), "checks": checks,
                "description": " ".join(str(raw.get("description") or "").split())[:300],
                **numbers}
    return protocol, []


# --- intégrité ---------------------------------------------------------------------

def frozen_files(files: Sequence[str], protocol: Mapping[str, Any]) -> list[str]:
    return sorted(path for path in files if _matches(path, protocol["frozen_paths"]))


def file_hashes_at(workspace: str | Path, base_commit: str, protocol: Mapping[str, Any]
                   ) -> dict[str, str]:
    hashes = {}
    for path in frozen_files(base_files(workspace, base_commit), protocol):
        blob = _git(Path(workspace), "show", f"{base_commit}:{path}")
        hashes[path] = hashlib.sha256(blob.stdout).hexdigest()
    return hashes


def tree_hashes(root: str | Path, protocol: Mapping[str, Any]) -> dict[str, str]:
    """Empreintes des fichiers figés tels qu'ils sont dans un environnement mesuré."""

    root = Path(root)
    found = {}
    for path in sorted(item for item in root.rglob("*") if item.is_file()
                       and ".git" not in item.relative_to(root).parts):
        relative = path.relative_to(root).as_posix()
        if _matches(relative, protocol["frozen_paths"]):
            found[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    return found


def digest(protocol: Mapping[str, Any], hashes: Mapping[str, str]) -> str:
    material = {"protocol": dict(protocol), "files": dict(sorted(hashes.items()))}
    return hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()


# --- mesures -----------------------------------------------------------------------

def _finite(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) \
        and math.isfinite(value) else None


def self_reported(protocol: Mapping[str, Any], output: str) -> float | None:
    """Valeur imprimée par le programme (métrique « output ») : déclarée, non vérifiée."""

    metric = protocol["metric"]
    if metric["source"] != "output":
        return None
    found = re.findall(str(metric["pattern"]), output or "")
    try:
        return _finite(float(found[-1])) if found else None
    except (TypeError, ValueError):
        return None


def reading(protocol: Mapping[str, Any], output: str, elapsed: float | None
            ) -> tuple[float | None, float | None, str | None]:
    """(durée officielle, valeur déclarée, raison d'échec). La durée officielle est
    celle du superviseur ; une métrique « output » absente de la sortie rend la mesure
    illisible, sans jamais fournir la valeur qui classe."""

    official = _finite(elapsed)
    reported = self_reported(protocol, output)
    if official is None:
        return None, reported, "unreadable_output"
    if protocol["metric"]["source"] == "output" and reported is None:
        return None, None, "unreadable_output"
    return official, reported, None


def summary(samples: Sequence[float]) -> dict[str, Any]:
    if not samples:
        return {"count": 0}
    median = statistics.median(samples)
    spread = (max(samples) - min(samples)) / abs(median) * 100 if median else None
    return {"count": len(samples), "median": median, "min": min(samples),
            "max": max(samples), "spread_percent": spread}


def decide(reference: Sequence[float], candidate: Sequence[float],
           protocol: Mapping[str, Any]) -> dict[str, Any]:
    """Issue d'une comparaison au protocole figé ; jamais un gain sur une mesure isolée."""

    expected = int(protocol["repetitions"])
    result: dict[str, Any] = {"reference": summary(reference), "candidate": summary(candidate),
                              "threshold_percent": protocol["threshold_percent"],
                              "direction": RANKING_DIRECTION, "timing": TIMING,
                              "unit": OFFICIAL_UNIT}
    if len(reference) < expected or len(candidate) < expected:
        return {**result, "status": IMPOSSIBLE, "gain_percent": None}
    ref, cand = statistics.median(reference), statistics.median(candidate)
    if ref == 0:
        return {**result, "status": IMPOSSIBLE, "gain_percent": None}
    lower = RANKING_DIRECTION == "lower"  # durée officielle : plus bas = mieux
    gain = ((ref - cand) if lower else (cand - ref)) / abs(ref) * 100
    separated = max(candidate) < min(reference) if lower else min(candidate) > max(reference)
    threshold = float(protocol["threshold_percent"])
    noise = max(result["reference"]["spread_percent"] or 0,
                result["candidate"]["spread_percent"] or 0)
    if gain >= threshold and separated:
        status = IMPROVEMENT
    elif gain >= threshold or noise > threshold:
        status = INCONCLUSIVE
    else:
        status = NO_GAIN
    return {**result, "status": status, "gain_percent": round(gain, 2),
            "separated": separated, "noise_percent": round(noise, 2)}


def measure_recipe(protocol: Mapping[str, Any], identifier: str) -> dict[str, Any]:
    return {"id": identifier, "command": list(protocol["command"]), "expect": "success",
            "required": True, "timeout_seconds": int(protocol["timeout_seconds"])}


def check_recipes(protocol: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Contrôles fonctionnels du protocole : recettes obligatoires, indépendantes de la
    métrique (une réponse fausse plus rapide reste fausse)."""

    return [{"id": f"perf-check-{index}", "command": list(argv), "expect": "success",
             "required": True, "timeout_seconds": int(protocol["timeout_seconds"])}
            for index, argv in enumerate(protocol.get("checks") or [], 1)]


def commands_per_comparison(protocol: Mapping[str, Any]) -> int:
    return 2 * (int(protocol["warmup"]) + int(protocol["repetitions"]))


def lines(protocol: Mapping[str, Any], *, base_commit: str | None = None,
          workspace: str | None = None, source: str = PROTOCOL_PATH) -> list[str]:
    """Contrat affiché avant le « oui »."""

    import shlex

    metric = protocol["metric"]
    sense = "plus bas = mieux" if metric["direction"] == "lower" else "plus haut = mieux"
    out = []
    if workspace or base_commit:
        out.append(f"Projet : {workspace or '-'} ; commit de départ : {base_commit or '-'}")
    out += [
        f"Protocole ({source}) : {protocol.get('description') or 'sans description'}",
        f"  commande de mesure : {shlex.join(protocol['command'])} (exécutée confinée)",
        *TIMING_LINES,
        (f"  valeur déclarée par le programme : {metric['name']}"
         f"{' en ' + metric['unit'] if metric.get('unit') else ''} — motif "
         f"{metric['pattern']!r} dans la sortie ({sense}) ; relevée, non vérifiée, jamais "
         "utilisée pour classer ; absente = mesure illisible"
         if metric["source"] == "output" else
         f"  métrique : {metric['name']} = durée officielle ci-dessus"),
        f"  données et fichiers figés : {', '.join(protocol['frozen_paths'])}",
        f"  répétitions : {protocol['repetitions']} (+{protocol['warmup']} d'échauffement "
        f"écartée(s)), en alternance référence/variante ; délai {protocol['timeout_seconds']} s "
        "par mesure",
        f"  seuil d'annonce : gain d'au moins {protocol['threshold_percent']} % sur la "
        "médiane de la durée officielle ET séries sans recouvrement ; sinon « aucun gain » "
        "ou « non concluant »",
    ]
    out.append("  contrôles fonctionnels : vérification officielle"
               + ("".join(f" + {shlex.join(argv)}" for argv in protocol.get("checks") or [])))
    return out
