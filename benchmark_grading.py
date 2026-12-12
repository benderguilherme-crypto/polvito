"""Grille v2 des cas qualitatifs : réponses exactes, jamais des mots-clés.

Chaque vérification compare un champ de la réponse JSON à une valeur figée
avant tout appel : choix énuméré, ensemble exact (lister toutes les options
échoue), séquence, table de résultats ou nombre dans un intervalle. La
réponse n'est réussie que si toutes les vérifications passent. Les grilles v1
(mots-clés) restent notées par leur ancien code, sans réinterprétation.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path
from typing import Any, Mapping

SCHEMA = "potato.rubric.v2"
# Le code de notation fait partie de l'identité de la grille : le modifier change
# l'identifiant, et le rejeu d'un ancien résultat le signale au lieu de le réinterpréter.
SOURCE_DIGEST = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
CHECK_KINDS = frozenset({"equals", "one_of", "set_equals", "pair_set_equals",
                         "sequence_equals", "map_equals", "number_range"})
_FENCE = re.compile(r"^```(?:json)?\s*\n(?P<body>.*)\n```$", re.DOTALL)
_MISSING = object()


def is_v2(rubric: Mapping[str, Any] | None) -> bool:
    return isinstance(rubric, Mapping) and rubric.get("schema") == SCHEMA


def parse_answer(text: str | None) -> tuple[dict[str, Any] | None, str | None]:
    """Un seul objet JSON, éventuellement dans un unique bloc ```json : rien d'autre."""
    if not text or not text.strip():
        return None, "missing_output"
    body = text.strip()
    fenced = _FENCE.match(body)
    if fenced:
        body = fenced.group("body").strip()
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return None, "invalid_json"
    if not isinstance(payload, dict):
        return None, "invalid_schema"
    return payload, None


def _lookup(payload: Mapping[str, Any], path: str) -> Any:
    value: Any = payload
    for part in path.split("."):
        if not isinstance(value, Mapping) or part not in value:
            return _MISSING
        value = value[part]
    return value


def _token(value: Any) -> str | None:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None or isinstance(value, (dict, list)):
        return None
    return str(value).strip().casefold()


def _tokens(value: Any) -> list[str] | None:
    if not isinstance(value, list):
        return None
    items = [_token(item) for item in value]
    return None if any(item is None for item in items) else items


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip().replace(",", "."))
        except ValueError:
            return None
    else:
        return None
    return number if math.isfinite(number) else None


def _pair(value: Any) -> tuple[str, ...] | None:
    if isinstance(value, str):
        parts = [item for item in re.split(r"[\s,|/-]+", value) if item]
    elif isinstance(value, list):
        parts = value
    else:
        return None
    tokens = [_token(item) for item in parts]
    if len(tokens) != 2 or None in tokens or tokens[0] == tokens[1]:
        return None
    return tuple(sorted(tokens))


def _passes(check: Mapping[str, Any], value: Any) -> bool:
    kind = check["kind"]
    if value is _MISSING:
        return False
    if kind == "equals":
        return _token(value) == _token(check["value"])
    if kind == "one_of":
        return _token(value) in {_token(item) for item in check["values"]}
    if kind == "set_equals":
        items = _tokens(value)
        return items is not None and len(items) == len(set(items)) and \
            set(items) == {_token(item) for item in check["value"]}
    if kind == "pair_set_equals":
        if not isinstance(value, list):
            return False
        pairs = [_pair(item) for item in value]
        return None not in pairs and len(pairs) == len(set(pairs)) and \
            set(pairs) == {_pair(item) for item in check["value"]}
    if kind == "sequence_equals":
        return _tokens(value) == [_token(item) for item in check["value"]]
    if kind == "map_equals":
        if not isinstance(value, Mapping):
            return False
        expected = {_token(key): item for key, item in check["value"].items()}
        given = {_token(key): item for key, item in value.items()}
        if set(given) != set(expected):
            return False
        for key, wanted in expected.items():
            allowed = wanted if isinstance(wanted, list) else [wanted]
            if _token(given[key]) not in {_token(item) for item in allowed}:
                return False
        return True
    if kind == "number_range":
        number = _number(value)
        return number is not None and check["min"] <= number <= check["max"]
    raise ValueError(f"unknown rubric check kind: {kind}")


def validate_rubric(rubric: Mapping[str, Any]) -> None:
    """Refuse une grille mal formée avant tout appel."""
    checks = rubric.get("checks")
    if not is_v2(rubric) or not isinstance(checks, list) or not checks:
        raise ValueError("v2 rubric needs a schema and a non-empty checks list")
    seen = set()
    for check in checks:
        if check.get("kind") not in CHECK_KINDS or not check.get("id") or not check.get("path"):
            raise ValueError(f"malformed rubric check: {check!r}")
        if check["id"] in seen:
            raise ValueError(f"duplicate rubric check: {check['id']}")
        seen.add(check["id"])
        if check["kind"] == "number_range" and not check["min"] <= check["max"]:
            raise ValueError(f"empty range in {check['id']}")
    if not isinstance(rubric.get("passing_example"), dict):
        raise ValueError("v2 rubric needs a passing example")


def grade(rubric: Mapping[str, Any], text: str | None) -> tuple[bool, list[dict[str, Any]], str | None]:
    """(réussite, résultat de chaque vérification, motif d'échec du format)."""
    payload, problem = parse_answer(text)
    if payload is None:
        return False, [{"check": "rubric", "verdict": "failed", "reason": problem}], problem
    results = [
        {"check": check["id"], "verdict": "passed" if _passes(check, _lookup(payload, check["path"]))
         else "failed"}
        for check in rubric["checks"]
    ]
    return all(item["verdict"] == "passed" for item in results), results, None
