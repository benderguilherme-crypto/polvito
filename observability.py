"""Rapports durables et classification d'erreurs pour Potato V3A."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Mapping

from models import Artifact, ArtifactKind, AttemptState, RunState, VerificationKind
from store import SQLiteStore


UNKNOWN = "unknown"


def read_budget_status(runtime_root: str | Path, root_run_id: str) -> dict[str, Any]:
    """Read the durable ledger without converting unknown usage into zero."""
    database = Path(runtime_root) / "governor.db"
    if not database.is_file():
        return {"status": UNKNOWN, "root_run_id": root_run_id}
    try:
        with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as connection:
            connection.row_factory = sqlite3.Row
            budget = connection.execute(
                "SELECT * FROM budgets WHERE root_run_id=?", (root_run_id,)
            ).fetchone()
            if budget is None:
                return {"status": UNKNOWN, "root_run_id": root_run_id}
            reservations = connection.execute(
                "SELECT id,state FROM reservations WHERE root_run_id=?", (root_run_id,)
            ).fetchall()
            holds = connection.execute(
                "SELECT requirement_id,method,invocations,state FROM budget_holds"
                " WHERE root_run_id=? ORDER BY requirement_id", (root_run_id,),
            ).fetchall()
            unknown = connection.execute(
                """SELECT COUNT(*) FROM reservations AS r WHERE r.root_run_id=?
                   AND r.state IN ('committed','settled_unknown')
                   AND NOT EXISTS (SELECT 1 FROM metric_observations AS m
                     WHERE m.reservation_id=r.id AND m.metric='usage'
                     AND m.value_json IS NOT NULL)""", (root_run_id,),
            ).fetchone()[0]
    except sqlite3.Error:
        return {"status": UNKNOWN, "root_run_id": root_run_id}
    states = [row["state"] for row in reservations]
    return {
        "status": "recorded", "root_run_id": root_run_id,
        "invocations_limit": budget["invocations_limit"],
        "concurrency_limit": budget["concurrency_limit"],
        "retries_limit": budget["retries_limit"],
        "consumed": sum(state in {"committed", "proposed", "settled_unknown"}
                        for state in states),
        "proposed": states.count("proposed"),
        "settled_unknown": states.count("settled_unknown"),
        "voided": states.count("voided"),
        "held_mandatory_invocations": sum(row["invocations"] for row in holds
                                          if row["state"] == "held"),
        "holds": [dict(row) for row in holds],
        "unknown_usage_reservations": unknown,
    }


class ErrorCategory(StrEnum):
    REASONING_FAILURE = "reasoning_failure"
    VERIFICATION_FAILURE = "verification_failure"
    TIMEOUT = "timeout"
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    RATE_LIMITED = "rate_limited"
    AUTHENTICATION = "authentication"
    PERMISSION_DENIED = "permission_denied"
    INVALID_OUTPUT = "invalid_output"
    SANDBOX_VIOLATION = "sandbox_violation"
    CANCELLED = "cancelled"
    INTERNAL_ERROR = "internal_error"


# Un refus d'autorisation est une décision de gouvernance, pas une panne.
# Le classer par type évite de dépendre de la formulation du message : la
# marque « capability » ne couvrait pas « capabilities are not validated ».
PERMISSION_REFUSAL_TYPES = frozenset({
    "CapabilityContractError",
    "CapabilityNotValidatedError",
    "CapabilityPlanError",
    "PrivilegeEscalationError",
})


def categorize_error(value: object, *, context: str = "") -> str:
    """Classe une erreur sans confondre infrastructure et qualité du modèle."""

    if isinstance(value, BaseException):
        lineage = {
            klass.__name__ for klass in type(value).__mro__
        } & PERMISSION_REFUSAL_TYPES
        if lineage:
            return ErrorCategory.PERMISSION_DENIED.value
    text = f"{context} {value or ''}".lower().replace("-", "_")
    mappings = (
        (ErrorCategory.RATE_LIMITED, ("rate_limit", "rate limited", "http_429", " 429", "[resource_exhausted]")),
        (
            ErrorCategory.PROVIDER_UNAVAILABLE,
            (
                "provider_unavailable",
                "provider unavailable",
                "service_unavailable",
                "quota is insufficient",
                "quota_capacity",
                " 503",
            ),
        ),
        (ErrorCategory.TIMEOUT, ("timeout", "timed_out", "timed out", "stop_unconfirmed")),
        (ErrorCategory.AUTHENTICATION, ("authentication", "unauthorized", "invalid_token", " 401")),
        (
            ErrorCategory.PERMISSION_DENIED,
            (
                "permission", "capabilit", "policy_refused", "privilege", " 403",
                "validated candidate profiles", "validated judge profile",
                "validated readonly synthesizer profile", "validated writer profile",
                "not independent",
            ),
        ),
        (ErrorCategory.SANDBOX_VIOLATION, ("sandbox", "change_scope", "outside workspace")),
        (ErrorCategory.CANCELLED, ("cancel", "canceled")),
        (ErrorCategory.INVALID_OUTPUT, ("invalid_output", "invalid structured", "invalid json", "empty output")),
        (ErrorCategory.REASONING_FAILURE, ("reasoning_failure", "reasoning failure")),
    )
    for category, markers in mappings:
        if any(marker in text for marker in markers):
            return category.value
    if context == "verification" or any(
        marker in text for marker in ("verification", "tests_failed", "check_failed")
    ):
        return ErrorCategory.VERIFICATION_FAILURE.value
    return ErrorCategory.INTERNAL_ERROR.value


def _seconds(start: str, end: str) -> float | str:
    try:
        first = datetime.fromisoformat(start.replace("Z", "+00:00"))
        last = datetime.fromisoformat(end.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError):
        return UNKNOWN
    return round(max(0.0, (last - first).total_seconds()), 6)


def _digest(path: str) -> str | None:
    target = Path(path)
    if not target.is_file():
        return None
    try:
        return hashlib.sha256(target.read_bytes()).hexdigest()
    except OSError:
        return None


def _profile_catalog(run_config: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    catalog: dict[str, Mapping[str, Any]] = {}
    profiles = run_config.get("profiles")
    if isinstance(profiles, Mapping):
        catalog.update(
            (str(key), value)
            for key, value in profiles.items()
            if isinstance(value, Mapping)
        )
    single = run_config.get("profile")
    if isinstance(single, Mapping) and isinstance(single.get("id"), str):
        catalog[single["id"]] = single
    return catalog


# Un résultat tardif est journalisé puis ignoré : il ne change ni état, ni
# artefact, ni verdict. Le présenter comme l'erreur de la tentative ferait
# passer une exécution saine pour une erreur interne.
NON_AUTHORITATIVE_EVENTS = frozenset({"task.late_result_ignored"})


def _event_error(events: list[Any], attempt_id: str) -> tuple[str | None, str | None]:
    related = [
        event for event in events
        if event.attempt_id == attempt_id
        and event.event_type not in NON_AUTHORITATIVE_EVENTS
    ]
    for event in reversed(related):
        payload = event.payload
        explicit = payload.get("error_category")
        raw = (
            payload.get("error_code")
            or payload.get("reason")
            or payload.get("error")
            or payload.get("error_type")
        )
        if explicit:
            return str(explicit), str(raw) if raw is not None else None
        if raw is not None:
            context = "verification" if any(
                marker in event.event_type for marker in ("check", "verification", "verify")
            ) else ""
            return categorize_error(raw, context=context), str(raw)
    return None, None


def _result_metadata(artifacts: list[Artifact], attempt_id: str) -> dict[str, Any]:
    for artifact in reversed(artifacts):
        if artifact.attempt_id != attempt_id or artifact.kind is not ArtifactKind.REPORT:
            continue
        if _digest(artifact.location) != artifact.metadata.get("sha256"):
            continue
        try:
            payload = json.loads(Path(artifact.location).read_text())
        except (OSError, json.JSONDecodeError):
            continue
        metadata = payload.get("metadata", {}) if isinstance(payload, Mapping) else {}
        return dict(metadata) if isinstance(metadata, Mapping) else {}
    return {}


def _artifact_applicable(store: SQLiteStore, artifact: Artifact, base_commit: str) -> bool:
    if _digest(artifact.location) != artifact.metadata.get("sha256"):
        return False
    if artifact.attempt_id is not None and artifact.task_id is not None:
        latest = store.get_latest_attempt(artifact.task_id)
        if latest is None or latest.id != artifact.attempt_id:
            return False
    inputs = artifact.metadata.get("input_artifacts")
    if isinstance(inputs, list):
        try:
            from program import artifact_lineage_is_current

            return artifact_lineage_is_current(store, artifact, base_commit)
        except Exception:
            return False
    if artifact.kind is ArtifactKind.EVIDENCE:
        verification_id = artifact.metadata.get("verification_id")
        if isinstance(verification_id, str):
            try:
                verification = store.get_verification(verification_id)
            except Exception:
                return False
            return verification.run_id == artifact.run_id
    return True


def _verification_applicable(
    store: SQLiteStore,
    verification: Any,
    artifacts: Mapping[str, Artifact],
    artifact_states: Mapping[str, bool],
    base_commit: str,
) -> bool:
    details = verification.details
    artifact_id = details.get("artifact_id") or details.get("candidate_artifact_id")
    if not isinstance(artifact_id, str) or artifact_id not in artifacts:
        return False
    artifact = artifacts[artifact_id]
    if not artifact_states.get(artifact_id, False):
        return False
    expected_hash = details.get("artifact_sha256") or details.get("candidate_artifact_sha256")
    if expected_hash is not None and expected_hash != artifact.metadata.get("sha256"):
        return False
    if details.get("base_commit") not in {None, base_commit}:
        return False
    if verification.kind is VerificationKind.COMMAND:
        recipe = details.get("recipe")
        if not isinstance(recipe, Mapping):
            return False
        try:
            from program import verification_is_applicable

            return verification_is_applicable(
                store, verification, artifact, recipe, base_commit
            )
        except Exception:
            return False
    if verification.attempt_id is not None and verification.task_id is not None:
        latest = store.get_latest_attempt(verification.task_id)
        if latest is None or latest.id != verification.attempt_id:
            return False
    return True


def _routing(run: Any) -> dict[str, Any]:
    plan = run.config.get("plan", run.spec.get("routing_plan", {}))
    if not isinstance(plan, Mapping):
        plan = {}
    workflow = run.spec.get("workflow", run.config.get("workflow", UNKNOWN))
    default_task_type = "bug_fix" if workflow == "bugfix.v1" else UNKNOWN
    default_topology = (
        "solo"
        if workflow in {"bugfix.v1", "legacy-isolated-write"}
        else "program"
        if workflow == "program.v2c"
        else UNKNOWN
    )
    team = plan.get("team", {}) if isinstance(plan.get("team"), Mapping) else {}
    profiles: list[str] = []
    for value in team.values():
        if isinstance(value, str):
            profiles.append(value)
        elif isinstance(value, list):
            profiles.extend(str(item) for item in value)
    return {
        "task_type": plan.get(
            "task_type", run.spec.get("task_type", default_task_type)
        ),
        "complexity": plan.get("complexity", run.spec.get("complexity", UNKNOWN)),
        "risk": plan.get("risk", run.spec.get("risk", UNKNOWN)),
        "topology": plan.get(
            "topology", run.spec.get("topology", default_topology)
        ),
        "chosen_profiles": sorted(set(profiles)),
        "reason": plan.get(
            "reason",
            run.spec.get(
                "reason",
                f"explicit workflow {workflow}" if workflow != UNKNOWN else UNKNOWN,
            ),
        ),
    }


def _evidence_contract_status(run: Any, verifications: list[Any],
                              budget: Mapping[str, Any]) -> list[dict[str, Any]]:
    holds = {row["requirement_id"]: row["state"] for row in budget.get("holds", [])}
    rows = []
    for contract in run.spec.get("evidence_contracts", []):
        method = contract.get("method")
        reference = contract.get("method_ref")
        requirement_id = contract.get("requirement_id")
        applicable = []
        for verification in verifications:
            details = verification.details
            recipe = details.get("recipe")
            recipe_id = recipe.get("id") if isinstance(recipe, Mapping) else None
            if details.get("requirement_id") not in {None, requirement_id}:
                continue
            matching = (
                (method == "policy" and verification.kind is VerificationKind.POLICY
                 and details.get("policy_id") == reference)
                or (method == "command" and verification.kind is VerificationKind.COMMAND
                    and (details.get("recipe_id") or recipe_id) == reference)
                or (method == "independent_review" and verification.kind is VerificationKind.REVIEW
                    and reference == "review")
            )
            if matching:
                applicable.append(verification.verdict.value)
        verdicts = sorted(set(applicable))
        status = ("contradictory" if "passed" in verdicts and "failed" in verdicts
                  else "passed" if "passed" in verdicts
                  and (method == "policy" or holds.get(requirement_id) == "discharged")
                  else "unsatisfied")
        if method == "independent_review" and status == "passed":
            status = "requires_independence_check"
        rows.append({
            "requirement_id": requirement_id, "method": method,
            "required_kind": contract.get("required_kind"),
            "required": contract.get("required"), "verdicts": verdicts,
            "hold_state": holds.get(requirement_id, "none"), "status": status,
        })
    return rows


def _delivery_applicability(run: Any) -> tuple[object, list[str]]:
    """Y a-t-il quelque chose à livrer ? La réponse vient du contrat figé.

    Le rôle d'exécution de la méthodologie liée est la source : `writer`
    produit un changement à livrer, `readonly` n'en produit aucun. Rien n'est
    déduit du déroulement du run, et l'absence de binding reste une incertitude
    affichée, jamais une non-applicabilité supposée.
    """

    binding = run.spec.get("methodology_binding")
    role = binding.get("execution_role") if isinstance(binding, Mapping) else None
    why: list[str] = []
    contract = run.spec.get("phase4_contract")
    if isinstance(contract, Mapping) and contract.get("automatically_deliverable") is False:
        why.append("contract_declares_no_automatic_delivery")
    if role == "writer":
        return True, ["frozen_methodology_produces_a_change_to_deliver", *why]
    if role == "readonly":
        return False, ["frozen_methodology_produces_no_change_to_deliver", *why]
    return "unknown", ["frozen_methodology_execution_role_unknown", *why]


def _conclusion(
    store: SQLiteStore,
    run: Any,
    artifacts: list[dict[str, Any]],
    verifications: list[dict[str, Any]],
    errors: list[str],
) -> dict[str, Any]:
    verifications = [item for item in verifications if not item.get("superseded")]
    decisions = [
        event.payload
        for event in store.list_events(run.id)
        if event.event_type in {"run.decision", "run.not_ready"}
    ]
    requested = None
    reasons: list[str] = []
    if decisions:
        decision = decisions[-1]
        requested = decision.get("status")
        reason_values = decision.get("reasons", [decision.get("reason")])
        if isinstance(reason_values, list):
            reasons.extend(str(item) for item in reason_values if item)
    artifact_by_id = {item["id"]: item for item in artifacts}
    stale = any(
        item["stale"]
        and item["authoritative"]
        and item["kind"] == ArtifactKind.SOURCE_SNAPSHOT.value
        for item in artifacts
    )
    failed_required = any(
        item["required"] and (
            item["verdict"] != "passed" or not item["applicable"]
        )
        for item in verifications
        if item["kind"] != VerificationKind.POLICY.value
        and artifact_by_id.get(item["target_artifact"], {}).get("authoritative", False)
    )
    failed_control = any(
        item["kind"] == VerificationKind.POLICY.value
        and item["required"]
        and item["verdict"] != "passed"
        and item["reason"] not in {None, UNKNOWN}
        for item in verifications
    )
    # Preuves métier obligatoires portant sur un artefact faisant autorité.
    # READY les exige ; la validation du résultat s'appuie sur les mêmes.
    business = [
        item for item in verifications
        if item["kind"] != VerificationKind.POLICY.value and item["required"]
        and artifact_by_id.get(item["target_artifact"], {}).get(
            "authoritative", False
        )
    ]
    if run.state in {RunState.BLOCKED, RunState.CANCELLED}:
        status = "BLOCKED"
    elif stale or failed_required or failed_control:
        status = "NOT_READY"
    elif requested == "READY":
        # READY requiert au moins une preuve métier applicable, pas seulement policy.
        status = (
            "READY"
            if business
            and all(
                item["verdict"] == "passed" and item["applicable"]
                for item in business
            )
            else "NOT_READY"
        )
    elif requested == "NOT_READY" or run.state is RunState.FINISHED:
        status = "NOT_READY"
    else:
        status = "BLOCKED"
    if stale:
        reasons.append("stale_artifact_or_lineage")
    if failed_required:
        reasons.append("required_verification_failed_or_inapplicable")
    if failed_control:
        reasons.append("required_control_failed")
    reasons.extend(error for error in errors if error not in reasons)
    if not reasons:
        reasons.append(
            "all_required_verifications_applicable"
            if status == "READY"
            else "run_has_no_applicable_ready_decision"
        )

    # Trois axes distincts : ce qui s'est déroulé, ce qui a été vérifié, ce qui
    # peut être livré. L'absence de décision de livraison ne dit rien du
    # résultat d'une analyse, et ne doit plus se lire comme son échec.
    if run.state not in {RunState.FINISHED, RunState.BLOCKED, RunState.CANCELLED}:
        result, result_why = "undetermined", ["run_is_not_terminal"]
    elif stale:
        result, result_why = "not_verified", ["stale_artifact_or_lineage"]
    elif failed_required:
        result, result_why = "not_verified", [
            "required_verification_failed_or_inapplicable"
        ]
    elif failed_control:
        result, result_why = "not_verified", ["required_control_failed"]
    elif not business:
        result, result_why = "not_verified", ["no_required_business_verification"]
    else:
        result, result_why = "verified", ["all_required_business_verifications_passed"]

    applicable, delivery_why = _delivery_applicability(run)
    return {
        "status": status,
        "why": reasons,
        "execution": run.state.value,
        "result": {"status": result, "why": result_why},
        "delivery": {
            "applicable": applicable,
            "status": status,
            "why": [*delivery_why, *reasons],
        },
    }


def build_run_report(store: SQLiteStore, run_id: str) -> dict[str, Any]:
    """Construit un rapport JSON déterministe uniquement depuis la vérité persistée."""

    run = store.get_run(run_id)
    tasks = store.list_tasks(run_id)
    events = store.list_events(run_id)
    artifact_records = store.list_artifacts(run_id)
    verification_records = store.list_verifications(run_id)
    artifact_by_id = {artifact.id: artifact for artifact in artifact_records}
    profiles = _profile_catalog(run.config)
    lineage = store.connection.execute(
        "SELECT COALESCE(root_run_id,id) FROM runs WHERE id=?", (run_id,)
    ).fetchone()
    root_run_id = lineage[0]
    runtime_root = next(
        (parent for parent in Path(store.database_path).resolve().parents
         if (parent / "governor.db").is_file()),
        Path(store.database_path).resolve().parent,
    )
    budget_status = read_budget_status(runtime_root, root_run_id)
    base_commit = str(run.spec.get("base_commit", UNKNOWN))

    terminal = run.state in {RunState.FINISHED, RunState.BLOCKED, RunState.CANCELLED}
    ended = run.updated_at if terminal else UNKNOWN
    executions: list[dict[str, Any]] = []
    error_categories: list[str] = []
    for task in tasks:
        for attempt in store.list_attempts(task.id):
            related = [event for event in events if event.attempt_id == attempt.id]
            event_profile = next(
                (
                    event.payload.get("profile_id")
                    for event in related
                    if isinstance(event.payload.get("profile_id"), str)
                ),
                None,
            )
            observed = next(
                (
                    event.payload
                    for event in related
                    if any(
                        key in event.payload
                        for key in ("provider", "family", "model", "cli_version")
                    )
                ),
                {},
            )
            announced_profile = task.metadata.get("profile")
            # Profil qui a réellement servi, tel que l'artefact l'a enregistré.
            # Sans lui, le rapport recopiait le profil annoncé et masquait une
            # tâche annoncée sur un modèle mais servie par un autre.
            served_profile = next(
                (
                    artifact.metadata.get("profile_id")
                    for artifact in reversed(artifact_records)
                    if artifact.attempt_id == attempt.id
                    and isinstance(artifact.metadata.get("profile_id"), str)
                ),
                None,
            )
            profile_id = (served_profile or event_profile or announced_profile
                          or run.config.get("profile_id"))
            step_name = task.step.value if hasattr(task.step, "value") else str(task.step)
            if profile_id is None and step_name == "implement":
                profile_id = run.config.get("writer_profile")
            if profile_id is None and (step_name == "review" or task.kind == "review"):
                profile_id = run.config.get("reviewer_profile")
            if profile_id is None and (
                step_name in {"reproduce", "check"} or task.kind == "verify"
            ):
                profile_id = "potato-local-verifier"
            selected = profiles.get(str(profile_id), {})
            metadata = _result_metadata(artifact_records, attempt.id)
            category, raw_error = _event_error(events, attempt.id)
            failed_verifications = [
                verification
                for verification in verification_records
                if verification.attempt_id == attempt.id
                and verification.verdict.value != "passed"
                and verification.details.get("required", True)
            ]
            if category is None and failed_verifications:
                reason = failed_verifications[-1].details.get("reason")
                if failed_verifications[-1].kind is VerificationKind.REVIEW and reason:
                    category = categorize_error(reason)
                else:
                    category = ErrorCategory.VERIFICATION_FAILURE.value
                raw_error = str(reason) if reason else None
            if category is None and attempt.state in {
                AttemptState.FAILED,
                AttemptState.CANCELLED,
                AttemptState.INTERRUPTED,
            }:
                category = categorize_error(attempt.state.value)
            if category:
                error_categories.append(category)
            payloads = [event.payload for event in related]
            retry_count = max(
                [attempt.number - 1]
                + [
                    int(payload.get("retry_count", 0))
                    for payload in payloads
                    if isinstance(payload.get("retry_count", 0), int)
                ]
                + [int(metadata.get("retry_count", 0))]
            )
            usage = metadata.get("usage", observed.get("usage", UNKNOWN))
            launched = any(
                event.event_type.endswith("process_started")
                or event.event_type in {
                    "agent.started",
                    "swarm.unit_started",
                    "swarm.synthesis_started",
                    "execution.observed",
                }
                for event in related
            )
            executions.append(
                {
                    "attempt_id": attempt.id,
                    "task": str(task.step),
                    "task_type": run.spec.get("task_type", task.kind),
                    "topology": _routing(run)["topology"],
                    "profile": profile_id or UNKNOWN,
                    # Renseigné seulement si le profil servi diffère de l'annoncé.
                    "announced_profile": (
                        announced_profile
                        if served_profile and announced_profile
                        and announced_profile != served_profile
                        else None
                    ),
                    "provider": observed.get("provider", selected.get("adapter", "local" if profile_id == "potato-local-verifier" else UNKNOWN)),
                    "family": observed.get("family", selected.get("family", "potato" if profile_id == "potato-local-verifier" else UNKNOWN)),
                    "model": observed.get("model", selected.get("model", "command-runner" if profile_id == "potato-local-verifier" else UNKNOWN)),
                    "cli_version": metadata.get("cli_version", observed.get("cli_version", selected.get("options", {}).get("cli_version", UNKNOWN))),
                    "started": attempt.created_at,
                    "ended": attempt.updated_at if attempt.state not in {AttemptState.CREATED, AttemptState.RUNNING, AttemptState.STOPPING} else UNKNOWN,
                    "duration_seconds": _seconds(attempt.created_at, attempt.updated_at) if attempt.state not in {AttemptState.CREATED, AttemptState.RUNNING, AttemptState.STOPPING} else UNKNOWN,
                    "status": attempt.state.value,
                    "retries": retry_count,
                    "error_category": category,
                    "error": raw_error,
                    "usage": usage,
                    "launched": launched,
                }
            )

    artifact_states = {
        artifact.id: _artifact_applicable(store, artifact, base_commit)
        for artifact in artifact_records
    }
    artifacts = [
        {
            "id": artifact.id,
            "kind": artifact.kind.value,
            "producer_attempt": artifact.attempt_id or UNKNOWN,
            "hash": artifact.metadata.get("sha256", UNKNOWN),
            "base_commit": artifact.metadata.get("base_commit")
            or artifact.metadata.get("manifest", {}).get("base_commit")
            or base_commit,
            "applicable": artifact_states[artifact.id],
            "stale": not artifact_states[artifact.id],
            "authoritative": (
                artifact.attempt_id is None
                or artifact.task_id is None
                or (
                    store.get_latest_attempt(artifact.task_id) is not None
                    and store.get_latest_attempt(artifact.task_id).id == artifact.attempt_id
                )
            ),
            "role": artifact.metadata.get("role", UNKNOWN),
        }
        for artifact in artifact_records
    ]

    verification_rows: list[dict[str, Any]] = []
    # Vérifications rouges remplacées par une réparation revérifiée au vert :
    # listées dans le rapport, elles ne décident plus de la conclusion.
    from verification_repair import superseded_verifications

    run_tasks = store.list_tasks(run.id)
    superseded_steps = superseded_verifications(
        run_tasks, lambda task: task.step.value if hasattr(task.step, "value") else str(task.step)
    )
    superseded_task_ids = {
        task.id for task in run_tasks
        if (task.step.value if hasattr(task.step, "value") else str(task.step))
        in superseded_steps
    }
    for verification in verification_records:
        details = verification.details
        artifact_id = details.get("artifact_id") or details.get("candidate_artifact_id")
        evidence = [
            artifact.id
            for artifact in artifact_records
            if artifact.kind is ArtifactKind.EVIDENCE
            and artifact.metadata.get("verification_id") == verification.id
        ]
        verification_rows.append(
            {
                "id": verification.id,
                "attempt_id": verification.attempt_id or UNKNOWN,
                "kind": verification.kind.value,
                "check": details.get("phase")
                or details.get("recipe", {}).get("id")
                or verification.kind.value,
                "target_artifact": artifact_id or UNKNOWN,
                "recipe": details.get("recipe", UNKNOWN),
                "recipe_digest": details.get("recipe_digest", UNKNOWN),
                "verifier": details.get("verifier_profile")
                or details.get("reviewer_profile")
                or ("potato-core" if verification.kind is VerificationKind.POLICY else UNKNOWN),
                "verdict": verification.verdict.value,
                "required": bool(details.get("required", True)),
                "reason": details.get("reason", UNKNOWN),
                "evidence": evidence or details.get("evidence_refs", []),
                "applicable": _verification_applicable(
                    store, verification, artifact_by_id, artifact_states, base_commit
                ),
                "superseded": verification.task_id in superseded_task_ids,
            }
        )

    producer_by_artifact = {
        artifact.id: artifact.attempt_id for artifact in artifact_records
    }
    for execution in executions:
        related_business = [
            item
            for item in verification_rows
            if item["kind"] != VerificationKind.POLICY.value
            and item["required"]
            and (
                item["attempt_id"] == execution["attempt_id"]
                or producer_by_artifact.get(item["target_artifact"])
                == execution["attempt_id"]
            )
        ]
        execution["outcome_verified"] = (
            all(
                item["verdict"] == "passed" and item["applicable"]
                for item in related_business
            )
            if related_business
            else UNKNOWN
        )

    resources: dict[tuple[str, str], dict[str, Any]] = {}
    for execution in executions:
        if not execution["launched"]:
            continue
        key = (execution["provider"], execution["profile"])
        resource_profile = profiles.get(str(execution["profile"]), {})
        resource_options = resource_profile.get("options", {})
        quota = (
            resource_options.get("quota", {})
            if isinstance(resource_options, Mapping)
            else {}
        )
        if not isinstance(quota, Mapping):
            quota = {}
        item = resources.setdefault(
            key,
            {
                "provider": execution["provider"],
                "profile": execution["profile"],
                "account": resource_profile.get("auth_ref", UNKNOWN),
                "executions": 0,
                "retries": 0,
                "max_concurrency_observed": 0,
                "max_concurrency_configured": quota.get(
                    "max_concurrency", UNKNOWN
                ),
                "account_max_concurrency_configured": quota.get(
                    "account_max_concurrency", UNKNOWN
                ),
                "rate_limit_errors": 0,
                "provider_unavailable_errors": 0,
                "verified_outcomes": 0,
                "unverified_outcomes": 0,
                "usage": UNKNOWN,
                "api_cost": UNKNOWN,
            },
        )
        item["executions"] += 1
        item["retries"] += execution["retries"]
        if execution["error_category"] == ErrorCategory.RATE_LIMITED.value:
            item["rate_limit_errors"] += 1
        if execution["error_category"] == ErrorCategory.PROVIDER_UNAVAILABLE.value:
            item["provider_unavailable_errors"] += 1
        if execution["outcome_verified"] is True:
            item["verified_outcomes"] += 1
        elif execution["outcome_verified"] is False:
            item["unverified_outcomes"] += 1
        if execution["usage"] != UNKNOWN:
            item["usage"] = execution["usage"]
    for key, resource in resources.items():
        intervals = [
            execution for execution in executions
            if (execution["provider"], execution["profile"]) == key
            and execution["ended"] != UNKNOWN
        ]
        points: list[tuple[str, int]] = []
        for execution in intervals:
            points.extend(((execution["started"], 1), (execution["ended"], -1)))
        active = maximum = 0
        for _, delta in sorted(points, key=lambda point: (point[0], point[1])):
            active += delta
            maximum = max(maximum, active)
        resource["max_concurrency_observed"] = maximum

    human_events = [
        {
            "event": event.event_type,
            "at": event.created_at,
            "details": event.payload,
        }
        for event in events
        if any(word in event.event_type for word in ("cancel", "approval", "manual", "human"))
    ]
    conclusion = _conclusion(
        store, run, artifacts, verification_rows, error_categories
    )
    routing = _routing(run)
    if not routing["chosen_profiles"]:
        routing["chosen_profiles"] = sorted(
            {item["profile"] for item in executions if item["profile"] != UNKNOWN}
        )
    return {
        "run": {
            "id": run.id,
            "request": run.spec.get("request", UNKNOWN),
            "workflow": run.spec.get(
                "workflow", run.config.get("workflow", UNKNOWN)
            ),
            "topology": routing["topology"],
            "base_commit": base_commit,
            "started": run.created_at,
            "ended": ended,
            "duration_seconds": _seconds(run.created_at, run.updated_at) if terminal else UNKNOWN,
            "state": run.state.value,
            "final_state": conclusion["status"],
            "spec_digest": run.spec_digest,
        },
        "routing": routing,
        "execution": executions,
        "artifacts": artifacts,
        "verifications": verification_rows,
        "resource_quota": sorted(resources.values(), key=lambda item: (item["provider"], item["profile"])),
        "budget": budget_status,
        "evidence_contracts": _evidence_contract_status(run, verification_records, budget_status),
        "decision_journal": store.list_decisions(run_id),
        "qualifications": [
            {"profile_id": profile_id,
             "declared": profile.get("options", {}).get("qualifications", {}),
             "qualification_labels": {
                 role: ("validated" if profile.get("qualification_source") == "validated"
                        else "declared")
                 for role in profile.get("options", {}).get("qualifications", {})
             },
             "validated": sorted(name for name, status in profile.get("capabilities", {}).items()
                                 if status == "validated")}
            for profile_id, profile in sorted(profiles.items())
        ],
        "human": {
            "interventions": human_events,
            "manual_corrections": [
                item for item in human_events if "manual" in item["event"]
            ],
        },
        "conclusion": conclusion,
    }


def _applicability_label(applicable: object) -> str:
    if applicable is True:
        return "applicable"
    if applicable is False:
        return "not applicable"
    return "applicability undetermined"


def _axes_line(conclusion: Mapping[str, Any]) -> str:
    return (
        f"{conclusion['execution']} / {conclusion['result']['status']} / "
        f"{_applicability_label(conclusion['delivery']['applicable'])}"
    )


def render_run_report(report: Mapping[str, Any]) -> str:
    """Rend le même rapport sous une forme compacte lisible par un humain."""

    run = report["run"]
    routing = report["routing"]
    lines = [
        "RUN",
        f"request: {run['request']}",
        f"workflow/topology: {run['workflow']} / {run['topology']}",
        f"base_commit: {run['base_commit']}",
        f"started/ended/duration: {run['started']} / {run['ended']} / {run['duration_seconds']}",
        f"final: {run['final_state']}",
        f"execution/result/delivery: {_axes_line(report['conclusion'])}",
        "",
        "ROUTING",
        f"task_type/complexity/risk: {routing['task_type']} / {routing['complexity']} / {routing['risk']}",
        f"profiles: {', '.join(routing['chosen_profiles']) or UNKNOWN}",
        f"reason: {routing['reason']}",
        "",
        "EXECUTION",
    ]
    for item in report["execution"]:
        lines.append(
            f"- {item['task']} #{item['attempt_id']}: {item['profile']} "
            f"{item['provider']}/{item['family']}/{item['model']} "
            f"status={item['status']} retries={item['retries']} error={item['error_category']}"
            + (f" PROFILE_MISMATCH announced={item['announced_profile']}"
               if item.get("announced_profile") else "")
        )
    lines.extend(("", "ARTIFACTS"))
    for item in report["artifacts"]:
        lines.append(
            f"- {item['id']} hash={item['hash']} base={item['base_commit']} "
            f"applicable={item['applicable']} stale={item['stale']}"
        )
    lines.extend(("", "VERIFICATIONS"))
    for item in report["verifications"]:
        lines.append(
            f"- {item['check']}: {item['verdict']} target={item['target_artifact']} "
            f"applicable={item['applicable']}"
        )
    lines.extend(("", "RESOURCE / QUOTA"))
    for item in report["resource_quota"]:
        lines.append(
            f"- {item['provider']}/{item['profile']}: executions={item['executions']} "
            f"retries={item['retries']} concurrency={item['max_concurrency_observed']} "
            f"usage={item['usage']} "
            f"api_cost={item['api_cost']}"
        )
    lines.extend(("", "BUDGET", json.dumps(report["budget"], ensure_ascii=False, sort_keys=True)))
    lines.extend(("", "EVIDENCE CONTRACTS"))
    for item in report["evidence_contracts"]:
        lines.append(f"- {item['requirement_id']}: {item['status']} hold={item['hold_state']}")
    lines.extend(("", "DECISION JOURNAL"))
    for item in report["decision_journal"]:
        lines.append(f"- {item['decision_type']}: {item['payload']}")
    lines.extend(("", "QUALIFICATIONS"))
    for item in report["qualifications"]:
        lines.append(f"- {item['profile_id']}: qualification_labels={item['qualification_labels']} "
                     f"validated_capabilities={item['validated']}")
    lines.extend(
        (
            "",
            "HUMAN",
            f"interventions: {len(report['human']['interventions'])}",
            "",
            "CONCLUSION",
            f"execution: {report['conclusion']['execution']}",
            f"result: {report['conclusion']['result']['status']}"
            f" ({', '.join(report['conclusion']['result']['why'])})",
            f"delivery: {_applicability_label(report['conclusion']['delivery']['applicable'])}"
            f" / {report['conclusion']['delivery']['status']}"
            f" ({', '.join(report['conclusion']['delivery']['why'])})",
            f"{report['conclusion']['status']}: {', '.join(report['conclusion']['why'])}",
        )
    )
    return "\n".join(lines)
