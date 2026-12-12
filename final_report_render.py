"""Rendu terminal compact d'un `FinalReport`, et sa conservation dans le run."""

from __future__ import annotations

import re
import textwrap
from typing import Any

from final_report import EVENT, LABELS, NARRATED, FinalReport

WIDTH = 96
# C0 (sauf \n), DEL, C1 (dont CSI 0x9b et OSC 0x9d), contrôles bidi, séparateurs
# de ligne Unicode et caractères invisibles. Sans ESC ni introducteur C1, aucune
# séquence ANSI/OSC ne peut s'exécuter ; sans séparateur, aucune fausse ligne.
_UNSAFE = re.compile("[\x00-\x08\x0b-\x0c\x0e-\x1f\x7f-\x9f\u061c\u200b-\u200f"
                     "\u2028-\u202e\u2060-\u2069\ufeff]")


def terminal_safe(value: Any, *, multiline: bool = False) -> str:
    """Texte affichable sans danger : jamais une commande pour le terminal."""

    text = str(value).replace("\t", " ").replace("\r\n", "\n").replace("\r", " ")
    if not multiline:
        text = text.replace("\n", " ")
    return _UNSAFE.sub("", text)


def model_quote(text: Any) -> str:
    """Une ligne de texte de modèle : marquée, sans contrôle, incapable d'imiter une
    question de Potato (« (oui/non) » réécrit) ni une ligne du rapport (gouttière)."""

    return "│ " + terminal_safe(text).replace("(oui/non)", "(oui / non)")


def _s(value: Any) -> str:
    return terminal_safe(value)


def _wrap(text: str, indent: str = "   ", bullet: str = "• ") -> list[str]:
    return textwrap.wrap(_s(text), WIDTH, initial_indent=f"{indent}{bullet}",
                         subsequent_indent=indent + " " * len(bullet)) or [indent]


def _tests_line(report: FinalReport, label: dict[str, str]) -> list[str]:
    recipes = report.validation.recipes
    green = sum(1 for item in recipes if item["verdict"] == "passed")
    passed = sum(int(number) for item in recipes
                 for number in re.findall(r"(\d+) passed", item.get("summary", "")))
    suites = sum(1 for item in recipes if re.search(r"\d+ passed", item.get("summary", "")))
    line = f"{green}/{len(recipes)} recettes officielles vertes" if report.language == "fr" \
        else f"{green}/{len(recipes)} official recipes green"
    if passed:
        line += " — " + label["passed"].format(count=f"{passed:,}".replace(",", " "),
                                               suites=suites)
    failed = [item["recipe"] for item in recipes if item["verdict"] != "passed"]
    if failed:
        line += f" (KO : {_s(', '.join(failed))})"
    return [f"   {label['tests']} : {line}"]


def _quoted(text: str, indent: str = "     ") -> list[str]:
    """Texte multiligne d'un modèle, chaque ligne (même repliée) derrière la gouttière."""

    lines = []
    for raw in str(text).splitlines() or [""]:
        wrapped = textwrap.wrap(terminal_safe(raw), WIDTH - len(indent) - 2) or [""]
        lines.extend(indent + model_quote(part).rstrip() for part in wrapped)
    return lines


def _models(item: dict[str, Any]) -> str:
    names = ", ".join(_s(name) for name in item.get("models") or ())
    return f" ({names})" if names else ""


def _declared_lines(report: FinalReport, label: dict[str, Any]) -> list[str]:
    """Déclarations des modèles : provenance et niveau de vérification avant chaque texte."""

    if not report.declared:
        return []
    lines = ["", label["declared"], *_wrap(label["declared_warning"], bullet="")]
    for item in report.declared:
        identity = label["identity"].get(str(item.get("identity")), label["identity"]["unknown"])
        if item.get("role") == "writer":
            lines += _wrap(label["declared_writer"].format(
                profile=_s(item.get("profile")), models=_models(item), identity=identity))
            lines += _quoted(item.get("text") or "")
            if item.get("truncated"):
                lines += _wrap(label["declared_truncated"], indent="     ", bullet="")
        else:
            lines += _wrap(label["declared_reviewer"].format(
                profile=_s(item.get("profile")), models=_models(item), identity=identity,
                verdict=_s(item.get("verdict") or "?")))
            for point in item.get("points") or ():
                kind = label["point"].get(str(point.get("kind")), "point")
                lines += _quoted(f"[{kind}] {point.get('text', '')}")
    return lines


def render_final_report(report: FinalReport) -> str:
    label = LABELS[report.language]
    source = (label["model"].format(profile=_s(report.source.split(":", 1)[1]))
              if report.source.startswith("model:") else label["deterministic"])
    lines = [f"══ {label['title']} — run {_s(report.run_id[:8])} ══", f"   ({source})"]
    for section in NARRATED:
        items = getattr(report, section)
        if not items:
            continue
        lines.append("")
        lines.append(label[section])
        for item in items:
            lines.extend(_wrap(item))
    lines += _declared_lines(report, label)
    validation = report.validation
    lines += ["", label["validation"]]
    delivered = validation.delivery in {"applied", "already_applied"}
    verdict = f"APPROVED — {_s(validation.delivery.upper())}"
    if not delivered:
        verdict += (" — le changement vérifié n'est PAS dans le dépôt" if report.language == "fr"
                    else " — the verified change is NOT in the repository")
    elif validation.modified_since:
        verdict += (" — MODIFIÉ DEPUIS LA VÉRIFICATION : le dépôt ne porte plus la version "
                    "approuvée" if report.language == "fr" else
                    " — MODIFIED SINCE VERIFICATION: the repository no longer holds the "
                    "approved version")
    lines.append(f"   {label['verdict']} : {verdict}")
    for gap in validation.modified_since:
        lines.append(f"     ≠ {_s(gap)}")
    lines += _tests_line(report, label)
    lines.append(f"   {label['repairs']} : {validation.repairs}")
    lines.append(f"   {label['files']} :")
    for item in validation.applied_files:
        lines.append(f"     {_s(item['change']):<8} {_s(item['path'])}"
                     + (f"  sha256 {_s(item['sha256'])}…" if item["sha256"] else ""))
    if report.next_step:
        lines += ["", label["next_step"], *_wrap(report.next_step, bullet="")]
    for note in report.notes:
        lines.append(f"   [note] {_s(note)}")
    # Dernière barrière : chaque ligne est déjà nettoyée, l'ensemble l'est encore.
    return terminal_safe("\n".join(lines), multiline=True)


def stored_report(store: Any, run_id: str) -> FinalReport | None:
    """Dernier rapport conservé pour ce run, sans rien relancer."""

    events = [event for event in store.list_events(run_id) if event.event_type == EVENT]
    if not events:
        return None
    try:
        return FinalReport.from_dict(events[-1].payload)
    except (TypeError, KeyError):
        return None


def keep_report(store: Any, report: FinalReport) -> None:
    store.append_event(report.run_id, EVENT, report.as_dict())
