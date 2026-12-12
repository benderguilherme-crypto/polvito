"""`potato inspect` : le plan de contrôle rendu lisible, sans seconde autorité.

L'inspection ne recalcule aucune conclusion et n'arbitre rien. Elle assemble,
étape par étape, ce que le store, le governor et les rapports de run ont déjà
écrit, puis l'organise en huit sections stables. Toute donnée absente reste
`unknown` : aucune case n'est remplie par déduction.
"""

from __future__ import annotations

from typing import Any, Callable, Mapping, Sequence

from mission import REPAIR, plan_from_dict
from views import INSPECTION_VIEW, STATES, UNKNOWN, stage_label, stage_state

# Clés du rapport de run qui désignent un compte ou une référence
# d'authentification. Elles ne sortent jamais d'une vue produit.
SENSITIVE_KEYS = frozenset({"account", "auth_ref", "endpoint", "provider_model_ref"})


def sanitize_report(
    report: Mapping[str, Any], *, roles: Mapping[str, str] | None = None,
    selection_evidence: Sequence[Mapping[str, Any]] = (),
    swarm_events: Sequence[Mapping[str, Any]] = (),
    ledger: Sequence[Mapping[str, Any]] = (),
    swarm_observations: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Rapport de run rendu sûr et enrichi du rôle d'exécution déjà persisté."""
    from redaction import redact_sensitive

    safe = redact_sensitive(_strip(report))
    for execution in safe.get("execution", []):
        execution["execution_role"] = (roles or {}).get(
            execution.get("attempt_id"), UNKNOWN
        )
    safe["selection_evidence"] = [dict(item) for item in selection_evidence]
    safe["swarm_events"] = [dict(item) for item in swarm_events]
    safe["ledger"] = [_strip(dict(item)) for item in ledger]
    safe["swarm_observations"] = dict(swarm_observations or {})
    return safe


def _strip(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            key: _strip(item) for key, item in value.items()
            if key not in SENSITIVE_KEYS
        }
    if isinstance(value, (list, tuple)):
        return [_strip(item) for item in value]
    return value


def _invocations(report: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Une ligne par invocation réellement lancée, avec sa raison de choix."""
    decisions = report.get("selection_evidence", [])
    rows = []
    for execution in report.get("execution", []):
        if not execution.get("launched"):
            continue
        profile_id = execution.get("profile", UNKNOWN)
        decision = next(
            (item for item in decisions if item.get("selected") == profile_id),
            None,
        )
        rows.append({
            "attempt_id": execution.get("attempt_id", UNKNOWN),
            "execution_role": execution.get("execution_role", UNKNOWN),
            "task": execution.get("task", UNKNOWN),
            "selected": {
                "profile_id": profile_id,
                "provider": execution.get("provider", UNKNOWN),
                "family": execution.get("family", UNKNOWN),
                "model": execution.get("model", UNKNOWN),
            },
            "status": execution.get("status", UNKNOWN),
            "error_category": execution.get("error_category"),
            "outcome_verified": execution.get("outcome_verified", UNKNOWN),
            "selection": _selection_row(decision),
        })
    return rows


def _selection_row(decision: Mapping[str, Any] | None) -> dict[str, Any]:
    if decision is None:
        return {
            "recorded": False,
            "why": "no selection decision is recorded for this invocation",
        }
    merits = decision.get("merits", [])
    return {
        "recorded": True,
        "role": decision.get("role", UNKNOWN),
        "policy": decision.get("policy", UNKNOWN),
        "confidence": decision.get("confidence", UNKNOWN),
        "snapshot_id": decision.get("snapshot_id", UNKNOWN),
        "candidates": list(decision.get("ranked", [])),
        "excluded": [dict(item) for item in decision.get("excluded", [])],
        "rationale": list(decision.get("rationale", [])),
        "performance": [
            {"profile_id": item.get("profile_id", UNKNOWN),
             "data_sufficiency": item.get("data_sufficiency", UNKNOWN),
             "quality": item.get("quality"),
             "quality_interval": item.get("quality_interval"),
             "provider_reliability": item.get("provider_reliability"),
             "declared_qualification": item.get("declared_qualification")}
            for item in merits
        ],
    }


def _orchestration(stage: Any, report: Mapping[str, Any] | None) -> dict[str, Any]:
    planned = [dict(unit) for unit in stage.specialist_units]
    started, finished, synthesis = [], [], []
    for event in (report or {}).get("swarm_events", []):
        kind = event.get("event")
        payload = event.get("details") or {}
        if kind == "swarm.unit_started":
            started.append({"unit_id": payload.get("unit_id", UNKNOWN),
                            "profile_id": payload.get("profile_id", UNKNOWN),
                            "wave": payload.get("wave", UNKNOWN)})
        elif kind == "swarm.unit_finished":
            finished.append({"unit_id": payload.get("unit_id", UNKNOWN),
                             "status": payload.get("status", UNKNOWN),
                             "error_code": payload.get("error_code")})
        elif kind.startswith("swarm.synthesis"):
            synthesis.append({"event": kind,
                              "profile_id": payload.get("profile_id", UNKNOWN)})
    # Le fan-out s'exécute parfois dans une base voisine : son exécution est
    # alors lue sur l'étape elle-même. Sans aucune de ces deux traces, l'unité
    # reste `unknown` — jamais « non exécutée » par défaut.
    observed = (report or {}).get("swarm_observations", {}) or {}
    started_ids = {item["unit_id"] for item in started}
    for unit in planned:
        identifier = unit.get("id")
        if identifier in started_ids:
            unit["executed"] = True
        elif observed:
            unit["executed"] = identifier in observed
            unit["observed_output"] = observed.get(identifier, "none")
        else:
            unit["executed"] = UNKNOWN
    return {
        "topology": (report or {}).get("routing", {}).get("topology", UNKNOWN),
        "specialists_planned": planned,
        "specialists_started": started,
        "specialists_finished": finished,
        "specialists_observed": dict(observed),
        "synthesis": synthesis,
    }


def _verification(report: Mapping[str, Any] | None) -> dict[str, Any]:
    rows = (report or {}).get("verifications", [])
    contracts = (report or {}).get("evidence_contracts", [])
    return {
        "required_checks": [
            {"check": item["check"], "kind": item["kind"], "verdict": item["verdict"],
             "applicable": item["applicable"], "verifier": item["verifier"],
             "reason": item["reason"]}
            for item in rows if item.get("required")
        ],
        "optional_checks": [
            {"check": item["check"], "kind": item["kind"], "verdict": item["verdict"]}
            for item in rows if not item.get("required")
        ],
        "executed_but_not_applicable": [
            item["check"] for item in rows if item.get("applicable") is not True
        ],
        "declared_but_unsatisfied": [
            {"requirement_id": item["requirement_id"], "method": item["method"],
             "status": item["status"], "hold_state": item["hold_state"]}
            for item in contracts if item["status"] != "passed"
        ],
        "independent_review": [
            {"check": item["check"], "verdict": item["verdict"],
             "verifier": item["verifier"]}
            for item in rows if item["kind"] == "review"
        ],
    }


def _evidence(report: Mapping[str, Any] | None,
              findings: Mapping[str, Any]) -> dict[str, Any]:
    artifacts = (report or {}).get("artifacts", [])
    contracts = (report or {}).get("evidence_contracts", [])
    unknowns = sorted({
        f"{item['provider']}/{item['profile']}: usage"
        for item in (report or {}).get("resource_quota", [])
        if item.get("usage") == UNKNOWN
    })
    return {
        "artifacts": [
            {"id": item["id"], "kind": item["kind"], "hash": item["hash"],
             "base_commit": item["base_commit"], "applicable": item["applicable"],
             "stale": item["stale"], "authoritative": item["authoritative"],
             "role": item["role"]}
            for item in artifacts
        ],
        "sources": [
            {"requirement_id": item["requirement_id"], "method": item["method"],
             "status": item["status"]}
            for item in contracts
        ],
        "findings": dict(findings),
        "unknowns": unknowns,
        "contradictions": [
            item["requirement_id"] for item in contracts
            if item["status"] == "contradictory"
        ],
    }


def _epistemic(findings: Mapping[str, Any],
               synthesis: Mapping[str, Any] | None) -> dict[str, Any]:
    """Qui a décidé quoi : les trois blocs locaux, puis les décisions globales.

    La séparation est la donnée la plus importante de ce read model. Un fait
    local vrai n'est pas une cause, et une question qu'un spécialiste n'a pas
    pu fermer n'est pas facultative pour autant : c'est la synthèse qui
    tranche, et cette vue dit explicitement qui a tranché.
    """
    from memory_promotion import causal_status

    decisions = synthesis or {}
    hypotheses = [dict(item) for item in decisions.get("global_hypotheses", ()) or ()]
    questions = [dict(item) for item in decisions.get("required_questions", ()) or ()]
    # Une cause a-t-elle été établie ? La vue le dit au lieu de laisser le
    # lecteur compter les statuts lui-même.
    status, why = causal_status(decisions)
    return {
        "report_version": findings.get("report_version", UNKNOWN),
        "local": {
            "decided_by": "specialist",
            "facts": [dict(item) for item in findings.get("established", ()) or ()],
            "unsupported": [
                dict(item) for item in findings.get("unsupported", ()) or ()
            ],
            "assessments": [
                dict(item) for item in findings.get("local_assessments", ()) or ()
            ],
            "ruled_out_locally": [
                dict(item) for item in findings.get("ruled_out", ()) or ()
            ],
            "open_questions": [
                dict(item) for item in findings.get("open_questions", ()) or ()
            ],
        },
        "global": {
            "decided_by": "synthesis",
            "authoritative": bool(decisions.get("verified")),
            "causal_status": status,
            "causal_status_why": why,
            "hypotheses": hypotheses,
            "required_questions": questions,
            "supported": [
                item.get("hypothesis") for item in hypotheses
                if str(item.get("status", "")).lower() == "supported"
            ],
            "refuted": [
                item.get("hypothesis") for item in hypotheses
                if str(item.get("status", "")).lower() == "refuted"
            ],
            "required": [
                item.get("question") for item in questions
                if item.get("required_for_conclusion")
            ],
        },
    }


def _adaptation(store: Any, mission_id: str,
                plan: Any) -> dict[str, Any]:
    """Ce que l'adaptation a observé, décidé, écarté — et ce qu'elle a coûté.

    Une décision d'adaptation ne consomme aucune invocation : seule l'action
    retenue peut dépenser, et elle apparaît alors dans le budget de l'étape
    qui l'a exécutée.
    """
    reader = getattr(store, "list_adaptive_decisions", None)
    decisions = list(reader(mission_id)) if callable(reader) else []
    envelope = plan.adaptive
    return {
        "enabled": envelope.enabled,
        "authority": {
            "allowed_actions": list(envelope.allowed_actions),
            "max_adaptive_specialists": envelope.max_adaptive_specialists,
            "specialist_envelope": envelope.specialist_envelope,
            "memory_enabled": envelope.memory_enabled,
            "pre_authorized_experiments": len(envelope.experiments),
        },
        "decisions": [
            {
                "decision_id": item.get("decision_id", UNKNOWN),
                "sequence": item.get("sequence"),
                "run_id": item.get("run_id"),
                "trigger": item.get("trigger", UNKNOWN),
                "selected_action": item.get("selected_action", UNKNOWN),
                "purpose": item.get("purpose", UNKNOWN),
                "rationale": item.get("rationale", UNKNOWN),
                "baseline_next_action": item.get("baseline_next_action", UNKNOWN),
                "strategy_changed": item.get("strategy_changed", False),
                "change_reason": item.get("change_reason", UNKNOWN),
                "expected_information_gain": item.get(
                    "expected_information_gain_description", UNKNOWN),
                "candidates": list(item.get("candidate_actions", ())),
                "excluded": [dict(entry)
                             for entry in item.get("excluded_actions", ())],
                "budget_before": item.get("budget_before", UNKNOWN),
                "authority_snapshot": dict(item.get("authority_snapshot", {})),
                "scope": list(item.get("action_payload", {}).get("scope", ())),
                "observed": dict(item.get("observed_state_refs", {})),
                "created_at": item.get("created_at", UNKNOWN),
            }
            for item in decisions
        ],
        "provider_calls": 0,
        "strategy_changes": sum(
            1 for item in decisions if item.get("strategy_changed")
        ),
        "additional_actions_triggered": sum(
            1 for item in decisions
            if item.get("selected_action") in {"LAUNCH_SPECIALIST",
                                               "RUN_SMALL_EXPERIMENT",
                                               "ACQUIRE_CONTEXT"}
        ),
    }


def _memory(record: Mapping[str, Any], lookups: Sequence[Mapping[str, Any]]
            ) -> dict[str, Any]:
    """Mémoires consultées, retenues, écartées, puis promues à la fin."""
    outcome = record.get("outcome") or {}
    detail = outcome.get("detail") or {}
    promotion = detail.get("memory") or {}
    considered: list[Mapping[str, Any]] = []
    used: list[Mapping[str, Any]] = []
    rejected: list[Mapping[str, Any]] = []
    for entry in lookups:
        considered.extend(entry.get("entries_considered", []))
        used.extend(entry.get("entries_used", []))
        rejected.extend(entry.get("entries_rejected", []))
    return {
        "queries": len(lookups),
        "considered": considered,
        "used": used,
        "rejected": rejected,
        "promoted": list(promotion.get("promoted", []) or []),
        "not_promoted": list(promotion.get("rejected", []) or []),
        "provider_calls": int(promotion.get("provider_calls", 0) or 0),
    }


def build_run_inspection(
    store: Any, mission_id: str, *,
    report_loader: Callable[[str], Mapping[str, Any] | None],
    memory_lookups: Sequence[Mapping[str, Any]] = (),
    synthesis_loader: Callable[[str], Mapping[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Assemble l'inspection complète d'une mission à partir du seul persisté."""
    record = store.get_mission(mission_id)
    if record is None:
        raise KeyError(mission_id)
    plan = plan_from_dict(record["plan"])
    by_id = {item["stage_id"]: item for item in record["stages"]}
    outcome = record["outcome"] or {}
    results = {item["stage_id"]: item for item in outcome.get("stages", [])}

    reports: dict[str, Mapping[str, Any] | None] = {}
    for stage in plan.stages:
        run_id = by_id.get(stage.id, {}).get("run_id")
        reports[stage.id] = report_loader(run_id) if run_id else None

    stages = []
    intelligence = []
    orchestration = []
    verification = []
    evidence = []
    epistemic = []
    conclusions = []
    spent = 0
    for stage in plan.stages:
        row = by_id.get(stage.id, {})
        report = reports[stage.id]
        result = results.get(stage.id, {})
        spent += int(result.get("invocations", 0) or 0)
        stages.append({
            "id": stage.id, "label": stage_label(stage),
            "methodology": stage.methodology, "task_type": stage.task_type,
            "write_intent": stage.write_intent, "required": stage.required,
            "mandatory_verification": stage.mandatory_verification,
            "approval_required": stage.approval_required,
            "invocation_envelope": stage.invocation_envelope,
            "state": stage_state(row), "run_id": row.get("run_id"),
            "run_state": (report or {}).get("run", {}).get("state", UNKNOWN),
            "invocations": result.get("invocations", 0),
            "recovery": {
                "bound_run": row.get("run_id"),
                "resumable": row.get("state") == "running" and bool(row.get("run_id")),
            },
        })
        intelligence.append({
            "stage_id": stage.id,
            "invocations": _invocations(report or {}),
            "ledger": [dict(item) for item in (report or {}).get("ledger", [])],
            "decisions": [
                _selection_row(item)
                for item in (report or {}).get("selection_evidence", [])
            ],
        })
        orchestration.append({"stage_id": stage.id, **_orchestration(stage, report)})
        verification.append({"stage_id": stage.id, **_verification(report)})
        evidence.append({
            "stage_id": stage.id,
            **_evidence(report, result.get("findings", {}) or {}),
        })
        run_id = row.get("run_id")
        epistemic.append({
            "stage_id": stage.id,
            **_epistemic(
                result.get("findings", {}) or {},
                synthesis_loader(run_id)
                if synthesis_loader is not None and run_id else None,
            ),
        })
        conclusion = result.get("conclusion", {}) or {}
        conclusions.append({
            "stage_id": stage.id,
            "execution": conclusion.get("execution", UNKNOWN),
            "result": conclusion.get("result", {}) or {"status": UNKNOWN, "why": []},
            "delivery": conclusion.get("delivery", {}) or {
                "applicable": UNKNOWN, "status": UNKNOWN, "why": []},
            "verdict": result.get("verdict", UNKNOWN),
            "cause": result.get("cause"),
        })

    repairs = [item for item in results if item == REPAIR]
    return {
        "view": INSPECTION_VIEW,
        "mission": {
            "mission_id": plan.id, "objective": plan.objective,
            "workspace": plan.workspace, "base_commit": plan.base_commit,
            "task_type": plan.task_type,
            "permissions": list(plan.permissions),
            "constraints": dict(plan.constraints),
            "plan_digest": record["plan_digest"], "plan_version": plan.version,
            "stop_conditions": list(plan.stop_conditions),
        },
        "execution": {
            "state": STATES.get(record["state"], record["state"].upper()),
            "stages": stages,
            "current_stage": next(
                (item["stage_id"] for item in record["stages"]
                 if item["state"] in {"pending", "running"}), None,
            ),
        },
        "model_intelligence": intelligence,
        "orchestration": {
            "stages": orchestration,
            "exploration_lenses": [
                dict(axis) for axis in
                (plan.constraints.get("swarm", {}) or {}).get("axes", [])
            ],
            "swarm_decision": (plan.constraints.get("swarm", {}) or {}).get(
                "swarm", UNKNOWN),
            "repairs_executed": len(repairs),
            "maximum_repairs": len([s for s in plan.stages if s.id == REPAIR]),
        },
        "budget": {
            "ceiling_invocations": plan.budget.total_invocations,
            "consumed_invocations": spent,
            "remaining_invocations": plan.budget.total_invocations - spent,
            "mandatory_verification_reserve": plan.budget.verification_reserve,
            "per_stage": [
                {"stage_id": stage.id,
                 "envelope": stage.invocation_envelope,
                 "consumed": results.get(stage.id, {}).get("invocations", 0)}
                for stage in plan.stages
            ],
            "governor_ledger": [
                {"stage_id": stage_id, **dict((reports[stage_id] or {}).get("budget", {}))}
                for stage_id in reports if reports[stage_id] is not None
            ],
            "provider_usage": [
                {"stage_id": stage_id, **dict(item)}
                for stage_id in reports
                for item in (reports[stage_id] or {}).get("resource_quota", [])
            ],
        },
        "evidence": evidence,
        "epistemic": epistemic,
        "verification": verification,
        "adaptation": _adaptation(store, mission_id, plan),
        "memory": _memory(record, memory_lookups),
        "conclusion": {
            "stages": conclusions,
            "mission_outcome": STATES.get(record["state"], record["state"].upper()),
            "cause": outcome.get("cause"),
            "why": dict(outcome.get("detail", {}) or {}),
        },
    }
