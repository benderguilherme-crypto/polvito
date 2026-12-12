"""Contrôles déterministes des explications why/how : ce que le core sait trancher seul.

Les refus réels venaient de distinctions perdues entre les enquêteurs et la synthèse :
une réserve formulée en amont (chronologie, calcul non exécuté, hypothèse) disparaissait
de la réponse finale. Ce module :
- extrait les réserves des enquêteurs/explorateurs et leur donne un identifiant stable,
  transmis à la synthèse, qui doit dire où chacune est conservée (`reservations_carried`) ;
- contrôle, sur l'artefact relu, ce qui se vérifie sans modèle :
  réserve perdue ou inventée, raison historique appuyée sur un fichier apparu après la
  décision qu'elle explique, résultat déclaré exécuté sans commande identifiée de ce run
  (`basis`, `execution_ref`), citation exacte (`evidence[].literal`) absente des lignes
  citées. Ces décisions reposent sur des champs structurés et des références.
- signale au vérificateur, sans bloquer, ce qui exige de lire le sens : une phrase dont
  le vocabulaire évoque une exécution (négation ? conditionnel ? calcul théorique ?),
  un extrait en prose absent des lignes citées (bloquant seulement si la phrase le dit
  exact).

Une forme de champ que le core ne sait pas lire (citation sans emplacement reconnu,
`basis` en prose) donne une erreur de contrat explicite (CORE-CONTRACT-…), jamais un
constat de citation fausse ou d'exécution affirmée : les deux se corrigent différemment.

Les constats ont la forme exigée des vérificateurs (BLOCKING_FINDING_FIELDS). Ils sont
remis au vérificateur comme faits du core ; un « passed » qui les ignore est refusé.
Ils ne jugent pas le fond : qu'une citation soutienne vraiment une affirmation reste
au vérificateur. Aucun schéma ne garantit la vérité d'une réponse.
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterable, Mapping, Sequence

PRODUCER_ROLES = {"investigator", "explorer"}
SYNTHESIS_ROLES = {"causal_synthesizer", "how_synthesizer"}
RESERVED_FIELDS = ("hypotheses", "plausible_reasons", "unknowns", "historical_reasons")
QUALIFIERS = re.compile(
    r"\[(?:inferred|speculative|hypoth[eè]se|d[ée]duit)\]|non ex[ée]cut|not executed|"
    r"sans ex[ée]cution|hand[- ]comput|calcul(?:é|ée|ées|és)? (?:à la main|th[ée]orique)|"
    r"\bth[ée]orique|hypoth|probablement|\blikely\b|unverified|non v[ée]rifi|"
    r"n'appara[iî]t qu|only appears|postérieur|later than|after the decision|"
    r"chronolog", re.I)
MAX_RESERVATIONS = 30
KEEP_FIELDS = {"hypotheses", "plausible_reasons", "unknowns", "inferences", "gotchas",
               "proven_historical_reasons", "established_facts", "flow", "key_concepts",
               "contracts", "evidence", "summary", "conclusion"}
OBSERVED = re.compile(
    r"\b(?:observ[ée]e?s?|ex[ée]cut[ée]e?s?|test(?:s)? r[ée]ussis?|tests? passe(?:nt)?|"
    r"observed|executed|tests? pass(?:es|ed)?|was printed|a affich[ée]|s'affiche|"
    r"affiche(?:ra)?\s+[`'\"«]?-?\d|prints?\s+[`'\"]?-?\d)", re.I)
NEGATED = re.compile(
    r"non ex[ée]cut|pas (?:été )?ex[ée]cut|sans ex[ée]cution|not (?:been )?executed|"
    r"never executed|jamais ex[ée]cut|th[ée]oriqu|à la main|by hand|hand[- ]comput|"
    r"\bwould\b|devrait|d[ée]duit|deduc|calcul(?:é|ée)? en lisant|non observ|not observed|"
    r"n'a pas [ée]t[ée] observ|"
    # Négation sans « pas » : « aucune sortie n'a été observée », « rien n'a été exécuté ».
    r"\b(?:aucun\w*|rien|jamais|nulle?)\b[^.;]*\bn['’](?:a|ont|est|sont)\b|"
    r"\bn['’](?:a|ont|est|sont)\s+(?:jamais\s+)?(?:[ée]t[ée]\s+)?(?:observ|ex[ée]cut)|"
    r"\b(?:nothing|no output|none)\b[^.;]*\b(?:was|were|has been)\b", re.I)
_SHA = re.compile(r"\b[0-9a-f]{7,40}\b")
# Un point initial unique est admis (`.github/…`, `.potato/…`, essai
# du 13 oct.) ; `..` ne l'est jamais.
_PATH = re.compile(r"(?<![\w/.-])(\.?[\w][\w./-]*\.[A-Za-z]{1,5})(?::(\d+)(?:-(\d+))?)?")
# Paires d'accents graves prises dans l'ordre : un court extrait (`sum`) ne décale pas
# l'appariement (le texte entre deux extraits n'est jamais pris pour un extrait).
_QUOTED = re.compile(r"`([^`]*)`")
QUOTE_LENGTH = (4, 120)
# Bases déclarées d'un résultat (champ `basis`) qui n'affirment aucune exécution. Toute
# autre valeur (executed, observed, ran, measured…) affirme une exécution et doit
# nommer sa commande : liste fermée, une variante de vocabulaire ne contourne rien.
NOT_EXECUTED_BASES = {"computed_by_reading", "not_executed", "theoretical",
                      "calcul_theorique", "deduction", "deduced_from_code"}
EXECUTED_BASES = {"executed", "observed", "ran", "run", "measured", "tested", "test_run",
                  "command_output", "printed", "output"}
_REFERENCE = re.compile(r"(?:\.?[\w][\w./-]*\.[A-Za-z]{1,5}(?::\d+(?:\s*[-–]\s*\d+)?)?"
                        r"|[0-9a-f]{7,40})")
VERBATIM = re.compile(r"\bexactement\b|\bexacte?s?\b|\btels? quels?\b|\btelles? quelles?\b|\bverbatim\b|"
                      r"\btextuellement\b|\bà la lettre\b|\bliterally\b|\bexactly\b|"
                      r"\blitt[ée]ral\w*|\bliteral\b", re.I)


# --- Réserves amont -----------------------------------------------------------------

def _text(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False,
                                                            sort_keys=True)


def reservations(upstream: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Réserves des producteurs : champs réservés, ou élément explicitement qualifié.

    ``upstream`` : [{"task": id logique, "role": rôle, "result": dict}], dans un ordre
    stable ; les identifiants R1… en découlent."""

    found: list[dict[str, Any]] = []
    for item in upstream:
        result = item.get("result")
        if item.get("role") not in PRODUCER_ROLES or not isinstance(result, Mapping):
            continue
        for field in sorted(result):
            values = result[field] if isinstance(result[field], list) else []
            for index, value in enumerate(values):
                text = _text(value)
                if field in RESERVED_FIELDS or QUALIFIERS.search(text):
                    found.append({"id": f"R{len(found) + 1}", "task": item.get("task"),
                                  "field": field, "index": index, "text": text[:500]})
                if len(found) >= MAX_RESERVATIONS:
                    return found
    return found


# --- Constats ----------------------------------------------------------------------

# Champ vide d'un constat du core (réel, 29 oct., run fd3fb1aa : réponse sans
# `conclusion`) : le constat reste complet, sinon il rendait irrecevable la review
# qui le portait et fermait la réparation.
ABSENT = "(absent from the reviewed artifact)"


def _finding(code: str, statement: str, contested: str, reference: str, impact: str,
             resolution: str, *, blocking: bool = True) -> dict[str, Any]:
    def filled(value: str) -> str:
        return value[:400] if value.strip() else ABSENT

    return {"id": code, "source": "potato_core", "severity": "blocking" if blocking
            else "observation", "statement": statement, "obligation": statement,
            "contested": filled(contested), "reference": filled(reference),
            "impact": impact, "resolution": resolution}


# Encodages acceptés pour relire une source citée : l'UTF-8, puis le jeu Windows
# occidental (cp1252), courant dans les exports CSV. Un décodage strict seulement :
# un caractère remplacé (« Jos� ») fabriquerait un faux écart ou une fausse égalité.
SOURCE_ENCODINGS = ("utf-8", "cp1252")


def decoded_lines(raw: bytes) -> list[str] | None:
    """Lignes d'une source dans le premier encodage qui la décode sans perte, ou None."""

    for encoding in SOURCE_ENCODINGS:
        try:
            return raw.decode(encoding).splitlines()
        except UnicodeDecodeError:
            continue
    return None


def revision_reader(repository: str, base: str) -> tuple[Any, set[str]]:
    """``read_lines(path)`` : lignes d'un fichier à la révision ``base`` (None s'il est
    absent ou indécodable), et l'ensemble des fichiers lus dans un encodage inconnu."""

    import subprocess

    cache: dict[str, list[str] | None] = {}
    undecodable: set[str] = set()

    def read_lines(path: str) -> list[str] | None:
        if path not in cache:
            shown = subprocess.run(
                ["git", "--no-optional-locks", "-C", repository, "show", f"{base}:{path}"],
                capture_output=True, check=False, timeout=10)
            lines = None
            if shown.returncode == 0:
                lines = decoded_lines(shown.stdout)
                if lines is None:
                    # Encodage inconnu : rien n'est comparé, rien n'est deviné.
                    undecodable.add(path)
            cache[path] = lines
        return cache[path]

    return read_lines, undecodable


def undecodable_uncertainty(findings: list[dict[str, Any]],
                            undecodable: Sequence[str]) -> list[dict[str, Any]]:
    """Une citation d'un fichier qu'on ne sait pas décoder n'est ni vraie ni fausse :
    l'incertitude est signalée au vérificateur, jamais présentée comme une erreur."""

    if not undecodable:
        return findings
    kept = []
    for item in findings:
        reference = str(item.get("reference", ""))
        if any(re.search(rf"(?<![\w./-]){re.escape(path)}(?![\w./-])", reference)
               for path in undecodable):
            item = {**item, "severity": "observation",
                    "statement": "non vérifié (encodage du fichier inconnu) : "
                                 + str(item.get("statement", ""))}
        kept.append(item)
    kept.append(_finding(
        "CORE-SOURCE-ENCODING", "sources citées dans un encodage inconnu : citations "
        "non comparées", ", ".join(undecodable), ", ".join(undecodable),
        "le core n'a pas pu relire ces fichiers ; leurs citations restent à vérifier",
        "le vérificateur juge ces citations sur pièces", blocking=False))
    return kept


def checks_not_run(error: BaseException) -> dict[str, Any]:
    """Constat d'un contrôle déterministe qui n'a pas pu tourner (panne technique)."""

    return _finding(
        "CORE-CHECKS-NOT-RUN", "contrôles déterministes du core non exécutés (erreur "
        f"technique {type(error).__name__})", str(error)[:200], "core Potato",
        "aucune citation n'a été comparée : ce n'est pas un constat sur le livrable ; le "
        "run ne peut pas être approuvé", "relancer après correction de la panne",
        blocking=False)


_LOCATED = re.compile(r"^([A-Za-z_][\w.]*?)\[([^\]]+)\]$")


def _kept_in(value: Any, result: Mapping[str, Any] | None = None) -> list[str]:
    """Champ(s) qui gardent une réserve : un nom, une liste, ou « a, b » / « a; b ».

    Une place précise (« unknowns[U1] », « unknowns[2] », « tradeoffs.gotchas ») compte
    pour son champ, à condition que l'élément cité existe dans la réponse ; sinon elle
    ne garde rien (réel, 28 oct. : réserves gardées dans « unknowns[U1] » refusées)."""

    items = value if isinstance(value, list) else re.split(r"[,;]", str(value or ""))
    fields = []
    for item in (str(item).strip() for item in items):
        if not item:
            continue
        located = _LOCATED.match(item)
        if located and result is not None:
            field, reference = located.group(1).rsplit(".", 1)[-1], located.group(2).strip()
            values = result.get(located.group(1).split(".", 1)[0])
            if located.group(1) == field and not _cited(values, reference):
                fields.append(item)  # élément introuvable : la réserve n'est pas gardée
                continue
            item = field
        elif "." in item and "[" not in item:
            item = item.rsplit(".", 1)[-1]
        fields.append(item)
    return fields


def _cited(values: Any, reference: str) -> bool:
    if not isinstance(values, list):
        return False
    if reference.isdigit():
        return int(reference) < len(values)
    return any(isinstance(entry, Mapping) and str(entry.get("id")) == reference
               for entry in values)


def lost_reservations(result: Mapping[str, Any], expected: Sequence[Mapping[str, Any]]
                      ) -> list[dict[str, Any]]:
    carried = result.get("reservations_carried")
    entries = [entry for entry in carried if isinstance(entry, Mapping)] \
        if isinstance(carried, list) else []
    by_id = {str(entry.get("id")): entry for entry in entries}
    known = {item["id"] for item in expected}
    findings = []
    for item in expected:
        entry = by_id.get(item["id"])
        destinations = _kept_in((entry or {}).get("kept_in"), result)
        rejected = destinations == ["rejected"] and str((entry or {}).get("reason") or "").strip()
        # Une hypothèse ou une inconnue ne se « conserve » pas en devenant un fait.
        promoted = (item["field"] in {"hypotheses", "plausible_reasons", "unknowns"}
                    and {"established_facts", "proven_historical_reasons"} & set(destinations))
        kept = bool(destinations) and all(field in KEEP_FIELDS for field in destinations)
        if entry is None or promoted or not (kept or rejected):
            findings.append(_finding(
                f"CORE-RESERVATION-{item['id']}",
                f"Réserve amont {item['id']} ({item['task']}.{item['field']}) perdue par la "
                "synthèse", item["text"], f"upstream {item['task']}.{item['field']}"
                f"[{item['index']}]", "une réserve des enquêteurs disparaît de la réponse",
                "conserver la réserve dans un champ de la réponse (kept_in) ou la rejeter "
                "avec une raison et une source (kept_in: rejected)"))
    for identifier in sorted(set(by_id) - known):
        findings.append(_finding(
            f"CORE-RESERVATION-UNKNOWN-{identifier}", f"Réserve inconnue {identifier} citée",
            identifier, "upstream_reservations", "un identifiant inventé ne prouve rien",
            "ne citer que les identifiants transmis"))
    return findings


def _items(result: Mapping[str, Any], fields: Iterable[str]) -> list[tuple[str, int, Any]]:
    out = []
    for field in fields:
        values = result.get(field)
        for index, value in enumerate(values if isinstance(values, list) else []):
            out.append((field, index, value))
    return out


def _when(value: str):
    from datetime import datetime, timezone

    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def anachronisms(result: Mapping[str, Any], sources: Mapping[str, Any] | None
                 ) -> list[dict[str, Any]]:
    """Raison d'une décision appuyée sur un fichier apparu après cette décision."""

    if not isinstance(sources, Mapping):
        return []
    timeline = sources.get("file_timeline") or {}
    dates = {str(item.get("sha")): str(item.get("date")) for item in sources.get("commits", [])
             if isinstance(item, Mapping)}
    for entry in timeline.values():
        if isinstance(entry, Mapping) and entry.get("added_sha"):
            dates.setdefault(str(entry["added_sha"]), str(entry.get("added_date")))
    findings = []
    for field, index, value in _items(result, ("proven_historical_reasons",
                                               "plausible_reasons")):
        text = _text(value)
        explains = value.get("explains_commit") if isinstance(value, Mapping) else None
        cited = [str(explains)] if explains else _SHA.findall(text)
        decisions = sorted((_when(dates[sha]), sha) for sha in
                           (next((full for full in dates if full.startswith(ref)), None)
                            for ref in cited) if sha and _when(dates[sha]))
        if not decisions:
            continue
        decision_date, decision = decisions[0]
        for path, _first, _last in _PATH.findall(text):
            entry = timeline.get(path)
            if not isinstance(entry, Mapping) or not entry.get("added_date"):
                continue
            added = _when(str(entry["added_date"]))
            if added and added > decision_date:
                findings.append(_finding(
                    f"CORE-CHRONOLOGY-{field}-{index}",
                    f"{field}[{index}] explique la décision {decision[:10]} "
                    f"({decision_date.date()}) par {path}, apparu plus tard "
                    f"({str(entry['added_date'])[:10]}, commit "
                    f"{str(entry.get('added_sha'))[:10]})", text,
                    f"project_sources.file_timeline[{path}]",
                    "une source postérieure peut expliquer le fonctionnement actuel, pas la "
                    "motivation d'une décision antérieure",
                    "retirer cette raison, ou la présenter comme explication du "
                    "fonctionnement actuel, sans lui attribuer la motivation d'origine"))
                break
    return findings


def _walk(value: Any, where: str) -> Iterable[tuple[str, str]]:
    if isinstance(value, str):
        yield where, value
    elif isinstance(value, Mapping):
        for key in sorted(value):
            yield from _walk(value[key], f"{where}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _walk(item, f"{where}[{index}]")


def _records(value: Any, where: str) -> Iterable[tuple[str, Mapping[str, Any]]]:
    """Chaque objet de la réponse, avec son emplacement (champs structurés)."""

    if isinstance(value, Mapping):
        yield where, value
        for key in sorted(value):
            yield from _records(value[key], f"{where}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _records(item, f"{where}[{index}]")


def _refs(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, list):
        return [str(item) for item in value if isinstance(item, str) and item.strip()]
    return []


def execution_claims(result: Mapping[str, Any], executions: Any) -> list[dict[str, Any]]:
    """Résultats présentés comme exécutés : la preuve est une référence, pas un mot.

    ``executions`` : identifiants des vérifications de commande de ce run (un entier
    reste accepté : nombre de commandes, sans identifiants connus).

    Bloquant (déterministe) : un objet qui déclare ``basis`` exécuté/observé, ou une
    ``execution_ref`` qui ne nomme aucune commande réellement exécutée dans ce run.
    Indice seulement : une phrase dont le vocabulaire évoque une exécution, hors de tout
    objet qui déclare sa base. Négations, conditionnels et calculs théoriques se
    jugent au sens, dans n'importe quelle langue : le vérificateur tranche, le core ne
    devine pas à partir d'une liste de mots.
    """

    known = set(executions) if not isinstance(executions, int) else set()
    count = executions if isinstance(executions, int) else len(known)
    findings: list[dict[str, Any]] = []
    for where, record in _records(result, "artifact"):
        status = basis_status(record.get("basis"))
        refs = _refs(record.get("execution_ref"))
        unknown = [ref for ref in refs if ref not in known]
        if status == "unrecognized" and not refs:
            findings.append(_finding(
                f"CORE-CONTRACT-BASIS-{len(findings) + 1}",
                f"{where}.basis : valeur non reconnue (ni exécution, ni calcul théorique, ni "
                "liste de références) — erreur de contrat, pas un constat d'exécution",
                _text(record)[:400], "contrat : basis ∈ computed_by_reading | executed (+ "
                "execution_ref) | liste de références chemin:ligne / commit",
                "le core ne peut pas dire si cet objet affirme une exécution",
                "mettre basis: \"computed_by_reading\" pour une valeur obtenue en lisant, "
                "\"executed\" avec execution_ref pour une commande de ce run ; une "
                "justification en prose va dans un autre champ (grounds)"))
            continue
        if (status == "executed" and not refs) or unknown:
            findings.append(_finding(
                f"CORE-EXECUTION-REF-{len(findings) + 1}",
                f"{where} déclare un résultat exécuté sans commande identifiée de ce run"
                + (f" (référence inconnue : {', '.join(unknown)[:120]})" if unknown else ""),
                _text(record)[:400],
                "run verifications: " + (", ".join(sorted(known))[:300] if known else
                                         "aucune commande exécutée (lecture seule)"),
                "une exécution affirmée doit nommer la commande qui l'a produite",
                "citer en execution_ref l'identifiant d'une vérification de commande de ce "
                "run, ou présenter la valeur comme calcul théorique, non exécuté "
                "(basis: computed_by_reading)"))
    if count:
        return findings
    hints = 0
    for field in sorted(result):
        if field in {"reservations_carried", "sources_consulted", "unknowns"}:
            continue
        # Même sous une base déclarée « théorique » : l'indice reste remis au
        # vérificateur (une base ne masque pas ce que dit le texte).
        for where, text in _walk(result[field], f"artifact.{field}"):
            if where.endswith((".basis", ".execution_ref")) or ".execution_ref[" in where:
                continue  # déclaration structurée : jugée ci-dessus
            for sentence in re.split(r"(?<=[.;!?])\s+", text):
                if OBSERVED.search(sentence) and not NEGATED.search(sentence):
                    hints += 1
                    findings.append(_finding(
                        f"CORE-EXECUTION-WORDING-{hints}",
                        f"{where.removeprefix('artifact.')} : formulation à juger — "
                        "affirme-t-elle un résultat exécuté ou observé ? Aucune commande "
                        "n'a été exécutée dans ce run", sentence,
                        "run verifications: aucune commande exécutée (analyse en lecture "
                        "seule)",
                        "si c'est une affirmation d'exécution, elle est fausse ; si c'est "
                        "une négation, un conditionnel ou un calcul théorique, rien à "
                        "reprocher",
                        "le vérificateur juge le sens : bloquant s'il s'agit d'une "
                        "affirmation d'exécution, sinon aucun constat",
                        blocking=False))
                    break
    return findings


def basis_status(raw: Any) -> str | None:
    """Lecture unique de `basis` : None (absent), « not_executed », « executed »,
    « references » (liste de chemin:ligne / commits, sens du contrat why) ou
    « unrecognized » (forme que le core ne sait pas lire)."""

    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    if isinstance(raw, list):
        return "references" if all(isinstance(item, str) for item in raw) else "unrecognized"
    if not isinstance(raw, str):
        return "unrecognized"
    import unicodedata

    word = "".join(char for char in unicodedata.normalize("NFKD", raw.lower())
                   if not unicodedata.combining(char))
    word = " ".join(word.split()).replace(" ", "_")
    if word in NOT_EXECUTED_BASES:
        return "not_executed"
    if word in EXECUTED_BASES:
        return "executed"
    tokens = [token for token in re.split(r"[,;]\s*|\s+(?![-–])", raw.strip()) if token]
    if tokens and all(_REFERENCE.fullmatch(token.strip("`()")) for token in tokens):
        return "references"
    return "unrecognized"


def _locations(text: str) -> list[tuple[str, int, int]]:
    return [(path, int(first), int(last or first)) for path, first, last
            in _PATH.findall(text) if first]


def citation_locations(item: Mapping[str, Any]
                       ) -> tuple[list[tuple[str, int, int]], str | None]:
    """Point commun de lecture d'une citation structurée : (emplacements, None), ou
    ([], raison) si sa forme n'est pas comprise — erreur de contrat, jamais une citation
    démontrée fausse.

    Formes relevées dans les sorties réelles des contrats actuels :
    `location` ou `anchor` (« path:4-5 », ou une liste de telles chaînes) ;
    `path` + `lines`/`line` (« 4-5 », 4, [4, 5]) ; `path` seul écrit « path:4-5 »."""

    found: list[tuple[str, int, int]] = []
    unreadable: list[str] = []
    for key in ("location", "anchor"):
        value = item.get(key)
        for text in ([value] if isinstance(value, str) else
                     value if isinstance(value, list) else []):
            located = _locations(str(text))
            found += located
            if not located and str(text).strip():
                unreadable.append(f"{key}={str(text)[:60]!r}")
    path = item.get("path")
    if isinstance(path, str) and path.strip():
        lines = item.get("lines", item.get("line"))
        if lines is None:
            located = _locations(path)
            found += located
            if not located:
                unreadable.append(f"path={path[:60]!r} sans lignes")
        elif isinstance(lines, bool):
            unreadable.append(f"lines={lines!r}")
        elif isinstance(lines, int):
            found.append((path.strip(), lines, lines))
        elif isinstance(lines, list) and lines and all(
                isinstance(n, int) and not isinstance(n, bool) for n in lines):
            found.append((path.strip(), min(lines), max(lines)))
        elif isinstance(lines, str) and re.fullmatch(
                r"\s*\d+(?:\s*[-–]\s*\d+)?(?:\s*,\s*\d+(?:\s*[-–]\s*\d+)?)*\s*", lines):
            for first, last in re.findall(r"(\d+)(?:\s*[-–]\s*(\d+))?", lines):
                found.append((path.strip(), int(first), int(last or first)))
        else:
            unreadable.append(f"lines={str(lines)[:40]!r}")
    if found:
        return found, None
    keys = ", ".join(sorted(key for key in item if key != "literal")) or "aucun champ"
    return [], "; ".join(unreadable) or f"aucun emplacement ({keys})"


def _block_found(literal: str, lines: list[str], first: int, last: int) -> bool:
    """Lignes du littéral, contiguës, dans la plage citée (indentation de tête libre)."""

    wanted = [line.strip() for line in literal.strip("\n").splitlines()]
    if not wanted:
        return False
    window = [line.strip() for line in lines[max(0, first - 2):last + 1]]
    return any(window[start:start + len(wanted)] == wanted
               for start in range(0, len(window) - len(wanted) + 1))


def literal_mismatches(result: Mapping[str, Any], read_lines: Any) -> list[dict[str, Any]]:
    """`evidence[].literal` est une citation exacte par contrat : elle doit figurer telle
    quelle aux lignes de sa `location`. Contrôle structurel, sans mot déclencheur."""

    findings = []
    evidence = result.get("evidence")
    for index, item in enumerate(evidence if isinstance(evidence, list) else []):
        if not isinstance(item, Mapping) or not isinstance(item.get("literal"), str):
            continue
        literal = item["literal"]
        cited, problem = citation_locations(item)
        if problem:
            findings.append(_finding(
                f"CORE-CONTRACT-CITATION-{index}", f"evidence[{index}] : forme de citation "
                f"non reconnue ({problem}) — erreur de contrat ; le littéral n'a pas été "
                "comparé, ce n'est pas un constat de citation fausse", literal,
                "contrat : location « chemin:première-dernière » (ou path + lines)",
                "une citation exacte dont l'emplacement ne se lit pas ne peut pas être "
                "contrôlée", "donner location: \"chemin:ligne-ligne\" d'un fichier de la "
                "révision"))
            continue
        readable = [(path, first, last, read_lines(path)) for path, first, last in cited]
        readable = [entry for entry in readable if entry[3] is not None]
        if not readable:
            findings.append(_finding(
                f"CORE-LITERAL-{index}", f"evidence[{index}].literal cite un fichier absent "
                "de la révision analysée", literal,
                ", ".join(f"{path}:{first}-{last}" for path, first, last in cited),
                "une citation exacte d'un fichier qui n'existe pas à cette révision ne cite "
                "rien", "citer path:ligne d'un fichier de la révision"))
            continue
        if not any(_block_found(literal, lines, first, last)
                   for _path, first, last, lines in readable):
            findings.append(_finding(
                f"CORE-LITERAL-{index}", f"evidence[{index}].literal ne figure pas tel quel "
                "aux lignes citées", literal,
                ", ".join(f"{path}:{first}-{last}" for path, first, last in cited),
                "une citation exacte qui diffère de la source attribue au code un texte "
                "qu'il ne contient pas", "recopier les lignes citées sans les abréger, ou "
                "sortir l'expression des citations exactes"))
    return findings


def quote_mismatches(result: Mapping[str, Any], read_lines: Any) -> list[dict[str, Any]]:
    """Extrait `cité` dans la prose, absent des lignes citées.

    Bloquant seulement quand la phrase qui le contient le présente comme exact (élision
    comprise) ; sinon simple observation pour le vérificateur. Un emplacement écrit
    entre accents graves (`checkout.py:5`) n'est pas un extrait.
    ``read_lines(path)`` rend les lignes du fichier à la révision, ou None."""

    findings = []
    for where, text in _walk(result, "artifact"):
        if re.search(r"\.evidence\[\d+\]\.literal$", where):
            continue  # citation structurée : literal_mismatches
        paths = _locations(text)
        if not paths:
            continue
        sentences = re.split(r"(?<=[.;!?])\s+", text)
        for position, sentence in enumerate(sentences):
            # « exact » dit dans la phrase de l'extrait ou juste avant (« Code exact : »).
            claimed = bool(VERBATIM.search(sentence)) or (
                position > 0 and bool(VERBATIM.search(sentences[position - 1])))
            for quote in _QUOTED.findall(sentence):
                if not QUOTE_LENGTH[0] <= len(quote) <= QUOTE_LENGTH[1] \
                        or _PATH.fullmatch(quote.strip()):
                    continue
                wanted = " ".join(quote.split())
                seen = False
                for path, first, last in paths:
                    lines = read_lines(path)
                    if lines is None:
                        continue
                    window = " ".join(" ".join(lines[max(0, first - 2):last + 1]).split())
                    seen = seen or wanted in window
                if not seen and any(read_lines(path) is not None for path, _, _ in paths):
                    findings.append(_finding(
                        f"CORE-QUOTE-{len(findings) + 1}",
                        f"{where.removeprefix('artifact.')} cite `{quote}` absent des lignes "
                        "citées", sentence,
                        ", ".join(f"{path}:{first}-{last}" for path, first, last in paths),
                        "un extrait qui ne figure pas dans la source ne la cite pas",
                        "citer le code tel qu'écrit, ou présenter l'expression comme une "
                        "simplification",
                        blocking=claimed))
    return findings[:10]


def core_findings(result: Mapping[str, Any], *, expected: Sequence[Mapping[str, Any]],
                  sources: Mapping[str, Any] | None, executions: Any,
                  read_lines: Any = None) -> list[dict[str, Any]]:
    findings = [*lost_reservations(result, expected), *anachronisms(result, sources),
                *execution_claims(result, executions)]
    if read_lines is not None:
        findings += literal_mismatches(result, read_lines) + quote_mismatches(result,
                                                                              read_lines)
    return findings


def output_format_findings(result: Mapping[str, Any], request: str | None
                           ) -> list[dict[str, Any]]:
    """Format de réponse exigé par la demande (objet JSON aux clés nommées) : la conclusion
    doit le porter. Juste sur le fond mais hors format ne remplit pas le contrat."""

    import output_contract

    contract = output_contract.required_json(request)
    if contract is None:
        return []
    if output_contract.answer_object(contract, result) is not None:
        return []
    if output_contract.at_top_level(request, contract):
        # Le contrat du livrable porte les clés demandées : elles sont dues à la racine.
        absent = [key for key in contract["keys"] if key not in result]
        return [_finding(
            "CORE-OUTPUT-FORMAT", output_contract.describe(contract, top_level=True),
            json.dumps({key: result.get(key) for key in contract["keys"]},
                       ensure_ascii=False, default=str)[:600],
            "(racine de la réponse)",
            "Réponse hors du format exigé par la demande (clés absentes à la racine : "
            + ", ".join(absent) + ").",
            "Put every required key at the top level of the answer, never in `conclusion`.")]
    answer = result.get("conclusion")
    absent = output_contract.missing(contract, answer)
    problem = ("aucun objet JSON" if absent is None
               else "clés absentes : " + ", ".join(absent))
    return [_finding(
        "CORE-OUTPUT-FORMAT", output_contract.describe(contract), str(answer or ""),
        "conclusion", f"Réponse hors du format exigé par la demande ({problem}).",
        "Put the required JSON object in `conclusion`, with every required key.")]


def merge_into_review(payload: dict[str, Any], findings: Sequence[Mapping[str, Any]]
                      ) -> bool:
    """Ajoute les constats du core à la review ; True si un « passed » est renversé."""

    current = payload.get("findings")
    current = current if isinstance(current, list) else []
    present = {str(item.get("id")) for item in current if isinstance(item, Mapping)}
    payload["findings"] = [*current, *[dict(item) for item in findings
                                       if str(item["id"]) not in present]]
    blocking = any(item["severity"] == "blocking" for item in findings)
    if blocking and payload.get("verdict") == "passed":
        payload["verdict"] = "failed"
        return True
    return False
