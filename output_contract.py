"""Format de réponse exigé par la demande : extrait sans modèle, contrôlé sans modèle.

Réel (29 oct., mesure « modèle seul vs Potato ») : la demande disait « Réponds
uniquement par un objet JSON … de la forme exacte {"rto_minutes": …} » ; la synthèse
vérifiée a répondu juste, mais en prose, et le run était APPROVED. Une réponse juste
sur le fond mais hors du format exigé ne remplit pas le contrat de l'utilisateur.

Seul un format explicite est retenu : le mot JSON et un gabarit d'objet aux clés
nommées dans la demande, ou la liste de ces clés écrite en clair (« JSON avec exactement
les champs cause, correctif et risques »). Rien n'est deviné au-delà.
"""

from __future__ import annotations

import json
import re
from typing import Any, Mapping

_JSON_WORD = re.compile(r"\bjson\b", re.I)
_KEY = re.compile(r"[\"']([A-Za-z_][\w-]*)[\"']\s*:")
# Liste de clés écrite en clair après le mot JSON (recette finale, 3 nov. : « réponse JSON
# obligatoire comportant exactement les champs cause, correctif, risques » n'était pas
# reconnue ; le format n'était ni demandé ni contrôlé).
_FIELD_LIST = re.compile(r"\b(?:champs?|fields?|keys?|cl[ée]s)\b\s*:?\s*(?P<list>[^.;\n]+)", re.I)
_FIELD_SPLIT = re.compile(r",|\s+(?:et|and)\s+", re.I)
_IDENTIFIER = re.compile(r"[A-Za-z_][\w-]*")
_ONLY = re.compile(r"uniquement|seulement|sans texte|\bonly\b|nothing else|no other text",
                   re.I)


def required_json(request: str | None) -> dict[str, Any] | None:
    """{"keys": [...], "only": bool} si la demande exige un objet JSON de clés nommées."""

    from mission_constraints import own_request

    text = own_request(str(request or ""))
    if not _JSON_WORD.search(text):
        return None
    for template in _outer_templates(text):
        keys = list(dict.fromkeys(_KEY.findall(_top_level(template))))
        if keys:
            return {"keys": keys, "only": bool(_ONLY.search(text)), "template": template}
    keys = _enumerated_keys(text[_JSON_WORD.search(text).start():])
    if keys:
        template = "{" + ", ".join(f'"{key}": …' for key in keys) + "}"
        return {"keys": keys, "only": bool(_ONLY.search(text)), "template": template}
    return None


def _enumerated_keys(text: str) -> list[str]:
    """Clés nommées en clair après « champs / fields / clés », jusqu'au premier mot qui
    n'en est pas une (« … et risques : liste de huit » s'arrête à « risques »). Au moins
    deux clés : « JSON avec les champs habituels » ne devient pas une clé « habituels »."""

    match = _FIELD_LIST.search(text)
    if match is None:
        return []
    keys = []
    for part in _FIELD_SPLIT.split(match.group("list")):
        token = part.strip().strip("`\"'«»“” ")
        if not _IDENTIFIER.fullmatch(token):
            head = _IDENTIFIER.match(token)
            if head and keys:  # seul le dernier élément d'une liste peut être suivi de texte
                keys.append(head.group(0))
            break
        keys.append(token)
    keys = list(dict.fromkeys(keys))
    return keys if len(keys) >= 2 else []


def _outer_templates(text: str) -> list[str]:
    """Gabarits d'objet les plus extérieurs (accolades équilibrées) : un gabarit imbriqué
    (`{"grid": {"A": {…}}, …}`) exige ses clés de premier niveau, pas les intérieures."""

    found, depth, start = [], 0, 0
    for index, char in enumerate(text):
        if char == "{":
            if depth == 0:
                start = index
            depth += 1
        elif char == "}" and depth:
            depth -= 1
            if depth == 0:
                found.append(text[start:index + 1])
    return found


def _top_level(template: str) -> str:
    """Le gabarit sans ses objets intérieurs : seules ses clés de premier niveau restent."""

    kept, depth = [], 0
    for char in template[1:-1]:
        depth += char == "{"
        if depth == 0:
            kept.append(char)
        depth -= char == "}" and depth > 0
    return "".join(kept)


def at_top_level(request: str | None, contract: Mapping[str, Any]) -> bool:
    """Les clés exigées sont-elles celles du contrat du livrable (`_align_deliverable`) ?
    Alors elles se rendent à la racine de la réponse, jamais dans `conclusion` : une seule
    règle pour la consigne de la synthèse, sa réparation et le constat du core (essai B,
    8 nov., run db5d389b). Sinon la place reste `conclusion` (autres formats inchangés)."""

    from multi_agent import requested_output_fields

    fields = {field.casefold() for field in requested_output_fields(str(request or ""))}
    return bool(fields) and {key.casefold() for key in contract["keys"]} <= fields


def describe(contract: Mapping[str, Any], *, top_level: bool = False) -> str:
    """``top_level`` : le contrat de la synthèse a déjà pris les clés demandées (forme du
    livrable alignée sur la demande) ; la consigne le dit au lieu de les déplacer dans
    `conclusion`. Réel (8 nov., run db5d389b) : les deux consignes se contredisaient et la
    synthèse, rendue dans `conclusion`, était refusée par son propre contrat."""
    head = ("The request REQUIRES the answer as one JSON object with exactly these keys: "
            + ", ".join(contract["keys"]) + f" (template from the request: {contract['template']})"
            + (". Nothing else around it." if contract.get("only") else "."))
    if top_level:
        return head + (" These keys are fields of your output contract: put each of them at "
                       "the TOP LEVEL of your answer, never nested in `conclusion` or another "
                       "field; the other contract fields keep their own content.")
    return head + (" Put that JSON object, and only it, in a TOP-LEVEL field `conclusion` of "
                   "your answer (never inside `contracts` or another field); explanations go "
                   "in the other fields.")


def json_object(text: Any) -> dict[str, Any] | None:
    """Premier objet JSON complet du texte (bloc de code admis), ou None."""

    if isinstance(text, Mapping):
        return dict(text)
    if not isinstance(text, str):
        return None
    decoder = json.JSONDecoder()
    for start in (match.start() for match in re.finditer(r"\{", text)):
        try:
            value, _end = decoder.raw_decode(text, start)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return None


def answer_object(contract: Mapping[str, Any], result: Any) -> dict[str, Any] | None:
    """L'objet exigé : dans `conclusion`, sinon porté par la réponse elle-même quand la
    forme demandée a remplacé le gabarit du rôle (ses clés au premier niveau). Les deux
    consignes (forme demandée, `conclusion`) ne doivent pas se contredire en faux refus."""

    if not isinstance(result, Mapping):
        return None
    answer = result.get("conclusion")
    if missing(contract, answer) == []:
        found = json_object(answer)
        return found
    if all(key in result for key in contract["keys"]):
        return {key: result[key] for key in contract["keys"]}
    return None


def missing(contract: Mapping[str, Any], answer: Any) -> list[str] | None:
    """Clés exigées absentes de la réponse ; None si aucun objet JSON n'y figure."""

    found = json_object(answer)
    if found is None:
        return None
    return [key for key in contract["keys"] if key not in found]
