"""Verified Engineering Memory : ce que Potato a prouvé, et qui reste vrai.

Une mission produit des faits déjà structurés — constatations appuyées par une
preuve, hypothèses écartées, recettes de vérification qui ont réellement
tourné. Les oublier oblige la mission suivante à racheter la même exploration.

Ce module conserve ces faits localement, avec leur provenance, leur portée et
leurs conditions d'invalidation. Il ne résume rien, ne reformule rien et
n'appelle aucun fournisseur : une mémoire est promue parce qu'une preuve déjà
persistée la soutient, pas parce qu'un modèle la trouve intéressante.

Une mémoire n'est jamais vraie pour toujours : à la consultation, sa portée et
sa lignée de commit sont confrontées au dépôt réel. Ce qui ne tient plus
devient une piste, jamais un fait établi.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import subprocess
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence
from uuid import uuid4

import project_history
from redaction import redact_sensitive


class MemoryError_(ValueError):
    """Une entrée de mémoire ne respecte pas son contrat."""


# ── Vocabulaire fermé ───────────────────────────────────────────────────────

VERIFIED_FINDING = "verified_finding"
REFUTED_HYPOTHESIS = "refuted_hypothesis"
KNOWN_REGRESSION = "known_regression"
ARCHITECTURAL_CONSTRAINT = "architectural_constraint"
SUCCESSFUL_DIAGNOSTIC = "successful_diagnostic"
USEFUL_EXPERIMENT = "useful_experiment"
VERIFICATION_PATTERN = "verification_pattern"
# Préférence explicite de l'utilisateur (preferences.py) : même base, même provenance
# obligatoire, jamais renvoyée par la recherche de mémoire d'ingénierie.
USER_PREFERENCE = "user_preference"
KINDS = frozenset({
    VERIFIED_FINDING, REFUTED_HYPOTHESIS, KNOWN_REGRESSION,
    ARCHITECTURAL_CONSTRAINT, SUCCESSFUL_DIAGNOSTIC, USEFUL_EXPERIMENT,
    VERIFICATION_PATTERN, USER_PREFERENCE,
})

ACTIVE = "active"
STALE = "stale"
INVALIDATED = "invalidated"
SUPERSEDED = "superseded"
# Les trois états durables. `stale` n'est jamais écrit : c'est un verdict de
# lecture, prononcé face au dépôt d'aujourd'hui.
DURABLE_STATUSES = frozenset({ACTIVE, INVALIDATED, SUPERSEDED})

# Conditions d'invalidation reconnues. La liste est fermée : une condition
# qu'on ne sait pas évaluer ne peut pas décider du sort d'une mémoire.
PATH_ABSENT = "path_absent"
SYMBOL_ABSENT = "symbol_absent"
PATH_MODIFIED_SINCE = "path_modified_since_commit"
CONDITION_TYPES = frozenset({PATH_ABSENT, SYMBOL_ABSENT, PATH_MODIFIED_SINCE})

# Poids de classement. Ils sont déclarés, entiers et hiérarchiques : un score
# explique toujours son rang sans qu'on ait à relire le code.
SUBJECT_WEIGHT = 100     # un chemin ou un symbole exact
COMPONENT_WEIGHT = 40    # l'axe d'incertitude
CATEGORY_WEIGHT = 20     # le type de tâche
TEXT_WEIGHT = 5          # un terme du texte
MAX_TEXT_MATCHES = 6

MEMORY_VIEW = "potato.memory.v1"


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def normalize(text: str) -> str:
    """Forme comparable d'un texte : sans accent, sans casse, sans ponctuation."""
    stripped = unicodedata.normalize("NFKD", str(text).lower().strip())
    plain = "".join(item for item in stripped if not unicodedata.combining(item))
    return " ".join(re.sub(r"[^a-z0-9/._-]+", " ", plain).split())


def terms_of(text: str, *, minimum: int = 4) -> tuple[str, ...]:
    """Termes retenus d'un texte libre : assez longs pour vouloir dire quelque chose."""
    return tuple(sorted({
        token for token in normalize(text).split()
        if len(token) >= minimum and not token.isdigit()
    }))


# ── Portée ──────────────────────────────────────────────────────────────────


PROJECT_SCOPE_PREFIX = "project:"
LEGACY_SCOPE_PREFIXES = ("git:", "path:")


@dataclass(frozen=True)
class MemoryScope:
    """Où une mémoire s'applique : un projet, désigné par son identité physique (S2)."""

    repo_id: str
    workspace: str = ""

    @property
    def key(self) -> str:
        return self.repo_id

    def as_dict(self) -> dict[str, Any]:
        return {"repo_id": self.repo_id, "workspace": self.workspace}


class WorkspaceProbe:
    """Ce que le dépôt réel dit aujourd'hui. Lecture seule, bornée, sans réseau."""

    def __init__(self, workspace: str | Path):
        self.workspace = Path(workspace)
        self._cache: dict[tuple[str, ...], Any] = {}

    def _git(self, *arguments: str) -> str | None:
        key = arguments
        if key in self._cache:
            return self._cache[key]
        try:
            completed = subprocess.run(
                ["git", "-C", str(self.workspace), *arguments],
                capture_output=True, text=True, timeout=20, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            self._cache[key] = None
            return None
        value = completed.stdout.strip() if completed.returncode == 0 else None
        self._cache[key] = value
        return value

    def repo_id(self) -> str | None:
        """Identité du projet : son dossier physique (S2), ``None`` si elle est incertaine.

        Jamais le commit racine, partagé par les dépôts issus d'un même modèle, ni le
        seul chemin, repris par un dossier recréé au même endroit. Les anciennes clés
        (``git:`` et ``path:``) ne sont plus jamais produites, donc plus jamais servies.
        """
        identity = project_history.project_identity(self.workspace)
        return f"{PROJECT_SCOPE_PREFIX}{identity}" if identity else None

    def head(self) -> str | None:
        return self._git("rev-parse", "HEAD")

    def knows_commit(self, commit: str) -> bool:
        if not commit:
            return False
        return self._git("cat-file", "-e", f"{commit}^{{commit}}") is not None

    def path_exists(self, relative: str) -> bool:
        candidate = self.workspace / relative
        return candidate.exists()

    def symbol_present(self, relative: str, symbol: str) -> bool:
        candidate = self.workspace / relative
        if not candidate.is_file():
            return False
        try:
            content = candidate.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False
        return symbol in content

    def changed_since(self, commit: str, paths: Sequence[str]) -> bool:
        if not paths or not self.knows_commit(commit):
            return False
        changed = self._git("diff", "--name-only", f"{commit}..HEAD", "--", *paths)
        return bool(changed)


# ── Entrée de mémoire ───────────────────────────────────────────────────────


@dataclass(frozen=True)
class MemoryEntry:
    """Une connaissance technique, sa preuve et les conditions qui la tuent."""

    kind: str
    statement: str
    scope: MemoryScope
    evidence_refs: tuple[str, ...] = ()
    source_run_id: str | None = None
    source_mission_id: str | None = None
    source_artifact_ids: tuple[str, ...] = ()
    source_commit: str = ""
    invalidation_conditions: tuple[Mapping[str, Any], ...] = ()
    tags: Mapping[str, Any] = field(default_factory=dict)
    memory_id: str = ""
    created_at: str = ""
    status: str = ACTIVE
    supersedes: str | None = None
    superseded_by: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise MemoryError_(f"unknown memory kind: {self.kind}")
        if not str(self.statement).strip():
            raise MemoryError_("a memory statement cannot be empty")
        if not self.evidence_refs:
            raise MemoryError_(
                f"{self.kind} carries no evidence reference; free recollection is "
                "not an engineering memory"
            )
        if self.status not in DURABLE_STATUSES:
            raise MemoryError_(f"unsupported durable status: {self.status}")
        for condition in self.invalidation_conditions:
            if condition.get("type") not in CONDITION_TYPES:
                raise MemoryError_(
                    f"unsupported invalidation condition: {condition.get('type')}"
                )

    # Deux preuves identiques n'écrivent qu'une mémoire : l'empreinte porte le
    # sens, pas l'instant d'écriture.
    @property
    def fingerprint(self) -> str:
        return hashlib.sha256(canonical_json({
            "kind": self.kind,
            "statement": normalize(self.statement),
            "scope": self.scope.key,
            "evidence": sorted(set(self.evidence_refs)),
        }).encode("utf-8")).hexdigest()

    # Deux mémoires du même genre sur la même matière se remplacent ; deux
    # mémoires sans matière commune coexistent.
    @property
    def topic_key(self) -> str:
        subjects = sorted(set(self.subjects()))
        material = subjects or [normalize(self.statement)]
        return hashlib.sha256(canonical_json({
            "kind": self.kind, "scope": self.scope.key, "material": material,
        }).encode("utf-8")).hexdigest()

    def subjects(self) -> tuple[str, ...]:
        paths = tuple(self.tags.get("paths", ()) or ())
        symbols = tuple(self.tags.get("symbols", ()) or ())
        return tuple(str(item) for item in (*paths, *symbols))

    def as_dict(self) -> dict[str, Any]:
        return {
            "memory_id": self.memory_id, "kind": self.kind,
            "statement": self.statement, "scope": self.scope.as_dict(),
            "evidence_refs": list(self.evidence_refs),
            "source_run_id": self.source_run_id,
            "source_mission_id": self.source_mission_id,
            "source_artifact_ids": list(self.source_artifact_ids),
            "source_commit": self.source_commit,
            "status": self.status,
            "invalidation_conditions": [dict(item)
                                        for item in self.invalidation_conditions],
            "tags": dict(self.tags),
            "supersedes": self.supersedes, "superseded_by": self.superseded_by,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class MemoryHit:
    """Une mémoire retrouvée, son état réel aujourd'hui et pourquoi elle sort."""

    entry: MemoryEntry
    validity: str
    score: int
    reasons: tuple[str, ...]

    @property
    def authoritative(self) -> bool:
        """Seule une mémoire ACTIVE peut être citée comme fait établi."""
        return self.validity == ACTIVE

    def as_dict(self) -> dict[str, Any]:
        return {
            "memory_id": self.entry.memory_id, "kind": self.entry.kind,
            "statement": self.entry.statement, "validity": self.validity,
            "authoritative": self.authoritative,
            "label": ("VERIFIED HISTORICAL EVIDENCE" if self.authoritative
                      else "STALE HISTORICAL LEAD"),
            "score": self.score, "why": list(self.reasons),
            "source_run_id": self.entry.source_run_id,
            "source_commit": self.entry.source_commit,
            "evidence_refs": list(self.entry.evidence_refs),
        }


@dataclass(frozen=True)
class MemoryQuery:
    """Ce qu'on cherche. Aucun champ n'est obligatoire sauf la portée."""

    scope: MemoryScope
    task_category: str = ""
    methodology: str = ""
    components: tuple[str, ...] = ()
    paths: tuple[str, ...] = ()
    symbols: tuple[str, ...] = ()
    keywords: tuple[str, ...] = ()
    limit: int = 10

    def as_dict(self) -> dict[str, Any]:
        return {
            "scope": self.scope.as_dict(), "task_category": self.task_category,
            "methodology": self.methodology, "components": list(self.components),
            "paths": list(self.paths), "symbols": list(self.symbols),
            "keywords": list(self.keywords), "limit": self.limit,
        }


@dataclass(frozen=True)
class MemoryLookup:
    """Résultat d'une consultation : ce qui sort, ce qui est écarté, et pourquoi."""

    query: MemoryQuery
    considered: tuple[MemoryHit, ...] = ()
    used: tuple[MemoryHit, ...] = ()
    rejected: tuple[Mapping[str, Any], ...] = ()
    provider_calls: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "query": self.query.as_dict(),
            "entries_considered": [item.as_dict() for item in self.considered],
            "entries_used": [item.as_dict() for item in self.used],
            "entries_rejected": [dict(item) for item in self.rejected],
            "provider_calls": self.provider_calls,
        }


VALIDITY_DETAIL = {
    ACTIVE: "scope, commit lineage and referenced material still hold",
    STALE: "the repository moved since this memory was proven; it is a lead, "
           "never an established fact",
    INVALIDATED: "an invalidation condition of this memory is satisfied today",
    SUPERSEDED: "a newer memory about the same material replaced this one",
}


def evaluate_validity(entry: MemoryEntry,
                      probe: WorkspaceProbe | None) -> str:
    """Confronte une mémoire au dépôt d'aujourd'hui, sans jamais réécrire l'histoire."""
    if entry.status in {SUPERSEDED, INVALIDATED}:
        return entry.status
    if probe is None:
        # Sans dépôt sous les yeux, rien ne prouve que la mémoire tient encore.
        return STALE
    for condition in entry.invalidation_conditions:
        kind = condition.get("type")
        path = str(condition.get("path", ""))
        if kind == PATH_ABSENT and path and not probe.path_exists(path):
            return INVALIDATED
        if kind == SYMBOL_ABSENT and path and not probe.symbol_present(
            path, str(condition.get("symbol", ""))
        ):
            return INVALIDATED
    if entry.source_commit and not probe.knows_commit(entry.source_commit):
        return STALE
    paths = [str(item) for item in entry.tags.get("paths", ()) or ()]
    for relative in paths:
        if not probe.path_exists(relative):
            return STALE
    for condition in entry.invalidation_conditions:
        if condition.get("type") != PATH_MODIFIED_SINCE:
            continue
        target = str(condition.get("path", ""))
        if target and probe.changed_since(entry.source_commit, [target]):
            return STALE
    if paths and probe.changed_since(entry.source_commit, paths):
        return STALE
    return ACTIVE
