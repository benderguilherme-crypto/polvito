"""Découverte web et vérification des candidats : Wikipedia, Wikidata, GitHub, sites officiels.

Sources publiques, gratuites et sans compte : aucune clé, aucun abonnement. Seuls des mots
de capacité partent (``WEB_QUERIES``, ``TOPICS``), jamais la demande ni un document.

- Wikipedia (recherche, catégorie, résumé) dit le RÔLE d'un logiciel ou d'un service ; un
  titre dont le résumé n'établit pas le rôle est écarté avec son motif ;
- Wikidata donne les faits d'identité : site officiel, licence, version, dépôt de code ;
- GitHub (API publique) : licence, dernière activité, archivage — jamais la popularité
  comme note ;
- le site officiel : seulement « joignable ou non » et, sur la page de tarifs, les montants
  affichés avec leur période (déclarés par le fournisseur).

Tout contenu lu est une donnée non fiable : rien n'en est gardé hors des champs extraits,
aucun texte de page n'entre dans un affichage ou une demande. Une URL n'est appelée qu'en
https, vers une adresse publique (redirections comprises). Chaque requête compte dans un
budget (nombre et durée) ; les réponses analysées sont gardées en cache avec leur date.
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Sequence

from tool_discovery import (_ID, Candidate, Context, Discovery, Evidence, Fact, _date, clean,
                            slug)
from tool_needs import (TOPICS, WEB_QUERIES, Needs, capabilities_in, fold, roles_from_topics,
                        roles_in)


CACHE_TTL_DAYS = 14
TIMEOUT = 6
MAX_BYTES = 600_000
AGENT = "potato-tool-discovery/2 (local; read-only)"
WIKIPEDIA = "https://en.wikipedia.org/w/api.php"
WIKIDATA = "https://www.wikidata.org/w/api.php"
_LANGUAGES = {"php": "php", "python": "python", "ruby": "ruby", "java": "java",
              "javascript": "node", "typescript": "node", "node.js": "node", "go": "go",
              "c#": "dotnet", "elixir": "elixir"}
class UnsafeURL(ValueError):
    pass


class BudgetExceeded(RuntimeError):
    pass


def safe_url(url: str, resolver: Callable[..., Any] = socket.getaddrinfo) -> str:
    """https vers un nom public seulement : ni IP littérale, ni localhost, ni réseau privé."""

    try:
        parsed = urllib.parse.urlparse(str(url).strip())
        host = (parsed.hostname or "").lower()
        port = parsed.port or 443   # un port invalide lève ValueError : refusé, pas planté
    except ValueError:
        raise UnsafeURL("adresse invalide") from None
    if parsed.scheme != "https" or not host or parsed.username or parsed.password:
        raise UnsafeURL("adresse non https")
    try:
        ipaddress.ip_address(host)
        raise UnsafeURL("adresse IP littérale")
    except ValueError as error:
        if isinstance(error, UnsafeURL):
            raise
    if host == "localhost" or host.endswith((".local", ".localhost", ".internal")):
        raise UnsafeURL("nom local")
    vetted_addresses(host, port, resolver)
    return parsed.geturl()


def _public_ip(address: str) -> bool:
    """Adresse globale, y compris sous ses formes transposées en IPv6 (::ffff:a.b.c.d,
    NAT64 64:ff9b::/96, 6to4 2002::/16) ; une portée de lien (%) n'est jamais admise."""

    if "%" in address:
        return False
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        embedded = ip.ipv4_mapped or ip.sixtofour
        if embedded is None and ip in ipaddress.ip_network("64:ff9b::/96"):
            embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if embedded is not None and not embedded.is_global:
            return False
    return ip.is_global and not ip.is_multicast


def vetted_addresses(host: str, port: int, resolver: Callable[..., Any]) -> list[tuple]:
    """Une seule résolution, toutes ses réponses contrôlées : une réponse non publique
    refuse le nom entier. Rend (famille, adresse) des réponses, dans leur ordre."""

    try:
        answers = resolver(host, port, 0, socket.SOCK_STREAM)
    except (OSError, UnicodeError) as error:
        raise UnsafeURL(f"nom introuvable ({type(error).__name__})") from None
    vetted = [(item[0], item[4][0]) for item in answers]
    if not vetted or any(not _public_ip(str(address)) for _, address in vetted):
        raise UnsafeURL("adresse non publique")
    return list(dict.fromkeys(vetted))


def _pinned_connection(resolver: Callable[..., Any]) -> Callable[..., socket.socket]:
    """Remplace la résolution de http.client : la socket est ouverte vers une adresse IP
    contrôlée à cet instant, jamais vers un nom résolu à nouveau ailleurs."""

    def connect(address: tuple, timeout: Any = socket._GLOBAL_DEFAULT_TIMEOUT,
                source_address: Any = None, *args: Any, **kwargs: Any) -> socket.socket:
        host, port = address[0], address[1]
        last: OSError | None = None
        for _family, ip in vetted_addresses(host, port, resolver):
            try:
                return socket.create_connection((ip, port), timeout, source_address)
            except OSError as error:
                last = error
        raise last or OSError("aucune adresse joignable")

    return connect


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    """https seulement, TLS vérifié par la bibliothèque standard sur le VRAI nom (certificat
    et nom d'hôte), socket épinglée sur l'IP contrôlée."""

    def __init__(self, resolver: Callable[..., Any]) -> None:
        super().__init__(context=ssl.create_default_context())
        self.resolver = resolver

    def https_open(self, req):  # noqa: ANN001
        connect = _pinned_connection(self.resolver)

        def connection(host, **kwargs):  # noqa: ANN001
            made = http.client.HTTPSConnection(host, **kwargs)
            made._create_connection = connect
            return made

        return self.do_open(connection, req, context=self._context)


def _refuse(self, req):  # noqa: ANN001
    raise urllib.error.URLError("schéma refusé : https seulement")


# Sous-classes des gestionnaires par défaut : build_opener les REMPLACE (une classe sans
# lien serait ajoutée après eux et jamais atteinte). http, ftp, file et data refusés.
_REFUSE_PLAIN = tuple(type(f"_Refuse{base.__name__}", (base,), {f"{scheme}_open": _refuse})
                      for base, scheme in ((urllib.request.HTTPHandler, "http"),
                                           (urllib.request.FTPHandler, "ftp"),
                                           (urllib.request.FileHandler, "file"),
                                           (urllib.request.DataHandler, "data")))


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    max_redirections = 3

    def __init__(self, resolver: Callable[..., Any]) -> None:
        self.resolver = resolver

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        safe_url(urllib.parse.urljoin(req.full_url, newurl), self.resolver)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(context: Context, request: urllib.request.Request) -> Any:
    if context.opener is not None:
        return context.opener(request, timeout=TIMEOUT)
    # ProxyHandler({}) : aucun proxy de l'environnement n'est suivi (chemin non contrôlé).
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                         *(handler() for handler in _REFUSE_PLAIN),
                                         _SafeRedirect(context.resolver),
                                         _PinnedHTTPSHandler(context.resolver))
    return opener.open(request, timeout=TIMEOUT)


def _cache(context: Context) -> tuple[dict[str, Any], Any]:
    path = context.runtime_root / "tools" / "web-cache.json" if context.runtime_root else None
    data: dict[str, Any] = {}
    if path and path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
    return data, path


def fetch(url: str, context: Context, discovery: Discovery, parse: Callable[[bytes], Any]
          ) -> tuple[Any, str | None, bool]:
    """(résultat analysé, date, depuis le cache). Seul le résultat analysé est gardé."""

    cache, path = _cache(context)
    hit = cache.get(url)
    if hit and context.now() - hit.get("fetched_at", 0) < CACHE_TTL_DAYS * 86400:
        if hit.get("missing"):  # page absente, déjà constatée : pas de nouvelle requête
            raise urllib.error.HTTPError(url, hit["missing"], "absente (cache)", {}, None)
        return hit["data"], _date(hit["fetched_at"]), True
    if discovery.network_calls >= context.max_requests or \
            time.monotonic() > discovery.deadline:
        raise BudgetExceeded("budget de requêtes atteint")
    safe_url(url, context.resolver)
    discovery.network_calls += 1
    request = urllib.request.Request(url, headers={"User-Agent": AGENT,
                                                   "Accept-Language": "en"})
    try:
        with _open(context, request) as response:
            data = parse(response.read(MAX_BYTES))
    except urllib.error.HTTPError as error:
        error.close()
        if error.code in {404, 410} and path:
            cache[url] = {"fetched_at": context.now(), "missing": error.code}
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(cache), encoding="utf-8")
        raise
    now = context.now()
    if path:
        cache[url] = {"fetched_at": now, "data": data}
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(cache), encoding="utf-8")
    return data, _date(now), False


def _json(raw: bytes) -> Any:
    return json.loads(raw.decode("utf-8", errors="replace"))


def _source(discovery: Discovery, name: str, status: str, count: int = 0, **extra: Any) -> None:
    discovery.sources.append({"name": name, "status": status, "count": count, **extra})


def _guarded(discovery: Discovery, name: str, step: Callable[[], Any]) -> Any:
    try:
        return step()
    except BudgetExceeded:
        _source(discovery, name, "budget atteint (requête non faite)")
    except UnsafeURL as error:
        _source(discovery, name, f"refusée ({error})")
    except Exception as error:  # noqa: BLE001 — une source en panne n'invente rien
        _source(discovery, name, f"erreur ({type(error).__name__})")
    return None


# --- Wikipedia / Wikidata ----------------------------------------------------------------

def _query(params: dict[str, Any]) -> str:
    return WIKIPEDIA + "?" + urllib.parse.urlencode({**params, "format": "json",
                                                     "formatversion": 2})


def wikipedia_candidates(capability: str, context: Context, discovery: Discovery) -> list[Candidate]:
    term = WEB_QUERIES.get(capability)
    if not term:
        return []
    name = "Wikipedia (encyclopédie publique)"
    discovery.queries.append(f"{name} : « {term} »")
    titles: list[str] = []
    found = _guarded(discovery, name, lambda: fetch(_query(
        {"action": "query", "list": "search", "srsearch": term, "srlimit": 10,
         "srnamespace": 0}), context, discovery, _json))
    if found:
        titles += [item["title"] for item in found[0].get("query", {}).get("search", [])]
    found = _guarded(discovery, name, lambda: fetch(_query(
        {"action": "query", "list": "search", "srsearch": term, "srlimit": 1,
         "srnamespace": 14}), context, discovery, _json))
    category = (found[0].get("query", {}).get("search") or [{}])[0].get("title") if found else None
    if category:
        found = _guarded(discovery, name, lambda: fetch(_query(
            {"action": "query", "list": "categorymembers", "cmtitle": category,
             "cmlimit": 30, "cmtype": "page"}), context, discovery, _json))
        if found:
            titles += [item["title"] for item in found[0].get("query", {})
                       .get("categorymembers", []) if item.get("ns", 0) == 0]
    titles = [title for title in dict.fromkeys(titles) if not title.startswith(
        ("Comparison of", "List of"))][:20]
    if not titles:
        _source(discovery, name, "lue, aucun titre")
        return []
    found = _guarded(discovery, name, lambda: fetch(_query(
        {"action": "query", "prop": "extracts", "exintro": 1, "explaintext": 1,
         "exsentences": 3, "exlimit": 20, "titles": "|".join(titles)}), context, discovery, _json))
    if not found:
        return []
    extracts, date = {page.get("title"): page.get("extract") or ""
                      for page in found[0].get("query", {}).get("pages", [])}, found[1]
    kept = []
    for title in titles:
        if _concept(title, extracts.get(title, "")):
            discovery.rejected.append((title, "article sur une notion, pas un produit"))
            continue
        roles = roles_in(extracts.get(title, ""))
        if capability not in roles:
            discovery.rejected.append((title, "rôle non établi par son résumé Wikipedia"))
            continue
        kept.append((title, roles))
    facts = _wikidata([title for title, _ in kept], context, discovery)
    result = []
    for title, roles in kept:
        result.append(_from_wikipedia(title, roles, extracts[title], facts.get(title, {}), date))
    _source(discovery, name, "lue", len(result), query=term, category=category)
    return result


def _wikidata(titles: Sequence[str], context: Context, discovery: Discovery) -> dict[str, dict]:
    if not titles:
        return {}
    name = "Wikidata (faits publics)"
    found = _guarded(discovery, name, lambda: fetch(WIKIDATA + "?" + urllib.parse.urlencode(
        {"action": "wbgetentities", "sites": "enwiki", "titles": "|".join(titles),
         "props": "claims|sitelinks", "format": "json"}), context, discovery, _json))
    if not found:
        return {}
    result, licences = {}, set()
    for entity in (found[0].get("entities") or {}).values():
        title = ((entity.get("sitelinks") or {}).get("enwiki") or {}).get("title")
        claims = entity.get("claims") or {}

        def first(prop: str) -> Any:
            values = [item.get("mainsnak", {}).get("datavalue", {}).get("value")
                      for item in claims.get(prop, [])]
            return next((value for value in values if value), None)

        licence = first("P275")
        licence = licence.get("id") if isinstance(licence, dict) else None
        if licence:
            licences.add(licence)
        if title:
            result[title] = {"site": first("P856"), "licence": licence, "version": first("P348"),
                             "repo": first("P1324"), "date": found[1]}
    if licences:
        labels = _guarded(discovery, name, lambda: fetch(WIKIDATA + "?" + urllib.parse.urlencode(
            {"action": "wbgetentities", "ids": "|".join(sorted(licences)), "props": "labels",
             "languages": "en", "format": "json"}), context, discovery, _json))
        names = {key: ((value.get("labels") or {}).get("en") or {}).get("value")
                 for key, value in ((labels[0].get("entities") or {}) if labels else {}).items()}
        for item in result.values():
            item["licence"] = names.get(item["licence"]) if item["licence"] else None
    _source(discovery, name, "lue", len(result))
    return result


def _from_wikipedia(title: str, roles: tuple[str, ...], extract: str, data: dict, date: str | None
                    ) -> Candidate:
    folded = extract.lower()
    name = clean(re.sub(r"\s*\(.*\)$", "", title), 60)
    open_source = bool(data.get("repo")) or re.search(
        r"\b(?:open[- ]source|free software|self-hosted)\b", folded) is not None
    saas = re.search(r"\b(?:software as a service|saas|hosted|cloud-based|subscription)\b",
                     folded) is not None
    language = re.search(r"\bwritten in ([a-z#.+]+)", folded)
    ecosystem = _LANGUAGES.get(language.group(1).rstrip(".")) if language else None
    plugin = re.search(r"\bplugin for (\w+)", folded)
    requires: tuple[str, ...] = ()
    if plugin:
        ecosystem, requires = plugin.group(1), (plugin.group(1),)
    page = "https://en.wikipedia.org/wiki/" + urllib.parse.quote(title.replace(" ", "_"))
    facts = [Fact("rôle", ", ".join(roles), "vérifié", "Wikipedia", page, date)]
    site = clean(data.get("site"), 200) or None
    if site:
        facts.append(Fact("site annoncé", site, "vérifié", "Wikidata", site, data["date"]))
    if data.get("licence"):
        facts.append(Fact("licence", clean(data["licence"], 60), "vérifié", "Wikidata", page,
                          data["date"]))
    if data.get("version"):
        facts.append(Fact("version", clean(data["version"], 40), "vérifié", "Wikidata", page,
                          data["date"]))
    grades = {"cost": "vérifié"} if data.get("licence") and open_source else {}
    return Candidate(
        id="web:" + slug(name), name=name, kind="plugin" if plugin else "platform",
        capabilities=roles, availability="discovered",
        evidence=(Evidence("Wikipedia", page, "observed", date, "résumé de l'article"),),
        delivery="self_hosted" if open_source and not saas else "saas" if saas else "unknown",
        account=True if saas and not open_source else None,
        cost="free" if grades else "unknown", ecosystem=ecosystem, requires=requires,
        version=clean(data.get("version"), 40) or None,
        license=clean(data.get("licence"), 60) or None, site=site, facts=tuple(facts),
        grades=grades, description=clean(extract.split(". ")[0], 160),
        uncertainties=("qualité, sécurité et performance non évaluées par une source "
                       "indépendante",))


# --- GitHub --------------------------------------------------------------------------------

_DISCONTINUED = re.compile(r"\b(?:discontinued|deprecated|no longer (?:maintained|developed|supported)|unmaintained|not maintained|abandoned|end of life)\b")


def _concept(title: str, extract: str) -> bool:
    """Article encyclopédique sur une NOTION (« Low-code development platform », « Headless
    commerce ») : nom commun en minuscules, ou résumé qui commence par « A/An <titre> »."""

    words = title.split()
    folded = fold(extract)[:200]
    lowered = fold(title)
    return (len(words) > 1 and all(word == word.lower() for word in words[1:])) or \
        folded.startswith((f"a {lowered}", f"an {lowered}", f"the {lowered}")) or \
        f"{lowered} refers to" in folded or f"{lowered} is a term" in folded


def github_candidates(capability: str, context: Context, discovery: Discovery, *,
                      strict: bool = False) -> list[Candidate]:
    topics = TOPICS.get(capability)
    if not topics:
        return []
    name = "GitHub (API publique)"
    since = (datetime.fromtimestamp(context.now(), tz=timezone.utc) - timedelta(days=365)).date()
    query = f"topic:{topics[0]} archived:false pushed:>{since.isoformat()}"
    discovery.queries.append(f"{name} : « {query} »")
    url = "https://api.github.com/search/repositories?" + urllib.parse.urlencode(
        {"q": query, "sort": "stars", "per_page": 8})
    found = _guarded(discovery, name, lambda: fetch(url, context, discovery, _json))
    if not found:
        return []
    result = []
    for repo in (found[0].get("items") or [])[:8]:
        full = clean(repo.get("full_name"), 100).lower()
        title = clean(repo.get("name"), 60)
        if not _ID.match(full):
            continue
        if repo.get("archived"):
            discovery.rejected.append((title, "projet archivé (vérifié sur GitHub)"))
            continue
        description = clean(repo.get("description"), 300)
        if _DISCONTINUED.search(fold(description)):
            discovery.rejected.append((title, "projet abandonné selon sa propre description"))
            continue
        roles = tuple(dict.fromkeys(roles_from_topics(repo.get("topics") or [])
                                    + roles_in(description)))
        # Les sujets sont posés par l'auteur (« pdf-extraction » sur un client bancaire) :
        # la description doit aussi nommer la capacité, sinon la fonction réelle est
        # inconnue et le dépôt n'entre pas.
        # Besoin secondaire (strict) : une expression de rôle précise ; un mot isolé
        # (« PDF » dans un outil de signature) ne suffit pas.
        described = capability in roles_in(description) or (
            not strict and capability in capabilities_in(description))
        if capability not in roles or not described:
            discovery.rejected.append((title, "rôle non confirmé par sa description"))
            continue
        result.append(_from_github(repo, full, title, roles, found[1]))
    _source(discovery, name, "lue", len(result), query=query)
    return result


def _from_github(repo: dict, full: str, title: str, roles: tuple[str, ...], date: str | None
                 ) -> Candidate:
    page = clean(repo.get("html_url"), 200) or f"https://github.com/{full}"
    licence = clean((repo.get("license") or {}).get("spdx_id"), 40)
    licence = licence if licence and licence not in {"NOASSERTION", "OTHER"} else None
    pushed = clean(repo.get("pushed_at"), 40)[:10] or None
    facts = [Fact("rôle", ", ".join(roles), "vérifié", "GitHub", page, date),
             Fact("dépôt", page, "vérifié", "GitHub", page, date)]
    if licence:
        facts.append(Fact("licence", licence, "vérifié", "GitHub", page, date))
    if pushed:
        facts.append(Fact("dernière activité", pushed, "vérifié", "GitHub", page, date))
    stars = repo.get("stargazers_count")
    if isinstance(stars, int) and stars >= 0:
        # Adoption observée, pas une note de qualité : affichée, jamais classée.
        facts.append(Fact("adoption", f"{stars} étoiles GitHub", "vérifié", "GitHub", page, date))
    language = _LANGUAGES.get(str(repo.get("language") or "").lower())
    topics = {str(topic).lower() for topic in repo.get("topics") or []}
    ecosystem = language or next((value for key, value in _LANGUAGES.items() if key in topics), None)
    site = clean(repo.get("homepage"), 200) or None
    return Candidate(
        id=f"gh:{full}", name=title, kind="platform", capabilities=roles,
        availability="discovered",
        evidence=(Evidence("GitHub", page, "observed", date, "dépôt public"),),
        delivery="self_hosted", account=False, cost="free" if licence else "unknown",
        ecosystem=ecosystem, works_with=(ecosystem,) if ecosystem else (), license=licence,
        site=site, facts=tuple(facts), grades={"cost": "vérifié"} if licence else {},
        description=clean(repo.get("description"), 160),
        uncertainties=("qualité et sécurité non évaluées ; hébergement à prévoir",))


def context_lookups(names: Sequence[str], context: Context, discovery: Discovery) -> None:
    """Fait public sur chaque nom cité par la demande (logiciel imposé, réglementation) :
    le résumé de son article, en donnée non fiable. Seul le nom part sur le réseau."""

    name = "Wikipedia (noms cités dans la demande)"
    for term in list(names)[:4]:
        discovery.queries.append(f"{name} : « {term} »")
        found = _guarded(discovery, name, lambda: fetch(_query(
            {"action": "query", "list": "search", "srsearch": term, "srlimit": 1,
             "srnamespace": 0}), context, discovery, _json))
        hits = found[0].get("query", {}).get("search", []) if found else []
        if not hits:
            discovery.context.append({"name": term, "status": "aucun article"})
            continue
        title = hits[0]["title"]
        found = _guarded(discovery, name, lambda: fetch(_query(
            {"action": "query", "prop": "extracts", "exintro": 1, "explaintext": 1,
             "exsentences": 3, "titles": title}), context, discovery, _json))
        pages = found[0].get("query", {}).get("pages", []) if found else []
        extract = (pages[0].get("extract") or "")[:600] if pages else ""
        discovery.context.append({
            "name": term, "title": title, "extract": extract, "date": found[1] if found else None,
            "url": "https://en.wikipedia.org/wiki/" + urllib.parse.quote(title.replace(" ", "_"))})
    _source(discovery, name, "lue", len(discovery.context))


# --- découverte guidée par le plan de recherche du raisonnement -----------------------------

GUIDED_REQUESTS = 22       # requêtes en plus du budget de base, seulement avec un plan
GUIDED_SITES = 5           # sites officiels de produits proposés consultés au plus
GUIDED_SECONDS = 40.0      # durée en plus, pour ces vérifications
_PARKED = re.compile(r"\b(?:for sale|domain (?:is )?(?:for sale|parked)|buy this domain|"
                     r"parked (?:domain|free)|domain parking|this domain may be|"
                     r"coming soon|under construction|hugedomains|sedo|dan com|"
                     r"a vendre|nom de domaine)\b")
_DISAMBIGUATION_TEXT = re.compile(r"\b(?:may refer to|may also refer to|can refer to)\b")
SECTOR_FACT = "secteur (vérifié)"
PROPOSED_FACT = "proposé par l'analyse (hypothèse vérifiée en ligne)"
_SOFTWARE = re.compile(r"\b(?:software|platform|application|app|saas|service|system|suite|"
                       r"program|tool|solution|web-based|cloud-based|open[- ]source)\b")
_GENERIC_WORDS = {"software", "platform", "platforms", "application", "applications", "app",
                  "apps", "system", "systems", "tool", "tools", "solution", "solutions",
                  "service", "services", "online", "management", "web", "based", "for", "and",
                  "the", "of", "a", "an", "cloud", "saas", "open", "source"}


# Domaines de marque : le site d'un produit proposé n'est jamais l'URL rendue par un modèle.
# Potato le construit à partir du NOM de marque contrôlé (lettres seulement) et d'une
# extension de cette liste ; l'indication du modèle ne sert qu'à choisir l'extension.
BRAND_TLDS = ("com", "org", "io", "app", "net", "co", "ai", "dev", "cloud", "software",
              "tech", "online", "health", "vet", "store", "eu", "es", "fr", "de", "it", "nl",
              "be", "pt", "ch", "at", "se", "dk", "fi", "no", "pl", "ie", "ca", "us", "co.uk",
              "com.br", "com.au", "com.mx")


def brand_labels(name: str) -> list[str]:
    """Libellés de domaine possibles d'un nom de produit, dans l'ordre de ses mots (« Open
    Dental » : open, opendental, open-dental) ; un nombre seul est ignoré (« Sage 50 »),
    un mot mêlant lettres et chiffres (« 1Password ») ne donne aucun domaine."""

    raw = re.findall(r"[a-z0-9]+", fold(name))
    if any(re.search(r"\d", word) and re.search(r"[a-z]", word) for word in raw):
        return []
    words = [word for word in raw if word.isalpha()]
    if not words:
        return []
    labels = [words[0], "".join(words), "-".join(words)]
    return [label for label in dict.fromkeys(labels) if 2 <= len(label) <= 24]


# Formes courantes d'un domaine de marque (« lightspeedhq », « getjobber ») : affixes fixes
# choisis par Potato, jamais par le modèle.
BRAND_AFFIXES = (("", ""), ("", "hq"), ("", "app"), ("get", ""), ("try", ""), ("use", ""))


def label_encoded(label: str, name: str) -> bool:
    """Un libellé fait des mots du nom n'est pas un encodage si l'un d'eux se lit (« ascend »
    dans « ascendrms ») ; un mot long illisible, ou un libellé fait de syllabes sans voyelle
    (« xq zr tk »), l'est."""

    words = re.findall(r"[a-z]+", fold(name))
    if any(encoded_like(word) for word in words if len(word) >= 5):
        return True
    readable = any(len(word) >= 4 and re.search(r"[aeiouy]", word) for word in words)
    return encoded_like(label) and not readable


def encoded_like(label: str) -> bool:
    """Libellé qui ressemble à un encodage (hexadécimal, base32/64) plutôt qu'à un mot."""

    letters = label.replace("-", "")
    if not letters.isalpha():
        return True
    vowels = sum(letter in "aeiouy" for letter in letters)
    return len(letters) >= 5 and vowels / len(letters) < 0.25


def brand_site(name: str, hint: str, private: set[str], proper: set[str] = frozenset()
               ) -> str:
    """Site de marque construit par Potato, ou "" : ni chemin, ni paramètre, ni encodage ;
    un libellé n'est jamais un mot de la demande (``private``) ni ne contient un de ses
    noms propres (``proper``). Un mot banal du secteur (« dental ») reste permis."""

    labels = [label for label in brand_labels(name) if not label_encoded(label, name)
              and label.replace("-", "") not in private
              and not any(item in label.replace("-", "") for item in proper)]
    if not labels or not hint:
        return ""  # sans indication du modèle, aucun domaine n'est deviné
    host = (urllib.parse.urlsplit(hint).hostname or "").lower() if hint else ""
    www = host.startswith("www.")
    host = host[4:] if www else host
    for label in labels:
        for before, after in BRAND_AFFIXES:
            for tld in BRAND_TLDS:
                if host == f"{before}{label}{after}.{tld}":
                    return f"https://{'www.' if www else ''}{before}{label}{after}.{tld}"
    return ""  # indication sans rapport avec la marque : aucun domaine n'est deviné


def is_brand_site(name: str, site: str) -> bool:
    """Contrôle avant tout appel : le site est un domaine de marque de CE nom, sans chemin."""

    parts = urllib.parse.urlsplit(site)
    if parts.scheme != "https" or parts.path not in {"", "/"} or parts.query or \
            parts.fragment or parts.username or parts.port:
        return False
    host = (parts.hostname or "").lower()
    host = host[4:] if host.startswith("www.") else host
    return any(host == f"{before}{label}{after}.{tld}" for label in brand_labels(name)
               if not label_encoded(label, name) for before, after in BRAND_AFFIXES
               for tld in BRAND_TLDS)


def _sector_words(category: str) -> set[str]:
    words = [word for word in re.findall(r"[a-z0-9]+", fold(category))
             if word not in _GENERIC_WORDS and len(word) >= 3]
    return set(words[:3])


def _in_sector(folded: str, categories: Sequence[str], terms: Sequence[str] = ()
               ) -> str | None:
    """Catégorie dont TOUT le vocabulaire figure dans le texte, ou terme de secteur (dans la
    langue du site : « autoescuela ») présent en expression entière."""

    words = set(re.findall(r"[a-z0-9]+", folded))
    words |= {word[:-1] for word in words if word.endswith("s")}   # pluriel : « centres »
    found = next((category for category in categories
                  if _sector_words(category) and _sector_words(category) <= words), None)
    if found:
        return found
    return next((term for term in terms if term and re.search(
        rf"(?<![a-z0-9]){re.escape(fold(term))}(?:e?s)?(?![a-z0-9])", folded)), None)


def _page_head(raw: bytes) -> dict[str, Any]:
    from tool_verify import _visible_text

    text = raw[:400_000].decode("utf-8", errors="replace")
    title = re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S)
    return {"reachable": True, "title": clean(title.group(1) if title else "", 160),
            "head": fold(_visible_text(text))[:30_000]}


def _extracts(titles: Sequence[str], context: Context, discovery: Discovery, name: str
              ) -> tuple[dict[str, str], str | None]:
    found = _guarded(discovery, name, lambda: fetch(_query(
        {"action": "query", "prop": "extracts", "exintro": 1, "explaintext": 1,
         "exsentences": 3, "exlimit": 20, "redirects": 1, "titles": "|".join(titles)}),
        context, discovery, _json))
    if not found:
        return {}, None
    query = found[0].get("query", {})
    # Casse normalisée puis redirections : chaque nom demandé retrouve le titre réel.
    normalized = {item.get("from"): item.get("to") for item in query.get("normalized", [])}
    redirects = {item.get("from"): item.get("to") for item in query.get("redirects", [])}
    extracts = {str(page.get("title") or ""): str(page.get("extract") or "")
                for page in query.get("pages", []) if not page.get("missing")}
    pages = {}
    for requested in titles:
        title = normalized.get(requested, requested)
        title = redirects.get(title, title)
        if title in extracts:
            pages[requested] = extracts[title]
    return pages, found[1]


def _sector_candidate(title: str, extract: str, role: str, data: dict, date: str | None,
                      fact: Fact) -> Candidate:
    roles = tuple(dict.fromkeys((role, *roles_in(extract))))
    base = _from_wikipedia(title, roles, extract, data, date)
    from dataclasses import replace

    return replace(base, facts=base.facts + (fact,))


def guided_candidates(needs: Needs, context: Context, discovery: Discovery) -> list[Candidate]:
    """Candidats du secteur que le catalogue et les requêtes génériques ignorent.

    1. Catégories de produits (mots génériques) : articles Wikipedia de PRODUITS dont le
       résumé contient le vocabulaire du secteur ; notions et homonymes écartés.
    2. Produits proposés par l'analyse : gardés seulement si leur existence est vérifiée
       (article Wikipedia d'un logiciel, ou site officiel joignable qui porte leur nom) ;
       sinon listés comme non vérifiés, jamais classés.
    Rien de la demande ne part : seulement ces catégories et ces noms publics."""

    from dataclasses import replace

    main = needs.main or "business_app"
    found: dict[str, Candidate] = {}
    name = "Wikipedia (catégories du secteur, plan de l'analyse)"
    for category in list(needs.categories)[:2]:
        words = _sector_words(category)
        if not words:
            continue
        discovery.queries.append(f"{name} : « {category} »")
        hits = _guarded(discovery, name, lambda: fetch(_query(
            {"action": "query", "list": "search", "srsearch": category, "srlimit": 12,
             "srnamespace": 0}), context, discovery, _json))
        titles = [item["title"] for item in (hits[0].get("query", {}).get("search", [])
                                             if hits else [])
                  if not item["title"].startswith(("Comparison of", "List of"))]
        if not titles:
            continue
        extracts, date = _extracts(titles, context, discovery, name)
        kept = []
        for title in titles:
            extract = extracts.get(title, "")
            folded = fold(extract)
            if not extract or _concept(title, extract) or re.search(
                    r"\b(?:may refer to|may also refer to|can refer to)\b", folded[:200]):
                discovery.rejected.append((title, "notion ou homonymes, pas un produit"))
            elif not _SOFTWARE.search(folded) or not words <= set(re.findall(r"[a-z0-9]+",
                                                                             folded)):
                # Tout le vocabulaire du secteur doit figurer : « document » seul ne fait pas
                # d'un traitement de texte un outil documentaire de géomètres.
                discovery.rejected.append((title, f"résumé hors du secteur « {category} »"))
            else:
                kept.append(title)
        facts = _wikidata(kept, context, discovery)
        for title in kept:
            fact = Fact(SECTOR_FACT, f"{category} : établi par le résumé Wikipedia", "vérifié",
                        "Wikipedia", "https://en.wikipedia.org/wiki/"
                        + urllib.parse.quote(title.replace(" ", "_")), date)
            candidate = _sector_candidate(title, extracts[title], main, facts.get(title, {}),
                                          date, fact)
            found.setdefault(candidate.id, candidate)
        _source(discovery, name, "lue", len(kept), query=category)
    proposed = [item for item in needs.proposed if item[0]][:8]
    if proposed:
        label = "produits proposés par l'analyse (vérifiés en ligne)"
        discovery.queries.append(f"Wikipedia ({label}) : " + ", ".join(item[0] for item in proposed))
        extracts, date = _extracts([item[0] for item in proposed], context, discovery, label)
        facts = _wikidata([item[0] for item in proposed if item[0] in extracts], context,
                          discovery)
        kept, sites, fallback = 0, 0, []
        systems = {fold(item) for item in needs.integrations} - {
            fold(product) for _, product in needs.imposed}
        for product, role, site in proposed[:GUIDED_SITES + 3]:
            if fold(product) in systems:
                discovery.rejected.append((product, "système existant imposé, à intégrer : pas "
                                                    "une solution candidate"))
                continue
            extract = extracts.get(product, "")
            folded = fold(extract)
            role = role or main
            mark = Fact(PROPOSED_FACT, f"rôle visé : {role}", "inconnu", "analyse par modèle",
                        "", date)
            if extract and _SOFTWARE.search(folded) and not _concept(product, extract) \
                    and not _DISAMBIGUATION_TEXT.search(folded[:200]):
                # L'article existe : seuls les rôles et le secteur qu'IL établit comptent,
                # jamais le rôle visé par le modèle.
                sector = _in_sector(folded, needs.categories, needs.sector_terms)
                roles = roles_in(extract)
                if sector:
                    roles = tuple(dict.fromkeys((role, *roles)))
                if role not in roles and main not in roles:
                    discovery.rejected.append((product, "proposé par l'analyse : article trouvé, "
                                                        "rôle visé non établi par son résumé"))
                    continue
                base = _from_wikipedia(product, roles, extract, facts.get(product, {}), date)
                extra = (mark,) + ((Fact(SECTOR_FACT, f"{sector} : établi par le résumé "
                                         "Wikipedia", "vérifié", "Wikipedia", base.evidence[0].ref,
                                         date),) if sector else ())
                found[base.id] = replace(base, facts=base.facts + extra)
                kept += 1
                continue
            if not site or not is_brand_site(product, site):
                # Aucun site de marque utilisable (jamais l'URL du modèle) : une autre source
                # publique est cherchée après la boucle.
                fallback.append((product, role, mark))
                continue
            if sites >= GUIDED_SITES:
                discovery.pending.append((product, "proposé par l'analyse, non vérifié "
                                                   "(budget de vérification atteint)"))
                continue
            sites += 1
            try:
                safe_url(site, context.resolver)
                page = _guarded(discovery, "sites officiels (produits proposés)",
                                lambda: fetch(site + "#produit", context, discovery, _page_head))
            except (UnsafeURL, ValueError):
                page = None
            title, head = (fold(page[0].get("title", "")), page[0].get("head", "")) if page \
                else ("", "")
            # Tous les mots du nom dans le titre, dans n'importe quel ordre (« Power Automate |
            # Microsoft ») ; un domaine parqué est écarté à part, même s'il répète le nom.
            title_words = set(re.findall(r"[a-z0-9]+", title))
            # Tous les mots du nom comptent (« Open Dental » n'est pas « Dental ») ; à la racine
            # de l'éditeur, la marque au titre et le nom complet dans la page suffisent.
            name_words = set(re.findall(r"[a-z0-9]+", fold(product)))
            if page is None:
                fallback.append((product, role, mark))  # site injoignable : autre source
            elif _PARKED.search(title) or _PARKED.search(head[:3000]):
                discovery.rejected.append((product, "proposé par l'analyse, domaine parqué ou à "
                                                    "vendre : aucun produit"))
            head_words = set(re.findall(r"[a-z0-9]+", head))
            brand = (brand_labels(product) or [""])[0]
            if page is not None and not (name_words and name_words <= title_words) and (
                    brand in title_words and name_words <= head_words):
                # Racine de l'éditeur : la marque dans le titre, le produit dans la page.
                title_words = title_words | name_words
            if page is None or _PARKED.search(title) or _PARKED.search(head[:3000]):
                pass
            elif not name_words or not name_words <= title_words \
                    or not _SOFTWARE.search(head):
                # Ce domaine ne présente pas le produit (homonyme, mauvaise adresse) : le nom
                # est cherché ailleurs avant toute conclusion.
                fallback.append((product, role, mark))
            else:
                sector = _in_sector(head, needs.categories, needs.sector_terms)
                ident = "web:" + slug(product)
                facts_ = [mark, Fact("existence", f"site officiel joignable, titre portant le nom "
                                                  f"« {product} »", "vérifié", "site officiel",
                                     site, page[1])]
                if sector:
                    # Le secteur n'est dit que par le fournisseur : déclaré, pas vérifié.
                    facts_.append(Fact(SECTOR_FACT, f"{sector} : décrit par le site officiel",
                                       "déclaré par le fournisseur", "site officiel", site,
                                       page[1]))
                found[ident] = Candidate(
                    id=ident, name=clean(product, 60), kind="platform",
                    capabilities=(role,), availability="discovered",
                    evidence=(Evidence("site officiel", site, "observed", page[1],
                                       "page d'accueil portant le nom du produit"),),
                    site=site, description=clean(page[0].get("title", ""), 160),
                    facts=tuple(facts_),
                    uncertainties=("fonctions, hébergement et prix déclarés par le seul "
                                   "fournisseur, à vérifier",))
                if not sector:
                    # Produit existant dont l'accueil ne nomme pas le secteur : ni classé
                    # (rien n'établit qu'il convient) ni dit inexistant ou hors sujet.
                    del found[ident]
                    discovery.pending.append((product, "existe (site officiel), mais sa page "
                                                       "d'accueil ne décrit pas le secteur "
                                                       "demandé : pertinence à examiner"))
                    continue
                kept += 1
        for product, role, mark in fallback[:GUIDED_FALLBACK]:
            candidate = _searched(product, role, mark, needs, context, discovery)
            if candidate is None:
                discovery.pending.append((product, "proposé par l'analyse, existence non "
                                                   "vérifiable avec les sources autorisées : "
                                                   "à examiner"))
            elif candidate.id not in found:
                found[candidate.id] = candidate
                kept += 1
        for product, _, _ in fallback[GUIDED_FALLBACK:]:
            discovery.pending.append((product, "proposé par l'analyse, non vérifié (budget de "
                                               "vérification atteint)"))
        _source(discovery, label, "lus", kept, proposed=len(proposed))
    return list(found.values())


GUIDED_FALLBACK = 3        # noms sans article ni site joignable, cherchés autrement


def _searched(product: str, role: str, mark: Fact, needs: Needs, context: Context,
              discovery: Discovery) -> Candidate | None:
    """Recherche Wikipedia du NOM public (jamais de la demande) : un article de logiciel
    dont le titre commence par la marque et dont le résumé établit le rôle ou le secteur
    (« Lightspeed Retail » → « Lightspeed Commerce »). Son site vient de Wikidata."""

    from dataclasses import replace

    name = "Wikipedia (recherche du nom proposé)"
    discovery.queries.append(f"{name} : « {product} »")
    found = _guarded(discovery, name, lambda: fetch(_query(
        {"action": "query", "generator": "search", "gsrsearch": product, "gsrlimit": 3,
         "gsrnamespace": 0, "prop": "extracts", "exintro": 1, "explaintext": 1,
         "exsentences": 3, "exlimit": 3}), context, discovery, _json))
    pages = sorted((found[0].get("query", {}).get("pages", []) if found else []),
                   key=lambda page: page.get("index", 99))
    brand = (re.findall(r"[a-z0-9]+", fold(product)) or [""])[0]
    for page in pages:
        title, extract = str(page.get("title") or ""), str(page.get("extract") or "")
        folded = fold(extract)
        if not brand or (re.findall(r"[a-z0-9]+", fold(title)) or [""])[0] != brand or \
                not _SOFTWARE.search(folded) or _concept(title, extract) or \
                _DISAMBIGUATION_TEXT.search(folded[:200]):
            continue
        sector = _in_sector(folded, needs.categories, needs.sector_terms)
        roles = roles_in(extract)
        roles = tuple(dict.fromkeys((role, *roles))) if sector else roles
        if role not in roles and (needs.main or "") not in roles:
            continue
        data = _wikidata([title], context, discovery).get(title, {})
        base = _from_wikipedia(title, roles, extract, data, found[1])
        extra = (replace(mark, value=f"{mark.value} ; proposé sous le nom « {product} »"),)
        if sector:
            extra += (Fact(SECTOR_FACT, f"{sector} : établi par le résumé Wikipedia", "vérifié",
                           "Wikipedia", base.evidence[0].ref, found[1]),)
        return replace(base, facts=base.facts + extra)
    _source(discovery, name, "lue", 0, query=product)
    return None


def web_candidates(needs: Needs, context: Context, discovery: Discovery) -> list[Candidate]:
    """Besoin principal : Wikipedia + GitHub ; autres besoins indispensables : GitHub.
    Avec un plan de recherche (raisonnement), d'abord les candidats du secteur, sur un
    budget de requêtes à part (``GUIDED_REQUESTS``)."""

    found: list[Candidate] = []
    if needs.categories or needs.proposed:
        found += guided_candidates(needs, context, discovery)
    if needs.lookups:
        context_lookups(needs.lookups, context, discovery)
    if needs.main:
        found += wikipedia_candidates(needs.main, context, discovery)
    for capability in needs.capabilities:
        if capability == needs.main or capability not in needs.optional:
            found += github_candidates(capability, context, discovery,
                                       strict=capability != needs.main)
    return found
