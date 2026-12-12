"""Décision à trois niveaux sur une recommandation d'outils (tool_selection), sans modèle.

- A, évidente : une seule proposition en tête — retenue, aucune recherche de plus ;
- B, départagée : plusieurs finalistes ; seules des PREUVES les séparent, jamais une note
  du catalogue. Règles appliquées dans l'ordre, chacune seulement si elle sépare les
  finalistes : site officiel invérifiable, projet sans activité récente, préférence dite
  par l'utilisateur (hébergé clé en main / maîtrise du code), nombre de composants à
  opérer quand la facilité d'administration compte, prix confirmé quand le coût compte.
  S'il en reste plusieurs et que le réseau est permis : UNE vérification ciblée groupée
  (le rôle de chaque finaliste dans son résumé Wikipedia), puis la même règle ;
- C, dépend de l'utilisateur : une question décisive, une option par défaut (le choix
  reste réversible : rien n'est installé ni souscrit) et ses hypothèses.

Les preuves qui ont décidé sont gardées et affichées. Aucun texte de page n'y entre.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from typing import Any, Callable

from tool_needs import BASE_WEIGHTS, LABELS

STALE_DAYS = 180
ROLE_FACT = "rôle (vérification ciblée)"
CATALOGUE = "connaissances Potato (déclarées)"


@dataclass
class Decision:
    level: str                                  # « A », « B » ou « C »
    choice: Any                                 # Route retenue (C : option par défaut)
    finalists: list[Any]
    evidence: list[str] = field(default_factory=list)       # preuves décisives
    eliminated: list[tuple[str, str]] = field(default_factory=list)
    checks: list[str] = field(default_factory=list)         # vérifications ciblées faites
    question: str | None = None
    alternative: Any = None
    hypotheses: list[str] = field(default_factory=list)


def _name(route: Any) -> str:
    primary = route.primary.candidate.name + (" (sur mesure)" if route.built else "")
    return " + ".join([primary, *[item.candidate.name for _, item in route.parts]])


def _fact(candidate: Any, label: str) -> Any:
    return next((fact for fact in candidate.facts if fact.label == label), None)


def _official(route: Any) -> bool | None:
    facts = [fact for fact in route.primary.candidate.facts if fact.label == "site officiel"]
    if any(fact.grade == "vérifié" for fact in facts):
        return True
    return False if facts else None


def _active(route: Any, today: date) -> bool | None:
    fact = _fact(route.primary.candidate, "dernière activité")
    if fact is None:
        return None
    try:
        return (today - date.fromisoformat(fact.value[:10])).days <= STALE_DAYS
    except ValueError:
        return None


def _hosted(route: Any) -> bool:
    return route.primary.candidate.delivery == "saas" and not route.built


def _operated(route: Any) -> int:
    """Composants à mettre en place et à tenir à jour soi-même (fait de composition)."""

    return 1 + len(route.parts) + (0 if _hosted(route) else 1)


def _priced(route: Any) -> bool:
    candidate = route.primary.candidate
    fact = _fact(candidate, "prix affichés")
    return (fact is not None and fact.grade == "déclaré par le fournisseur") or \
        candidate.grades.get("cost") == "vérifié"


def _trusted(candidate: Any) -> bool:
    return candidate.kind not in {"skill", "mcp"} and any(
        item.source == CATALOGUE for item in candidate.evidence)


def _role(route: Any, main: str) -> bool | None:
    candidate = route.primary.candidate
    if route.built:
        return None
    if any(fact.label == "rôle" and fact.grade == "vérifié" and main in fact.value
           for fact in candidate.facts):
        return True
    fact = _fact(candidate, ROLE_FACT)
    # Une confirmation ou une autre fonction établie départagent ; un silence ou une
    # homonymie laissent l'inconnu (rien n'est écarté faute de mots).
    if fact is None:
        return None
    if fact.value.startswith("confirmé"):
        return True
    return False if fact.value.startswith("autre rôle") else None


def _apply(survivors: list, decision: Decision, test: Callable[[Any], bool | None],
           reason: Callable[[Any], str], proof: str) -> list:
    """Garde ceux qui passent, si et seulement si la règle sépare les finalistes."""

    verdicts = [(route, test(route)) for route in survivors]
    passed = [route for route, verdict in verdicts if verdict is True]
    failed = [route for route, verdict in verdicts if verdict is False]
    if not passed or not failed:
        return survivors
    for route in failed:
        decision.eliminated.append((_name(route), reason(route)))
    decision.evidence.append(proof)
    return [route for route, verdict in verdicts if verdict is not False]


def _rules(result: Any, survivors: list, decision: Decision, today: date) -> list:
    needs = result.needs
    survivors = _apply(survivors, decision, _official,
                       lambda r: "site officiel non vérifiable (refusé ou injoignable)",
                       "site officiel joignable, vérifié le jour même")
    survivors = _apply(survivors, decision, lambda r: _active(r, today),
                       lambda r: f"dernière activité du projet au "
                                 f"{_fact(r.primary.candidate, 'dernière activité').value} "
                                 f"(plus de {STALE_DAYS} jours, vérifié sur GitHub)",
                       f"projet actif depuis moins de {STALE_DAYS} jours (GitHub)")
    if needs.prefers:
        wanted = needs.prefers == "hosted"
        survivors = _apply(survivors, decision, lambda r: _hosted(r) == wanted,
                           lambda r: "contraire à ta préférence : " + (
                               "plateforme hébergée clé en main" if wanted
                               else "maîtrise du code et de l'hébergement"),
                           "préférence confirmée : " + ("solution hébergée" if wanted
                                                        else "maîtrise du code"))
    if needs.weights["ease"] > BASE_WEIGHTS["ease"] or \
            needs.weights["maintenance"] > BASE_WEIGHTS["maintenance"]:
        fewest = min(_operated(route) for route in survivors)
        survivors = _apply(survivors, decision, lambda r: _operated(r) == fewest,
                           lambda r: f"{_operated(r)} composants à installer et tenir à jour, "
                                     f"contre {fewest} (facilité d'administration demandée)",
                           f"{fewest} composant(s) à opérer seulement (composition vérifiée)")
    if needs.weights["cost"] > BASE_WEIGHTS["cost"]:
        survivors = _apply(survivors, decision, _priced,
                           lambda r: "prix non confirmé alors que le coût compte",
                           "prix confirmé (page officielle ou licence vérifiée)")
    return survivors


def decide(result: Any, context: Any) -> Decision | None:
    if result.needs.level is None or not result.routes:
        return None
    group = list(result.top_group or result.routes[:1])
    if len(group) == 1:
        decision = Decision("A", group[0], group)
        decision.evidence.append("seule proposition en tête, sans concurrent à départager")
        return decision
    decision = Decision("B", None, group)
    today = datetime.fromtimestamp(context.now(), tz=timezone.utc).date()
    survivors = _rules(result, group, decision, today)
    main = result.needs.main
    if len(survivors) > 1 and context.network:
        # Seuls les noms du catalogue livré avec Potato partent vers Wikipedia : publics, et
        # liés à leur fiche. Un nom local (skill, MCP, source du dépôt) ou trouvé par
        # recherche ne part pas et ne gagne jamais de preuve par simple homonymie.
        targets = [route.primary.candidate for route in survivors
                   if not route.built and _role(route, main) is None
                   and _trusted(route.primary.candidate)]
        if targets:
            from tool_verify import confirm_roles

            updated = confirm_roles(targets, main, context, result.discovery)
            decision.checks.append(f"rôle « {LABELS.get(main, main)} » de "
                                   f"{', '.join(item.name for item in targets)} cherché dans "
                                   "Wikipedia (une requête groupée)")
            survivors = [replace(route, primary=replace(
                route.primary, candidate=updated.get(route.primary.candidate.id,
                                                     route.primary.candidate)))
                         for route in survivors]
    survivors = _apply(survivors, decision, lambda r: _role(r, main),
                       lambda r: f"rôle « {LABELS.get(main, main)} » non confirmé, son résumé "
                                 f"Wikipedia établit : "
                                 f"{_fact(r.primary.candidate, ROLE_FACT).value.split(': ', 1)[-1]}",
                       f"rôle « {LABELS.get(main, main)} » confirmé par Wikipedia")
    decision.finalists = survivors
    if len(survivors) == 1:
        decision.choice = survivors[0]
        return _integration_unknown(result, group, decision)
    return _conditional(result, survivors, decision)


def _integration_unknown(result: Any, group: list, decision: Decision) -> Decision:
    """Un choix ne peut pas être affirmé si l'intégration exigée par la mission (ERP,
    Google Workspace…) n'est vérifiée pour AUCUNE option : c'est l'information décisive
    qui manque. Une seule question, ciblée, et une option par défaut."""

    systems = result.needs.integrations
    if not systems or any(route.primary.values.get("compatibility") is not None
                          for route in group):
        return decision
    others = [route for route in group if route is not decision.choice]
    if not others:
        return decision
    different = [route for route in others if _hosted(route) != _hosted(decision.choice)]
    decision.level = "C"
    decision.alternative = (different or others)[0]
    names = ", ".join(systems)
    decision.question = (f"La solution doit s'intégrer à {names}, mais aucune option n'a de "
                         f"compatibilité vérifiée. Quel produit exact utilises-tu (nom, et s'il "
                         "offre une API) ? C'est l'information qui départagera.")
    decision.hypotheses = [
        "choix réversible à ce stade : rien n'est installé, créé ni souscrit",
        f"intégration à {names} non vérifiée pour cette option : à confirmer avant de choisir"]
    return decision


def _conditional(result: Any, survivors: list, decision: Decision) -> Decision:
    needs = result.needs
    decision.level = "C"
    hosted = [route for route in survivors if _hosted(route)]
    other = [route for route in survivors if not _hosted(route)]
    if hosted and other:
        easy = needs.weights["ease"] > BASE_WEIGHTS["ease"]
        decision.choice, decision.alternative = (hosted[0], other[0]) if easy or \
            survivors[0] in hosted else (other[0], hosted[0])
        decision.question = ("Préfères-tu une plateforme hébergée clé en main (abonnement, "
                             "peu d'administration) ou garder la maîtrise du code et de "
                             "l'hébergement (plus de travail technique) ?")
    else:
        decision.choice, decision.alternative = survivors[0], survivors[1]
        decision.question = ("Les finalistes ne se distinguent que par des estimations : un "
                             "budget, un outil déjà utilisé ou une intégration indispensable "
                             "permettrait de trancher. Lequel compte pour toi ?")
    decision.hypotheses = [
        "choix réversible à ce stade : rien n'est installé, créé ni souscrit",
        _unread_constraints(needs)]
    if decision.choice.primary.blockers:
        decision.hypotheses.append("avant usage : " + ", ".join(
            decision.choice.primary.blockers[:3]) + " — avec ton accord")
    return decision


def _unread_constraints(needs: Any) -> str:
    """Ce que le moteur sans modèle n'a PAS lu, dit tel quel : jamais « aucun besoin »
    quand la demande parle de budget, d'intégration ou d'hébergement."""

    unread = []
    if needs.weights.get("cost", 0) > BASE_WEIGHTS["cost"]:
        unread.append("budget mentionné mais non chiffré par ce moteur")
    if needs.integrations:
        unread.append("intégration à " + ", ".join(needs.integrations) + " non vérifiée")
    if needs.data_region:
        unread.append(f"résidence des données ({needs.data_region}) à vérifier")
    if not unread:
        return ("aucun budget, aucune intégration existante ni hébergement imposé reconnu "
                "par le moteur sans modèle (une contrainte formulée autrement peut lui "
                "échapper)")
    return "; ".join(unread)
