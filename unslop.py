"""unslop : détecteur déterministe des motifs numérotés de la référence pstack.

Contrat d'origine : `vendor/pstack/skills/unslop/SKILL.md` (révision épinglée,
voir vendor/pstack-sync.json). Les numéros et intitulés de règle sont lus dans ce
fichier : une citation renvoie toujours au texte épinglé.

Portée exacte :
- entrées : des fichiers texte du projet, ou les lignes **ajoutées** par le diff
  contre une base Git (arbre de travail compris) ;
- les blocs de code Markdown (```) sont ignorés ;
- règles détectées mécaniquement : 3, 5, 7, 8, 9, 13, 16, 17, 18, 19, 20, 22, 23,
  24, 26, 31. Les listes de mots sont celles de la référence, en anglais ; sur un
  texte français, seules les règles de ponctuation et de forme (13, 16, 17, 18, 19)
  sont pertinentes ;
- règles de jugement (10, 11, 12, 14, 15, 25, 27 à 30, 32, 33) : jamais signalées
  ici, faute de critère mécanique ; elles relèvent d'une relecture ;
- un signalement est un indice à relire, pas une faute prouvée. Rien n'est
  réécrit ici : la réécriture passe par un run vérifié, après « oui ».
"""

from __future__ import annotations

import re
import subprocess
import unicodedata
from pathlib import Path
from typing import Any, Iterable, Sequence

ROOT = Path(__file__).resolve().parent
CONTRACT = ROOT / "vendor" / "pstack" / "skills" / "unslop" / "SKILL.md"
JUDGMENT_RULES = (10, 11, 12, 14, 15, 25, 27, 28, 29, 30, 32, 33)


def _words(*items: str) -> re.Pattern[str]:
    return re.compile(r"(?<![\w-])(?:" + "|".join(items) + r")(?![\w-])", re.I)


DETECTORS: tuple[tuple[int, re.Pattern[str]], ...] = (
    (3, re.compile(r",\s+(?:highlighting|ensuring|reflecting|showcasing|fostering|"
                   r"underscoring|emphasizing)\b", re.I)),
    (5, re.compile(r"\b(?:experts (?:believe|say|agree)|industry reports suggest|"
                   r"some critics argue|studies (?:show|suggest)|it is widely believed)\b",
                   re.I)),
    (7, _words("additionally", "crucial", "delve", "delves", "delving", "enduring", "enhance",
               "enhances", "fostering", "garner", "interplay", "intricate", "pivotal",
               "showcase", "showcases", "tapestry", "testament", "underscore",
               "underscores", "vibrant")),
    (8, _words("serves as", "stands as", "boasts")),
    (9, re.compile(r"\bnot (?:just|only|merely)\b[^.]{1,80}?\bbut\b", re.I)),
    (13, re.compile(r"—|\s–\s|\s--\s")),
    (16, re.compile(r"^\s*(?:[-*+]|\d+\.)\s+\*\*[^*]+:\*\*")),
    (19, re.compile("[“”‘’]")),
    (20, re.compile(r"\b(?:i hope this helps|let me know if|of course!|certainly!|"
                    r"found the smoking gun)", re.I)),
    (22, re.compile(r"\b(?:great question|you'?re absolutely right|excellent question)\b",
                    re.I)),
    (23, re.compile(r"\b(?:in order to|due to the fact that|it is important to note that)\b",
                    re.I)),
    (24, re.compile(r"\b(?:could|might|may) (?:potentially|possibly)\b", re.I)),
    (26, _words("substrate", "wedge", "locus", "vantage", "nexus", "bedrock", "paradigm",
                "gold-plating", "endgame", "north star", "flywheel", "modality")),
    (31, _words("utilize", "utilizes", "utilizing", "leverage", "leverages", "leveraging",
                "facilitate", "facilitates", "numerous", "in the event that")),
)
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$")
_MINOR = {"a", "an", "and", "as", "at", "but", "by", "for", "in", "of", "on", "or", "the",
          "to", "vs", "with"}


def rule_titles(contract: Path = CONTRACT) -> dict[int, str]:
    """Intitulés numérotés du contrat épinglé (« 13 » -> « Em dash overuse. »)."""

    titles = {}
    for line in contract.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^(\d+)\. \*\*(.+?)\*\*", line)
        if match:
            titles[int(match.group(1))] = match.group(2)
    return titles


def _title_case(heading: str) -> bool:
    words = [word for word in re.findall(r"[A-Za-z][\w'-]*", heading)]
    major = [word for index, word in enumerate(words) if index == 0 or word.lower() not in _MINOR]
    return len(major) >= 3 and all(word[0].isupper() for word in major[1:])


def _emoji(text: str) -> bool:
    return any(unicodedata.category(char) == "So" and ord(char) > 0x2100 for char in text)


def scan_line(text: str) -> list[int]:
    found = [rule for rule, pattern in DETECTORS if pattern.search(text)]
    heading = _HEADING.match(text)
    if heading and _title_case(heading.group(1)):
        found.append(17)
    if (heading or re.match(r"^\s*(?:[-*+]|\d+\.)\s", text)) and _emoji(text):
        found.append(18)
    return sorted(set(found))


def scan(lines: Iterable[tuple[str, int, str]]) -> list[dict[str, Any]]:
    """``lines`` : (chemin, numéro, texte). Blocs ``` ignorés, fichier par fichier."""

    titles = rule_titles()
    findings, fenced, current = [], False, None
    for path, number, text in lines:
        if path != current:
            current, fenced = path, False
        if text.lstrip().startswith("```"):
            fenced = not fenced
            continue
        if fenced:
            continue
        for rule in scan_line(text):
            findings.append({"path": path, "line": number, "rule": rule,
                             "title": titles.get(rule, "?"), "excerpt": text.strip()[:160]})
    return findings


def file_lines(workspace: Path, paths: Sequence[str]) -> list[tuple[str, int, str]]:
    root = workspace.resolve()
    result = []
    for relative in paths:
        path = (root / relative).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError(f"fichier hors du projet ou introuvable : {relative}")
        for number, text in enumerate(path.read_text(encoding="utf-8",
                                                     errors="replace").splitlines(), 1):
            result.append((path.relative_to(root).as_posix(), number, text))
    return result


def added_lines(workspace: Path, base: str, paths: Sequence[str] = ()) -> list[tuple[str, int, str]]:
    """Lignes ajoutées par le diff ``base`` → arbre de travail (numéros côté nouveau)."""

    completed = subprocess.run(["git", "-C", str(workspace), "diff", "--no-color", "-U0",
                                "--no-ext-diff", base, "--", *paths],
                               capture_output=True, text=True, check=False)
    if completed.returncode != 0:
        raise ValueError(f"diff illisible contre {base} : {completed.stderr.strip()[:200]}")
    result, path, number = [], None, 0
    for line in completed.stdout.splitlines():
        if line.startswith("+++ "):
            path = None if line[4:] == "/dev/null" else line[6:]
        elif line.startswith("@@"):
            match = re.search(r"\+(\d+)", line)
            number = int(match.group(1)) if match else 0
        elif line.startswith("+") and path is not None:
            result.append((path, number, line[1:]))
            number += 1
    return result


def render(findings: Sequence[dict[str, Any]], scope: str) -> list[str]:
    lines = [f"unslop ({scope}) : {len(findings)} signalement(s) mécanique(s), à relire ; "
             "règles de jugement non vérifiées ici : "
             + ", ".join(str(rule) for rule in JUDGMENT_RULES) + "."]
    for index, item in enumerate(findings, 1):
        lines.append(f"  {index}. {item['path']}:{item['line']} règle {item['rule']} "
                     f"({item['title']}) — « {item['excerpt'][:100]} »")
    return lines


def rewrite_request(findings: Sequence[dict[str, Any]]) -> str:
    """Consigne fixe d'un run de réécriture : emplacements et règles, aucun texte cité."""

    titles = rule_titles()
    from comment_inventory import place

    places = "; ".join(f"{place(item)} (règle {int(item['rule'])})" for item in findings)
    rules = "; ".join(f"{rule}. {titles.get(rule, '?')}"
                      for rule in sorted({item["rule"] for item in findings}))
    return ("Réécris uniquement la prose aux emplacements suivants pour retirer le motif "
            f"unslop signalé, sans changer le sens ni toucher au code : {places}. Règles "
            f"(skills/unslop/SKILL.md épinglé) : {rules}. Ne modifie aucune autre ligne.")
