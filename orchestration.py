"""Orchestration durable de plusieurs objectifs (`orchestrate`) : contrat et état.

Préparation sans aucun appel de modèle : chaque objectif est résolu par la décision
de méthode existante (aperçu SuperMode), son projet et sa base sont lus dans Git,
ses profils sont ceux de la session, son budget est une part du plafond global.

Exécution : le programme `orchestrate` de phase4, ordonnancé par le
ProgramCoordinator (une tâche par objectif, dépendances, parallélisme borné). Chaque
tâche lance la commande de méthode existante comme run enfant, sous un identifiant
connu d'avance et une part de budget prélevée sur le plafond (orchestration_driver).
Une question humaine ne bloque que son objectif (program.awaiting_decision).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

PLAN_VERSION = 1
MAX_OBJECTIVES = 8
MAX_PARALLEL = 4
DEFAULT_BUDGET = {"readonly": 6, "writer": 8}
METHODS = ("how", "why", "architecture", "review", "feature", "bug-fix", "refactoring")
TASK_PREFIX = "objective-"
MAX_DURATION_SECONDS = 7 * 24 * 3600
EXPIRED = "expired"
PREPARED, REFUSED, LAUNCHED = "prepared", "refused", "launched"

LAUNCHED_EVENT = "orchestration.child_launched"
ALLOCATED_EVENT = "orchestration.allocated"
OUTCOME_EVENT = "orchestration.objective_outcome"
GUIDANCE_EVENT = "orchestration.guidance"
SKIPPED_EVENT = "orchestration.objective_skipped"
YES, NO = "oui", "non"

STATE_LABELS = {
    "pending": "en attente", "ready": "prêt", "running": "en cours", "paused": "en pause",
    "awaiting_decision": "en attente d'une décision", "done": "terminé",
    "failed": "échoué", "cancelled": "annulé", "stale": "périmé (PR changée)",
    "expired": "non terminé (échéance atteinte)",
}


class OrchestrationRefused(Exception):
    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code, self.detail = code, detail


@dataclass
class Plan:
    plan_id: str
    title: str
    workspace: str
    base_commit: str
    pool: list[str]
    cap: int
    parallel: int
    guidance: str = ""
    objectives: list[dict[str, Any]] = field(default_factory=list)
    state: str = REFUSED
    reasons: list[str] = field(default_factory=list)
    decisions_needed: list[str] = field(default_factory=list)
    created_at: str = ""
    version: int = PLAN_VERSION
    # Durée maximale de la campagne ; l'échéance absolue est fixée au lancement.
    max_duration_seconds: int | None = None


# --- objectifs ---------------------------------------------------------------------

OPTION = re.compile(r"--(after|project|budget|decision|pr)\s+(\"[^\"]*\"|'[^']*'|\S+)\s*")


def parse_objective(text: str) -> dict[str, Any]:
    """`[--after 1,2] [--project P] [--budget N] [--decision "question ?"] [--pr owner/repo#N]
    /méthode demande`."""

    values: dict[str, str] = {}
    rest = text.strip()
    while True:
        match = OPTION.match(rest)
        if not match:
            break
        values[match.group(1)] = match.group(2).strip("\"'")
        rest = rest[match.end():]
    if not rest.startswith("/"):
        raise OrchestrationRefused("method_missing", "chaque objectif commence par sa méthode "
                                   "(/feature, /bug-fix, /refactoring, /how, /why, …)")
    method, _, request = rest[1:].partition(" ")
    if method not in METHODS:
        raise OrchestrationRefused("method_unknown", f"méthode « /{method} » non orchestrable "
                                   f"(possibles : {', '.join('/' + item for item in METHODS)})")
    if not request.strip():
        raise OrchestrationRefused("request_missing", "objectif sans demande")
    item: dict[str, Any] = {"method": method, "request": " ".join(request.split())}
    if values.get("after"):
        item["after"] = [part for part in values["after"].split(",") if part]
    if values.get("project"):
        item["project"] = values["project"]
    if values.get("budget"):
        if not values["budget"].isdigit() or int(values["budget"]) < 1:
            raise OrchestrationRefused("budget_invalid", "--budget attend un entier ≥ 1")
        item["budget"] = int(values["budget"])
    if values.get("decision"):
        item["decision"] = values["decision"]
    if values.get("pr"):
        import orchestration_pr

        reference = orchestration_pr.parse_reference(values["pr"])
        if reference is None:
            raise OrchestrationRefused("pr_invalid", "--pr attend owner/repo#N ou un numéro")
        item["pr"] = reference
    return item


def _git(repo: Path, *arguments: str) -> tuple[int, str]:
    result = subprocess.run(["git", "-C", str(repo), *arguments], capture_output=True,
                            text=True, check=False)
    return result.returncode, result.stdout.strip()


def _cycle(edges: Mapping[str, Sequence[str]]) -> bool:
    state: dict[str, int] = {}

    def visit(node: str) -> bool:
        if state.get(node) == 1:
            return True
        if state.get(node) == 2:
            return False
        state[node] = 1
        if any(visit(parent) for parent in edges.get(node, ())):
            return True
        state[node] = 2
        return False

    return any(visit(node) for node in edges)


def prepare(drafts: Sequence[Mapping[str, Any]], *, plan_id: str, workspace: str | Path,
            pool: Sequence[str], cap: int, parallel: int, guidance: str = "",
            probes_per_launch: int | None = None, run_limit: int | None = None,
            preflight: Any = None, preferences_of: Any = None,
            max_duration_seconds: int | None = None) -> Plan:
    """Contrat montré avant le « oui ». Aucun appel de modèle, aucune écriture.

    ``preflight(objectif)`` : enveloppe du programme que la commande de méthode
    compilera (potato.preflight_method), sans contrôle de connexion ni appel.
    ``preferences_of(projet)`` : préférences de CE projet, figées maintenant dans le
    contrat de l'objectif (chaque projet garde les siennes)."""

    import potato
    import session_methods as methods

    workspace = Path(workspace).resolve()
    code, base = _git(workspace, "rev-parse", "HEAD")
    plan = Plan(plan_id=plan_id, title=f"Orchestration de {len(drafts)} objectif(s)",
                workspace=str(workspace), base_commit=base if code == 0 else "",
                pool=list(pool), cap=int(cap), parallel=int(parallel),
                guidance=" ".join(str(guidance).split()),
                max_duration_seconds=max_duration_seconds)
    reasons = plan.reasons
    if max_duration_seconds is not None and not 60 <= max_duration_seconds <= MAX_DURATION_SECONDS:
        reasons.append("durée maximale de 1 min à 7 jours")
    if not 1 <= len(drafts) <= MAX_OBJECTIVES:
        reasons.append(f"il faut de 1 à {MAX_OBJECTIVES} objectifs")
    if not 1 <= parallel <= MAX_PARALLEL:
        reasons.append(f"parallélisme de 1 à {MAX_PARALLEL}")
    if cap < 1:
        reasons.append("plafond global ≥ 1")
    if len(pool) < 1:
        reasons.append("aucun profil autorisé (choisis-les avec /pool)")
    probes = probes_per_launch if probes_per_launch is not None else len(pool)
    ids = [str(index) for index in range(1, len(drafts) + 1)]
    objectives: list[dict[str, Any]] = []
    for identifier, draft in zip(ids, drafts):
        known = len(reasons)
        after = [str(item) for item in draft.get("after", [])]
        unknown = [item for item in after if item not in ids or item == identifier]
        if unknown:
            reasons.append(f"objectif {identifier} : dépendance inconnue {', '.join(unknown)}")
        project = Path(str(draft.get("project") or workspace)).expanduser().resolve()
        status, head = _git(project, "rev-parse", "HEAD")
        objective = {
            "id": identifier, "task": TASK_PREFIX + identifier,
            "method": draft["method"], "request": draft["request"],
            "project": str(project), "base_commit": head if status == 0 else "",
            "depends_on": after, "serialized_after": [], "writer": False,
            "methodology": None, "budget": None, "probes": probes, "gate": None,
            "pr": None,
            "preferences": preferences_of(str(project)) if preferences_of else None,
        }
        if status != 0:
            reasons.append(f"objectif {identifier} : {project} n'est pas un dépôt Git")
        elif draft.get("pr"):
            # Révision exacte de la PR, lue maintenant : elle entre dans le contrat confirmé.
            import orchestration_pr

            objective["pr"], refused = orchestration_pr.resolve(project, draft["pr"], head)
            reasons.extend(f"objectif {identifier} : {why}" for why in refused)
        if status == 0:
            seen = methods.preview(methods.resolve(draft["method"]), draft["request"])
            objective.update(writer=seen.writer, methodology=seen.methodology)
            if not seen.ready:
                reasons.append(f"objectif {identifier} : " + " ".join(seen.lines))
            if seen.writer:
                _, dirty = _git(project, "status", "--porcelain", "--untracked-files=no")
                if dirty:
                    reasons.append(f"objectif {identifier} : {project} a des modifications "
                                   "non commitées ; une écriture part d'un commit propre")
                verification = potato._writer_verification(
                    project, head, None, "feature", objective=draft["request"])
                if verification.get("code") not in (None, "official_verification_absent"):
                    reasons.append(f"objectif {identifier} : {verification['detail']}")
                elif verification.get("status") == "refused":
                    reasons.append(f"objectif {identifier} : aucune vérification officielle "
                                   f"déclarée dans {project}")
        objective["budget"] = int(draft.get("budget") or DEFAULT_BUDGET[
            "writer" if objective["writer"] else "readonly"])
        if run_limit is not None and objective["budget"] > run_limit:
            # Jamais réduit en silence : le governor plafonne chaque run à sa limite.
            reasons.append(f"objectif {identifier} : part de {objective['budget']} au-delà de "
                           f"la limite configurée d'un run ({run_limit})")
        if objective["budget"] + probes > cap:
            reasons.append(f"objectif {identifier} : sa part ({objective['budget']} + "
                           f"{probes} contrôles) dépasse le plafond global {cap}")
        if preflight is not None and len(reasons) == known:
            # Une enveloppe insuffisante se voit hors ligne : refus avant les contrôles.
            objective["envelope"] = dict(preflight(objective))
            reasons.extend(f"objectif {identifier} : {why}"
                           for why in envelope_problems(objective, probes, cap))
        if draft.get("decision"):
            question = " ".join(str(draft["decision"]).split())
            objective["gate"] = {
                "question_id": f"gate-{identifier}",
                "question": question,
                "options": {
                    YES: f"l'objectif {identifier} est lancé (et ses dépendants ensuite)",
                    NO: f"l'objectif {identifier} n'est pas lancé ; ses dépendants non plus",
                },
            }
            plan.decisions_needed.append(f"objectif {identifier} : « {question} »")
        objectives.append(objective)
    # Plusieurs écritures sur un même projet : intégrations sérialisées dans l'ordre
    # déclaré ; chacune repart d'une base propre contrôlée au lancement.
    last_writer: dict[str, str] = {}
    for objective in objectives:
        if not objective["writer"]:
            continue
        previous = last_writer.get(objective["project"])
        if previous and previous not in objective["depends_on"]:
            objective["serialized_after"].append(previous)
        last_writer[objective["project"]] = objective["id"]
    edges = {item["id"]: item["depends_on"] + item["serialized_after"] for item in objectives}
    if _cycle(edges):
        reasons.append("les dépendances forment un cycle")
    plan.objectives = objectives
    plan.state = REFUSED if reasons else PREPARED
    return plan


def envelope_problems(objective: Mapping[str, Any], probes: int, cap: int) -> list[str]:
    """Refus décidables hors ligne, avec des nombres qui ne se confondent pas."""

    envelope = objective.get("envelope") or {}
    if envelope.get("status") == "refused":
        return [f"refusé hors ligne, avant tout contrôle de connexion : {envelope['reason']}"]
    if envelope.get("status") != "compiled":
        return []
    counted = (f"{envelope['model_tasks']} tâche(s) de modèle prévues ({envelope['planned']} "
               f"du parcours, {envelope['conditional']} de correction conditionnelle) ; "
               f"{envelope['holds']} commande(s) officielle(s) réservée(s) par le governor ; "
               f"{probes} contrôle(s) de connexion, comptés à part, en plus de la part ; "
               f"plafond global {cap}")
    problems = []
    # Même règle que le lancement (`potato.envelope_verdict`) : une continuation de
    # réparation non financée se retire en entier, le refus du vérificateur restant final.
    needed = envelope["model_tasks"]
    droppable = int(envelope.get("droppable_repair") or 0)
    if needed > envelope["work_limit"] and droppable \
            and needed - droppable <= envelope["work_limit"]:
        needed -= droppable
    if needed > envelope["work_limit"]:
        problems.append(
            "enveloppe insuffisante, refus avant tout contrôle de connexion — la règle du "
            "lancement exige que toutes les tâches de modèle tiennent dans la limite "
            f"effective du travail, {envelope['work_limit']} (limite d'un run "
            f"{envelope['run_limit']} moins les commandes réservées) : " + counted)
    if envelope["planned"] + envelope["holds"] > objective["budget"]:
        problems.append(
            f"part de {objective['budget']} insuffisante — le parcours lui-même engage "
            f"{envelope['planned']} tâche(s) de modèle et {envelope['holds']} commande(s) "
            "réservée(s) avant toute correction : " + counted)
    return problems


def program_spec(plan: Plan) -> dict[str, Any]:
    """Programme `orchestrate` compilé : une tâche par objectif, sans appel de modèle."""

    import potato
    from catalog import Catalog
    from methodology import MethodologyCatalog
    from playbooks import compile as compile_methodology
    from supermode import SuperMode

    catalog = MethodologyCatalog(potato.ROOT)
    decision = SuperMode(catalog).plan(plan.title, explicit_methodology="orchestrate",
                                       selection_source="explicit")
    units = [{"id": item["task"],
              "depends_on": [TASK_PREFIX + parent
                             for parent in item["depends_on"] + item["serialized_after"]]}
             for item in plan.objectives]
    spec = compile_methodology(
        "orchestrate", catalog=Catalog(potato.ROOT), methodology_catalog=catalog,
        decision_plan=decision.as_dict(), request=plan.title,
        repository_path=plan.workspace, base_commit=plan.base_commit,
        selection_source=decision.selection_source, runtime_options={"units": units},
    ).program_spec
    by_task = {item["task"]: item for item in plan.objectives}
    for task in spec["tasks"]:
        objective = by_task.get(task["id"])
        if objective is None:
            continue
        # Une tâche d'objectif pilote un run enfant : ni lecture figée, ni rédaction ici.
        task["kind"] = "integration"
        task["requires_ready_dependencies"] = False
        # La clôture tient à chaque objectif : tout objectif terminé l'atteste (un
        # objectif abandonné par décision ne la retient pas) ; le run, lui, ne finit
        # que lorsque toutes ses tâches sont dans un état final.
        task["phase4_terminal"] = True
        task["objective_id"] = objective["id"]
        if objective["serialized_after"]:
            # Ordre d'intégration sur un même projet, pas un besoin de son résultat.
            task["soft_dependencies"] = [TASK_PREFIX + item
                                         for item in objective["serialized_after"]]
            task["minimum_successful_soft_dependencies"] = 0
        if objective["gate"]:
            task["decision_gate"] = dict(objective["gate"])
    spec["orchestration"] = {
        "plan_id": plan.plan_id, "cap": plan.cap, "parallel": plan.parallel,
        "pool": list(plan.pool), "guidance": plan.guidance,
        "objectives": [dict(item) for item in plan.objectives],
        "max_duration_seconds": plan.max_duration_seconds,
    }
    spec["max_parallel_tasks"] = plan.parallel
    return spec


# --- état durable ------------------------------------------------------------------

def objective_of(spec: Mapping[str, Any], objective_id: str) -> dict[str, Any]:
    return next(item for item in spec["orchestration"]["objectives"]
                if item["id"] == objective_id)


def guidance_versions(spec: Mapping[str, Any], events: Sequence[Any]) -> list[dict[str, Any]]:
    """Consignes de l'utilisateur, versionnées ; seule une commande humaine en ajoute."""

    versions = [{"version": 1, "text": spec["orchestration"].get("guidance", "")}]
    for event in events:
        if event.event_type == GUIDANCE_EVENT:
            versions.append({"version": len(versions) + 1, "text": event.payload["text"]})
    return versions


def launches(events: Sequence[Any], objective_id: str) -> list[dict[str, Any]]:
    return [dict(event.payload) for event in events if event.event_type == LAUNCHED_EVENT
            and event.payload.get("objective") == objective_id]


def outcome(events: Sequence[Any], objective_id: str) -> dict[str, Any] | None:
    found = [dict(event.payload) for event in events if event.event_type == OUTCOME_EVENT
             and event.payload.get("objective") == objective_id]
    return found[-1] if found else None


def questions(tasks: Sequence[Any], events: Sequence[Any]) -> list[dict[str, Any]]:
    """Questions posées (déclarées ou survenues), avec leur réponse éventuelle."""

    from program import DECISION_RECORDED, DECISION_REQUESTED, _logical_id

    asked: dict[str, dict[str, Any]] = {}
    for task in tasks:
        gate = task.metadata.get("decision_gate")
        if isinstance(gate, Mapping):
            asked[gate["question_id"]] = {**gate, "task": _logical_id(task),
                                          "objective": task.metadata.get("objective_id")}
    for event in events:
        if event.event_type == DECISION_REQUESTED:
            asked[event.payload["question_id"]] = dict(event.payload)
    for event in events:
        if event.event_type == DECISION_RECORDED and event.payload.get("question_id") in asked:
            asked[event.payload["question_id"]]["answer"] = event.payload.get("choice")
    return list(asked.values())


def last_answer(events: Sequence[Any], objective_id: str) -> dict[str, Any] | None:
    """Dernière réponse de l'utilisateur à une question de cet objectif."""

    from program import DECISION_RECORDED, DECISION_REQUESTED

    asked = {event.payload["question_id"]: dict(event.payload) for event in events
             if event.event_type == DECISION_REQUESTED
             and event.payload.get("objective") == objective_id}
    answers = [{**asked[event.payload["question_id"]], "choice": event.payload["choice"]}
               for event in events if event.event_type == DECISION_RECORDED
               and event.payload.get("question_id") in asked]
    return answers[-1] if answers else None


def child_runs(database: Path, run_id: str) -> list[str]:
    """Runs enfants d'une orchestration, du plus récent au plus ancien ; [] sinon.

    Seulement ceux qui existent : un identifiant réservé dont le run a été refusé
    avant sa création n'est pas un run de la session."""

    from session_bridge import _read

    rows = _read(Path(database), "SELECT payload_json FROM events WHERE run_id = ? AND "
                 "event_type = ? ORDER BY id DESC", (run_id, LAUNCHED_EVENT))
    found = [json.loads(row[0]).get("child_run_id") for row in rows]
    known = {row[0] for row in _read(Path(database), "SELECT id FROM runs")}
    return list(dict.fromkeys(child for child in found if child in known))


def consumption(runtime_root: Path, events: Sequence[Any]) -> dict[str, Any]:
    """Dépense réelle de tous les runs enfants et de leurs contrôles (ledger du governor)."""

    import sqlite3

    roots = [item["root"] for event in events if event.event_type == ALLOCATED_EVENT
             for item in [event.payload]]
    totals = {"models": 0, "commands": 0, "probes": 0, "unknown_outcome": 0, "by_root": {}}
    path = Path(runtime_root) / "governor.db"
    if not roots or not path.is_file():
        return totals
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    try:
        rows = connection.execute(
            f"SELECT root_run_id, role, profile_id, state FROM reservations WHERE root_run_id "
            f"IN ({','.join('?' * len(roots))}) AND state IN "
            "('proposed','committed','settled_unknown')", roots).fetchall()
    finally:
        connection.close()
    for root, role, profile_id, state in rows:
        totals["by_root"][root] = totals["by_root"].get(root, 0) + 1
        if profile_id == "local-command":
            totals["commands"] += 1
        else:
            totals["models"] += 1
            totals["probes"] += role == "probe"
        totals["unknown_outcome"] += state == "settled_unknown"
    return totals


def digest(plan: Plan) -> str:
    material = {key: value for key, value in asdict(plan).items()
                if key not in {"state", "reasons", "created_at"}}
    return hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()


# --- plan --------------------------------------------------------------------------

def plan_path(runtime_root: Path, plan_id: str) -> Path:
    if not re.fullmatch(r"[0-9a-f-]{36}", plan_id):
        raise OrchestrationRefused("invalid_plan_id", f"identifiant invalide : {plan_id}")
    return Path(runtime_root) / "orchestrations" / f"{plan_id}.json"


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


def load_plan(runtime_root: Path, plan_id: str) -> Plan:
    path = plan_path(runtime_root, plan_id)
    if not path.is_file():
        raise OrchestrationRefused("plan_missing", f"orchestration {plan_id[:8]} introuvable")
    raw = json.loads(path.read_text(encoding="utf-8"))
    if raw.get("version") != PLAN_VERSION:
        raise OrchestrationRefused("plan_version", "format d'orchestration inconnu")
    return Plan(**raw)
