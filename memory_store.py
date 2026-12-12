"""Base locale de la mémoire vérifiée : écrire, retrouver, ne jamais effacer.

Le schéma est volontairement petit. Une mémoire est une ligne, ses termes
indexés en sont une autre, et chaque consultation laisse une trace. Aucune
suppression n'est possible : une mémoire dépassée est remplacée, jamais
oubliée.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Mapping, Sequence
from uuid import uuid4

from memory import (
    ACTIVE, INVALIDATED, MAX_TEXT_MATCHES, SUPERSEDED, CATEGORY_WEIGHT,
    COMPONENT_WEIGHT, SUBJECT_WEIGHT, TEXT_WEIGHT, VALIDITY_DETAIL,
    LEGACY_SCOPE_PREFIXES, MemoryEntry, MemoryHit, MemoryLookup, MemoryQuery, MemoryScope,
    WorkspaceProbe, canonical_json, utc_now, evaluate_validity, normalize, terms_of,
)
from redaction import redact_sensitive


SCHEMA = """
CREATE TABLE IF NOT EXISTS memories (
    memory_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    statement TEXT NOT NULL,
    scope_key TEXT NOT NULL,
    scope_json TEXT NOT NULL,
    topic_key TEXT NOT NULL,
    fingerprint TEXT NOT NULL UNIQUE,
    evidence_json TEXT NOT NULL,
    source_run_id TEXT,
    source_mission_id TEXT,
    source_artifact_ids_json TEXT NOT NULL,
    source_commit TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('active', 'invalidated', 'superseded')),
    invalidation_json TEXT NOT NULL,
    tags_json TEXT NOT NULL,
    supersedes TEXT,
    superseded_by TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS memories_by_scope ON memories(scope_key, status);
CREATE INDEX IF NOT EXISTS memories_by_topic ON memories(scope_key, topic_key);

CREATE TABLE IF NOT EXISTS memory_terms (
    memory_id TEXT NOT NULL REFERENCES memories(memory_id),
    field TEXT NOT NULL,
    term TEXT NOT NULL,
    PRIMARY KEY (memory_id, field, term)
);

CREATE INDEX IF NOT EXISTS memory_terms_by_term ON memory_terms(term, field);

CREATE TABLE IF NOT EXISTS memory_lookups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mission_id TEXT,
    query_json TEXT NOT NULL,
    considered_json TEXT NOT NULL,
    used_json TEXT NOT NULL,
    rejected_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TRIGGER IF NOT EXISTS memories_never_deleted
BEFORE DELETE ON memories
BEGIN SELECT RAISE(ABORT, 'engineering memory is never deleted'); END;

CREATE TRIGGER IF NOT EXISTS memories_content_immutable
BEFORE UPDATE OF memory_id, kind, statement, scope_key, fingerprint,
                 evidence_json, source_run_id, source_commit, created_at
ON memories
BEGIN SELECT RAISE(ABORT, 'engineering memory content is immutable'); END;

CREATE TRIGGER IF NOT EXISTS memory_lookups_append_only
BEFORE UPDATE ON memory_lookups
BEGIN SELECT RAISE(ABORT, 'memory lookups are append-only'); END;
"""


class MemoryStore:
    """Base locale de la mémoire vérifiée. Aucun appel fournisseur, jamais."""

    def __init__(self, database_path: str | Path):
        self.database_path = str(Path(database_path).resolve())
        self.connection = sqlite3.connect(
            self.database_path, timeout=30, isolation_level=None
        )
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA busy_timeout = 30000")
        self.connection.execute("PRAGMA foreign_keys = ON")
        self.connection.execute("PRAGMA synchronous = FULL")
        journal = self.connection.execute("PRAGMA journal_mode").fetchone()[0]
        if str(journal).casefold() != "wal":
            self.connection.execute("PRAGMA journal_mode = WAL")
        self.connection.executescript(SCHEMA)
        self.promotions = 0
        self.queries = 0
        # Compteur structurel : la mémoire ne possède aucun chemin d'appel
        # fournisseur, et le dit dans ses propres métriques.
        self.provider_calls = 0

    def close(self) -> None:
        self.connection.close()

    def __enter__(self) -> "MemoryStore":
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()

    # ── Écriture ────────────────────────────────────────────────────────────

    def promote(self, entries: Sequence[MemoryEntry]) -> list[MemoryEntry]:
        """Écrit les mémoires éligibles. Rejouable : même preuve, même entrée."""
        written: list[MemoryEntry] = []
        for entry in entries:
            stored = self._promote_one(entry)
            if stored is not None:
                written.append(stored)
        return written

    def _promote_one(self, entry: MemoryEntry) -> MemoryEntry | None:
        fingerprint = entry.fingerprint
        existing = self.connection.execute(
            "SELECT memory_id FROM memories WHERE fingerprint = ?", (fingerprint,)
        ).fetchone()
        if existing is not None:
            return None
        memory_id = entry.memory_id or str(uuid4())
        created_at = entry.created_at or utc_now()
        topic_key = entry.topic_key
        payload = redact_sensitive({
            "statement": entry.statement,
            "evidence": list(entry.evidence_refs),
            "tags": dict(entry.tags),
            "invalidation": [dict(item) for item in entry.invalidation_conditions],
            "scope": entry.scope.as_dict(),
        })
        # Une mémoire plus récente sur la même matière remplace l'ancienne ;
        # l'ancienne reste lisible, et ne ressort plus comme fait établi.
        previous = self.connection.execute(
            """SELECT memory_id FROM memories
               WHERE scope_key = ? AND topic_key = ? AND status = 'active'
               ORDER BY created_at""",
            (entry.scope.key, topic_key),
        ).fetchall()
        with self.connection:
            self.connection.execute(
                """INSERT OR IGNORE INTO memories (
                    memory_id, kind, statement, scope_key, scope_json, topic_key,
                    fingerprint, evidence_json, source_run_id, source_mission_id,
                    source_artifact_ids_json, source_commit, status,
                    invalidation_json, tags_json, supersedes, superseded_by,
                    created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    memory_id, entry.kind, payload["statement"], entry.scope.key,
                    canonical_json(payload["scope"]), topic_key, fingerprint,
                    canonical_json(payload["evidence"]), entry.source_run_id,
                    entry.source_mission_id,
                    canonical_json(list(entry.source_artifact_ids)), entry.source_commit,
                    ACTIVE, canonical_json(payload["invalidation"]),
                    canonical_json(payload["tags"]),
                    previous[-1]["memory_id"] if previous else None, None, created_at,
                ),
            )
            inserted = self.connection.execute(
                "SELECT memory_id FROM memories WHERE fingerprint = ?", (fingerprint,)
            ).fetchone()
            if inserted is None or inserted["memory_id"] != memory_id:
                return None
            for field_name, values in self._index_terms(entry).items():
                for term in values:
                    self.connection.execute(
                        "INSERT OR IGNORE INTO memory_terms (memory_id, field, term)"
                        " VALUES (?,?,?)", (memory_id, field_name, term),
                    )
            for row in previous:
                self.connection.execute(
                    "UPDATE memories SET status = ?, superseded_by = ?"
                    " WHERE memory_id = ?",
                    (SUPERSEDED, memory_id, row["memory_id"]),
                )
        self.promotions += 1
        return self.get(memory_id)

    @staticmethod
    def _index_terms(entry: MemoryEntry) -> dict[str, tuple[str, ...]]:
        tags = entry.tags
        return {
            "path": tuple(sorted({normalize(item)
                                  for item in tags.get("paths", ()) or ()})),
            "symbol": tuple(sorted({normalize(item)
                                    for item in tags.get("symbols", ()) or ()})),
            "component": tuple(sorted({normalize(item)
                                       for item in tags.get("components", ()) or ()})),
            "category": tuple(sorted({
                normalize(item) for item in (
                    tags.get("task_category", ""), tags.get("methodology", ""),
                ) if item
            })),
            "text": terms_of(entry.statement),
        }

    def invalidate(self, memory_id: str, reason: str) -> None:
        """Rend durable une invalidation déjà constatée. L'entrée reste lisible."""
        with self.connection:
            self.connection.execute(
                "UPDATE memories SET status = ? WHERE memory_id = ? AND status = ?",
                (INVALIDATED, memory_id, ACTIVE),
            )
            self.connection.execute(
                "INSERT OR IGNORE INTO memory_terms (memory_id, field, term)"
                " VALUES (?,?,?)", (memory_id, "invalidation_reason", normalize(reason)),
            )

    # ── Lecture ─────────────────────────────────────────────────────────────

    def get(self, memory_id: str) -> MemoryEntry | None:
        row = self.connection.execute(
            "SELECT * FROM memories WHERE memory_id = ?", (memory_id,)
        ).fetchone()
        return None if row is None else self._entry(row)

    def all_entries(self, scope: MemoryScope | None = None) -> list[MemoryEntry]:
        if scope is None:
            rows = self.connection.execute(
                "SELECT * FROM memories ORDER BY created_at, memory_id"
            ).fetchall()
        else:
            rows = self.connection.execute(
                "SELECT * FROM memories WHERE scope_key = ?"
                " ORDER BY created_at, memory_id", (scope.key,),
            ).fetchall()
        return [self._entry(row) for row in rows]

    def legacy_count(self) -> int:
        """Entrées d'ingénierie à l'ancienne clé (commit racine ou chemin) : jamais
        servies ; lisibles seulement par leur identifiant (`potato memory show`)."""
        row = self.connection.execute(
            "SELECT COUNT(*) FROM memories WHERE kind != 'user_preference' AND ("
            + " OR ".join("scope_key LIKE ?" for _ in LEGACY_SCOPE_PREFIXES) + ")",
            tuple(f"{prefix}%" for prefix in LEGACY_SCOPE_PREFIXES),
        ).fetchone()
        return int(row[0])

    @staticmethod
    def _entry(row: sqlite3.Row) -> MemoryEntry:
        scope = json.loads(row["scope_json"])
        return MemoryEntry(
            kind=row["kind"], statement=row["statement"],
            scope=MemoryScope(scope["repo_id"], scope.get("workspace", "")),
            evidence_refs=tuple(json.loads(row["evidence_json"])),
            source_run_id=row["source_run_id"],
            source_mission_id=row["source_mission_id"],
            source_artifact_ids=tuple(json.loads(row["source_artifact_ids_json"])),
            source_commit=row["source_commit"],
            invalidation_conditions=tuple(json.loads(row["invalidation_json"])),
            tags=json.loads(row["tags_json"]), memory_id=row["memory_id"],
            created_at=row["created_at"], status=row["status"],
            supersedes=row["supersedes"], superseded_by=row["superseded_by"],
        )

    def search(self, query: MemoryQuery, *, probe: WorkspaceProbe | None = None,
               mission_id: str | None = None) -> MemoryLookup:
        """Consultation locale : portée, validité, puis classement explicable."""
        self.queries += 1
        # Une préférence n'est pas un fait technique : jamais servie à une mission.
        candidates = [entry for entry in self.all_entries(query.scope)
                      if entry.kind != "user_preference"]
        considered: list[MemoryHit] = []
        rejected: list[dict[str, Any]] = []
        for entry in candidates:
            score, reasons = self._rank(entry, query)
            if score <= 0:
                rejected.append({"memory_id": entry.memory_id,
                                 "reason": "no scope-relevant match for this query"})
                continue
            validity = evaluate_validity(entry, probe)
            hit = MemoryHit(entry, validity, score, tuple(reasons))
            considered.append(hit)
            if validity != ACTIVE:
                rejected.append({
                    "memory_id": entry.memory_id, "reason": f"validity:{validity}",
                    "detail": VALIDITY_DETAIL[validity],
                })
        considered.sort(
            key=lambda item: (-item.score, item.entry.created_at, item.entry.memory_id)
        )
        used = tuple(item for item in considered if item.authoritative)[: query.limit]
        lookup = MemoryLookup(
            query, tuple(considered[: max(query.limit, len(used))]), used,
            tuple(rejected), provider_calls=self.provider_calls,
        )
        self._record_lookup(mission_id, lookup)
        return lookup

    @staticmethod
    def _rank(entry: MemoryEntry, query: MemoryQuery) -> tuple[int, list[str]]:
        """Score entier et hiérarchique : portée > sujet > composant > catégorie > texte."""
        tags = entry.tags
        reasons: list[str] = []
        score = 0
        subjects = {normalize(item) for item in entry.subjects()}
        wanted = {normalize(item) for item in (*query.paths, *query.symbols)}
        for common in sorted(subjects & wanted):
            score += SUBJECT_WEIGHT
            reasons.append(f"subject match: {common}")
        components = {normalize(item) for item in tags.get("components", ()) or ()}
        for common in sorted(components & {normalize(item)
                                           for item in query.components}):
            score += COMPONENT_WEIGHT
            reasons.append(f"component match: {common}")
        category = normalize(str(tags.get("task_category", "")))
        if category and category == normalize(query.task_category):
            score += CATEGORY_WEIGHT
            reasons.append(f"task category match: {category}")
        text = set(terms_of(entry.statement))
        keywords = {normalize(item) for item in query.keywords}
        matched = sorted(text & keywords)[:MAX_TEXT_MATCHES]
        for common in matched:
            score += TEXT_WEIGHT
            reasons.append(f"text match: {common}")
        return score, reasons

    def _record_lookup(self, mission_id: str | None, lookup: MemoryLookup) -> None:
        with self.connection:
            self.connection.execute(
                """INSERT INTO memory_lookups (
                    mission_id, query_json, considered_json, used_json,
                    rejected_json, created_at
                ) VALUES (?,?,?,?,?,?)""",
                (
                    mission_id, canonical_json(lookup.query.as_dict()),
                    canonical_json([item.as_dict() for item in lookup.considered]),
                    canonical_json([item.as_dict() for item in lookup.used]),
                    canonical_json([dict(item) for item in lookup.rejected]),
                    utc_now(),
                ),
            )

    def lookups(self, mission_id: str) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            "SELECT * FROM memory_lookups WHERE mission_id = ? ORDER BY id",
            (mission_id,),
        ).fetchall()
        return [
            {"query": json.loads(row["query_json"]),
             "entries_considered": json.loads(row["considered_json"]),
             "entries_used": json.loads(row["used_json"]),
             "entries_rejected": json.loads(row["rejected_json"]),
             "created_at": row["created_at"]}
            for row in rows
        ]

    def promoted_for(self, mission_id: str) -> list[MemoryEntry]:
        rows = self.connection.execute(
            "SELECT * FROM memories WHERE source_mission_id = ?"
            " ORDER BY created_at, memory_id", (mission_id,),
        ).fetchall()
        return [self._entry(row) for row in rows]


def open_store(runtime_root: str | Path) -> MemoryStore:
    """La mémoire vit à côté du runtime, et lui survit."""
    root = Path(runtime_root)
    root.mkdir(parents=True, exist_ok=True)
    return MemoryStore(root / "memory.db")
