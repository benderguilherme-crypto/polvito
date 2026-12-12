"""Extensions d'une solution recommandée : plugins, extensions d'IDE, skills d'agent, MCP.

Ce module complète une recommandation (tool_selection) APRÈS la décision : il ne cherche
des extensions que pour les solutions retenues (choix et alternative), seulement si la
découverte en ligne est permise, avec un budget propre et le cache commun (tool_web).

Chaque extension garde séparés :
- sa fonction réelle (établie par sa propre description, jamais par un mot isolé) ;
- sa compatibilité avec la plateforme : VÉRIFIÉE seulement par une règle technique de la
  source (dépendance déclarée « requires_plugins » de WordPress.org, registre Open VSX
  utilisé par Cursor), sinon INCONNUE ;
- son état : installé / connecté (observé localement), découvert, recommandé ;
- ses faits observés (installations, mise à jour, versions requises) — jamais une note.

Sources gratuites sans compte : WordPress.org (plugins WordPress et WooCommerce),
Open VSX (extensions d'IDE), GitHub (skills d'agent). Le Shopify App Store n'a pas d'API
publique : il est déclaré non consulté, rien n'est deviné. Rien n'est installé.
"""

from __future__ import annotations

import html
import re
import urllib.parse
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from typing import Any, Sequence

from tool_decision import _trusted
from tool_discovery import Context, Discovery, Fact, clean
from tool_needs import BASE_WEIGHTS, LABELS, Needs, capabilities_in, fold
from tool_web import _guarded, _json, _source, fetch

MAX_QUERIES = 4                      # budget propre des extensions, cache compris
STALE_DAYS = 365
# Ce qu'un plugin doit couvrir, et les mots génériques envoyés pour le chercher.
PURPOSES = {
    "payment": ("payment gateway", re.compile(r"\b(?:payment|payments|checkout|gateway)\b")),
    "security": ("security firewall", re.compile(r"\b(?:security|firewall|malware|two-factor|"
                                                 r"2fa|brute force)\b")),
    "analytics": ("analytics", re.compile(r"\banalytics\b")),
    "email": ("email marketing", re.compile(r"\b(?:email|newsletter)\b")),
}
_PURPOSE_LABELS = {**LABELS, "security": "sécurité"}
_LIST = re.compile(r"\b(?:awesome|curated list|collection of|list of)\b")


@dataclass(frozen=True)
class Extension:
    name: str
    kind: str                 # « plugin », « extension d'IDE », « skill d'agent », « serveur MCP »
    platform: str             # ce qu'elle étend
    purpose: str              # libellé du besoin couvert
    compatibility: str        # « vérifiée : … » ou « inconnue : … »
    status: str = "découvert"
    ref: str = ""
    facts: tuple[Fact, ...] = ()

    @property
    def verified(self) -> bool:
        return self.compatibility.startswith("vérifiée")


@dataclass
class Extensions:
    items: list[Extension] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)       # sources non consultées, limites

    def recommended(self) -> list[Extension]:
        return [item for item in self.items if item.status == "recommandé"]


def _int(value: Any) -> int:
    """Nombre fourni par une source : jamais une exception, jamais négatif."""

    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _fresh(day: str | None, today: date) -> bool:
    try:
        return (today - date.fromisoformat(str(day)[:10])).days <= STALE_DAYS
    except ValueError:
        return False


def _purposes(needs: Needs, platform: str) -> list[str]:
    """Besoins de la mission qu'un plugin de cette plateforme peut couvrir."""

    wanted = [key for key in ("payment", "analytics", "email") if key in needs.capabilities]
    if needs.weights.get("security", 0) > BASE_WEIGHTS["security"]:
        wanted.append("security")
    if platform == "wordpress":
        wanted = [key for key in wanted if key != "payment"]   # payer = WooCommerce
    else:
        # La sécurité d'un site WooCommerce se règle au niveau de WordPress (son socle).
        wanted = [key for key in wanted if key != "security"]
    return wanted


# --- WordPress.org ------------------------------------------------------------------------

def _wordpress(platform: str, purpose: str, context: Context, discovery: Discovery,
               today: date) -> list[Extension]:
    words, pattern = PURPOSES[purpose]
    query = f"{'woocommerce ' if platform == 'woocommerce' else ''}{words}"
    url = "https://api.wordpress.org/plugins/info/1.2/?" + urllib.parse.urlencode({
        "action": "query_plugins", "request[search]": query, "request[per_page]": 8,
        "request[fields][sections]": 0, "request[fields][description]": 0})
    name = "WordPress.org (plugins)"
    discovery.queries.append(f"{name} : « {query} »")
    found = _guarded(discovery, name, lambda: fetch(url, context, discovery, _json))
    if not found:
        return []
    result = []
    for plugin in (found[0].get("plugins") or [])[:8]:
        title = clean(html.unescape(str(plugin.get("name") or "")), 60)
        slug = clean(plugin.get("slug"), 80)
        text = fold(f"{title} {clean(html.unescape(str(plugin.get('short_description') or '')), 200)} "
                    + " ".join(map(str, (plugin.get("tags") or {}).keys())))
        if not slug or not pattern.search(text):
            discovery.rejected.append((title or slug, "fonction non établie par sa description"))
            continue
        declared = plugin.get("requires_plugins")
        requires = [clean(item, 40) for item in declared if isinstance(item, str)] \
            if isinstance(declared, list) else []
        if platform == "woocommerce":
            compatibility = ("vérifiée : dépend de WooCommerce (dépendance déclarée sur "
                             "WordPress.org)" if "woocommerce" in requires else
                             "inconnue : aucune dépendance WooCommerce déclarée")
        else:
            compatibility = "vérifiée : plugin de l'annuaire WordPress.org"
        ref = f"https://wordpress.org/plugins/{slug}/"
        updated = clean(plugin.get("last_updated"), 40)[:10] or None
        facts = [Fact("installations actives", f"{_int(plugin.get('active_installs'))}+",
                      "vérifié", "WordPress.org", ref, found[1])]
        if updated:
            facts.append(Fact("dernière mise à jour", updated, "vérifié", "WordPress.org", ref,
                              found[1]))
        needs_text = ", ".join(f"{key} {clean(plugin.get(field_), 12)}" for key, field_ in
                               (("WordPress ≥", "requires"), ("PHP ≥", "requires_php"))
                               if plugin.get(field_))
        if needs_text or requires:
            facts.append(Fact("prérequis", ", ".join(filter(None, [needs_text, *(
                f"plugin {clean(item, 40)}" for item in requires)])), "vérifié",
                "WordPress.org", ref, found[1]))
        if not _fresh(updated, today):
            discovery.rejected.append((title, f"non mis à jour depuis plus de {STALE_DAYS} jours"))
            continue
        result.append(Extension(title, "plugin", platform, _PURPOSE_LABELS.get(purpose, purpose),
                                compatibility, ref=ref, facts=tuple(facts)))
    _source(discovery, name, "lue", len(result), query=query)
    return result


# --- Open VSX (registre d'extensions de Cursor) -------------------------------------------

def _openvsx(technology: str, context: Context, discovery: Discovery) -> list[Extension]:
    url = "https://open-vsx.org/api/-/search?" + urllib.parse.urlencode(
        {"query": technology, "size": 6, "sortBy": "downloadCount", "sortOrder": "desc"})
    name = "Open VSX (extensions d'IDE)"
    discovery.queries.append(f"{name} : « {technology} »")
    found = _guarded(discovery, name, lambda: fetch(url, context, discovery, _json))
    if not found:
        return []
    wanted = fold(technology).replace(".", "")
    result = []
    for item in (found[0].get("extensions") or [])[:6]:
        ident = clean(f"{item.get('namespace')}.{item.get('name')}", 80)
        text = fold(f"{item.get('displayName') or ''} {clean(item.get('description'), 200)}")
        if wanted not in text.replace(".", "") or _LIST.search(text):
            discovery.rejected.append((ident, "fonction non établie par sa description"))
            continue
        ref = f"https://open-vsx.org/extension/{ident.replace('.', '/', 1)}"
        facts = (Fact("téléchargements", str(_int(item.get("downloadCount"))), "vérifié",
                      "Open VSX", ref, found[1]),)
        result.append(Extension(clean(item.get("displayName"), 60) or ident, "extension d'IDE",
                                technology, f"développement avec {technology}",
                                "vérifiée : registre Open VSX, celui qu'utilise Cursor",
                                ref=ref, facts=facts))
    _source(discovery, name, "lue", len(result), query=technology)
    return result


# --- GitHub : skills d'agent ---------------------------------------------------------------

def _skills(capability: str, context: Context, discovery: Discovery, today: date
            ) -> list[Extension]:
    from tool_needs import WEB_QUERIES

    words = WEB_QUERIES.get(capability, LABELS.get(capability, capability)).split()[0]
    query = f"{words} topic:agent-skills archived:false"
    url = "https://api.github.com/search/repositories?" + urllib.parse.urlencode(
        {"q": query, "sort": "stars", "per_page": 6})
    name = "GitHub (skills d'agent)"
    discovery.queries.append(f"{name} : « {query} »")
    found = _guarded(discovery, name, lambda: fetch(url, context, discovery, _json))
    if not found:
        return []
    result = []
    for repo in (found[0].get("items") or [])[:6]:
        title = clean(repo.get("name"), 60)
        description = clean(repo.get("description"), 300)
        if _LIST.search(fold(f"{title} {description}")):
            discovery.rejected.append((title, "liste de ressources, pas un composant"))
            continue
        if capability not in capabilities_in(description):
            discovery.rejected.append((title, "fonction non établie par sa description"))
            continue
        pushed = clean(repo.get("pushed_at"), 40)[:10]
        if not _fresh(pushed, today):
            continue
        ref = clean(repo.get("html_url"), 200)
        topics = {str(item).lower() for item in repo.get("topics") or []}
        compatibility = ("inconnue : format Claude Code déclaré par l'auteur (claude-skills), "
                         "SKILL.md non vérifié" if topics & {"claude-skills", "claude-code"}
                         else "inconnue : agent visé non précisé")
        facts = (Fact("adoption", f"{_int(repo.get('stargazers_count'))} étoiles GitHub",
                      "vérifié", "GitHub", ref, found[1]),
                 Fact("dernière activité", pushed, "vérifié", "GitHub", ref, found[1]))
        result.append(Extension(title, "skill d'agent", "agents de code",
                                LABELS.get(capability, capability), compatibility, ref=ref,
                                facts=facts))
    _source(discovery, name, "lue", len(result), query=query)
    return result


# --- Assemblage ----------------------------------------------------------------------------

def _platforms(route: Any) -> list[str]:
    ids = {route.primary.candidate.id, *[item.candidate.id for _, item in route.parts]}
    if "woocommerce" in ids:
        ids.add("wordpress")       # WooCommerce est un plugin WordPress : même socle
    return [name for name in ("woocommerce", "wordpress", "shopify") if name in ids]


def _pick(items: list[Extension]) -> list[Extension]:
    """Par besoin : recommandé = compatibilité vérifiée, la plus adoptée (fait observé,
    affiché comme tel) ; sinon tout reste « découvert »."""

    def adoption(item: Extension) -> int:
        for fact in item.facts:
            digits = re.sub(r"\D", "", fact.value.split(" ")[0])
            if fact.label in {"installations actives", "téléchargements", "adoption"} and digits:
                return int(digits)
        return 0

    chosen: dict[tuple[str, str], Extension] = {}
    for item in sorted(items, key=lambda entry: -adoption(entry)):
        key = (item.platform, item.purpose)
        if item.verified and key not in chosen:
            chosen[key] = item
    return [Extension(**{**vars(item), "status": "recommandé"}) if chosen.get(
        (item.platform, item.purpose)) is item else item for item in items]


def extensions_for(result: Any, context: Context) -> Extensions:
    """Extensions des solutions retenues ; serveurs MCP déjà connectés toujours montrés
    (les skills installés le sont déjà comme « aides » de l'agent)."""

    out = Extensions()
    needs, discovery = result.needs, result.discovery
    local = [Extension(item.name, "serveur MCP", "agents de code", ", ".join(
                LABELS.get(cap, cap) for cap in item.capabilities if cap in needs.capabilities),
                "vérifiée : déjà configuré sur cette machine", status="connecté")
             for item in discovery.candidates if item.kind == "mcp"
             and item.availability == "connected"
             and set(item.capabilities) & set(needs.capabilities)]
    out.items.extend(local)
    decision = getattr(result, "decision", None)
    if decision is None or not context.network:
        if decision is not None:
            out.notes.append("plugins et extensions non cherchés en ligne (--decouvrir)")
        return out
    routes = [route for route in (decision.choice, decision.alternative) if route is not None]
    today = datetime.fromtimestamp(context.now(), tz=timezone.utc).date()
    # Le plafond de la recommandation reste un plafond : les extensions prennent ce qui en
    # reste, au plus MAX_QUERIES requêtes (le budget par défaut prévoit cette marge).
    context = replace(context, max_requests=min(context.max_requests,
                                                discovery.network_calls + MAX_QUERIES))
    found: list[Extension] = []
    for route in routes:
        for platform in _platforms(route):
            if platform == "shopify":
                out.notes.append("apps Shopify non consultées : le Shopify App Store n'a pas "
                                 "d'API publique ; rien n'est deviné")
                continue
            for purpose in _purposes(needs, platform):
                found += _wordpress(platform, purpose, context, discovery, today)
        # Seul un nom du catalogue livré avec Potato (public) part vers Open VSX ; un nom
        # venu d'une source locale du projet reste local.
        if route.built and _trusted(route.primary.candidate):
            found += _openvsx(route.primary.candidate.name, context, discovery)
    if needs.main:
        found += _skills(needs.main, context, discovery, today)
    out.items.extend(_pick(found))
    if routes and not any(_platforms(route) or route.built for route in routes):
        out.notes.append("solution retenue sans système de plugins connu des sources consultées")
    return out
