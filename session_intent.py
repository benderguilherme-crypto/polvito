"""Classement déterministe d'un message de session : question, action, contrôle ou ambigu.

Aucun modèle n'est appelé. Le doute ne lance jamais rien : un message qu'aucune
règle ne range avec certitude devient une question de clarification. Une
question ne peut jamais devenir une écriture ; seule une action le peut, et
seulement si son verbe dit quel type de travail lancer.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

QUESTION, ACTION, CONTROL, AMBIGUOUS = "question", "action", "control", "ambiguous"


@dataclass(frozen=True)
class Intent:
    kind: str
    name: str = ""          # contrôle visé, sujet d'une question, méthodologie d'une action
    text: str = ""
    point: int | None = None
    lines: int | None = None
    language: str = "fr"
    methodology: str | None = None  # écriture possible, à confirmer explicitement


def _fold(text: str) -> str:
    """Minuscules sans accents ni ponctuation de bord : la forme comparée."""

    decomposed = unicodedata.normalize("NFKD", text.lower())
    plain = "".join(char for char in decomposed if not unicodedata.combining(char))
    plain = plain.replace("’", "'")
    return re.sub(r"\s+", " ", plain).strip(" .!?;:,")


CONTROLS = {
    "exit": {"quitte", "quitter", "exit", "quit", "bye", "au revoir", "a plus", "ciao"},
    "status": {"status", "statut", "etat", "ou en est on", "ou en est-on", "on en est ou",
               "ou en sommes nous", "ou en sommes-nous", "where are we", "progress",
               "avancement"},
    # « resume » nu reste un résumé : seul /resume ou une phrase française explicite reprend.
    "resume": {"reprends", "reprendre", "reprends le run", "relance le run",
               "reprends le run interrompu"},
    # Pause reprenable : jamais une annulation (voir run_pause).
    "pause": {"pause", "mets en pause", "met en pause", "pause le run", "mets le run en pause"},
    "cancel": {"annule", "annuler", "cancel", "arrete le run", "stop le run",
               "annule le run"},
    # GitHub : chaque écriture distante reste confirmée par un « oui » qui lui est propre.
    "publish": {"publie", "publie la livraison", "publie la branche", "ouvre la pr",
                "publish"},
    "pr": {"etat de la pr", "statut de la pr", "ou en est la pr", "la ci", "etat de la ci"},
    "merge": {"merge la pr", "fusionne la pr", "merge"},
    "report": {"rapport", "le rapport", "montre le rapport", "montre-moi le rapport",
               "montre moi le rapport", "affiche le rapport", "report", "show report",
               "show the report", "final report", "rapport final"},
    "runs": {"runs", "historique", "liste des runs", "mes runs", "history"},
    # Le commit d'une livraison : toujours proposé, puis confirmé par un « oui » à part.
    "commit": {"commit", "commite", "commiter", "commite la livraison", "commite-la",
               "commite la", "fais le commit", "commit the delivery"},
    "help": {"aide", "help", "?", "que sais-tu faire", "que peux-tu faire"},
    # Préparer le projet : diagnostic sans exécution ; les recettes attendent un « oui ».
    "setup": {"setup", "prepare le projet", "prepare ce projet", "prepare mon projet",
              "prepare the project", "set up the project", "configure la verification"},
    "continue": {"continue", "continuer", "vas-y", "vas y", "go on", "keep going",
                 "la suite", "suite", "go", "on continue"},
}

# Verbe d'action -> méthodologie. Sans verbe reconnu, aucune écriture.
ACTION_VERBS = (
    ("bug-fix", ("corrige", "corriger", "repare", "reparer", "fixe", "fix", "debug",
                 "debugue", "resous", "resoudre")),
    ("refactoring", ("refactorise", "refactoriser", "refactor", "renomme", "renommer",
                     "simplifie", "simplifier", "nettoie", "nettoyer", "extrais",
                     "rename", "simplify", "clean up")),
    ("feature", ("construis", "construire", "cree", "creer", "ajoute", "ajouter",
                 "implemente", "implementer", "ecris", "ecrire", "developpe", "genere", "mets a jour", "mettre a jour", "modifie", "modifier",
                 "change", "changer", "remplace", "remplacer", "supprime", "supprimer",
                 "retire", "retirer", "integre", "branche", "build", "create", "add",
                 "implement", "write", "update", "change", "replace", "remove",
                 "delete")),
)
# Demande explicite d'une nouvelle méthode (lecture ou mission) : toujours confirmée.
# Seules des tournures qui visent le code, pas le dernier résultat, sont reconnues ;
# « explique pourquoi … » ou « comment … ? » restent des questions sur le dernier run.
RUN_PHRASES = (
    ("why", ("cherche la cause", "chercher la cause", "cherche pourquoi", "chercher pourquoi",
             "trouve la cause", "trouver la cause", "trouve pourquoi", "trouver pourquoi",
             "recherche la cause", "rechercher la cause", "analyse pourquoi",
             "analyser pourquoi", "etudie pourquoi", "etudier pourquoi", "investigue pourquoi",
             "enquete sur", "diagnostique pourquoi", "find the root cause",
             "investigate why", "find out why")),
    ("how", ("analyse comment", "analyser comment", "etudie comment", "etudier comment",
             "explore comment", "explorer comment", "investigue comment",
             "analyse le fonctionnement", "analyser le fonctionnement",
             "etudie le fonctionnement", "etudier le fonctionnement",
             "investigate how", "find out how", "study how")),
    ("architecture", ("propose une architecture", "proposer une architecture",
                      "concois une architecture", "concevoir une architecture",
                      "concois l'architecture", "concevoir l'architecture",
                      "dessine l'architecture", "design the architecture",
                      "design an architecture", "propose an architecture")),
    ("review", ("fais une revue", "faire une revue", "fais la revue", "faire la revue",
                "relis ce changement", "relire ce changement", "relis le changement",
                "relis mon changement", "review this change", "review the change",
                "review my change")),
    ("arena", ("compare des approches", "comparer des approches", "compare les approches",
               "comparer les approches", "compare deux approches", "comparer deux approches",
               "compare plusieurs approches", "mets en concurrence", "compare approaches")),
    ("mission", ("lance une mission", "lancer une mission", "mission :", "start a mission",
                 "run a mission")),
)
# Verbe d'étude sans objet reconnu : on demande quelle méthode, rien n'est lancé.
STUDY_VERBS = ("analyse", "analyser", "etudie", "etudier", "explore", "explorer",
               "investigue", "examine", "examiner", "compare", "comparer", "diagnostique",
               "audite", "analyze", "investigate", "study", "explore")
# Verbes de lecture : répondre, jamais écrire.
READ_VERBS = ("explique", "expliquer", "resume", "resumer", "montre", "montrer", "affiche",
              "liste", "lister", "dis", "dis-moi", "decris", "decrire", "detaille",
              "raconte", "rappelle", "cite", "donne", "explain", "summarize", "summarise",
              "show", "list", "tell", "describe", "recap")
QUESTION_WORDS = ("pourquoi", "comment", "qu'est-ce", "qu est-ce", "quoi", "quel", "quelle",
                  "quels", "quelles", "ou ", "combien", "est-ce", "est ce", "que ",
                  "qu'", "qui ", "lequel", "laquelle", "why", "how", "what", "which",
                  "where", "when", "who", "is ", "are ", "does", "did", "do ", "can i")
POLITE = ("peux-tu", "peux tu", "pourrais-tu", "pourrais tu", "tu peux", "tu pourrais",
          "can you", "could you", "please", "s'il te plait", "stp", "merci de")
FILLERS = ("ok", "okay", "bon", "alors", "maintenant", "now", "et", "puis", "ensuite",
           "d'accord", "parfait", "super", "top", "bien")
TOPICS = (
    ("why", (r"\bpourquoi\b", r"\bwhy\b", r"\braison", r"justifi", r"\bchoisi", r"\bchoix\b")),
    ("undefined", (r"undefined", r"non[ -]?defini", r"indefini", r"\breste", r"restant",
                   r"pas encore fait", r"not done", r"remaining", r"\blimites?\b",
                   r"manque")),
    ("files", (r"\bfichiers?\b", r"\bfiles?\b", r"\bdiff\b", r"\bmodifi", r"\bchange",
               r"\btouche", r"\blivre")),
    ("tests", (r"\btests?\b", r"verifi", r"recette", r"\bchecks?\b")),
    ("summary", (r"\bresume", r"\bsummar", r"\brecap", r"\bsynthese\b", r"en bref")),
)
# Une demande tournée vers la conversation (« écris-moi un résumé », « corrige-moi
# si… », « supprime le point 2 de ta liste ») n'est jamais une modification du dépôt.
_CONVERSATIONAL = re.compile(
    r"^\S+-(?:moi|nous)\b|\b(?:me|us)\b|\bta (?:reponse|liste)\b|\bton (?:message|rapport|resume)\b"
    r"|\b(?:the|your|that) (?:answer|list|reply|summary)\b|\bde (?:ta|la) reponse\b"
    r"|\b(?:resume|summary|rapport|report|recap|status|statut|bilan)\b"
    r"|\b(?:les |des )?modeles\b|\bmodels?\b|\bpool\b"
    r"|\b(?:more )?details?\b|\bplus de details\b|\bplus precis"
)
_ADDRESSED = re.compile(r"^\S+-(?:moi|nous)\b|\b(?:me|us)\b|\bta (?:reponse|liste)\b"
                        r"|\bton (?:message|rapport|resume)\b|\b(?:your|the) (?:answer|reply)\b")
_POINT = re.compile(r"\b(?:le\s+)?(?:points?|items?|element|n[°o])\s*(?:n[°o]\s*)?(\d{1,2})\b"
                    r"|\b(\d{1,2})(?:e|eme|er|nd|th|st)?\s+point\b")
_LINES = re.compile(r"\ben\s+(\d{1,2})\s+(?:lignes?|points?|phrases?)\b"
                    r"|\bin\s+(\d{1,2})\s+(?:lines?|points?|sentences?)\b")


# Choix d'une option d'une réponse précédente (« faisons la deuxième », « je prends
# l'option 2 », « on part sur la première ») : une décision, jamais un lancement direct.
_ORDINALS = {"premiere": 1, "premier": 1, "1re": 1, "1ere": 1, "deuxieme": 2, "seconde": 2,
             "second": 2, "2e": 2, "2eme": 2, "troisieme": 3, "3e": 3, "3eme": 3,
             "quatrieme": 4, "4e": 4, "4eme": 4, "first": 1, "second_": 2, "third": 3}
_CHOICE_VERB = re.compile(
    r"^(?:faisons|fais|faites|allons[- ]y|on (?:part|va) (?:sur|avec)|on fait|je (?:prends|choisis|"
    r"retiens|veux)|prenons|choisissons|retenons|va pour|pour|"
    r"partons sur|go (?:pour|with|for)|let'?s (?:do|go with)|i(?:'ll)? (?:take|choose|pick))\b")
_CHOICE_TARGET = re.compile(
    r"\b(?:l['e ]\s*|la |le )?(?:(?:option|solution|approche|proposition|variante|choix)\s+"
    r"(?:n[°o]\s*)?(\d{1,2})|(\d{1,2})|(" + "|".join(sorted(
        (word for word in _ORDINALS if not word.endswith("_")), key=len, reverse=True))
    + r"))\b")


def choice_point(folded: str) -> int | None:
    """Numéro d'option choisi, ou None : il faut un verbe de choix ET une option."""

    lead = _strip_lead(folded)
    # Changement d'avis : « non, je prends l'option 1 », « plutôt la première ».
    lead = re.sub(r"^(?:non|no|finalement|en fait|actually)\b[ ,]*", "", lead)
    lead = re.sub(r"^(?:plutot|rather)\b[ ,]*", "pour ", lead)
    verb = _CHOICE_VERB.match(lead)
    if not verb:
        return None
    rest = lead[verb.end():].strip(" ,:")
    if len(rest.split()) > 4:  # « fais la deuxième étape du plan puis … » : une demande
        return None
    target = _CHOICE_TARGET.search(rest)
    if not target:
        return None
    number, bare, word = target.groups()
    return int(number or bare) if (number or bare) else _ORDINALS[word]


def _language(text: str) -> str:
    from final_report import detect_language

    return detect_language(text)


def _strip_lead(folded: str) -> str:
    changed = True
    while changed:
        changed = False
        for word in (*POLITE, *FILLERS):
            if folded.startswith(word + " ") or folded.startswith(word + ","):
                folded = folded[len(word):].lstrip(" ,")
                changed = True
    return folded


def _starts_with(folded: str, words) -> str | None:
    for word in sorted(words, key=len, reverse=True):
        if folded == word or re.match(rf"{re.escape(word)}(?:[\s,'-]|$)", folded):
            return word
    return None


def action_methodology(folded: str) -> str | None:
    lead = _strip_lead(folded)
    for methodology, verbs in ACTION_VERBS:
        if _starts_with(lead, verbs):
            return methodology
    return None


def run_methodology(folded: str) -> str | None:
    lead = _strip_lead(folded)
    for name, phrases in RUN_PHRASES:
        if _starts_with(lead, phrases):
            return name
    return None


def classify(message: str) -> Intent:
    text = message.strip()
    language = _language(text) if text else "fr"
    folded = _fold(text)
    if not folded:
        return Intent(AMBIGUOUS, "empty", text, language=language)
    if folded.startswith("/"):
        return Intent(CONTROL, folded[1:].split(" ", 1)[0], text, language=language)
    for name, phrases in CONTROLS.items():
        # « résume » (accentué) demande un résumé, jamais une reprise de run.
        if name == "resume" and "résum" in text.lower():
            continue
        if folded in phrases:
            return Intent(CONTROL, name, text, language=language)

    chosen = choice_point(folded)
    if chosen is not None:
        return Intent(ACTION, "choose", text, point=chosen, language=language)
    lead = _strip_lead(folded)
    method = run_methodology(folded)
    if method:
        phrase = _starts_with(lead, dict(RUN_PHRASES)[method]) or ""
        if not lead[len(phrase):].strip(" :,"):
            return Intent(AMBIGUOUS, "too_short", text, language=language)
        return Intent(ACTION, method, text, language=language)
    if _starts_with(lead, STUDY_VERBS) and not text.rstrip().endswith("?"):
        return Intent(AMBIGUOUS, "which_method", text, language=language)

    point_match = _POINT.search(folded)
    point = int(next(group for group in point_match.groups() if group)) if point_match else None
    lines_match = _LINES.search(folded)
    lines = int(next(group for group in lines_match.groups() if group)) if lines_match else None
    lead = _strip_lead(folded)
    polite = lead != folded and any(folded.startswith(word) for word in POLITE)
    methodology = action_methodology(folded)
    asks = (text.rstrip().endswith("?") or _starts_with(lead, QUESTION_WORDS) is not None
            or _starts_with(lead, READ_VERBS) is not None)

    if methodology and len(lead.split()) < 2:
        return Intent(AMBIGUOUS, "too_short", text, point=point, language=language)
    if methodology and _CONVERSATIONAL.search(lead):
        # Verbe d'écriture mais objet conversationnel : jamais lancé sans confirmation.
        # Question seulement si c'en est une, ou si la demande s'adresse à Potato
        # (« écris-moi un résumé ») sur un sujet qu'il sait lire ; sinon on propose
        # le run, qui attend un « oui » (« crée la page de rapport mensuel »).
        topic = next((name for name, patterns in TOPICS
                      if any(re.search(pattern, folded) for pattern in patterns)), "general")
        if asks or (_ADDRESSED.search(lead) and topic != "general"):
            return Intent(QUESTION, topic, text, point=point, lines=lines, language=language)
        return Intent(AMBIGUOUS, "conversational", text, point=point, language=language,
                      methodology=methodology)
    # « peux-tu corriger … ? » est une demande d'action, pas une question.
    if methodology and (polite or not asks):
        return Intent(ACTION, methodology, text, point=point, language=language)
    if asks:
        topic = next((name for name, patterns in TOPICS
                      if any(re.search(pattern, folded) for pattern in patterns)), "general")
        return Intent(QUESTION, topic, text, point=point, lines=lines, language=language)
    return Intent(AMBIGUOUS, "unclassified", text, point=point, language=language)


def is_yes(message: str) -> bool:
    return _fold(message) in {"oui", "o", "yes", "y", "ok", "d'accord", "vas-y", "vas y",
                              "go", "confirme", "lance", "lance-le", "c'est ca", "exact"}


def is_no(message: str) -> bool:
    return _fold(message) in {"non", "n", "no", "annule", "laisse", "laisse tomber",
                              "stop", "pas maintenant"}
