"""De la sélection (V3, tool_selection) au plan d'exécution (V4, tool_actions).

La V3 transmet, pour le besoin principal qu'elle a départagé (et les capacités qu'elle a
complétées par un autre outil), ses candidats rangés : rôle, preuves, disponibilité,
incertitudes, et le niveau de sa décision. Le plan ne peut employer, pour ces capacités,
qu'un outil que la V3 a retenu ET qui a un mode d'emploi de confiance disponible : une
recommandation n'accorde jamais de droit d'exécution, et un outil découvert ne devient
jamais exécutable par simple sélection. Les autres étapes (pdf → image, texte → base) sont
des conversions imposées par les fichiers nommés, pas des choix d'outil.

Un choix de la V3 sans mode d'emploi devient une demande d'autorisation PRÉPARÉE (jamais
exécutée) — sauf si un autre candidat retenu est exécutable : il sert d'alternative
vérifiée, et la raison est dite. Entre candidats équivalents (décision C), Potato ne
choisit jamais seul une installation ou un service externe : il demande.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from tool_needs import LABELS, fold

GRADES = ("vérifié", "déclaré par le fournisseur", "estimé (catalogue Potato)",
          "déclaré par la source fournie", "inconnu")


def _evidence(candidate: Any) -> list[str]:
    sources = list(dict.fromkeys(item.source for item in candidate.evidence))
    facts = [f"{fact.label} : {fact.grade}" for fact in candidate.facts][:3]
    return sources[:3] + facts


def selection(result: Any) -> dict[str, Any]:
    """Ce que la V3 transmet au plan (données, aucun droit)."""

    needs, decision = result.needs, result.decision
    chosen = set()
    finalists = set()
    if decision is not None and decision.choice is not None:
        chosen = {decision.choice.primary.candidate.id,
                  *[item.candidate.id for _, item in decision.choice.parts]}
        finalists = {route.primary.candidate.id for route in decision.finalists}
    governed = {needs.main} if needs.main else set()
    candidates: dict[str, list[dict[str, Any]]] = {}
    for rank, route in enumerate(result.routes, 1):
        pairs = [(needs.main, route.primary)] if route.primary.candidate.capabilities and \
            needs.main in route.primary.candidate.capabilities and not route.built else []
        pairs += [(capability, item) for capability, item in route.parts]
        for capability, scored in pairs:
            governed.add(capability)
            items = candidates.setdefault(capability, [])
            candidate = scored.candidate
            if any(item["id"] == candidate.id for item in items):
                continue
            items.append({"id": candidate.id, "name": candidate.name, "kind": candidate.kind,
                          "availability": candidate.availability,
                          "delivery": candidate.delivery, "rank": rank,
                          "chosen": candidate.id in chosen,
                          "finalist": candidate.id in finalists,
                          "evidence": _evidence(candidate),
                          "uncertainties": list(candidate.uncertainties)[:3],
                          "brew": next((item.observed for item in candidate.evidence
                                        if item.source == "Homebrew (catalogue local)"), None),
                          "cost": candidate.cost})
    return {"level": decision.level if decision else None,
            "question": decision.question if decision else None,
            "main": needs.main, "governed": sorted(governed), "candidates": candidates,
            "excluded": [{"name": name, "reason": reason} for name, reason in result.excluded],
            "local_only": needs.local_only}


def _matches(tool: str, item: Mapping[str, Any]) -> bool:
    return tool in {item["id"], fold(item["name"])}


def bind(action: Mapping[str, Any], chosen: Mapping[str, Any]) -> tuple[bool, str]:
    """L'action peut-elle servir ? Et pourquoi cet outil, dans les mots de la V3."""

    capability = action["capability"]
    if capability not in chosen["governed"]:
        return True, ("conversion imposée par les fichiers nommés "
                      f"({action['consumes']} → {action['produces']}), mode d'emploi de "
                      "confiance — pas un choix d'outil de la sélection")
    label = LABELS.get(capability, capability)
    items = chosen["candidates"].get(capability) or []
    item = next((entry for entry in items if _matches(action["tool"], entry)), None)
    if item is None:
        return False, (f"{action['tool']} n'est pas retenu par la sélection pour « {label} » "
                       "(écarté ou absent des candidats)")
    level = chosen["level"] or "?"
    standing = ("choisi par la sélection" if item["chosen"] else
                "finaliste de la sélection" if item["finalist"] else "candidat de la sélection")
    return True, (f"{standing} pour « {label} » (rang {item['rank']}, décision {level}) ; "
                  f"preuves : {', '.join(item['evidence'][:3]) or 'aucune'}")


def preferred(chosen: Mapping[str, Any], capability: str, used: str | None) -> list[str]:
    """Choix de la V3 écartés faute de capacité d'exécution (dit dans le plan)."""

    notes = []
    for item in chosen["candidates"].get(capability) or []:
        if used and _matches(used, item):
            break
        if item["chosen"] or item["finalist"]:
            notes.append(f"{item['name']} ({'choisi' if item['chosen'] else 'finaliste'} par la "
                         f"sélection) non employé : {_why_not(item)}")
    return notes


def _why_not(item: Mapping[str, Any]) -> str:
    if item["delivery"] == "saas":
        return ("service externe — enverrait le document hors de la machine ; aucune capacité "
                "d'exécution approuvée")
    if item["availability"] not in {"installed", "connected"}:
        return "non installé et sans mode d'emploi approuvé"
    return "installé, mais sans mode d'emploi approuvé dans le catalogue de confiance"


def requests_for(chosen: Mapping[str, Any], capability: str, *, request: str
                 ) -> tuple[list[dict[str, Any]], str | None]:
    """Aucun outil exécutable pour une capacité gouvernée par la V3 : demandes préparées.

    Un seul choix établi (décision A ou B) : sa demande. Plusieurs équivalents : une
    demande préparée par option et la question ; aucune n'est soumise à l'accord."""

    items = [item for item in chosen["candidates"].get(capability) or []
             if item["chosen"] or item["finalist"]] or \
        (chosen["candidates"].get(capability) or [])[:1]
    if not items:
        return [], None
    label = LABELS.get(capability, capability)
    if len(items) > 1 and chosen["level"] == "C":
        # Chaque option est préparée ; aucune n'est soumise à l'accord à la place du choix.
        names = ", ".join(item["name"] for item in items[:4])
        return [{**_request(item, label), "option": True} for item in items[:4]], (
            f"choix requis pour « {label} » entre {names} : équivalents selon les preuves, et "
            "aucun n'est exécutable sans une installation ou un service externe — Polvito ne "
            "choisit pas cela à ta place")
    return [_request(items[0], label)], None


def _request(item: Mapping[str, Any], label: str) -> dict[str, Any]:
    common = {"tool": item["id"], "selected_by": f"sélection, rang {item['rank']}",
              "operation": None,  # hors catalogue de confiance : jamais installable
              "approved_action": False,
              "after": "Même après accord, aucun mode d'emploi approuvé : Polvito ne l'exécutera "
                       "pas tant qu'il n'est pas ajouté au catalogue de confiance"}
    if item["delivery"] == "saas":
        return {**common, "kind": "service_externe",
                "reason": f"{item['name']} retenu pour « {label} » est un service externe",
                "command": f"(aucune commande : compte à créer chez {item['name']}, "
                           "intégration à écrire)",
                "destination": f"{item['name']} (service tiers, par le réseau)",
                "data": "le document de la mission (données privées) serait envoyé hors de "
                        "la machine",
                "consequences": f"compte à créer, coût {item['cost']}, données confiées à un "
                                "tiers"}
    brew = str(item.get("brew") or "")
    family, _, formula = brew.partition(" ")
    command = (f"brew install {'--cask ' if family == 'cask' else ''}{formula}"
               if formula else f"(installer {item['name']} : commande inconnue)")
    return {**common, "kind": "installation",
            "reason": f"{item['name']} retenu pour « {label} » : "
                      + _why_not(item),
            "command": command,
            "destination": "Homebrew, par le réseau (dépôt public Homebrew)" if formula
            else "source inconnue",
            "data": "aucune donnée du projet n'est envoyée",
            "consequences": f"installe {item['name']} sur cette machine (taille, version et "
                            "dépendances non vérifiées)"}


def selection_lines(chosen: Mapping[str, Any] | None,
                    notes: Sequence[str] = ()) -> list[str]:
    if not chosen or not chosen["candidates"]:
        return []
    main = chosen["main"]
    names = [f"{item['name']}{' (choisi)' if item['chosen'] else ''}"
             for item in (chosen["candidates"].get(main) or [])[:4]]
    lines = [f"Sélection (V3, décision {chosen['level'] or '?'}) pour « "
             f"{LABELS.get(main, main)} » : {', '.join(names)}."]
    lines += [f"- {note}." for note in notes]
    return lines
