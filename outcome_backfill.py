"""Rattrapage historique des outcomes, sans rappeler ni rejouer aucun modèle.

Les anciennes bases runtime sont ouvertes en lecture seule et relues par les
extracteurs actuels (`outcomes.extract_run_outcomes`, qui inclut Arena) : mêmes
règles success/failure/neutral, mêmes protections d'attribution, mêmes clés de
déduplication. Seule governor.db reçoit des lignes, en ajout seulement, et
uniquement avec `apply=True`. Par défaut, rien n'est écrit.

Chaque événement rattrapé porte `backfill=true` et l'heure réelle de sa preuve
d'origine (verification ou artefact), jamais l'heure du rattrapage : c'est la
compilation qui décidera ensuite, par `evidence_since`, de l'exclure ou non.
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence

from outcomes import FALSE_ACCEPT_SIGNAL, TRUE_ACCEPT_SIGNAL, WRITER_SIGNAL, extract_run_outcomes
from arena_outcomes import ARENA_SIGNAL
from store import SQLiteStore

DEFAULT_SOURCES = ("runtime.db", "intelligence.db")
# Seul un run terminé a des preuves définitives. Un run en cours ou bloqué
# (reprenable) donnerait un neutre partiel qui, à clé égale, empêcherait pour
# toujours la capture du vrai résultat à sa conclusion.
TERMINAL_STATES = ("finished", "cancelled")
# Rapport du juge illisible ou modifié sur disque (copie déplacée, fichier
# supprimé) : c'est l'absence de la preuve, pas un verdict. Rien n'est écrit,
# pour qu'un rattrapage ultérieur sur les fichiers d'origine reste possible.
MISSING_EVIDENCE = frozenset({"judge_report_unreadable", "judge_report_integrity"})


class BackfillError(ValueError):
    """Une source ou une cible ne permet pas un rattrapage sûr."""


def open_readonly_store(path: str | Path) -> SQLiteStore:
    """SQLiteStore sur une connexion `mode=ro` : ni schéma, ni migration, ni écriture."""
    source = Path(path).resolve()
    if not source.is_file():
        raise BackfillError(f"runtime database missing: {source}")
    # `mode=ro` garde le verrouillage normal : une écriture concurrente d'un
    # autre processus Potato ne peut pas produire une lecture incohérente.
    # SQLite peut créer l'index partagé -shm d'une base WAL ; le contenu de la
    # base n'est jamais modifié.
    store = SQLiteStore.__new__(SQLiteStore)
    store.database_path = str(source)
    store.connection = sqlite3.connect(
        source.as_uri() + "?mode=ro", uri=True, isolation_level=None,
    )
    store.connection.row_factory = sqlite3.Row
    store.connection.execute("PRAGMA query_only = ON")
    return store


def _instant(value: Any) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo is not None else None


def _historical_time(event: Any, verifications: dict[str, Any],
                     artifacts: dict[str, Any]) -> tuple[str, str] | None:
    """Heure de la preuve d'origine : dernière verification citée, sinon l'artefact."""
    stamps = [
        verifications[item].created_at for item in event.verification_ids
        if item in verifications and _instant(verifications[item].created_at) is not None
    ]
    if stamps:
        return max(stamps, key=_instant), "verification"
    artifact = artifacts.get(event.artifact_id)
    if artifact is not None and _instant(artifact.created_at) is not None:
        return artifact.created_at, "artifact"
    return None


def _category(event: Any) -> tuple[str, str]:
    if event.signal == WRITER_SIGNAL:
        return "writer", event.result
    if event.signal in (TRUE_ACCEPT_SIGNAL, FALSE_ACCEPT_SIGNAL):
        if event.result == "neutral":
            return "reviewer", "neutral"
        return "reviewer", event.signal.split("/", 1)[1]
    if event.signal == ARENA_SIGNAL:
        return "arena", event.result
    return "other", event.result


def _existing_keys(governor_path: Path) -> set[str]:
    """Clés déjà enregistrées, lues sans jamais créer ni migrer governor.db."""
    if not governor_path.is_file():
        return set()
    with closing(sqlite3.connect(governor_path.resolve().as_uri() + "?mode=ro",
                                 uri=True)) as connection:
        if connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='outcome_observations'"
        ).fetchone() is None:
            return set()
        return {row[0] for row in connection.execute(
            "SELECT dedup_key FROM outcome_observations")}


def _backfill_total(governor_path: Path) -> int:
    if not governor_path.is_file():
        return 0
    with closing(sqlite3.connect(governor_path.resolve().as_uri() + "?mode=ro",
                                 uri=True)) as connection:
        return int(connection.execute(
            "SELECT COUNT(*) FROM outcome_observations WHERE backfill=1").fetchone()[0])


def _read_source(path: Path, report: dict[str, Any]) -> list[tuple[Any, str]]:
    """Événements d'une base runtime, chacun avec son heure historique."""
    entry = {"runtime_db": str(path), "runs": 0, "runs_with_outcomes": 0,
             "unreadable_runs": 0, "unfinished_runs": 0}
    report["sources"].append(entry)
    try:
        store = open_readonly_store(path)
    except (BackfillError, sqlite3.Error) as error:
        report["ignored"][f"unreadable_runtime:{type(error).__name__}"] += 1
        entry["error"] = str(error)
        return []
    found: list[tuple[Any, str]] = []
    with closing(store.connection):
        try:
            runs = store.connection.execute(
                "SELECT id, state FROM runs ORDER BY created_at, id").fetchall()
        except sqlite3.Error as error:
            report["ignored"][f"unreadable_runtime:{type(error).__name__}"] += 1
            entry["error"] = str(error)
            return []
        for run_id, state in runs:
            entry["runs"] += 1
            if state not in TERMINAL_STATES:
                entry["unfinished_runs"] += 1
                report["ignored"]["unfinished_run"] += 1
                continue
            try:
                events = extract_run_outcomes(store, run_id)
                verifications = {row.id: row for row in store.list_verifications(run_id)}
                artifacts = {row.id: row for row in store.list_artifacts(run_id)}
            except Exception as error:  # noqa: BLE001 - un run illisible est compté, pas fatal
                entry["unreadable_runs"] += 1
                report["ignored"][f"unreadable_run:{type(error).__name__}"] += 1
                continue
            if events:
                entry["runs_with_outcomes"] += 1
            for event in events:
                if event.neutral_reason in MISSING_EVIDENCE:
                    report["ignored"][f"missing_evidence:{event.neutral_reason}"] += 1
                    continue
                moment = _historical_time(event, verifications, artifacts)
                if moment is None:
                    # Jamais l'heure du rattrapage à la place de l'heure réelle.
                    report["ignored"]["no_historical_timestamp"] += 1
                    continue
                observed_at, basis = moment
                found.append((replace(event, backfill=True, context={
                    **dict(event.context),
                    "backfill_source": {"runtime_db": str(path), "observed_at_basis": basis},
                }), observed_at))
    return found


def backfill_outcomes(
    runtime_root: str | Path, *, sources: Sequence[str | Path] | None = None,
    apply: bool = False, governor_factory: Any = None,
) -> dict[str, Any]:
    """Relit les sources, compte, et n'écrit que si `apply` est vrai.

    Idempotent : les clés déjà présentes dans governor.db (capture directe ou
    rattrapage précédent) ne sont jamais réécrites.
    """
    root = Path(runtime_root).resolve()
    governor_path = root / "governor.db"
    paths = ([Path(item).resolve() for item in sources] if sources
             else [root / name for name in DEFAULT_SOURCES if (root / name).is_file()])
    if governor_path in paths:
        raise BackfillError("governor.db is the target, never a source")
    report: dict[str, Any] = {
        "mode": "apply" if apply else "dry_run", "governor": str(governor_path),
        "sources": [], "ignored": Counter(), "neutral_reasons": Counter(),
        "counts": {"writer": Counter(), "reviewer": Counter(), "arena": Counter()},
    }
    unique: dict[str, tuple[Any, str]] = {}
    duplicates = 0
    for path in paths:
        for event, observed_at in _read_source(path, report):
            if event.dedup_key in unique:
                # Même preuve vue dans deux bases : une seule ligne.
                duplicates += 1
                continue
            unique[event.dedup_key] = (event, observed_at)
    for event, _ in unique.values():
        family, outcome = _category(event)
        report["counts"].setdefault(family, Counter())[outcome] += 1
        if event.result == "neutral":
            report["neutral_reasons"][str(event.neutral_reason)] += 1
    existing = _existing_keys(governor_path)
    planned = [unique[key] for key in sorted(unique) if key not in existing]
    report.update(
        runs_examined=sum(item["runs"] for item in report["sources"]),
        events_found=len(unique), duplicate_in_sources=duplicates,
        already_present=len(unique) - len(planned), to_create=len(planned),
        created=0,
    )
    if apply:
        if governor_factory is None:
            from governor import ResourceGovernor

            governor_factory = ResourceGovernor
        governor = governor_factory(root)
        report["created"] = int(governor.record_backfill_outcomes(planned))
    report["backfill_outcomes_total"] = _backfill_total(governor_path)
    report["ignored"] = dict(sorted(report["ignored"].items()))
    report["neutral_reasons"] = dict(sorted(report["neutral_reasons"].items()))
    report["counts"] = {name: dict(sorted(value.items()))
                        for name, value in sorted(report["counts"].items())}
    return report


def render_backfill(report: dict[str, Any]) -> str:
    lines = [f"OUTCOME BACKFILL mode={report['mode']} governor={report['governor']}",
             f"runs examined: {report['runs_examined']}"]
    for source in report["sources"]:
        lines.append(
            f"- {source['runtime_db']}: runs={source['runs']} "
            f"with_outcomes={source['runs_with_outcomes']} "
            f"unfinished={source['unfinished_runs']} "
            f"unreadable={source['unreadable_runs']}"
            + (f" error={source['error']}" if source.get("error") else "")
        )
    counts = report["counts"]
    writer, reviewer, arena = (counts.get(name, {}) for name in ("writer", "reviewer", "arena"))
    lines += [
        "writer: " + " ".join(f"{key}={writer.get(key, 0)}"
                              for key in ("success", "failure", "neutral")),
        "reviewer: " + " ".join(f"{key}={reviewer.get(key, 0)}"
                                for key in ("true_accept", "false_accept", "neutral")),
        "arena: " + " ".join(f"{key}={arena.get(key, 0)}"
                             for key in ("success", "failure", "neutral")),
        "neutral reasons: " + (", ".join(f"{key}={value}" for key, value
                                         in report["neutral_reasons"].items()) or "none"),
        "ignored: " + (", ".join(f"{key}={value}" for key, value
                                 in report["ignored"].items()) or "none"),
        f"events found: {report['events_found']} "
        f"(duplicates across sources: {report['duplicate_in_sources']})",
        f"already present: {report['already_present']}",
        f"would create: {report['to_create']}" if report["mode"] == "dry_run"
        else f"created: {report['created']} (planned {report['to_create']})",
        f"backfilled outcomes in governor.db: {report['backfill_outcomes_total']}",
    ]
    return "\n".join(lines)
