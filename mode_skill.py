"""/automate-me : brouillon d'un skill `<nom>-mode` ; /reflect : notes de consigne.

Référence (pstack `automate-me`) : un skill `-mode` par personne, tiré de ses
habitudes répétées (au moins deux fois), frontmatter valide, `disable-model-invocation:
true` par défaut, montré puis itéré avec elle, jamais poussé sur main directement.

Ici, sans modèle : le brouillon ne reprend que des **décisions de l'utilisateur**
(préférences qu'il a approuvées) et des **comportements répétés** constatés dans
l'historique (au moins deux travaux). Il est affiché en diff et n'est écrit dans le
projet qu'après un « oui ». Potato ne le commite jamais.

Une note de consigne (/reflect) est une règle durable que l'utilisateur a écrite au
moins deux fois (« toujours … », « jamais … ») ; elle est écrite dans
`.potato/instructions.md` après un « oui ». Potato ne l'injecte dans aucun run.
"""

from __future__ import annotations

import difflib
import re
from pathlib import Path
from typing import Any, Sequence

from session_intent import _fold

NOTES_FILE = Path(".potato") / "instructions.md"
_HANDLE = re.compile(r"^[a-z0-9][a-z0-9-]{0,30}$")
_RULE = re.compile(r"\b(toujours|jamais|a chaque fois|systematiquement|always|never)\b")


def handle_from(text: str, fallback: str) -> str | None:
    """Identifiant du skill : celui donné, sinon le prénom Git ; None si invalide."""

    raw = text.strip() or (fallback.strip().split(" ")[0] if fallback.strip() else "")
    if not re.fullmatch(r"[\w -]+", raw):
        return None
    folded = re.sub(r"[^a-z0-9-]", "", _fold(raw).replace(" ", "-"))
    return folded if _HANDLE.match(folded or "") else None


def skill_path(workspace: Path, handle: str) -> Path:
    return Path(workspace) / ".claude" / "skills" / f"{handle}-mode" / "SKILL.md"


def _yaml_scalar(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def draft(handle: str, preferences: Sequence[Any], works: Sequence[Any]) -> str:
    """Contenu du skill : sections seulement là où une règle précise existe."""

    description = (f"Travailler dans le style de {handle} : à utiliser pour /{handle}-mode "
                   f"ou quand {handle} demande de suivre ses habitudes.")
    lines = ["---", f"name: {handle}-mode", f"description: {_yaml_scalar(description)}",
             "disable-model-invocation: true", "---", "", f"# {handle}-mode", "",
             "Brouillon généré par Potato depuis l'historique du projet. À relire et "
             "corriger avec l'utilisateur avant usage.", ""]
    if preferences:
        lines += ["## Présentation", ""]
        lines += [f"- {item.text} (préférence approuvée, v{item.version})" for item in preferences]
        lines.append("")
    if works:
        lines += ["## Parcours répétés", ""]
        for proposal in works:
            runs = ", ".join(source["run"] for source in proposal.sources)
            lines.append(f"- {proposal.extra['method']} : {proposal.extra['command']} "
                         f"(runs {runs})")
        lines.append("")
    return "\n".join(lines)


def frontmatter(content: str) -> dict[str, str] | None:
    """Champs du frontmatter, ou None s'il est absent ou mal formé."""

    if not content.startswith("---\n"):
        return None
    end = content.find("\n---\n", 4)
    if end < 0:
        return None
    fields = {}
    for line in content[4:end].splitlines():
        key, separator, value = line.partition(":")
        if not separator or not re.fullmatch(r"[a-z-]+", key.strip()):
            return None
        value = value.strip()
        if value.startswith('"'):
            if not (len(value) >= 2 and value.endswith('"')):
                return None
            value = value[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        fields[key.strip()] = value
    return fields


def valid(content: str, handle: str) -> list[str]:
    fields = frontmatter(content)
    if fields is None:
        return ["frontmatter absent ou mal formé"]
    problems = []
    if fields.get("name") != f"{handle}-mode":
        problems.append("name différent du dossier")
    if not fields.get("description"):
        problems.append("description vide")
    if fields.get("disable-model-invocation") != "true":
        problems.append("disable-model-invocation doit valoir true")
    return problems


def diff(path: Path, content: str, label: str) -> list[str]:
    try:
        before = path.read_text(encoding="utf-8")
    except OSError:
        before = ""
    return list(difflib.unified_diff(before.splitlines(), content.splitlines(),
                                     f"a/{label}", f"b/{label}", lineterm=""))


def write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".potato-tmp")
    temporary.write_text(content, encoding="utf-8")
    temporary.replace(path)


# --- notes de consigne (/reflect) -----------------------------------------------------

def rule_notes(turns: Sequence[dict[str, Any]], presentation: Sequence[str]
               ) -> list[dict[str, Any]]:
    """Règles durables écrites par l'utilisateur ; ≥ 2 = décision, 1 = incertain."""

    from reflect import _source, _terms

    hits = [turn for turn in turns if not str(turn["text"]).lstrip().startswith("/")
            and _RULE.search(_fold(str(turn["text"])))
            and not any(re.search(pattern, _fold(str(turn["text"]))) for pattern in presentation)]
    groups: list[list[dict[str, Any]]] = []
    for turn in hits:
        for group in groups:
            union = _terms(turn["text"]) | _terms(group[0]["text"])
            if union and len(_terms(turn["text"]) & _terms(group[0]["text"])) / len(union) >= 0.4:
                group.append(turn)
                break
        else:
            groups.append([turn])
    notes = []
    for group in sorted(groups, key=len, reverse=True)[:3]:
        text = " ".join(str(group[-1]["text"]).split())[:200]
        notes.append({"text": text, "sources": [_source(turn) for turn in group[:5]],
                      "basis": "décision utilisateur" if len(group) >= 2 else "incertain"})
    return notes


def notes_text(existing: str | None, note: dict[str, Any], provenance: str) -> str:
    header = ("# Consignes notées (/reflect)\n\nÉcrites par l'utilisateur et approuvées. "
              "Potato ne les injecte dans aucun run.\n\n")
    body = existing if existing else header
    return body.rstrip("\n") + f"\n- {note['text']} ({provenance})\n"
