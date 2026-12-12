"""Control Center : un cockpit de lecture, jamais une seconde autorité.

Ce module ne décide rien et n'écrit aucun état métier. Il rassemble les read
models déjà validés — `build_mission_view`, `build_run_inspection`,
`build_model_catalog`, la mémoire d'ingénierie — et les projette en quatre
écrans. Les trois seules actions offertes (resume, approve, cancel) passent
par le contrôleur de mission existant, celui qu'utilise déjà la CLI.

Une donnée absente reste absente : rien ici ne convertit une mesure manquante
en score, ni une consommation non rapportée en estimation monétaire.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

DASHBOARD_VIEW = "potato.control.dashboard.v1"
MISSIONS_VIEW = "potato.control.missions.v1"
MISSION_VIEW = "potato.control.mission.v1"
MODELS_VIEW = "potato.control.models.v1"
MEMORY_VIEW = "potato.control.memory.v1"

UNKNOWN = "unknown"
NOT_AVAILABLE = "not available"
NOT_REPORTED = "not reported by provider/runtime"

# Fenêtre des KPIs. Elle est toujours affichée avec le chiffre : un
# pourcentage sans sa population ne veut rien dire.
WINDOW_LABEL = "all missions recorded in this runtime root"

VERIFIED_SUCCESS_DEFINITION = (
    "missions that reached DONE with a verified result, over missions that "
    "reached a terminal state (DONE, BLOCKED, CANCELLED)"
)

RESUME, APPROVE, CANCEL = "resume", "approve", "cancel"
ACTIONS = (RESUME, APPROVE, CANCEL)

# Filtres de la liste des missions. La table est fermée : un filtre inconnu
# est refusé plutôt que traduit au jugé.
FILTERS = {
    "all": None, "running": "RUNNING", "needs_approval": "NEEDS_APPROVAL",
    "blocked": "BLOCKED", "done": "DONE",
}


class ControlError(RuntimeError):
    """Une action refusée dit pourquoi, et ne tente rien."""

    def __init__(self, message: str, *, status: int = 409) -> None:
        super().__init__(message)
        self.status = status


def _moment(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def elapsed_seconds(started: Any, ended: Any = None) -> float | None:
    """Durée réellement écoulée entre deux instants persistés, ou rien."""
    begin = _moment(started)
    if begin is None:
        return None
    finish = _moment(ended) if ended is not None else datetime.now(timezone.utc)
    if finish is None:
        return None
    if begin.tzinfo is None:
        begin = begin.replace(tzinfo=timezone.utc)
    if finish.tzinfo is None:
        finish = finish.replace(tzinfo=timezone.utc)
    return max(0.0, (finish - begin).total_seconds())


class ControlReader:
    """Accès en lecture au plan de contrôle, via les chemins déjà existants.

    Rien n'est mis en cache : chaque écran relit l'état persisté, de sorte
    qu'une page ne puisse jamais montrer une conclusion périmée.
    """

    def __init__(self, runtime_root: str | Path, workspace: str | Path = ".") -> None:
        self.runtime_root = Path(runtime_root).resolve()
        self.workspace = Path(workspace).resolve()

    # ── Missions ────────────────────────────────────────────────────────────

    def _store(self):
        import potato

        return potato._mission_store(self.runtime_root)

    def mission_views(self) -> list[dict[str, Any]]:
        """Vue `potato status` de chaque mission, telle que la CLI la rend."""
        from views import build_mission_view

        with self._store() as store:
            identifiers = [item["id"] for item in store.list_missions()]
            views = []
            for identifier in identifiers:
                try:
                    views.append(build_mission_view(store, identifier))
                except KeyError:
                    continue
        views.sort(key=lambda item: item["budget"]["updated_at"], reverse=True)
        return views

    def mission_plans(self) -> dict[str, dict[str, Any]]:
        """Type de tâche et méthodologie figés au plan, lus tels quels."""
        with self._store() as store:
            plans = {}
            for row in store.list_missions():
                record = store.get_mission(row["id"])
                plan = (record or {}).get("plan", {})
                # Le plan porte le type ; la méthodologie est déclarée par
                # les étapes. Celle qui nomme la mission est celle de l'étape
                # qui porte le type de la mission — l'étape d'investigation
                # d'une correction de bug n'est pas la méthodologie suivie.
                task_type = plan.get("task_type")
                stages = plan.get("stages", ())
                methodology = next(
                    (stage.get("methodology") for stage in stages
                     if stage.get("methodology")
                     and stage.get("task_type") == task_type),
                    next((stage.get("methodology") for stage in stages
                          if stage.get("methodology")), plan.get("methodology")),
                )
                plans[row["id"]] = {
                    "task_type": plan.get("task_type") or UNKNOWN,
                    "methodology": methodology or UNKNOWN,
                }
            return plans

    def mission_view(self, mission_id: str) -> dict[str, Any]:
        from views import build_mission_view

        with self._store() as store:
            if store.get_mission(mission_id) is None:
                raise ControlError(f"no mission {mission_id}", status=404)
            return build_mission_view(store, mission_id)

    def inspection(self, mission_id: str) -> dict[str, Any]:
        """Inspection complète : le même read model que `potato inspect`."""
        import potato
        from inspection import build_run_inspection

        lookups = potato._memory_lookups(self.runtime_root, mission_id)
        with self._store() as store:
            return build_run_inspection(
                store, mission_id,
                report_loader=lambda run_id: potato._load_run_report(
                    self.runtime_root, run_id),
                memory_lookups=lookups,
                synthesis_loader=lambda run_id: potato._stage_synthesis(
                    self.runtime_root, run_id),
            )

    # ── Modèles ─────────────────────────────────────────────────────────────

    def model_catalog(self) -> dict[str, Any]:
        """Le même inventaire que `potato models`, mesures séparées du déclaré."""
        import potato
        from catalogs import build_model_catalog
        from qualification import load_qualifications
        from selection import SelectionConstraints

        source = potato.ROOT / "qualifications.json"
        try:
            payload = load_qualifications(source) if source.is_file() else None
        except ValueError:
            payload = None
        _, declared = potato._selection_settings()
        return build_model_catalog(
            potato._active_profiles(), qualifications=payload,
            health=SelectionConstraints.build(declared).health,
        )

    # ── Mémoire ─────────────────────────────────────────────────────────────

    def memory_database(self) -> Path:
        return self.runtime_root / "memory.db"

    def memory_entries(self, query: str = "", kind: str = "") -> dict[str, Any]:
        """Mémoires du dépôt, confrontées au workspace d'aujourd'hui."""
        from memory import (MemoryQuery, MemoryScope, WorkspaceProbe,
                            evaluate_validity, terms_of)
        from memory_store import MemoryStore

        database = self.memory_database()
        if not database.is_file():
            return {"available": False, "rows": [], "workspace": str(self.workspace),
                    "note": f"no engineering memory in {self.runtime_root}"}
        probe = WorkspaceProbe(self.workspace)
        project = probe.repo_id()
        if project is None:
            return {"available": True, "rows": [], "workspace": str(self.workspace),
                    "note": "project identity uncertain: no project memory is shown"}
        scope = MemoryScope(project, str(self.workspace))
        store = MemoryStore(database)
        try:
            if query.strip():
                lookup = store.search(
                    MemoryQuery(scope=scope, keywords=terms_of(query), limit=200),
                    probe=probe,
                )
                entries = [(hit.entry, hit.validity) for hit in lookup.considered]
            else:
                # Ce projet seulement : jamais les mémoires des autres projets.
                entries = [
                    (entry, evaluate_validity(entry, probe))
                    for entry in store.all_entries(scope)
                    if entry.kind != "user_preference"  # vue de la mémoire d'ingénierie
                ]
        finally:
            store.close()
        rows = [
            {"memory_id": entry.memory_id, "kind": entry.kind,
             "statement": entry.statement, "validity": validity,
             "scope": entry.scope.as_dict(), "source_run_id": entry.source_run_id,
             "source_mission_id": entry.source_mission_id,
             "source_commit": entry.source_commit, "created_at": entry.created_at,
             "status": entry.status}
            for entry, validity in entries
            if not kind or entry.kind == kind
        ]
        rows.sort(key=lambda item: item["created_at"], reverse=True)
        return {"available": True, "rows": rows, "workspace": str(self.workspace),
                "note": None}

    def memory_entry(self, memory_id: str) -> dict[str, Any]:
        """Vue `potato memory show` : une entrée, sa preuve, son état réel."""
        from memory import WorkspaceProbe, evaluate_validity
        from memory_store import MemoryStore
        from views import build_memory_entry_view

        database = self.memory_database()
        if not database.is_file():
            raise ControlError("no engineering memory in this runtime root", status=404)
        store = MemoryStore(database)
        try:
            entry = store.get(memory_id)
            if entry is None:
                raise ControlError(f"no memory {memory_id}", status=404)
            probe = WorkspaceProbe(self.workspace)
            return build_memory_entry_view(entry, evaluate_validity(entry, probe))
        finally:
            store.close()


# ── Actions : les chemins de contrôle existants, rien d'autre ───────────────


def available_actions(view: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Ce que l'état persisté autorise, déduit de la vue et de rien d'autre."""
    state = view["state"]
    blocked = view.get("blocked") or {}
    resumable = (blocked.get("can_resume") or {}).get("possible", True)
    rows = []
    for action in ACTIONS:
        if action == APPROVE:
            allowed = state == "NEEDS_APPROVAL"
            why = "only a mission waiting for a human decision can be approved"
        elif action == RESUME:
            allowed = state in {"RUNNING", "NEEDS_APPROVAL", "PAUSED"} or (
                state == "BLOCKED" and bool(resumable))
            why = (blocked.get("can_resume") or {}).get(
                "condition", "a terminal mission cannot be resumed")
        else:
            allowed = state in {"RUNNING", "NEEDS_APPROVAL", "BLOCKED", "PAUSED"}
            why = "a mission that already reached a terminal state cannot be cancelled"
        rows.append({"action": action, "available": allowed,
                     "why": None if allowed else why})
    return rows


def act(reader: ControlReader, mission_id: str, action: str) -> dict[str, Any]:
    """Applique resume / approve / cancel via le contrôleur de mission existant."""
    import potato
    from views import build_mission_view

    if action not in ACTIONS:
        raise ControlError(f"unknown action: {action}", status=400)
    view = reader.mission_view(mission_id)
    permitted = {item["action"]: item for item in available_actions(view)}
    if not permitted[action]["available"]:
        raise ControlError(
            f"{action} is not available while the mission is {view['state']}: "
            f"{permitted[action]['why']}"
        )
    approvals = ()
    if action == APPROVE:
        stage_id = (view.get("approval") or {}).get("stage_id", UNKNOWN)
        if stage_id in (UNKNOWN, None):
            raise ControlError("the approval point names no stage to approve")
        approvals = (stage_id,)
    with reader._store() as store:
        controller = potato.mission_controller(
            store, reader.runtime_root, mission_id, approvals=approvals,
        )
        if action == CANCEL:
            controller.cancel(mission_id)
        else:
            controller.resume(mission_id)
        return {"action": action, "mission_id": mission_id,
                "status": build_mission_view(store, mission_id)}
