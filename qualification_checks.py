"""Contrôles déterministes du core sur la qualification des livrables en lecture seule.

Ajoutés à ceux d'explanation_checks (why/how) pour trois méthodes réelles où un
livrable APPROVED ou refusé a montré un défaut de qualification :

- interrogate (W1, inv-2 et inv-3) : un constat sans statut épistémique mêlait
  défauts, remarques secondaires et éléments jugés sains ; un composant déclaré sain
  dans un constat était cité dans un autre comme cause d'un défaut (inv-3, F9/F6).
- technical-writing (W2, tw-1) : des affirmations étaient contredites par le code et
  aucune n'était rattachée à un emplacement vérifiable.
- prototype (W2, pt-2) : variantes non rapportées, résultats « observés » sans
  exécution enregistrée.

Le core ne juge jamais le fond : il exige une forme vérifiable et signale les
contradictions internes. La vérification indépendante tranche le reste.
"""

from __future__ import annotations

import ast
import re
from typing import Any, Mapping, Sequence

from explanation_checks import _finding, _locations, _text

EPISTEMIC_STATUSES = ("confirmed_defect", "hypothesis", "secondary_observation",
                      "unverifiable", "verified_correct")
DEFECT_STATUSES = frozenset({"confirmed_defect", "hypothesis"})
COVERAGE_STATUSES = ("examined", "not_examined", "unverifiable")
_IDENT = re.compile(r"`([A-Za-z_][\w.]*)(?:\(\))?`|\b([A-Za-z_][\w]*)\(\)")


def _names(text: str) -> set[str]:
    """Composants nommés : `nom`, `nom()` ou nom() ; le dernier segment d'un a.b."""

    found = set()
    for quoted, called in _IDENT.findall(text):
        name = (quoted or called).split(".")[-1]
        if len(name) > 2 and not re.fullmatch(r"[A-Z0-9_]+|\w+\.\w{1,5}", name):
            found.add(name)
    return found


def _status(finding: Mapping[str, Any]) -> str | None:
    value = finding.get("epistemic_status")
    return value if value in EPISTEMIC_STATUSES else None


def _enclosing(lines: Sequence[str], first: int, last: int) -> set[str]:
    """Définition Python la plus interne (méthode plutôt que sa classe) de chaque ligne
    de first..last ; vide pour le niveau module ou un fichier qui ne s'analyse pas."""

    try:
        tree = ast.parse("\n".join(lines))
    except (SyntaxError, ValueError):
        return set()
    nodes = [node for node in ast.walk(tree)
             if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
    names = set()
    for line in range(first, min(last, len(lines)) + 1):
        holding = [node for node in nodes
                   if node.lineno <= line <= (node.end_lineno or node.lineno)]
        if holding:
            names.add(max(holding, key=lambda node: node.lineno).name)
    return names


def _named(name: str, text: str) -> bool:
    # « fees.py », « billing/fee.py » ou « fee_total » ne nomment pas `fee`.
    return re.search(rf"(?<![\w/]){re.escape(name)}(?!\w|\.[A-Za-z_])", text) is not None


def _anchor_findings(items: Sequence[Mapping[str, Any]], read_lines: Any
                     ) -> list[dict[str, Any]]:
    """Un défaut confirmé situé dans le corps d'une fonction la nomme (W1 w1s2-6 : la
    demande exigeait « fichier, fonction, preuve », deux défauts n'en nommaient aucune)."""

    findings = []
    for item in items:
        if _status(item) != "confirmed_defect":
            continue
        enclosing: set[str] = set()
        for path, first, last in _locations(_text(item.get("evidence"))):
            lines = read_lines(path) if path.endswith(".py") else None
            if lines:
                enclosing |= _enclosing(lines, first, last)
        text = _text(item)
        if enclosing and not any(_named(name, text) for name in enclosing):
            findings.append(_finding(
                f"CORE-ANCHOR-{item.get('id')}",
                f"défaut confirmé {item.get('id')} sans la fonction qui contient ses "
                f"emplacements : {', '.join(sorted(enclosing))[:200]}",
                _text(item.get("claim"))[:400], "contrat : fichier, fonction, preuve",
                "un défaut qui ne nomme pas sa fonction ne peut pas être relu ni attribué",
                "nommer la fonction (ou la classe) en cause dans le constat"))
    return findings


def _coverage_findings(result: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Couverture déclarée des exigences de la demande : examinée avec un emplacement,
    non examinée (bloquant), ou invérifiable avec sa raison (conclusion prudente).
    Le core contrôle la forme ; que la liste reprenne chaque exigence de la demande
    reste au vérificateur indépendant."""

    entries = result.get("coverage")
    if not isinstance(entries, list) or not entries:
        return [_finding(
            "CORE-COVERAGE-MISSING", "aucune couverture des exigences (coverage)",
            "coverage", "contrat : coverage[] = {requirement, status, evidence, reason}",
            "une investigation qui ne dit pas ce qu'elle a examiné prétend une "
            "couverture qu'elle ne démontre pas",
            "lister chaque exigence de la demande avec son statut "
            + " | ".join(COVERAGE_STATUSES))]
    findings = []
    for index, entry in enumerate(entries, start=1):
        status = entry.get("status") if isinstance(entry, Mapping) else None
        contested = _text(entry)[:400]
        if status not in COVERAGE_STATUSES:
            findings.append(_finding(
                f"CORE-COVERAGE-STATUS-{index}",
                f"coverage[{index - 1}] : statut non reconnu", contested,
                "contrat : " + " | ".join(COVERAGE_STATUSES),
                "examiné, non examiné et invérifiable ne se distinguent pas",
                "donner à chaque exigence son statut"))
        elif status == "examined" and not _locations(_text(entry.get("evidence"))):
            findings.append(_finding(
                f"CORE-COVERAGE-UNSUPPORTED-{index}",
                f"coverage[{index - 1}] déclarée examinée sans emplacement chemin:ligne",
                contested, "contrat : evidence cite path:line",
                "une couverture affirmée sans ce qui a été lu n'est pas démontrée",
                "citer ce qui a été examiné, ou classer l'exigence unverifiable"))
        elif status == "not_examined":
            findings.append(_finding(
                f"CORE-COVERAGE-NOT-EXAMINED-{index}",
                f"exigence de la demande non examinée : "
                f"{_text(entry.get('requirement'))[:200]}",
                contested, "demande d'origine",
                "le rapport ne répond pas à une exigence explicite de la demande",
                "examiner l'exigence, ou la classer unverifiable avec sa raison"))
        elif status == "unverifiable" and not _text(entry.get("reason") or "").strip():
            findings.append(_finding(
                f"CORE-COVERAGE-UNVERIFIABLE-{index}",
                f"coverage[{index - 1}] invérifiable sans raison", contested,
                "contrat : reason", "une limite non expliquée ne se distingue pas d'un oubli",
                "dire ce qui empêche la vérification depuis les sources autorisées"))
    return findings


def investigation_findings(result: Mapping[str, Any],
                           read_lines: Any = None) -> list[dict[str, Any]]:
    """interrogate : statut de chaque constat, preuve d'un défaut confirmé ou d'un
    élément jugé sain, composant déclaré sain puis cité dans un défaut du même
    rapport, fonction en cause nommée, et couverture déclarée des exigences."""

    findings: list[dict[str, Any]] = []
    entries = list(result.get("findings") or ())
    items = [item for item in entries if isinstance(item, Mapping)]
    # Un constat écrit en simple texte n'a pas de statut non plus.
    missing = [str(item.get("id", index)) if isinstance(item, Mapping) else str(index)
               for index, item in enumerate(entries)
               if not isinstance(item, Mapping) or _status(item) is None]
    if missing:
        findings.append(_finding(
            "CORE-EPISTEMIC-STATUS",
            f"constats sans statut épistémique reconnu : {', '.join(missing)[:200]}",
            "findings[].epistemic_status", "contrat : " + " | ".join(EPISTEMIC_STATUSES),
            "un défaut, une hypothèse, une remarque secondaire et un élément jugé sain "
            "ne se distinguent pas, alors que la demande exige de les séparer",
            "donner à chaque constat son epistemic_status"))
    for item in items:
        if _status(item) == "confirmed_defect" and not _locations(_text(item.get("evidence"))):
            findings.append(_finding(
                f"CORE-DEFECT-EVIDENCE-{item.get('id')}",
                f"défaut confirmé {item.get('id')} sans emplacement chemin:ligne dans evidence",
                _text(item.get("claim"))[:400], "contrat : evidence cite path:line",
                "un défaut confirmé doit pouvoir être retrouvé dans les sources",
                "citer l'emplacement exact, ou classer le constat en hypothesis"))
        if _status(item) == "verified_correct" and not _locations(_text(item.get("evidence"))):
            findings.append(_finding(
                f"CORE-SOUND-EVIDENCE-{item.get('id')}",
                f"élément jugé sain {item.get('id')} sans emplacement chemin:ligne examiné",
                _text(item.get("claim"))[:400], "contrat : evidence cite path:line",
                "« aucun défaut trouvé » n'est pas la preuve qu'un composant est correct",
                "citer ce qui a été examiné, ou classer le constat unverifiable"))
    if read_lines is not None:
        findings.extend(_anchor_findings(items, read_lines))
        findings.extend(_coverage_findings(result))
    correct = {}
    for item in items:
        if _status(item) == "verified_correct":
            for name in _names(_text(item)):
                correct.setdefault(name, str(item.get("id")))
    for item in items:
        if _status(item) not in DEFECT_STATUSES:
            continue
        cited = _names(" ".join((_text(item.get("claim")), _text(item.get("function")))))
        for name in sorted(cited & set(correct)):
            findings.append(_finding(
                f"CORE-CONTRADICTION-{item.get('id')}-{name}",
                f"`{name}` est déclaré sain dans {correct[name]} et cité dans le défaut "
                f"{item.get('id')}",
                _text(item.get("claim"))[:400], f"constat {correct[name]} (verified_correct)",
                "un même rapport ne peut pas déclarer un composant sain et l'impliquer dans "
                "un défaut : l'un des deux est faux",
                f"retirer `{name}` du défaut s'il n'y contribue pas, ou corriger {correct[name]}"))
    return findings[:12]


def sourced_claims(result: Mapping[str, Any], read_lines: Any) -> list[dict[str, Any]]:
    """technical-writing : chaque affirmation technique est rattachée à un emplacement
    qui existe à la révision du run."""

    findings: list[dict[str, Any]] = []
    claims = result.get("claims")
    if not isinstance(claims, list) or not claims:
        return [_finding("CORE-CLAIMS-MISSING", "aucune affirmation sourcée (claims)",
                         "claims", "contrat : claims[] = {statement, source path:line}",
                         "les affirmations du document ne sont rattachées à rien de vérifiable",
                         "lister les affirmations techniques avec leur source path:line")]
    for index, claim in enumerate(claims):
        if not isinstance(claim, Mapping):
            continue
        locations = _locations(_text(claim.get("source")))
        broken = [(path, first, last) for path, first, last in locations
                  if (lines := read_lines(path)) is None or last > len(lines) or first < 1]
        if not locations or broken:
            findings.append(_finding(
                f"CORE-CLAIM-SOURCE-{index + 1}",
                f"claims[{index}] : source absente ou introuvable à la révision du run",
                _text(claim)[:400], "sources autorisées à la révision du run",
                "une affirmation sans emplacement existant n'est pas vérifiable",
                "citer path:line existant, ou retirer l'affirmation"))
    return findings[:12]


def prototype_findings(result: Mapping[str, Any]) -> list[dict[str, Any]]:
    """prototype : variantes rapportées et chaque observation adossée à une exécution
    (la référence elle-même est contrôlée par explanation_checks.execution_claims)."""

    findings = []
    variants = result.get("variants_explored")
    if not isinstance(variants, list) or len(variants) < 2:
        findings.append(_finding(
            "CORE-PROTOTYPE-VARIANTS", "moins de deux variantes rapportées",
            _text(variants)[:400], "méthode prototype : variants explored",
            "une décision de prototype compare des variantes",
            "rapporter chaque variante explorée"))
    observations = result.get("observations")
    if not isinstance(observations, list) or not observations or any(
            not isinstance(item, Mapping) or item.get("basis") != "executed"
            or not item.get("execution_ref") for item in observations):
        findings.append(_finding(
            "CORE-PROTOTYPE-OBSERVED",
            "observations sans exécution référencée (basis executed + execution_ref)",
            _text(observations)[:400], "étape observe : exécutions enregistrées du run",
            "une sortie annoncée comme observée doit venir d'une exécution réelle",
            "citer l'identifiant de l'exécution enregistrée pour chaque observation"))
    return findings
