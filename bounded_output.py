"""Lecture bornée des journaux bruts produits par les processus locaux."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import Any, BinaryIO


MAX_STREAM_BYTES = 8 * 1024 * 1024
TRUNCATION_MARKER = "\n[OUTPUT TRUNCATED: middle omitted]\n"

# Une sortie structurée est soit le document lui-même, soit ce document seul
# dans un unique bloc de code. Le motif est ancré aux deux extrémités : il ne
# cherche pas un bloc à l'intérieur d'un texte, il constate que le texte EST
# un bloc. Un récit avant ou après, ou un deuxième bloc, ne correspond pas.
_SINGLE_FENCED_BLOCK = re.compile(
    r"\A```[A-Za-z0-9_.+-]*[ \t]*\r?\n(?P<body>.*?)\r?\n?[ \t]*```\Z",
    re.DOTALL,
)
_FENCED_BLOCK = re.compile(
    r"```[A-Za-z0-9_.+-]*[ \t]*\r?\n(?P<body>.*?)\r?\n?[ \t]*```",
    re.DOTALL,
)

EXTRA_TEXT_IGNORED = "structured_output_extra_text_ignored"


@dataclass(frozen=True)
class StructuredAnswer:
    """Document retenu, et ce qu'il a fallu ignorer pour le retenir."""

    payload: Any
    diagnostics: tuple[str, ...] = ()


def _end_of_value(text: str, start: int) -> int | None:
    """Fin de la valeur ouverte en `start`, ou None si elle ne ferme pas."""

    closing = {"{": "}", "[": "]"}
    expected: list[str] = []
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char in closing:
            expected.append(closing[char])
        elif char in "}]":
            if not expected or expected[-1] != char:
                return None
            expected.pop()
            if not expected:
                return index + 1
    return None


def _balanced_regions(text: str) -> list[str]:
    """Régions équilibrées commençant à une accolade ou un crochet.

    Le balayage ne repêche rien entre la première accolade et la dernière :
    il ne retient qu'une région qui s'ouvre et se referme sur elle-même, et
    reprend après elle sans jamais rouvrir ce qu'elle contient.
    """

    regions: list[str] = []
    index = 0
    while index < len(text):
        if text[index] not in "{[":
            index += 1
            continue
        end = _end_of_value(text, index)
        if end is None:
            index += 1
            continue
        regions.append(text[index:end])
        index = end
    return regions


def _json_candidates(text: str) -> list[Any]:
    """Documents JSON réellement présents dans le texte, blocs compris.

    Un bloc de code et le texte qui l'entoure sont examinés séparément :
    un document déjà compté dans un bloc n'est pas recompté au dehors.
    """

    candidates: list[str] = []
    outside: list[str] = []
    position = 0
    for match in _FENCED_BLOCK.finditer(text):
        outside.append(text[position:match.start()])
        candidates.append(match.group("body"))
        position = match.end()
    outside.append(text[position:])
    candidates.extend(_balanced_regions("\n".join(outside)))
    decoded: list[Any] = []
    for candidate in candidates:
        try:
            decoded.append(json.loads(candidate))
        except json.JSONDecodeError:
            continue
    return decoded


def decode_structured_output(
    raw: str, *, allow_surrounding_text: bool = False,
) -> StructuredAnswer:
    """Décode la réponse structurée d'un CLI, éventuellement dans un bloc.

    Le chemin normal est strict : hors espaces, tout le texte doit être le
    document, ou ce document seul dans un unique bloc de code.

    `allow_surrounding_text` ouvre un second chemin, borné, pour le cas où
    un modèle ajoute une phrase autour de son document : il n'est retenu
    que s'il existe exactement UNE représentation JSON dans toute la
    réponse. Deux blocs, deux documents concurrents, aucun document, ou un
    document cassé restent des refus — l'ambiguïté n'est jamais tranchée.
    Le contrat de schéma en aval, lui, ne change pas : c'est à lui de dire
    si le document retenu est recevable.
    """

    text = raw.strip()
    fenced = _SINGLE_FENCED_BLOCK.match(text)
    try:
        return StructuredAnswer(
            json.loads(fenced.group("body") if fenced is not None else text)
        )
    except json.JSONDecodeError:
        if not allow_surrounding_text:
            raise
    candidates = _json_candidates(text)
    if len(candidates) != 1:
        raise json.JSONDecodeError(
            "expected exactly one JSON document, found "
            f"{len(candidates)}", text, 0,
        )
    return StructuredAnswer(candidates[0], (EXTRA_TEXT_IGNORED,))


def read_bounded_stream(stream: BinaryIO, limit: int = MAX_STREAM_BYTES) -> tuple[str, bool]:
    """Conserve le début et la fin sans charger tout le flux en mémoire."""

    stream.flush()
    size = os.fstat(stream.fileno()).st_size
    def read_at(count: int, offset: int) -> bytes:
        if hasattr(os, "pread"):
            return os.pread(stream.fileno(), count, offset)
        original = stream.tell()
        try:
            stream.seek(offset)
            return stream.read(count)
        finally:
            stream.seek(original)

    if size <= limit:
        chunks = [read_at(size, 0)]
        truncated = False
    else:
        head_size = limit // 2
        tail_size = limit - head_size
        chunks = [
            read_at(head_size, 0),
            read_at(tail_size, size - tail_size),
        ]
        truncated = True
    text = chunks[0].decode("utf-8", errors="ignore" if truncated else "replace")
    if truncated:
        text += TRUNCATION_MARKER + chunks[1].decode("utf-8", errors="ignore")
    return text, truncated


def bound_text(value: str, limit: int = MAX_STREAM_BYTES) -> tuple[str, bool]:
    """Borne aussi l'expansion éventuelle due à l'expurgation des secrets."""

    data = value.encode("utf-8")
    if len(data) <= limit:
        return value, False
    budget = limit - len(TRUNCATION_MARKER.encode("utf-8"))
    head = budget // 2
    tail = budget - head
    return (
        data[:head].decode("utf-8", errors="ignore")
        + TRUNCATION_MARKER
        + data[-tail:].decode("utf-8", errors="ignore"),
        True,
    )
