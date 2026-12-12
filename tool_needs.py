"""Besoins d'une mission en outils : capacités, critères pondérés, niveau d'effort.

Aucun modèle, aucun réseau, aucune lecture du dépôt. Le vocabulaire ci-dessous décrit des
CAPACITÉS (paiement, OCR, hébergement…), jamais des produits : les candidats viennent des
sources de découverte (tool_discovery), et le même vocabulaire sert à lire leurs
descriptions. Une capacité absente du vocabulaire n'est pas devinée : elle est signalée.

Niveaux d'effort (économie de tokens) :

- ``None``     : demande simple (bug, explication, revue…) — aucune sélection, rien affiché ;
- ``compare``  : création d'un produit ou question explicite sur un outil — sources
                 locales et connaissances vérifiées seulement ;
- ``discover`` : découverte externe demandée explicitement (jamais automatique).
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Mapping, Sequence

# id → (libellé, synonymes repliés). Les synonymes servent aux demandes ET aux descriptions.
CAPABILITIES: dict[str, tuple[str, tuple[str, ...]]] = {
    "storefront": ("boutique en ligne", ("e-commerce", "ecommerce", "boutique", "boutiques",
                   "online store", "storefront", "vendre en ligne", "vente en ligne",
                   "shopping cart", "webshop", "shop")),
    "catalog": ("catalogue produits", ("catalogue", "catalog", "product catalog",
                "inventory", "inventaire", "stocks")),
    "payment": ("paiement", ("paiement", "paiements", "payment", "payments", "checkout",
                "encaissement", "carte bancaire")),
    "site": ("site et pages", ("site", "website", "landing", "landing page", "vitrine",
             "content management", "blog", "portfolio", "site builder", "website builder",
             "static site")),
    "design": ("design et thème", ("design", "theme", "themes", "template", "templates",
               "maquette", "charte")),
    "custom_build": ("développement sur mesure", ("framework", "web framework",
                     "sur mesure", "full-stack")),
    "business_app": ("application métier", ("application metier", "erp", "crm",
                     "gestion", "devis", "back-office", "business app", "low-code",
                     "no-code", "internal tools", "outil interne")),
    "database": ("base de données", ("base de donnees", "database", "sql", "postgresql")),
    "auth": ("comptes et connexion", ("connexion", "login", "authentification",
             "authentication", "roles", "comptes utilisateurs")),
    "hosting": ("hébergement", ("hebergement", "hosting", "deploiement", "deployment",
                "deploy", "serverless")),
    "ocr": ("reconnaissance de texte (OCR)", ("ocr", "optical character recognition",
            "text recognition", "reconnaissance de texte", "numeriser", "numerisees",
            "numerisee", "scannees", "scannes", "scannee", "scanne", "scanned")),
    "document_parsing": ("extraction de documents", ("pdf", "extraction", "document parsing",
                         "parse documents", "data extraction", "invoices")),
    "automation": ("automatisation de flux", ("automatisation", "automatiser", "automatise",
                   "automation", "workflow", "workflows", "zap")),
    "email": ("envoi d'e-mails", ("e-mail", "email", "emails", "newsletter",
              "transactional email")),
    "testing": ("tests", ("tests", "testing", "end-to-end", "e2e", "test runner",
                "browser testing")),
    "analytics": ("mesure d'audience", ("analytics", "statistiques", "audience")),
}
LABELS = {key: label for key, (label, _) in CAPABILITIES.items()}

# Rôles : ce qu'une source EXTERNE doit dire d'un outil pour qu'il tienne cette capacité.
# Expressions précises seulement : un mot isolé (« catalog », « theme », « payment ») ne
# suffit jamais à faire entrer un outil dans une solution.
ROLES: dict[str, tuple[str, ...]] = {
    "storefront": ("e-commerce platform", "ecommerce platform", "e-commerce software",
                   "ecommerce software", "e-commerce framework", "ecommerce framework",
                   "shopping cart software", "online store builder", "online stores",
                   "e-commerce solution", "commerce platform", "e-commerce management platform",
                   "commerce api", "commerce engine", "headless commerce platform",
                   "plateforme e-commerce", "boutique en ligne"),
    "catalog": ("product catalog", "product catalogue", "product information management"),
    "payment": ("payment gateway", "payment processing", "payment processor",
                "payment platform", "payments platform", "payment service provider",
                "online payments", "accept payments", "payments api", "payment api",
                "passerelle de paiement", "paiement en ligne", "prestataire de paiement"),
    "site": ("website builder", "site builder", "content management system",
             "static site generator", "web publishing platform", "createur de site",
             "systeme de gestion de contenu"),
    "design": ("website theme", "website themes", "website templates", "web design tool",
               "ui design tool", "design tool for websites"),
    "custom_build": ("web framework", "web application framework", "full-stack framework",
                     "react framework", "application framework"),
    "business_app": ("customer relationship management", "crm software", "crm platform",
                     "enterprise resource planning", "erp software", "low-code platform",
                     "no-code platform", "internal tools", "business management software",
                     "low-code development platform", "application development platform",
                     "invoicing software"),
    "database": ("relational database", "database management system", "sql database",
                 "database server"),
    "auth": ("authentication service", "identity provider", "identity and access management",
             "single sign-on", "authentication server"),
    "hosting": ("web hosting", "platform as a service", "hosting platform",
                "deployment platform", "static hosting", "cloud hosting", "self-hosted paas",
                "hebergement web", "hebergeur"),
    "ocr": ("ocr", "optical character recognition", "text recognition",
            "reconnaissance de texte", "reconnaissance optique de caracteres"),
    "document_parsing": ("pdf extraction", "document parsing", "data extraction from pdf",
                         "pdf text extraction", "extract text from pdf", "pdf parsing",
                         "document ai", "data extraction", "pdf parser",
                         "document intelligence"),
    "automation": ("workflow automation", "automation platform", "integration platform",
                   "automate workflows"),
    "email": ("email delivery", "transactional email", "email marketing", "email api"),
    "testing": ("end-to-end testing", "browser automation", "testing framework",
                "test framework", "test runner", "e2e testing", "browser testing"),
    "analytics": ("web analytics", "product analytics", "analytics platform"),
}
# Sujets GitHub (topics) qui établissent un rôle, et le premier sert à la recherche.
TOPICS: dict[str, tuple[str, ...]] = {
    "storefront": ("ecommerce", "e-commerce", "ecommerce-platform", "ecommerce-framework",
                   "headless-commerce", "shopping-cart"),
    "catalog": ("product-catalog", "pim", "product-information-management"),
    "payment": ("payment-gateway", "payment-processing", "payments-api"),
    "site": ("static-site-generator", "website-builder", "cms"),
    "custom_build": ("web-framework", "fullstack-framework"),
    "business_app": ("crm", "erp", "low-code", "internal-tools"),
    "database": ("database", "sql-database"),
    "auth": ("authentication", "identity-provider", "sso"),
    "hosting": ("paas", "self-hosted-paas", "web-hosting"),
    "ocr": ("ocr",),
    "document_parsing": ("pdf-extraction", "document-parsing", "pdf-parser"),
    "automation": ("workflow-automation", "ipaas"),
    "email": ("transactional-email", "email-api"),
    "testing": ("e2e-testing", "browser-automation", "end-to-end-testing"),
    "analytics": ("web-analytics", "product-analytics"),
}
# Recherche encyclopédique (Wikipedia) par capacité : mots génériques, jamais la demande.
WEB_QUERIES = {
    "storefront": "e-commerce platform software", "site": "website builder software",
    # « CRM » ne couvre qu'une partie des applications métier ; la question posée est
    # d'abord plateforme existante contre développement.
    "business_app": "low-code development platform",
    "payment": "payment service provider", "hosting": "platform as a service",
    "ocr": "optical character recognition software",
    "document_parsing": "PDF data extraction software",
    "automation": "workflow automation software", "testing": "end-to-end testing software",
    "database": "relational database management system", "email": "email delivery service",
    "analytics": "web analytics software",
}
# Besoins utiles mais pas indispensables : ajoutés seulement quand la solution les justifie
# (du code écrit appelle des tests ; une plateforme hébergée les couvre déjà).
OPTIONAL = {"design", "testing"}
# Ce qu'un rôle établi couvre par définition (une boutique en ligne a un catalogue).
IMPLIES = {"storefront": ("catalog",)}
# Ce qu'une application métier TOUTE FAITE (pas un framework) apporte par construction :
# ses comptes utilisateurs et sa base de données. Un serveur d'identité ou une base à part
# n'y sont pas ajoutés.
IMPLIES_READY = {"business_app": ("auth", "database")}

# Domaines : ce qu'une demande de ce type exige. « main » = la capacité qui définit la
# solution ; les autres se combinent autour (plateforme + paiement + hébergement…).
_DOMAINS = (
    ("e-commerce", r"\b(?:e-?commerce|boutique|vendre en ligne|vente en ligne|online (?:store|shop)|"
                   r"webshop|marketplace)\b",
     "storefront", ("storefront", "catalog", "payment", "hosting", "design", "testing")),
    ("application métier", r"\b(?:application metier|app metier|crm|erp|logiciel de gestion|"
                           r"outil interne|back-office|intranet|gestion des?\b|business app|"
                           r"internal tool)",
     "business_app", ("business_app", "database", "auth", "hosting", "testing")),
    ("documents", r"\b(?:ocr|numeris\w*|scann\w*)\b|\b(?:extra\w*|trait\w*|lire|lecture|analys\w*|"
                  r"automatis\w*|process\w*|pars\w*)\b[^.;]{0,40}\b(?:factures?|pdf|documents?|"
                  r"recus?|bons? de livraison|contrats?|invoices?|receipts?)\b",
     "document_parsing", ("document_parsing",)),
    ("site", r"\b(?:site|website|landing|vitrine|portfolio|blog)\b",
     "site", ("site", "design", "hosting", "testing")),
    ("automatisation", r"\b(?:automatis\w*|automation|workflows?)\b",
     "automation", ("automation",)),
)
_CREATE = re.compile(r"\b(?:cree[rz]?|creer|construi\w*|developpe[rz]?|fais|faire|monte[rz]?|"
                     r"mets? en place|automatise[rz]?|build|create|make|set up|develop)\b")
_ASKS_TOOL = re.compile(r"\b(?:quel(?:le)?s? (?:outils?|plateformes?|technos?|technologies?|"
                        r"solutions?|logiciels?|services?|frameworks?|cms)|compare\w* (?:les )?"
                        r"(?:outils|plateformes|solutions|technologies)|which (?:tool|platform|"
                        r"framework|service)s?|best (?:tool|platform)s?)\b")
# Changement précis dans un code existant : jamais de comparaison d'outils implicite.
_PRECISE = re.compile(r"\b(?:fonction|methode|bouton|classe|module|endpoint|route|champ|colonne|"
                      r"variable|fichier|ligne \d+|composant|function|method|button|class|field)\b"
                      r"|[\w-]+\.(?:py|js|ts|tsx|jsx|php|rb|go|rs|java|html|css|json|md)\b|\w/\w")
_SIMPLE = {"how", "why", "review", "bug-fix", "refactoring", "arena", "architecture",
           "investigation", "teach", "explain"}

# Critères : poids de base, modifiés par les mots de la mission (jamais identiques partout).
BASE_WEIGHTS = {"fit": 3.0, "reliability": 2.0, "security": 1.5, "compatibility": 2.0,
                "cost": 1.0, "performance": 1.0, "maintenance": 1.0, "ease": 1.0,
                "automation": 1.0, "flexibility": 1.0, "scalability": 1.0, "availability": 1.5}
CRITERIA_LABELS = {"fit": "adéquation", "reliability": "fiabilité", "security": "sécurité",
                   "compatibility": "compatibilité", "cost": "coût", "performance": "performance",
                   "maintenance": "maintenance", "ease": "facilité", "automation":
                   "automatisation", "flexibility": "souplesse", "scalability": "évolutivité",
                   "availability": "disponibilité"}
_MODIFIERS = (
    (r"\b(?:professionnel\w*|professional|premium|qualite|quality|serieux|enterprise-grade)\b",
     {"fit": 1, "reliability": 1}),
    (r"\b(?:pas cher|petit budget|budget|gratuit\w*|economique|low cost|cheap|free|"
     r"affordable)\b", {"cost": 2}),
    (r"\b(?:sans code|no-?code|je ne code pas|non technique|je ne connais pas le code|facile\w*|"
     r"simple a gerer|simples? a administrer|facile a administrer|administrer (?:facilement|"
     r"simplement)|autonome|easy|easy to (?:manage|use|run)|user-friendly)\b",
     {"ease": 2, "maintenance": 1}),
    (r"\b(?:petite equipe|equipe reduite|small team|peu de developpeurs)\b",
     {"maintenance": 1.5, "ease": 1}),
    # Intégration à un existant nommé : la compatibilité devient décisive.
    (r"\b(?:integre\w*|integration|connecte\w*|compatible|synchronise\w*) (?:a|avec|to|with) "
     r"(?:notre|nos|mon|mes|l'|le|la|les|our|my|the)?\s?(?:\w+ ){0,2}?(?:erp|crm|"
     r"google workspace|gmail|microsoft 365|office 365|outlook|sharepoint|sage|sap|salesforce|"
     r"hubspot|existant\w*|systemes? existants?|outils? existants?)\b", {"compatibility": 2}),
    (r"\b(?:sur mesure|specifique\w*|personnalis\w*|unique|custom|bespoke|tailored)\b",
     {"flexibility": 2}),
    (r"\b(?:securi\w*|secure|security|sensibles?|sante|medical\w*|rgpd|gdpr|confidenti\w*|"
     r"privee?s?)\b", {"security": 2}),
    (r"\b(?:automatis\w*|automat\w*|api|integr\w*|synchronis\w*)\b", {"automation": 1.5}),
    (r"\b(?:rapide\w*|fast|speed|performan\w*|trafic|traffic|beaucoup de)\b",
     {"performance": 1.5}),
    (r"\b(?:evoluti\w*|evolutive?s?|scalab\w*|montee en charge|croissance|grandir|scale|"
     r"scaling|growth|grow)\b", {"scalability": 2}),
    (r"\b(?:long terme|perenne|maintenance|maintenir|maintenable|maintainable|long-term)\b",
     {"maintenance": 1.5}),
)
# Exigences dures lues dans la mission : un candidat qui les contredit est écarté.
_LOCAL_EXPLICIT = re.compile(r"\b(?:hors ligne|offline|en local|localement|sur ma machine|"
                             r"rien (?:ne doit )?sortir|on-?premise)")
_CONFIDENTIAL = re.compile(r"\b(?:donnees|documents|fichiers|factures)\b[^.;]{0,24}?\b"
                           r"(?:priv\w*|confidentiel\w*|sensibles?)")
# Résidence des données dans une zone nommée : un service hébergé dans cette zone reste
# possible ; elle ne fait pas d'une confidentialité une exécution locale obligatoire.
_DATA_REGION = re.compile(
    r"\b(?:dans|en|hors(?: de)?|quitter|quittent|sortir|within|inside|outside|leave|in) "
    r"(?:l'|l ?|la |le |the )?(?P<zone>union europeenne|ue|europe|eee|eu|european union|france|"
    r"allemagne|germany|suisse|switzerland)\b")
_DATA_WORDS = re.compile(r"\b(?:donnees|documents|fichiers|factures|heberg\w*|stock\w*|"
                         r"data|hosted|hosting|serveurs?)\b")
_SELF_HOSTED = re.compile(r"\b(?:auto-?heberg\w*|self-?host\w*|mes (?:propres )?serveurs|"
                          r"mon serveur|souverain\w*|vps)\b")
# Préférence d'architecture dite par l'utilisateur (demande ou entretien confirmé).
_PREFERS_HOSTED = re.compile(r"\b(?:cle en main|plateforme hebergee|solution hebergee|hebergee pour moi|"
                             r"managed|hosted|turnkey|sans serveur a gerer)\b")
_PREFERS_CONTROL = re.compile(r"\b(?:maitrise du code|controle du code|proprietaire du code|"
                              r"garder la maitrise|own the code|full control|code source a moi)\b")
_INTEGRATION_TARGETS = re.compile(
    r"\b(erp|crm|google workspace|gmail|microsoft 365|office 365|outlook|sharepoint|sage|sap|"
    r"salesforce|hubspot)\b")
_ZERO_COST = re.compile(r"\b(?:gratuit\w*|aucun abonnement|zero euro|0 ?euro|free)\b")


def fold(text: str) -> str:
    text = unicodedata.normalize("NFKD", text.lower())
    text = "".join(char for char in text if not unicodedata.combining(char))
    return re.sub(r"[’`]", "'", text)


_PATTERNS = {key: re.compile(r"(?<![\w-])(?:" + "|".join(
    re.escape(word) for word in sorted(words, key=len, reverse=True)) + r")(?![\w-])")
    for key, (_, words) in CAPABILITIES.items()}


def capabilities_in(text: str, among: Sequence[str] | None = None) -> tuple[str, ...]:
    """Capacités nommées dans une DEMANDE (mots usuels, par mot entier)."""

    folded = fold(text)
    return tuple(key for key in (among or CAPABILITIES) if _PATTERNS[key].search(folded))


_ROLE_PATTERNS = {key: re.compile(r"(?<![\w-])(?:" + "|".join(
    re.escape(phrase) for phrase in sorted(phrases, key=len, reverse=True)) + r")(?![\w-])")
    for key, phrases in ROLES.items()}


def roles_in(text: str, among: Sequence[str] | None = None) -> tuple[str, ...]:
    """Capacités qu'une description externe ÉTABLIT (expression de rôle précise)."""

    folded = fold(text)
    return tuple(key for key in (among or ROLES) if _ROLE_PATTERNS[key].search(folded))


def roles_from_topics(topics: Sequence[str], among: Sequence[str] | None = None) -> tuple[str, ...]:
    names = {fold(str(topic)) for topic in topics}
    return tuple(key for key in (among or TOPICS) if names & set(TOPICS.get(key, ())))


@dataclass(frozen=True)
class Needs:
    level: str | None                 # None, « compare », « discover »
    domains: tuple[str, ...] = ()
    main: str | None = None
    capabilities: tuple[str, ...] = ()
    weights: Mapping[str, float] = field(default_factory=dict)
    local_only: bool = False
    self_hosted: bool = False
    zero_cost: bool = False
    reasons: tuple[str, ...] = ()     # pourquoi ces poids : lisible par l'utilisateur
    optional: tuple[str, ...] = ()    # utiles seulement si la solution les justifie
    prefers: str | None = None        # « hosted », « control » ou None
    integrations: tuple[str, ...] = ()  # systèmes existants nommés (ERP, Google Workspace…)
    data_region: str | None = None    # résidence des données exigée (« UE »…), hors local
    # Un service hébergé est admis sous conditions (zone, contrat) : ni local imposé, ni libre.
    cloud_allowed: bool = False
    # Juridictions de fournisseurs exclues par la demande (« us » : soumis au CLOUD Act).
    excluded_jurisdictions: tuple[str, ...] = ()
    # Produits imposés pour une capacité (« payment » → « CMI ») : le classement n'en met
    # pas d'autre à leur place ; lus par le raisonnement, jamais devinés.
    imposed: tuple[tuple[str, str], ...] = ()
    # Plan de recherche du raisonnement : catégories de produits du secteur (anglais, mots
    # génériques) et produits candidats (nom, rôle, site officiel) — des hypothèses que la
    # découverte vérifie en ligne avant tout classement, jamais des faits.
    categories: tuple[str, ...] = ()
    proposed: tuple[tuple[str, str, str], ...] = ()
    sector_terms: tuple[str, ...] = ()   # termes du secteur, langues des éditeurs comprises
    # Noms publics à rechercher (logiciel imposé, réglementation), extraits et cités de la
    # demande par le raisonnement ; jamais la demande elle-même.
    lookups: tuple[str, ...] = ()
    # Exigences impératives à vérifier sur les candidats (tool_checks) : (id, type, énoncé,
    # mots qui la déclarent, expressions qui l'excluent) ; budget : (id, montant, devise,
    # période). Lus par le raisonnement, jamais devinés.
    checks: tuple[tuple[str, str, str, tuple[str, ...], tuple[str, ...]], ...] = ()
    budget: tuple = ()


def _region(folded: str) -> str | None:
    """Zone de résidence exigée : une région après une préposition, dans une phrase qui
    parle de données ou d'hébergement (« entreprise en France » n'en est pas une)."""

    for sentence in re.split(r"[.;!?\n]", folded):
        match = _DATA_REGION.search(sentence)
        if match and _DATA_WORDS.search(sentence):
            return match.group("zone")
    return None


# « lesquels peuvent tourner en local ? » demande ce qui est possible : pas une exigence.
_POSSIBILITY = re.compile(r"\b(?:peut|peuvent|pourrai\w*|possible|can|could|lesquels|"
                          r"lesquelles|which|quels?|quelles?)\b")
_CLOUD_ALLOWED = re.compile(
    r"\b(?:cloud|saas|service (?:en ligne|heberge|externe)|hebergeur|online service)\b"
    r"[^.;?]{0,40}?\b(?:acceptable|accepte|admis|autorise|permis|allowed|accepted|ok)\b")
_US_EXCLUDED = re.compile(r"\bcloud act\b|\b(?:fournisseurs?|hebergeurs?|services?|"
                          r"providers?|vendors?) (?:americains?|us|des etats-unis)\b")


def _local_explicit(folded: str) -> bool:
    for sentence in re.split(r"(?<=[.;!?\n])", folded):
        for match in _LOCAL_EXPLICIT.finditer(sentence):
            before = sentence[max(0, match.start() - 40):match.start()]
            if not (sentence.rstrip().endswith("?") and _POSSIBILITY.search(before)):
                return True
    return False


_NEGATION = re.compile(r"\b(?:pas|plus|jamais|aucun\w*|not|never|isn t|no)\b")


def _cloud_allowed(folded: str) -> bool:
    """« un cloud n'est acceptable que s'il est hébergé en Suisse » admet un cloud sous
    conditions ; « un cloud n'est pas acceptable » l'exclut."""

    return any(_NEGATION.search(match.group()) is None
               for match in _CLOUD_ALLOWED.finditer(folded))


def _local_only(folded: str) -> bool:
    """Exécution locale exigée : dite explicitement (pas demandée en question), ou des
    données confidentielles sans zone de résidence nommée ni cloud admis (le plus prudent
    quand rien d'autre n'est dit)."""

    if _local_explicit(folded):
        return True
    return _CONFIDENTIAL.search(folded) is not None and _region(folded) is None \
        and not _cloud_allowed(folded)


def asks_tool_choice(text: str) -> bool:
    return _ASKS_TOOL.search(fold(text)) is not None


def level_for(text: str, methodology: str | None = None, *, discover: bool = False) -> str | None:
    """Effort proportionné : rien pour une demande simple, jamais de découverte implicite."""

    folded = fold(text)
    if discover:
        return "discover"
    if asks_tool_choice(text):
        return "compare"
    if methodology in _SIMPLE:
        return None
    if not _CREATE.search(folded) or _PRECISE.search(folded):
        return None
    return "compare" if any(re.search(pattern, folded) for _, pattern, _, _ in _DOMAINS) else None


def analyse(text: str, methodology: str | None = None, *, discover: bool = False,
            level: str | None = None) -> Needs:
    level = level or level_for(text, methodology, discover=discover)
    if level is None:
        return Needs(None)
    folded = fold(text)
    domains, main, capabilities = [], None, []
    for name, pattern, domain_main, needed in _DOMAINS:
        if name == "site" and main in {"storefront", "business_app"}:
            continue  # « site e-commerce » : la boutique couvre déjà le site
        if re.search(pattern, folded):
            domains.append(name)
            main = main or domain_main
            capabilities.extend(needed)
    named = capabilities_in(text)
    explicit = set(named)
    if "ocr" in named and main == "document_parsing":
        main = "ocr"
    for capability in (main, *named):
        if capability == "site" and main in {"storefront", "business_app"}:
            continue
        if capability and capability not in capabilities and capability != "custom_build":
            capabilities.append(capability)
    if main is None and named:
        main = named[0]
    weights = dict(BASE_WEIGHTS)
    reasons = []
    for pattern, changes in _MODIFIERS:
        match = re.search(pattern, folded)
        if match:
            for key, delta in changes.items():
                weights[key] += delta
            reasons.append(f"« {match.group(0)} » → " + ", ".join(
                CRITERIA_LABELS[key] for key in changes) + " comptent davantage")
    optional = tuple(item for item in dict.fromkeys(capabilities)
                     if item in OPTIONAL and item not in explicit and item != main)
    hosted, control = _PREFERS_HOSTED.search(folded), _PREFERS_CONTROL.search(folded)
    prefers = None if bool(hosted) == bool(control) else "hosted" if hosted else "control"
    integrations: list[str] = []
    if weights["compatibility"] > BASE_WEIGHTS["compatibility"]:
        integrations = list(dict.fromkeys(match.group(1).upper() if len(match.group(1)) <= 3
                                          else match.group(1).title()
                                          for match in _INTEGRATION_TARGETS.finditer(folded)))
    return Needs(level, tuple(domains), main, tuple(dict.fromkeys(capabilities)), weights,
                 optional=optional, prefers=prefers, integrations=tuple(integrations),
                 local_only=_local_only(folded), data_region=_region(folded),
                 cloud_allowed=_cloud_allowed(folded),
                 excluded_jurisdictions=("us",) if _US_EXCLUDED.search(folded) else (),
                 self_hosted=_SELF_HOSTED.search(folded) is not None,
                 zero_cost=_ZERO_COST.search(folded) is not None, reasons=tuple(reasons))
