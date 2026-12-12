"""Questions de l'entretien facultatif : chargées seulement après un « oui » à l'entretien.

Aucun modèle n'est appelé. Chaque question porte une réponse recommandée (acceptée par
« oui », principe de Spec Kit Clarify), ne vise qu'une décision qui change ce qui sera
construit (Socratic : décisions d'autorité seulement), et disparaît dès que la demande,
les préférences, le projet ou un entretien précédent y répondent déjà (Interview :
chercher avant de demander). Une première série de 3 à 5 questions ; une seconde
seulement pour un projet large, si des décisions importantes restent ouvertes.

Sources des principes (réécrits, rien n'est installé ni recopié) : mthines/agent-skills
`interview` (bdbb518), m4vic/socratic v1.2.0, github/spec-kit v1.2.3 `clarify` — MIT.

Les textes recommandés n'emploient aucun mot d'interdiction : un résumé accepté tel quel
n'ajoute jamais de protection ni de refus à la mission (voir mission_constraints).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

MAX_PER_ROUND = 5


@dataclass(frozen=True)
class Question:
    id: str
    label: str           # repris dans le résumé
    text: str            # question posée
    recommended: str     # réponse proposée, acceptée par « oui »
    known: str           # motif (forme repliée) : la demande y répond déjà
    kinds: tuple[str, ...] = ("site", "app", "platform")
    second_round: bool = False


# Ordre = priorité. « known » est cherché dans la demande et les préférences repliées.
QUESTIONS = (
    Question("audience", "Public et objectif",
             "À qui s'adresse le projet, et que doivent-ils pouvoir faire en premier ?",
             "des clients professionnels, qui doivent comprendre l'offre et prendre contact",
             r"\b(?:pour (?:mes|les|des|nos) (?:clients|patients|eleves|employes|equipes?|"
             r"utilisateurs|visiteurs)|public|cible|audience|destine)"),
    Question("scope", "Contenu de la première version",
             "Que doit contenir la première version, au minimum ?",
             "accueil, services, à propos, contact",
             r"\b(?:pages?|sections?|accueil|contact|rubriques?)\b.*\b(?:et|,)", ("site",)),
    Question("modules", "Modules prioritaires",
             "Quels modules faut-il en premier ?",
             "clients, devis et factures, tâches, tableau de bord",
             r"\b(?:modules?|clients|factur\w*|stocks?|devis|planning|rh|comptabilit\w*)\b"
             r".*\b(?:et|,)", ("app", "platform")),
    Question("users", "Utilisateurs et rôles",
             "Qui se connecte, et avec quels rôles ?",
             "un administrateur et des employés aux droits limités",
             r"\b(?:roles?|administrateurs?|admins?|connexion|comptes? utilisateurs?|login)\b",
             ("app", "platform")),
    Question("stack", "Technologie",
             "Quelle technologie utiliser ?",
             "celle que Polvito propose après comparaison des outils (montrée avant le lancement)",
             r"\b(?:next(?:\.?js)?|react|vue|svelte|wordpress|webflow|django|flask|fastapi|"
             r"laravel|rails|node|express|python|php|tailwind|html)\b"),
    Question("style", "Style visuel",
             "Quel style visuel veux-tu ?",
             "sobre, moderne et premium, typographie forte",
             r"\b(?:style|design|couleurs?|charte|minimaliste|premium|moderne|sobre|logo)\b",
             ("site",)),
    Question("language", "Langue",
             "Dans quelle(s) langue(s) le contenu doit-il être ?",
             "français",
             r"\b(?:francais|anglais|portugais|espagnol|bilingue|multilingue|langues?|english)\b",
             ("site",)),
    Question("data", "Données",
             "Où vivent les données, et faut-il en reprendre d'existantes ?",
             "une base de données choisie par la comparaison des outils, départ à vide",
             r"\b(?:postgres\w*|mysql|sqlite|mongo\w*|supabase|base de donnees|import\w*|"
             r"migration)\b", ("app", "platform"), second_round=True),
    Question("integrations", "Outils existants",
             "Faut-il se connecter à des outils existants (paiement, e-mail, comptabilité) ?",
             "aucun dans la première version",
             r"\b(?:stripe|paypal|whatsapp|gmail|e-?mail|api|integration|connect\w*|"
             r"synchronis\w*)\b", ("app", "platform"), second_round=True),
    Question("later", "Pour plus tard",
             "Qu'est-ce qui peut attendre une version suivante ?",
             "paiement en ligne et application mobile",
             r"\b(?:plus tard|v2|version suivante|hors perimetre|non prioritaire)\b",
             ("platform",), second_round=True),
    Question("success", "Critère de réussite",
             "À quoi verras-tu que la première version est réussie ?",
             "les parcours principaux fonctionnent de bout en bout, vérifiés par des tests",
             r"\b(?:reussi\w*|succes|objectif chiffre|kpi|mesur\w*)\b",
             ("platform",), second_round=True),
)
BY_ID = {question.id: question for question in QUESTIONS}

# Ce que le projet dit déjà de sa technologie (fichiers à la racine, lecture seule).
_STACK_FILES = (
    ("next.config.js", "Next.js (projet existant)"), ("next.config.mjs", "Next.js (projet existant)"),
    ("next.config.ts", "Next.js (projet existant)"), ("package.json", "Node.js (projet existant)"),
    ("pyproject.toml", "Python (projet existant)"), ("requirements.txt", "Python (projet existant)"),
    ("composer.json", "PHP (projet existant)"), ("Gemfile", "Ruby (projet existant)"),
)


def project_kind(folded: str, deep: bool) -> str:
    if deep:
        return "platform"
    if re.search(r"\b(?:site|website|landing|vitrine|blog|portfolio)\b", folded):
        return "site"
    return "app"


def project_facts(workspace: str | Path) -> dict[str, str]:
    """Réponses que le dépôt donne déjà ; rien n'est exécuté."""

    root = Path(workspace)
    for name, label in _STACK_FILES:
        if (root / name).is_file():
            return {"stack": label}
    return {}


def plan(request: str, kind: str, *, preferences: Sequence[str] = (),
         previous: Mapping[str, Mapping[str, Any]] | None = None,
         facts: Mapping[str, str] | None = None) -> tuple[list[str], dict[str, dict[str, str]]]:
    """Questions encore ouvertes (ids, par priorité) et réponses déjà connues (avec source)."""

    from session_intent import _fold

    request_folded = _fold(request)
    preference_folded = _fold(" ".join(preferences))
    known: dict[str, dict[str, str]] = {}
    open_ids: list[str] = []
    for question in QUESTIONS:
        if kind not in question.kinds:
            continue
        if re.search(question.known, request_folded):
            known[question.id] = {"answer": "précisé dans ta demande", "source": "demande"}
        elif (facts or {}).get(question.id):
            known[question.id] = {"answer": facts[question.id], "source": "projet"}
        elif re.search(question.known, preference_folded):
            known[question.id] = {"answer": next(text for text in preferences
                                                 if re.search(question.known, _fold(text))),
                                  "source": "préférence"}
        elif (previous or {}).get(question.id):
            known[question.id] = {"answer": previous[question.id]["answer"],
                                  "source": "entretien précédent"}
        else:
            open_ids.append(question.id)
    return open_ids, known


def round_of(open_ids: Sequence[str], answered: Mapping[str, Any], *, second: bool) -> list[str]:
    """Ids d'une série : jamais une question déjà répondue, au plus MAX_PER_ROUND."""

    pending = [qid for qid in open_ids if qid not in answered
               and BY_ID[qid].second_round == second]
    return pending[:MAX_PER_ROUND]


def render_round(ids: Sequence[str], *, first: bool, known: Mapping[str, Any]) -> list[str]:
    lines = []
    if first and known:
        lines.append("Déjà connu, je ne le redemande pas : " + " ; ".join(
            f"{BY_ID[qid].label.lower()} ({item['source']})" for qid, item in known.items()) + ".")
    lines.append(("Quelques questions" if first else "Dernières décisions importantes")
                 + " — réponds « oui » pour accepter mes recommandations, ou corrige "
                 "par numéro (ex. « 2: … »). « stop » arrête l'entretien.")
    for index, qid in enumerate(ids, 1):
        question = BY_ID[qid]
        lines.append(f"{index}. {question.text} — recommandé : {question.recommended}")
    return lines


_NUMBERED = re.compile(r"(?:^|[\n;])\s*(\d{1,2})\s*[:.)\-]\s*")


def parse_answers(message: str, ids: Sequence[str]) -> tuple[dict[str, dict[str, str]], str]:
    """Réponses d'une série : numérotées, ou « oui » pour toutes les recommandations.

    Sans numéro, une réponse à une seule question lui revient ; sinon elle est gardée
    comme précision libre et les recommandations valent pour le reste (le résumé les
    montre, l'utilisateur les corrige)."""

    from session_intent import _fold, is_yes

    answers: dict[str, dict[str, str]] = {}
    note = ""
    parts = _NUMBERED.split(message)
    if len(parts) > 1:
        note = parts[0].strip()
        for number, text in zip(parts[1::2], parts[2::2]):
            index = int(number) - 1
            text = text.strip(" ;\n")
            if 0 <= index < len(ids) and text:
                accept = is_yes(text) or _fold(text) in {"recommande", "ok recommande"}
                answers[ids[index]] = ({"answer": BY_ID[ids[index]].recommended,
                                        "source": "recommandé"} if accept
                                       else {"answer": text, "source": "toi"})
    elif not (is_yes(message) or _fold(message) in {"recommande", "recommandes",
                                                    "recommandees", "recommandations"}):
        if len(ids) == 1:
            answers[ids[0]] = {"answer": message.strip(), "source": "toi"}
        else:
            note = message.strip()
    for qid in ids:
        answers.setdefault(qid, {"answer": BY_ID[qid].recommended, "source": "recommandé"})
    return answers, note


def summary_order(answers: Mapping[str, Mapping[str, str]]) -> list[str]:
    """Ids montrés dans le résumé, dans l'ordre de leur numéro."""

    return [question.id for question in QUESTIONS if question.id in answers
            and answers[question.id]["answer"] != "précisé dans ta demande"]


def summary_lines(request: str, answers: Mapping[str, Mapping[str, str]],
                  notes: Sequence[str]) -> list[str]:
    lines = [f"Demande (inchangée) : « {request} »"]
    for index, qid in enumerate(summary_order(answers), 1):
        item = answers[qid]
        lines.append(f"{index}. {BY_ID[qid].label} : {item['answer']} ({item['source']})")
    lines.extend(f"- Précision : {note}" for note in notes)
    return lines


def enriched_request(request: str, answers: Mapping[str, Mapping[str, str]],
                     notes: Sequence[str]) -> str:
    """Demande d'origine mot pour mot, puis les précisions : rien n'en est retiré."""

    details = [re.sub(r"^\d+\. ", "- ", line)
               for line in summary_lines(request, answers, notes)[1:]]
    if not details:
        return request
    return (request + "\n\nPrécisions confirmées lors de l'entretien (elles complètent la "
            "demande ci-dessus) :\n" + "\n".join(details))
