"""Raw, attributable outcome events read from a run's existing evidence.

Ce module ne fait que lire : il relit les Artifacts, Verifications et
événements d'un run, décide success/failure/neutral, et rend des événements.
L'écriture append-only appartient au ResourceGovernor (governor.db).

Seules les recettes officielles (Verifications ``command`` de phase ``check``)
servent de vérité terrain. Aucun verdict de modèle n'en tient lieu, et une
absence de preuve ne devient jamais un échec.
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from typing import Any, Mapping, Sequence

from models import Artifact, ArtifactKind, Verification, VerificationKind, VerificationVerdict


SCHEMA_ID = "potato.outcome.v1"
WRITER_SIGNAL = "writer/official_recipes"
FALSE_ACCEPT_SIGNAL = "control/false_accept"
TRUE_ACCEPT_SIGNAL = "control/true_accept"
RESULTS = frozenset({"success", "failure", "neutral"})


@dataclass(frozen=True)
class OutcomeEvent:
    dedup_key: str
    signal: str
    result: str
    role: str
    profile_id: str | None
    runtime_db: str
    run_id: str
    root_run_id: str
    task_id: str | None
    attempt_id: str | None
    artifact_id: str
    artifact_sha256: str | None
    verification_ids: tuple[str, ...]
    decision_id: str | None = None
    model_requested: str | None = None
    model_served: tuple[str, ...] | None = None
    methodology: str | None = None
    task_type: str | None = None
    neutral_reason: str | None = None
    context: Mapping[str, Any] = field(default_factory=dict)
    schema: str = SCHEMA_ID
    backfill: bool = False

    def as_row(self) -> dict[str, Any]:
        row = asdict(self)
        row["verification_ids"] = list(self.verification_ids)
        row["model_served"] = list(self.model_served) if self.model_served else None
        row["context"] = dict(self.context)
        return row


def dedup_key(*, run_id: str, signal: str, profile_id: str | None, role: str,
              artifact_id: str, artifact_sha256: str | None,
              anchors: Sequence[str | None]) -> str:
    """Clé déterministe : source + signal + profil + rôle + artefact/tentative.

    Le chemin de la base n'y figure pas : déplacer un runtime ne doit pas
    dupliquer une preuve déjà enregistrée.
    """
    material = json.dumps(
        [SCHEMA_ID, run_id, signal, profile_id or "", role, artifact_id,
         artifact_sha256 or "", [anchor or "" for anchor in anchors]],
        separators=(",", ":"),
    )
    return hashlib.sha256(material.encode()).hexdigest()


def _required(row: Verification) -> bool:
    # Une erreur d'environnement marque toujours la ligne « required » : la
    # recette conservée dans la preuve dit si elle l'était vraiment.
    recipe = row.details.get("recipe")
    if isinstance(recipe, Mapping):
        return recipe.get("required", True) is not False
    return row.details.get("required", True) is not False


@dataclass(frozen=True)
class _Batch:
    """Une exécution officielle de recettes (une tentative de vérification) sur un artefact."""

    checker_attempt_id: str | None
    rows: tuple[Verification, ...]
    expected_required: frozenset[str] | None

    def verdict(self) -> tuple[str, str | None]:
        """(success|failure|neutral, raison du neutre)."""
        required = [row for row in self.rows if _required(row)]
        real_failures = [
            row for row in required
            if row.verdict is VerificationVerdict.FAILED
            and row.details.get("reason") != "environment_error"
        ]
        if real_failures:
            return "failure", None
        undecided = [row for row in required if row.verdict is not VerificationVerdict.PASSED]
        if undecided:
            reasons = {row.details.get("reason") for row in undecided}
            return "neutral", (
                "environment_error" if "environment_error" in reasons else "inconclusive"
            )
        if self.expected_required is None:
            return "neutral", "recipe_set_unknown"
        if not self.expected_required:
            return "neutral", "no_required_recipe"
        passed = {row.details.get("recipe_id") for row in required}
        if not self.expected_required <= passed:
            return "neutral", "incomplete_recipes"
        return "success", None


class _RunEvidence:
    def __init__(self, store: Any, run_id: str):
        self.store = store
        self.run = store.get_run(run_id)
        row = store.connection.execute(
            "SELECT COALESCE(root_run_id,id) FROM runs WHERE id=?", (run_id,)
        ).fetchone()
        self.root_run_id = row[0] if row else run_id
        self.artifacts = {item.id: item for item in store.list_artifacts(run_id)}
        self.verifications = store.list_verifications(run_id)
        self.tasks = {task.id: task for task in store.list_tasks(run_id)}
        self.attempt_task = {
            attempt.id: task_id
            for task_id in self.tasks
            for attempt in store.list_attempts(task_id)
        }
        self.created_events = {
            (event.attempt_id, event.event_type): event.payload
            for event in store.list_events(run_id)
            if event.event_type in {"writer.attempt_created", "review.attempt_created"}
        }
        concluded = [
            item for item in store.list_decisions(run_id)
            if item.get("decision_type") == "run_concluded"
        ]
        self.decision_id = str(concluded[-1]["id"]) if concluded else None
        spec = self.run.spec
        self.methodology = spec.get("playbook") or spec.get("methodology")
        self.task_type = spec.get("task_type") or spec.get("workflow")

    def candidates(self) -> list[Artifact]:
        return [
            item for item in self.artifacts.values()
            if item.kind is ArtifactKind.SOURCE_SNAPSHOT
            and item.metadata.get("role") != "base"
        ]

    def upstream_snapshots(self, artifact: Artifact) -> list[Artifact]:
        identifiers = [
            entry.get("artifact_id")
            for entry in artifact.metadata.get("input_artifacts") or []
            if isinstance(entry, Mapping)
        ]
        identifiers += list(artifact.metadata.get("component_artifact_ids") or [])
        return [
            self.artifacts[identifier] for identifier in identifiers
            if identifier in self.artifacts
            and self.artifacts[identifier].kind is ArtifactKind.SOURCE_SNAPSHOT
            and self.artifacts[identifier].metadata.get("role") != "base"
        ]

    def expected_required(self, checker_attempt_id: str | None) -> frozenset[str] | None:
        task = self.tasks.get(self.attempt_task.get(checker_attempt_id or ""))
        recipes: Any = None
        if task is not None and isinstance(task.metadata.get("recipes"), list):
            recipes = task.metadata["recipes"]
        elif isinstance(self.run.spec.get("verification_plan"), Mapping):
            plan = self.run.spec["verification_plan"]
            recipes = [*plan.get("check", []), *plan.get("non_regression", [])]
        if not isinstance(recipes, list):
            return None
        return frozenset(
            str(recipe.get("id")) for recipe in recipes
            if isinstance(recipe, Mapping) and recipe.get("required", True)
        )

    def batches(self, artifact: Artifact) -> list[_Batch]:
        """Recettes officielles sur exactement ce producteur et ce digest."""
        sha = artifact.metadata.get("sha256")
        grouped: dict[str | None, list[Verification]] = defaultdict(list)
        for row in self.verifications:
            details = row.details
            if (
                row.kind is VerificationKind.COMMAND
                and details.get("phase") == "check"
                and details.get("artifact_id") == artifact.id
                and details.get("producer_attempt_id") == artifact.attempt_id
                and sha is not None
                and details.get("artifact_sha256") == sha
            ):
                grouped[row.attempt_id].append(row)
        return [
            _Batch(attempt_id, tuple(rows), self.expected_required(attempt_id))
            for attempt_id, rows in sorted(grouped.items(), key=lambda item: item[0] or "")
        ]

    def requested_model(self, attempt_id: str | None, event_type: str,
                        profile_id: str | None, metadata: Mapping[str, Any]) -> str | None:
        payload = self.created_events.get((attempt_id, event_type)) or {}
        if profile_id and payload.get("profile_id") == profile_id and payload.get("model"):
            return str(payload["model"])
        model = metadata.get("model")
        return str(model) if model else None


SERVED_MODEL_MISMATCH = "served_model_mismatch"


SERVED_IDENTITY_UNCONFIRMED = "served_identity_unconfirmed"


def unverified_identity(metadata: Mapping[str, Any]) -> str | None:
    """Motif qui interdit d'imputer un résultat à la qualité d'un profil, ou None.

    L'autorisation d'exécuter (contrôle de connexion, décision de l'opérateur sur le
    chemin dédié) n'est pas une confirmation : un appel dont aucun modèle servi n'a été
    rapporté (« unconfirmed ») reste visible, neutre, jamais compté. Un autre modèle
    servi (« mismatch ») non plus. « declared » et « confirmed » restent comptés.
    """
    status = metadata.get("served_identity")
    if status == "mismatch":
        return SERVED_MODEL_MISMATCH
    if status == "unconfirmed":
        return SERVED_IDENTITY_UNCONFIRMED
    return None


def served_mismatch(metadata: Mapping[str, Any]) -> bool:
    """Le run a établi qu'un autre modèle que celui demandé a servi (runner) : rien
    n'est alors imputé au profil, la mesure reste visible comme neutre."""
    return metadata.get("served_identity") == "mismatch"


def _served(metadata: Mapping[str, Any]) -> tuple[str, ...] | None:
    served = metadata.get("observed_models")
    if isinstance(served, (list, tuple)):
        values = tuple(str(item) for item in served if isinstance(item, str) and item)
        return values or None
    return None


def _writer_events(evidence: _RunEvidence, artifact: Artifact) -> list[OutcomeEvent]:
    profile_id = artifact.metadata.get("profile_id")
    profile_id = profile_id if isinstance(profile_id, str) and profile_id else None
    sha = artifact.metadata.get("sha256")
    upstream_profiles = {
        item.metadata.get("profile_id") for item in evidence.upstream_snapshots(artifact)
    }
    # Le code jugé n'est pas l'œuvre d'un seul profil : rien ne lui est imputé.
    attribution_issue = None
    if profile_id is None:
        attribution_issue = "ambiguous_attribution"
    elif upstream_profiles - {profile_id}:
        attribution_issue = "repaired_by_other_profile"
    else:
        # Code écrit, même en partie, par un autre modèle que celui demandé, ou par un
        # appel dont le modèle servi n'a pas été rapporté : rien n'est imputé.
        attribution_issue = next(
            (reason for item in (artifact, *evidence.upstream_snapshots(artifact))
             if (reason := unverified_identity(item.metadata)) is not None), None)

    base = {
        "role": "writer",
        "profile_id": profile_id,
        "runtime_db": evidence.store.database_path,
        "run_id": evidence.run.id,
        "root_run_id": evidence.root_run_id,
        "task_id": artifact.task_id,
        "attempt_id": artifact.attempt_id,
        "artifact_id": artifact.id,
        "artifact_sha256": sha,
        "decision_id": evidence.decision_id,
        "model_requested": evidence.requested_model(
            artifact.attempt_id, "writer.attempt_created", profile_id, artifact.metadata
        ),
        "model_served": _served(artifact.metadata),
        "methodology": artifact.metadata.get("methodology") or evidence.methodology,
        "task_type": evidence.task_type,
    }
    events: list[OutcomeEvent] = []
    batches = evidence.batches(artifact)
    for batch in batches:
        result, reason = batch.verdict()
        if attribution_issue is not None:
            result, reason = "neutral", attribution_issue
        events.append(OutcomeEvent(
            dedup_key=dedup_key(
                run_id=evidence.run.id, signal=WRITER_SIGNAL, profile_id=profile_id,
                role="writer", artifact_id=artifact.id, artifact_sha256=sha,
                anchors=(artifact.attempt_id, batch.checker_attempt_id),
            ),
            signal=WRITER_SIGNAL, result=result, neutral_reason=reason,
            verification_ids=tuple(sorted(row.id for row in batch.rows)),
            context={
                "checker_attempt_id": batch.checker_attempt_id,
                "recipes": {
                    str(row.details.get("recipe_id")): row.verdict.value for row in batch.rows
                },
                "expected_required": (
                    sorted(batch.expected_required)
                    if batch.expected_required is not None else None
                ),
                "upstream_profiles": sorted(str(item) for item in upstream_profiles),
            },
            **base,
        ))
    if not batches and profile_id is not None:
        # Jugé seulement après modification par un autre profil : neutre, jamais crédité.
        descendants = [
            item for item in evidence.candidates()
            if artifact in evidence.upstream_snapshots(item)
            and item.metadata.get("profile_id") != profile_id
            and evidence.batches(item)
        ]
        if descendants:
            events.append(OutcomeEvent(
                dedup_key=dedup_key(
                    run_id=evidence.run.id, signal=WRITER_SIGNAL, profile_id=profile_id,
                    role="writer", artifact_id=artifact.id, artifact_sha256=sha,
                    anchors=(artifact.attempt_id, None),
                ),
                signal=WRITER_SIGNAL, result="neutral",
                neutral_reason="modified_by_other_profile",
                verification_ids=(),
                context={"descendant_artifact_ids": sorted(item.id for item in descendants)},
                **base,
            ))
    return events


def _reviewer_events(evidence: _RunEvidence, review: Verification) -> list[OutcomeEvent]:
    # Un refus ou un verdict non concluant n'apprend rien pour l'instant.
    if review.kind is not VerificationKind.REVIEW or review.verdict is not VerificationVerdict.PASSED:
        return []
    details = review.details
    target_id = details.get("candidate_artifact_id") or details.get("artifact_id")
    target_sha = details.get("candidate_artifact_sha256") or details.get("artifact_sha256")
    artifact = evidence.artifacts.get(target_id) if isinstance(target_id, str) else None
    if (
        artifact is None
        or artifact.kind is not ArtifactKind.SOURCE_SNAPSHOT
        or target_sha is None
        or artifact.metadata.get("sha256") != target_sha
    ):
        return []
    report = evidence.artifacts.get(details.get("report_artifact_id") or "")
    report_meta = report.metadata if report is not None else {}
    profile_id = details.get("reviewer_profile") or report_meta.get("profile_id")
    if not isinstance(profile_id, str) or not profile_id:
        return []
    role = str(report_meta.get("multi_agent_role") or "reviewer")
    events: list[OutcomeEvent] = []
    unverified = unverified_identity(report_meta)
    for batch in evidence.batches(artifact):
        result, _ = batch.verdict()
        if result == "failure":
            signal = FALSE_ACCEPT_SIGNAL
        elif result == "success":
            signal = TRUE_ACCEPT_SIGNAL
        else:
            continue
        # Verdict rendu par un autre modèle que celui demandé : gardé, jamais imputé.
        reason = unverified
        result = "neutral" if unverified else result
        failed = [
            str(row.details.get("recipe_id")) for row in batch.rows
            if row.verdict is VerificationVerdict.FAILED
        ]
        events.append(OutcomeEvent(
            dedup_key=dedup_key(
                run_id=evidence.run.id, signal=signal, profile_id=profile_id, role=role,
                artifact_id=artifact.id, artifact_sha256=target_sha,
                anchors=(review.attempt_id, review.id, batch.checker_attempt_id),
            ),
            signal=signal, result=result, neutral_reason=reason, role=role,
            profile_id=profile_id, runtime_db=evidence.store.database_path,
            run_id=evidence.run.id, root_run_id=evidence.root_run_id,
            task_id=review.task_id, attempt_id=review.attempt_id,
            artifact_id=artifact.id, artifact_sha256=target_sha,
            verification_ids=tuple(sorted([review.id, *(row.id for row in batch.rows)])),
            decision_id=evidence.decision_id,
            model_requested=evidence.requested_model(
                review.attempt_id, "review.attempt_created", profile_id, report_meta
            ),
            model_served=_served(report_meta),
            methodology=evidence.methodology, task_type=evidence.task_type,
            context={
                "review_verification_id": review.id,
                "checker_attempt_id": batch.checker_attempt_id,
                "failed_required_recipes": failed,
                "recipes_after_review": all(row.created_at >= review.created_at for row in batch.rows),
                "writer_profile": artifact.metadata.get("profile_id"),
            },
        ))
    return events


def extract_run_outcomes(store: Any, run_id: str) -> list[OutcomeEvent]:
    """Lecture seule : relire deux fois les mêmes preuves rend les mêmes clés."""
    evidence = _RunEvidence(store, run_id)
    events: list[OutcomeEvent] = []
    for artifact in sorted(evidence.candidates(), key=lambda item: item.id):
        events.extend(_writer_events(evidence, artifact))
    for review in evidence.verifications:
        events.extend(_reviewer_events(evidence, review))
    from arena_outcomes import arena_events, arena_judges

    for judge in arena_judges(evidence):
        events.extend(arena_events(evidence, judge))
    return events


def capture_run_outcomes(store: Any, governor: Any, run_id: str) -> int:
    """Extraire puis confier l'écriture au governor, sans jamais casser le run.

    Une capture ratée laisse une trace auditable et n'altère pas la décision.
    """
    record = getattr(governor, "record_outcomes", None)
    if not callable(record):
        return 0
    try:
        return int(record(extract_run_outcomes(store, run_id)))
    except Exception as error:  # noqa: BLE001 - la capture est secondaire
        try:
            store.append_event(run_id, "outcomes.capture_failed", {
                "error": str(error), "error_type": type(error).__name__,
            })
        except Exception:  # noqa: BLE001
            pass
        return 0
