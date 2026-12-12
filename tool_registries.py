"""Registres publics (npm, MCP officiel) : découverte réseau, seulement sur demande.

Seuls des mots de capacité partent (QUERIES), jamais le texte de la demande ; chaque
requête est notée dans ``Discovery.queries`` et comptée. Les réponses sont des données
non fiables, gardées en cache avec leur date (tool_web.fetch : budget, cache, URL sûres) ;
une source en panne est signalée, jamais remplacée par une invention.
"""

from __future__ import annotations

import time
import urllib.parse
from typing import Any

from tool_discovery import _ID, Candidate, Context, Discovery, Evidence, clean
from tool_needs import Needs, roles_in
# Mot de recherche envoyé aux registres publics, par capacité (jamais le texte de la demande).
QUERIES = {"storefront": "ecommerce", "catalog": "product catalog", "payment": "payment",
           "site": "website builder", "design": "theme", "business_app": "crm",
           "database": "database", "auth": "authentication", "hosting": "deploy",
           "ocr": "ocr", "document_parsing": "pdf extraction", "automation": "workflow automation",
           "email": "email", "testing": "testing", "analytics": "analytics"}


def registry_candidates(needs: Needs, context: Context, discovery: Discovery) -> None:
    """Besoin principal seulement : bibliothèques npm et serveurs MCP qui ÉTABLISSENT ce rôle."""

    from tool_web import BudgetExceeded, _json, fetch

    capability = needs.main
    query = QUERIES.get(capability or "")
    if not query:
        return
    for label, url, reader in (
            ("npm (registre public)", "https://registry.npmjs.org/-/v1/search?size=5&text="
             + urllib.parse.quote(query), _npm_items),
            ("MCP (registre officiel)", "https://registry.modelcontextprotocol.io/v0/servers"
             "?limit=5&search=" + urllib.parse.quote(query.split()[0]), _mcp_items)):
        started = time.perf_counter()
        discovery.queries.append(f"{label} : « {query} »")
        try:
            data, fetched_at, cached = fetch(url, context, discovery, _json)
        except BudgetExceeded:
            discovery.sources.append({"name": label, "status": "budget atteint", "count": 0})
            continue
        except Exception as error:  # noqa: BLE001 — une source en panne n'invente rien
            discovery.sources.append({"name": label, "status": f"erreur ({type(error).__name__})",
                                      "count": 0, "query": query})
            continue
        items = []
        for item in reader(data, capability, label, url, fetched_at):
            if capability in item.capabilities:
                items.append(item)
            else:
                discovery.rejected.append((item.name, "rôle non établi par sa description"))
        discovery.candidates.extend(items)
        discovery.sources.append({"name": label, "status": "cache" if cached else "lue",
                                  "count": len(items), "query": query,
                                  "seconds": round(time.perf_counter() - started, 3)})


def _npm_items(data: Any, capability: str, label: str, url: str, date: str | None):
    for entry in (data or {}).get("objects", [])[:5]:
        package = entry.get("package") or {}
        ident = clean(package.get("name"), 80).lower()
        description = clean(package.get("description"))
        if not _ID.match(ident):
            continue
        capabilities = roles_in(f"{description} {' '.join(package.get('keywords') or [])}")
        yield Candidate(
            id=f"npm:{ident}", name=ident, kind="library", capabilities=capabilities,
            availability="discovered",
            evidence=(Evidence(label, f"https://www.npmjs.com/package/{ident}", "observed", date,
                               "résultat de recherche"),),
            delivery="library", account=False, ecosystem="node", works_with=("node",),
            version=clean(package.get("version"), 40) or None, cost="unknown",
            uncertainties=("licence et maintenance non vérifiées",
                           "description fournie par l'auteur (donnée non fiable)"),
            description=description)


def _mcp_items(data: Any, capability: str, label: str, url: str, date: str | None):
    for entry in (data or {}).get("servers", [])[:5]:
        server = entry.get("server") or {}
        ident = clean(server.get("name"), 80).lower()
        description = clean(server.get("description"))
        if not _ID.match(ident):
            continue
        remote = bool(server.get("remotes"))
        yield Candidate(
            id=f"mcp-registry:{ident}", name=clean(server.get("title"), 60) or ident, kind="mcp",
            capabilities=roles_in(description), availability="discovered",
            evidence=(Evidence(label, clean(server.get("websiteUrl"), 200) or url, "observed", date,
                               "résultat de recherche"),),
            delivery="saas" if remote else "local", account=None, works_with=("any",),
            version=clean(server.get("version"), 40) or None, cost="unknown",
            uncertainties=("serveur MCP non examiné : permissions et données transmises inconnues",
                           "description fournie par l'auteur (donnée non fiable)"),
            description=description)
