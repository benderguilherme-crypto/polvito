"""Esquisses d'architecture comparables (`/sketch`) : le parcours `architecture` existant
(contraintes, alternatives explorées sous des angles distincts, synthèse, vérification
finale), en lecture seule, épinglé à la révision de son run. Rien ici ne prépare un run
d'écriture : une architecture proposée n'est pas une implémentation vérifiée.

Ce module compose la demande et relit la synthèse enregistrée (aucun modèle) selon les
sections attendues ; une section absente de la réponse est dite absente.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

OPTION_FIELDS = (("components", "composants"), ("interfaces", "interfaces"),
                 ("differences", "différences"), ("trade_offs", "compromis"),
                 ("risks", "risques"), ("unknowns", "inconnues"),
                 ("hypotheses", "hypothèses (non vérifiées)"))
LIMIT = ("Une architecture proposée n'est pas une implémentation vérifiée : aucune ligne "
         "de code n'a été écrite ni testée.")


def request_for(problem: str, options: int) -> str:
    word = {2: "deux", 3: "trois"}[options]
    return (f"Propose {word} options d'architecture réellement comparables ({options}) pour : "
            f"{problem}. Pour chaque option : composants et interfaces concernés, différences "
            "importantes avec les autres, compromis, risques et inconnues ; hypothèses "
            "marquées comme telles ; sources effectivement lues ; recommandation argumentée "
            "si les preuves le permettent. Lecture seule, rien à écrire.")


def becomes_arena(request: str) -> bool:
    """La demande déclencherait-elle la topologie arène (règle de routage existante) ?"""

    from supermode import SuperMode

    return SuperMode._topology(request)[0] == "arena"


def synthesis(store: Any, run_id: str) -> tuple[dict[str, Any] | None, list[str], bool]:
    """(dernière synthèse d'architecture, verdicts du vérificateur, corrigée ?)."""

    from models import ArtifactKind

    found, verdicts, corrected = None, [], False
    for artifact in store.list_artifacts(run_id):
        if artifact.kind is not ArtifactKind.REPORT:
            continue
        try:
            payload = json.loads(Path(artifact.location).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        role, result = payload.get("role"), payload.get("result")
        if not isinstance(result, Mapping):
            continue
        if role == "architecture_synthesizer":
            found = dict(result)
        elif role == "repair_producer" and found is not None:
            found, corrected = dict(result), True
        elif role == "final_verifier":
            verdicts.append(str(result.get("verdict") or "absent"))
    return found, verdicts, corrected


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        return "; ".join(f"{key} : {_text(item)}" for key, item in value.items())
    if isinstance(value, list):
        return "; ".join(_text(item) for item in value)
    return json.dumps(value, ensure_ascii=False)


def _items(value: Any) -> list[str]:
    return [_text(item)[:400] for item in value] if isinstance(value, list) else (
        [_text(value)[:400]] if value else [])


def lines(store: Any, run: Any, workspace: str | Path) -> list[str]:
    import project_history as history

    result, verdicts, corrected = synthesis(store, run.id)
    base = str(run.spec.get("base_commit") or "")
    out = [f"ESQUISSES D'ARCHITECTURE (/sketch) — run {run.id[:8]}, lecture seule, révision "
           f"{base[:12] or '?'}",
           f"Problème : {run.spec.get('request', '')[:400]}"]
    if result is None:
        return out + ["Aucune synthèse d'architecture enregistrée pour ce run.", LIMIT]
    out += [f"Contrainte : {item}" for item in _items(result.get("constraints"))] or \
        ["Contraintes : absentes de la réponse"]
    options = result.get("alternatives") if isinstance(result.get("alternatives"), list) else []
    if not options:
        out.append("Options : absentes de la réponse")
    for index, option in enumerate(options, 1):
        if isinstance(option, Mapping):
            name = option.get("name") or option.get("alternative") or f"option {index}"
            out.append(f"Option {index} — {_text(name)[:120]} : "
                       f"{_text(option.get('summary') or option.get('description') or '')[:400]}")
            for key, label in OPTION_FIELDS:
                if option.get(key):
                    out.append(f"  {label} : {_text(option[key])[:400]}")
        else:
            out.append(f"Option {index} : {_text(option)[:400]} (sans détail structuré)")
    out += [f"Compromis : {item}" for item in _items(result.get("trade_offs"))]
    out += [f"Hypothèse (non vérifiée) : {item}" for item in _items(result.get("assumptions"))]
    out += [f"Risque / inconnue : {item}" for item in _items(result.get("open_questions"))]
    sources = _items(result.get("sources_read")) or _items(result.get("evidence"))
    invalid = []
    try:
        if base:
            invalid = history.invalid_citations(workspace, base, sources)
    except Exception:  # noqa: BLE001 — sans histoire lisible, rien n'est affirmé
        invalid = []
    out += [f"Source citée : {item}" for item in sources]
    if invalid:
        out.append("Citations introuvables à cette révision : " + ", ".join(invalid))
    decision = _text(result.get("decision") or "").strip()
    out.append(f"Recommandation : {decision}" if decision else
               "Recommandation : aucune (les preuves ne permettent pas de trancher)")
    out.append("Vérification indépendante de la synthèse : "
               + (verdicts[-1] if verdicts else "absente")
               + (" (après la correction unique)" if corrected else ""))
    out.append(LIMIT)
    return out
