"""Comparer les candidats et recommander une combinaison d'outils, sans modèle.

Chaque candidat est noté sur les critères de la mission (tool_needs : poids adaptés aux
mots de la demande et aux décisions confirmées). Une valeur inconnue n'est jamais tenue
pour bonne : elle compte pour un a priori prudent et baisse la confiance. Une combinaison
part d'une solution principale (plateforme, framework sur mesure, outil) et complète les
besoins qu'elle ne couvre pas par des outils compatibles avec elle.

Exclusions dures, toujours expliquées : contraire à une décision de l'utilisateur, service
tiers quand les données doivent rester locales, payant quand la mission exige la gratuité.
« Utilisable maintenant » exige installé ou connecté, sans compte à créer ni coût inconnu ;
le reste est montré avec ce qui manque. Le résultat est une RECOMMANDATION argumentée,
jamais la preuve que le meilleur outil a été trouvé.

Preuves (V2) : une note du catalogue est une ESTIMATION — elle ne compte qu'à moitié et ne
vaut qu'une demi-certitude ; un fait vérifié (licence, site, activité) compte pleinement.
Les propositions dont l'écart tient dans l'incertitude forment un groupe de tête « non
départageables », jamais un classement précis inventé. Avec le réseau, les solutions
principales les mieux placées sont vérifiées en ligne (tool_web.verify) puis renotées.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from tool_discovery import Candidate, Context, Discovery, discover
from tool_needs import (BASE_WEIGHTS, CRITERIA_LABELS, IMPLIES, IMPLIES_READY, LABELS, Needs,
                        analyse, fold)

PRIOR = 0.4                 # valeur prudente d'un critère inconnu
# Part de l'écart à l'a priori retenue, et poids dans la confiance, selon la preuve.
TRUST = {"vérifié": 1.0, "déclaré par le fournisseur": 0.75, "estimé (catalogue Potato)": 0.5,
         "déclaré par la source fournie": 0.5}
LEVEL = {"high": 1.0, "medium": 0.6, "low": 0.2}
BURDEN = {"low": 1.0, "medium": 0.6, "high": 0.2}
COST = {"free": 1.0, "included": 1.0, "freemium": 0.7, "usage": 0.5, "subscription": 0.4,
        "variable": 0.4}
AVAILABILITY = {"installed": 1.0, "connected": 1.0, "known": 0.6, "discovered": 0.3}
PRODUCT_MAINS = {"storefront", "site", "business_app"}
BLOCK_HEAD = "[Outils proposés par Polvito : recommandation à confirmer, informative]"
_THIRD_PARTY = {"saas"}


@dataclass(frozen=True)
class Scored:
    candidate: Candidate
    score: float
    confidence: float
    values: Mapping[str, float | None]
    blockers: tuple[str, ...]


@dataclass(frozen=True)
class Route:
    primary: Scored
    parts: tuple[tuple[str, Scored], ...]      # (capacité, outil) hors principale
    uncovered: tuple[str, ...]
    score: float
    confidence: float
    built: bool                                 # le besoin principal est à développer
    unverified: tuple[str, ...] = ()            # couverture ni établie ni exclue
    # Conditions non prouvées qui empêchent de dire la proposition conforme (intégration
    # imposée non vérifiée, zone d'hébergement à vérifier…) : toujours affichées.
    conditions: tuple[str, ...] = ()
    imposed: tuple[str, ...] = ()               # produits imposés tenant un rôle, hors sources


@dataclass
class Recommendation:
    needs: Needs
    discovery: Discovery
    routes: list[Route] = field(default_factory=list)
    excluded: list[tuple[str, str]] = field(default_factory=list)
    decisions: list[str] = field(default_factory=list)
    limits: list[str] = field(default_factory=list)
    helpers: list[Candidate] = field(default_factory=list)   # skills d'agent déjà installés
    top_group: list[Route] = field(default_factory=list)     # non départageables en tête
    decision: Any = None                                      # tool_decision.Decision
    extensions: Any = None                                    # tool_plugins.Extensions
    models: Any = None                                        # tool_models.ModelAdvice


# --- décisions de l'utilisateur ---------------------------------------------------------

def _named(candidate: Candidate, folded: str) -> re.Match | None:
    names = {fold(candidate.name), candidate.id.split(":")[-1]}
    names = {name for name in names if len(name) >= 3 and name not in LABELS}
    pattern = "|".join(re.escape(name) for name in sorted(names, key=len, reverse=True))
    return re.search(rf"(?<![\w-])(?:{pattern})(?![\w-])", folded) if pattern else None


def user_decisions(text: str, candidates: Sequence[Candidate]) -> tuple[set[str], set[str]]:
    """Outils imposés et outils refusés, nommés dans la demande ou l'entretien confirmé."""

    folded = fold(text)
    chosen, refused = set(), set()
    for candidate in candidates:
        if not any(item.level == "declared" for item in candidate.evidence) and \
                candidate.availability not in {"installed", "connected"}:
            continue  # un nom trouvé par recherche n'est jamais une décision
        match = _named(candidate, folded)
        if not match:
            continue
        before = folded[max(0, match.start() - 14):match.start()]
        if re.search(r"(?:sans|pas de|pas d'|plutot que|without|no|not|excluding|hors)\s+$", before):
            refused.add(candidate.id)
        else:
            chosen.add(candidate.id)
    return chosen, refused


# --- notes --------------------------------------------------------------------------------

def _compatibility(candidate: Candidate, ecosystems: Sequence[str]) -> float | None:
    if not ecosystems:
        return None
    if "any" in candidate.works_with or candidate.ecosystem in ecosystems or \
            set(candidate.works_with) & set(ecosystems):
        return 1.0
    return 0.3 if candidate.ecosystem or candidate.works_with else None


def _blockers(candidate: Candidate) -> tuple[str, ...]:
    blockers = []
    if candidate.availability not in {"installed", "connected"}:
        blockers.append("à installer ou connecter (avec ton accord)")
    if candidate.account:
        blockers.append("compte à créer")
    if candidate.cost == "unknown":
        blockers.append("prix inconnu")
    elif candidate.cost not in {"free", "included"}:
        blockers.append({"freemium": "offre gratuite limitée, au-delà payant",
                         "usage": "facturé à l'usage", "subscription": "abonnement",
                         "variable": "coût variable"}[candidate.cost] + " (prix non vérifié)")
    blockers.extend(f"nécessite {item}" for item in candidate.requires)
    if candidate.availability == "discovered":
        blockers.append("intégration et qualité non vérifiées")
    return tuple(blockers)


def score(candidate: Candidate, needs: Needs, *, fit: float, ecosystems: Sequence[str]) -> Scored:
    traits = candidate.traits
    values: dict[str, float | None] = {
        "fit": fit,
        "reliability": LEVEL.get(traits.get("reliability", "")),
        "security": LEVEL.get(traits.get("security", "")),
        "compatibility": _compatibility(candidate, ecosystems),
        "cost": COST.get(candidate.cost),
        "performance": LEVEL.get(traits.get("performance", "")),
        "maintenance": BURDEN.get(traits.get("maintenance", "")),
        "ease": LEVEL.get(traits.get("ease", "")),
        "automation": LEVEL.get(traits.get("automation", "")),
        "flexibility": LEVEL.get(traits.get("flexibility", "")),
        "scalability": LEVEL.get(traits.get("scalability", "")),
        "availability": AVAILABILITY[candidate.availability],
    }
    total = sum(needs.weights.values())
    known = points = 0.0
    for key, value in values.items():
        weight = needs.weights[key]
        if value is None:
            points += weight * PRIOR
            continue
        # Critères calculés ici (adéquation, compatibilité, disponibilité) : sûrs ; les
        # autres valent selon leur preuve, et une estimation reste proche de l'a priori.
        trust = TRUST.get(candidate.grades.get(key, ""), 1.0) if key in candidate.grades \
            else (1.0 if key in {"fit", "compatibility", "availability"} else 0.5)
        points += weight * (PRIOR + (value - PRIOR) * trust)
        known += weight * trust
    return Scored(candidate, points / total, known / total, values, _blockers(candidate))


# Fournisseurs de droit américain (soumis au CLOUD Act) : exclus quand la demande les exclut.
_US_VENDORS = ("google", "amazon", "aws", "microsoft", "azure", "ibm", "oracle", "openai",
               "adobe", "salesforce", "apple", "cloudflare", "vercel", "stripe", "airtable")


def _us_vendor(candidate: Candidate) -> bool:
    name = fold(f"{candidate.id} {candidate.name}")
    return any(re.search(rf"\b{vendor}\b", name) for vendor in _US_VENDORS)


def _imposed_for(needs: Needs, capability: str) -> str | None:
    return next((product for role, product in needs.imposed if role == capability), None)


def _is_product(candidate: Candidate, product: str) -> bool:
    wanted, name = fold(product), fold(candidate.name)
    return bool(wanted) and (name == wanted or re.search(rf"\b{re.escape(wanted)}\b", name)
                             is not None)


def _excluded_reason(candidate: Candidate, needs: Needs, refused: set[str]) -> str | None:
    if candidate.id in refused:
        return "écarté à ta demande"
    components = {fold(product) for _, product in needs.imposed}
    if any((_is_product(candidate, system) or fold(system) == fold(candidate.name))
           and fold(system) not in components for system in needs.integrations):
        return "système existant imposé, à intégrer : pas une solution candidate"
    if "us" in needs.excluded_jurisdictions and candidate.delivery in _THIRD_PARTY \
            and _us_vendor(candidate):
        return "fournisseur de droit américain (CLOUD Act), exclu par la demande"
    if needs.local_only and candidate.delivery in _THIRD_PARTY:
        return "envoie les données à un service tiers, alors qu'elles doivent rester locales"
    if needs.self_hosted and candidate.delivery in _THIRD_PARTY:
        return "service hébergé par un tiers, alors que tu veux héberger toi-même"
    if needs.zero_cost and candidate.cost in {"subscription", "usage", "variable"}:
        return "payant, alors que la mission demande la gratuité"
    return None


def _fits_with(part: Candidate, primary: Candidate) -> bool:
    """Compatibilité démontrée par une règle technique : composant universel déclaré
    (« any »), même écosystème, ou dépendance déclarée. Une technologie INCONNUE n'est
    compatible avec rien de spécifique : elle n'est jamais supposée (un produit trouvé
    dans une encyclopédie ne reçoit pas un hébergeur web au hasard)."""

    if "any" in part.works_with:
        return True
    if not primary.ecosystem:
        return False
    return part.ecosystem == primary.ecosystem or primary.ecosystem in part.works_with \
        or primary.ecosystem in part.requires


def _sector_established(candidate: Candidate) -> bool:
    from tool_web import SECTOR_FACT

    # Seule une source établit le secteur (résumé encyclopédique ou site officiel) ; une
    # proposition du modèle n'en est jamais une.
    return any(fact.label == SECTOR_FACT and fact.grade in {"vérifié",
                                                             "déclaré par le fournisseur"}
               for fact in candidate.facts)


def imposed_reason(product: str) -> str:
    return f"remplirait le rôle de {product}, imposé par la demande"


# --- combinaisons -----------------------------------------------------------------------

def recommend(text: str, context: Context, *, methodology: str | None = None,
              level: str | None = None, needs: Needs | None = None) -> Recommendation:
    needs = needs or analyse(text, methodology, level=level)
    if needs.categories or needs.proposed:
        # Plan de recherche du raisonnement : un budget réseau à part pour le secteur.
        from dataclasses import replace as _replace

        from tool_web import GUIDED_REQUESTS

        from tool_web import GUIDED_SECONDS

        context = _replace(context, max_requests=context.max_requests + GUIDED_REQUESTS,
                           deadline_seconds=context.deadline_seconds + GUIDED_SECONDS)
    if needs.checks or needs.budget:
        # Exigences à vérifier sur les candidats de tête : un budget réseau à part.
        from dataclasses import replace as _replace

        from tool_checks import CHECK_REQUESTS, CHECK_SECONDS

        context = _replace(context, max_requests=context.max_requests + CHECK_REQUESTS,
                           deadline_seconds=context.deadline_seconds + CHECK_SECONDS)
    found = discover(needs, context) if needs.level else Discovery([], [])
    result = _select(text, needs, found)
    if context.network and result.routes:
        # Les solutions principales les mieux placées sont vérifiées en ligne, puis renotées.
        from tool_verify import verify

        targets = [route.primary.candidate for route in result.routes[:context.verify_top]]
        updated = verify(targets, context, found)
        found.candidates = [updated.get(item.id, item) for item in found.candidates]
        result = _select(text, needs, found)
        if (needs.checks or needs.budget) and result.routes:
            # Ce que les candidats de tête FONT : chaque exigence conclue sur pièces.
            from tool_checks import check_candidates, targets

            updated = check_candidates(targets(result.routes), needs, context, found)
            found.candidates = [updated.get(item.id, item) for item in found.candidates]
            result = _select(text, needs, found)
    from tool_decision import decide

    if needs.data_region and any(item.delivery in _THIRD_PARTY for item in found.candidates):
        result.limits.append(f"données à garder dans la zone « {needs.data_region} » : la "
                             "région d'hébergement de chaque service tiers reste à vérifier "
                             "(non prouvée par les sources consultées)")
    result.decision = decide(result, context)
    if needs.level:
        from tool_models import advise_safely
        from tool_plugins import extensions_for

        # Après la décision : extensions des seules solutions retenues (budget propre),
        # puis modèles par le moteur de sélection existant, sans aucun appel.
        result.extensions = extensions_for(result, context)
        result.models = advise_safely(result, context.models)
    return result


def _select(text: str, needs: Needs, found: Discovery) -> Recommendation:
    result = Recommendation(needs, found)
    if needs.level is None:
        return result
    if not needs.capabilities:
        result.limits.append("aucune capacité reconnue dans la demande : précise ce que "
                             "l'outil doit faire (rien n'est deviné)")
        return result
    chosen, refused = user_decisions(text, found.candidates)
    by_id = {item.id: item for item in found.candidates}
    ecosystems = list(found.project.get("ecosystems") or [])
    for ident in sorted(chosen):
        result.decisions.append(f"{by_id[ident].name} : choisi par toi, respecté")
        if by_id[ident].ecosystem and by_id[ident].ecosystem not in ecosystems:
            ecosystems.append(by_id[ident].ecosystem)
    if ecosystems and found.project.get("ecosystems"):
        result.decisions.append("technologie du projet existant réutilisée en priorité : "
                                + ", ".join(found.project["ecosystems"]))
    usable: list[Candidate] = []
    for candidate in found.candidates:
        if candidate.kind == "skill":
            # Un skill aide l'agent à faire le travail ; il ne compose pas le produit.
            if set(candidate.capabilities) & set(needs.capabilities):
                result.helpers.append(candidate)
            continue
        reason = _excluded_reason(candidate, needs, refused)
        if reason:
            result.excluded.append((candidate.name, reason))
        else:
            usable.append(candidate)
    main = needs.main
    fixed_caps = {cap for ident in chosen for cap in by_id[ident].capabilities}
    primaries = [item for item in usable if main in item.capabilities
                 or (main in PRODUCT_MAINS and "custom_build" in item.capabilities)]
    anchors = {by_id[ident].ecosystem for ident in chosen if by_id[ident].ecosystem}
    if anchors or main in fixed_caps:
        # Une technologie choisie par l'utilisateur fixe l'écosystème de la solution.
        kept = [item for item in primaries if item.id in chosen or item.ecosystem in anchors
                or anchors & set(item.requires)]
        for item in primaries:
            if item not in kept:
                result.excluded.append((item.name, "autre choix que celui que tu as fait"))
        primaries = kept
    routes = []
    for primary in primaries:
        built = main not in primary.capabilities
        fit = 0.6 if built else 0.7 if main in primary.partial else 1.0
        if needs.categories and not _sector_established(primary):
            # Un secteur précis est demandé : un produit généraliste n'y est pas adapté
            # tant qu'une source ne l'établit pas (catégorie vérifiée ou produit vérifié).
            fit = min(fit, 0.6)
        scored_primary = score(primary, needs, fit=fit, ecosystems=ecosystems)
        covered = set(primary.capabilities) | ({main} if built else set())
        for capability in tuple(covered):
            covered |= set(IMPLIES.get(capability, ()))
        if not built:
            for capability in primary.capabilities:
                covered |= set(IMPLIES_READY.get(capability, ()))
        if primary.delivery == "saas":
            covered.add("hosting")  # un service hébergé n'appelle pas d'hébergeur
        elif primary.delivery == "unknown" and _sector_established(primary):
            # Produit du secteur au mode inconnu : aucun hébergeur n'est ajouté au hasard.
            covered.add("hosting")
        declared = any(fact.grade in {"estimé (catalogue Potato)", "déclaré par la source fournie"}
                       for fact in primary.facts)
        parts, uncovered, unverified, conditions, placeholders = [], [], [], [], []
        for capability, product in needs.imposed:
            if capability in covered and not _is_product(primary, product):
                # La solution couvre ce rôle par elle-même : le produit imposé reste à y brancher.
                conditions.append(f"{product} (imposé) pour « {LABELS.get(capability, capability)} » : "
                                  f"intégration à {primary.name} non vérifiée")
        for requirement in primary.requires:
            base = by_id.get(fold(requirement))
            if base is not None and base in usable:
                parts.append(("socle", score(base, needs, fit=1.0, ecosystems=ecosystems)))
                covered |= set(base.capabilities)
        for capability in needs.capabilities:
            if capability in covered:
                continue
            if capability in needs.optional and not (built or primary.kind == "framework"):
                continue  # une plateforme existante n'appelle pas ce composant
            # Une solution concurrente (même besoin principal) n'est jamais un composant.
            options = [item for item in usable if capability in item.capabilities
                       and item.id != primary.id and _fits_with(item, primary)
                       and main not in item.capabilities]
            forced = [item for item in options if item.id in chosen]
            options = forced or options
            product = _imposed_for(needs, capability)
            if product is not None:
                # Rôle tenu par un produit imposé : lui seul, jamais un autre à sa place.
                matching = [item for item in options if _is_product(item, product)]
                for item in options:
                    if item not in matching and (item.name, imposed_reason(product)) \
                            not in result.excluded:
                        result.excluded.append((item.name, imposed_reason(product)))
                options = matching
                if not options:
                    covered.add(capability)
                    placeholders.append(product)
                    conditions.append(f"{product} (imposé) pour « {LABELS.get(capability, capability)} » : "
                                      "intégration non vérifiée")
                    continue
            if not options:
                if capability not in needs.optional:
                    # Capacités déclarées : l'absence est connue ; découvert : elle reste à vérifier.
                    (uncovered if declared else unverified).append(capability)
                continue
            best = max((score(item, needs, fit=1.0, ecosystems=ecosystems) for item in options),
                       key=lambda item: (item.score, item.candidate.id))
            parts.append((capability, best))
            covered |= set(best.candidate.capabilities)
        members = [scored_primary, scored_primary] + [item for _, item in parts]
        value = sum(item.score for item in members) / len(members)
        value -= 0.1 * len(uncovered) + 0.04 * len(unverified)
        confidence = sum(item.confidence for item in members) / len(members)
        imposed_products = {fold(product) for _, product in needs.imposed}
        for system in needs.integrations:
            if fold(system) not in imposed_products:
                conditions.append(f"intégration à {system} (exigée) non vérifiée")
        if primary.delivery == "unknown" and _sector_established(primary):
            conditions.append(f"{primary.name} : mode d'hébergement inconnu (service hébergé "
                              "ou logiciel à installer), à vérifier")
        if needs.categories and not _sector_established(primary):
            conditions.append(f"{primary.name} : adéquation au secteur non établie par une "
                              "source")
        from tool_checks import INCOMPATIBLE, requirement_facts, status_of

        for ident, fact in requirement_facts(primary).items():
            if status_of(fact) == INCOMPATIBLE:
                conditions.append(f"INCOMPATIBLE avec {ident} selon {fact.ref or fact.source}")
        hosted = [item.candidate for item in members if item.candidate.delivery in _THIRD_PARTY]
        if hosted and (needs.data_region or needs.excluded_jurisdictions):
            conditions.append(
                "service hébergé (" + ", ".join(dict.fromkeys(item.name for item in hosted))
                + ") : " + (f"hébergement dans la zone « {needs.data_region} »"
                            if needs.data_region else "juridiction du fournisseur")
                + ", contrat de sous-traitance et juridiction à vérifier")
        routes.append(Route(scored_primary, tuple(parts), tuple(uncovered), value, confidence,
                            built, tuple(unverified), tuple(dict.fromkeys(conditions)),
                            tuple(dict.fromkeys(placeholders))))
    # Un secteur précis demandé : les produits établis pour ce secteur passent devant les
    # généralistes, qui restent des alternatives visibles (jamais un gagnant par défaut).
    tier = (lambda route: not _sector_established(route.primary.candidate)) \
        if needs.categories and any(_sector_established(route.primary.candidate)
                                    for route in routes) else (lambda route: False)
    from tool_checks import tally

    # Exigences vérifiées : une exigence impérative incompatible n'est jamais compensée par
    # une bonne note ; puis le nombre d'exigences établies (confirmées ou déclarées).
    checked = (lambda route: (tally(route.primary.candidate)[0] > 0,
                              -tally(route.primary.candidate)[1])) \
        if needs.checks or needs.budget else (lambda route: ())
    routes.sort(key=lambda route: (tier(route), *checked(route), -route.score,
                                   route.primary.candidate.id))
    result.routes = routes
    if routes:
        best = routes[0]
        # Écart plus petit que l'incertitude des deux propositions : non départageables.
        result.top_group = [route for route in routes if tier(route) == tier(best)
                            and checked(route) == checked(best)
                            and best.score - route.score
                            <= 0.02 + 0.1 * (1 - min(best.confidence, route.confidence))]
    _limits(result)
    return result


def _limits(result: Recommendation) -> None:
    limits = result.limits
    if not result.routes:
        limits.append("aucune solution trouvée pour le besoin principal "
                      f"({LABELS.get(result.needs.main, result.needs.main)}) dans les sources "
                      "consultées : la découverte externe (--decouvrir) peut en chercher")
        return
    best = result.routes[0]
    if len(result.top_group) > 1:
        limits.append(f"{len(result.top_group)} propositions de tête non départageables avec "
                      "ces preuves : le choix te revient")
    if best.confidence < 0.75:
        limits.append("plusieurs critères inconnus ou seulement estimés pour la proposition "
                      "retenue : confiance limitée")
    if any(fact.grade == "estimé (catalogue Potato)" for scored in
           [best.primary, *[p for _, p in best.parts]] for fact in scored.candidate.facts):
        limits.append("qualités estimées par le catalogue Polvito, non vérifiées par une source "
                      "indépendante")
    unknown = [CRITERIA_LABELS[key] for key in ("scalability", "performance", "security")
               if result.needs.weights[key] > BASE_WEIGHTS[key]
               and best.primary.values.get(key) is None]
    if unknown:
        limits.append("critères demandés sans aucune donnée : " + ", ".join(unknown))
    if best.uncovered:
        limits.append("besoins sans outil trouvé : " + ", ".join(
            LABELS.get(item, item) for item in best.uncovered))
    if any(str(source["status"]).startswith("non") and source["name"].startswith("sources web")
           for source in result.discovery.sources):
        limits.append("sources web non consultées (/outils --decouvrir) : d'autres solutions "
                      "peuvent exister")
