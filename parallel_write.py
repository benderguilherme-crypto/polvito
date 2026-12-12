"""Écriture parallèle : plusieurs rédacteurs, chacun dans son clone, un seul programme.

Ce module ne lance rien. Il valide le découpage proposé par un modèle (le cœur
décide), répartit les unités entre profils déjà qualifiés pour écrire, contrôle
que les écritures pourront réellement être simultanées, puis compile un
programme ordinaire du ProgramCoordinator :

    write-<unité> ×N (writer, périmètre exclusif, sans dépendance → en parallèle)
      → integrate (clone d'intégration distinct, assemblage seul, contrôles)
      → verify (recettes officielles sur le résultat assemblé)
      → réparations bornées existantes si la vérification échoue.

Clones isolés, governor, pause/reprise, vérification et livraison restent ceux
du programme ; aucun second système d'exécution n'existe ici.
"""

from __future__ import annotations

import copy
import json
import os
import re
import tempfile
import unicodedata
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Mapping, Sequence

PLAN_VERSION = "potato.parallel_write.v1"
MIN_UNITS = 2
MAX_UNITS = 4
MAX_PATHS_PER_UNIT = 20
MAX_OBJECTIVE = 2000
WRITER_PREFIX = "write-"
INTEGRATION_TASK = "integrate"
VERIFY_TASK = "verify"
PREPARATION_INVOCATIONS = 1
_UNIT_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
_GLOB = set("*?[]{}!")

# États d'un plan préparé (fichier du runtime, jamais dans le dépôt).
PREPARED, NOT_PARALLEL, INVALID, REFUSED, LAUNCHED = (
    "prepared", "not_parallel", "invalid", "refused", "launched")


class ParallelWriteRefused(Exception):
    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code, self.detail = code, detail


@dataclass(frozen=True)
class Unit:
    id: str
    objective: str
    paths: tuple[str, ...]
    writer: str | None = None

    @property
    def task_id(self) -> str:
        return WRITER_PREFIX + self.id


@dataclass
class Plan:
    plan_id: str
    objective: str
    workspace: str
    base_commit: str
    budget: int
    pool: list[str]
    state: str
    planner: dict[str, Any] = field(default_factory=dict)
    units: list[dict[str, Any]] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    needs: dict[str, Any] = field(default_factory=dict)
    capacity: dict[str, Any] = field(default_factory=dict)
    recipes: list[dict[str, Any]] = field(default_factory=list)
    contracts_digest: str = ""
    probes: list[dict[str, Any]] = field(default_factory=list)
    created_at: str = ""
    version: str = PLAN_VERSION
    # Préférences du projet utilisateur figées à la préparation (voir preferences.py).
    preferences: dict[str, Any] | None = None
    # Décision du sélecteur commun qui a classé les rédacteurs (preuve, jamais relue
    # pour décider) ; absente des plans antérieurs.
    writer_selection: dict[str, Any] | None = None

    def unit_objects(self) -> list[Unit]:
        return [Unit(item["id"], item["objective"], tuple(item["paths"]), item.get("writer"))
                for item in self.units]

    def selection(self) -> list[str]:
        """Profils réellement employés : préparation et rédacteurs, dans l'ordre du pool."""

        used = {self.planner.get("profile"), *(item.get("writer") for item in self.units)}
        return [item for item in self.pool if item in used]


# --- découpage ------------------------------------------------------------------

def path_key(path: str) -> str:
    """Comparaison des chemins insensible à la casse et à la forme Unicode."""

    return unicodedata.normalize("NFC", path).casefold()


def _path_problem(path: Any, change_scope: Sequence[str],
                  protected: Sequence[str]) -> str | None:
    from workspace import _path_is_allowed, is_secret_name, protected_matches

    if not isinstance(path, str) or not path.strip() or path != path.strip():
        return "chemin vide ou mal formé"
    pure = PurePosixPath(path)
    if (pure.is_absolute() or "\\" in path or path.endswith("/")
            or any(part in {"", ".", ".."} for part in path.split("/"))):
        return f"{path} : chemin relatif exact attendu"
    if _GLOB & set(path):
        return f"{path} : motif refusé, un fichier exact est attendu"
    if any(part.lower() == ".git" for part in pure.parts):
        return f"{path} : chemin Git interdit"
    if any(is_secret_name(part) for part in pure.parts):
        return f"{path} : nom de fichier sensible"
    if not _path_is_allowed(path, list(change_scope)):
        return f"{path} : hors du périmètre déclaré du projet"
    if protected_matches([path], list(protected)):
        return f"{path} : chemin protégé (référence de vérification)"
    return None


def validate_proposal(proposal: Any, *, change_scope: Sequence[str],
                      protected_paths: Sequence[str] = ()) -> tuple[str, list[Unit], list[str]]:
    """(état, unités, raisons) : le cœur décide, la proposition n'a aucune autorité."""

    if not isinstance(proposal, Mapping):
        return INVALID, [], ["la proposition n'est pas un objet JSON"]
    reason = str(proposal.get("reason") or "").strip()[:400]
    raw_units = proposal.get("units")
    if proposal.get("parallel") is False:
        return NOT_PARALLEL, [], [reason or "le modèle juge le travail non décomposable"]
    if not isinstance(raw_units, list):
        return INVALID, [], ["« units » doit être une liste"]
    if len(raw_units) < MIN_UNITS:
        return NOT_PARALLEL, [], [
            (reason + " — " if reason else "")
            + f"{len(raw_units)} unité(s) indépendante(s) : il en faut au moins {MIN_UNITS}"]
    if len(raw_units) > MAX_UNITS:
        return INVALID, [], [f"{len(raw_units)} unités : au plus {MAX_UNITS}"]
    units: list[Unit] = []
    problems: list[str] = []
    owners: dict[str, str] = {}
    for raw in raw_units:
        if not isinstance(raw, Mapping):
            problems.append("unité mal formée")
            continue
        unit_id = raw.get("id")
        objective = raw.get("objective")
        paths = raw.get("paths")
        if not isinstance(unit_id, str) or not _UNIT_ID.match(unit_id):
            problems.append(f"identifiant d'unité invalide : {unit_id!r}")
            continue
        if any(item.id == unit_id for item in units):
            problems.append(f"identifiant d'unité répété : {unit_id}")
            continue
        if not isinstance(objective, str) or not objective.strip():
            problems.append(f"{unit_id} : objectif absent")
            continue
        if len(objective) > MAX_OBJECTIVE:
            problems.append(f"{unit_id} : objectif trop long")
            continue
        if (not isinstance(paths, list) or not paths
                or len(paths) > MAX_PATHS_PER_UNIT):
            problems.append(f"{unit_id} : 1 à {MAX_PATHS_PER_UNIT} fichiers exacts attendus")
            continue
        for path in paths:
            problem = _path_problem(path, change_scope, protected_paths)
            if problem:
                problems.append(f"{unit_id} : {problem}")
                continue
            owner = owners.get(path_key(path))
            if owner is not None and owner != unit_id:
                problems.append(f"{path} : attribué à {owner} et à {unit_id} (chevauchement)")
            owners[path_key(path)] = unit_id
        units.append(Unit(unit_id, objective.strip(), tuple(dict.fromkeys(paths))))
    if problems:
        return INVALID, [], problems
    return "parallel", units, [reason] if reason else []


# --- rédacteurs et simultanéité ---------------------------------------------------

def writer_profiles(pool: Sequence[str], profiles: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """Profils du pool déjà qualifiés pour écrire (toutes les capacités validées)."""

    from runtime import WRITER_CAPABILITIES

    return [item for item in pool if item in profiles and all(
        (profiles[item].get("capabilities") or {}).get(name) == "validated"
        for name in WRITER_CAPABILITIES)]


def rank_writers(pool: Sequence[str], profiles: Mapping[str, Mapping[str, Any]], *,
                 snapshot: Any = None, policy: Any = None, constraints: Any = None,
                 task_type: str = "feature") -> tuple[list[str], dict[str, Any] | None]:
    """Rédacteurs qualifiés classés par le sélecteur commun (même politique que les
    autres rôles) : les capacités d'écriture validées restent la seule autorité
    d'admission ; les mesures du rôle `writer` sur ce type de tâche ne font que
    classer les profils déjà admis. Sans moteur fourni : l'ordre du pool, comme avant.
    """

    from execution_roles import WRITER, evidence_keys
    from runtime import WRITER_CAPABILITIES
    from selection import select_profile_for_role

    qualified = writer_profiles(pool, profiles)
    if not qualified or (snapshot is None and policy is None):
        return qualified, None
    decision = select_profile_for_role(
        {item: profiles[item] for item in qualified}, role=task_type,
        required_capabilities=WRITER_CAPABILITIES,
        evidence_keys=evidence_keys(task_type, task_type=task_type, role=WRITER),
        declared_key=task_type, snapshot=snapshot, policy=policy, constraints=constraints,
        count=len(qualified),
    )
    # Le sélecteur ne peut qu'écarter (santé, contraintes) : jamais ajouter un profil.
    ranked = [item for item in decision.ranked if item in qualified]
    return ranked, decision.as_dict()


def assign_writers(units: Sequence[Unit], writers: Sequence[str]) -> list[Unit]:
    """Répartition tournante, dans l'ordre reçu (pool, ou classement du sélecteur) ;
    aucun profil n'est inventé."""

    if not writers:
        raise ParallelWriteRefused("no_qualified_writer",
                                   "aucun profil du pool n'est qualifié pour écrire")
    return [Unit(unit.id, unit.objective, unit.paths, writers[index % len(writers)])
            for index, unit in enumerate(units)]


def capacity(writers: Sequence[str], profiles: Mapping[str, Mapping[str, Any]], *,
             pool_limits: Callable[[str], Mapping[str, Any]],
             run_concurrency: int | None) -> tuple[list[str], str | None]:
    """(limites lues, problème) pour lancer ``writers`` (un par unité) en même temps.

    Mêmes plafonds que l'exécution : tâches parallèles du programme, concurrence
    du run (governor), créneaux du profil et du compte en mémoire (une place
    reste réservée aux contrôles, comme pour tout writer suivi d'une
    vérification), pools de compte du governor. Une limite dépassée ferait
    attendre ou refuser un rédacteur : ce ne serait plus du parallélisme.
    """

    from policy import MAX_GLOBAL_EXECUTIONS
    from program import MAX_PARALLEL_TASKS

    count = len(writers)
    limits = [f"tâches parallèles du programme : {MAX_PARALLEL_TASKS}"]
    problems = []
    if count > MAX_PARALLEL_TASKS:
        problems.append(f"{count} rédacteurs pour {MAX_PARALLEL_TASKS} tâches parallèles")
    if run_concurrency is not None:
        limits.append(f"concurrence du run (governor) : {run_concurrency}")
        if count > run_concurrency:
            problems.append(f"{count} rédacteurs pour une concurrence de run de {run_concurrency}")
    if count > MAX_GLOBAL_EXECUTIONS:
        problems.append(f"{count} rédacteurs pour {MAX_GLOBAL_EXECUTIONS} exécutions globales")
    per_profile: dict[str, int] = {}
    per_account: dict[str, tuple[int, int]] = {}
    per_pool: dict[str, tuple[int, int | None]] = {}
    for writer in writers:
        per_profile[writer] = per_profile.get(writer, 0) + 1
        quota = ((profiles[writer].get("options") or {}).get("quota") or {})
        account = str(quota.get("account", profiles[writer].get("auth_ref", writer)))
        profile_limit = int(quota.get("max_concurrency") or MAX_GLOBAL_EXECUTIONS)
        account_limit = int(quota.get("account_max_concurrency") or profile_limit)
        used, known = per_account.get(account, (0, account_limit))
        per_account[account] = (used + 1, min(known, account_limit))
        for pool_id, pool in (pool_limits(writer) or {}).items():
            maximum = (pool or {}).get("max_concurrency")
            used_pool, _ = per_pool.get(pool_id, (0, maximum))
            per_pool[pool_id] = (used_pool + 1, maximum)
    for writer, used in per_profile.items():
        quota = ((profiles[writer].get("options") or {}).get("quota") or {})
        writable = int(quota.get("max_concurrency") or MAX_GLOBAL_EXECUTIONS) - 1
        limits.append(f"profil {writer} : {writable} écriture(s) simultanée(s) "
                      "(1 place gardée pour les contrôles)")
        if used > writable:
            problems.append(f"{used} rédacteurs sur {writer}, qui n'en admet que {writable} "
                            "à la fois")
    for account, (used, maximum) in per_account.items():
        writable = maximum - 1
        limits.append(f"compte {account} : {writable} écriture(s) simultanée(s)")
        if used > writable:
            problems.append(f"{used} rédacteurs sur le compte {account}, qui n'en admet "
                            f"que {writable} à la fois")
    for pool_id, (used, maximum) in per_pool.items():
        if maximum is None:
            continue
        limits.append(f"pool {pool_id} (governor) : {maximum}")
        if used > int(maximum):
            problems.append(f"{used} rédacteurs dans le pool {pool_id}, limité à {maximum}")
    return limits, ("; ".join(problems) if problems else None)


def needs(units: int, recipes: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """Invocations comptées par le governor pour aller au bout sans réparation."""

    commands = len(recipes)
    return {"preparation": PREPARATION_INVOCATIONS, "writers": units,
            "verification_commands": commands,
            "minimum": PREPARATION_INVOCATIONS + units + commands,
            "per_repair": 1 + commands}


# --- programme compilé ------------------------------------------------------------

def _unit_objective(unit: Unit, objective: str, others: Sequence[Unit]) -> str:
    other = "; ".join(f"{item.id} : {', '.join(item.paths)}" for item in others)
    return (f"{unit.objective}\n\nTravail parallèle sur l'objectif : « {objective} ».\n"
            f"Tu ne peux créer ou modifier que ces fichiers : {', '.join(unit.paths)}.\n"
            f"D'autres rédacteurs écrivent en même temps, chacun dans son propre clone : "
            f"{other}. Ne crée ni ne modifie leurs fichiers ; toute écriture hors de ta "
            "liste est refusée et bloque l'intégration.")


def program_spec(base_spec: Mapping[str, Any], plan: Plan) -> dict[str, Any]:
    """Programme `feature` compilé (solo) → N writers + intégration + vérification."""

    from verification_repair import compile_verification_repairs

    spec = copy.deepcopy(dict(base_spec))
    tasks = spec.get("tasks") or []
    base_writer = next((task for task in tasks if task.get("id") == "implement"
                        and task.get("kind") == "writer"), None)
    base_verify = next((task for task in tasks if task.get("id") == VERIFY_TASK
                        and task.get("kind") == "verify"), None)
    if base_writer is None or base_verify is None:
        raise ParallelWriteRefused("unexpected_base_program",
                                   "le parcours feature compilé n'a pas la forme attendue")
    units = plan.unit_objects()
    writers = []
    for unit in units:
        writers.append({
            "id": unit.task_id, "kind": "writer",
            "objective": _unit_objective(unit, plan.objective,
                                         [item for item in units if item.id != unit.id]),
            "depends_on": [], "required": True,
            "change_scope": list(unit.paths),
            "required_capabilities": list(base_writer.get("required_capabilities", [])),
            "profile": unit.writer,
            "parallel_write": {"unit": unit.id, "paths": list(unit.paths)},
        })
    union = [path for unit in units for path in unit.paths]
    integration = {
        "id": INTEGRATION_TASK, "kind": "integration",
        "objective": plan.objective,
        "depends_on": [item["id"] for item in writers], "required": True,
        "assemble_only": True,
        # Seule la vérification du résultat assemblé décide (tâche `verify`) :
        # une contribution n'a pas à passer seule les recettes de l'ensemble.
        "requires_ready_dependencies": False,
        "exclusive_scopes": {unit.task_id: list(unit.paths) for unit in units},
    }
    verify = {**copy.deepcopy(base_verify), "depends_on": [INTEGRATION_TASK]}
    # Les réparations existantes repartent du résultat assemblé, sur l'union
    # des périmètres, avec un rédacteur qualifié du plan.
    repair_source = {
        "id": INTEGRATION_TASK, "objective": plan.objective,
        "change_scope": union, "profile": units[0].writer,
        "required_capabilities": list(base_writer.get("required_capabilities", [])),
    }
    spec["tasks"] = [*writers, integration, verify, *compile_verification_repairs(
        writer_task=repair_source, verify_task=verify, methodology=str(spec["playbook"]))]
    spec["change_scope"] = union
    spec["model_selection"] = plan.selection()
    spec["parallel_write"] = {
        "plan_id": plan.plan_id, "version": PLAN_VERSION,
        "base_commit": plan.base_commit, "budget": plan.budget,
        "planner": dict(plan.planner),
        "units": [asdict(unit) | {"paths": list(unit.paths), "task": unit.task_id}
                  for unit in units],
        "needs": dict(plan.needs),
    }
    spec["invocation_budget"] = int(plan.budget)
    return spec


def contracts_digest(spec: Mapping[str, Any]) -> str:
    import hashlib

    payload = json.dumps([spec.get("evidence_contracts", []),
                          [task.get("recipes") for task in spec.get("tasks", [])
                           if task.get("kind") == "verify"]],
                         sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode()).hexdigest()


# --- contrôle des contributions avant assemblage ---------------------------------

def contribution_problem(store: Any, run_id: str, artifacts: Sequence[Any],
                         exclusive_scopes: Mapping[str, Sequence[str]]
                         ) -> tuple[str, dict[str, Any]] | None:
    """(événement, détail) si l'assemblage ne doit pas avoir lieu, sinon None."""

    from program import _logical_id

    by_unit: dict[str, list[Any]] = {}
    for artifact in artifacts:
        task = store.get_task(artifact.task_id) if artifact.task_id else None
        by_unit.setdefault(_logical_id(task) if task else "?", []).append(artifact)
    unexpected = sorted(set(by_unit) - set(exclusive_scopes))
    if unexpected:
        return "integration.unexpected_contribution", {
            "tasks": unexpected, "detail": "contribution sans périmètre attribué"}
    missing = sorted(task for task in exclusive_scopes if len(by_unit.get(task, ())) != 1)
    if missing:
        return "integration.missing_contribution", {
            "tasks": missing, "detail": "contribution absente ou multiple : rien n'est assemblé"}
    claimed: dict[str, str] = {}
    for task_id, scope in exclusive_scopes.items():
        allowed = {path_key(path) for path in scope}
        manifest = by_unit[task_id][0].metadata.get("manifest") or {}
        paths = [*manifest.get("created", []), *manifest.get("modified", []),
                 *manifest.get("deleted", [])]
        outside = sorted(path for path in paths if path_key(path) not in allowed)
        if outside:
            return "integration.scope_violation", {
                "task": task_id, "paths": outside,
                "detail": f"{task_id} a écrit hors de son périmètre : {', '.join(outside)}"}
        for path in paths:
            owner = claimed.get(path_key(path))
            if owner is not None:
                return "integration.overlap", {
                    "tasks": [owner, task_id], "path": path,
                    "detail": f"{path} modifié par {owner} et {task_id}"}
            claimed[path_key(path)] = task_id
    return None


# --- plans enregistrés (runtime, jamais le dépôt) ---------------------------------

def plan_path(runtime_root: Path, plan_id: str) -> Path:
    if not re.fullmatch(r"[0-9a-f-]{36}", plan_id):
        raise ParallelWriteRefused("invalid_plan_id", f"identifiant de plan invalide : {plan_id}")
    return Path(runtime_root) / "parallel-write" / f"{plan_id}.json"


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
        raise ParallelWriteRefused("plan_missing", f"plan {plan_id[:8]} introuvable")
    raw = json.loads(path.read_text(encoding="utf-8"))
    if raw.get("version") != PLAN_VERSION:
        raise ParallelWriteRefused("plan_version", "format de plan inconnu")
    return Plan(**raw)
