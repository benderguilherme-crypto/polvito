"""Stockage SQLite local et autorité des transitions du Potato Runtime V1."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence
from uuid import uuid4

from durability import sync_canonical_file
from models import (
    Artifact,
    ArtifactKind,
    Attempt,
    AttemptState,
    Event,
    Run,
    RunState,
    Task,
    TaskState,
    TaskStep,
    Verification,
    VerificationKind,
    VerificationVerdict,
)
from redaction import redact_sensitive


class StoreError(Exception):
    """Erreur de base du store Potato."""


class RecordNotFoundError(StoreError):
    """L'entité demandée n'existe pas."""


class InvalidTransitionError(StoreError):
    """La transition d'état demandée n'est pas autorisée."""


class TerminalTaskError(StoreError):
    """Une nouvelle tentative ne peut pas cibler une tâche terminale."""


class RelationshipIntegrityError(StoreError):
    """Les entités liées n'appartiennent pas au même run ou à la même tâche."""


class ProgramDefinitionError(StoreError):
    """La définition durable d'un programme V2C est invalide."""


class CapabilityContractError(ProgramDefinitionError):
    """Refus explicite avant lancement d'un programme.

    Le contrat de capacités ou d'indépendance déclaré par la méthodologie ne
    peut pas être honoré par les profils admis. Ce n'est ni une erreur interne
    ni un échec d'exécution : aucun Run n'est créé, aucun appel modèle n'est
    consommé. Le diagnostic porte l'étape, la tâche, le profil et ce qui
    manque, afin qu'un opérateur puisse agir sans relire le code.
    """

    def __init__(
        self,
        message: str,
        *,
        step: str,
        task_id: str | None = None,
        profile_id: str | None = None,
        missing: Sequence[str] = (),
        remedy: str | None = None,
    ):
        super().__init__(message)
        self.step = step
        self.task_id = task_id
        self.profile_id = profile_id
        self.missing = tuple(missing)
        self.remedy = remedy

    def diagnostic(self) -> dict[str, Any]:
        """Contexte structuré et expurgé : jamais de secret d'environnement."""

        cause = self.__cause__
        return redact_sensitive({
            "error_class": type(self).__name__,
            "step": self.step,
            "task_id": self.task_id,
            "profile_id": self.profile_id,
            "missing": list(self.missing),
            "remedy": self.remedy,
            "message": str(self),
            "cause_class": type(cause).__name__ if cause is not None else None,
            "cause_message": str(cause) if cause is not None else None,
        })


RUN_TRANSITIONS = {
    RunState.PENDING: {RunState.RUNNING, RunState.BLOCKED, RunState.CANCELLED},
    RunState.RUNNING: {RunState.BLOCKED, RunState.FINISHED, RunState.CANCELLED},
    RunState.BLOCKED: {RunState.RUNNING, RunState.CANCELLED},
    RunState.FINISHED: set(),
    RunState.CANCELLED: set(),
}

TASK_TRANSITIONS = {
    TaskState.PENDING: {
        TaskState.RUNNING,
        TaskState.BLOCKED,
        TaskState.SKIPPED,
        TaskState.CANCELLED,
    },
    TaskState.RUNNING: {
        TaskState.COMPLETED,
        TaskState.BLOCKED,
        TaskState.CANCELLED,
    },
    TaskState.BLOCKED: {
        TaskState.RUNNING,
        TaskState.SKIPPED,
        TaskState.CANCELLED,
    },
    TaskState.COMPLETED: set(),
    TaskState.SKIPPED: set(),
    TaskState.CANCELLED: set(),
}

ATTEMPT_TRANSITIONS = {
    AttemptState.CREATED: {
        AttemptState.RUNNING,
        AttemptState.FAILED,
        AttemptState.CANCELLED,
        AttemptState.INTERRUPTED,
    },
    AttemptState.RUNNING: {
        AttemptState.STOPPING,
        AttemptState.COMPLETED,
        AttemptState.FAILED,
        AttemptState.CANCELLED,
        AttemptState.INTERRUPTED,
    },
    AttemptState.STOPPING: {
        AttemptState.COMPLETED,
        AttemptState.FAILED,
        AttemptState.CANCELLED,
        AttemptState.INTERRUPTED,
    },
    AttemptState.COMPLETED: set(),
    AttemptState.FAILED: set(),
    AttemptState.CANCELLED: set(),
    AttemptState.INTERRUPTED: set(),
}

TASK_SEQUENCE = (
    TaskStep.REPRODUCE,
    TaskStep.IMPLEMENT,
    TaskStep.CHECK,
    TaskStep.REVIEW,
)
PROGRAM_TASK_KINDS = {
    "agent_readonly",
    "writer",
    "verify",
    "review",
    "arena",
    "swarm",
    "integration",
}
DECISION_TYPES = frozenset({
    "run_admitted", "profile_selected", "budget_reserved", "budget_refused",
    "fallback_readmitted", "verification_failed", "run_concluded",
})
MAX_PROGRAM_TASKS = 20
_STORE_INITIALIZATION_LOCK = threading.RLock()
_INITIALIZED_DATABASES: dict[str, tuple[int, int]] = {}


SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    state TEXT NOT NULL CHECK (state IN ('pending', 'running', 'blocked', 'finished', 'cancelled')),
    spec_json TEXT NOT NULL,
    config_json TEXT NOT NULL,
    spec_digest TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id),
    step TEXT NOT NULL,
    number INTEGER NOT NULL CHECK (number > 0),
    state TEXT NOT NULL CHECK (state IN ('pending', 'running', 'completed', 'blocked', 'skipped', 'cancelled')),
    kind TEXT NOT NULL DEFAULT 'workflow_step',
    dependencies_json TEXT NOT NULL DEFAULT '[]',
    required INTEGER NOT NULL DEFAULT 1 CHECK (required IN (0, 1)),
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (run_id, step),
    UNIQUE (run_id, number)
);

CREATE TABLE IF NOT EXISTS attempts (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    number INTEGER NOT NULL CHECK (number > 0),
    state TEXT NOT NULL CHECK (state IN ('created', 'running', 'stopping', 'completed', 'failed', 'cancelled', 'interrupted')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (task_id, number)
);

CREATE UNIQUE INDEX IF NOT EXISTS one_active_attempt_per_task
ON attempts(task_id)
WHERE state IN ('created', 'running', 'stopping');

CREATE TABLE IF NOT EXISTS artifacts (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id),
    task_id TEXT REFERENCES tasks(id),
    attempt_id TEXT REFERENCES attempts(id),
    kind TEXT NOT NULL CHECK (kind IN ('source_snapshot', 'report', 'evidence')),
    location TEXT NOT NULL,
    metadata_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS verifications (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id),
    task_id TEXT REFERENCES tasks(id),
    attempt_id TEXT REFERENCES attempts(id),
    kind TEXT NOT NULL CHECK (kind IN ('command', 'review', 'policy')),
    verdict TEXT NOT NULL CHECK (verdict IN ('passed', 'failed', 'inconclusive')),
    details_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES runs(id),
    task_id TEXT REFERENCES tasks(id),
    attempt_id TEXT REFERENCES attempts(id),
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TRIGGER IF NOT EXISTS runs_spec_is_immutable
BEFORE UPDATE OF spec_json, spec_digest ON runs
WHEN NEW.spec_json IS NOT OLD.spec_json OR NEW.spec_digest IS NOT OLD.spec_digest
BEGIN
    SELECT RAISE(ABORT, 'run spec is immutable');
END;

CREATE TRIGGER IF NOT EXISTS events_cannot_be_updated
BEFORE UPDATE ON events
BEGIN
    SELECT RAISE(ABORT, 'events are append-only');
END;

CREATE TRIGGER IF NOT EXISTS events_cannot_be_deleted
BEFORE DELETE ON events
BEGIN
    SELECT RAISE(ABORT, 'events are append-only');
END;
"""


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _new_id() -> str:
    return str(uuid4())


def _json_dump(value: Mapping[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


class SQLiteStore:
    """Store local minimal, propriétaire de toutes les mutations d'état."""

    def __init__(self, database_path: str | Path, *, initialize: bool = True):
        self.database_path = str(Path(database_path).resolve())
        self.connection = sqlite3.connect(
            self.database_path, timeout=30, isolation_level=None
        )
        self.connection.row_factory = sqlite3.Row

        # Ces garanties doivent être réappliquées à chaque nouvelle connexion.
        self.connection.execute("PRAGMA busy_timeout = 30000")
        self.connection.execute("PRAGMA foreign_keys = ON")
        self.connection.execute("PRAGMA synchronous = FULL")
        if initialize:
            with _STORE_INITIALIZATION_LOCK:
                stat = Path(self.database_path).stat()
                identity = (stat.st_dev, stat.st_ino)
                if _INITIALIZED_DATABASES.get(self.database_path) != identity:
                    journal_mode = self.connection.execute(
                        "PRAGMA journal_mode"
                    ).fetchone()[0]
                    if str(journal_mode).casefold() != "wal":
                        self.connection.execute("PRAGMA journal_mode = WAL")
                    self.connection.executescript(SCHEMA)
                    self._migrate_tasks_for_programs()
                    self._migrate_v2_phase1()
                    self._migrate_v3_adaptive()
                    self._migrate_v4_mission_controls()
                    stat = Path(self.database_path).stat()
                    _INITIALIZED_DATABASES[self.database_path] = (
                        stat.st_dev, stat.st_ino
                    )

    def _migrate_v2_phase1(self) -> None:
        """Add durable lineage and immutable decision records to V1.4 stores."""
        with self._transaction():
            columns = {
                row["name"] for row in self.connection.execute("PRAGMA table_info(runs)")
            }
            for name in ("parent_run_id", "root_run_id", "parent_attempt_id"):
                if name not in columns:
                    self.connection.execute(f"ALTER TABLE runs ADD COLUMN {name} TEXT")
            self.connection.execute(
                "UPDATE runs SET root_run_id = id WHERE root_run_id IS NULL"
            )
            self.connection.execute(
                """CREATE TABLE IF NOT EXISTS decisions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL REFERENCES runs(id),
                    task_id TEXT REFERENCES tasks(id),
                    attempt_id TEXT REFERENCES attempts(id),
                    decision_type TEXT NOT NULL CHECK (decision_type IN (
                        'run_admitted', 'profile_selected', 'budget_reserved',
                        'budget_refused', 'fallback_readmitted',
                        'verification_failed', 'run_concluded'
                    )),
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )"""
            )
            for table in ("decisions", "artifacts", "verifications"):
                for action in ("UPDATE", "DELETE"):
                    self.connection.execute(
                        f"""CREATE TRIGGER IF NOT EXISTS {table}_no_{action.lower()}_v2
                        BEFORE {action} ON {table}
                        BEGIN SELECT RAISE(ABORT, '{table} is immutable'); END"""
                    )
            # Une mission durable : son plan est figé, sa progression bouge.
            self.connection.execute(
                """CREATE TABLE IF NOT EXISTS missions (
                    id TEXT PRIMARY KEY,
                    objective TEXT NOT NULL,
                    plan_json TEXT NOT NULL,
                    plan_digest TEXT NOT NULL,
                    state TEXT NOT NULL CHECK (state IN (
                        'pending', 'running', 'done', 'blocked',
                        'needs_approval', 'cancelled'
                    )),
                    outcome_json TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )"""
            )
            self.connection.execute(
                """CREATE TABLE IF NOT EXISTS mission_stages (
                    mission_id TEXT NOT NULL REFERENCES missions(id),
                    stage_id TEXT NOT NULL,
                    position INTEGER NOT NULL,
                    run_id TEXT,
                    state TEXT NOT NULL CHECK (state IN (
                        'pending', 'running', 'succeeded', 'failed', 'skipped'
                    )),
                    outcome_json TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (mission_id, stage_id)
                )"""
            )
            self.connection.execute(
                """CREATE TRIGGER IF NOT EXISTS missions_plan_immutable
                BEFORE UPDATE OF id, objective, plan_json, plan_digest, created_at
                ON missions
                WHEN NEW.id IS NOT OLD.id OR NEW.objective IS NOT OLD.objective
                  OR NEW.plan_json IS NOT OLD.plan_json
                  OR NEW.plan_digest IS NOT OLD.plan_digest
                  OR NEW.created_at IS NOT OLD.created_at
                BEGIN SELECT RAISE(ABORT, 'mission plan is immutable'); END"""
            )
            self.connection.execute(
                """CREATE TRIGGER IF NOT EXISTS mission_stages_identity_immutable
                BEFORE UPDATE OF mission_id, stage_id, position, created_at
                ON mission_stages
                WHEN NEW.mission_id IS NOT OLD.mission_id
                  OR NEW.stage_id IS NOT OLD.stage_id
                  OR NEW.position IS NOT OLD.position
                  OR NEW.created_at IS NOT OLD.created_at
                BEGIN SELECT RAISE(ABORT, 'mission stage identity is immutable'); END"""
            )
            self.connection.execute(
                """CREATE TRIGGER IF NOT EXISTS mission_stages_run_is_final
                BEFORE UPDATE OF run_id ON mission_stages
                WHEN OLD.run_id IS NOT NULL AND NEW.run_id IS NOT OLD.run_id
                BEGIN SELECT RAISE(ABORT, 'mission stage run is already bound'); END"""
            )
            self.connection.execute(
                """CREATE TRIGGER IF NOT EXISTS tasks_definition_immutable_v2
                BEFORE UPDATE OF run_id, step, number, kind, dependencies_json,
                                 required, metadata_json, created_at ON tasks
                WHEN NEW.run_id IS NOT OLD.run_id OR NEW.step IS NOT OLD.step
                  OR NEW.number IS NOT OLD.number OR NEW.kind IS NOT OLD.kind
                  OR NEW.dependencies_json IS NOT OLD.dependencies_json
                  OR NEW.required IS NOT OLD.required
                  OR NEW.metadata_json IS NOT OLD.metadata_json
                  OR NEW.created_at IS NOT OLD.created_at
                BEGIN SELECT RAISE(ABORT, 'task definition is immutable'); END"""
            )

    def _migrate_v3_adaptive(self) -> None:
        """Journal de stratégie : une décision prise ne se recalcule jamais.

        Une adaptation est écrite une fois, sous son rang dans la mission. Après
        un crash, la reprise relit la même décision au lieu d'en inventer une
        seconde : c'est la base de données qui garantit l'unicité, pas le
        moteur.
        """
        with self._transaction():
            self.connection.execute(
                """CREATE TABLE IF NOT EXISTS adaptive_decisions (
                    decision_id TEXT PRIMARY KEY,
                    mission_id TEXT NOT NULL REFERENCES missions(id),
                    sequence INTEGER NOT NULL,
                    run_id TEXT,
                    trigger TEXT NOT NULL,
                    selected_action TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE (mission_id, sequence)
                )"""
            )
            for action in ("UPDATE", "DELETE"):
                self.connection.execute(
                    f"""CREATE TRIGGER IF NOT EXISTS
                    adaptive_decisions_no_{action.lower()}
                    BEFORE {action} ON adaptive_decisions
                    BEGIN SELECT RAISE(ABORT,
                        'an adaptive decision is immutable'); END"""
                )

    def _migrate_v4_mission_controls(self) -> None:
        """Pause d'une mission : demandes et états en journal append-only (voir run_pause)."""
        with self._transaction():
            self.connection.execute(
                """CREATE TABLE IF NOT EXISTS mission_controls (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    mission_id TEXT NOT NULL REFERENCES missions(id),
                    event_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )"""
            )
            for action in ("UPDATE", "DELETE"):
                self.connection.execute(
                    f"""CREATE TRIGGER IF NOT EXISTS
                    mission_controls_no_{action.lower()}
                    BEFORE {action} ON mission_controls
                    BEGIN SELECT RAISE(ABORT,
                        'mission controls are append-only'); END"""
                )

    def append_mission_control(self, mission_id: str, event_type: str,
                               payload: Mapping[str, Any] | None = None) -> None:
        with self._transaction():
            self.connection.execute(
                "INSERT INTO mission_controls (mission_id, event_type, payload_json,"
                " created_at) VALUES (?,?,?,?)",
                (mission_id, event_type, _json_dump(dict(payload or {})), _utc_now()),
            )

    def list_mission_controls(self, mission_id: str) -> list[Event]:
        rows = self.connection.execute(
            "SELECT * FROM mission_controls WHERE mission_id = ? ORDER BY id", (mission_id,),
        ).fetchall()
        return [Event(row["id"], mission_id, None, None, row["event_type"],
                      json.loads(row["payload_json"]), row["created_at"]) for row in rows]

    def record_adaptive_decision(
        self,
        mission_id: str,
        sequence: int,
        trigger: str,
        selected_action: str,
        payload: Mapping[str, Any],
        *,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        """Écrit une décision, ou rend celle qui occupe déjà ce rang."""
        existing = self.get_adaptive_decision(mission_id, sequence)
        if existing is not None:
            return existing
        decision_id = _new_id()
        with self._transaction():
            self.connection.execute(
                """INSERT OR IGNORE INTO adaptive_decisions (
                    decision_id, mission_id, sequence, run_id, trigger,
                    selected_action, payload_json, created_at
                ) VALUES (?,?,?,?,?,?,?,?)""",
                (decision_id, mission_id, int(sequence), run_id, trigger,
                 selected_action, _json_dump(redact_sensitive(payload)), _utc_now()),
            )
        return self.get_adaptive_decision(mission_id, sequence)

    def get_adaptive_decision(self, mission_id: str,
                              sequence: int) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM adaptive_decisions WHERE mission_id = ? AND sequence = ?",
            (mission_id, int(sequence)),
        ).fetchone()
        return None if row is None else self._adaptive_row(row)

    def list_adaptive_decisions(self, mission_id: str) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            "SELECT * FROM adaptive_decisions WHERE mission_id = ? ORDER BY sequence",
            (mission_id,),
        ).fetchall()
        return [self._adaptive_row(row) for row in rows]

    @staticmethod
    def _adaptive_row(row: sqlite3.Row) -> dict[str, Any]:
        payload = json.loads(row["payload_json"])
        return {
            **payload,
            "decision_id": row["decision_id"], "mission_id": row["mission_id"],
            "sequence": row["sequence"], "run_id": row["run_id"],
            "trigger": row["trigger"], "selected_action": row["selected_action"],
            "created_at": row["created_at"],
        }

    def _migrate_tasks_for_programs(self) -> None:
        columns = {
            row["name"]
            for row in self.connection.execute("PRAGMA table_info(tasks)").fetchall()
        }
        if {"kind", "dependencies_json", "required", "metadata_json"}.issubset(columns):
            return

        # SQLite ne sait pas retirer un CHECK : la table historique est reconstruite
        # sans modifier les six tables ni perdre les références existantes.
        self.connection.execute("PRAGMA foreign_keys = OFF")
        try:
            self.connection.execute("BEGIN IMMEDIATE")
            self.connection.execute(
                """
                CREATE TABLE tasks_v2c (
                    id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL REFERENCES runs(id),
                    step TEXT NOT NULL,
                    number INTEGER NOT NULL CHECK (number > 0),
                    state TEXT NOT NULL CHECK (state IN (
                        'pending', 'running', 'completed', 'blocked', 'skipped', 'cancelled'
                    )),
                    kind TEXT NOT NULL DEFAULT 'workflow_step',
                    dependencies_json TEXT NOT NULL DEFAULT '[]',
                    required INTEGER NOT NULL DEFAULT 1 CHECK (required IN (0, 1)),
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (run_id, step),
                    UNIQUE (run_id, number)
                )
                """
            )
            self.connection.execute(
                """
                INSERT INTO tasks_v2c (
                    id, run_id, step, number, state, kind, dependencies_json,
                    required, metadata_json, created_at, updated_at
                )
                SELECT id, run_id, step, number, state, 'workflow_step', '[]',
                       1, '{}', created_at, updated_at
                FROM tasks
                """
            )
            self.connection.execute("DROP TABLE tasks")
            self.connection.execute("ALTER TABLE tasks_v2c RENAME TO tasks")
            self.connection.commit()
        except Exception:
            self.connection.rollback()
            raise
        finally:
            self.connection.execute("PRAGMA foreign_keys = ON")
        violations = self.connection.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise StoreError(f"foreign key violations after task migration: {violations}")

    def close(self) -> None:
        self.connection.close()

    def __enter__(self) -> SQLiteStore:
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        # BEGIN IMMEDIATE réserve rapidement l'écriture et évite les transactions longues.
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            yield
        except Exception:
            self.connection.rollback()
            raise
        else:
            self.connection.commit()

    def create_run(
        self,
        spec: Mapping[str, Any],
        config: Mapping[str, Any],
        *,
        run_id: str | None = None,
        root_run_id: str | None = None,
        parent_run_id: str | None = None,
        parent_attempt_id: str | None = None,
    ) -> Run:
        run_id = run_id or _new_id()
        timestamp = _utc_now()
        spec_json = _json_dump(spec)
        config_json = _json_dump(config)
        spec_digest = hashlib.sha256(spec_json.encode("utf-8")).hexdigest()

        # Le run et ses quatre tâches deviennent visibles dans une seule transaction.
        with self._transaction():
            self.connection.execute(
                """
                INSERT INTO runs (
                    id, state, spec_json, config_json, spec_digest, created_at,
                    updated_at, root_run_id, parent_run_id, parent_attempt_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    RunState.PENDING.value,
                    spec_json,
                    config_json,
                    spec_digest,
                    timestamp,
                    timestamp,
                    root_run_id or run_id,
                    parent_run_id,
                    parent_attempt_id,
                ),
            )
            for number, step in enumerate(TASK_SEQUENCE, start=1):
                self._insert_task(run_id, step, number, timestamp)

        return self.get_run(run_id)

    def create_program_run(
        self,
        spec: Mapping[str, Any],
        config: Mapping[str, Any],
        *,
        run_id: str | None = None,
        root_run_id: str | None = None,
        parent_run_id: str | None = None,
        parent_attempt_id: str | None = None,
    ) -> Run:
        raw_tasks = spec.get("tasks")
        normalized_tasks = self._validate_program_tasks(raw_tasks)
        frozen_spec = json.loads(_json_dump(spec))
        frozen_spec["workflow"] = "program.v2c"
        frozen_spec["tasks"] = normalized_tasks
        run_id = run_id or _new_id()
        timestamp = _utc_now()
        spec_json = _json_dump(frozen_spec)
        config_json = _json_dump(config)
        spec_digest = hashlib.sha256(spec_json.encode("utf-8")).hexdigest()
        with self._transaction():
            self.connection.execute(
                """
                INSERT INTO runs (
                    id, state, spec_json, config_json, spec_digest, created_at,
                    updated_at, root_run_id, parent_run_id, parent_attempt_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    RunState.PENDING.value,
                    spec_json,
                    config_json,
                    spec_digest,
                    timestamp,
                    timestamp,
                    root_run_id or run_id,
                    parent_run_id,
                    parent_attempt_id,
                ),
            )
            for number, task_spec in enumerate(normalized_tasks, start=1):
                metadata = {
                    key: value
                    for key, value in task_spec.items()
                    if key not in {"id", "kind", "depends_on", "required"}
                }
                self._insert_task(
                    run_id,
                    task_spec["id"],
                    number,
                    timestamp,
                    kind=task_spec["kind"],
                    dependencies=task_spec["depends_on"],
                    required=task_spec["required"],
                    metadata=metadata,
                )
        return self.get_run(run_id)

    @staticmethod
    def _validate_program_tasks(raw_tasks: object) -> list[dict[str, Any]]:
        if not isinstance(raw_tasks, list) or not raw_tasks:
            raise ProgramDefinitionError("program tasks must be a non-empty list")
        if len(raw_tasks) > MAX_PROGRAM_TASKS:
            raise ProgramDefinitionError(
                f"program exceeds the {MAX_PROGRAM_TASKS}-task V2C limit"
            )
        normalized: list[dict[str, Any]] = []
        identifiers: set[str] = set()
        for raw in raw_tasks:
            if not isinstance(raw, Mapping):
                raise ProgramDefinitionError("each program task must be an object")
            task_id = raw.get("id")
            kind = raw.get("kind")
            objective = raw.get("objective")
            dependencies = raw.get("depends_on", [])
            required = raw.get("required", True)
            if not isinstance(task_id, str) or not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9._-]*", task_id
            ):
                raise ProgramDefinitionError("program task id is invalid")
            if task_id in identifiers:
                raise ProgramDefinitionError(f"duplicate program task id: {task_id}")
            identifiers.add(task_id)
            if kind not in PROGRAM_TASK_KINDS:
                raise ProgramDefinitionError(f"unsupported program task kind: {kind}")
            if not isinstance(objective, str) or not objective.strip():
                raise ProgramDefinitionError(f"program task {task_id} has no objective")
            if not isinstance(dependencies, list) or not all(
                isinstance(item, str) for item in dependencies
            ):
                raise ProgramDefinitionError(
                    f"program task {task_id} dependencies must be a string list"
                )
            if len(set(dependencies)) != len(dependencies) or task_id in dependencies:
                raise ProgramDefinitionError(
                    f"program task {task_id} dependencies are invalid"
                )
            if not isinstance(required, bool):
                raise ProgramDefinitionError(
                    f"program task {task_id} required flag must be boolean"
                )
            normalized.append(
                {
                    **json.loads(_json_dump(raw)),
                    "id": task_id,
                    "kind": kind,
                    "objective": objective.strip(),
                    "depends_on": dependencies,
                    "required": required,
                }
            )

        for task_spec in normalized:
            missing = set(task_spec["depends_on"]) - identifiers
            if missing:
                raise ProgramDefinitionError(
                    f"program task {task_spec['id']} has missing dependencies: {sorted(missing)}"
                )

        dependencies_by_id = {
            task_spec["id"]: set(task_spec["depends_on"])
            for task_spec in normalized
        }
        remaining = set(identifiers)
        resolved: set[str] = set()
        while remaining:
            ready = {
                task_id
                for task_id in remaining
                if dependencies_by_id[task_id].issubset(resolved)
            }
            if not ready:
                raise ProgramDefinitionError("program dependency cycle detected")
            resolved.update(ready)
            remaining.difference_update(ready)
        return normalized

    def create_task(self, run_id: str, step: TaskStep | str, number: int) -> Task:
        timestamp = _utc_now()
        with self._transaction():
            task_id = self._insert_task(run_id, step, number, timestamp)
        return self.get_task(task_id)

    def _insert_task(
        self,
        run_id: str,
        step: TaskStep | str,
        number: int,
        timestamp: str,
        *,
        kind: str = "workflow_step",
        dependencies: Sequence[str] = (),
        required: bool = True,
        metadata: Mapping[str, Any] | None = None,
    ) -> str:
        task_id = _new_id()
        step_value = step.value if isinstance(step, TaskStep) else str(step)
        self.connection.execute(
            """
            INSERT INTO tasks (
                id, run_id, step, number, state, kind, dependencies_json,
                required, metadata_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                task_id,
                run_id,
                step_value,
                number,
                TaskState.PENDING.value,
                kind,
                json.dumps(list(dependencies), ensure_ascii=False, separators=(",", ":")),
                int(required),
                _json_dump(metadata or {}),
                timestamp,
                timestamp,
            ),
        )
        return task_id

    def create_attempt(self, task_id: str, number: int | None = None) -> Attempt:
        attempt_id = _new_id()
        timestamp = _utc_now()
        with self._transaction():
            task_row = self.connection.execute(
                "SELECT state FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            if task_row is None:
                raise RecordNotFoundError(f"task not found: {task_id}")
            if TaskState(task_row["state"]) in {
                TaskState.COMPLETED,
                TaskState.SKIPPED,
                TaskState.CANCELLED,
            }:
                raise TerminalTaskError(
                    f"cannot create attempt for terminal task {task_id}: "
                    f"{task_row['state']}"
                )

            if number is None:
                row = self.connection.execute(
                    "SELECT COALESCE(MAX(number), 0) + 1 AS next_number FROM attempts WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                number = row["next_number"]
            self.connection.execute(
                """
                INSERT INTO attempts (id, task_id, number, state, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    attempt_id,
                    task_id,
                    number,
                    AttemptState.CREATED.value,
                    timestamp,
                    timestamp,
                ),
            )
        return self.get_attempt(attempt_id)

    def set_run_state(self, run_id: str, state: RunState | str) -> Run:
        target = RunState(state)
        self._set_state("runs", run_id, target, RunState, RUN_TRANSITIONS)
        return self.get_run(run_id)

    def set_task_state(self, task_id: str, state: TaskState | str) -> Task:
        target = TaskState(state)
        self._set_state("tasks", task_id, target, TaskState, TASK_TRANSITIONS)
        return self.get_task(task_id)

    def set_attempt_state(self, attempt_id: str, state: AttemptState | str) -> Attempt:
        target = AttemptState(state)
        self._set_state(
            "attempts",
            attempt_id,
            target,
            AttemptState,
            ATTEMPT_TRANSITIONS,
        )
        return self.get_attempt(attempt_id)

    def _set_state(
        self,
        table: str,
        entity_id: str,
        target: Any,
        state_type: Any,
        transitions: Mapping[Any, set[Any]],
    ) -> None:
        with self._transaction():
            row = self.connection.execute(
                f"SELECT state FROM {table} WHERE id = ?",
                (entity_id,),
            ).fetchone()
            if row is None:
                raise RecordNotFoundError(f"{table[:-1]} not found: {entity_id}")

            current = state_type(row["state"])
            if target not in transitions[current]:
                raise InvalidTransitionError(
                    f"illegal {table[:-1]} transition: {current.value} -> {target.value}"
                )

            self.connection.execute(
                f"UPDATE {table} SET state = ?, updated_at = ? WHERE id = ?",
                (target.value, _utc_now(), entity_id),
            )

    def record_artifact(
        self,
        run_id: str,
        kind: ArtifactKind | str,
        location: str,
        *,
        task_id: str | None = None,
        attempt_id: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        require_authoritative_attempt: bool = False,
        policy_verdict: VerificationVerdict | str | None = None,
        policy_details: Mapping[str, Any] | None = None,
    ) -> Artifact:
        artifact_id = _new_id()
        kind = ArtifactKind(kind)
        timestamp = _utc_now()
        # Les rapports et preuves écrits par tous les parcours (y compris
        # routing) sont synchronisés avant leur référence transactionnelle.
        if kind in {ArtifactKind.EVIDENCE, ArtifactKind.REPORT} and Path(location).is_file():
            sync_canonical_file(location)
        with self._transaction():
            self._validate_relationships(run_id, task_id, attempt_id)
            normalized_metadata = dict(metadata or {})
            input_artifacts = normalized_metadata.get("input_artifacts", [])
            if not isinstance(input_artifacts, list) or any(
                not isinstance(item, Mapping) for item in input_artifacts
            ):
                raise RelationshipIntegrityError("Artifact input lineage must be a list")
            for identity in input_artifacts:
                input_id = identity.get("artifact_id")
                input_row = self.connection.execute(
                    "SELECT run_id, attempt_id, metadata_json FROM artifacts WHERE id = ?",
                    (input_id,),
                ).fetchone()
                if input_row is None or input_row["run_id"] != run_id:
                    raise RelationshipIntegrityError(
                        f"input Artifact {input_id} does not belong to run {run_id}"
                    )
                input_metadata = json.loads(input_row["metadata_json"])
                if (
                    identity.get("producer_attempt_id") != input_row["attempt_id"]
                    or identity.get("sha256") != input_metadata.get("sha256")
                ):
                    raise RelationshipIntegrityError(
                        f"input Artifact identity mismatch: {input_id}"
                    )
            verification_reference = normalized_metadata.get("verification_id")
            if kind is ArtifactKind.EVIDENCE and isinstance(
                verification_reference, str
            ):
                verification_row = self.connection.execute(
                    """
                    SELECT run_id, task_id, attempt_id FROM verifications WHERE id = ?
                    """,
                    (verification_reference,),
                ).fetchone()
                if (
                    verification_row is None
                    or verification_row["run_id"] != run_id
                    or verification_row["task_id"] != task_id
                    or verification_row["attempt_id"] != attempt_id
                ):
                    raise RelationshipIntegrityError(
                        "evidence does not belong to its Verification context"
                    )
            if require_authoritative_attempt or kind is ArtifactKind.SOURCE_SNAPSHOT:
                if task_id is None or attempt_id is None:
                    raise RelationshipIntegrityError(
                        "authoritative Artifact requires task_id and attempt_id"
                    )
                authoritative = self.connection.execute(
                    """
                    SELECT attempts.id, attempts.state
                    FROM attempts
                    WHERE attempts.task_id = ?
                    ORDER BY attempts.number DESC
                    LIMIT 1
                    """,
                    (task_id,),
                ).fetchone()
                cancelled = self.connection.execute(
                    """
                    SELECT 1 FROM events
                    WHERE run_id = ? AND event_type = 'run.cancel_requested'
                    LIMIT 1
                    """,
                    (run_id,),
                ).fetchone()
                if (
                    authoritative is None
                    or authoritative["id"] != attempt_id
                    or authoritative["state"] not in {"created", "running", "stopping"}
                    or cancelled is not None
                ):
                    raise RelationshipIntegrityError(
                        f"attempt {attempt_id} is not authoritative for canonical Artifact"
                    )
            if kind in {ArtifactKind.SOURCE_SNAPSHOT, ArtifactKind.EVIDENCE, ArtifactKind.REPORT} and not Path(location).is_file():
                raise RelationshipIntegrityError(f"Artifact file is missing: {location}")
            self.connection.execute(
                """
                INSERT INTO artifacts (
                    id, run_id, task_id, attempt_id, kind, location, metadata_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    artifact_id,
                    run_id,
                    task_id,
                    attempt_id,
                    kind.value,
                    location,
                    _json_dump(redact_sensitive(normalized_metadata)),
                    timestamp,
                ),
            )
            self.connection.execute(
                """
                INSERT INTO events (
                    run_id, task_id, attempt_id, event_type, payload_json, created_at
                ) VALUES (?, ?, ?, 'artifact.produced', ?, ?)
                """,
                (
                    run_id,
                    task_id,
                    attempt_id,
                    _json_dump({"artifact_id": artifact_id, "kind": kind.value}),
                    timestamp,
                ),
            )
            if policy_verdict is not None:
                policy_verification_id = _new_id()
                normalized_verdict = VerificationVerdict(policy_verdict)
                normalized_details = {
                    **dict(policy_details or {}),
                    "artifact_id": artifact_id,
                    "artifact_sha256": normalized_metadata.get("sha256"),
                    "producer_attempt_id": attempt_id,
                }
                self.connection.execute(
                    """
                    INSERT INTO verifications (
                        id, run_id, task_id, attempt_id, kind, verdict,
                        details_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        policy_verification_id,
                        run_id,
                        task_id,
                        attempt_id,
                        VerificationKind.POLICY.value,
                        normalized_verdict.value,
                        _json_dump(normalized_details),
                        timestamp,
                    ),
                )
                self.connection.execute(
                    """
                    INSERT INTO events (
                        run_id, task_id, attempt_id, event_type, payload_json, created_at
                    ) VALUES (?, ?, ?, 'verification.produced', ?, ?)
                    """,
                    (
                        run_id,
                        task_id,
                        attempt_id,
                        _json_dump(
                            {
                                "verification_id": policy_verification_id,
                                "kind": VerificationKind.POLICY.value,
                                "verdict": normalized_verdict.value,
                            }
                        ),
                        timestamp,
                    ),
                )
        return self.get_artifact(artifact_id)

    def record_verification(
        self,
        run_id: str,
        kind: VerificationKind | str,
        verdict: VerificationVerdict | str,
        *,
        task_id: str | None = None,
        attempt_id: str | None = None,
        details: Mapping[str, Any] | None = None,
        require_authoritative_attempt: bool = False,
    ) -> Verification:
        verification_id = _new_id()
        kind = VerificationKind(kind)
        verdict = VerificationVerdict(verdict)
        timestamp = _utc_now()
        verification_details = dict(details or {})
        with self._transaction():
            self._validate_relationships(run_id, task_id, attempt_id)
            if require_authoritative_attempt:
                if task_id is None or attempt_id is None:
                    raise RelationshipIntegrityError(
                        "authoritative Verification requires task_id and attempt_id"
                    )
                latest = self.connection.execute(
                    """
                    SELECT id FROM attempts
                    WHERE task_id = ? ORDER BY number DESC LIMIT 1
                    """,
                    (task_id,),
                ).fetchone()
                cancelled = self.connection.execute(
                    """
                    SELECT 1 FROM events
                    WHERE run_id = ? AND event_type = 'run.cancel_requested'
                    LIMIT 1
                    """,
                    (run_id,),
                ).fetchone()
                if latest is None or latest["id"] != attempt_id or cancelled is not None:
                    raise RelationshipIntegrityError(
                        f"attempt {attempt_id} is not authoritative for Verification"
                    )
            referenced_ids = []
            for key in ("artifact_id", "report_artifact_id", "candidate_artifact_id"):
                value = verification_details.get(key)
                if isinstance(value, str):
                    referenced_ids.append(value)
            evidence_refs = verification_details.get("evidence_refs", [])
            if isinstance(evidence_refs, list):
                referenced_ids.extend(
                    value for value in evidence_refs if isinstance(value, str)
                )
            for artifact_id in referenced_ids:
                artifact_row = self.connection.execute(
                    "SELECT run_id, attempt_id, metadata_json FROM artifacts WHERE id = ?",
                    (artifact_id,),
                ).fetchone()
                if artifact_row is None or artifact_row["run_id"] != run_id:
                    raise RelationshipIntegrityError(
                        f"verification Artifact {artifact_id} does not belong to run {run_id}"
                    )
                if artifact_id == verification_details.get("artifact_id"):
                    artifact_metadata = json.loads(artifact_row["metadata_json"])
                    expected_sha = verification_details.get("artifact_sha256")
                    if (
                        expected_sha is not None
                        and expected_sha != artifact_metadata.get("sha256")
                    ):
                        raise RelationshipIntegrityError(
                            "verification Artifact digest does not match stored Artifact"
                        )
                    producer = verification_details.get("producer_attempt_id")
                    if producer is not None and producer != artifact_row["attempt_id"]:
                        raise RelationshipIntegrityError(
                            "verification producer Attempt does not match Artifact"
                        )
                if artifact_id == verification_details.get("candidate_artifact_id"):
                    artifact_metadata = json.loads(artifact_row["metadata_json"])
                    if verification_details.get(
                        "candidate_artifact_sha256"
                    ) != artifact_metadata.get("sha256"):
                        raise RelationshipIntegrityError(
                            "review candidate digest does not match stored Artifact"
                        )
            self.connection.execute(
                """
                INSERT INTO verifications (
                    id, run_id, task_id, attempt_id, kind, verdict, details_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    verification_id,
                    run_id,
                    task_id,
                    attempt_id,
                    kind.value,
                    verdict.value,
                    _json_dump(redact_sensitive(verification_details)),
                    timestamp,
                ),
            )
            self.connection.execute(
                """
                INSERT INTO events (
                    run_id, task_id, attempt_id, event_type, payload_json, created_at
                ) VALUES (?, ?, ?, 'verification.produced', ?, ?)
                """,
                (
                    run_id,
                    task_id,
                    attempt_id,
                    _json_dump(
                        {
                            "verification_id": verification_id,
                            "kind": kind.value,
                            "verdict": verdict.value,
                        }
                    ),
                    timestamp,
                ),
            )
        return self.get_verification(verification_id)

    def append_event(
        self,
        run_id: str,
        event_type: str,
        payload: Mapping[str, Any],
        *,
        task_id: str | None = None,
        attempt_id: str | None = None,
    ) -> Event:
        timestamp = _utc_now()
        with self._transaction():
            self._validate_relationships(run_id, task_id, attempt_id)
            cursor = self.connection.execute(
                """
                INSERT INTO events (
                    run_id, task_id, attempt_id, event_type, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    task_id,
                    attempt_id,
                    event_type,
                    _json_dump(redact_sensitive(payload)),
                    timestamp,
                ),
            )
            event_id = cursor.lastrowid
        return self.get_event(event_id)

    def record_decision(
        self,
        run_id: str,
        decision_type: str,
        payload: Mapping[str, Any],
        *,
        task_id: str | None = None,
        attempt_id: str | None = None,
    ) -> int:
        """Write one core decision; the database forbids later mutation."""
        if decision_type not in DECISION_TYPES:
            raise StoreError(f"unsupported decision type: {decision_type}")
        with self._transaction():
            self._validate_relationships(run_id, task_id, attempt_id)
            cursor = self.connection.execute(
                """INSERT INTO decisions
                   (run_id, task_id, attempt_id, decision_type, payload_json, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (run_id, task_id, attempt_id, decision_type,
                 _json_dump(redact_sensitive(payload)), _utc_now()),
            )
            return int(cursor.lastrowid)

    def create_mission(self, mission_id: str, objective: str,
                       plan: Mapping[str, Any], plan_digest: str,
                       stages: Sequence[str]) -> None:
        """Enregistre une mission et fige son plan; la progression reste mutable."""
        with self._transaction():
            now = _utc_now()
            self.connection.execute(
                """INSERT INTO missions
                   (id, objective, plan_json, plan_digest, state, outcome_json,
                    created_at, updated_at)
                   VALUES (?, ?, ?, ?, 'pending', NULL, ?, ?)""",
                (mission_id, objective, _json_dump(plan), plan_digest, now, now),
            )
            for position, stage_id in enumerate(stages):
                self.connection.execute(
                    """INSERT INTO mission_stages
                       (mission_id, stage_id, position, run_id, state, outcome_json,
                        created_at, updated_at)
                       VALUES (?, ?, ?, NULL, 'pending', NULL, ?, ?)""",
                    (mission_id, stage_id, position, now, now),
                )

    def get_mission(self, mission_id: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM missions WHERE id = ?", (mission_id,)
        ).fetchone()
        if row is None:
            return None
        mission = dict(row)
        mission["plan"] = json.loads(mission["plan_json"])
        mission["outcome"] = (
            json.loads(mission["outcome_json"]) if mission["outcome_json"] else None
        )
        mission["stages"] = self.list_mission_stages(mission_id)
        return mission

    def list_missions(self) -> list[dict[str, Any]]:
        return [
            dict(row) for row in self.connection.execute(
                "SELECT id, objective, state, created_at, updated_at FROM missions"
                " ORDER BY created_at"
            )
        ]

    def list_mission_stages(self, mission_id: str) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            "SELECT * FROM mission_stages WHERE mission_id = ? ORDER BY position",
            (mission_id,),
        ).fetchall()
        stages = []
        for row in rows:
            stage = dict(row)
            stage["outcome"] = (
                json.loads(stage["outcome_json"]) if stage["outcome_json"] else None
            )
            stages.append(stage)
        return stages

    def set_mission_state(self, mission_id: str, state: str,
                          outcome: Mapping[str, Any] | None = None) -> None:
        with self._transaction():
            self.connection.execute(
                "UPDATE missions SET state = ?, outcome_json = ?, updated_at = ?"
                " WHERE id = ?",
                (state, _json_dump(outcome) if outcome is not None else None,
                 _utc_now(), mission_id),
            )

    def bind_mission_stage_run(self, mission_id: str, stage_id: str,
                               run_id: str) -> None:
        """Lie une étape à son run. Un run déjà lié ne peut pas être remplacé :
        une reprise reprend le run existant au lieu de rejouer l'action."""
        with self._transaction():
            self.connection.execute(
                "UPDATE mission_stages SET run_id = ?, state = 'running',"
                " updated_at = ? WHERE mission_id = ? AND stage_id = ?",
                (run_id, _utc_now(), mission_id, stage_id),
            )

    def set_mission_stage_state(self, mission_id: str, stage_id: str, state: str,
                                outcome: Mapping[str, Any] | None = None) -> None:
        with self._transaction():
            self.connection.execute(
                "UPDATE mission_stages SET state = ?, outcome_json = ?, updated_at = ?"
                " WHERE mission_id = ? AND stage_id = ?",
                (state, _json_dump(outcome) if outcome is not None else None,
                 _utc_now(), mission_id, stage_id),
            )

    def list_decisions(self, run_id: str) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            "SELECT * FROM decisions WHERE run_id = ? ORDER BY id", (run_id,)
        ).fetchall()
        return [{**dict(row), "payload": json.loads(row["payload_json"])} for row in rows]

    def _validate_relationships(
        self,
        run_id: str,
        task_id: str | None,
        attempt_id: str | None,
    ) -> None:
        run_row = self.connection.execute(
            "SELECT id FROM runs WHERE id = ?",
            (run_id,),
        ).fetchone()
        if run_row is None:
            raise RecordNotFoundError(f"run not found: {run_id}")

        if task_id is not None:
            task_row = self.connection.execute(
                "SELECT run_id FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            if task_row is None:
                raise RecordNotFoundError(f"task not found: {task_id}")
            if task_row["run_id"] != run_id:
                raise RelationshipIntegrityError(
                    f"task {task_id} does not belong to run {run_id}"
                )

        if attempt_id is not None:
            attempt_row = self.connection.execute(
                """
                SELECT attempts.task_id, tasks.run_id
                FROM attempts
                JOIN tasks ON tasks.id = attempts.task_id
                WHERE attempts.id = ?
                """,
                (attempt_id,),
            ).fetchone()
            if attempt_row is None:
                raise RecordNotFoundError(f"attempt not found: {attempt_id}")
            if attempt_row["run_id"] != run_id:
                raise RelationshipIntegrityError(
                    f"attempt {attempt_id} does not belong to run {run_id}"
                )
            if task_id is not None and attempt_row["task_id"] != task_id:
                raise RelationshipIntegrityError(
                    f"attempt {attempt_id} does not belong to task {task_id}"
                )

    def get_run(self, run_id: str) -> Run:
        row = self._get_row("runs", run_id)
        return self._run_from_row(row)

    def get_task(self, task_id: str) -> Task:
        return self._task_from_row(self._get_row("tasks", task_id))

    def get_attempt(self, attempt_id: str) -> Attempt:
        return self._attempt_from_row(self._get_row("attempts", attempt_id))

    def get_artifact(self, artifact_id: str) -> Artifact:
        return self._artifact_from_row(self._get_row("artifacts", artifact_id))

    def get_verification(self, verification_id: str) -> Verification:
        return self._verification_from_row(
            self._get_row("verifications", verification_id)
        )

    def get_event(self, event_id: int) -> Event:
        return self._event_from_row(self._get_row("events", event_id))

    def list_tasks(self, run_id: str) -> list[Task]:
        rows = self.connection.execute(
            "SELECT * FROM tasks WHERE run_id = ? ORDER BY number",
            (run_id,),
        ).fetchall()
        return [self._task_from_row(row) for row in rows]

    def list_attempts(self, task_id: str) -> list[Attempt]:
        rows = self.connection.execute(
            "SELECT * FROM attempts WHERE task_id = ? ORDER BY number",
            (task_id,),
        ).fetchall()
        return [self._attempt_from_row(row) for row in rows]

    def list_active_attempts(self, run_id: str) -> list[Attempt]:
        rows = self.connection.execute(
            """
            SELECT attempts.*
            FROM attempts
            JOIN tasks ON tasks.id = attempts.task_id
            WHERE tasks.run_id = ? AND attempts.state IN ('created', 'running', 'stopping')
            ORDER BY tasks.number, attempts.number
            """,
            (run_id,),
        ).fetchall()
        return [self._attempt_from_row(row) for row in rows]

    def get_latest_attempt(self, task_id: str) -> Attempt | None:
        row = self.connection.execute(
            "SELECT * FROM attempts WHERE task_id = ? ORDER BY number DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        return self._attempt_from_row(row) if row is not None else None

    def get_task_by_step(self, run_id: str, step: TaskStep | str) -> Task:
        step_value = step.value if isinstance(step, TaskStep) else str(step)
        row = self.connection.execute(
            "SELECT * FROM tasks WHERE run_id = ? AND step = ?",
            (run_id, step_value),
        ).fetchone()
        if row is None:
            raise RecordNotFoundError(f"task not found for run {run_id}: {step}")
        return self._task_from_row(row)

    def list_artifacts(self, run_id: str) -> list[Artifact]:
        rows = self.connection.execute(
            "SELECT * FROM artifacts WHERE run_id = ? ORDER BY created_at, rowid",
            (run_id,),
        ).fetchall()
        return [self._artifact_from_row(row) for row in rows]

    def list_verifications(self, run_id: str) -> list[Verification]:
        rows = self.connection.execute(
            "SELECT * FROM verifications WHERE run_id = ? ORDER BY created_at, rowid",
            (run_id,),
        ).fetchall()
        return [self._verification_from_row(row) for row in rows]

    def list_events(self, run_id: str) -> list[Event]:
        rows = self.connection.execute(
            "SELECT * FROM events WHERE run_id = ? ORDER BY id",
            (run_id,),
        ).fetchall()
        return [self._event_from_row(row) for row in rows]

    def list_events_since(
        self,
        run_id: str,
        cursor: int = 0,
        *,
        limit: int = 100,
    ) -> list[Event]:
        if cursor < 0 or not 1 <= limit <= 1000:
            raise StoreError("invalid event cursor or limit")
        rows = self.connection.execute(
            """
            SELECT * FROM events
            WHERE run_id = ? AND id > ?
            ORDER BY id
            LIMIT ?
            """,
            (run_id, cursor, limit),
        ).fetchall()
        return [self._event_from_row(row) for row in rows]

    def has_event(self, run_id: str, event_type: str) -> bool:
        row = self.connection.execute(
            "SELECT 1 FROM events WHERE run_id = ? AND event_type = ? LIMIT 1",
            (run_id, event_type),
        ).fetchone()
        return row is not None

    def get_run_snapshot(self, run_id: str) -> dict[str, Any]:
        tasks = self.list_tasks(run_id)
        return {
            "run": self.get_run(run_id),
            "tasks": tasks,
            "attempts": {
                task.id: self.list_attempts(task.id)
                for task in tasks
            },
        }

    def _get_row(self, table: str, entity_id: str | int) -> sqlite3.Row:
        row = self.connection.execute(
            f"SELECT * FROM {table} WHERE id = ?",
            (entity_id,),
        ).fetchone()
        if row is None:
            raise RecordNotFoundError(f"{table[:-1]} not found: {entity_id}")
        return row

    @staticmethod
    def _run_from_row(row: sqlite3.Row) -> Run:
        return Run(
            id=row["id"],
            state=RunState(row["state"]),
            spec=json.loads(row["spec_json"]),
            config=json.loads(row["config_json"]),
            spec_digest=row["spec_digest"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _task_from_row(row: sqlite3.Row) -> Task:
        raw_step = row["step"]
        try:
            step: TaskStep | str = TaskStep(raw_step)
        except ValueError:
            step = raw_step
        keys = set(row.keys())
        return Task(
            id=row["id"],
            run_id=row["run_id"],
            step=step,
            number=row["number"],
            state=TaskState(row["state"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            kind=row["kind"] if "kind" in keys else "workflow_step",
            dependencies=tuple(
                json.loads(row["dependencies_json"])
                if "dependencies_json" in keys
                else []
            ),
            required=bool(row["required"]) if "required" in keys else True,
            metadata=(
                json.loads(row["metadata_json"])
                if "metadata_json" in keys
                else {}
            ),
        )

    @staticmethod
    def _attempt_from_row(row: sqlite3.Row) -> Attempt:
        return Attempt(
            id=row["id"],
            task_id=row["task_id"],
            number=row["number"],
            state=AttemptState(row["state"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _artifact_from_row(row: sqlite3.Row) -> Artifact:
        return Artifact(
            id=row["id"],
            run_id=row["run_id"],
            task_id=row["task_id"],
            attempt_id=row["attempt_id"],
            kind=ArtifactKind(row["kind"]),
            location=row["location"],
            metadata=json.loads(row["metadata_json"]),
            created_at=row["created_at"],
        )

    @staticmethod
    def _verification_from_row(row: sqlite3.Row) -> Verification:
        return Verification(
            id=row["id"],
            run_id=row["run_id"],
            task_id=row["task_id"],
            attempt_id=row["attempt_id"],
            kind=VerificationKind(row["kind"]),
            verdict=VerificationVerdict(row["verdict"]),
            details=json.loads(row["details_json"]),
            created_at=row["created_at"],
        )

    @staticmethod
    def _event_from_row(row: sqlite3.Row) -> Event:
        return Event(
            id=row["id"],
            run_id=row["run_id"],
            task_id=row["task_id"],
            attempt_id=row["attempt_id"],
            event_type=row["event_type"],
            payload=json.loads(row["payload_json"]),
            created_at=row["created_at"],
        )
