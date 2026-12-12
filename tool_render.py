"""Affichage d'une recommandation d'outils : lignes, bloc joint à une demande, JSON, CLI.

Chaque solution montrée sépare ses informations par niveau de preuve — VÉRIFIÉ, DÉCLARÉ
PAR LE FOURNISSEUR, ESTIMÉ (catalogue), INCONNU — avec leurs références. Aucun texte lu
sur une page ou dans une description n'est affiché : seulement des faits extraits.
"""

from __future__ import annotations

import re
import time
from typing import Any, Sequence

from tool_discovery import _ID, Candidate, Context
from tool_needs import CRITERIA_LABELS, LABELS
from tool_selection import BLOCK_HEAD, Recommendation, Route, Scored, recommend

_SAFE_NAME = re.compile(r"^[\w][\w.+#-]*(?: [\w.+#-]+){0,2}$")
_LEVELS = {"high": "élevée", "medium": "moyenne", "low": "faible"}
_COSTS = {"free": "gratuit", "included": "inclus", "freemium": "gratuit limité puis payant",
          "usage": "facturé à l'usage", "subscription": "abonnement", "variable": "variable",
          "unknown": "inconnu"}
_GRADE_TITLES = (("vérifié", "Vérifié"), ("déclaré par le fournisseur", "Déclaré par le fournisseur"),
                 ("estimé (catalogue Potato)", "Estimé (catalogue Polvito)"),
                 ("déclaré par la source fournie", "Déclaré par la source fournie"),
                 ("inconnu", "Inconnu"))

from tool_checks import route_lines, tally

__all__ = ["BLOCK_HEAD", "as_dict", "render", "request_block", "run_tools_command"]


def _route_names(route: Route) -> str:
    primary = route.primary.candidate.name + (" (sur mesure)" if route.built else "")
    return " + ".join([primary, *[item.candidate.name for _, item in route.parts],
                       *[f"{name} (imposé)" for name in route.imposed]])


def _number(value: float) -> str:
    return f"{value:.2f}".replace(".", ",")


def _confidence(value: float) -> str:
    return "faible" if value < 0.6 else "moyenne" if value < 0.85 else "bonne"


def _strengths(scored: Scored) -> str:
    ranked = sorted(((key, value) for key, value in scored.values.items()
                     if value is not None and key not in {"fit", "availability"}),
                    key=lambda item: -item[1])
    good = [CRITERIA_LABELS[key] for key, value in ranked if value >= 0.99][:3]
    weak = [CRITERIA_LABELS[key] for key, value in ranked if value <= 0.21][:2]
    unknown = [CRITERIA_LABELS[key] for key, value in scored.values.items() if value is None][:4]
    parts = []
    if good:
        parts.append("points forts : " + ", ".join(good))
    if weak:
        parts.append("points faibles : " + ", ".join(weak))
    if unknown:
        parts.append("inconnu : " + ", ".join(unknown))
    return " ; ".join(parts)


def _proofs(candidate: Candidate, values: dict[str, Any]) -> list[str]:
    """Informations d'un candidat, rangées par niveau de preuve."""

    groups: dict[str, list[str]] = {}
    for fact in candidate.facts:
        if fact.grade.startswith("estimé") or fact.grade.startswith("déclaré par la source"):
            value = _COSTS.get(fact.value, fact.value) if fact.label == "modèle de prix" else (
                ("charge " if fact.label == "maintenance" else "")
                + _LEVELS.get(fact.value, fact.value))
            text = f"{fact.label} {value}"
        else:
            where = f" — {fact.ref}" if fact.ref and fact.ref not in fact.value else ""
            text = f"{fact.label} : {fact.value} ({fact.source}{', ' + fact.date if fact.date else ''})" \
                   + where
        groups.setdefault(fact.grade, [])
        if text not in groups[fact.grade]:
            groups[fact.grade].append(text)
    unknown = [CRITERIA_LABELS[key] for key, value in values.items() if value is None]
    if unknown:
        groups.setdefault("inconnu", []).append(", ".join(unknown))
    return [f"      {title} : " + " ; ".join(groups[grade][:6])
            for grade, title in _GRADE_TITLES if groups.get(grade)]


def render(result: Recommendation, *, limit: int = 3, proofs: bool = True) -> list[str]:
    needs = result.needs
    if needs.level is None:
        return []
    required = [item for item in needs.capabilities if item not in needs.optional]
    lines = ["Choix des outils (aucun modèle appelé, rien installé ni connecté) — besoins : "
             + (", ".join(LABELS.get(item, item) for item in required)
                or "aucun reconnu par le vocabulaire du moteur sans modèle")
             + (f" ; facultatifs : {', '.join(LABELS[item] for item in needs.optional)}"
                if needs.optional else "")
             + (f" ({', '.join(needs.domains)})" if needs.domains else "") + "."]
    if needs.reasons:
        lines.append("Critères adaptés : " + " ; ".join(needs.reasons) + ".")
    lines.extend(f"Décision : {item}." for item in result.decisions)
    if len(result.top_group) > 1:
        lines.append("Groupe de tête avant départage : "
                     + " ; ".join(_route_names(route) for route in result.top_group) + ".")
    lines.extend(_decision_lines(result.decision))
    for index, route in enumerate(result.routes[:limit], 1):
        primary = route.primary
        lines.append(f"{index}. {_route_names(route)} — score {_number(route.score)}, confiance "
                     f"{_confidence(route.confidence)}")
        lines.append(f"   {primary.candidate.name} : {_strengths(primary)}")
        roles = [f"{item.candidate.name} → {'socle' if cap == 'socle' else LABELS.get(cap, cap)}"
                 for cap, item in route.parts]
        if roles:
            lines.append("   Complété par : " + ", ".join(roles))
        if route.conditions:
            lines.append("   CONDITIONNEL (non prouvé, pas une solution conforme) : "
                         + " ; ".join(route.conditions))
        if route.unverified:
            lines.append("   Couverture non établie par les sources (à vérifier) : "
                         + ", ".join(LABELS.get(item, item) for item in route.unverified))
        lines.append("   Avant usage : " + " ; ".join(
            f"{scored.candidate.name} : " + (", ".join(scored.blockers) or "utilisable maintenant")
            for scored in [primary, *[p for _, p in route.parts]]))
        checks = route_lines(primary.candidate)
        if checks:
            incompatible, established, unknown = tally(primary.candidate)
            lines.append(f"   Exigences de la demande pour {primary.candidate.name} : "
                         f"{established} établie(s), {unknown} inconnue(s), "
                         f"{incompatible} incompatible(s) (DÉCLARÉE = dit par le fournisseur) :")
            lines.extend(checks)
        if proofs:
            lines.append(f"   Preuves de {primary.candidate.name} :")
            lines.extend(_proofs(primary.candidate, dict(primary.values)))
    lines.extend(_extension_lines(result.extensions))
    lines.extend(_model_lines(result.models))
    helpers = sorted(result.helpers, key=lambda item: (
        -len(set(item.capabilities) & set(needs.capabilities)), item.id))[:4]
    if helpers:
        lines.append("Aides déjà installées pour l'agent : " + ", ".join(
            f"{item.name} ({', '.join(LABELS[cap] for cap in item.capabilities if cap in needs.capabilities)})"
            for item in helpers))
    lines.extend(_residency_lines(result))
    if result.excluded:
        lines.append("Écartés : " + " ; ".join(f"{name} ({reason})"
                                                for name, reason in result.excluded[:8]))
    if result.discovery.pending:
        pending = result.discovery.pending
        lines.append(f"Non vérifiés, à examiner (ni classés ni écartés) ({len(pending)}) : "
                     + " ; ".join(f"{name} ({reason})" for name, reason in pending[:6]))
    if result.discovery.rejected:
        rejected = result.discovery.rejected
        lines.append(f"Trouvés mais hors sujet ({len(rejected)}) : " + " ; ".join(
            f"{name} ({reason})" for name, reason in rejected[:6])
            + (" …" if len(rejected) > 6 else ""))
    lines.extend(f"Limite : {item}." for item in result.limits)
    lines.append("Sources : " + " ; ".join(
        f"{source['name']} — {source['status']}" + (f", {source['count']} candidat(s)"
                                                    if source.get("count") else "")
        + (f", données du {source['verified_at']}" if source.get("verified_at") else "")
        for source in result.discovery.sources) + ".")
    if result.discovery.queries:
        named = any("noms cités" in item for item in result.discovery.queries)
        lines.append(f"Envoyé sur le réseau ({'mots génériques et noms cités dans ta demande' if named else 'mots génériques seulement'}, {result.discovery.network_calls}"
                     " requête(s)) : " + " ; ".join(result.discovery.queries) + ".")
    return lines


def _residency_lines(result: Recommendation) -> list[str]:
    """Où tournent les solutions proposées, au regard de la résidence exigée : en local,
    hébergé admis sous conditions, ou exclu (raison écrite par la règle qui l'a écarté)."""

    needs = result.needs
    if not (needs.local_only or needs.data_region or needs.excluded_jurisdictions
            or needs.cloud_allowed):
        return []
    local, hosted, unknown = [], [], []
    for route in result.routes[:5]:
        for scored in [route.primary, *[item for _, item in route.parts]]:
            delivery = scored.candidate.delivery
            # Seule une livraison déclarée locale l'est ; une livraison inconnue ne l'est pas.
            target = hosted if delivery == "saas" else local if delivery in {
                "local", "self_hosted", "library"} else unknown
            if scored.candidate.name not in target:
                target.append(scored.candidate.name)
    excluded = [name for name, reason in result.excluded
                if "service tiers" in reason or "CLOUD Act" in reason]
    zone = needs.data_region or "exigée"
    return ["Résidence des données — "
            + ("local exigé" if needs.local_only else
               f"cloud admis seulement sous conditions (zone {zone}, contrat)"
               if needs.cloud_allowed or needs.data_region else "pas de cloud exclu")
            + " : en local (ton serveur) : " + (", ".join(local[:8]) or "aucun")
            + " ; hébergé, admis seulement si les conditions sont prouvées : "
            + (", ".join(hosted[:8]) or "aucun")
            + (" ; hébergement inconnu, à vérifier : " + ", ".join(unknown[:8])
               if unknown else "")
            + " ; exclus : " + (", ".join(excluded[:8]) or "aucun") + "."]


def _extension_lines(extensions: Any) -> list[str]:
    if extensions is None:
        return []
    lines = []
    shown, per_need = [], {}
    for item in sorted(extensions.items, key=lambda item: item.status != "recommandé"):
        key = (item.kind, item.platform, item.purpose)
        per_need[key] = per_need.get(key, 0) + 1
        if per_need[key] <= 3:       # la recommandée et deux alternatives par besoin
            shown.append(item)
    for item in shown[:10]:
        facts = " ; ".join(f"{fact.label} : {fact.value}" for fact in item.facts[:3])
        lines.append(f"   - {item.name} ({item.kind} pour {item.platform}, {item.purpose}) — "
                     f"{item.status} ; compatibilité {item.compatibility}"
                     + (f" ; {facts}" if facts else "") + (f" — {item.ref}" if item.ref else ""))
    if lines:
        lines.insert(0, "Extensions, plugins, skills et MCP (rien n'est installé ; « recommandé » "
                        "= compatibilité vérifiée et la plus adoptée, fait observé et non note "
                        "de qualité) :")
    lines.extend(f"Limite des extensions : {note}." for note in extensions.notes)
    return lines


def _model_lines(models: Any) -> list[str]:
    if models is None:
        return []
    lines = ["Modèles IA (moteur de sélection de Polvito, aucun modèle appelé) :"]
    for step in models.steps:
        if not step.needs_model:
            lines.append(f"   - {step.step} : aucun modèle — {step.reason}")
            continue
        if step.profile is None:
            lines.append(f"   - {step.step} : {step.reason}")
            continue
        lines.append(f"   - {step.step} : {step.profile} ({step.model}) — {step.reason} ; "
                     f"{step.basis}" + (f" ; ensuite : {', '.join(step.others)}"
                                        if step.others else ""))
    if models.accessible:
        lines.append("   Modèles accessibles et qualifiés : " + ", ".join(models.accessible))
    lines.extend(f"   Note : {note}." for note in models.notes)
    return lines


_LEVEL_TEXT = {"A": "évidente", "B": "départagée par des preuves",
               "C": "dépend d'un besoin à préciser"}


def _decision_lines(decision: Any) -> list[str]:
    if decision is None:
        return []
    lines = [f"Décision niveau {decision.level} ({_LEVEL_TEXT[decision.level]}) : "
             + ("par défaut " if decision.level == "C" else "") + _route_names(decision.choice)
             + (f" — conditionnelle : {len(decision.choice.conditions)} condition(s) non "
                "prouvée(s), voir la proposition" if decision.choice.conditions else "")
             + "."]
    if decision.checks:
        lines.append("Vérification ciblée : " + " ; ".join(decision.checks) + ".")
    if decision.evidence:
        lines.append("Preuves décisives : " + " ; ".join(decision.evidence) + ".")
    if decision.eliminated:
        lines.append("Finalistes écartés : " + " ; ".join(
            f"{name} ({reason})" for name, reason in decision.eliminated[:6]) + ".")
    if decision.level == "C":
        lines.append(f"Question décisive : {decision.question}")
        alternative = decision.alternative

        def hosted(route: Any) -> bool:
            return route.primary.candidate.delivery == "saas" and not route.built

        if hosted(alternative) == hosted(decision.choice):
            when = "proche, à comparer sur le point de la question"
        else:
            when = ("préférable si tu veux le moins d'administration possible (plateforme "
                    "hébergée)" if hosted(alternative) else
                    "préférable si tu veux garder la maîtrise du code et de l'hébergement")
        lines.append(f"Autre option, {when} : {_route_names(alternative)}. "
                     "Hypothèses : " + " ; ".join(decision.hypotheses) + ".")
    return lines


def _block_name(candidate: Candidate) -> str:
    """Nom joint à la demande d'un run : court et sans phrase, sinon son identifiant (une
    source peut être fournie par n'importe qui ; sa description n'y entre jamais)."""

    name = candidate.name
    if len(name) <= 40 and _SAFE_NAME.match(name):
        return name
    ident = candidate.id.split(":", 1)[-1]
    return ident if _ID.match(ident) else "outil sans nom sûr"


def _block_route(route: Route) -> str:
    primary = _block_name(route.primary.candidate) + (" (sur mesure)" if route.built else "")
    return " + ".join([primary, *[_block_name(item.candidate) for _, item in route.parts]])


def request_block(result: Recommendation) -> str:
    """Bloc joint à la demande confirmée : la proposition, ses alternatives, ce qui reste à
    confirmer. Rien ici n'autorise une installation, une connexion ou une dépense."""

    if not result.routes:
        return ""
    best = result.routes[0]
    decision = result.decision
    if decision is not None:
        best = decision.choice
        if decision.level == "C":
            lines = [BLOCK_HEAD, "- Proposition par défaut : " + _block_route(best)
                     + " ; autre option : " + _block_route(decision.alternative),
                     "- À préciser pour trancher : " + decision.question,
                     "- Hypothèses : choix réversible (rien n'est créé ni souscrit) ; "
                     + decision.hypotheses[1] if len(decision.hypotheses) > 1 else
                     "- Hypothèses : choix réversible (rien n'est créé ni souscrit)"]
        else:
            lines = [BLOCK_HEAD, "- Proposition : " + _block_route(best)
                     + f" (décision {decision.level})"]
            if decision.evidence:
                lines.append("- Preuves décisives : " + " ; ".join(decision.evidence))
        rest = [route for route in result.routes if route is not best
                and route is not decision.alternative][:0 if decision.level == "C" else 2]
    elif len(result.top_group) > 1:
        lines = [BLOCK_HEAD, "- Proposition : à choisir parmi " + " ; ".join(
            _block_route(route) for route in result.top_group[:3])
            + " (preuves insuffisantes pour départager)"]
        rest = [route for route in result.routes if route not in result.top_group][:2]
    else:
        lines = [BLOCK_HEAD, "- Proposition : " + _block_route(best)]
        rest = result.routes[1:3]
    if rest:
        lines.append("- Alternatives : " + " ; ".join(_block_route(route) for route in rest))
    blockers = list(dict.fromkeys(blocker for scored in [best.primary, *[p for _, p in best.parts]]
                                  for blocker in scored.blockers
                                  if not blocker.startswith("nécessite ")))
    lines.extend(f"- Décision : {item}" for item in result.decisions[:2])
    why = _strengths(best.primary)
    if why:
        lines.append(f"- Pourquoi : {_block_name(best.primary.candidate)}, {why}")
    if blockers:
        lines.append("- À confirmer : " + "; ".join(blockers[:4]))
    if result.limits:
        lines.append("- Limite : " + result.limits[0])
    lines.append("- Installation, compte, dépense ou connexion : seulement avec ton accord.")
    return "\n".join(lines)


def as_dict(result: Recommendation) -> dict[str, Any]:
    return {
        "level": result.needs.level, "needs": list(result.needs.capabilities),
        "optional": list(result.needs.optional),
        "main": result.needs.main, "weights": dict(result.needs.weights),
        "decisions": result.decisions, "excluded": result.excluded, "limits": result.limits,
        "rejected": result.discovery.rejected, "pending": result.discovery.pending,
        "top_group": [_route_names(route) for route in result.top_group],
        "sources": result.discovery.sources, "queries": result.discovery.queries,
        "network_calls": result.discovery.network_calls,
        "extensions": None if result.extensions is None else {
            "items": [{**{k: v for k, v in vars(item).items() if k != "facts"},
                       "facts": [vars(fact) for fact in item.facts]}
                      for item in result.extensions.items],
            "notes": list(result.extensions.notes)},
        "models": None if result.models is None else {
            "steps": [vars(step) for step in result.models.steps],
            "accessible": list(result.models.accessible), "notes": list(result.models.notes)},
        "routes": [{"names": _route_names(route), "score": round(route.score, 3),
                    "confidence": round(route.confidence, 3), "uncovered": list(route.uncovered),
                    "primary": route.primary.candidate.as_dict(),
                    "parts": [{"need": cap, "candidate": item.candidate.as_dict(),
                               "blockers": list(item.blockers)} for cap, item in route.parts],
                    "blockers": list(route.primary.blockers),
                    "conditions": list(route.conditions),
                    "requirements": dict(zip(("incompatible", "established", "unknown"),
                                             tally(route.primary.candidate)))}
                   for route in result.routes[:8]],
    }


def run_tools_command(arguments: Sequence[str], out: Any = print) -> int:
    """`potato tools "<besoin>" [--workspace D] [--discover] [--json]` : lecture seule."""

    import argparse
    import json
    from pathlib import Path

    if list(arguments)[:1] == ["run"]:
        return _run_plan_command(list(arguments)[1:], out)
    parser = argparse.ArgumentParser(prog="polvito tools", description=(
        "Compare outils, plateformes et combinaisons pour un besoin, avec leurs preuves. "
        "Aucun modèle appelé, rien n'est installé ni connecté."))
    parser.add_argument("request", nargs="+")
    parser.add_argument("--workspace", default=".")
    parser.add_argument("--runtime-root", default=None)
    parser.add_argument("--discover", action="store_true", help=(
        "découvrir et vérifier en ligne : Wikipedia, Wikidata, GitHub, npm, MCP et sites "
        "officiels (requêtes bornées ; seuls des mots génériques sont envoyés, plus, avec "
        "--reason, les noms de logiciels ou de règlements écrits dans la demande)"))
    parser.add_argument("--reason", nargs="?", const=3, type=int, default=0, help=(
        "demande détaillée : un modèle choisi par Polvito lit ses exigences et rédige une "
        "synthèse contrôlée, au plus 3 appels sous Governor (0 par défaut) ; seule la "
        "demande est envoyée au modèle"))
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--json", action="store_true")
    options = parser.parse_args(list(arguments))
    workspace = Path(options.workspace).resolve()
    runtime = Path(options.runtime_root) if options.runtime_root else None

    def router() -> Any:
        from tool_models import real_router

        return real_router(workspace, runtime or workspace)

    context = Context(workspace=workspace, runtime_root=runtime, network=options.discover,
                      models=router)
    text = " ".join(options.request)
    level = "discover" if options.discover else "compare"
    started = time.monotonic()
    result = recommend(text, context, level=level)
    reasoning, limits = _reasoned(text, result, context, level, options, router, workspace)
    if reasoning is not None:
        result = reasoning[1]
    network = (f"réseau : {result.discovery.network_calls} requête(s) HTTP pour "
               f"{len(result.discovery.queries)} recherche(s)")
    if options.json:
        data = as_dict(result)
        data["reasoning"] = None if reasoning is None else _reasoning_dict(reasoning[0])
        if reasoning is not None and reasoning[0].calls and data.get("models"):
            # Les modèles listés sont proposés ; l'analyse, elle, en a réellement appelé.
            data["models"]["notes"] = [
                f"les modèles ci-dessus sont proposés, pas appelés ; l'analyse a fait "
                f"{reasoning[0].calls} appel(s) de modèle" if "aucun modèle" in note else note
                for note in data["models"]["notes"]]
        data["model_calls"] = 0 if reasoning is None else reasoning[0].calls
        data["limits_reasoning"] = limits
        data["seconds"] = round(time.monotonic() - started, 1)
        out(json.dumps(data, ensure_ascii=False, indent=1, default=str))
        return 0
    lines = render(result, limit=options.limit) or [
        "Aucun besoin d'outil reconnu dans la demande."]
    if reasoning is not None and reasoning[0].calls:
        lines[0] = lines[0].replace("aucun modèle appelé", f"{reasoning[0].calls} appel(s) de "
                                                         "modèle (voir l'analyse)")
        lines = [line.replace("Note : aucun modèle n'a été appelé pour cette recommandation.",
                              "Note : les modèles ci-dessus sont proposés, pas appelés ; "
                              "l'analyse ci-dessous a appelé un modèle.") for line in lines]
    from tool_reasoning import render as render_reasoning

    if reasoning is not None and reasoning[0].synthesis:
        from tool_reasoning import reconcile

        if reconcile(reasoning[0], result)["status"] in {"outside", "none_fits"}:
            # Le classement n'est plus présenté comme un choix : l'analyse n'en retient aucun.
            lines = [re.sub(r"^Décision niveau [ABC] \([^)]*\) : (?:par défaut )?",
                            "Classement indicatif, non retenu par l'analyse : ", line)
                     for line in lines]
        lines[1:1] = [_final_line(reasoning[0], result)]
    elif limits:
        # Sans modèle, une demande détaillée n'a pas été lue en entier : dit d'abord.
        lines[1:1] = ["RECOMMANDATION PARTIELLE (sans modèle) : les exigences particulières de "
                      "la demande ne sont pas appliquées au classement ci-dessous ; ne la "
                      "prends pas pour complète (voir la limite en fin de réponse)."]
    if reasoning is not None:
        lines += render_reasoning(reasoning[0])
        lines += _plan_lines(reasoning[0], result)
    lines += [f"Limite : {item}" for item in limits]
    lines.append(f"Consommation : {network} ; durée {round(time.monotonic() - started, 1)} s.")
    for line in lines:
        out(line)
    return 0


def _plan_lines(reasoning: Any, result: Recommendation) -> list[str]:
    """Ce que le plan de recherche de l'analyse a fait trouver, vérifier ou rejeter."""

    from tool_web import PROPOSED_FACT, SECTOR_FACT

    plan = reasoning.plan or {}
    proposed = [name for name, _, _ in plan.get("candidates", ())]
    if not plan.get("categories") and not proposed:
        return []
    candidates = result.discovery.candidates
    sector = [item.name for item in candidates
              if any(fact.label == SECTOR_FACT for fact in item.facts)]
    verified = [item.name for item in candidates
                if any(fact.label == PROPOSED_FACT for fact in item.facts)]
    refused = list(dict.fromkeys(f"{name} ({reason})" for name, reason
                                 in result.discovery.rejected
                                 if name in proposed and name not in verified))
    return ["Plan de recherche de l'analyse : catégories "
            + (", ".join(f"« {item} »" for item in plan.get("categories", ())) or "aucune")
            + f" ; produits du secteur trouvés et établis par leur résumé : "
            + (", ".join(sector[:8]) or "aucun")
            + f" ; produits proposés par le modèle : {len(proposed)}, existence vérifiée : "
            + (", ".join(verified[:8]) or "aucun") + "."] + (
        ["Proposés par le modèle mais NON vérifiés (jamais classés) : "
         + " ; ".join(refused[:8]) + "."] if refused else [])


def _final_line(reasoning: Any, result: Recommendation) -> str:
    """La recommandation finale, une seule : classement (exigences appliquées) et analyse
    par modèle d'accord, ou leur désaccord expliqué."""

    from tool_reasoning import reconcile

    verdict = reconcile(reasoning, result)
    route = verdict.get("route")
    label = _route_names(route) if route is not None else "aucune proposition classée"
    conditional = bool(route is not None and route.conditions)
    tail = (" — CONDITIONNELLE : " + " ; ".join(route.conditions[:3]) if conditional
            else "") + ("" if reasoning.complete else
                        " — exigences impératives non toutes satisfaites (voir la couverture)")
    if verdict["status"] == "agree":
        return f"Recommandation finale : {label} (classement et analyse par modèle d'accord){tail}."
    if verdict["status"] == "model_preferred":
        return (f"Recommandation finale : {label} — retenue par l'analyse par modèle parmi les "
                f"propositions classées (le classement seul plaçait "
                f"{_route_names(verdict['ranked'])} devant){tail}.")
    if verdict["status"] == "none_fits":
        return (f"AUCUNE PROPOSITION CONFORME selon l'analyse par modèle "
                f"({verdict.get('why') or 'raison non donnée'}) ; la plus proche du classement, "
                f"seulement indicative : {label}{tail}. À trancher avec les questions "
                "décisives ci-dessous.")
    if verdict["status"] == "outside":
        return (f"DÉSACCORD EXPLIQUÉ : l'analyse par modèle propose {verdict['model']}, hors "
                f"des propositions classées ({verdict.get('why') or 'raison non donnée'}) ; "
                f"proposition classée : {label}{tail}. À trancher : aucune n'est présentée "
                "comme conforme.")
    return f"Recommandation finale : {label} (aucun choix rendu par l'analyse){tail}."


def _reasoned(text: str, result: Recommendation, context: Any, level: str, options: Any,
              router: Any, workspace: Any) -> tuple[Any, list[str]]:
    """Raisonnement par modèle si la demande est détaillée ET l'appel autorisé ; sinon
    la limite du mode sans modèle est dite."""

    from pathlib import Path

    from tool_reasoning import MAX_CALLS, Caller, is_complex, reason

    if result.needs.level is None or not is_complex(text):
        return None, []
    calls = max(0, min(int(options.reason or 0), MAX_CALLS))
    if not calls:
        return None, ["demande détaillée analysée sans modèle : ses contraintes particulières "
                      "(logiciel imposé, budget chiffré, pays et devise, réglementation) ne "
                      "sont pas lues par ce moteur ; `--reason` autorise jusqu'à 3 appels de "
                      "modèle sous Governor"]
    import potato

    runtime = Path(options.runtime_root) if options.runtime_root else potato._runtime_root()
    caller = Caller(router(), Path(workspace), runtime, calls)
    return reason(text, result, caller,
                  lambda needs: recommend(text, context, level=level, needs=needs)), []


def _reasoning_dict(reasoning: Any) -> dict[str, Any]:
    return {"requirements": [vars(item) for item in reasoning.requirements],
            "rejected": reasoning.rejected, "coverage": reasoning.coverage,
            "missing": reasoning.missing, "conflicts": reasoning.conflicts,
            "complete": reasoning.complete, "synthesis": reasoning.synthesis,
            "calls": reasoning.calls, "profile": reasoning.profile, "model": reasoning.model,
            "served": reasoning.served, "tokens": reasoning.tokens,
            "seconds": reasoning.seconds, "notes": reasoning.notes}


def _run_plan_command(arguments: Sequence[str], out: Any) -> int:
    """`potato tools run "<mission>" [--workspace D] [--yes]` : plan, puis étapes locales
    confinées seulement avec --yes. Une action sensible n'est jamais exécutée."""

    import argparse
    from pathlib import Path

    import potato
    from tool_actions import ExecutionRefused, build_plan, plan_lines
    from tool_execution import execute, result_lines

    parser = argparse.ArgumentParser(prog="polvito tools run", description=(
        "Plan d'outils pour une mission, puis exécution confinée sur une copie jetable du "
        "commit (avec --yes). Aucune installation ; le projet n'est jamais modifié."))
    parser.add_argument("request", nargs="+")
    parser.add_argument("--workspace", default=".")
    parser.add_argument("--runtime-root", default=None)
    parser.add_argument("--yes", action="store_true",
                        help="exécuter les étapes locales confinées du plan affiché")
    options = parser.parse_args(list(arguments))
    runtime = Path(options.runtime_root) if options.runtime_root else Path(
        potato._command_runtime_root())
    workspace = Path(options.workspace).resolve()
    plan = build_plan(" ".join(options.request), workspace, runtime)
    for line in plan_lines(plan):
        out(line)
    plan = _through_gate(plan, out, lambda: build_plan(" ".join(options.request), workspace,
                                                       runtime))
    if not options.yes or not plan["executable"]:
        if plan["executable"]:
            out("Rien n'est lancé sans --yes.")
        return 0 if plan["executable"] else 2
    from tool_consent import PLAN, bound_plan, cli_source, record as record_consent

    # --yes vaut réponse de celui qui tape la commande : terminal interactif ou script.
    consent = record_consent(runtime, PLAN, bound_plan(plan), cli_source())
    try:
        record = execute(plan, runtime, workspace, consent_id=consent["id"])
    except ExecutionRefused as error:
        out(f"Rien n'a été lancé : {error}.")
        return 2
    for line in result_lines(record):
        out(line)
    return 0 if record["status"] == "passed" else 1


def _gate_client() -> Any:
    """Décision produit (25 oct 2026) : aucune porte d'installation découverte d'office.
    Potato recommande et prépare la commande ; l'utilisateur décide et installe."""

    return None


def _through_gate(plan: dict, out: Any, rebuild: Any) -> dict:
    """Installation manquante et porte de confiance active : demande transmise ; la porte
    seule affiche l'opération et recueille Touch ID. --yes n'y change rien. Le plan est
    ensuite refait : Potato revérifie l'outil, jamais la parole de la porte."""

    action = next((item for item in plan["sensitive"]
                   if (item.get("operation") or {}).get("formula")), None)
    gate = _gate_client() if action else None
    if gate is None:
        return plan
    request_id = gate.submit(action["operation"]["formula"], "potato tools run", plan["request"])
    out(f"Demande {request_id} transmise à la porte de confiance (Touch ID requis).")
    result = gate.wait(request_id)
    out(f"Porte de confiance : {result.get('status')} — {result.get('detail')}.")
    return rebuild() if result.get("status") == "installed_verified" else plan
