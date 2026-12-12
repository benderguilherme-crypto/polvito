"""Vérification des finalistes : site officiel, forfaits de la page de tarifs, rôle ciblé.

Rien de la page n'est gardé hors des champs extraits : « joignable », et pour les tarifs
des forfaits nommés avec montant, devise, période et facturation. Un montant sans période,
sans nom de forfait, ou dans un contexte de frais, d'option ou de promotion est rejeté et
compté ; sans forfait fiable, le prix reste « non confirmé ». Les requêtes passent par
tool_web.fetch (budget, cache daté, URL sûres).
"""

from __future__ import annotations

import re
import urllib.error
import urllib.parse
from dataclasses import replace
from typing import Any, Sequence

from tool_discovery import Candidate, Context, Discovery, Fact, _date, clean
from tool_needs import LABELS, roles_in
from tool_web import BudgetExceeded, UnsafeURL, _guarded, _json, _query, _source, fetch, safe_url

ROLE_FACT = "rôle (vérification ciblée)"
_PRICE = re.compile(r"(?:(?<![A-Za-z])(?P<pre>CA|C|US|AU|A|R)?(?P<c1>[$€£])\s?(?P<a1>\d{1,5}"
                    r"(?:[.,]\d{1,2})?)|(?:(?P<c3>CHF|CAD|USD|EUR)\s?(?P<a3>\d{1,5}(?:[.,]\d{1,2})?))|"
                    r"(?P<a2>\d{1,5}(?:[.,]\d{1,2})?)\s?(?P<c2>€|EUR|USD|CAD|CHF|GBP|£))"
                    r"(?:\s?(?P<code>USD|EUR|CAD|GBP|AUD|CHF))?"
                    r"\s*(?:/|per|par|a|an?)?\s*(?P<per>month|mo|mois|year|yr|an)\b", re.IGNORECASE)
# Contexte qui fait d'un montant autre chose qu'un forfait : frais, commission, option, promo.
_FEE = re.compile(r"\b(?:fees?|frais|commissions?|transactions?|per order|par commande|card|"
                  r"processing|add-?ons?|extras?|apps?|plugins?|per (?:user|seat|member)|"
                  r"par utilisateur|credits?|%)", re.IGNORECASE)
_PROMO = re.compile(r"\b(?:first|premiers?|for \d+ months?|pendant \d+ mois|trial|essai|then|"
                    r"puis|intro\w*|promo\w*|save|off|starting at|offer)\b", re.IGNORECASE)
_ANNUAL = re.compile(r"\b(?:billed (?:annually|yearly)|paid (?:annually|yearly)|annual(?:ly)?|"
                     r"yearly|facturation annuelle|factur\w* (?:a l'annee|annuellement)|par an)\b",
                     re.IGNORECASE)
_MONTHLY = re.compile(r"\b(?:billed monthly|paid monthly|facturation mensuelle|"
                      r"factur\w* mensuellement)\b", re.IGNORECASE)
_BLOCK_TAGS = {"p", "div", "li", "br", "tr", "td", "th", "h1", "h2", "h3", "h4", "h5", "h6",
               "section", "article", "header", "footer", "ul", "ol", "table", "dt", "dd"}
_PERIOD = {"month": "mois", "mo": "mois", "mois": "mois", "year": "an", "yr": "an", "an": "an"}


# --- vérification des sites officiels -------------------------------------------------------

def _status(raw: bytes) -> dict[str, Any]:
    return {"reachable": True}


PRICE_SCAN = 200_000   # caractères examinés au plus sur une page de tarifs


def _visible_text(html: str) -> str:
    """Texte hors balises et hors script/style, en un seul passage (temps linéaire)."""

    lowered, out, position = html.lower(), [], 0
    while position < len(html):
        start = html.find("<", position)
        if start < 0:
            out.append(html[position:])
            break
        out.append(html[position:start])
        end = html.find(">", start)
        if end < 0:
            break
        tag = lowered[start + 1:end].split(None, 1)[0] if end > start + 1 else ""
        position = end + 1
        if tag in {"script", "style"}:
            close = lowered.find(f"</{tag}", position)
            if close < 0:
                break  # fin de bloc absente : le reste de la page est ignoré
            position = close
        out.append("\n" if tag.strip("/") in _BLOCK_TAGS else " ")
    return "".join(out)


def _label(text: str) -> str | None:
    """Nom de forfait plausible : court, sans chiffre ni montant, sans mot de frais/promo."""

    text = text.strip(" :-–—|")
    words = text.split()
    if not 1 <= len(words) <= 4 or len(text) > 30 or re.search(r"[\d$€£%]", text):
        return None
    if _FEE.search(text) or _PROMO.search(text) or _LEAD.match(text):
        return None
    return text if re.search(r"[^\W\d_]{2}", text) else None


# Mots d'amorce (« From $29 ») : ils ne nomment pas un forfait.
_LEAD = re.compile(r"^(?:from|des|dès|a partir de|à partir de|only|just|seulement|price|prix|"
                   r"now|today)\b", re.IGNORECASE)


def _prices(raw: bytes) -> dict[str, Any]:
    """Forfaits lus sur une page de tarifs : montant, devise, période, facturation, nom.

    Un montant n'est retenu que s'il a une période explicite, un nom de forfait (sur sa
    ligne ou juste avant) et aucun contexte de frais, d'option ou de promotion ; sinon il
    est compté comme rejeté. La devise « $ » seule reste « non précisée » (pays inconnu)."""

    text = _visible_text(raw.decode("utf-8", errors="replace")[:PRICE_SCAN])
    lines = [re.sub(r"\s+", " ", line).strip() for line in text.split("\n")]
    lines = [line for line in lines if line]
    plans, rejected = [], 0
    for index, line in enumerate(lines):
        for match in _PRICE.finditer(line):
            amount = (match.group("a1") or match.group("a2") or match.group("a3")
                      ).replace(",", ".")
            if float(amount) <= 0:
                continue
            if _FEE.search(line) or _PROMO.search(line):
                rejected += 1
                continue
            label = _label(line[:match.start()]) or (
                _label(lines[index - 1]) if index and not _PRICE.search(lines[index - 1])
                else None)
            if label is None:
                rejected += 1
                continue
            period = _PERIOD[match.group("per").lower()]
            around = " ".join(lines[index:index + 2])
            billing = ("annuelle" if period == "an" or _ANNUAL.search(around) else
                       "mensuelle" if _MONTHLY.search(around) else "non précisée")
            symbol = match.group("c1") or match.group("c2") or match.group("c3")
            # Préfixe écrit collé au symbole (« CA$ », « US$ ») : la devise est explicite.
            prefixed = {"CA": "CAD", "C": "CAD", "US": "USD", "AU": "AUD", "A": "AUD",
                        "R": "BRL"}.get(match.group("pre") or "") if symbol == "$" else None
            code = (match.group("code") or prefixed or {
                "€": "EUR", "£": "GBP", "EUR": "EUR", "USD": "USD", "CAD": "CAD",
                "CHF": "CHF", "GBP": "GBP"}.get(symbol, "")).upper()
            value = amount.rstrip("0").rstrip(".") if "." in amount else amount
            # Le nom lu sur la page n'est jamais gardé (texte non fiable) : il prouve
            # seulement qu'il s'agit d'un forfait ; « forfait N » le remplace.
            plan = {"amount": value, "period": period, "billing": billing,
                    "symbol": code or symbol, "currency": code or f"{symbol} (devise non précisée)"}
            if plan not in plans:
                plans.append(plan)
    for number, plan in enumerate(plans, 1):
        plan["label"] = f"forfait {number}"
    return {"plans": plans[:6], "rejected": rejected}


def _plans_text(plans: Sequence[dict]) -> str:
    return " ; ".join(f"{plan['label']} {plan['amount']} {plan['symbol']}/{plan['period']} "
                      f"(facturation {plan['billing']})" for plan in plans)


_DISAMBIGUATION = re.compile(r"\b(?:may refer to|may also refer to|can refer to|peut désigner|peut faire référence)\b", re.IGNORECASE)


def confirm_roles(candidates: Sequence[Candidate], capability: str, context: Context,
                  discovery: Discovery) -> dict[str, Candidate]:
    """Vérification ciblée : le résumé Wikipedia de chaque finaliste établit-il ce rôle ?
    Une seule requête groupée ; un article absent laisse l'information inconnue."""

    titles = [candidate.name for candidate in candidates][:10]
    name = "Wikipedia (vérification ciblée)"
    discovery.queries.append(f"{name} : résumés de {', '.join(titles)}")
    found = _guarded(discovery, name, lambda: fetch(_query(
        {"action": "query", "prop": "extracts", "exintro": 1, "explaintext": 1, "exsentences": 3,
         "exlimit": 10, "redirects": 1, "titles": "|".join(titles)}), context, discovery, _json))
    if not found:
        return {}
    pages = {str(page.get("title")): page for page in found[0].get("query", {}).get("pages", [])}
    updated = {}
    for candidate in candidates:
        page = pages.get(candidate.name)
        ref = "https://en.wikipedia.org/wiki/" + urllib.parse.quote(candidate.name.replace(" ", "_"))
        extract = str((page or {}).get("extract") or "")
        if page is None or page.get("missing") or not extract:
            fact = Fact(ROLE_FACT, "aucun article", "inconnu", "Wikipedia", ref, found[1])
        elif _DISAMBIGUATION.search(extract[:200]):
            # Page d'homonymes (« Django may refer to: ») : elle ne dit rien de l'outil.
            fact = Fact(ROLE_FACT, "homonymes, article de l'outil non identifié", "inconnu",
                        "Wikipedia", ref, found[1])
        elif capability in roles_in(extract):
            fact = Fact(ROLE_FACT, f"confirmé : {capability}", "vérifié", "Wikipedia", ref, found[1])
        elif roles_in(extract):
            # Le résumé établit une AUTRE fonction : preuve contraire, gardée comme telle.
            other = ", ".join(LABELS.get(item, item) for item in roles_in(extract))
            fact = Fact(ROLE_FACT, f"autre rôle établi : {other}", "vérifié", "Wikipedia", ref,
                        found[1])
        else:
            # Un résumé qui ne cite pas l'expression ne prouve pas l'absence du rôle :
            # l'information reste inconnue, elle n'écarte personne.
            fact = Fact(ROLE_FACT, f"non établi par le résumé ({capability})", "inconnu",
                        "Wikipedia", ref, found[1])
        updated[candidate.id] = replace(candidate, facts=candidate.facts + (fact,))
    _source(discovery, name, "lue", len(updated))
    return updated


def verify(candidates: Sequence[Candidate], context: Context, discovery: Discovery
           ) -> dict[str, Candidate]:
    """Site officiel joignable, montants de la page de tarifs : candidats mis à jour."""

    updated: dict[str, Candidate] = {}
    for candidate in candidates:
        site = candidate.site
        facts = list(candidate.facts)
        grades = dict(candidate.grades)
        if not site:
            continue
        try:
            safe_url(site, context.resolver)
        except (UnsafeURL, ValueError) as error:
            facts.append(Fact("site officiel", f"refusé ({error}), non consulté", "inconnu",
                              "Potato", clean(site, 120), None))
            updated[candidate.id] = replace(candidate, facts=tuple(facts))
            continue
        home = _guarded(discovery, "sites officiels", lambda: fetch(site, context, discovery,
                                                                     _status))
        if home is None:
            facts.append(Fact("site officiel", "non vérifié (injoignable ou budget)", "inconnu",
                              "Potato", site, None))
            updated[candidate.id] = replace(candidate, facts=tuple(facts))
            continue
        facts.append(Fact("site officiel", f"{site} joignable", "vérifié", "site officiel", site,
                          home[1]))
        if candidate.cost == "free" and grades.get("cost") == "vérifié":
            facts.append(Fact("prix affichés", "aucun (logiciel libre ; hébergement et "
                              "extensions non chiffrés)", "inconnu", "Potato", site, None))
        else:
            pricing = urllib.parse.urljoin(site.rstrip("/") + "/", "pricing")
            try:
                prices = fetch(pricing, context, discovery, _prices)
            except urllib.error.HTTPError as error:
                prices = None
                facts.append(Fact("prix affichés", f"page /pricing absente (HTTP {error.code})",
                                  "inconnu", "site officiel", pricing, _date(context.now())))
            except (BudgetExceeded, UnsafeURL, OSError, ValueError):
                prices = None
                facts.append(Fact("prix affichés", "non vérifiés", "inconnu", "Potato", pricing,
                                  None))
            if prices is not None:
                plans = prices[0].get("plans") or []
                rejected = prices[0].get("rejected", 0)
                facts.append(Fact(
                    "prix affichés", _plans_text(plans) if plans else
                    f"prix non confirmé ({rejected} montant(s) sans contexte fiable)",
                    "déclaré par le fournisseur" if plans else "inconnu", "site officiel",
                    pricing, prices[1]))
                if plans:
                    grades["cost"] = "déclaré par le fournisseur"
                    facts.append(Fact("pays des tarifs", "non déterminé (tarifs selon la "
                                      "localisation)", "inconnu", "site officiel", pricing,
                                      prices[1]))
        updated[candidate.id] = replace(candidate, facts=tuple(facts), grades=grades)
    _source(discovery, "sites officiels", "lus", len(updated))
    return updated
