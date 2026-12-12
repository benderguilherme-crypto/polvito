"""Compile des mesures hors-run, sans influencer les décisions de Potato."""

from __future__ import annotations

import ast
import hashlib
import json
import math
import os
import sqlite3
import tempfile
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from observability import categorize_error


SCHEMA = "potato.qualifications.v1"
# Ces deux exclusions et ces erreurs suivent report_summary / INFRA_ERRORS de benchmark.py.
NON_AUTHORITATIVE = frozenset({"NON_AUDITABLE", "EXTERNAL_REQUIRED"})
INFRA_ERRORS = frozenset({
    "timeout", "provider_unavailable", "rate_limited", "authentication",
    "permission_denied", "sandbox_violation", "internal_error",
})


class QualificationError(ValueError):
    """Une source ne respecte pas le contrat des mesures."""


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _digest(records: list[Mapping[str, Any]]) -> str:
    # Multiset : chaque doublon garde son hash ; l'ordre des lignes n'intervient pas.
    hashes = sorted(hashlib.sha256(_canonical(record)).hexdigest() for record in records)
    return hashlib.sha256("\n".join(hashes).encode("ascii")).hexdigest()


def _members(records: list[Mapping[str, Any]]) -> list[str]:
    """Empreinte de chaque enregistrement d'une source brute, triée (multiset).

    Leur jointure redonne exactement le `digest` de la source : la liste est vérifiable
    et permet de prouver qu'aucun enregistrement de l'actif n'a disparu d'un candidat.
    """
    return sorted(hashlib.sha256(_canonical(record)).hexdigest() for record in records)


def _text(value: Any, context: str) -> str:
    if not isinstance(value, str) or not value:
        raise QualificationError(f"{context}: expected non-empty text")
    return value


def _duration(value: Any, context: str, *, nullable: bool = False) -> float | None:
    if value is None and nullable:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise QualificationError(f"{context}: expected non-negative duration")
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise QualificationError(f"{context}: expected non-negative duration")
    return number


def _categories() -> frozenset[str]:
    # Le catalogue statique est lu comme donnée : aucun import du harness benchmark.
    path = Path(__file__).with_name("benchmark_cases.py")
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        definitions = next(
            ast.literal_eval(node.value)
            for node in tree.body
            if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == "CASE_DEFINITIONS"
                    for target in node.targets)
        )
        categories = frozenset(_text(case["category"], "benchmark category")
                               for case in definitions)
    except (OSError, SyntaxError, ValueError, KeyError, TypeError, StopIteration) as error:
        raise QualificationError(f"benchmark categories unavailable: {path}") from error
    if not categories:
        raise QualificationError("benchmark categories are empty")
    return categories


def _benchmark_rows(path: Path, categories: frozenset[str]) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as error:
        raise QualificationError(f"benchmark results unreadable: {path}") from error
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        context = f"{path}:{number}"
        try:
            row = json.loads(line)
        except (json.JSONDecodeError, ValueError) as error:
            raise QualificationError(f"{context}: invalid benchmark JSON") from error
        if not isinstance(row, dict):
            raise QualificationError(f"{context}: expected benchmark object")
        try:
            result_id = _text(row["result_id"], f"{context} result_id")
            _text(row["case_id"], f"{context} case_id")
            category = _text(row["category"], f"{context} category")
            _text(row["status"], f"{context} status")
            if type(row["verified_success"]) is not bool:
                raise QualificationError(f"{context}: verified_success must be boolean")
            _duration(row["duration_seconds"], f"{context} duration_seconds", nullable=True)
            error_category = row["error_category"]
        except KeyError as error:
            raise QualificationError(f"{context}: missing benchmark field {error.args[0]}") from error
        if error_category is not None:
            _text(error_category, f"{context} error_category")
        if category not in categories:
            raise QualificationError(f"{context}: unknown benchmark category {category}")
        if result_id in {".", ".."} or "/" in result_id or "\\" in result_id:
            raise QualificationError(f"{context}: unsafe result_id {result_id}")
        if result_id in seen:
            raise QualificationError(f"{context}: duplicate result_id {result_id}")
        supersedes = row.get("supersedes_result_id")
        if supersedes is not None:
            _text(supersedes, f"{context} supersedes_result_id")
        try:
            _canonical(row)
        except (TypeError, ValueError) as error:
            raise QualificationError(f"{context}: non-canonical benchmark JSON") from error
        seen.add(result_id)
        rows.append(row)
    return rows


def _invalidations(root: Path, known: set[str]) -> list[dict[str, Any]]:
    """Registre ajout-seul des résultats écartés d'un benchmark, avec leur raison.

    Le résultat lui-même n'est jamais modifié : il reste dans `results.jsonl` et
    ses preuves ; seule la compilation l'écarte (`excluded.invalidated`).
    """
    path = root / "invalidations.jsonl"
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    seen: set[str] = set()
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        context = f"{path}:{number}"
        try:
            record = json.loads(line)
        except ValueError as error:
            raise QualificationError(f"{context}: invalid invalidation JSON") from error
        if not isinstance(record, dict):
            raise QualificationError(f"{context}: expected invalidation object")
        result_id = _text(record.get("result_id"), f"{context} result_id")
        _text(record.get("reason"), f"{context} reason")
        _text(record.get("recorded_at"), f"{context} recorded_at")
        if result_id not in known:
            raise QualificationError(f"{context}: unknown result_id {result_id}")
        if result_id in seen:
            raise QualificationError(f"{context}: duplicate invalidation {result_id}")
        seen.add(result_id)
        records.append(record)
    return records


def _attribution(path: Path) -> tuple[str, str, dict[str, Any]] | str:
    if not path.is_file():
        return "missing_audit"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise QualificationError(f"{path}: invalid audit JSON") from error
    if not isinstance(raw, dict) or raw.get("audit") is None:
        return "missing_audit"
    audit = raw["audit"]
    if not isinstance(audit, dict):
        raise QualificationError(f"{path}: invalid audit object")
    if "agents_launched" not in audit:
        return "unattributed_multi_profile"
    launched = audit["agents_launched"]
    if not isinstance(launched, list):
        raise QualificationError(f"{path}: invalid agents_launched")
    profiles = {_text(item, f"{path} agents_launched") for item in launched}
    if len(profiles) != 1:
        return "unattributed_multi_profile"
    profile_id = next(iter(profiles))
    providers: set[str] = set()
    invocations = audit.get("invocations", [])
    if not isinstance(invocations, list):
        raise QualificationError(f"{path}: invalid invocations")
    for invocation in invocations:
        if not isinstance(invocation, dict):
            raise QualificationError(f"{path}: invalid invocation")
        if invocation.get("launched") is True and invocation.get("profile_id") == profile_id:
            providers.add(_text(invocation.get("provider"), f"{path} provider"))
    if audit.get("profile_id") == profile_id and audit.get("provider") is not None:
        providers.add(_text(audit["provider"], f"{path} provider"))
    if len(providers) != 1:
        raise QualificationError(f"{path}: missing or ambiguous audited provider_id")
    # Identité du modèle (benchmark) : une déclaration contraire au modèle demandé
    # ne compte pour aucun profil ; sans preuve, la mesure reste « non confirmée ».
    identity = audit.get("identity")
    if not isinstance(identity, dict):
        identity = {}
    if identity.get("status") == "mismatch":
        return "served_mismatch"
    requested = identity.get("model_requested", audit.get("model_requested"))
    confinement = audit.get("confinement")
    return profile_id, next(iter(providers)), {
        # Environnement d'exécution déclaré par l'adaptateur (provenance de la durée).
        "execution_context": confinement if isinstance(confinement, str) and confinement
        else None,
        "model_requested": requested if isinstance(requested, str) and requested else None,
        "status": identity.get("status") if identity.get("status") in {"confirmed", "unconfirmed"}
        else "unrecorded",
    }


def _benchmark_identity(group: list[Mapping[str, Any]], requested: set[str]) -> dict[str, Any]:
    """Provenance seulement : la version servie n'est revendiquée que si chaque
    résultat la confirme ; sinon la mesure est celle du profil, « non confirmée »."""
    statuses = [row["identity"]["status"] for row in group]
    if not any(row["identity"]["status"] != "unrecorded" for row in group):
        return {}  # résultats antérieurs à l'enregistrement de l'identité : inchangés
    return {
        "model_requested": next(iter(requested), None),
        "served_identity": "confirmed" if all(item == "confirmed" for item in statuses)
        else "non confirmé",
        "served_confirmed_count": statuses.count("confirmed"),
    }


def _benchmark_context(group: list[Mapping[str, Any]]) -> dict[str, Any]:
    """Environnement d'exécution commun d'un groupe : unique, « mixed », ou absent
    (résultats antérieurs à son enregistrement : provenance inchangée)."""
    contexts = {row["identity"].get("execution_context") for row in group}
    if contexts == {None}:
        return {}
    return {"execution_context": next(iter(contexts)) if len(contexts) == 1 else "mixed"}


def _instant(value: Any, context: str) -> datetime:
    """Horodatage ISO 8601 avec fuseau ; sans fuseau, il serait ambigu."""
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError as error:
        raise QualificationError(f"{context}: invalid timestamp {value!r}") from error
    if moment.tzinfo is None:
        raise QualificationError(f"{context}: timestamp {value!r} has no time zone")
    return moment


def _technical_rows_at(path: Path) -> list[tuple[dict[str, Any], str]]:
    """Observations et leur horodatage d'insertion, gardé hors de l'enregistrement."""
    if not path.is_file():
        return []
    # mode=ro empêche la création de schéma, de journal et toute écriture DB.
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
            rows = connection.execute(
                "SELECT provider_id,access_binding_id,observation_json,observed_at"
                " FROM provider_observations"
            ).fetchall()
    except sqlite3.Error as error:
        raise QualificationError(f"provider observations unreadable: {path}: {error}") from error
    observations: list[tuple[dict[str, Any], str]] = []
    for number, (provider_id, binding_id, encoded, observed_at) in enumerate(rows, 1):
        context = f"{path} observation {number}"
        try:
            observation = json.loads(encoded)
        except (TypeError, ValueError) as error:
            raise QualificationError(f"{context}: invalid observation_json") from error
        if not isinstance(observation, dict):
            raise QualificationError(f"{context}: invalid observation_json object")
        try:
            profile_id = _text(observation["profile_id"], f"{context} profile_id")
            status = _text(observation["technical_status"], f"{context} technical_status")
            error_code = observation["error_code"]
            exit_code = observation["exit_code"]
            duration = _duration(observation["duration_seconds"],
                                 f"{context} duration_seconds")
            # Le rôle est facultatif. Une observation écrite avant cette
            # segmentation reste lisible et ne change pas de digest : le champ
            # n'apparaît dans l'enregistrement que si la source le porte.
            role = observation.get("role")
            if role is not None:
                _text(role, f"{context} role")
            # Modèle demandé et servis : facultatifs, absents des observations
            # écrites avant leur enregistrement, qui restent lisibles telles quelles.
            requested = observation.get("model_requested")
            if requested is not None:
                _text(requested, f"{context} model_requested")
            served = observation.get("model_served")
            if served is not None:
                _text_list(served, f"{context} model_served")
        except KeyError as error:
            raise QualificationError(f"{context}: missing observation field {error.args[0]}") from error
        _text(provider_id, f"{context} provider_id")
        if binding_id is not None:
            _text(binding_id, f"{context} access_binding_id")
        if error_code is not None:
            _text(error_code, f"{context} error_code")
        if exit_code is not None and (type(exit_code) is not int):
            raise QualificationError(f"{context}: invalid exit_code")
        # observed_at et l'id SQLite décrivent l'insertion, pas la mesure technique.
        # Leur omission rend le digest stable quand l'ordre d'insertion change.
        record = {
            "profile_id": profile_id, "provider_id": provider_id,
            "access_binding_id": binding_id, "technical_status": status,
            "error_code": error_code, "exit_code": exit_code,
            "duration_seconds": duration,
        }
        if role is not None:
            record["role"] = role
        if requested is not None:
            record["model_requested"] = requested
        if served is not None:
            record["model_served"] = list(served)
        observations.append((record, observed_at))
    return observations


OUTCOME_SCHEMA = "potato.outcome.v1"
OUTCOME_RESULTS = frozenset({"success", "failure", "neutral"})
# Signaux de contrôle : un reviewer a dit PASS, les recettes officielles du même
# artefact ont tranché. Ils alimentent control/false_accept, jamais outcome/<rôle>.
CONTROL_SIGNALS = {"control/false_accept": "false_accept", "control/true_accept": "true_accept"}


# Signaux notés après coup (grille indépendante) : l'heure d'insertion est celle de la
# notation, pas celle du travail noté. Sans origine relue, leur âge est inconnu.
DEFERRED_SIGNALS = frozenset({"grid/independent", "control/false_accept",
                              "control/true_accept"})


def _artifact_facts(runtime_db: str, artifact_ids: set[str]) -> dict[str, tuple[str, Any]]:
    """Date de création et identité servie des artefacts mesurés, relues en lecture seule
    dans leur runtime. Un runtime absent ou illisible ne donne rien (rien n'est deviné)."""
    path = Path(runtime_db)
    if not artifact_ids or not path.is_file():
        return {}
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
            marks = ",".join("?" * len(artifact_ids))
            columns = {row[1] for row in connection.execute("PRAGMA table_info(artifacts)")}
            # Une base sans métadonnées garde ses dates ; l'identité y reste inconnue.
            metadata_column = "metadata_json" if "metadata_json" in columns else "NULL"
            found = {}
            for identifier, created, metadata in connection.execute(
                    f"SELECT id, created_at, {metadata_column} FROM artifacts "
                    f"WHERE id IN ({marks})", sorted(artifact_ids)):
                try:
                    identity = (json.loads(metadata) or {}).get("served_identity")
                except (TypeError, ValueError, AttributeError):
                    identity = None
                found[str(identifier)] = (str(created), identity)
            return found
    except sqlite3.Error:
        return {}


def _run_has_unconfirmed_identity(runtime_db: str, run_id: str) -> bool:
    """Un artefact du run (ou de ses sous-runs) sans modèle servi rapporté ? Lecture seule ;
    un runtime absent ou illisible ne dit rien (False : rien n'est requalifié sans preuve)."""
    path = Path(runtime_db)
    if not run_id or not path.is_file():
        return False
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
            columns = {row[1] for row in connection.execute("PRAGMA table_info(artifacts)")}
            if "metadata_json" not in columns:
                return False
            runs = {"root_run_id"} <= {row[1] for row in connection.execute(
                "PRAGMA table_info(runs)")}
            query = ("SELECT metadata_json FROM artifacts WHERE run_id = ?"
                     + (" OR run_id IN (SELECT id FROM runs WHERE root_run_id = ?)"
                        if runs else ""))
            for (metadata,) in connection.execute(query, (run_id, run_id) if runs else (run_id,)):
                try:
                    if (json.loads(metadata) or {}).get("served_identity") == "unconfirmed":
                        return True
                except (TypeError, ValueError, AttributeError):
                    continue
    except sqlite3.Error:
        return False
    return False


def _artifact_times(runtime_db: str, artifact_ids: set[str]) -> dict[str, str]:
    """Date de création des artefacts mesurés, relue en lecture seule dans leur runtime."""
    return {key: created for key, (created, _) in _artifact_facts(runtime_db, artifact_ids).items()}


# Identités qui interdisent d'imputer un résultat déjà enregistré (voir
# `outcomes.unverified_identity`) : la ligne reste dans la source, hors du calcul.
UNVERIFIED_IDENTITIES = {"unconfirmed": "outcome_identity_unconfirmed",
                         "mismatch": "outcome_identity_mismatch"}


def _evidence_origin(signal: str, observed_at: str, backfill: int,
                     created: str | None) -> dict[str, Any]:
    """Quand la preuve est née, et d'où vient cette date. Jamais l'heure d'une relecture."""
    if backfill:
        return {"at": observed_at, "basis": "historical"}  # rattrapage : heure d'origine
    if created is not None:
        return {"at": created, "basis": "artifact"}
    if signal in DEFERRED_SIGNALS:
        return {"at": None, "basis": "unknown"}
    return {"at": observed_at, "basis": "recorded"}  # capture en direct, fin du run


def _outcome_rows_at(path: Path) -> list[tuple[dict[str, Any], str, dict[str, Any],
                                                dict[str, Any]]]:
    """Outcomes bruts du governor, lus sans jamais les modifier.

    Chaque ligne donne l'enregistrement compté, son horodatage, le modèle
    demandé/servi et l'origine datée de sa preuve. Modèle et origine restent hors
    de l'enregistrement : portés en provenance, ils ne changent pas le digest des
    mesures déjà compilées.
    """
    if not path.is_file():
        return []
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
            # Une base antérieure au Lot 1 n'a pas la table : rien à compiler.
            if connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='outcome_observations'"
            ).fetchone() is None:
                return []
            rows = connection.execute(
                "SELECT dedup_key,schema,profile_id,role,signal,result,neutral_reason,"
                "task_type,methodology,observed_at,model_requested,model_served_json,"
                "runtime_db,artifact_id,backfill"
                # La couverture d'un run n'est la qualité d'aucun profil : elle ne
                # sert qu'aux méthodes (`methods`, source `method_coverage`).
                " FROM outcome_observations WHERE signal != ?", (RUN_SIGNAL,)
            ).fetchall()
    except sqlite3.Error as error:
        raise QualificationError(f"outcome observations unreadable: {path}: {error}") from error
    wanted: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        if row[13]:
            wanted[str(row[12])].add(str(row[13]))
    facts = {(runtime_db, artifact): fact for runtime_db, artifacts in wanted.items()
             for artifact, fact in _artifact_facts(runtime_db, artifacts).items()}
    created = {key: fact[0] for key, fact in facts.items()}
    outcomes: list[tuple[dict[str, Any], str, dict[str, Any], dict[str, Any]]] = []
    for number, row in enumerate(rows, 1):
        (dedup_key, schema, profile_id, role, signal, result, neutral_reason,
         task_type, methodology, observed_at, requested, served_json,
         runtime_db, artifact_id, backfill) = row
        context = f"{path} outcome {number}"
        if schema != OUTCOME_SCHEMA:
            raise QualificationError(f"{context}: unsupported schema {schema!r}")
        if result not in OUTCOME_RESULTS:
            raise QualificationError(f"{context}: unknown result {result!r}")
        # Le modèle n'est que de la provenance : une valeur illisible devient
        # inconnue au lieu de bloquer toute la compilation.
        try:
            served = json.loads(served_json) if served_json else None
        except (TypeError, ValueError):
            served = None
        if not (isinstance(served, list) and all(
                isinstance(item, str) and item for item in served)):
            served = None
        if not (isinstance(requested, str) and requested):
            requested = None
        # observed_at décrit l'insertion : il sert l'époque, pas le digest.
        outcomes.append(({
            "dedup_key": _text(dedup_key, f"{context} dedup_key"),
            "profile_id": profile_id, "role": _text(role, f"{context} role"),
            "signal": _text(signal, f"{context} signal"), "result": result,
            "neutral_reason": neutral_reason, "task_type": task_type,
            "methodology": methodology,
        }, observed_at, {"model_requested": requested, "model_served": served,
                         "served_identity": (facts.get((str(runtime_db), str(artifact_id)))
                                             or (None, None))[1]},
            _evidence_origin(str(signal), observed_at, backfill,
                             None if backfill else
                             created.get((str(runtime_db), str(artifact_id))))))
    return outcomes


GRID_SIGNAL = "grid/independent"
# Couverture d'un run tenté sans note de grille (graded_outcomes.record_run_coverage).
RUN_SIGNAL = "run/method_coverage"
COVERAGE_CATEGORIES = ("security_refusal", "technical_failure", "unknown")


def _method_rows_at(path: Path) -> list[dict[str, Any]]:
    """Notes de grille indépendante des livrables (auteurs seulement) et couverture des
    runs tentés, avec la méthode exécutée consignée. Lecture seule."""
    if not path.is_file():
        return []
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
            if connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='outcome_observations'"
            ).fetchone() is None:
                return []
            rows = connection.execute(
                "SELECT dedup_key, run_id, result, methodology, context_json, signal,"
                " neutral_reason, profile_id, model_served_json, runtime_db"
                " FROM outcome_observations WHERE signal IN (?, ?)",
                (GRID_SIGNAL, RUN_SIGNAL),
            ).fetchall()
    except sqlite3.Error as error:
        raise QualificationError(f"outcome observations unreadable: {path}: {error}") from error
    issues: dict[tuple[str, str], bool] = {}
    found = []
    for (dedup_key, run_id, result, methodology, context_json, signal, neutral,
         profile_id, served_json, runtime_db) in rows:
        try:
            context = json.loads(context_json) if context_json else {}
        except ValueError:
            context = {}
        if not isinstance(context, dict) or "review_verdict" in context:
            continue  # la justesse d'un relecteur n'est pas celle du livrable
        row = {"dedup_key": dedup_key, "run_id": run_id, "result": result,
               "methodology": methodology, "topology": context.get("topology"),
               "task_type": context.get("decided_task_type")}
        if signal == GRID_SIGNAL:
            # Recevabilité pour la décision (jamais un score) : la tâche notée (une
            # grille = un oracle = une tâche), l'auteur et les modèles réellement servis.
            try:
                served = json.loads(served_json) if served_json else None
            except (TypeError, ValueError):
                served = None
            row.update(case=context.get("grid_sha256") or None, profile=profile_id or None,
                       served=served if isinstance(served, list) and served and all(
                           isinstance(item, str) and item for item in served) else None)
            if context.get("served_mismatch_profiles"):
                # Un appel du run servi par un autre modèle que celui demandé.
                row["_substituted"] = True
            key = (str(runtime_db), str(run_id))
            if key not in issues:
                issues[key] = _run_has_unconfirmed_identity(*key)
            if context.get("unconfirmed_identity_profiles") or issues[key]:
                # Un appel du run sans modèle servi rapporté (noté avant la règle : relu
                # sur ses artefacts, en lecture seule) : jamais un échantillon de méthode.
                row["_unconfirmed"] = True
        if signal == RUN_SIGNAL:
            category = neutral if neutral in COVERAGE_CATEGORIES else "unknown"
            row.update(coverage=category)
        found.append(row)
    return found


def _method_entries(rows: list[dict[str, Any]], min_samples: int) -> tuple[list[dict[str, Any]], int]:
    """Un échantillon par run noté : juste si aucun livrable n'est faux et un au moins
    juste ; sans méthode consignée, le run n'est pas attribué (compté, jamais deviné).

    Un run tenté sans note (couverture) n'est jamais un échantillon de justesse : il
    est compté dans ``coverage`` par catégorie, pour que la décision voie les runs qui
    n'ont rien livré. Une note de grille du même run prime sur sa couverture.
    """
    by_run: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        by_run[row["run_id"]].append(row)
    groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    unattributed = 0
    for run_id, items in sorted(by_run.items()):
        graded = [item for item in items if "coverage" not in item]
        items = graded or items
        topology = {item["topology"] for item in items}
        task_type = {item["task_type"] for item in items}
        if len(topology) != 1 or len(task_type) != 1 or None in topology | task_type:
            unattributed += 1
            continue
        keys = sorted(item["dedup_key"] for item in items)
        methodologies = sorted({str(item["methodology"]) for item in items})
        if not graded:
            groups[(task_type.pop(), topology.pop())].append({
                "run_id": run_id, "result": "coverage", "category": items[0]["coverage"],
                "methodologies": methodologies, "keys": keys})
            continue
        results = {item["result"] for item in items}
        outcome = ("failure" if "failure" in results else
                   "success" if "success" in results else "neutral")
        if any(item.get("_substituted") or item.get("_unconfirmed") for item in items):
            # Méthode exécutée avec un modèle substitué, ou dont un appel n'a rapporté
            # aucun modèle servi : visible comme neutre, jamais un échantillon de la
            # méthode annoncée.
            outcome = "neutral"
        cases = {item.get("case") for item in items}
        served = {model for item in items for model in (item.get("served") or ())}
        groups[(task_type.pop(), topology.pop())].append({
            "run_id": run_id, "result": outcome,
            "methodologies": methodologies, "keys": keys,
            # Détail de recevabilité : hors digest, qui reste celui d'avant.
            "_case": cases.pop() if len(cases) == 1 else None,
            "_profiles": sorted({str(item["profile"]) for item in items if item.get("profile")}),
            "_served": sorted(served) if all(item.get("served") for item in items) else None})
    entries = []
    for (task_type, topology), runs in sorted(groups.items()):
        successes = sum(item["result"] == "success" for item in runs)
        failures = sum(item["result"] == "failure" for item in runs)
        samples = successes + failures
        unjudged = [item for item in runs if item["result"] == "coverage"]
        entry = {
            "task_type": task_type, "topology": topology, "sample_count": samples,
            "success_count": successes, "failure_count": failures,
            "neutral_count": len(runs) - len(unjudged) - samples,
            "status": _status(samples, min_samples),
            "methodologies": sorted({name for item in runs for name in item["methodologies"]}),
            "provenance": {"run_count": len(runs), "digest": _digest(
                [{key: value for key, value in item.items() if not key.startswith("_")}
                 for item in runs])},
            "graded_runs": _graded_runs(runs),
        }
        if unjudged:
            # Absente sans couverture : l'entrée reste octet pour octet celle d'avant.
            entry["coverage"] = {"attempted": len(runs), "judged": samples, **{
                name: sum(item["category"] == name for item in unjudged)
                for name in COVERAGE_CATEGORIES}}
        entries.append(entry)
    return entries, unattributed


def _graded_runs(runs: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Runs notés regroupés par (tâche, auteurs, modèles servis), pour que la décision
    de méthode ne lise que des mesures comparables : jamais un score, ni une note changée.
    Une tâche absente ou des modèles servis inconnus restent visibles (None)."""
    counts: dict[tuple[Any, tuple[str, ...], Any], list[int]] = defaultdict(lambda: [0, 0])
    for item in runs:
        if item["result"] not in {"success", "failure"}:
            continue
        served = tuple(item["_served"]) if item.get("_served") else None
        key = (item.get("_case"), tuple(item.get("_profiles") or ()), served)
        counts[key][0 if item["result"] == "success" else 1] += 1
    return [{"case": case, "profiles": list(profiles),
             "served": list(served) if served else None,
             "success_count": value[0], "failure_count": value[1]}
            for (case, profiles, served), value in sorted(
                counts.items(), key=lambda pair: _canonical(list(pair[0])))]


def _breakdown(group: list[Mapping[str, Any]], field: str) -> dict[str, dict[str, int]]:
    """Comptes par task_type ou méthodologie : provenance seulement, pas de score."""
    counts: dict[str, dict[str, int]] = defaultdict(
        lambda: {"success": 0, "failure": 0, "neutral": 0}
    )
    for row in group:
        counts[str(row.get(field) or "unknown")][row["result"]] += 1
    return {name: dict(value) for name, value in sorted(counts.items())}


def _model_provenance(
    group: list[Mapping[str, Any]], models: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """Modèles demandés et servis : provenance seulement, jamais un axe de score."""
    requested: dict[str, dict[str, int]] = defaultdict(
        lambda: {"success": 0, "failure": 0, "neutral": 0}
    )
    served: set[str] = set()
    identities: dict[str, int] = defaultdict(int)
    for row in group:
        model = models.get(row["dedup_key"], {})
        requested[str(model.get("model_requested") or "unknown")][row["result"]] += 1
        served.update(model.get("model_served") or ())
        # Niveau de preuve de l'identité servie (confirmed, declared, …), relu sur
        # l'artefact ; « unknown » si son runtime ne le dit pas.
        identities[str(model.get("served_identity") or "unknown")] += 1
    return {
        "by_model_requested": {name: dict(value) for name, value in sorted(requested.items())},
        "models_served": sorted(served),
        "by_served_identity": dict(sorted(identities.items())),
    }


def _evidence_window(group: list[Mapping[str, Any]],
                     origins: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """Plage de dates des preuves comptées et origine de ces dates."""
    found = [origins.get(row["dedup_key"]) or {"at": None, "basis": "unknown"} for row in group]
    dated = sorted(_instant(item["at"], "evidence") for item in found if item["at"])
    return {
        "oldest": dated[0].isoformat() if dated else None,
        "newest": dated[-1].isoformat() if dated else None,
        "bases": dict(sorted((basis, sum(item["basis"] == basis for item in found))
                             for basis in {item["basis"] for item in found})),
    }


def _outcome_entry(
    profile_id: str, key: str, group: list[dict[str, Any]], min_samples: int,
    models: Mapping[str, Mapping[str, Any]],
    origins: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    successes = sum(row["result"] == "success" for row in group)
    failures = sum(row["result"] == "failure" for row in group)
    neutral = [row for row in group if row["result"] == "neutral"]
    scored = successes + failures
    return {
        "profile_id": profile_id, "provider_id": None,
        "dimension": "outcome", "key": key,
        "sample_count": scored, "success_count": successes,
        "task_failure_count": failures, "infra_failure_count": 0,
        "success_rate": round(successes / scored, 6) if scored else 0,
        "mean_duration_seconds": None,
        "status": _status(scored, min_samples),
        "provenance": {
            "record_count": len(group), "digest": _digest(group),
            "neutral_count": len(neutral),
            "neutral_reasons": dict(sorted(
                (reason, sum(row["neutral_reason"] == reason for row in neutral))
                for reason in {str(row["neutral_reason"]) for row in neutral}
            )),
            "signals": sorted({row["signal"] for row in group}),
            # Recettes officielles et comparaisons Arena cohabitent dans la
            # même qualité ; leur part respective reste lisible.
            "by_signal": _breakdown(group, "signal"),
            "dedup_keys": sorted(row["dedup_key"] for row in group),
            "by_task_type": _breakdown(group, "task_type"),
            "by_methodology": _breakdown(group, "methodology"),
            **_model_provenance(group, models),
            **({"evidence_window": _evidence_window(group, origins)} if origins else {}),
        },
    }


def _outcome_qualifications(
    rows: list[dict[str, Any]], min_samples: int,
    models: Mapping[str, Mapping[str, Any]] | None = None,
    origins: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """outcome/<rôle>, outcome/<rôle>/<type> et control/false_accept.

    Seules les preuves objectives comptent. Un neutre n'est ni un succès ni un
    échec : il sort des comptes et reste visible dans la provenance.

    outcome/<rôle>/<type> est une vue plus fine des MÊMES événements que
    outcome/<rôle>, pas une source de plus : la sélection lit l'une OU
    l'autre pour un profil, jamais leur somme. Un événement dont le type de
    tâche reste inconnu ne compte que dans la mesure générale.
    """
    from methodology import canonical_task_type

    models = models or {}
    outcome_groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    specific_groups: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    control_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        if row["signal"] in CONTROL_SIGNALS:
            control_groups[row["profile_id"]].append(row)
        elif not row["signal"].startswith("control/"):
            outcome_groups[(row["profile_id"], row["role"])].append(row)
            task_type = canonical_task_type(row["task_type"], row["methodology"])
            if task_type is not None:
                specific_groups[(row["profile_id"], row["role"], task_type)].append(row)
    entries: list[dict[str, Any]] = []
    for (profile_id, role), group in sorted(outcome_groups.items()):
        entries.append(_outcome_entry(profile_id, role, group, min_samples, models, origins))
    for (profile_id, role, task_type), group in sorted(specific_groups.items()):
        entry = _outcome_entry(profile_id, f"{role}/{task_type}", group, min_samples, models,
                               origins)
        entry["provenance"].update(parent_key=role, task_type=task_type)
        entries.append(entry)
    for profile_id, group in sorted(control_groups.items()):
        false_accepts = sum(CONTROL_SIGNALS[row["signal"]] == "false_accept" for row in group)
        true_accepts = len(group) - false_accepts
        # Le taux lu par la sélection (false_accept_rate) est success_rate :
        # ici, l'événement compté est le faux PASS.
        entries.append({
            "profile_id": profile_id, "provider_id": None,
            "dimension": "control", "key": "false_accept",
            "sample_count": len(group), "success_count": false_accepts,
            "false_accept_count": false_accepts, "true_accept_count": true_accepts,
            "success_rate": round(false_accepts / len(group), 6),
            "mean_duration_seconds": None,
            "status": _status(len(group), min_samples),
            "provenance": {
                "record_count": len(group), "digest": _digest(group),
                "roles": sorted({row["role"] for row in group}),
                "dedup_keys": sorted(row["dedup_key"] for row in group),
                "by_task_type": _breakdown(group, "task_type"),
            },
        })
    return entries


def _mean(rows: list[Mapping[str, Any]]) -> float | None:
    # Le tri canonique précède fsum ; les durées absentes restent absentes.
    durations = [row["duration_seconds"] for row in sorted(rows, key=_canonical)
                 if row["duration_seconds"] is not None]
    return round(math.fsum(durations) / len(durations), 6) if durations else None


def _status(count: int, min_samples: int) -> str:
    return "measured" if count >= min_samples else "insufficient_data"


def compile_qualifications(
    runtime_root: str | Path, *,
    benchmark_root: str | Path | Sequence[str | Path] | None = None,
    min_samples: int = 3, output: str | Path | None = None,
    evidence_since: Mapping[str, str] | None = None,
    max_evidence_age_days: int | None = None, as_of: str | None = None,
) -> dict[str, Any]:
    """Lit deux sources, compile des statistiques et écrit un JSON atomique.

    ``max_evidence_age_days`` : fenêtre de fraîcheur, comptée depuis ``as_of``
    (maintenant par défaut) jusqu'à la naissance de chaque preuve, jamais jusqu'à
    sa relecture ou sa notation. Une preuve plus ancienne, ou dont la date
    d'origine est inconnue (résultats de benchmark non datés, note de grille
    sans artefact relu), reste en base et dans les sources mais sort du calcul ;
    comptes et digest sont inscrits (`freshness`). Sans fenêtre, rien n'est écarté.

    ``evidence_since`` : époque déclarée par profil (ISO 8601 avec fuseau).
    Les observations fournisseur antérieures à l'époque de leur profil restent
    dans la base mais sont exclues du calcul ; leur nombre et leur digest sont
    inscrits dans le résultat (`excluded.before_epoch`, `epochs`). Sans époque
    déclarée, le résultat est exactement celui d'avant.
    """
    if type(min_samples) is not int or min_samples < 1:
        raise QualificationError("min_samples must be at least 1")
    epochs = {
        _text(profile_id, "evidence_since profile"):
            (since, _instant(since, f"evidence_since of {profile_id}"))
        for profile_id, since in (evidence_since or {}).items()
    }
    window = _freshness_window(max_evidence_age_days, as_of)
    root = Path(runtime_root)
    # Plusieurs campagnes peuvent former un jeu comparable : chacune garde son
    # dossier, ses preuves et son registre d'invalidations.
    if benchmark_root is None:
        roots = [root / "benchmark"]
    elif isinstance(benchmark_root, (str, Path)):
        roots = [Path(benchmark_root)]
    else:
        roots = [Path(item) for item in benchmark_root]
    if not roots or len({item.resolve() for item in roots}) != len(roots):
        raise QualificationError("benchmark roots must be distinct and non-empty")
    destination = Path(output) if output is not None else Path(__file__).with_name("qualifications.json")
    categories = _categories()
    results: list[dict[str, Any]] = []
    origin: dict[str, Path] = {}
    invalidated: list[dict[str, Any]] = []
    for benchmark in roots:
        rows = _benchmark_rows(benchmark / "results.jsonl", categories)
        for row in rows:
            if row["result_id"] in origin:
                raise QualificationError(f"result_id {row['result_id']} appears in two benchmark roots")
            origin[row["result_id"]] = benchmark
        results.extend(rows)
        invalidated.extend(_invalidations(benchmark, {row["result_id"] for row in rows}))
    invalid_ids = {record["result_id"] for record in invalidated}
    observed = _technical_rows_at(root / "governor.db")
    technical = [record for record, _ in observed]
    # Outcomes objectifs : même époque par profil, même base, lecture seule.
    outcome_observed = _outcome_rows_at(root / "governor.db")
    outcomes = [record for record, _, _, _ in outcome_observed]
    outcome_models = {record["dedup_key"]: model for record, _, model, _ in outcome_observed}
    outcome_origins = {record["dedup_key"]: origin for record, _, _, origin in outcome_observed}
    outcome_current: list[dict[str, Any]] = []
    outcome_before: dict[str, list[dict[str, Any]]] = defaultdict(list)
    unattributed_outcomes = 0
    unverified_outcomes: dict[str, int] = defaultdict(int)
    for record, observed_at, model, _ in outcome_observed:
        if not record["profile_id"]:
            unattributed_outcomes += 1
            continue
        reason = UNVERIFIED_IDENTITIES.get(model.get("served_identity"))
        if reason is not None and record["result"] != "neutral":
            # Enregistré avant la règle : gardé dans la source, jamais compté.
            unverified_outcomes[reason] += 1
            continue
        epoch = epochs.get(record["profile_id"])
        if epoch is not None and _instant(
            observed_at, f"outcome of {record['profile_id']} observed_at"
        ) < epoch[1]:
            outcome_before[record["profile_id"]].append(record)
        else:
            outcome_current.append(record)
    # Époques : la source reste entière (son digest ne change pas) ; seules
    # les mesures calculées ignorent ce qui précède l'époque du profil.
    current: list[dict[str, Any]] = []
    before: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for record, observed_at in observed:
        epoch = epochs.get(record["profile_id"])
        if epoch is not None and _instant(
            observed_at, f"observation of {record['profile_id']} observed_at"
        ) < epoch[1]:
            before[record["profile_id"]].append(record)
        else:
            current.append(record)
    stale: list[dict[str, Any]] = []
    undated: list[dict[str, Any]] = []
    if window is not None:
        # Fraîcheur après les époques : chaque preuve gardée doit être datée et récente.
        def fresh(record: dict[str, Any], moment: str | None) -> bool:
            if not moment:
                undated.append(record)
                return False
            if _instant(moment, "evidence") < window["cutoff"]:
                stale.append(record)
                return False
            return True

        outcome_current = [record for record in outcome_current
                           if fresh(record, outcome_origins[record["dedup_key"]]["at"])]
        timed = {id(record): observed_at for record, observed_at in observed}
        current = [record for record in current if fresh(record, timed[id(record)])]
    excluded = {
        "superseded": 0, "non_authoritative": 0,
        "unattributed_multi_profile": 0, "missing_audit": 0,
    }
    if epochs:
        excluded["before_epoch"] = sum(len(rows) for rows in before.values())
    benchmark_groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    superseded = {row.get("supersedes_result_id") for row in results}
    if invalid_ids:
        excluded["invalidated"] = 0
    for row in results:
        if row["result_id"] in invalid_ids:
            excluded["invalidated"] += 1
            continue
        if row["result_id"] in superseded:
            excluded["superseded"] += 1
            continue
        if row["status"] in NON_AUTHORITATIVE:
            excluded["non_authoritative"] += 1
            continue
        if window is not None:
            undated.append(row)  # un résultat de benchmark ne porte aucune date
            continue
        attribution = _attribution(
            origin[row["result_id"]] / "executions" / row["result_id"] / "evidence" / "raw_output.json"
        )
        if isinstance(attribution, str):
            # `served_mismatch` n'apparaît que s'il arrive : les artifacts antérieurs restent identiques.
            excluded[attribution] = excluded.get(attribution, 0) + 1
            continue
        profile_id, provider_id, identity = attribution
        benchmark_groups[(profile_id, row["category"])].append({
            "result_id": row["result_id"], "case_id": row["case_id"],
            "provider_id": provider_id, "verified_success": row["verified_success"],
            "error_category": row["error_category"],
            "duration_seconds": row["duration_seconds"], "identity": identity,
        })

    qualifications: list[dict[str, Any]] = []
    for (profile_id, category), group in sorted(benchmark_groups.items()):
        providers = {row["provider_id"] for row in group}
        if len(providers) != 1:
            raise QualificationError(
                f"benchmark profile {profile_id} category {category}: ambiguous provider_id"
            )
        requested = {row["identity"]["model_requested"] for row in group} - {None}
        if len(requested) > 1:
            # Deux versions demandées sous un même profil : aucune mesure commune.
            raise QualificationError(
                f"benchmark profile {profile_id} category {category}: several requested models "
                f"{sorted(requested)}; compile them separately")
        successes = sum(row["verified_success"] for row in group)
        infra = sum(not row["verified_success"] and row["error_category"] in INFRA_ERRORS
                    for row in group)
        qualifications.append({
            "profile_id": profile_id, "provider_id": next(iter(providers)),
            "dimension": "benchmark_category", "key": category,
            "sample_count": len(group), "success_count": successes,
            "task_failure_count": len(group) - successes - infra,
            "infra_failure_count": infra,
            "success_rate": round(successes / len(group), 6),
            "mean_duration_seconds": _mean(group),
            "status": _status(len(group), min_samples),
            "provenance": {
                "result_ids": sorted(row["result_id"] for row in group),
                "case_ids": sorted(row["case_id"] for row in group),
                **_benchmark_identity(group, requested),
                **_benchmark_context(group),
                # Réponses non notables (format) : comptées comme échecs de tâche par la
                # règle en vigueur, rendues visibles ici ; leur traitement reste une
                # décision de l'opérateur (défaut du modèle ou du protocole).
                **({"invalid_output_count": unreadable} if (unreadable := sum(
                    row["error_category"] == "invalid_output" for row in group)) else {}),
            },
        })

    technical_groups: dict[tuple[str, str, str | None], list[dict[str, Any]]] = defaultdict(list)
    for observation in current:
        key = (observation["profile_id"], observation["provider_id"],
               observation["access_binding_id"])
        technical_groups[key].append(observation)
    for (profile_id, provider_id, binding_id), group in sorted(
        technical_groups.items(), key=lambda item: tuple(value or "" for value in item[0])
    ):
        successes = sum(row["technical_status"] == "completed" for row in group)
        failures: dict[str, int] = defaultdict(int)
        for observation in group:
            if observation["technical_status"] != "completed":
                failures[categorize_error(observation["error_code"])] += 1
        qualifications.append({
            "profile_id": profile_id, "provider_id": provider_id,
            "access_binding_id": binding_id, "dimension": "technical", "key": "launch",
            "sample_count": len(group), "success_count": successes,
            "failure_counts": dict(sorted(failures.items())),
            "success_rate": round(successes / len(group), 6),
            "mean_duration_seconds": _mean(group),
            "status": _status(len(group), min_samples),
            "provenance": {"record_count": len(group), "digest": _digest(group)},
        })
    role_groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for observation in current:
        role_groups[(observation["profile_id"],
                     observation.get("role", "agent"))].append(observation)
    for (profile_id, role), group in sorted(role_groups.items()):
        providers = sorted({row["provider_id"] for row in group})
        successes = sum(row["technical_status"] == "completed" for row in group)
        failures: dict[str, int] = defaultdict(int)
        for observation in group:
            if observation["technical_status"] != "completed":
                failures[categorize_error(observation["error_code"])] += 1
        # Une panne d'infrastructure reste comptée comme telle : elle ne
        # devient jamais un échec de compétence du modèle sur ce rôle.
        infra = sum(count for name, count in failures.items() if name in INFRA_ERRORS)
        qualifications.append({
            "profile_id": profile_id, "provider_id": providers[0],
            "dimension": "role", "key": role,
            "sample_count": len(group), "success_count": successes,
            "task_failure_count": len(group) - successes - infra,
            "infra_failure_count": infra,
            "failure_counts": dict(sorted(failures.items())),
            "success_rate": round(successes / len(group), 6),
            "mean_duration_seconds": _mean(group),
            "status": _status(len(group), min_samples),
            "provenance": {"record_count": len(group), "digest": _digest(group),
                           "provider_ids": providers},
        })
    qualifications.extend(_outcome_qualifications(outcome_current, min_samples, outcome_models,
                                                  outcome_origins))
    for row in qualifications:
        if row["dimension"] != "benchmark_category" and row["profile_id"] in epochs:
            row["evidence_since"] = epochs[row["profile_id"]][0]
    qualifications.sort(key=lambda row: (
        row["profile_id"], row["dimension"], row["key"], row["provider_id"] or "",
        row.get("access_binding_id") or "",
    ))
    payload = {
        "schema": SCHEMA, "min_samples": min_samples,
        "sources": {
            "benchmark_results": {"record_count": len(results), "digest": _digest(results)},
            # Une invalidation nouvelle rend l'instantané périmé, comme un résultat nouveau.
            **({"benchmark_invalidations": {"record_count": len(invalidated),
                                            "digest": _digest(invalidated)}} if invalidated else {}),
            "provider_observations": {"record_count": len(technical), "digest": _digest(technical)},
        },
        "excluded": excluded, "qualifications": qualifications,
    }
    # Méthodes : livrables notés par une grille indépendante, par type de tâche et
    # topologie exécutée. Absentes, l'artifact reste octet pour octet celui d'avant.
    method_rows = _method_rows_at(root / "governor.db")
    methods, methods_unattributed = _method_entries(method_rows, min_samples)
    if methods:
        payload["methods"] = methods
    coverage_rows = sorted(({"dedup_key": row["dedup_key"], "run_id": row["run_id"],
                             "category": row["coverage"]}
                            for row in method_rows if "coverage" in row),
                           key=lambda row: row["dedup_key"])
    if coverage_rows:
        # Source propre : une couverture nouvelle rend l'instantané périmé, sans
        # toucher au digest des outcomes de profils.
        payload["sources"]["method_coverage"] = {"record_count": len(coverage_rows),
                                                 "digest": _digest(coverage_rows)}
    if methods_unattributed:
        excluded["method_unattributed"] = methods_unattributed
    # Sans aucun outcome, l'artifact reste octet pour octet celui d'avant.
    if outcomes:
        payload["sources"]["outcome_observations"] = {
            "record_count": len(outcomes), "digest": _digest(outcomes),
        }
        excluded["outcome_unattributed"] = unattributed_outcomes
        for reason, count in sorted(unverified_outcomes.items()):
            excluded[reason] = count
        if epochs:
            excluded["outcome_before_epoch"] = sum(
                len(rows) for rows in outcome_before.values()
            )
    # Identité de chaque enregistrement brut : les filtres d'époque ou de fraîcheur ne
    # retirent rien des sources (ils sont comptés à part). Aucun chemin n'y figure : les
    # mêmes preuves donnent le même instantané, quel que soit le dossier compilé.
    raw = {"benchmark_results": results, "benchmark_invalidations": invalidated,
           "provider_observations": technical, "method_coverage": coverage_rows,
           "outcome_observations": outcomes}
    payload["source_members"] = {name: _members(raw[name]) for name in payload["sources"]}
    if epochs:
        # Trace d'audit : ce qui a été écarté, par profil, et de quoi c'était fait.
        payload["epochs"] = [
            {"profile_id": profile_id, "evidence_since": since,
             "excluded_record_count": len(before.get(profile_id, [])),
             "excluded_digest": _digest(before.get(profile_id, [])),
             "kept_record_count": sum(row["profile_id"] == profile_id for row in current),
             **({"excluded_outcome_count": len(outcome_before.get(profile_id, [])),
                 "excluded_outcome_digest": _digest(outcome_before.get(profile_id, [])),
                 "kept_outcome_count": sum(
                     row["profile_id"] == profile_id for row in outcome_current)}
                if outcomes else {})}
            for profile_id, (since, _) in sorted(epochs.items())
        ]
    if window is not None:
        # Trace d'audit : rien n'est effacé, ce qui est écarté reste compté et identifié.
        payload["freshness"] = {
            "max_age_days": window["days"], "as_of": window["as_of"],
            "cutoff": window["cutoff"].isoformat(),
            "excluded_stale_count": len(stale), "excluded_stale_digest": _digest(stale),
            "excluded_undated_count": len(undated),
            "excluded_undated_digest": _digest(undated),
        }
    encoded = _canonical(payload) + b"\n"
    temporary: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=destination.parent, prefix=f".{destination.name}.",
            delete=False,
        ) as stream:
            temporary = stream.name
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
    finally:
        if temporary is not None and os.path.exists(temporary):
            os.unlink(temporary)
    return payload


def _freshness_window(days: Any, as_of: str | None) -> dict[str, Any] | None:
    if days is None:
        return None
    if type(days) is not int or days < 1:
        raise QualificationError("max_evidence_age_days must be a positive integer")
    moment = (_instant(as_of, "freshness as_of") if as_of is not None
              else datetime.now(timezone.utc))
    return {"days": days, "as_of": moment.isoformat(),
            "cutoff": moment - timedelta(days=days)}


def _non_negative_integer(value: Any, context: str) -> int:
    if type(value) is not int or value < 0:
        raise QualificationError(f"{context}: expected non-negative integer")
    return value


def _rate(value: Any, context: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise QualificationError(f"{context}: expected rate between zero and one")
    number = float(value)
    if not math.isfinite(number) or not 0 <= number <= 1:
        raise QualificationError(f"{context}: expected rate between zero and one")
    return number


def _text_list(value: Any, context: str) -> list[str]:
    if not isinstance(value, list):
        raise QualificationError(f"{context}: expected list")
    for item in value:
        _text(item, context)
    return value


def _validate_qualification_entry(
    entry: Any, *, min_samples: int, context: str,
) -> None:
    if not isinstance(entry, dict):
        raise QualificationError(f"{context}: expected object")
    required = {
        "profile_id", "dimension", "key", "status", "sample_count",
        "success_count", "provenance",
    }
    missing = sorted(required - entry.keys())
    if missing:
        raise QualificationError(f"{context}: missing field {missing[0]}")
    _text(entry["profile_id"], f"{context} profile_id")
    dimension = _text(entry["dimension"], f"{context} dimension")
    if dimension not in {"benchmark_category", "technical", "role", "outcome", "control"}:
        raise QualificationError(f"{context}: unknown dimension {dimension}")
    key = _text(entry["key"], f"{context} key")
    status = _text(entry["status"], f"{context} status")
    if status not in {"measured", "insufficient_data"}:
        raise QualificationError(f"{context}: unknown status {status}")
    sample_count = _non_negative_integer(entry["sample_count"],
                                         f"{context} sample_count")
    success_count = _non_negative_integer(entry["success_count"],
                                          f"{context} success_count")
    if success_count > sample_count:
        raise QualificationError(f"{context}: success_count exceeds sample_count")
    expected = "measured" if sample_count >= min_samples else "insufficient_data"
    if status != expected:
        raise QualificationError(
            f"{context}: status {status} inconsistent with min_samples {min_samples}"
        )
    provenance = entry["provenance"]
    if not isinstance(provenance, dict):
        raise QualificationError(f"{context} provenance: expected object")
    try:
        rate = _rate(entry["success_rate"], f"{context} success_rate")
        mean = _duration(entry["mean_duration_seconds"],
                         f"{context} mean_duration_seconds", nullable=True)
        # Un outcome se rattache à un profil, pas à un fournisseur.
        provider_id = (
            None if dimension in {"outcome", "control"} and entry["provider_id"] is None
            else _text(entry["provider_id"], f"{context} provider_id")
        )
    except KeyError as error:
        raise QualificationError(f"{context}: missing field {error.args[0]}") from error
    del mean, provider_id
    expected_rate = round(success_count / sample_count, 6) if sample_count else 0
    if rate != expected_rate:
        raise QualificationError(f"{context}: success_rate is inconsistent with counts")
    if dimension == "control":
        if key != "false_accept":
            raise QualificationError(f"{context}: control key must be false_accept")
        try:
            false_accepts = _non_negative_integer(
                entry["false_accept_count"], f"{context} false_accept_count")
            true_accepts = _non_negative_integer(
                entry["true_accept_count"], f"{context} true_accept_count")
            record_count = _non_negative_integer(
                provenance["record_count"], f"{context} provenance record_count")
            _text(provenance["digest"], f"{context} provenance digest")
        except KeyError as error:
            raise QualificationError(f"{context}: missing field {error.args[0]}") from error
        if (false_accepts + true_accepts != sample_count or success_count != false_accepts
                or record_count != sample_count):
            raise QualificationError(f"{context}: control counts are inconsistent")
    elif dimension in {"benchmark_category", "role", "outcome"}:
        try:
            task_failures = _non_negative_integer(
                entry["task_failure_count"], f"{context} task_failure_count"
            )
            infra_failures = _non_negative_integer(
                entry["infra_failure_count"], f"{context} infra_failure_count"
            )
            if dimension in {"role", "outcome"}:
                result_ids = case_ids = None
                record_count = _non_negative_integer(
                    provenance["record_count"], f"{context} provenance record_count"
                )
                _text(provenance["digest"], f"{context} provenance digest")
                # Les neutres restent dans la provenance, hors des comptes.
                if dimension == "outcome" and (
                    infra_failures != 0 or record_count < sample_count
                ):
                    raise QualificationError(f"{context}: outcome counts are inconsistent")
            else:
                result_ids = _text_list(
                    provenance["result_ids"], f"{context} provenance result_ids"
                )
                case_ids = _text_list(
                    provenance["case_ids"], f"{context} provenance case_ids"
                )
        except KeyError as error:
            raise QualificationError(f"{context}: missing field {error.args[0]}") from error
        if success_count + task_failures + infra_failures != sample_count:
            raise QualificationError(f"{context}: benchmark counts are inconsistent")
        if result_ids is not None and (
            len(result_ids) != sample_count or len(case_ids) != sample_count
        ):
            raise QualificationError(f"{context}: benchmark provenance count is inconsistent")
    else:
        if key != "launch":
            raise QualificationError(f"{context}: technical key must be launch")
        binding = entry.get("access_binding_id")
        if binding is not None:
            _text(binding, f"{context} access_binding_id")
        try:
            failure_counts = entry["failure_counts"]
            record_count = _non_negative_integer(
                provenance["record_count"], f"{context} provenance record_count"
            )
            _text(provenance["digest"], f"{context} provenance digest")
        except KeyError as error:
            raise QualificationError(f"{context}: missing field {error.args[0]}") from error
        if not isinstance(failure_counts, dict):
            raise QualificationError(f"{context} failure_counts: expected object")
        failures = 0
        for category, count in failure_counts.items():
            _text(category, f"{context} failure category")
            failures += _non_negative_integer(count, f"{context} failure count")
        if success_count + failures != sample_count or record_count != sample_count:
            raise QualificationError(f"{context}: technical counts are inconsistent")


def _validate_qualifications_payload(payload: Any, context: str) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise QualificationError(f"{context}: expected top-level object")
    required = {"schema", "min_samples", "sources", "excluded", "qualifications"}
    missing = sorted(required - payload.keys())
    if missing:
        raise QualificationError(f"{context}: missing top-level field {missing[0]}")
    if payload["schema"] != SCHEMA:
        raise QualificationError(f"{context}: unsupported schema {payload['schema']!r}")
    min_samples = payload["min_samples"]
    if type(min_samples) is not int or min_samples < 1:
        raise QualificationError(f"{context}: min_samples must be at least 1")
    sources = payload["sources"]
    if not isinstance(sources, dict):
        raise QualificationError(f"{context}: sources must be an object")
    for name, source in sources.items():
        _text(name, f"{context} source name")
        if not isinstance(source, dict):
            raise QualificationError(f"{context} source {name}: expected object")
        try:
            _non_negative_integer(source["record_count"],
                                  f"{context} source {name} record_count")
            _text(source["digest"], f"{context} source {name} digest")
        except KeyError as error:
            raise QualificationError(
                f"{context} source {name}: missing field {error.args[0]}"
            ) from error
    members = payload.get("source_members")
    if members is not None:
        if not isinstance(members, dict) or set(members) != set(sources):
            raise QualificationError(f"{context}: source_members must list every source")
        for name, items in members.items():
            if not isinstance(items, list) or items != sorted(items) or any(
                    not isinstance(item, str) or len(item) != 64
                    or any(char not in "0123456789abcdef" for char in item) for item in items):
                raise QualificationError(f"{context} source {name}: invalid members")
            if len(items) != sources[name]["record_count"] or hashlib.sha256(
                    "\n".join(items).encode("ascii")).hexdigest() != sources[name]["digest"]:
                raise QualificationError(
                    f"{context} source {name}: members do not match count and digest")
    excluded = payload["excluded"]
    if not isinstance(excluded, dict):
        raise QualificationError(f"{context}: excluded must be an object")
    for name, count in excluded.items():
        _text(name, f"{context} exclusion name")
        _non_negative_integer(count, f"{context} exclusion {name}")
    epochs = payload.get("epochs", [])
    if not isinstance(epochs, list):
        raise QualificationError(f"{context}: epochs must be a list")
    for index, epoch in enumerate(epochs):
        where = f"{context} epoch {index}"
        if not isinstance(epoch, dict):
            raise QualificationError(f"{where}: expected object")
        try:
            _text(epoch["profile_id"], f"{where} profile_id")
            _instant(epoch["evidence_since"], f"{where} evidence_since")
            _non_negative_integer(epoch["excluded_record_count"],
                                  f"{where} excluded_record_count")
            _non_negative_integer(epoch["kept_record_count"], f"{where} kept_record_count")
            _text(epoch["excluded_digest"], f"{where} excluded_digest")
        except KeyError as error:
            raise QualificationError(f"{where}: missing field {error.args[0]}") from error
    methods = payload.get("methods", [])
    if not isinstance(methods, list):
        raise QualificationError(f"{context}: methods must be a list")
    for index, method in enumerate(methods):
        where = f"{context} method {index}"
        if not isinstance(method, dict):
            raise QualificationError(f"{where}: expected object")
        try:
            _text(method["task_type"], f"{where} task_type")
            _text(method["topology"], f"{where} topology")
            samples = _non_negative_integer(method["sample_count"], f"{where} sample_count")
            successes = _non_negative_integer(method["success_count"], f"{where} success_count")
            failures = _non_negative_integer(method["failure_count"], f"{where} failure_count")
        except KeyError as error:
            raise QualificationError(f"{where}: missing field {error.args[0]}") from error
        if successes + failures != samples:
            raise QualificationError(f"{where}: counts do not add up")
        if method.get("status") != _status(samples, min_samples):
            raise QualificationError(f"{where}: status inconsistent with min_samples")
        coverage = method.get("coverage")
        if coverage is not None:
            if not isinstance(coverage, dict):
                raise QualificationError(f"{where}: coverage must be an object")
            try:
                attempted = _non_negative_integer(coverage["attempted"], f"{where} attempted")
                judged = _non_negative_integer(coverage["judged"], f"{where} judged")
                unjudged = sum(_non_negative_integer(coverage[name], f"{where} {name}")
                               for name in COVERAGE_CATEGORIES)
            except KeyError as error:
                raise QualificationError(f"{where}: missing field {error.args[0]}") from error
            neutral = _non_negative_integer(method.get("neutral_count", 0),
                                            f"{where} neutral_count")
            if judged != samples or attempted != samples + neutral + unjudged:
                raise QualificationError(f"{where}: coverage does not add up")
        graded_runs = method.get("graded_runs")
        if graded_runs is not None:
            if not isinstance(graded_runs, list) or not all(
                    isinstance(item, dict) for item in graded_runs):
                raise QualificationError(f"{where}: graded_runs must be a list of objects")
            try:
                found = [(_non_negative_integer(item["success_count"], f"{where} graded"),
                          _non_negative_integer(item["failure_count"], f"{where} graded"))
                         for item in graded_runs]
            except KeyError as error:
                raise QualificationError(f"{where}: missing field {error.args[0]}") from error
            if (sum(item[0] for item in found), sum(item[1] for item in found)) \
                    != (successes, failures):
                raise QualificationError(f"{where}: graded_runs do not add up")
    qualifications = payload["qualifications"]
    if not isinstance(qualifications, list):
        raise QualificationError(f"{context}: qualifications must be a list")
    for index, entry in enumerate(qualifications):
        _validate_qualification_entry(
            entry, min_samples=min_samples,
            context=f"{context} qualification {index}",
        )
    return payload


def load_qualifications(path: str | Path) -> dict[str, Any]:
    """Charge un artifact canonique V1.6B sans aucun effet de bord."""
    source = Path(path)
    if not source.is_file():
        raise QualificationError(
            f"qualifications file missing: {source}; run potato qualification compile"
        )
    try:
        raw = source.read_bytes()
    except OSError as error:
        raise QualificationError(f"qualifications file unreadable: {source}: {error}") from error
    try:
        payload = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
        raise QualificationError(f"invalid qualifications JSON: {source}") from error
    _validate_qualifications_payload(payload, str(source))
    try:
        canonical = _canonical(payload) + b"\n"
    except (TypeError, ValueError) as error:
        raise QualificationError(f"invalid qualifications values: {source}") from error
    if raw != canonical:
        raise QualificationError(
            f"non-canonical qualifications file: {source}; run potato qualification compile"
        )
    return payload


def snapshot_freshness(
    active_path: str | Path, runtime_root: str | Path, *,
    benchmark_root: str | Path | None = None,
    evidence_since: Mapping[str, str] | None = None,
    candidate_output: str | Path | None = None,
    profiles: Mapping[str, Mapping[str, Any]] | None = None,
    max_evidence_age_days: int | None = None,
) -> dict[str, Any]:
    """L'instantané actif reflète-t-il encore les sources ? Lecture seule.

    Avec une fenêtre de fraîcheur, la recompilation est datée de maintenant : une
    preuve sortie de la fenêtre depuis la compilation rend l'actif périmé.

    La même compilation est rejouée hors de l'instantané actif (dossier
    temporaire, ou ``candidate_output`` pour garder un candidat à examiner) ;
    ses sources sont comparées à celles de l'actif. Le classement actif n'est
    jamais modifié ici : l'actualiser reste une décision de l'opérateur.
    """
    active = load_qualifications(active_path)
    with tempfile.TemporaryDirectory(prefix="potato-freshness-") as scratch:
        output = Path(candidate_output) if candidate_output is not None \
            else Path(scratch) / "qualifications.json"
        if output.resolve() == Path(active_path).resolve():
            raise QualificationError("the candidate must not overwrite the active snapshot")
        current = compile_qualifications(
            runtime_root, benchmark_root=benchmark_root,
            min_samples=int(active.get("min_samples", 3)), output=output,
            evidence_since=evidence_since, max_evidence_age_days=max_evidence_age_days,
        )
    changes = []
    for name in sorted(set(active.get("sources", {})) | set(current.get("sources", {}))):
        before = active.get("sources", {}).get(name)
        after = current.get("sources", {}).get(name)
        if before != after:
            changes.append({
                "source": name,
                "active_records": None if before is None else before.get("record_count"),
                "current_records": None if after is None else after.get("record_count"),
            })
    epochs_changed = active.get("epochs") != current.get("epochs")

    def kept(payload: Mapping[str, Any]) -> dict[str, Any] | None:
        window = payload.get("freshness")
        return None if window is None else {
            key: value for key, value in window.items() if key not in {"as_of", "cutoff"}}

    freshness_changed = kept(active) != kept(current)
    return {
        "stale": bool(changes) or epochs_changed or freshness_changed,
        "source_changes": changes, "epochs_changed": epochs_changed,
        "freshness_changed": freshness_changed,
        "active_digest": hashlib.sha256(_canonical(active) + b"\n").hexdigest(),
        "candidate_digest": hashlib.sha256(_canonical(current) + b"\n").hexdigest(),
        "candidate_output": None if candidate_output is None else str(candidate_output),
        # Versions de modèle mélangées ou dépassées dans le candidat : à séparer
        # par une époque avant toute promotion.
        "version_conflicts": version_conflicts(current, profiles),
    }


def render_qualifications(payload: Mapping[str, Any], *, file_digest: str) -> str:
    """Rend les mesures compilées sans produire de jugement de mérite."""
    data = _validate_qualifications_payload(dict(payload), "qualifications payload")
    digest = _text(file_digest, "file_digest")
    lines = [
        f"MEASURED QUALIFICATIONS schema={data['schema']} "
        f"min_samples={data['min_samples']} file=sha256:{digest}",
        "",
        "SOURCES",
    ]
    for name, source in sorted(data["sources"].items()):
        lines.append(
            f"- {name}: records={source['record_count']} digest={source['digest']}"
        )
    lines.extend(("", "EXCLUDED"))
    for name, count in sorted(data["excluded"].items()):
        lines.append(f"- {name}: {count}")
    grouped: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for entry in data["qualifications"]:
        grouped[entry["profile_id"]].append(entry)
    for profile_id in sorted(grouped):
        lines.extend(("", f"PROFILE {profile_id}"))
        for entry in sorted(
            grouped[profile_id],
            key=lambda item: (
                item["dimension"], item["key"], item["provider_id"] or "",
                item.get("access_binding_id") or "",
            ),
        ):
            mean = entry["mean_duration_seconds"]
            mean_text = "unknown" if mean is None else f"{mean}s"
            if entry["dimension"] == "role":
                lines.append(
                    f"- role/{entry['key']}: {entry['status']} "
                    f"samples={entry['sample_count']} success={entry['success_count']} "
                    f"task_failures={entry['task_failure_count']} "
                    f"infra_failures={entry['infra_failure_count']} "
                    f"rate={entry['success_rate']} mean={mean_text} "
                    f"digest={entry['provenance']['digest']}"
                )
            elif entry["dimension"] == "outcome":
                lines.append(
                    f"- outcome/{entry['key']}: {entry['status']} "
                    f"samples={entry['sample_count']} success={entry['success_count']} "
                    f"task_failures={entry['task_failure_count']} "
                    f"neutral={entry['provenance'].get('neutral_count', 0)} "
                    f"rate={entry['success_rate']} "
                    f"digest={entry['provenance']['digest']}"
                )
            elif entry["dimension"] == "control":
                lines.append(
                    f"- control/{entry['key']}: {entry['status']} "
                    f"samples={entry['sample_count']} "
                    f"false_accepts={entry['false_accept_count']} "
                    f"true_accepts={entry['true_accept_count']} "
                    f"rate={entry['success_rate']} "
                    f"digest={entry['provenance']['digest']}"
                )
            elif entry["dimension"] == "benchmark_category":
                cases = ",".join(entry["provenance"]["case_ids"])
                lines.append(
                    f"- benchmark_category/{entry['key']}: {entry['status']} "
                    f"samples={entry['sample_count']} success={entry['success_count']} "
                    f"task_failures={entry['task_failure_count']} "
                    f"infra_failures={entry['infra_failure_count']} "
                    f"rate={entry['success_rate']} mean={mean_text} cases={cases}"
                )
            else:
                histogram = ",".join(
                    f"{name}={count}"
                    for name, count in sorted(entry["failure_counts"].items())
                ) or "none"
                binding = entry.get("access_binding_id") or "none"
                lines.append(
                    f"- technical/launch provider={entry['provider_id']} "
                    f"binding={binding}: {entry['status']} "
                    f"samples={entry['sample_count']} success={entry['success_count']} "
                    f"failures={histogram} rate={entry['success_rate']} "
                    f"mean={mean_text} digest={entry['provenance']['digest']}"
                )
    # Méthodes notées par grille (choix Solo/Arena) : lisibles avant toute promotion ;
    # absentes, le rendu reste celui d'avant.
    if data.get("methods"):
        lines.extend(("", "METHODS"))
        for method in sorted(data["methods"], key=lambda item: (item["task_type"],
                                                                item["topology"])):
            lines.append(
                f"- {method['task_type']}/{method['topology']}: {method['status']} "
                f"samples={method['sample_count']} success={method['success_count']} "
                f"failures={method['failure_count']} "
                f"neutral={method.get('neutral_count', 0)} "
                + ("" if not method.get("coverage") else
                   "coverage attempted={attempted} judged={judged} security_refusal="
                   "{security_refusal} technical_failure={technical_failure} "
                   "unknown={unknown} ".format(**method["coverage"]))
                + f"digest={method.get('provenance', {}).get('digest', 'none')}"
            )
    return "\n".join(lines)


def _requested_models(entry: Mapping[str, Any]) -> set[str]:
    """Modèles demandés derrière une mesure, d'après sa seule provenance."""
    provenance = entry.get("provenance") or {}
    models = set((provenance.get("by_model_requested") or {}).keys())
    if isinstance(provenance.get("model_requested"), str):
        models.add(provenance["model_requested"])
    return {item for item in models if item and item != "unknown"}


def version_conflicts(
    payload: Mapping[str, Any], profiles: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Mesures qui mélangent des versions de modèle, ou qui ne portent plus sur le
    modèle actuel du profil. Lecture seule ; une liste vide = rien à signaler.

    Un modèle mis à jour sous le même profil doit repartir de ses propres preuves :
    l'époque `options.evidence_since` du profil sépare l'ancien du nouveau.
    """
    seen: dict[str, set[str]] = defaultdict(set)
    conflicts: list[dict[str, Any]] = []
    for entry in payload.get("qualifications", ()):
        models = _requested_models(entry)
        profile_id = str(entry.get("profile_id"))
        if len(models) > 1:
            conflicts.append({"profile_id": profile_id, "measure":
                              f"{entry.get('dimension')}/{entry.get('key')}",
                              "reason": "several_models_in_one_measure",
                              "models": sorted(models)})
        seen[profile_id] |= models
    for profile_id, models in sorted(seen.items()):
        if len(models) > 1:
            conflicts.append({"profile_id": profile_id, "measure": "*",
                              "reason": "several_models_for_one_profile",
                              "models": sorted(models)})
        current = (profiles or {}).get(profile_id, {}).get("model")
        if isinstance(current, str) and current != "cli-default" and models \
                and current not in models:
            conflicts.append({"profile_id": profile_id, "measure": "*",
                              "reason": "measured_model_is_not_the_current_model",
                              "models": sorted(models), "current_model": current})
    return conflicts


def evidence_integrity(active: Mapping[str, Any] | None,
                       candidate: Mapping[str, Any]) -> dict[str, Any]:
    """Le candidat contient-il toutes les preuves brutes de l'actif ? Lecture seule.

    Les sources sont des comptes BRUTS : une exclusion légitime (époque d'un profil,
    fenêtre de fraîcheur) ne retire rien d'une source, elle est comptée à part
    (`excluded`, `epochs`, `freshness`). Une source qui perd des enregistrements n'a donc
    aucune explication légitime : c'est une disparition (autre runtime, benchmark non
    fourni, base remplacée). Avec les empreintes par enregistrement des deux côtés, la
    preuve est exacte ; sans elles (ancien instantané), seuls une baisse de compte ou un
    contenu remplacé à compte égal sont détectables, et c'est dit.
    """
    from collections import Counter

    refusals: list[dict[str, Any]] = []
    notes: list[str] = []
    if active is None:
        return {"ok": True, "refusals": refusals, "notes": ["no active snapshot"]}
    a_sources, c_sources = active.get("sources") or {}, candidate.get("sources") or {}
    a_members, c_members = active.get("source_members"), candidate.get("source_members")
    exact = a_members is not None and c_members is not None
    for name in sorted(set(a_sources) | set(c_sources)):
        before = a_sources.get(name) or {"record_count": 0, "digest": None}
        after = c_sources.get(name) or {"record_count": 0, "digest": None}
        counts = {"source": name, "active_records": before["record_count"],
                  "candidate_records": after["record_count"]}
        if exact:
            lost = Counter(a_members.get(name, [])) - Counter(c_members.get(name, []))
            if lost:
                refusals.append({**counts, "problem": "records_lost",
                                 "lost": sum(lost.values()), "verified": True})
            continue
        if after["record_count"] < before["record_count"]:
            refusals.append({**counts, "problem": "records_lost",
                             "lost": before["record_count"] - after["record_count"],
                             "verified": False})
        elif after["record_count"] == before["record_count"] and before["record_count"] \
                and after.get("digest") != before.get("digest"):
            refusals.append({**counts, "problem": "records_replaced", "verified": False})
    if not exact:
        notes.append("record fingerprints missing on one side: only count losses and "
                     "same-count replacements are detectable")
    return {"ok": not refusals, "refusals": refusals, "notes": notes}


def integrity_reasons(report: Mapping[str, Any]) -> list[str]:
    return [f"evidence_{item['problem']}:{item['source']}"
            + (f"({item['active_records']}→{item['candidate_records']})"
               if "active_records" in item else "") for item in report["refusals"]]


def promote_candidate(
    candidate_path: str | Path, expected_sha256: str, active_path: str | Path,
    runtime_root: str | Path, *, history_root: str | Path,
    benchmark_root: str | Path | Sequence[str | Path] | None = None,
    evidence_since: Mapping[str, str] | None = None,
    profiles: Mapping[str, Mapping[str, Any]] | None = None,
    max_evidence_age_days: int | None = None,
) -> dict[str, Any]:
    """Remplace l'instantané actif par un candidat examiné : seul passage gouverné.

    Refus avant toute écriture si le fichier n'est pas celui qui a été examiné
    (empreinte), s'il ne se recompile pas à l'identique depuis les sources
    actuelles (provenance, invalidations et époques rejouées), ou s'il mélange
    des versions de modèle. L'ancien actif est conservé, la promotion journalisée.
    Rien d'autre ne change : ni permissions, ni politique, ni lecture calibrée.
    """
    candidate = Path(candidate_path)
    active = Path(active_path)
    raw = candidate.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise QualificationError("candidate file differs from the reviewed one (sha256)")
    payload = load_qualifications(candidate)
    window = payload.get("freshness") or {}
    if window.get("max_age_days") != max_evidence_age_days:
        raise QualificationError(
            "candidate freshness window differs from the configured one: recompile it")
    with tempfile.TemporaryDirectory(prefix="potato-promotion-") as scratch:
        # Même fenêtre, même instant de référence : le candidat se rejoue à l'identique.
        replay = compile_qualifications(
            runtime_root, benchmark_root=benchmark_root,
            min_samples=int(payload.get("min_samples", 3)),
            output=Path(scratch) / "qualifications.json", evidence_since=evidence_since,
            max_evidence_age_days=max_evidence_age_days, as_of=window.get("as_of"))
    if _canonical(replay) != _canonical(payload):
        raise QualificationError(
            "candidate is not reproducible from the current sources: recompile it")
    integrity = evidence_integrity(load_qualifications(active) if active.is_file() else None,
                                   payload)
    if not integrity["ok"]:
        raise QualificationError(
            "candidate loses evidence of the active snapshot: "
            + ", ".join(integrity_reasons(integrity)))
    conflicts = version_conflicts(payload, profiles)
    if conflicts:
        raise QualificationError(
            "candidate mixes model versions: " + "; ".join(
                f"{item['profile_id']} {item['measure']} {item['reason']} {item['models']}"
                for item in conflicts))
    history = Path(history_root)
    history.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    before = active.read_bytes() if active.is_file() else None
    before_sha = hashlib.sha256(before).hexdigest() if before is not None else None
    if before is not None:
        (history / f"{stamp}-previous-{before_sha[:16]}.json").write_bytes(before)
    temporary = active.with_name(f".{active.name}.{stamp}.tmp")
    temporary.write_bytes(raw)
    os.replace(temporary, active)
    record = {"promoted_at": stamp, "active_path": str(active.resolve()),
              "previous_sha256": before_sha, "candidate_sha256": expected_sha256,
              "sources": payload.get("sources"), "epochs": payload.get("epochs"),
              **({"freshness": payload["freshness"]} if "freshness" in payload else {})}
    with (history / "promotions.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
    return record


def rollback_promotion(
    expected_sha256: str, active_path: str | Path, *, history_root: str | Path,
) -> dict[str, Any]:
    """Revient à un instantané qu'une promotion a remplacé : seul retour gouverné.

    Seule une version journalisée comme « précédente » d'une promotion, conservée
    dans l'historique et d'empreinte identique, peut revenir ; l'actif courant est
    conservé à son tour, le retour journalisé. Aucune recompilation : c'est un retour
    à une décision déjà examinée, pas une nouvelle mesure.
    """
    active = Path(active_path)
    history = Path(history_root)
    journal = history / "promotions.jsonl"
    try:
        records = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()
                   if line.strip()]
    except (OSError, ValueError) as error:
        raise QualificationError(f"promotion journal unreadable: {error}") from None
    if not any(item.get("previous_sha256") == expected_sha256
               and Path(str(item.get("active_path"))) == active.resolve()
               for item in records):
        raise QualificationError("no recorded promotion replaced this snapshot here")
    stored = [path for path in history.glob(f"*-previous-{expected_sha256[:16]}.json")
              if hashlib.sha256(path.read_bytes()).hexdigest() == expected_sha256]
    if not stored:
        raise QualificationError("the replaced snapshot is missing from the history")
    raw = sorted(stored)[-1].read_bytes()
    load_qualifications(sorted(stored)[-1])  # toujours un instantané valide
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    before = active.read_bytes() if active.is_file() else None
    before_sha = hashlib.sha256(before).hexdigest() if before is not None else None
    if before_sha == expected_sha256:
        raise QualificationError("this snapshot is already active")
    if before is not None:
        (history / f"{stamp}-previous-{before_sha[:16]}.json").write_bytes(before)
    temporary = active.with_name(f".{active.name}.{stamp}.tmp")
    temporary.write_bytes(raw)
    os.replace(temporary, active)
    record = {"rolled_back_at": stamp, "action": "rollback",
              "active_path": str(active.resolve()), "previous_sha256": before_sha,
              "restored_sha256": expected_sha256}
    with journal.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
    return record
