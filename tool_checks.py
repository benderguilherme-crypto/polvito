"""Vérification des EXIGENCES de la demande sur les candidats de tête.

L'existence d'un produit ne dit pas ce qu'il fait. Pour chaque exigence impérative lue par
le raisonnement (fonction, langue, intégration, plateforme…), Potato cherche sur des pages
bornées les mots qu'une source emploierait pour la déclarer (``terms``) ou l'exclure
(``against``), puis conclut, passage, URL et date à l'appui :

- CONFIRMÉE : établie par une source indépendante (résumé encyclopédique) ;
- DÉCLARÉE : écrite par le fournisseur sur son site (une affirmation commerciale) ;
- INCOMPATIBLE : la source dit le contraire (ou tous les forfaits dépassent le budget) ;
- INCONNUE : rien trouvé — une absence de mention ne prouve jamais une incompatibilité.

Pages consultées : l'accueil du site officiel (construit par Potato ou annoncé par
Wikidata, jamais une URL de modèle) et au plus ``CHECK_LINKS`` pages du MÊME hôte reliées
depuis l'accueil, choisies d'après leurs mots ; https, résolution contrôlée, budget borné.
Le texte des pages est une donnée non fiable : seul un passage court et nettoyé est gardé.
"""

from __future__ import annotations

import re
import urllib.error
from html import unescape
import urllib.parse
from dataclasses import replace
from typing import Any, Mapping, Sequence

from tool_discovery import Candidate, Context, Discovery, Fact, clean
from tool_needs import fold
from tool_web import BudgetExceeded, UnsafeURL, _guarded, _json, _query, _source, fetch, safe_url

REQ_FACT = "exigence"
CONFIRMED, DECLARED, INCOMPATIBLE, UNKNOWN = "CONFIRMÉE", "DÉCLARÉE", "INCOMPATIBLE", "INCONNUE"
CHECK_KINDS = {"feature", "language", "integration", "technical", "hosting", "regulation"}
CHECK_TOP = 6            # solutions principales examinées
CHECK_LINKS = 2          # pages internes en plus de l'accueil, par candidat
CHECK_REQUESTS = 24      # requêtes en plus du budget, seulement avec des exigences
CHECK_SECONDS = 30.0
PAGE_CHARS = 60_000
_HINTS = {"feature", "features", "fonctionnalites", "integration", "integrations",
          "pricing", "tarifs", "prix", "plans", "language", "languages", "langues",
          "product", "products", "platform", "solutions", "faq", "requirements", "download"}
_PRICING = re.compile(r"\b(?:pricing|prices|tarifs?|prix|plans)\b")
_SKIP = re.compile(r"\.(?:pdf|png|jpe?g|gif|svg|webp|zip|dmg|exe|msi|mp4|xml|json)$", re.I)
# Texte du lien borné : une page sans « </a> » ne fait pas parcourir tout le document à
# chaque lien (temps quadratique).
_LINK = re.compile(r"<a\s[^>]{0,400}?href\s*=\s*[\"']([^\"'#?\s]{1,200})[\"'][^>]{0,400}>"
                   r"(.{0,300}?)</a>", re.I | re.S)
_CURRENCIES = (("CAD", r"cad|ca\$|c\$|dollars? canadiens?"), ("EUR", r"eur|euros?|€"),
               ("USD", r"usd|us\$|dollars? americains?"), ("CHF", r"chf|francs? suisses?"),
               ("GBP", r"gbp|£|livres?"), ("AUD", r"aud|a\$"), ("BRL", r"brl|r\$|reais|reals?"))


# --- pages --------------------------------------------------------------------------------

def _page(raw: bytes) -> dict[str, Any]:
    """Lignes de texte visible (bornées) et liens de la page, nettoyés : rien d'autre."""

    from tool_verify import _visible_text

    html = raw.decode("utf-8", errors="replace")[:400_000]
    lines, size = [], 0
    for line in _visible_text(html).split("\n"):
        line = re.sub(r"\s+", " ", unescape(line)).strip()
        if len(line) >= 3 and size < PAGE_CHARS:
            lines.append(line[:600])
            size += len(line)
    links = []
    for href, anchor in _LINK.findall(html)[:400]:
        text = clean(re.sub(r"<[^>]+>", " ", anchor), 60)
        links.append([href.strip(), " ".join(text.split())])
    return {"lines": lines, "links": links[:200]}


def _same_host_links(site: str, links: Sequence[Sequence[str]]) -> list[tuple[str, str]]:
    """Liens de la page vers le MÊME hôte que le site, https, sans paramètre ni fichier."""

    host = (urllib.parse.urlsplit(site).hostname or "").lower().removeprefix("www.")
    kept = {}
    for href, anchor in links:
        try:
            url = urllib.parse.urljoin(site, href)
            parts = urllib.parse.urlsplit(url)
            port = parts.port   # un port invalide lève ValueError : lien ignoré
        except ValueError:
            continue
        target = (parts.hostname or "").lower().removeprefix("www.")
        if parts.scheme != "https" or target != host or parts.query or port or \
                parts.username or len(parts.path) > 120 or parts.path in {"", "/"} or \
                not re.fullmatch(r"[/A-Za-z0-9._~%-]+", parts.path) or _SKIP.search(parts.path):
            continue
        kept.setdefault(urllib.parse.urlunsplit(("https", parts.netloc, parts.path, "", "")),
                        fold(anchor))
    return list(kept.items())


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", fold(text)))


def _hit(term: str, folded: str) -> re.Match | None:
    return re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", folded) if term else None


def _passage(line: str, term: str) -> str:
    """Passage court autour du terme, nettoyé (donnée non fiable, jamais une instruction)."""

    folded = fold(line)
    match = _hit(term, folded)
    start = max(0, (match.start() if match else 0) - 90)
    text = line[start:start + 220] if len(fold(line)) == len(line) else line[:220]
    return clean(("…" if start else "") + text, 240)


def _find(lines: Sequence[str], terms: Sequence[str]) -> tuple[str, str] | None:
    for index, line in enumerate(lines):
        folded = fold(line)
        for term in terms:
            if _hit(term, folded):
                # Un titre court (« Online booking ») se lit avec la ligne qui le suit.
                if len(line) < 60 and index + 1 < len(lines):
                    line = f"{line} — {lines[index + 1]}"
                return term, _passage(line, term)
    return None


# --- budget -------------------------------------------------------------------------------

def parse_budget(text: str) -> tuple[float, str, str] | None:
    """(montant, devise ISO ou "", période « mois »/« an ») d'une exigence de budget."""

    folded = fold(text)
    amount = re.search(r"(\d+(?:[ .,]\d{3})*(?:[.,]\d{1,2})?)", folded)
    if not amount:
        return None
    raw = amount.group(1).replace(" ", "")
    raw = raw.replace(",", ".") if re.fullmatch(r"\d+,\d{1,2}", raw) else raw.replace(",", "")
    try:
        value = float(raw)
    except ValueError:
        return None
    currency = next((code for code, pattern in _CURRENCIES
                     if re.search(rf"(?<![a-z])(?:{pattern})(?![a-z])", folded)), "")
    period = "an" if re.search(r"\b(?:par an|annuel\w*|per year|a year|yearly|/an)\b", folded) \
        else "mois"
    return value, currency, period


def _budget_fact(candidate: Candidate, budget: tuple[str, float, str, str], context: Context,
                 discovery: Discovery, pricing: str | None) -> Fact | None:
    from tool_verify import _prices

    ident, amount, currency, period = budget
    label = f"{REQ_FACT} {ident} — budget {amount:g} {currency or '(devise non précisée)'}/{period}"
    url = pricing or (urllib.parse.urljoin(candidate.site.rstrip("/") + "/", "pricing")
                      if candidate.site else None)
    plans, date = [], None
    if url:
        try:
            found = fetch(url, context, discovery, _prices)
            plans, date = found[0].get("plans") or [], found[1]
        except (urllib.error.HTTPError, BudgetExceeded, UnsafeURL, OSError, ValueError):
            plans = []
    if not plans:
        return Fact(label, f"{UNKNOWN} : aucun forfait lisible avec montant et période",
                    "inconnu", "site officiel" if url else "Potato", url or "", date)
    explicit = [plan for plan in plans if re.fullmatch(r"[A-Z]{3}", str(plan.get("symbol")))]
    monthly = []
    for plan in explicit:
        value = float(plan["amount"]) / (12 if plan["period"] == "an" else 1)
        monthly.append((value * (12 if period == "an" else 1), plan))
    same = [(value, plan) for value, plan in monthly if plan["symbol"] == currency]
    shown = ", ".join(f"{plan['amount']} {plan['symbol']}/{plan['period']}" for plan in plans[:4])
    if not currency or not same:
        why = ("budget sans devise" if not currency else
               "devise des tarifs non indiquée ou différente du budget : comparaison "
               "impossible sans conversion")
        return Fact(label, f"{UNKNOWN} : forfaits lus {shown} ; {why}", "inconnu",
                    "site officiel", url, date)
    cheapest = min(value for value, _ in same)
    if cheapest <= amount:
        return Fact(label, f"{DECLARED} : au moins un forfait à {cheapest:g} {currency}/{period} "
                    f"(lus : {shown}) ; fonctions incluses, utilisateurs et taxes à confirmer",
                    "déclaré par le fournisseur", "site officiel", url, date)
    return Fact(label, f"{INCOMPATIBLE} : forfait le moins cher {cheapest:g} {currency}/{period} "
                f"> budget (lus : {shown})", "déclaré par le fournisseur", "site officiel", url,
                date)


# --- vérification ------------------------------------------------------------------------

def _encyclopedia(candidates: Sequence[Candidate], context: Context, discovery: Discovery
                  ) -> dict[str, tuple[str, str, str | None]]:
    """Introductions Wikipedia des candidats qui en ont une : source indépendante."""

    titles = {}
    for candidate in candidates:
        ref = next((item.ref for item in candidate.evidence if item.source == "Wikipedia"), "")
        if ref:
            titles[candidate.id] = (urllib.parse.unquote(ref.rsplit("/", 1)[-1])
                                    .replace("_", " "), ref)
    if not titles:
        return {}
    name = "Wikipedia (exigences, source indépendante)"
    found = _guarded(discovery, name, lambda: fetch(_query(
        {"action": "query", "prop": "extracts", "exintro": 1, "explaintext": 1,
         "exchars": 1200, "redirects": 1, "titles": "|".join(t for t, _ in titles.values())}),
        context, discovery, _json))
    if not found:
        return {}
    pages = {str(page.get("title")): str(page.get("extract") or "")
             for page in found[0].get("query", {}).get("pages", [])}
    return {ident: (pages.get(title, ""), ref, found[1]) for ident, (title, ref) in titles.items()
            if pages.get(title)}


def targets(routes: Sequence[Any], limit: int = CHECK_TOP) -> list[Candidate]:
    """Solutions à examiner : celles qu'une page ou une encyclopédie peut renseigner, les
    produits proposés par l'analyse ET vérifiés d'abord, puis l'ordre du classement."""

    from tool_web import PROPOSED_FACT

    items = [route.primary.candidate for route in routes if not route.built]
    readable = [item for item in items if item.site or any(
        evidence.source == "Wikipedia" for evidence in item.evidence)]
    readable.sort(key=lambda item: not any(fact.label == PROPOSED_FACT for fact in item.facts))
    return readable[:limit]


def check_candidates(candidates: Sequence[Candidate], needs: Any, context: Context,
                     discovery: Discovery) -> dict[str, Candidate]:
    """Une conclusion traçable par exigence et par candidat ; candidats mis à jour."""

    checks = list(getattr(needs, "checks", ()) or ())
    budget = getattr(needs, "budget", ()) or ()
    if not checks and not budget:
        return {}
    discovery.queries.append("exigences vérifiées sur les pages de : "
                             + ", ".join(item.name for item in candidates))
    independent = _encyclopedia(candidates, context, discovery)
    updated = {}
    for candidate in candidates:
        pages: list[tuple[str, list[str], str | None]] = []
        pricing = None
        if candidate.site:
            try:
                safe_url(candidate.site, context.resolver)
                home = _guarded(discovery, "sites officiels (exigences)", lambda: fetch(
                    candidate.site.rstrip("/") + "/#exigences", context, discovery, _page))
            except (UnsafeURL, ValueError):
                home = None
            if home:
                pages.append((candidate.site, home[0]["lines"], home[1]))
                links = _same_host_links(candidate.site, home[0]["links"])
                pricing = next((url for url, anchor in links
                                if _PRICING.search(anchor) or _PRICING.search(fold(url))), None)
                wanted = {fold(term) for _, _, _, terms, _ in checks for term in terms}
                ranked = sorted(
                    ((sum(term in anchor or term in fold(url) for term in wanted) * 2
                      + len(_words(anchor + " " + url) & _HINTS), url) for url, anchor in links
                     if url != pricing),
                    key=lambda item: (-item[0], item[1]))
                for score, url in ranked[:CHECK_LINKS]:
                    if score <= 0:
                        break
                    page = _guarded(discovery, "sites officiels (exigences)", lambda: fetch(
                        url, context, discovery, _page))
                    if page:
                        pages.append((url, page[0]["lines"], page[1]))
        facts = [fact for fact in candidate.facts if not fact.label.startswith(REQ_FACT + " ")]
        encyclopedia = independent.get(candidate.id)
        for ident, kind, statement, terms, against in checks:
            label = f"{REQ_FACT} {ident} — {clean(statement, 80)}"
            # Un mot isolé de moins de 4 lettres (« mac », « qa ») se trouve partout : seule
            # une expression le rend probant (« mac compatible »).
            terms = [fold(term) for term in terms if len(term) >= 4 or " " in term.strip()]
            against = [fold(term) for term in against if len(term.split()) >= 2]
            fact = None
            for url, lines, date in pages:
                hit = _find(lines, against)
                if hit:
                    fact = Fact(label, f"{INCOMPATIBLE} : « {hit[1]} »",
                                "déclaré par le fournisseur", "site officiel", url, date)
                    break
            if fact is None and encyclopedia and (hit := _find([encyclopedia[0]], terms)):
                fact = Fact(label, f"{CONFIRMED} : « {hit[1]} »", "vérifié", "Wikipedia",
                            encyclopedia[1], encyclopedia[2])
            if fact is None:
                for url, lines, date in pages:
                    hit = _find(lines, terms)
                    if hit:
                        fact = Fact(label, f"{DECLARED} : « {hit[1]} »",
                                    "déclaré par le fournisseur", "site officiel", url, date)
                        break
            if fact is None:
                seen = len(pages) + (1 if encyclopedia else 0)
                fact = Fact(label, f"{UNKNOWN} : non trouvée dans {seen} page(s) consultée(s) "
                            "(une absence de mention ne prouve pas l'incompatibilité)",
                            "inconnu", "Potato", pages[0][0] if pages else "", None)
            facts.append(fact)
        if budget:
            fact = _budget_fact(candidate, budget, context, discovery, pricing)
            if fact:
                facts.append(fact)
        updated[candidate.id] = replace(candidate, facts=tuple(facts))
    _source(discovery, "exigences vérifiées (pages officielles et encyclopédie)", "lues",
            len(updated))
    return updated


# --- lecture des conclusions -------------------------------------------------------------

def status_of(fact: Fact) -> str:
    return next((status for status in (CONFIRMED, DECLARED, INCOMPATIBLE, UNKNOWN)
                 if fact.value.startswith(status)), UNKNOWN)


def requirement_facts(candidate: Candidate) -> dict[str, Fact]:
    """Conclusion par identifiant d'exigence (« E2 ») pour ce candidat."""

    found = {}
    for fact in candidate.facts:
        if fact.label.startswith(REQ_FACT + " "):
            found[fact.label.split()[1]] = fact
    return found


def tally(candidate: Candidate) -> tuple[int, int, int]:
    """(incompatibles, établies — confirmées ou déclarées —, inconnues)."""

    states = [status_of(fact) for fact in requirement_facts(candidate).values()]
    return (states.count(INCOMPATIBLE), states.count(CONFIRMED) + states.count(DECLARED),
            states.count(UNKNOWN))


def merge_coverage(coverage: Sequence[Mapping[str, Any]], requirements: Sequence[Any],
                   candidate: Candidate) -> tuple[list[dict[str, Any]], list[str]]:
    """Couverture finale : une conclusion vérifiée par Potato remplace celle du modèle ;
    rend la couverture et les exigences impératives incompatibles avec ce choix."""

    facts = requirement_facts(candidate)
    status = {CONFIRMED: "satisfied", DECLARED: "declared", INCOMPATIBLE: "incompatible"}
    merged = []
    by_id = {str(item.get("requirement")): dict(item) for item in coverage}
    for requirement in requirements:
        entry = by_id.get(requirement.id)
        fact = facts.get(requirement.id)
        if fact is not None and status_of(fact) in status:
            entry = {"requirement": requirement.id, "status": status[status_of(fact)],
                     "how": clean(fact.value, 400), "basis": "verified", "source": fact.ref,
                     "checked_by": "Potato"}
        if entry is not None:
            merged.append(entry)
    conflicts = [item["requirement"] for item in merged if item["status"] == "incompatible"
                 and any(r.id == item["requirement"] and r.hard for r in requirements)]
    return merged, conflicts


def route_lines(candidate: Candidate, statements: Mapping[str, str] | None = None
                ) -> list[str]:
    """Tableau lisible des exigences d'un candidat, une ligne par exigence."""

    lines = []
    for ident, fact in sorted(requirement_facts(candidate).items(),
                              key=lambda item: int(item[0][1:]) if item[0][1:].isdigit() else 0):
        name = fact.label.split("—", 1)[-1].strip()
        where = f" — {fact.ref}" if fact.ref and status_of(fact) != UNKNOWN else ""
        lines.append(f"      {ident} {name} : {fact.value}"
                     + (f" ({fact.date})" if fact.date else "") + where)
    return lines
