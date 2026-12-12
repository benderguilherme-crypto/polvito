"""Contrats de données minimaux du Potato Runtime V1."""

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class RunState(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    BLOCKED = "blocked"
    FINISHED = "finished"
    CANCELLED = "cancelled"


class TaskState(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    BLOCKED = "blocked"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"


class AttemptState(StrEnum):
    CREATED = "created"
    RUNNING = "running"
    STOPPING = "stopping"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"


class TaskStep(StrEnum):
    REPRODUCE = "reproduce"
    IMPLEMENT = "implement"
    CHECK = "check"
    REVIEW = "review"


class ArtifactKind(StrEnum):
    SOURCE_SNAPSHOT = "source_snapshot"
    REPORT = "report"
    EVIDENCE = "evidence"


class VerificationKind(StrEnum):
    COMMAND = "command"
    REVIEW = "review"
    POLICY = "policy"


class VerificationVerdict(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    INCONCLUSIVE = "inconclusive"


@dataclass(frozen=True)
class Run:
    id: str
    state: RunState
    spec: dict[str, Any]
    config: dict[str, Any]
    spec_digest: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class Task:
    id: str
    run_id: str
    step: TaskStep | str
    number: int
    state: TaskState
    created_at: str
    updated_at: str
    kind: str = "workflow_step"
    dependencies: tuple[str, ...] = ()
    required: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Attempt:
    id: str
    task_id: str
    number: int
    state: AttemptState
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class Artifact:
    id: str
    run_id: str
    task_id: str | None
    attempt_id: str | None
    kind: ArtifactKind
    location: str
    metadata: dict[str, Any]
    created_at: str


@dataclass(frozen=True)
class Verification:
    id: str
    run_id: str
    task_id: str | None
    attempt_id: str | None
    kind: VerificationKind
    verdict: VerificationVerdict
    details: dict[str, Any]
    created_at: str


@dataclass(frozen=True)
class Event:
    id: int
    run_id: str
    task_id: str | None
    attempt_id: str | None
    event_type: str
    payload: dict[str, Any]
    created_at: str
