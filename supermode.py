"""Décision déterministe et composition figée des méthodologies Potato."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import asdict, dataclass
from typing import Any, Mapping, Sequence

from methodology import (
    CANONICAL_TASK_TYPES,
    METHODOLOGY_TASK_TYPES,
    MethodologyCatalog,
    MethodologyError,
)


PLAN_VERSION = "supermode.v1"
RULES_VERSION = "principles.v2"
AUTHORITY_PRECEDENCE = (
    "runtime_invariant",
    "policy",
    "methodology",
    "principle",
)


class DecisionPlanError(ValueError):
    pass


def _canonical(value: Mapping[str, Any]) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _digest(value: Mapping[str, Any]) -> str:
    material = {key: item for key, item in value.items() if key != "decision_digest"}
    return hashlib.sha256(_canonical(material).encode("utf-8")).hexdigest()


def _normalized_tokens(value: str) -> tuple[str, ...]:
    folded = unicodedata.normalize("NFKD", value.casefold())
    ascii_text = "".join(
        character for character in folded if not unicodedata.combining(character)
    )
    return tuple(re.findall(r"[a-z0-9]+", ascii_text))


@dataclass(frozen=True)
class LexicalRequest:
    """Vue normalisée avec correspondance par tokens et expressions contiguës."""

    tokens: tuple[str, ...]

    @classmethod
    def parse(cls, value: str) -> "LexicalRequest":
        return cls(_normalized_tokens(value))

    @property
    def token_set(self) -> frozenset[str]:
        return frozenset(self.tokens)

    def contains(self, expression: str) -> bool:
        expected = _normalized_tokens(expression)
        if not expected or len(expected) > len(self.tokens):
            return False
        size = len(expected)
        return any(
            self.tokens[index:index + size] == expected
            for index in range(len(self.tokens) - size + 1)
        )

    def contains_any(self, expressions: Sequence[str]) -> bool:
        return any(self.contains(expression) for expression in expressions)

    def has_any_token(self, tokens: Sequence[str] | set[str]) -> bool:
        return bool(self.token_set.intersection(tokens))

@dataclass(frozen=True)
class DecisionPlan:
    plan_version: str
    rules_version: str
    original_request: str
    normalized_objective: str
    task_type: str
    selected_methodology: str | None
    selection_source: str
    state: str
    confidence: float
    ambiguity_state: str
    topology_requested: str | None
    topology_proposed: str
    write_intent: bool
    applicable_principles: tuple[str, ...]
    applicable_skills: tuple[str, ...]
    evidence_requirements: tuple[Mapping[str, Any], ...]
    verification_requirements: tuple[Mapping[str, Any], ...]
    risk: str
    constraints: tuple[str, ...]
    decision_reasons: tuple[str, ...]
    rejected_alternatives: tuple[Mapping[str, Any], ...]
    runtime_status: str
    authority_precedence: tuple[str, ...]
    decision_digest: str

    def as_dict(self) -> dict[str, Any]:
        # Le passage JSON normalise les tuples pour produire une forme persistable.
        return json.loads(json.dumps(asdict(self), ensure_ascii=False))


def validate_decision_plan(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Valide un plan figé sans relancer le routeur ni les règles courantes."""

    if not isinstance(raw, Mapping):
        raise DecisionPlanError("decision_plan must be an object")
    required = {
        "plan_version", "rules_version", "original_request", "normalized_objective",
        "task_type", "selected_methodology", "selection_source", "state",
        "confidence", "ambiguity_state", "topology_requested", "topology_proposed",
        "write_intent", "applicable_principles", "applicable_skills",
        "evidence_requirements", "verification_requirements", "risk", "constraints",
        "decision_reasons", "rejected_alternatives", "runtime_status",
        "authority_precedence", "decision_digest",
    }
    if set(raw) != required:
        raise DecisionPlanError("decision_plan fields are invalid")
    for field in (
        "applicable_principles", "applicable_skills", "evidence_requirements",
        "verification_requirements", "constraints", "decision_reasons",
        "rejected_alternatives", "authority_precedence",
    ):
        if not isinstance(raw[field], (list, tuple)):
            raise DecisionPlanError(f"decision_plan {field} must be a list")
    if raw["state"] not in {
        "ready", "ambiguous", "methodology_not_runtime_implemented",
        "native_superseded",
    }:
        raise DecisionPlanError("decision_plan state is invalid")
    if raw["ambiguity_state"] not in {"resolved", "ambiguous"}:
        raise DecisionPlanError("decision_plan ambiguity state is invalid")
    if raw["selection_source"] not in {"natural", "explicit", "measured"}:
        raise DecisionPlanError("decision_plan selection source is invalid")
    if raw["task_type"] not in {*CANONICAL_TASK_TYPES, "ambiguous"}:
        raise DecisionPlanError("decision_plan task_type is invalid")
    if raw["topology_proposed"] not in {"solo", "arena", "swarm"}:
        raise DecisionPlanError("decision_plan topology is invalid")
    if tuple(raw["authority_precedence"]) != AUTHORITY_PRECEDENCE:
        raise DecisionPlanError("decision_plan authority precedence is invalid")
    if not isinstance(raw["confidence"], (int, float)) or not 0 <= raw["confidence"] <= 1:
        raise DecisionPlanError("decision_plan confidence is invalid")
    if raw["state"] == "ambiguous" and (
        raw["selected_methodology"] is not None
        or raw["ambiguity_state"] != "ambiguous"
        or raw["write_intent"] is not False
    ):
        raise DecisionPlanError("ambiguous decision_plan is inconsistent")
    if raw["state"] == "ready" and raw["runtime_status"] not in {
        "executable", "executable_but_blocked_without_capability",
    }:
        raise DecisionPlanError("ready decision_plan must be executable")
    if raw["state"] == "methodology_not_runtime_implemented" and (
        raw["runtime_status"] not in {"runtime_not_implemented", "native_entrypoint_only"}
    ):
        raise DecisionPlanError("non-runtime decision_plan status is inconsistent")
    if raw["state"] == "native_superseded" and raw["runtime_status"] != "native_superseded":
        raise DecisionPlanError("native superseded decision_plan is inconsistent")
    frozen = json.loads(_canonical(dict(raw)))
    if _digest(frozen) != frozen["decision_digest"]:
        raise DecisionPlanError("decision_plan digest mismatch")
    return frozen


class PrincipleComposer:
    """Règles versionnées : elles conseillent, elles n'accordent aucun droit."""

    version = RULES_VERSION

    def __init__(self) -> None:
        self.rules: dict[str, tuple[str, ...]] = {
            "bug-fix": (
                "fix-root-causes", "prove-it-works",
                "test-behavior-not-implementation",
            ),
            "feature": ("model-the-domain", "prove-it-works"),
            "refactoring": (
                "laziness-protocol", "minimize-reader-load", "prove-it-works",
                "test-behavior-not-implementation",
            ),
            "architect": (
                "foundational-thinking", "exhaust-the-design-space",
                "boundary-discipline",
            ),
        }

    def compose(
        self,
        methodology: str,
        request: str,
        *,
        topology: str,
    ) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
        principles = list(self.rules.get(methodology, ()))
        skills: list[str] = []
        lexical = LexicalRequest.parse(request)
        experience_signal = lexical.contains_any(
            ("interface", "experience utilisateur", "visual")
        ) or lexical.has_any_token({"ui", "ux"})
        if methodology == "feature" and experience_signal:
            principles.append("experience-first")
        if lexical.has_any_token({"typescript", "ts", "tsx"}):
            principles.append("type-system-discipline")
            skills.append("typescript-best-practices")
        if topology == "arena":
            skills.append("arena")
        return (
            tuple(dict.fromkeys(principles)),
            tuple(dict.fromkeys(skills)),
            (
                "rules are deterministic and versioned",
                f"principle composition rules: {self.version}",
            ),
        )


def methodology_accepts(catalog: Any, methodology: str, task_type: str) -> bool:
    """Le catalogue accepte-t-il ce type de tâche pour cette méthodologie ? Même règle
    que ProgramCoordinator.start (``compatible_task_types``, « all » compris)."""
    accepted = set(catalog.resolve(methodology).compatible_task_types)
    return "all" in accepted or task_type in accepted


class SuperMode:
    """Transforme une demande en plan structuré, sans exécuter de provider."""

    # Les expressions spécifiques désignent une opération complète. Elles sont
    # évaluées par tokens ; l'expression la plus longue est la plus spécifique.
    _SPECIFIC_INTENTS: tuple[tuple[str, tuple[str, ...]], ...] = (
        ("autopilot-full", ("autopilot full", "autopilot-full")),
        ("autopilot-stack", ("autopilot stack", "autopilot-stack")),
        ("trace-forensics", (
            "trace forensics", "distributed trace", "traces distribuees",
            "analyse cette trace", "analyze this trace",
        )),
        ("runtime-forensics", ("runtime forensics", "production incident", "incident runtime", "forensics")),
        ("authoring-a-skill", ("author a skill", "write a skill", "creer un skill")),
        ("visual-parity", ("visual parity", "pixel perfect", "parite visuelle")),
        ("session-pickup", ("session pickup", "pick up this session", "reprendre cette session")),
        ("pause-safely", ("pause safely", "pause safe", "mettre en pause proprement")),
        ("multi-phase-plan", ("multi phase plan", "multi-phase plan", "plan multi phase")),
        ("worktree-cleanup", ("worktree cleanup", "clean up stale worktree", "clean up stale worktrees", "nettoyer les worktrees")),
        ("opening-a-pr", (
            "open a pull request", "open pull request", "opening a pr",
            "ouvrir une pull request", "ouvrir une pr", "ouvre une pull request",
            "ouvre une pr",
        )),
        ("autonomous-run", ("autonomous", "autonomously", "de facon autonome", "sans supervision")),
        ("orchestrate", ("orchestrate", "orchestrer", "coordonne ces agents")),
        ("babysit", ("babysit", "surveille ce job", "surveille cette pr", "long-running job")),
        ("shipping", ("ship this release", "ship la release", "livre cette release", "prépare et livre ce changement")),
        ("hillclimb", ("hillclimb", "hill climb", "optimise iterativement ce benchmark")),
        ("prototype", ("prototype", "proof of concept", " poc ")),
        ("eval", ("run an eval", "evaluation du systeme", "benchmark evaluation")),
        ("investigation", ("investigate", "investigation", "unknown code path", "enquete")),
    )

    _OPERATIONAL_INTENTS: tuple[tuple[str, tuple[str, ...]], ...] = (
        ("arena", ("arena", "run an arena", "lance une arena")),
        ("architect", (
            "concois l architecture", "concois architecture", "design the architecture",
            "design architecture", "architect this", "architecte ce systeme",
        )),
        ("interrogate", (
            "review", "revue", "interrogate", "revue critique", "critique ce changement",
        )),
        ("figure-it-out", (
            "figure it out", "analyse", "analyze", "inspecte", "inspect",
        )),
    )

    # Intentions de stratégie explicites, hors vocabulaire du code (1er nov., batterie de
    # décisions : « aide-moi à décider », « sur plusieurs jours » restaient sans méthode).
    # Décider entre des options : alternatives, compromis, décision, vérification
    # indépendante — le parcours architect, en lecture seule.
    _DECISION_INTENTS = (
        "aide moi a decider", "aidez moi a decider", "help me decide", "quelle option choisir",
        "quelle option dois je", "which option should", "dois je choisir", "prends la decision",
        "arbitre entre", "tradeoff between",
    )
    # Projet de plusieurs jours : un plan par phases vérifiables d'abord (multi-phase-plan,
    # lecture seule), puis la mission phase par phase.
    _LONG_PROJECT_INTENTS = (
        "sur plusieurs jours", "sur plusieurs semaines", "over several days",
        "over several weeks", "en plusieurs etapes sur", "projet de plusieurs",
    )
    # Recherche documentaire hors du code : les agents de Potato n'ont aucun accès réseau.
    # Jamais forcée sur une méthode qui lirait seulement le dépôt.
    _WEB_RESEARCH_INTENTS = (
        "fais une recherche", "faire une recherche", "recherche sur internet",
        "recherche sur le web", "search the web", "web research", "etat de l art",
        "state of the art", "veille sur", "meilleures pratiques du marche",
    )
    WEB_RESEARCH_REASON = ("web research requested: Potato's agents have no network access; "
                           "the host researches, Potato can confront the sources it is given")

    _WHY_INTENTS = (
        "why", "pourquoi", "explain why", "explique pourquoi",
        "root cause explanation",
    )
    _HOW_INTENTS = (
        "how", "comment fonctionne", "comment marche", "explain how",
        "explique comment", "explain", "explique",
    )
    _FIX_VERBS = {"fix", "corrige", "corriger", "repare", "reparer", "repair"}
    _IMPLEMENT_VERBS = {"implement", "implements", "implemente", "implementer"}
    _ADD_VERBS = {"add", "adds", "ajoute", "ajouter"}
    _WRITE_VERBS = {"write", "writes", "ecris", "ecrire"}
    _REFACTOR_VERBS = {
        "refactor", "refactors", "refactorise", "refactoriser", "refactoring",
    }
    _CLEAN_VERBS = {"clean", "cleans", "nettoie", "nettoyer"}
    _OPTIMIZE_VERBS = {"optimize", "optimizes", "optimise", "optimiser"}
    _PERF_TOKENS = {
        "performance", "performances", "latence", "latency", "slow", "slowness",
        "bottleneck", "lent", "lente", "lents", "lentes", "lenteur",
    }
    # Ordres d'amélioration : avec un sujet de performance, ils demandent un changement
    # (« rends-la conforme à l'objectif », « accélère l'export », « speed up »).
    # « le bug rend l'export lent » décrit, il n'ordonne pas (« rend » ≠ « rends »).
    _IMPROVE_ORDERS = {
        "ameliore", "ameliorez", "improve", "reduis", "reduisez", "reduce", "diminue",
        "diminuez", "baisse", "baissez", "cut", "shorten",
    }
    # Leur complément proche porte sur la performance (« réduis le temps de réponse ») :
    # « améliore le message d'erreur ; l'export est lent » n'en demande aucune.
    _PERF_OBJECTS = _PERF_TOKENS | {"temps", "time", "times"}
    _PERF_OBJECT_WINDOW = 6
    # « rends-la conforme à cet objectif » : l'objectif est nommé plus haut dans la
    # demande ; seulement sans autre correction demandée (« corrige … et rends … »).
    _MAKE_ORDERS = {"rends", "rendez"}
    # Verbes de performance par nature, comme « optimise ».
    _SPEEDUP_VERBS = {"accelere", "accelerez", "accelerer", "accelerate", "accelerates"}
    _PERF_PHRASES = ("temps de reponse", "temps d execution", "response time",
                     "execution time", "run time")
    # Un but comparatif (« plus rapide », « faster ») avec « make » ou « rends » : « make »
    # seul fait aussi « make a report on the slow export ».
    _FASTER = ("faster", "quicker", "plus rapide", "plus rapides", "moins lent", "moins lente")
    _FASTER_ORDERS = {"make", "rends", "rendez", "speed"}
    # Une demande d'amélioration de performance est une correction de code : le
    # parcours writer existant, plus une preuve de performance déclarée (jamais les
    # seuls tests fonctionnels). Le diagnostic seul reste perf-issue, en lecture seule.
    _PERFORMANCE_WRITER = "bug-fix"
    _REPAIR_OBJECTS = {
        "bug", "bugs", "correction", "correctif", "fix", "regression", "erreur",
    }
    _FEATURE_OBJECTS = {
        "feature", "features", "fonctionnalite", "fonctionnalites",
    }
    _TEST_OBJECTS = {"test", "tests", "unitaire", "unitaires", "unit"}
    _DOC_OBJECTS = {"documentation", "docs", "doc", "readme"}
    _INDEPENDENCE_MARKERS = {
        "independent", "independante", "independant", "separate", "distincte",
    }
    # Évaluer du code existant sans le changer : l'intention porte sur le livrable
    # (des constats), pas sur un mot isolé ; une écriture ordonnée l'emporte toujours.
    _ASSESSMENT_TOKENS = {
        "audit", "audite", "auditer", "auditez", "revue", "relecture", "relire",
        "review", "reviewer", "examine", "examiner", "examen",
    }
    # Interdiction portant sur tout le code (pas sur un fichier nommé) : « sans modifier
    # bench.py » borne une écriture, « aucune modification du code » l'exclut.
    _GLOBAL_READONLY_CONSTRAINTS = (
        "aucune modification du code", "aucune modification de code",
        "aucune modification au code", "sans modification du code", "sans modifier le code",
        "ne modifie pas le code", "ne pas modifier le code", "ne modifie rien",
        "sans rien modifier", "sans rien changer", "ne change rien", "lecture seule",
        "read only", "read-only", "no code change", "no code changes",
        "without changing anything", "without changing the code",
        "without modifying the code", "do not modify the code", "do not change the code",
        "do not modify anything", "ne change aucun fichier", "ne modifie aucun fichier",
        "ne touche a aucun fichier", "do not change any file", "do not modify any file",
        "do not change any files", "do not modify any files", "don t modify any files",
        "don t change any files",
    )
    _READONLY_CONSTRAINTS = (
        "ne doit pas etre modifie", "sans modifier", "sans le modifier",
        "ne modifie pas", "ne pas modifier", "do not modify",
        "without modifying", "must not be modified", *_GLOBAL_READONLY_CONSTRAINTS,
    )
    # « ne modifie rien dans vendor/ », « ne change rien au comportement » : l'interdiction
    # porte sur un lieu ou un objet nommé, pas sur tout le code (voir _global_readonly).
    _LOCALIZERS = {"dans", "de", "d", "du", "des", "sous", "a", "au", "aux", "en", "sur",
                   "in", "inside", "under", "to", "of", "from", "on", "else", "other"}
    # « rien du tout », « rien du code », « anything in the repo » : tout le code.
    # « d'autre », « elsewhere », « sauf pricing.py », « dans le reste du code » : bornés.
    _ELSEWHERE = {"autre", "autres", "else", "elsewhere", "other", "ailleurs", "sauf",
                  "except", "excepte", "hormis", "besides", "reste", "rest"}
    _EXISTING = {"existant", "existants", "existante", "existantes", "existing"}
    _WHOLE = {"tout", "code", "projet", "depot", "repo", "repository", "codebase", "source",
              "sources", "programme", "logiciel", "all"}
    # Un intitulé d'opération employé comme nom (« rends l'analyse plus rapide », « la
    # revue du code est lente ») désigne le sujet de la demande, pas un ordre. Précédé
    # d'un verbe support (« fais une revue », « run an analysis »), il reste un ordre.
    _DETERMINERS = {"l", "la", "le", "les", "un", "une", "des", "du", "d", "cette", "ce",
                    "cet", "ces", "son", "sa", "ses", "leur", "leurs", "notre", "nos",
                    "votre", "vos", "mon", "ma", "mes", "the", "a", "an", "this", "that",
                    "these", "those", "our", "your", "my", "its", "their"}
    _SUPPORT_VERBS = {"fais", "faites", "fait", "faire", "lance", "lancez", "lancer",
                      "mene", "menez", "mener", "realise", "realisez", "realiser",
                      "effectue", "effectuez", "effectuer", "do", "perform", "conduct",
                      "run", "carry",
                      # Demander un livrable nommé, c'est l'ordonner (« demande une revue »).
                      "demande", "demandent", "demandons", "veux", "voudrais", "voulons",
                      "souhaite", "souhaitons", "want", "need", "needs", "request",
                      "requests", "asks"}
    # Le livrable est un rapport de constats (« par rapport à » n'en est pas un).
    _REPORT_DELIVERABLES = {"rapport", "report", "constats", "findings"}
    _READONLY_CONSTRAINTS_RULE = (("readonly", _READONLY_CONSTRAINTS),)
    # L'objet d'un verbe d'action est cherché dans les mots qui le suivent :
    # « ajoute deux fonctionnalités … ; les tests doivent passer » ajoute des
    # fonctionnalités, pas des tests.
    _OBJECT_WINDOW = 4

    _TASK_TYPES = METHODOLOGY_TASK_TYPES

    def __init__(
        self,
        methodology_catalog: MethodologyCatalog,
        *,
        principles: PrincipleComposer | None = None,
    ) -> None:
        self.catalog = methodology_catalog
        self.principles = principles or PrincipleComposer()

    @staticmethod
    def _matching_rules(
        lexical: LexicalRequest,
        rules: Sequence[tuple[str, Sequence[str]]],
    ) -> tuple[str, ...]:
        scored: list[tuple[int, str]] = []
        for methodology, expressions in rules:
            lengths = [
                len(_normalized_tokens(expression))
                for expression in expressions
                if lexical.contains(expression)
            ]
            if lengths:
                scored.append((max(lengths), methodology))
        if not scored:
            return ()
        best = max(score for score, _ in scored)
        return tuple(dict.fromkeys(
            methodology for score, methodology in scored if score == best
        ))

    @classmethod
    def _global_readonly(cls, lexical: LexicalRequest) -> bool:
        """Interdiction de modifier tout le code : une occurrence suivie d'un lieu ou d'un
        objet (« ne modifie rien dans vendor/ ») borne l'écriture, elle ne l'exclut pas."""

        tokens = lexical.tokens
        for expression in cls._GLOBAL_READONLY_CONSTRAINTS:
            expected = _normalized_tokens(expression)
            size = len(expected)
            for index in range(len(tokens) - size + 1):
                if tokens[index:index + size] != expected:
                    continue
                following = tokens[index + size] if index + size < len(tokens) else None
                after = tokens[index + size + 1:index + size + 3]
                # « aucune modification du code existant », « sans rien modifier d'autre »,
                # « no code changes elsewhere » : bornés (le nouveau, l'objet de l'ordre).
                if following in cls._EXISTING or cls._ELSEWHERE.intersection(
                        (following, *after[:2])):
                    continue
                if following in cls._LOCALIZERS and cls._WHOLE.intersection(after):
                    return True
                # Seul « rien » / « anything » peut être borné par ce qui suit ; « aucune
                # modification du code » ou « no code changes » portent déjà sur tout.
                # « aucun fichier existant du dossier tests/ » est borné, lui aussi.
                if expected[-1] not in {"rien", "anything", "fichier", "file", "files"} \
                        or following not in cls._LOCALIZERS | cls._EXISTING:
                    return True
        return False

    @classmethod
    def _nominal_only(cls, lexical: LexicalRequest, expressions: Sequence[str]) -> bool:
        """Chaque occurrence des expressions est un nom (déterminant devant, sans verbe
        support) : le sujet de la demande, jamais un ordre."""

        tokens = lexical.tokens
        found = False
        for expression in expressions:
            expected = _normalized_tokens(expression)
            size = len(expected)
            for index in range(len(tokens) - size + 1):
                if not expected or tokens[index:index + size] != expected:
                    continue
                found = True
                before = tokens[index - 1] if index else None
                # « fais une revue », « fais-en un audit » : le verbe support est proche.
                governors = tokens[max(0, index - 3):max(0, index - 1)]
                if before not in cls._DETERMINERS or cls._SUPPORT_VERBS.intersection(
                        governors):
                    return False
        return found

    @classmethod
    def _write_ordered(cls, lexical: LexicalRequest) -> bool:
        """Une écriture est ordonnée (correction, ajout, optimisation…) et aucune
        interdiction ne porte sur tout le code."""

        return bool(cls._action_candidates(lexical)) and not cls._global_readonly(lexical)

    def _operational(self, lexical: LexicalRequest) -> tuple[str, ...]:
        """Intentions opérationnelles réellement ordonnées.

        Face à une écriture ordonnée, un intitulé d'opération employé comme nom (« rends
        l'analyse plus rapide ») ne fait pas du livrable une analyse en lecture seule.
        Sans écriture ordonnée, rien ne change (« une analyse du module » reste une analyse).
        """

        operational = self._matching_rules(lexical, self._OPERATIONAL_INTENTS)
        if not operational or not self._write_ordered(lexical):
            return operational
        rules = dict(self._OPERATIONAL_INTENTS)
        return tuple(item for item in operational
                     if not self._is_readonly(item)
                     or not self._nominal_only(lexical, rules[item]))

    @classmethod
    def _context_candidates(cls, lexical: LexicalRequest) -> tuple[str, ...]:
        candidates: list[str] = []
        if lexical.has_any_token(cls._REPAIR_OBJECTS):
            candidates.append("bug-fix")
        if lexical.has_any_token(cls._FEATURE_OBJECTS):
            candidates.append("feature")
        if lexical.has_any_token({"architecture", "architectural", "architecte"}):
            candidates.append("architect")
        if cls._perf_subject(lexical):
            candidates.append("perf-issue")
        if lexical.has_any_token({"debug", "debugging", "debugger", "debuggeur"}):
            candidates.append("figure-it-out")
        if lexical.has_any_token(cls._TEST_OBJECTS):
            candidates.append("tdd")
        if lexical.has_any_token(cls._DOC_OBJECTS):
            candidates.append("technical-writing")
        return tuple(dict.fromkeys(candidates))

    _PLURAL_PARTS = {
        "deux", "trois", "quatre", "plusieurs", "two", "three", "four", "several",
        "chacune", "chacun", "each",
    }

    @classmethod
    def _declares_independent_parts(cls, request: str) -> bool:
        """Parties indépendantes déclarées : un marqueur d'indépendance et plusieurs parties."""
        lexical = LexicalRequest.parse(request)
        # Une demande normalisée tient sur une ligne : « 1. … 2. … » y reste lisible.
        numbered = len(set(re.findall(r"(?:^|\s)(\d+)[.)]\s", request)))
        markers = cls._INDEPENDENCE_MARKERS | {
            "independantes", "independants", "separates", "distinctes", "distincts",
        }
        return lexical.has_any_token(markers) and (
            lexical.has_any_token(cls._PLURAL_PARTS) or numbered >= 2)

    # Un verbe d'action gouverné par un conditionnel ou une question indirecte est un
    # conseil, pas un ordre : « dis-moi ce qu'il faudrait corriger », « what should I
    # fix », « s'il faut optimiser ». « il faut corriger X » (indicatif) reste un ordre.
    _ADVICE_MODALS = {"faudrait", "devrait", "devraient", "devrais", "devrions", "devriez",
                      "pourrait", "pourraient", "pourrais", "pourrions", "pourriez",
                      "should", "would", "could", "might", "ought"}
    _ADVICE_QUESTIONS = {"comment", "quoi", "what", "whether", "which"}
    _ADVICE_PAIRS = {("ce", "qu"), ("ce", "que"), ("s", "il"), ("faut", "il")}
    _ADVICE_WINDOW = 4
    _ADVISED = "_advised_"
    # Sous une interdiction globale, une demande de diagnostic se lit à sa question ou
    # à son livrable ; une simple mention « lecture seule » n'en est pas une.
    _DIAGNOSIS_ASKS = {"dis", "dites", "trouve", "trouvez", "indique", "indiquez", "tell",
                       "find", "identify", "identifie", "diagnostic", "diagnosis",
                       "diagnostique", "rapport", "report", "constats", "findings",
                       "cherche", "determine", "explain"}
    # Un diagnostic de cause (« d'où vient l'écart ») plutôt qu'un relevé de constats.
    _CAUSE_TOKENS = {"vient", "viennent", "provient", "proviennent", "cause", "causes",
                     "causent", "origine", "comes", "caused", "causing", "pourquoi", "why"}

    @classmethod
    def _action_verbs(cls) -> set[str]:
        return (cls._FIX_VERBS | cls._IMPLEMENT_VERBS | cls._ADD_VERBS | cls._WRITE_VERBS
                | cls._REFACTOR_VERBS | cls._CLEAN_VERBS | cls._OPTIMIZE_VERBS
                | cls._SPEEDUP_VERBS | cls._IMPROVE_ORDERS | cls._MAKE_ORDERS
                | cls._FASTER_ORDERS)

    # « could you fix », « pourrais-tu corriger », « s'il te plaît, corrige » : une
    # demande polie adressée à l'interlocuteur reste un ordre.
    _ADDRESSEE = {"you", "tu", "vous", "u"}
    _PLEASE = {("te", "plait"), ("vous", "plait")}
    # Entre une question indirecte et son verbe : « what to fix », « comment le corriger »,
    # « quoi corriger » ; « here is what to do: fix » sépare la question de l'ordre.
    _QUESTION_FILLERS = {"to", "le", "la", "les", "l", "lui", "les", "we", "i", "on", "nous",
                         "je", "il", "faut", "faudrait", "should", "must", "doit", "dois",
                         "devrait", "devrions", "needs", "need", "would", "could"}

    @classmethod
    def _advice_governs(cls, before: Sequence[str]) -> bool:
        for position, token in enumerate(before):
            following = before[position + 1:position + 3]
            if token in cls._ADVICE_MODALS:
                if following[:1] and following[0] in cls._ADDRESSEE \
                        and not cls._ADVICE_QUESTIONS.intersection(before[:position]):
                    continue  # « could you fix » : une demande ; « what would you fix » non
                return True
            if token in cls._ADVICE_QUESTIONS and all(
                    item in cls._QUESTION_FILLERS for item in before[position + 1:]):
                return True
            if (token, following[0] if following else None) in cls._ADVICE_PAIRS:
                if tuple(before[position + 2:position + 4]) in cls._PLEASE:
                    continue  # « s'il te plaît »
                return True
        return False

    @classmethod
    def _advice_masked(cls, lexical: LexicalRequest) -> LexicalRequest:
        """Les verbes d'action employés comme conseil sont retirés de la lecture des
        ordres (positions conservées) ; les autres occurrences restent des ordres."""

        tokens = list(lexical.tokens)
        verbs = cls._action_verbs()
        for index, token in enumerate(lexical.tokens):
            if token not in verbs:
                continue
            # La fenêtre s'arrête à la proposition : « … faudrait corriger, puis
            # corrige-le » garde l'ordre final.
            start = index
            while start > max(0, index - cls._ADVICE_WINDOW) \
                    and lexical.tokens[start - 1] not in cls._CLAUSE_STARTS \
                    and lexical.tokens[start - 1] not in verbs:
                start -= 1
            before = lexical.tokens[start:index]
            if cls._advice_governs(before):
                tokens[index] = cls._ADVISED
        return LexicalRequest(tuple(tokens))

    @classmethod
    def _action_candidates(cls, lexical: LexicalRequest) -> tuple[str, ...]:
        lexical = cls._advice_masked(lexical)
        tokens = lexical.token_set
        implement = bool(tokens.intersection(cls._IMPLEMENT_VERBS))
        add = bool(tokens.intersection(cls._ADD_VERBS))
        write = bool(tokens.intersection(cls._WRITE_VERBS))
        repair_object = bool(tokens.intersection(cls._REPAIR_OBJECTS))
        feature_object = bool(tokens.intersection(cls._FEATURE_OBJECTS))
        test_object = bool(tokens.intersection(cls._TEST_OBJECTS))
        doc_object = bool(tokens.intersection(cls._DOC_OBJECTS))
        independent = bool(tokens.intersection(cls._INDEPENDENCE_MARKERS))
        separate_feature_clause = independent or (
            lexical.has_any_token({"and", "et"})
            and bool(tokens.intersection(cls._FIX_VERBS | cls._REFACTOR_VERBS))
        )
        update = lexical.contains_any((
            "update", "updates", "mets a jour", "mettre a jour", "met a jour",
        ))

        creation_verbs = cls._ADD_VERBS | cls._WRITE_VERBS | cls._IMPLEMENT_VERBS
        tests_are_object = cls._object_of(lexical, creation_verbs, cls._TEST_OBJECTS)
        docs_are_object = cls._object_of(
            lexical, cls._WRITE_VERBS | {"update", "updates"}, cls._DOC_OBJECTS
        ) or (update and doc_object and not feature_object)
        features_are_object = cls._object_of(lexical, creation_verbs, cls._FEATURE_OBJECTS)

        candidates: list[str] = []
        # Des tests ou une documentation simplement mentionnés (« les tests doivent
        # passer », « format décrit dans README.md ») ne font pas le livrable.
        # Des tests sont le livrable seulement s'ils sont l'objet du verbe : « vérifie avec
        # les tests du projet » ou un « n'ajoute aucun jeton » cité dans un contrat ne
        # font pas d'une réparation une écriture de tests (bf-c3, validation du 17 oct.).
        if test_object and (add or write or implement) and tests_are_object:
            candidates.append("tdd")
        if doc_object and (write or update) and (docs_are_object or not feature_object):
            candidates.append("technical-writing")
        if tokens.intersection(cls._REFACTOR_VERBS) or (
            tokens.intersection(cls._CLEAN_VERBS)
            and lexical.has_any_token({"code", "dead", "mort"})
        ):
            candidates.append("refactoring")
        if cls._performance_order(lexical):
            candidates.append(cls._PERFORMANCE_WRITER)
        elif tokens.intersection(cls._OPTIMIZE_VERBS):
            candidates.append("perf-issue")
        if tokens.intersection(cls._FIX_VERBS) or (implement and repair_object):
            candidates.append("bug-fix")
        # « Implémente la livraison décrite dans docs/X.md, avec des tests » : un ordre
        # d'implémenter dont l'objet n'est ni des tests ni une documentation — ils ne sont
        # que mentionnés. Réel (2 nov., préparation de la démonstration) : sans le mot
        # « fonctionnalité », la demande restait « ambiguë » et Potato aurait questionné.
        ordered_build = (implement and not tests_are_object and not docs_are_object
                         and cls._imperative_write(lexical))
        if (implement or add) and (features_are_object or ordered_build or (
                not test_object and not doc_object)) and (
            (feature_object and (separate_feature_clause or not repair_object))
            or (not feature_object and not repair_object)
        ):
            candidates.append("feature")
        return tuple(dict.fromkeys(candidates))

    @classmethod
    def _performance_order(cls, lexical: LexicalRequest) -> bool:
        """Changement de performance ordonné : optimiser, ou un ordre d'amélioration sur
        un sujet de performance. Une interdiction de toucher au code l'exclut."""
        if cls._global_readonly(lexical):
            return False
        lexical = cls._advice_masked(lexical)
        tokens = lexical.token_set
        sequence = lexical.tokens
        speed_up = any(token == "speed" and "up" in sequence[index + 1:index + 4]
                       for index, token in enumerate(sequence))
        return bool(tokens.intersection(cls._OPTIMIZE_VERBS | cls._SPEEDUP_VERBS)) \
            or speed_up or (
                bool(tokens.intersection(cls._FASTER_ORDERS))
                and lexical.contains_any(cls._FASTER)) or any(
                token in cls._IMPROVE_ORDERS and cls._PERF_OBJECTS.intersection(
                    sequence[index + 1:index + 1 + cls._PERF_OBJECT_WINDOW])
                for index, token in enumerate(sequence)) or (
                cls._make_order(lexical) and cls._perf_subject(lexical)
                and not tokens.intersection(cls._FIX_VERBS))

    @classmethod
    def _make_order(cls, lexical: LexicalRequest) -> bool:
        """« rends-la conforme » ordonne un changement ; « rends des constats » ne
        demande qu'un rapport (son complément est le livrable, pas le code)."""

        sequence = lexical.tokens
        return any(token in cls._MAKE_ORDERS and not cls._REPORT_DELIVERABLES.intersection(
            sequence[index + 1:index + 4]) for index, token in enumerate(sequence))

    @classmethod
    def _perf_subject(cls, lexical: LexicalRequest) -> bool:
        return lexical.has_any_token(cls._PERF_TOKENS) \
            or lexical.contains_any(cls._PERF_PHRASES)

    @classmethod
    def performance_change(cls, request: str) -> bool:
        """La demande porte sur la performance du code à changer : un ordre de
        performance, ou une correction dont l'objet est la lenteur (« corrige la
        lenteur de l'export », pas « corrige le bug de l'export lent »)."""
        lexical = LexicalRequest.parse(request)
        return cls._performance_order(lexical) or cls._object_of(
            lexical, cls._FIX_VERBS, cls._PERF_TOKENS)

    @classmethod
    def _object_of(cls, lexical: LexicalRequest, verbs: set[str], objects: set[str]) -> bool:
        """Un mot de ``objects`` suit de près un verbe de ``verbs`` (son complément)."""
        tokens = lexical.tokens
        return any(
            token in verbs and any(item in objects
                                   for item in tokens[index + 1:index + 1 + cls._OBJECT_WINDOW])
            for index, token in enumerate(tokens)
        )

    # Des corrections demandées comme livrable laissent ouverte une écriture : sans
    # contrainte explicite de lecture seule, l'ambiguïté est réelle (l'humain tranche).
    _FIX_DELIVERABLES = {"correction", "corrections", "correctif", "correctifs", "fix",
                         "fixes", "patch", "patches"}

    @classmethod
    def _assessment_intent(cls, lexical: LexicalRequest) -> bool:
        """Évaluer l'existant (audit, revue, examen) sans ordre d'écriture.

        Sans le mot « audit » ou « revue », la même intention se lit au livrable : un
        rapport de constats demandé sous une interdiction de modifier tout le code
        (« vérifie chaque règle du README. Aucune modification du code : un rapport … »).
        """
        if cls._imperative_write(lexical):
            return False
        assessed = lexical.token_set.intersection(cls._ASSESSMENT_TOKENS)
        if assessed and cls._write_ordered(lexical) and cls._nominal_only(
                lexical, tuple(assessed)):
            # « la revue des logs est lente : accélère-la » ordonne une écriture ; la
            # revue n'est que son sujet.
            return False
        if not assessed:
            return cls._report_deliverable(lexical) and cls._global_readonly(lexical)
        readonly = lexical.contains_any(cls._READONLY_CONSTRAINTS)
        return readonly or not lexical.token_set.intersection(cls._FIX_DELIVERABLES)

    @classmethod
    def _report_deliverable(cls, lexical: LexicalRequest) -> bool:
        tokens = lexical.tokens
        return any(token in cls._REPORT_DELIVERABLES
                   and not (token == "rapport" and index and tokens[index - 1] == "par")
                   for index, token in enumerate(tokens))

    @classmethod
    def _incidental(cls, lexical: LexicalRequest, methodology: str) -> bool:
        """Tests ou documentation seulement mentionnés, jamais l'objet d'un verbe
        d'écriture : « vérifie avec les tests du projet », « l'objectif du README ».
        Avec un verbe de création (« ajoute deux fonctions avec leurs tests »), ils
        peuvent faire partie du livrable : jamais écartés."""
        if lexical.has_any_token(cls._ADD_VERBS | cls._WRITE_VERBS | cls._IMPLEMENT_VERBS):
            return False
        if methodology == "tdd":
            return not cls._object_of(
                lexical, cls._ADD_VERBS | cls._WRITE_VERBS | cls._IMPLEMENT_VERBS,
                cls._TEST_OBJECTS)
        if methodology == "technical-writing":
            return not cls._object_of(
                lexical, cls._WRITE_VERBS | {"update", "updates"}, cls._DOC_OBJECTS) \
                and not lexical.contains_any(("mets a jour", "mettre a jour", "met a jour"))
        return False

    @classmethod
    def _specifies_new_parts(cls, request: str) -> bool:
        """Spécification de parties nouvelles indépendantes : plusieurs fichiers
        nommés et des parties déclarées indépendantes, sans réparation demandée."""
        lexical = LexicalRequest.parse(request)
        files = set(re.findall(r"[A-Za-z_][\w/-]*\.[A-Za-z]{1,4}\b", request))
        return cls._declares_independent_parts(request) and len(files) >= 2 and not (
            lexical.token_set.intersection(cls._FIX_VERBS | cls._REPAIR_OBJECTS))

    @staticmethod
    def _resolved(
        methodology: str,
        alternatives: Sequence[str],
        reason: str,
    ) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
        rejected = tuple(
            item for item in dict.fromkeys(alternatives) if item != methodology
        )
        return methodology, rejected, (reason,)

    def _is_readonly(self, methodology: str) -> bool:
        """Le catalogue est seul juge du droit d'écriture d'une méthodologie."""
        try:
            return self.catalog.resolve(methodology).execution_role == "readonly"
        except Exception:
            return False

    # Méthodologies writer que le writer arena existant sait exécuter.
    _ARENA_WRITER_METHODOLOGIES = ("bug-fix", "feature", "refactoring")
    _CLAUSE_STARTS = {"puis", "et", "ensuite", "then", "and", "also", "aussi"}

    @classmethod
    def _imperative_write(cls, lexical: LexicalRequest) -> bool:
        """Un verbe writer ordonné : en tête de demande ou de proposition.

        « explique comment implémenter X » ou « pourquoi le fix échoue »
        restent des questions ; « implémente X puis explique » est un ordre.
        """
        verbs = (
            cls._FIX_VERBS | cls._IMPLEMENT_VERBS | cls._ADD_VERBS
            | cls._REFACTOR_VERBS | cls._CLEAN_VERBS
        )
        lexical = cls._advice_masked(lexical)
        return any(
            token in verbs
            and (index == 0 or lexical.tokens[index - 1] in cls._CLAUSE_STARTS)
            for index, token in enumerate(lexical.tokens)
        )

    def _explicit_arena(
        self, request: str,
    ) -> tuple[str | None, tuple[str, ...], tuple[str, ...]]:
        """Résout `potato arena` : readonly par défaut, writer si la demande l'exige.

        Seuls les verbes d'action comptent : le classement naturel complet
        resterait ambigu sur une demande qui énumère aussi ses étapes
        (« inspecte », « review du diff »). Les tests qui accompagnent une
        implémentation ne la transforment pas en `tdd`, absent du writer arena.
        """
        explicit = ("operator explicitly selected arena",)
        lexical = LexicalRequest.parse(request)
        # Une explication n'est qu'une étape secondaire si la demande ordonne
        # aussi une écriture ; seule, elle borne la permission à readonly.
        if lexical.contains_any(
            self._WHY_INTENTS + self._HOW_INTENTS
        ) and not self._imperative_write(lexical):
            return "arena", (), explicit
        writers = tuple(
            item for item in self._action_candidates(lexical)
            if item in self._ARENA_WRITER_METHODOLOGIES
        )
        if not writers and lexical.token_set.intersection(
            self._IMPLEMENT_VERBS | self._ADD_VERBS
        ):
            writers = ("feature",)
        if len(writers) > 1:
            return None, writers, (
                *explicit, "conflicting write intents under arena require clarification",
            )
        if writers:
            return writers[0], (), (
                *explicit,
                f"request write intent keeps {writers[0]} under arena topology",
            )
        return "arena", (), explicit

    def _classify(self, request: str) -> tuple[str | None, tuple[str, ...], tuple[str, ...]]:
        lexical = LexicalRequest.parse(request)
        context = self._context_candidates(lexical)

        # Une intention explicative impose un contrat readonly, même lorsque le
        # sujet contient des termes tels que bug, feature ou implementation.
        #
        # Elle borne la *permission*, pas la *nature du livrable* : lorsqu'une
        # intention opérationnelle explicite désigne déjà une méthodologie
        # readonly, le contrat readonly est tenu sans elle, et remplacer le
        # livrable demandé (une conception, une revue) par une explication du
        # fonctionnement existant n'est plus une protection mais une perte.
        # Le mot « architecture » seul ne suffit pas : sans phrase
        # opérationnelle explicite, « explique l'architecture existante »
        # reste bien une demande d'explication.
        # « corrige X et explique pourquoi » : l'explication accompagne l'écriture
        # ordonnée, elle ne la remplace pas (le rédacteur l'explique dans son rapport).
        explains = lexical.contains_any(self._WHY_INTENTS + self._HOW_INTENTS) and not (
            self._imperative_write(lexical) and not self._global_readonly(lexical))
        if explains:
            operational = self._operational(lexical)
            if len(operational) == 1 and self._is_readonly(operational[0]):
                return self._resolved(
                    operational[0],
                    context,
                    "explicit readonly operational intent keeps the requested "
                    "deliverable under the same readonly contract",
                )
        if explains and lexical.contains_any(self._WHY_INTENTS):
            return self._resolved("why", context, "explicit readonly why intent")
        if explains and lexical.contains_any(self._HOW_INTENTS):
            return self._resolved("how", context, "explicit readonly how intent")

        # Une phrase de playbook complète (par exemple « analyse cette trace »)
        # est plus spécifique que le verbe opérationnel générique « analyse ».
        specific = self._matching_rules(lexical, self._SPECIFIC_INTENTS)
        if len(specific) > 1:
            return None, specific, ("conflicting specific intents require clarification",)
        if specific:
            return self._resolved(specific[0], context, "specific methodology intent")

        operational = self._operational(lexical)
        if self._assessment_intent(lexical) and all(
                self._is_readonly(item) for item in operational):
            # Plusieurs intentions toutes en lecture seule ne se contredisent pas : le
            # livrable demandé est une évaluation de l'existant (constats). Les noms qui
            # la décrivent (tests, README, performance) sont son sujet, pas une écriture.
            readonly = self._matching_rules(lexical, self._READONLY_CONSTRAINTS_RULE)
            return self._resolved(
                "interrogate", (*operational, *context),
                "readonly assessment intent of existing code"
                + (" under an explicit read-only constraint" if readonly else ""),
            )
        if len(operational) > 1:
            return None, operational, ("conflicting explicit intents require clarification",)
        if operational and self._is_readonly(operational[0]) \
                and self._imperative_write(lexical):
            # « review X puis corrige Y » : un livrable en lecture seule et une écriture
            # ordonnée. Choisir la revue tairait l'écriture demandée : l'humain tranche.
            writes = tuple(item for item in self._action_candidates(lexical)
                           if not self._is_readonly(item))
            return None, (*operational, *writes), (
                "genuine ambiguity: a readonly deliverable and an ordered write; "
                "clarification required",)
        if operational:
            if (
                operational[0] == "figure-it-out"
                and "architect" in context
                and not lexical.contains("figure it out")
            ):
                return self._resolved(
                    "architect",
                    ("figure-it-out", *context),
                    "architecture context specializes generic analysis intent",
                )
            return self._resolved(operational[0], context, "explicit operational intent")

        if lexical.contains_any(self._WEB_RESEARCH_INTENTS):
            return None, (), (self.WEB_RESEARCH_REASON,)
        if lexical.contains_any(self._LONG_PROJECT_INTENTS):
            return self._resolved("multi-phase-plan", context,
                                  "explicit multi-day project: verifiable phases planned first")
        if lexical.contains_any(self._DECISION_INTENTS):
            return self._resolved("architect", context,
                                  "explicit decision between options: alternatives, trade-offs, "
                                  "decision, independent verification")

        actions = self._action_candidates(lexical)
        whole_code_readonly = self._global_readonly(lexical)
        writes = tuple(item for item in actions if not self._is_readonly(item))
        if writes and whole_code_readonly:
            # « corrige X ; ne modifie rien » : l'ordre et l'interdiction se contredisent.
            return None, writes, (
                "genuine conflict: an ordered write and a whole-code read-only "
                "prohibition; clarification required",)
        advised = self._ADVISED in self._advice_masked(lexical).tokens
        asked = "?" in request or lexical.has_any_token(self._DIAGNOSIS_ASKS)
        if not actions and (advised or (whole_code_readonly and asked)):
            # Un conseil sur une modification éventuelle, ou un diagnostic sous
            # interdiction d'écrire : une investigation en lecture seule, jamais un
            # rédacteur choisi sur un nom du sujet (« le bug », « le correctif »).
            readonly_context = tuple(item for item in context if self._is_readonly(item)
                                     and item not in {"tdd", "technical-writing"})
            if lexical.has_any_token(self._OPTIMIZE_VERBS | self._SPEEDUP_VERBS):
                # « comment optimiser le cache » : un diagnostic de performance.
                readonly_context = ("perf-issue",)
            if len(readonly_context) == 1:
                return self._resolved(readonly_context[0], context,
                                      "readonly diagnosis: advice or whole-code prohibition, "
                                      "no write ordered")
            causal = lexical.has_any_token(self._CAUSE_TOKENS)
            return self._resolved(
                "why" if causal else "interrogate", context,
                "readonly diagnosis: " + ("cause requested" if causal else "findings requested")
                + (" under a whole-code prohibition" if whole_code_readonly
                   else " as advice, no write ordered"))
        primary = tuple(item for item in actions if item != "tdd")
        if len(actions) > 1 and "tdd" in actions and len(primary) == 1 \
                and not self._is_readonly(primary[0]):
            # « corrige X et ajoute les tests utiles » : les tests accompagnent l'écriture
            # ordonnée, c'est un seul objectif (le rédacteur ajoute ses tests).
            return self._resolved(primary[0], (*actions, *context),
                                  "tests accompany the ordered change: one writer objective")
        if len(actions) > 1:
            return None, actions, (
                "genuine ambiguity: conflicting action intents require clarification",)
        if actions:
            return self._resolved(actions[0], context, "dominant action intent")
        if self._specifies_new_parts(request):
            return self._resolved(
                "feature", context,
                "specified independent new parts (several named files, no repair)",
            )

        # Des tests ou un README cités comme sujet ne concurrencent pas le domaine de la
        # demande ; s'il ne reste qu'eux, l'ambiguïté demeure (l'humain tranche).
        substantive = tuple(item for item in context if not self._incidental(lexical, item))
        if len(substantive) == 1 and len(context) > 1:
            return self._resolved(
                substantive[0], context,
                "single domain context signal; tests or documentation only mentioned",
            )
        if context and not substantive:
            # « vérifie avec les tests » seul ne commande pas d'écrire des tests.
            return None, context, (
                "insufficient classification: tests or documentation only mentioned, "
                "no action or assessment intent; clarification required",)
        if len(context) > 1:
            return None, context, (
                "insufficient classification: only conflicting context nouns, "
                "no action or assessment intent; clarification required",)
        if context:
            return self._resolved(context[0], (), "single domain context signal")
        return None, ("investigation", "how"), ("no deterministic methodology signal",)

    _ARENA_READONLY_TASK_TYPES = frozenset({"investigation", "architecture", "review",
                                            "judgment"})

    def _task_type(self, selected: str, objective: str) -> str:
        """Nature de la tâche, indépendante de la topologie de travail.

        L'Arena en lecture seule n'est qu'une topologie : elle garde le type de la
        demande (une investigation reste une investigation), sinon les mesures d'une
        même tâche se rangeaient sous deux types selon la topologie (H2, campagne 2 :
        Solo `investigation`, Arena `architecture`) et ne se comparaient jamais.
        """
        default = self._TASK_TYPES.get(selected, "investigation")
        if selected != "arena":
            return default
        natural, _, _ = self._classify(objective)
        task_type = self._TASK_TYPES.get(natural) if natural else None
        # Le catalogue reste l'autorité d'exécution : un type que l'Arena n'accepte pas
        # (« review » d'un audit depuis l'intention d'évaluation) ferait refuser le
        # programme au démarrage, après les contrôles de connexion. Le type par défaut
        # de l'Arena est alors gardé, comme avant cette intention.
        if task_type in self._ARENA_READONLY_TASK_TYPES \
                and methodology_accepts(self.catalog, "arena", task_type):
            return task_type
        return default

    @staticmethod
    def _topology(request: str) -> tuple[str | None, str]:
        lexical = LexicalRequest.parse(request)
        # Comparer des *approches* ou des *alternatives* met des propositions
        # en concurrence : l'Arena garde son sens. Énumérer des *options* dans
        # un livrable n'est pas une mise en concurrence — un seul agent les
        # compare et conclut — donc « option » ne déclenche plus l'Arena.
        if lexical.contains_any((
            "arena", "compare deux approches", "competing approaches",
            "approches concurrentes", "mise en concurrence", "implementations concurrentes",
            "competing implementations", "solutions concurrentes",
        )) or (
            lexical.has_any_token({"compare", "comparer", "evaluate", "evalue"})
            and lexical.has_any_token({
                "alternative", "alternatives", "approach", "approaches",
                "approche", "approches",
            })
        ):
            return "arena", "arena"
        dimensions = sum(
            lexical.contains(signal)
            for signal in ("securite", "security", "tests", "performance")
        )
        if lexical.contains("swarm") or dimensions >= 3:
            return "swarm" if lexical.contains("swarm") else None, "swarm"
        return None, "solo"

    @staticmethod
    def _risk(methodology: str | None, request: str) -> str:
        lexical = LexicalRequest.parse(request)
        if methodology in {"shipping", "autonomous-run", "autopilot-full", "autopilot-stack"}:
            return "high"
        if lexical.contains_any(("production", "incident", "security", "securite")):
            return "high"
        return "medium"

    def plan(
        self,
        request: str,
        *,
        explicit_methodology: str | None = None,
        selection_source: str = "natural",
        topology_hint: str | None = None,
        choice_reason: str | None = None,
    ) -> DecisionPlan:
        """``selection_source="measured"`` : méthode retenue sur des mesures promues
        (`method_learning`), jamais présentée comme un choix de l'opérateur ;
        ``choice_reason`` en porte le motif."""
        objective = " ".join(request.split())
        if not objective:
            raise DecisionPlanError("request must not be empty")
        if explicit_methodology == "arena":
            # `arena` choisit la topologie de travail, pas la nature de la
            # tâche : une demande d'écriture garde sa méthodologie writer
            # (donc son task_type et son write_intent) sous topologie arena.
            selected, alternatives, reasons = self._explicit_arena(objective)
            confidence = 1.0 if selected else 0.0
            ambiguity = "resolved" if selected else "ambiguous"
        elif explicit_methodology is not None:
            self.catalog.resolve(explicit_methodology)
            selected = explicit_methodology
            alternatives: tuple[str, ...] = ()
            reasons = (f"operator explicitly selected {explicit_methodology}",)
            confidence = 1.0
            ambiguity = "resolved"
        else:
            selected, alternatives, reasons = self._classify(objective)
            confidence = 0.98 if selected else 0.0
            ambiguity = "resolved" if selected else "ambiguous"

        if selection_source == "measured" and explicit_methodology is None and choice_reason:
            reasons = (f"measured method choice: {choice_reason}", *reasons)
        if selection_source == "measured" and explicit_methodology is not None:
            reasons = (f"measured method choice: {choice_reason or explicit_methodology}",
                       *(item for item in reasons
                         if not item.startswith("operator explicitly selected")))
        requested_topology, proposed_topology = self._topology(objective)
        if selected is None and requested_topology == "arena" and explicit_methodology is None \
                and not any(item == self.WEB_RESEARCH_REASON for item in reasons):
            # Des approches explicitement mises en concurrence, sans autre méthode : l'Arena
            # (propositions jugées) est la stratégie demandée, pas une ambiguïté.
            selected, alternatives, confidence, ambiguity = "arena", (), 0.98, "resolved"
            reasons = ("explicit competing approaches requested", *reasons[:1])
        if selected == "arena" or explicit_methodology == "arena":
            requested_topology = "arena"
            proposed_topology = "arena"
        elif selected in {"how", "why", "interrogate"}:
            # ``swarm`` décrit ici un fan-out borné compilé en tâches du
            # ProgramCoordinator, jamais le runtime Swarm parallèle historique.
            proposed_topology = "swarm"
        elif selected == "feature" and self._declares_independent_parts(objective):
            # Écriture parallèle proposée seulement quand la demande déclare elle-même
            # plusieurs parties indépendantes ; le découpage reste validé par le core.
            proposed_topology = "swarm"
        if topology_hint in {"solo", "arena", "swarm"}:
            requested_topology = topology_hint if topology_hint != "solo" else requested_topology
            if selected not in {"how", "why", "interrogate"} or topology_hint != "solo":
                proposed_topology = topology_hint
        constraints = (
            "runtime_invariants_are_mechanized",
            "principles_cannot_increase_permissions",
            "principles_cannot_change_budget",
            "principles_cannot_disable_evidence_or_verification",
            "policy_approval_overrides_never_block",
        )
        if selected is None:
            payload = {
                "plan_version": PLAN_VERSION,
                "rules_version": self.principles.version,
                "original_request": request,
                "normalized_objective": objective,
                "task_type": "ambiguous",
                "selected_methodology": None,
                "selection_source": selection_source,
                "state": "ambiguous",
                "confidence": confidence,
                "ambiguity_state": ambiguity,
                "topology_requested": requested_topology,
                "topology_proposed": proposed_topology,
                "write_intent": False,
                "applicable_principles": [],
                "applicable_skills": [],
                "evidence_requirements": [],
                "verification_requirements": [],
                "risk": self._risk(None, objective),
                "constraints": list(constraints),
                "decision_reasons": list(reasons),
                "rejected_alternatives": [
                    {"methodology": item, "reason": "plausible alternative"}
                    for item in alternatives
                ],
                "runtime_status": "not_selected",
                "authority_precedence": list(AUTHORITY_PRECEDENCE),
                "decision_digest": "",
            }
            payload["decision_digest"] = _digest(payload)
            return self._from_validated(validate_decision_plan(payload))

        entry = self.catalog.resolve(selected)
        principles, skills, composition_reasons = self.principles.compose(
            selected, objective, topology=proposed_topology
        )
        identifiers = (
            *(f"skill.{item}" for item in skills),
            *(f"principle.{item}" for item in principles),
        )
        binding = self.catalog.bind(
            selected,
            methodology_ids=identifiers,
            require_executable=False,
        )
        # La fermeture du catalogue fait apparaître les dépendances implicites.
        composed_principles = tuple(
            item.removeprefix("principle-") for item in binding.principle_ids
        )
        composed_skills = tuple(binding.skill_ids)
        if entry.execution_mode == "catalogued/not_implemented_runtime":
            state = "methodology_not_runtime_implemented"
            runtime_status = "runtime_not_implemented"
        elif entry.execution_mode == "native_superseded":
            state = "native_superseded"
            runtime_status = "native_superseded"
        else:
            state = "ready"
            runtime_status = (
                "executable_but_blocked_without_capability"
                if entry.execution_mode == "program_workflow_external_capability"
                else "executable"
            )
        rejected = tuple(
            {"methodology": item, "reason": "lower-priority deterministic signal"}
            for item in alternatives
        )
        payload = {
            "plan_version": PLAN_VERSION,
            "rules_version": self.principles.version,
            "original_request": request,
            "normalized_objective": objective,
            "task_type": self._task_type(selected, objective),
            "selected_methodology": selected,
            "selection_source": selection_source,
            "state": state,
            "confidence": confidence,
            "ambiguity_state": ambiguity,
            "topology_requested": requested_topology,
            "topology_proposed": proposed_topology,
            "write_intent": entry.execution_role == "writer",
            "applicable_principles": list(composed_principles),
            "applicable_skills": list(composed_skills),
            "evidence_requirements": list(binding.evidence_requirements),
            "verification_requirements": list(binding.verification_requirements),
            "risk": self._risk(selected, objective),
            "constraints": list(constraints),
            "decision_reasons": [*reasons, *composition_reasons],
            "rejected_alternatives": list(rejected),
            "runtime_status": runtime_status,
            "authority_precedence": list(AUTHORITY_PRECEDENCE),
            "decision_digest": "",
        }
        payload["decision_digest"] = _digest(payload)
        return self._from_validated(validate_decision_plan(payload))

    @staticmethod
    def _from_validated(raw: Mapping[str, Any]) -> DecisionPlan:
        return DecisionPlan(
            **{
                **raw,
                "applicable_principles": tuple(raw["applicable_principles"]),
                "applicable_skills": tuple(raw["applicable_skills"]),
                "evidence_requirements": tuple(raw["evidence_requirements"]),
                "verification_requirements": tuple(raw["verification_requirements"]),
                "constraints": tuple(raw["constraints"]),
                "decision_reasons": tuple(raw["decision_reasons"]),
                "rejected_alternatives": tuple(raw["rejected_alternatives"]),
                "authority_precedence": tuple(raw["authority_precedence"]),
            }
        )


def load_decision_plan(raw: Mapping[str, Any]) -> DecisionPlan:
    return SuperMode._from_validated(validate_decision_plan(raw))
