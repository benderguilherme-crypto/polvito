"""Session Potato : une conversation durable, locale, liée à un workspace.

Les tables vivent dans le même ``runtime.db`` que les runs, sans les toucher :
la session ne fait que relier des runs existants (lignée de session) et garder
un transcript minimal. Le transcript est expurgé et borné ; il n'est jamais une
source de vérité, seulement le contexte le moins autoritaire d'une réponse.

La lignée de session (`potato_session_runs.parent_run_id`) est distincte de
`runs.parent_run_id`, réservé aux sous-runs internes d'un même programme : un
follow-up est un nouveau programme, avec son propre budget et sa propre racine.
"""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from redaction import redact_sensitive

MAX_TURN_CHARS = 4000
MAX_POINTS = 20
REDACTED = "[REDACTED]"

SCHEMA = """
CREATE TABLE IF NOT EXISTS potato_sessions (
    id TEXT PRIMARY KEY,
    workspace TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    pool_json TEXT NOT NULL DEFAULT '[]',
    pool_source TEXT,
    last_run_id TEXT,
    pending_json TEXT,
    points_json TEXT NOT NULL DEFAULT '[]',
    exited_at TEXT,
    owner_json TEXT
);
CREATE INDEX IF NOT EXISTS potato_sessions_by_workspace
ON potato_sessions(workspace, updated_at);
CREATE TABLE IF NOT EXISTS potato_session_runs (
    launch_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES potato_sessions(id),
    run_id TEXT UNIQUE,
    parent_run_id TEXT,
    user_message TEXT NOT NULL,
    request TEXT NOT NULL,
    methodology TEXT,
    launched_at TEXT NOT NULL,
    outcome TEXT
);
CREATE TABLE IF NOT EXISTS potato_session_turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES potato_sessions(id),
    role TEXT NOT NULL CHECK (role IN ('user', 'potato')),
    intent TEXT NOT NULL,
    text TEXT NOT NULL,
    run_id TEXT,
    created_at TEXT NOT NULL
);
"""

# Formes connues de secrets écrits en clair dans un message. Une valeur
# d'environnement sensible est déjà couverte par `redact_sensitive`.
_SECRET_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)",
               re.S),
    re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
)
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)\b(password|passwd|mot de passe|secret|token|api[_ -]?key|access[_ -]?key)"
    r"(\s*[:=]\s*)(\S+)"
)


def scrub(text: str, limit: int | None = MAX_TURN_CHARS) -> str:
    """Texte sans secret reconnaissable ; borné à ``limit`` (None : non borné)."""

    cleaned = str(redact_sensitive(str(text)))
    for pattern in _SECRET_PATTERNS:
        cleaned = pattern.sub(REDACTED, cleaned)
    cleaned = _SECRET_ASSIGNMENT.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", cleaned)
    return cleaned if limit is None else cleaned[:limit]


def contains_secret(text: str) -> bool:
    return scrub(text, None) != str(text)


def _scrub_values(value: Any) -> Any:
    """Expurge chaque chaîne avant l'encodage : le JSON reste toujours valide."""

    if isinstance(value, str):
        return scrub(value, None)  # jamais tronqué : c'est le texte confirmé par l'opérateur
    if isinstance(value, dict):
        return {key: _scrub_values(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub_values(item) for item in value]
    return value


def _loads(raw: str | None, default: Any) -> Any:
    """Un état illisible n'empêche jamais d'ouvrir la session : il est ignoré."""

    if not raw:
        return default
    try:
        return json.loads(raw)
    except ValueError:
        return default


def _now() -> str:
    # Même format que `store._utc_now` : les comparaisons avec runs.created_at restent justes.
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class Session:
    id: str
    workspace: str
    created_at: str
    updated_at: str
    pool: tuple[str, ...]
    pool_source: str | None
    last_run_id: str | None
    pending: dict[str, Any] | None
    points: tuple[str, ...]
    exited_at: str | None
    owner: dict[str, Any] | None = None
    interview: dict[str, Any] | None = None
    # Lectures que l'utilisateur a autorisées d'avance pour cette conversation
    # ({"granted", "remaining", "source"}) ; une écriture n'en profite jamais.
    read_allowance: dict[str, Any] | None = None
    # Options retenues dans la conversation, de la plus ancienne à la plus récente :
    # une seule « active » ; une option remplacée ne s'applique plus.
    decisions: tuple[dict[str, Any], ...] = ()
    # Options numérotées de la dernière consultation, à part des points d'une réponse :
    # « faisons la 2 » ne vise jamais une question ouverte ni un fichier listé.
    options: tuple[str, ...] = ()
    thread: dict[str, Any] | None = None  # objectif, contraintes, objections de la conversation
    # Plafond d'appels donné par l'utilisateur ({"limit", "own", "runs"}) : connexions,
    # modèles, commandes ; compté par le governor pour les runs, ici pour la session.
    call_budget: dict[str, Any] | None = None


@dataclass(frozen=True)
class SessionRun:
    launch_id: str
    session_id: str
    run_id: str | None
    parent_run_id: str | None
    user_message: str
    request: str
    methodology: str | None
    launched_at: str
    outcome: str | None


class SessionStore:
    """Accès aux tables de session ; une connexion courte par instance."""

    def __init__(self, database_path: str | Path):
        path = Path(database_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.database_path = path
        self.connection = sqlite3.connect(str(path), timeout=30, isolation_level=None)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA busy_timeout = 30000")
        self.connection.execute("PRAGMA foreign_keys = ON")
        self.connection.executescript(SCHEMA)
        columns = {row[1] for row in self.connection.execute(
            "PRAGMA table_info(potato_sessions)")}
        if "owner_json" not in columns:  # session créée avant le verrou de propriétaire
            self.connection.execute("ALTER TABLE potato_sessions ADD COLUMN owner_json TEXT")
        if "interview_json" not in columns:  # session créée avant l'entretien facultatif
            self.connection.execute("ALTER TABLE potato_sessions ADD COLUMN interview_json TEXT")
        for column in ("read_allowance_json", "decisions_json", "options_json",
                       "thread_json", "call_budget_json"):  # conversation (28 oct.)
            if column not in columns:
                self.connection.execute(f"ALTER TABLE potato_sessions ADD COLUMN {column} TEXT")

    def close(self) -> None:
        self.connection.close()

    def __enter__(self) -> "SessionStore":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    # --- sessions -----------------------------------------------------------------

    def create(self, workspace: str | Path) -> Session:
        session_id = str(uuid.uuid4())
        now = _now()
        self.connection.execute(
            "INSERT INTO potato_sessions (id, workspace, created_at, updated_at) "
            "VALUES (?, ?, ?, ?)",
            (session_id, str(Path(workspace).resolve()), now, now),
        )
        return self.get(session_id)

    def get(self, session_id: str) -> Session:
        row = self.connection.execute(
            "SELECT * FROM potato_sessions WHERE id = ?", (session_id,)
        ).fetchone()
        if row is None:
            raise KeyError(session_id)
        return Session(
            id=row["id"], workspace=row["workspace"], created_at=row["created_at"],
            updated_at=row["updated_at"], pool=tuple(_loads(row["pool_json"], [])),
            pool_source=row["pool_source"], last_run_id=row["last_run_id"],
            pending=_loads(row["pending_json"], None),
            points=tuple(_loads(row["points_json"], [])), exited_at=row["exited_at"],
            owner=_loads(row["owner_json"], None),
            interview=_loads(row["interview_json"], None),
            read_allowance=_loads(row["read_allowance_json"], None),
            decisions=tuple(_loads(row["decisions_json"], [])),
            options=tuple(_loads(row["options_json"], [])),
            thread=_loads(row["thread_json"], None),
            call_budget=_loads(row["call_budget_json"], None),
        )

    def latest_for(self, workspace: str | Path) -> Session | None:
        row = self.connection.execute(
            "SELECT id FROM potato_sessions WHERE workspace = ? "
            "ORDER BY updated_at DESC, rowid DESC LIMIT 1",
            (str(Path(workspace).resolve()),),
        ).fetchone()
        return self.get(row["id"]) if row else None

    def _update(self, session_id: str, column: str, value: Any) -> None:
        # Colonnes fixes, jamais issues d'une entrée utilisateur.
        assert column in {"pool_json", "pool_source", "last_run_id", "pending_json",
                          "points_json", "exited_at", "owner_json", "interview_json",
                          "read_allowance_json", "decisions_json", "options_json",
                          "thread_json", "call_budget_json"}
        self.connection.execute(
            f"UPDATE potato_sessions SET {column} = ?, updated_at = ? WHERE id = ?",
            (value, _now(), session_id),
        )

    def set_pool(self, session_id: str, pool: Sequence[str], source: str) -> None:
        self.connection.execute(
            "UPDATE potato_sessions SET pool_json = ?, pool_source = ?, updated_at = ? "
            "WHERE id = ?",
            (json.dumps(list(pool)), source, _now(), session_id),
        )

    def set_last_run(self, session_id: str, run_id: str) -> None:
        self._update(session_id, "last_run_id", run_id)

    def set_pending(self, session_id: str, pending: dict[str, Any] | None) -> None:
        self._update(session_id, "pending_json",
                     json.dumps(_scrub_values(pending), ensure_ascii=False) if pending else None)

    def set_read_allowance(self, session_id: str, allowance: dict[str, Any] | None) -> None:
        self._update(session_id, "read_allowance_json",
                     json.dumps(allowance, ensure_ascii=False) if allowance else None)

    def set_call_budget(self, session_id: str, budget: dict[str, Any] | None) -> None:
        self._update(session_id, "call_budget_json",
                     json.dumps(budget, ensure_ascii=False) if budget else None)

    def set_options(self, session_id: str, options: Sequence[str]) -> None:
        self._update(session_id, "options_json",
                     json.dumps(_scrub_values(list(options)[:MAX_POINTS]), ensure_ascii=False))

    def set_thread(self, session_id: str, thread: dict[str, Any] | None) -> None:
        self._update(session_id, "thread_json",
                     json.dumps(_scrub_values(thread), ensure_ascii=False) if thread else None)

    def set_decisions(self, session_id: str, decisions: Sequence[dict[str, Any]]) -> None:
        self._update(session_id, "decisions_json",
                     json.dumps(_scrub_values(list(decisions)), ensure_ascii=False))

    def set_interview(self, session_id: str, state: dict[str, Any] | None) -> None:
        """Entretien facultatif (session_interview) : gardé à la fermeture, repris par /entretien."""

        self._update(session_id, "interview_json",
                     json.dumps(_scrub_values(state), ensure_ascii=False) if state else None)

    def interview_answers(self, workspace: str | Path, *,
                          exclude: str | None = None) -> dict[str, dict[str, str]]:
        """Réponses déjà données aux entretiens de ce workspace (la plus récente gagne)."""

        rows = self.connection.execute(
            "SELECT id, interview_json FROM potato_sessions WHERE workspace = ? "
            "AND interview_json IS NOT NULL ORDER BY updated_at, rowid",
            (str(Path(workspace).resolve()),)).fetchall()
        answers: dict[str, dict[str, str]] = {}
        for row in rows:
            if row["id"] == exclude:
                continue
            for qid, item in (_loads(row["interview_json"], {}).get("answers") or {}).items():
                if isinstance(item, dict) and item.get("answer"):
                    answers[str(qid)] = {"answer": str(item["answer"])}
        return answers

    def set_points(self, session_id: str, points: Sequence[str]) -> None:
        self._update(session_id, "points_json",
                     json.dumps([scrub(item) for item in list(points)[:MAX_POINTS]],
                                ensure_ascii=False))

    def mark_exited(self, session_id: str) -> None:
        self._update(session_id, "exited_at", _now())
        self._update(session_id, "owner_json", None)

    def claim(self, session_id: str, owner: dict[str, Any]) -> None:
        """Ce processus devient le seul terminal attaché à la session."""

        self._update(session_id, "exited_at", None)
        self._update(session_id, "owner_json", json.dumps(owner))

    # --- transcript ----------------------------------------------------------------

    def add_turn(self, session_id: str, role: str, intent: str, text: str,
                 run_id: str | None = None) -> None:
        self.connection.execute(
            "INSERT INTO potato_session_turns (session_id, role, intent, text, run_id, "
            "created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (session_id, role, intent, scrub(text), run_id, _now()),
        )
        self.connection.execute("UPDATE potato_sessions SET updated_at = ? WHERE id = ?",
                                (_now(), session_id))

    def recent_turns(self, session_id: str, limit: int = 12) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            "SELECT role, intent, text, run_id, created_at FROM potato_session_turns "
            "WHERE session_id = ? ORDER BY id DESC LIMIT ?",
            (session_id, limit),
        ).fetchall()
        return [dict(row) for row in reversed(rows)]

    # --- lignée des runs ---------------------------------------------------------

    def record_launch(self, session_id: str, *, parent_run_id: str | None,
                      user_message: str, request: str, methodology: str | None) -> str:
        """Écrit avant le lancement : un crash pendant le run laisse une trace reliable."""

        launch_id = str(uuid.uuid4())
        self.connection.execute(
            "INSERT INTO potato_session_runs (launch_id, session_id, parent_run_id, "
            "user_message, request, methodology, launched_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (launch_id, session_id, parent_run_id, scrub(user_message), request,
             methodology, _now()),
        )
        return launch_id

    def bind_run(self, launch_id: str, run_id: str) -> bool:
        try:
            cursor = self.connection.execute(
                "UPDATE potato_session_runs SET run_id = ? WHERE launch_id = ? "
                "AND run_id IS NULL", (run_id, launch_id),
            )
        except sqlite3.IntegrityError:  # run déjà relié à un autre lancement
            return False
        return cursor.rowcount == 1

    def set_outcome(self, launch_id: str, outcome: str) -> None:
        self.connection.execute(
            "UPDATE potato_session_runs SET outcome = ? WHERE launch_id = ?",
            (outcome, launch_id),
        )

    def runs(self, session_id: str) -> list[SessionRun]:
        rows = self.connection.execute(
            "SELECT * FROM potato_session_runs WHERE session_id = ? ORDER BY launched_at, rowid",
            (session_id,),
        ).fetchall()
        return [SessionRun(**dict(row)) for row in rows]

    def unbound_launches(self, session_id: str) -> list[SessionRun]:
        """Lancements interrompus par un crash : jamais conclus, jamais reliés.

        Un lancement refusé ou arrêté a une issue enregistrée : il n'a créé
        aucun run et ne doit jamais être relié à un run ultérieur.
        """

        return [item for item in self.runs(session_id)
                if item.run_id is None and item.outcome is None]

    def bound_run_ids(self) -> set[str]:
        return {row[0] for row in self.connection.execute(
            "SELECT run_id FROM potato_session_runs WHERE run_id IS NOT NULL")}


def find_launched_run(database_path: str | Path, *, workspace: str, request: str,
                      since: str, known: set[str] | None = None) -> str | None:
    """Run racine créé par un lancement de session, retrouvé dans le store des runs.

    Lecture seule. Le run doit viser ce workspace, porter exactement la demande
    composée et être créé après le lancement ; sans correspondance unique, rien.
    """

    path = Path(database_path)
    if not path.is_file():
        return None
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    try:
        rows = connection.execute(
            "SELECT id, spec_json FROM runs WHERE parent_run_id IS NULL AND created_at >= ? "
            "ORDER BY created_at",
            (since,),
        ).fetchall()
    except sqlite3.Error:
        return None
    finally:
        connection.close()
    matches = []
    for run_id, spec_json in rows:
        if known and run_id in known:
            continue
        try:
            spec = json.loads(spec_json)
        except ValueError:
            continue
        if (str(spec.get("repository_path")) == str(Path(workspace).resolve())
                and " ".join(str(spec.get("request", "")).split()) == " ".join(request.split())):
            matches.append(run_id)
    return matches[0] if len(matches) == 1 else None
