"""Évaluation du risque et de la complexité d'une demande, sans appel de modèle.

Le routeur ne lisait que les mots de la demande : « implémente ce que décrit
docs/INVITES.md » restait « risque moyen » alors que la spécification citée
exige un secret haché, un anti-force-brute, un verrou et onze règles métier
(campagne réelle du 2 nov. 2026). Ici, la demande ET les documents qu'elle
cite explicitement sont lus (bornés, sans suivre de lien, jamais un fichier
secret) pour reconnaître trois familles d'exigences : sécurité, concurrence,
contraintes métier. Chaque facteur garde sa provenance (demande ou chemin) et
l'extrait qui l'a déclenché.

Cette évaluation décrit la tâche ; elle ne choisit pas la méthode. Le niveau
« de base » (mots de la demande seuls, règle historique) reste celui qui peut
déclencher une arène ou des candidats supplémentaires : reconnaître un risque
n'impose jamais une arène ni un appel de plus.
"""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path, PurePosixPath
from typing import Any

MAX_DOCUMENTS = 3
MAX_DOCUMENT_BYTES = 256 * 1024
MAX_SIGNAL_CHARS = 120
# Seuls des documents de spécification cités par leur chemin : jamais du code exécuté.
_DOCUMENT = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)*[\w.-]+\.(?:md|markdown|txt|rst|adoc))\b",
                       re.I)
# Un document n'est lu comme spécification que s'il est présenté comme tel juste avant
# son chemin (« décrite dans docs/X.md », « selon SPEC.md ») : jamais le fichier à modifier
# (« corrige la faute dans CHANGELOG.md »).
_SPEC_CUE = re.compile(r"(?:d[ée]crit|sp[ée]cifi|selon|conform[ée]ment|d[ée]fini|voir|"
                       r"described|specified|according to|defined|\bsee\b|\bper\b)",
                       re.I)
SPEC_CUE_WINDOW = 60
# Motifs sur texte replié (minuscules, sans accents). Sans mots courants à double sens :
# « chiffre d'affaires », « fuite mémoire », « colonne Lock », « fil (thread) ».
FACTORS: dict[str, tuple[str, ...]] = {
    "security": (
        # Du plus explicite au plus indirect : l'extrait cité est le plus parlant.
        r"\bsecurite\b", r"\bsecurity\b", r"force brute", r"brute[ -]?force",
        r"mot de passe", r"\bpassword", r"\brate[ _-]?limit", r"\binjection\b",
        r"\bcsrf\b", r"\bxss\b", r"\bssrf\b", r"fuite d.?informations?",
        r"fuite de donnees", r"\b(?:data|information|secret|credential)s? leak",
        r"\bchiffrement\b", r"\bchiffrer\b", r"\bdechiffr", r"\bencrypt",
        r"\bhmac\b", r"\bsha-?256\b", r"\bauthentifi", r"\bauthenticat",
        r"\bpermissionerror\b", r"\bsecret",
    ),
    "concurrency": (
        r"\bconcurren", r"\bsimultane", r"plusieurs threads", r"\bmulti-?thread",
        r"\bthread[- ]?safe", r"\bthreads? (?:concurrent|simultane|parallele)",
        r"\bverrou", r"\brace condition", r"\bcourse critique", r"\batomique",
        r"\batomic", r"\bmutex\b", r"\bdeadlock",
    ),
    "business_rules": (
        r"regles? metier", r"\bbusiness rules?", r"\bidempoten", r"\binvariant",
        r"seul le proprietaire", r"\bonly the owner",
    ),
}
# Une liste de règles numérotées (« 1. … » jusqu'à « 11. … ») est une contrainte métier.
_NUMBERED = re.compile(r"^\s*\d{1,2}[.)]\s+\S", re.M)
MIN_NUMBERED_RULES = 5


def fold(text: str) -> str:
    folded = unicodedata.normalize("NFKD", str(text).casefold())
    return "".join(char for char in folded if not unicodedata.combining(char))


def _excerpt(line: str) -> str:
    """La ligne d'origine qui a déclenché le facteur (repérée ligne à ligne : le texte
    replié n'a pas la longueur du texte d'origine). Texte du dépôt, affiché au terminal
    et lu par l'hôte : secrets masqués, sans contrôle, sans fausse question de Potato."""

    from final_report_render import terminal_safe
    from session_store import scrub

    line = terminal_safe(scrub(line, None)).replace("(oui/non)", "(oui / non)")
    return " ".join(line.split())[:MAX_SIGNAL_CHARS]


def _first_match(text: str, patterns: tuple[str, ...]) -> str | None:
    """Le premier motif (par ordre de priorité) trouvé, et la ligne qui le porte."""

    lines = text.splitlines()
    folded = [fold(line) for line in lines]
    for pattern in patterns:
        for line, plain in zip(lines, folded):
            if re.search(pattern, plain):
                return _excerpt(line)
    return None


def referenced_documents(request: str, workspace: str | Path | None) -> dict[str, str]:
    """Documents de spécification que la demande cite par leur chemin, lus dans le dépôt.

    Lecture bornée, sans suivre de lien, jamais hors du dépôt ni d'un fichier secret ;
    un document illisible est simplement absent (l'évaluation reste celle de la demande)."""

    if workspace is None:
        return {}
    from local_sources import EXCLUDED_DIRECTORIES, _read_regular
    from workspace import WorkspaceError, is_secret_name

    try:
        root = Path(workspace).resolve(strict=True)
    except OSError:
        return {}
    documents: dict[str, str] = {}
    cited = [str(PurePosixPath(match.group(1))) for match in _DOCUMENT.finditer(request)
             if _SPEC_CUE.search(request[max(0, match.start() - SPEC_CUE_WINDOW):match.start()])]
    for name in dict.fromkeys(cited):
        if len(documents) >= MAX_DOCUMENTS:
            break
        path = PurePosixPath(name)
        if (path.is_absolute() or ".." in path.parts
                or any(part in EXCLUDED_DIRECTORIES or is_secret_name(part)
                       for part in path.parts)):
            continue
        try:
            data = _read_regular(root, name)
        except (OSError, WorkspaceError):
            continue
        if len(data) > MAX_DOCUMENT_BYTES or b"\0" in data:
            continue
        documents[name] = data.decode("utf-8", "replace")
    return documents


def assess(request: str, workspace: str | Path | None = None) -> dict[str, Any]:
    """Facteurs de risque reconnus, chacun avec sa source et son extrait."""

    sources = {"request": str(request or ""), **referenced_documents(request, workspace)}
    factors: list[dict[str, str]] = []
    # Une liste de règles numérotées dit mieux les contraintes métier qu'un mot isolé.
    for source, text in sources.items():
        rules = _NUMBERED.findall(text)
        if len(rules) >= MIN_NUMBERED_RULES:
            factors.append({"kind": "business_rules", "source": source,
                            "signal": f"{len(rules)} règles numérotées"})
            break
    for kind, patterns in FACTORS.items():
        if any(item["kind"] == kind for item in factors):
            continue
        for source, text in sources.items():
            signal = _first_match(text, patterns)
            if signal is not None:
                factors.append({"kind": kind, "source": source, "signal": signal})
                break
    order = list(FACTORS)
    factors.sort(key=lambda item: order.index(item["kind"]))
    kinds = {item["kind"] for item in factors}
    return {
        "factors": factors,
        "documents": sorted(name for name in sources if name != "request"),
        # Sécurité ou concurrence : une erreur coûte cher ; plusieurs familles : la tâche
        # croise des exigences qui se contraignent l'une l'autre.
        "risk": "high" if kinds & {"security", "concurrency"} else (
            "medium" if kinds else None),
        "complexity": "high" if len(kinds) >= 2 else ("medium" if kinds else None),
    }


LEVEL_ORDER = {"low": 0, "medium": 1, "high": 2}


def raised(base: str, floor: str | None) -> str:
    """Le plus élevé des deux niveaux : une évaluation ne baisse jamais la règle de base."""

    if floor is None or LEVEL_ORDER.get(floor, 0) <= LEVEL_ORDER.get(base, 0):
        return base
    return floor


FACTOR_LABELS = {"security": "sécurité", "concurrency": "concurrence",
                 "business_rules": "contraintes métier"}


def describe(assessment: dict[str, Any] | None) -> str:
    """Une ligne lisible : chaque facteur reconnu avec sa provenance."""

    factors = (assessment or {}).get("factors") or ()
    return "; ".join(f"{FACTOR_LABELS.get(item['kind'], item['kind'])} "
                     f"({'demande' if item['source'] == 'request' else item['source']} : "
                     f"« {item['signal']} »)" for item in factors)
