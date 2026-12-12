"""Mode autonome borné (`autonomous-run`) : contrat figé avant le « oui ».

Le contrat nomme l'objectif, des critères de réussite vérifiables (chacun une
commande exécutée par la vérification officielle), le périmètre d'écriture, les
profils et des plafonds séparés : invocations de modèles (contrôles de
connexion, préparation, rédacteurs, reprises compris), commandes locales,
cycles et durée.

L'exécution n'est pas un second moteur : c'est le programme `autonomous-run`
compilé par phase4 et ordonnancé par le ProgramCoordinator. Chaque cycle k :
`write-k` (rédacteur isolé, parti du dernier état accepté) puis `cycle-k`
(recettes officielles + critères sur le candidat, acceptation ou refus, décision
d'arrêt). Ensuite `stop` (assemble l'état accepté si l'objectif est atteint,
sinon échoue avec la vraie raison) et `verify` (vérification officielle finale,
seule base d'une livraison). Le plan vit dans `<runtime>/autonomous/<id>.json`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, Sequence

PLAN_VERSION = 1
MAX_CRITERIA = 6
DEFAULT_CYCLES = 3
MAX_CYCLES = 9  # 2 tâches par cycle + stop + verify : sous la limite de 20 tâches
DEFAULT_MINUTES = 20
MAX_MINUTES = 240
CRITERION_PREFIX = "criterion-"
WRITE_PREFIX, CYCLE_PREFIX = "write-", "cycle-"
STOP_TASK, VERIFY_TASK = "stop", "verify"

PREPARED, NOT_EVALUABLE, REFUSED, INVALID, LAUNCHED = (
    "prepared", "not_evaluable", "refused", "invalid", "launched")

# Programmes qu'un critère ne peut jamais lancer, même s'ils servent une recette.
FORBIDDEN_PROGRAMS = frozenset({
    "sh", "bash", "zsh", "dash", "fish", "ksh", "csh", "env", "sudo", "su", "git",
    "curl", "wget", "ssh", "scp", "rsync", "rm", "nc", "open", "osascript",
})
SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")

STOP_LABELS = {
    "finished": "objectif atteint : tous les critères passent sur l'état accepté",
    "budget_exhausted": "plafond d'invocations atteint (modèles ou commandes)",
    "max_cycles": "plafond de cycles atteint",
    "duration_exhausted": "durée maximale atteinte",
    "no_progress": "aucun progrès pendant deux cycles consécutifs",
    "repeated_failure": "le même échec s'est répété",
    "human_decision_required": "décision humaine indispensable",
}
REFUSAL_LABELS = {
    "writer_failed": "le rédacteur n'a pas produit de candidat",
    "budget_refused": "rédacteur non financé par le plafond",
    "duration": "plus assez de temps pour écrire",
    "writer_not_eligible": "rédacteur épinglé non qualifié pour écrire",
    "out_of_scope": "écriture hors du périmètre autorisé",
    "official_failed": "vérification officielle en échec",
    "regression": "un critère déjà atteint ne passe plus",
    "no_new_criterion": "aucun critère supplémentaire atteint",
    # hillclimb (performance_protocol) : une variante n'est gardée que sur un gain mesuré.
    "no_gain": "aucun gain mesuré au protocole",
    "inconclusive": "mesures non concluantes (recouvrement ou bruit au-delà du seuil)",
    "measurement_impossible": "mesure impossible (échec, délai ou sortie illisible)",
    "protocol_tampered": "fichiers du protocole modifiés : variante rejetée sans mesure",
}


class AutonomousRefused(Exception):
    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code, self.detail = code, detail


@dataclass
class Plan:
    plan_id: str
    objective: str
    workspace: str
    base_commit: str
    pool: list[str]
    writer: dict[str, Any]
    preparer: dict[str, Any]
    model_cap: int
    cycles: int
    minutes: int
    state: str = INVALID
    reasons: list[str] = field(default_factory=list)
    criteria: list[dict[str, Any]] = field(default_factory=list)
    recipes: list[dict[str, Any]] = field(default_factory=list)
    change_scope: list[str] = field(default_factory=list)
    protected_paths: list[str] = field(default_factory=list)
    command_cap: int = 0
    probes: list[dict[str, Any]] = field(default_factory=list)
    contracts_digest: str = ""
    created_at: str = ""
    launched_at: str = ""
    deadline: str = ""
    version: int = PLAN_VERSION
    # Préférences du projet utilisateur figées à la préparation (voir preferences.py) :
    # le rédacteur de chaque cycle les reçoit ; la préparation des critères, jamais.
    preferences: dict[str, Any] | None = None
    # hillclimb : protocole de mesure figé (performance_protocol) — alors pas de critères,
    # la variante gagne par la mesure ; None pour le mode autonome ordinaire.
    performance: dict[str, Any] | None = None
    # /arena --implementations : N rédacteurs indépendants, un juge, critères figés
    # (implementations.py) ; None sinon.
    implementations: dict[str, Any] | None = None
    # Rédacteur de relève : un autre modèle du pool, qualifié pour écrire, qui prend le
    # cycle suivant un refus (changement de stratégie) ; None si le pool n'en a pas.
    relief_writer: dict[str, Any] | None = None

    def selection(self) -> list[str]:
        used = {self.writer.get("profile"), self.preparer.get("profile"),
                (self.relief_writer or {}).get("profile"),
                *((self.implementations or {}).get("writers") or []),
                ((self.implementations or {}).get("judge") or {}).get("profile")}
        return [item for item in self.pool if item in used]


# --- critères ----------------------------------------------------------------------

def _program(command: Sequence[str]) -> str:
    return PurePosixPath(str(command[0])).name


def allowed_programs(recipes: Sequence[Mapping[str, Any]]) -> set[str]:
    """Un critère utilise l'outillage déjà déclaré par le projet, jamais un autre."""

    return {str(recipe["command"][0]) for recipe in recipes
            if recipe.get("command") and _program(recipe["command"]) not in FORBIDDEN_PROGRAMS}


def validate_criteria(proposal: Any, recipes: Sequence[Mapping[str, Any]]
                      ) -> tuple[str, list[dict[str, Any]], list[str]]:
    """(état, critères, raisons). Un critère invérifiable rend le contrat inévaluable."""

    from session_store import contains_secret

    if not isinstance(proposal, Mapping):
        return INVALID, [], ["réponse de préparation illisible (objet JSON attendu)"]
    if proposal.get("evaluable") is False:
        reason = str(proposal.get("reason") or "aucune raison donnée")[:300]
        return NOT_EVALUABLE, [], [f"objectif non évaluable tel quel : {reason}"]
    raw = proposal.get("criteria")
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_CRITERIA:
        return NOT_EVALUABLE, [], [f"il faut de 1 à {MAX_CRITERIA} critères vérifiables"]
    programs = allowed_programs(recipes)
    official = {tuple(recipe["command"]) for recipe in recipes}
    criteria, reasons, seen = [], [], set()
    for index, item in enumerate(raw, 1):
        label = f"critère {index}"
        if not isinstance(item, Mapping):
            reasons.append(f"{label} : objet attendu")
            continue
        identifier, description, command = item.get("id"), item.get("description"), \
            item.get("command")
        if not isinstance(identifier, str) or not SLUG.fullmatch(identifier) \
                or identifier in seen:
            reasons.append(f"{label} : identifiant invalide ou répété")
            continue
        seen.add(identifier)
        if not isinstance(description, str) or not 1 <= len(description.strip()) <= 300:
            reasons.append(f"{identifier} : description absente ou trop longue")
            continue
        if (not isinstance(command, list) or not 1 <= len(command) <= 32
                or not all(isinstance(part, str) and 0 < len(part) <= 1000 for part in command)
                or sum(len(part) for part in command) > 4000):
            reasons.append(f"{identifier} : commande absente ou invalide (liste d'arguments)")
            continue
        if command[0] not in programs or _program(command) in FORBIDDEN_PROGRAMS:
            reasons.append(f"{identifier} : programme « {command[0]} » hors de l'outillage "
                           f"déclaré ({', '.join(sorted(programs)) or 'aucun'})")
            continue
        if any(tuple(command[:len(recipe)]) == recipe for recipe in official):
            reasons.append(f"{identifier} : reprend une recette officielle — des tests "
                           "verts ne prouvent pas l'objectif")
            continue
        if contains_secret(description) or contains_secret(" ".join(command)):
            reasons.append(f"{identifier} : contient une valeur sensible")
            continue
        criteria.append({"id": identifier, "description": " ".join(description.split()),
                         "command": list(command)})
    if reasons:
        return NOT_EVALUABLE, [], reasons
    return PREPARED, criteria, []


def criteria_recipes(criteria: Sequence[Mapping[str, Any]], *, required: bool
                     ) -> list[dict[str, Any]]:
    return [{"id": CRITERION_PREFIX + item["id"], "command": list(item["command"]),
             "expect": "success", "required": required} for item in criteria]


def criterion_id(recipe_id: str) -> str | None:
    return recipe_id[len(CRITERION_PREFIX):] if recipe_id.startswith(CRITERION_PREFIX) else None


CYCLE_RECIPE_PREFIX = "cycle:"


def cycle_recipes(final_recipes: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Recettes d'un cycle : officielles décisives, critères mesurés un à un.

    Identifiants préfixés `cycle:` et sans requirement_id : ces mesures
    intermédiaires ne consomment pas les réserves de la vérification finale et
    ne valent jamais preuve de livraison (seule la tâche `verify` en est une).
    Un critère non atteint n'est pas un échec officiel.
    """

    recipes = []
    for recipe in final_recipes:
        item = {key: value for key, value in recipe.items() if key != "requirement_id"}
        if criterion_id(str(item.get("id", ""))) is not None:
            item["required"] = False
        item["id"] = CYCLE_RECIPE_PREFIX + str(item["id"])
        recipes.append(item)
    return recipes


def recipe_origin(recipe_id: str) -> str:
    return recipe_id.removeprefix(CYCLE_RECIPE_PREFIX)


# --- budgets -----------------------------------------------------------------------

def needs(*, cycles: int, recipes: int, criteria: int, probes: int) -> dict[str, int]:
    """Enveloppe par nature. Modèles : contrôles + préparation + 1 rédacteur par cycle.
    Commandes : recettes + critères à chaque cycle, puis une vérification finale."""

    per_cycle_commands = recipes + criteria
    return {
        "minimum_models": probes + 1 + 1,
        "models_all_cycles": probes + 1 + cycles,
        "per_cycle_commands": per_cycle_commands,
        "final_commands": per_cycle_commands,
        # + chaque critère exécuté une fois sur la base pendant la préparation
        "command_cap": (cycles + 1) * per_cycle_commands + criteria,
    }


def contracts_digest(spec: Mapping[str, Any]) -> str:
    """Empreinte de ce qui décide : vérification officielle, périmètre, chemins protégés."""

    verify = next((task for task in spec.get("tasks", []) if task.get("id") == VERIFY_TASK), {})
    material = {"recipes": verify.get("recipes", []),
                "change_scope": spec.get("change_scope", []),
                "protected_paths": spec.get("protected_paths", [])}
    return hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()


def program_spec(compiled: Mapping[str, Any], plan: Plan) -> dict[str, Any]:
    """Programme compilé + contrat figé : rédacteur épinglé, plafonds, échéance."""

    spec = json.loads(json.dumps(compiled))
    writers = (plan.implementations or {}).get("writers") or []
    for task in spec["tasks"]:
        if task.get("kind") == "writer":
            cycle = int(task.get("autonomous_cycle") or 1)
            # Implémentations concurrentes : le rédacteur annoncé de chaque variante.
            task["profile"] = (writers[cycle - 1] if cycle <= len(writers)
                               else plan.writer["profile"])
            if plan.relief_writer and not writers and cycle > 1:
                task["relief_profile"] = plan.relief_writer["profile"]
    from preferences import freeze

    spec = freeze(spec, plan.preferences)
    spec["model_selection"] = plan.selection()
    spec["invocation_budget"] = int(plan.model_cap + plan.command_cap)
    if plan.performance:
        from performance_driver import needs as performance_needs

        envelope = performance_needs(plan.performance["protocol"], official=len(plan.recipes),
                                     cycles=plan.cycles, probes=0)
        measured = {"performance": dict(plan.performance),
                    "per_cycle_commands": envelope["per_cycle_commands"],
                    "final_commands": envelope["final_commands"]}
    else:
        measured = {}
    if plan.implementations:
        measured = {"implementations": dict(plan.implementations)}
    spec["autonomous"] = {
        **measured,
        "plan_id": plan.plan_id,
        "objective": plan.objective,
        "criteria": [dict(item) for item in plan.criteria],
        "model_cap": int(plan.model_cap),
        "command_cap": int(plan.command_cap),
        "cycles": int(plan.cycles),
        "minutes": int(plan.minutes),
        "deadline": plan.deadline,
        "writer": dict(plan.writer),
        "preparer": dict(plan.preparer),
        **({"relief_writer": dict(plan.relief_writer)} if plan.relief_writer else {}),
    }
    return spec


# --- plan --------------------------------------------------------------------------

def plan_path(runtime_root: Path, plan_id: str) -> Path:
    if not re.fullmatch(r"[0-9a-f-]{36}", plan_id):
        raise AutonomousRefused("invalid_plan_id", f"identifiant de plan invalide : {plan_id}")
    return Path(runtime_root) / "autonomous" / f"{plan_id}.json"


def save_plan(runtime_root: Path, plan: Plan) -> Path:
    path = plan_path(runtime_root, plan.plan_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=".plan-")
    with os.fdopen(handle, "w", encoding="utf-8") as stream:
        json.dump(asdict(plan), stream, ensure_ascii=False, sort_keys=True, indent=1)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    return path


def resolve_plan_id(runtime_root: Path, text: str) -> str:
    """Identifiant complet, ou le préfixe affiché par le contrat (8 caractères au moins)
    s'il ne désigne qu'un plan ; sinon refus, jamais un plan deviné."""
    if re.fullmatch(r"[0-9a-f-]{36}", text) or not re.fullmatch(r"[0-9a-f-]{8,35}", text):
        return text
    folder = plan_path(runtime_root, "0" * 36).parent
    found = sorted(path.stem for path in folder.glob(f"{text}*.json")
                   if re.fullmatch(r"[0-9a-f-]{36}", path.stem)) if folder.is_dir() else []
    if len(found) != 1:
        raise AutonomousRefused("invalid_plan_id", f"identifiant de plan {text} : "
                                + ("ambigu" if found else "introuvable"))
    return found[0]


def load_plan(runtime_root: Path, plan_id: str) -> Plan:
    path = plan_path(runtime_root, plan_id)
    if not path.is_file():
        raise AutonomousRefused("plan_missing", f"plan {plan_id[:8]} introuvable")
    raw = json.loads(path.read_text(encoding="utf-8"))
    if raw.get("version") != PLAN_VERSION:
        raise AutonomousRefused("plan_version", "format de plan inconnu")
    return Plan(**raw)


# --- dépense réelle (ledger du governor) -------------------------------------------

PREPARATION_SUFFIX = ":preparation"


def consumption(runtime_root: Path, root_run_id: str) -> dict[str, int]:
    """Invocations facturées au mode, par nature : jamais déduites d'un message.

    Le mode a deux budgets au governor — préparation (`<id>:preparation`) puis
    run (`<id>`) — et un seul plafond de modèles : les deux sont additionnés.
    """

    import sqlite3

    counts = {"probes": 0, "preparation": 0, "writers": 0, "judges": 0, "models": 0,
              "commands": 0,
              "unknown_outcome": 0, "limit": 0}
    path = Path(runtime_root) / "governor.db"
    if not path.is_file():
        return counts
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    try:
        rows = connection.execute(
            "SELECT class, role, profile_id, state FROM reservations WHERE root_run_id IN "
            "(?, ?) AND state IN ('proposed','committed','settled_unknown')",
            (root_run_id, root_run_id + PREPARATION_SUFFIX)).fetchall()
        limit = connection.execute("SELECT SUM(invocations_limit) FROM budgets WHERE "
                                   "root_run_id IN (?, ?)",
                                   (root_run_id, root_run_id + PREPARATION_SUFFIX)).fetchone()
    except sqlite3.Error:
        return counts
    finally:
        connection.close()
    for execution_class, role, profile_id, state in rows:
        if profile_id == "local-command":
            counts["commands"] += 1
        else:
            counts["models"] += 1
            key = ("probes" if role == "probe" else "judges" if role == "judge" else
                   "preparation" if execution_class == "planning" else "writers")
            counts[key] += 1
        if state == "settled_unknown":
            counts["unknown_outcome"] += 1
    counts["limit"] = int(limit[0]) if limit and limit[0] is not None else 0
    return counts
