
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
