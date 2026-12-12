"""Read models de Mission Mode : des projections, jamais une autorité.

Une vue ne décide rien. Elle lit l'état déjà persisté — plan figé, étapes,
conclusions de run, registre du governor — et le présente sous une forme
compréhensible. Le rendu texte et le rendu JSON consomment le même objet, de
sorte qu'aucune des deux sorties ne peut dériver de l'autre.
"""

from __future__ import annotations

from typing import Any, Callable, Mapping, Sequence

from mission import (
    ADAPT, APPROVAL_REQUIRED, BUDGET_EXHAUSTED, DELIVERY_NOT_READY, EXPLORE,
    MAIN, REPAIR, UNDERSTAND, plan_from_dict,
)

UNKNOWN = "unknown"

MISSION_VIEW = "potato.mission.status.v1"
INSPECTION_VIEW = "potato.mission.inspection.v1"
MISSION_LIST_VIEW = "potato.mission.list.v1"
MEMORY_VIEW = "potato.memory.search.v1"
MEMORY_ENTRY_VIEW = "potato.memory.entry.v1"

# États durables de la table `missions`, traduits pour la lecture humaine.
STATES = {
    "running": "RUNNING", "done": "DONE", "needs_approval": "NEEDS_APPROVAL",
    "blocked": "BLOCKED", "cancelled": "CANCELLED",
}

STAGE_LABELS = {
    EXPLORE: "Exploration", UNDERSTAND: "Understanding",
    MAIN: "Change", REPAIR: "Targeted repair",
    ADAPT: "Adaptive investigation",
}

# Chaque cause structurée porte une phrase humaine. La table est fermée : une
# cause inconnue est signalée comme telle et jamais reformulée au jugé.
CAUSE_DETAIL = {
    "verification_failed":
        "a required verification did not pass on the produced change",
    "evidence_insufficient":
        "the stage finished without the verified evidence its contract requires",
    "budget_exhausted":
        "the frozen mission budget cannot fund the next stage and its "
        "mandatory verification reserve",
    "provider_unavailable":
        "the provider was unreachable or refused the call; this says nothing "
        "about the ability of any model",
    "policy_denied":
        "a permission this stage needs was denied by policy",
    "implementation_failed":
        "the stage ran to the end but produced no usable result",
    "stage_not_terminal":
        "the stage never reached a terminal state",
    "approval_required":
        "the stage changes the repository and waits for a human decision",
    "delivery_applicability_unknown":
        "the frozen methodology does not say whether this mission has anything "
        "to deliver",
    "cancelled": "the mission was cancelled by an operator",
    "stage_running_elsewhere":
        "another Polvito process is still executing this stage's run; nothing was "
        "concluded from a run that is still running",
    "adaptive_stop":
        "no pre-authorized action could bring new information within the "
        "frozen budget and authority, so the mission stopped instead of "
        "spending for nothing",
}

# Deux causes ne disent que « ça n'a pas abouti ». Quand la conclusion de run
# nomme un critère plus précis, c'est lui qui décrit le blocage — une étape
# jamais démarrée n'est pas une étape allée jusqu'au bout sans résultat. Une
# cause déjà précise, elle, n'est jamais remplacée.
GENERIC_CAUSES = frozenset({"implementation_failed", "stage_not_terminal"})
CRITERION_DETAIL = {
    "stage_not_started":
        "the stage was refused before it started, and spent nothing",
}

# Causes après lesquelles reprendre ne peut rien changer par lui-même.
UNRESUMABLE = {
    "cancelled": "a cancelled mission is terminal",
    BUDGET_EXHAUSTED: "the mission budget is frozen and cannot be extended",
}


def stage_label(stage: Any) -> str:
    """Nom lisible d'une étape, dérivé de son contrat, pas de son identifiant."""
    if stage.id == MAIN and not stage.write_intent:
        return "Analysis"
    return STAGE_LABELS.get(stage.id, stage.id)


def _read_only_runner(store: Any) -> Any:
    from mission_runner import MissionRunner

    return MissionRunner(store)


def stage_state(row: Mapping[str, Any]) -> str:
    """État lisible d'une étape : une attente d'approbation n'est pas « running ».

    Le store garde `running` pour qu'une reprise relise l'étape au lieu de la
    relancer. Ce détail de reprise n'a aucune raison de traverser l'affichage.
    """
    outcome = row.get("outcome") or {}
    if row.get("state") == "running" and outcome.get("verdict") == "pending_approval":
        return "awaiting approval"
    return row.get("state", UNKNOWN)


def _stage_outcomes(record: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """Résultats d'étape persistés, y compris celui qui attend une approbation.

    Le moteur ignore volontairement une étape en attente : elle sera relue à la
    reprise. La vue, elle, doit montrer ce qui a réellement été dépensé et qui
    l'a produit — sinon le modèle qui a écrit le changement disparaît de
    l'affichage au moment précis où l'on demande à l'humain de le juger.
    """
    return [
        stage["outcome"] for stage in record["stages"]
        if isinstance(stage.get("outcome"), Mapping) and stage["outcome"]
    ]


def _profiles_used(outcomes: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Modèles réellement invoqués, dédupliqués, dans l'ordre d'apparition."""
    rows: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for profile in (item for outcome in outcomes
                    for item in outcome.get("profiles", ())):
        role = str(profile.get("execution_role") or profile.get("role") or UNKNOWN)
        profile_id = str(profile.get("profile_id") or UNKNOWN)
        if (role, profile_id) in seen:
            continue
        seen.add((role, profile_id))
        rows.append({
            "role": role, "profile_id": profile_id,
            "provider": str(profile.get("provider") or UNKNOWN),
            "model": str(profile.get("model") or UNKNOWN),
            "family": str(profile.get("family") or UNKNOWN),
        })
    return rows


def _succeeded_labels(plan: Any, record: Mapping[str, Any]) -> list[str]:
    return [
        stage_label(plan.stage(item["stage_id"]))
        for item in record["stages"] if item["state"] == "succeeded"
    ]


def _approval(plan: Any, detail: Mapping[str, Any],
              record: Mapping[str, Any], cause: str | None) -> dict[str, Any]:
    """Les quatre questions d'un point d'approbation, prises du détail figé."""
    done = _succeeded_labels(plan, record)
    if cause == DELIVERY_NOT_READY:
        effect = (
            "the verified change produced in an isolated workspace becomes part "
            f"of {plan.workspace}"
        )
    elif cause == APPROVAL_REQUIRED:
        permissions = detail.get("expected_effects") or list(plan.permissions)
        effect = "the stage will exercise: " + ", ".join(str(item) for item in permissions)
    else:
        effect = UNKNOWN
    return {
        "ready": detail.get("ready") or (
            "stages already completed and verified: " + ", ".join(done)
            if done else "no stage completed before this approval point"
        ),
        "approval_required": detail.get("missing_action") or detail.get("action") or UNKNOWN,
        "why": detail.get("why_potato_stops") or detail.get("why") or UNKNOWN,
        "effect": effect,
        "resume": detail.get("resume_with") or f"potato resume {plan.id}",
        "stage_id": detail.get("stage_id", UNKNOWN),
    }


def _blocked(plan: Any, record: Mapping[str, Any], status: Mapping[str, Any],
             cause: str | None, detail: Mapping[str, Any]) -> dict[str, Any]:
    """Un blocage nomme ce qui a marché, ce qui a cassé, et s'il peut reprendre."""
    pending = [
        item["stage_id"] for item in record["stages"]
        if item["state"] in {"pending", "running"}
    ]
    if cause in UNRESUMABLE:
        resume = {"possible": False, "condition": UNRESUMABLE[cause]}
    elif not pending:
        resume = {"possible": False,
                  "condition": "every mission stage already reached a terminal state"}
    else:
        resume = {"possible": True,
                  "condition": f"run `potato resume {plan.id}` once the cause above is addressed"}
    outcomes = _stage_outcomes(record)
    verdict = outcomes[-1] if outcomes else {}
    conclusion = verdict.get("conclusion") or {}
    result = conclusion.get("result") or {}
    failed_stage = detail.get("stage_id") or verdict.get("stage_id") or UNKNOWN
    criteria = list(result.get("why") or [])
    precise = next(
        (CRITERION_DETAIL[item] for item in criteria
         if item in CRITERION_DETAIL and cause in GENERIC_CAUSES),
        None,
    )
    return {
        "reason": cause or UNKNOWN,
        "detail": precise or CAUSE_DETAIL.get(
            str(cause), f"no human description is recorded for cause {cause}"
        ),
        "what_succeeded": _succeeded_labels(plan, record) or [],
        "what_failed": {
            "stage_id": failed_stage,
            "criterion": criteria or [str(cause or UNKNOWN)],
        },
        "evidence": sorted({
            str(item["run_id"]) for item in record["stages"] if item["run_id"]
        }),
        "can_resume": resume,
    }


def build_mission_view(store: Any, mission_id: str) -> dict[str, Any]:
    """Vue `potato status` : comprise en quelques secondes, sans invention."""
    record = store.get_mission(mission_id)
    if record is None:
        raise KeyError(mission_id)
    plan = plan_from_dict(record["plan"])
    status = _read_only_runner(store).status(mission_id)
    state = STATES.get(record["state"], record["state"].upper())
    by_id = {item["stage_id"]: item for item in record["stages"]}
    stages = [
        {"id": stage.id, "label": stage_label(stage),
         "state": stage_state(by_id.get(stage.id, {})),
         "run_id": by_id.get(stage.id, {}).get("run_id")}
        for stage in plan.stages
    ]
    outcome = record["outcome"] or {}
    cause = outcome.get("cause")
    detail = outcome.get("detail") or {}
    current = status["current_stage"]
    outcomes = _stage_outcomes(record)
    spent = sum(int(item.get("invocations", 0) or 0) for item in outcomes)
    view = {
        "view": MISSION_VIEW,
        "mission_id": plan.id,
        "objective": plan.objective,
        "state": state,
        "workspace": plan.workspace,
        "base_commit": plan.base_commit,
        "permissions": list(plan.permissions),
        "progress": {
            "completed": len(status["completed_stages"]),
            "total": len(plan.stages),
            "current_stage": current,
            "current_label": (
                stage_label(plan.stage(current)) if current else None
            ),
            "stages": stages,
        },
        "budget": {
            "total_invocations": status["budget"]["total"],
            "spent": spent,
            "remaining": status["budget"]["total"] - spent,
            "verification_reserve": status["budget"]["verification_reserve"],
            # Ni coût ni latence agrégés ne sont mesurés par le plan de
            # contrôle : les afficher reviendrait à les inventer.
            "cost": UNKNOWN,
            "latency_seconds": UNKNOWN,
            "started_at": record.get("created_at", UNKNOWN),
            "updated_at": record.get("updated_at", UNKNOWN),
        },
        "models_used": _profiles_used(outcomes),
        "last_result": _last_result(outcomes),
        "approval": None,
        "blocked": None,
        "delivery": None,
        "next": None,
    }
    pause = _pause(store, record, cause, detail)
    if pause and pause["state"] == "paused":
        state = view["state"] = "PAUSED"
    view["pause"] = pause
    if state == "NEEDS_APPROVAL":
        view["approval"] = _approval(plan, detail, record, cause)
    if state in {"BLOCKED", "CANCELLED"}:
        view["blocked"] = _blocked(plan, record, status, cause, detail)
    if state == "DONE" and detail.get("delivery_applicable") is True:
        view["delivery"] = {
            "applicable": True,
            "note": "a change was produced; `potato inspect` lists its evidence",
        }
    view["adaptation"] = adaptation_summary(store, plan.id)
    view["memory"] = memory_summary(record)
    view["next"] = _next_action(view, plan)
    return view


def adaptation_summary(store: Any, mission_id: str) -> dict[str, Any]:
    """Résumé compact : combien de décisions, la dernière, et son coût réel."""
    reader = getattr(store, "list_adaptive_decisions", None)
    decisions = list(reader(mission_id)) if callable(reader) else []
    last = decisions[-1] if decisions else None
    return {
        "decisions": len(decisions),
        # Une décision d'adaptation ne consomme jamais de fournisseur : seule
        # l'action retenue peut dépenser.
        "provider_calls": 0,
        "strategy_changes": sum(
            1 for item in decisions if item.get("strategy_changed")
        ),
        "last": None if last is None else {
            "trigger": last.get("trigger"),
            "action": last.get("selected_action"),
            "strategy_changed": bool(last.get("strategy_changed")),
            "why": last.get("rationale"),
        },
        "actions": [item.get("selected_action") for item in decisions],
    }


def memory_summary(record: Mapping[str, Any]) -> dict[str, Any]:
    """Ce que la mémoire a apporté et reçu sur cette mission, sans invention."""
    outcome = record.get("outcome") or {}
    detail = outcome.get("detail") or {}
    promotion = detail.get("memory") or {}
    return {
        "promoted": len(promotion.get("promoted", []) or []),
        "not_promoted": len(promotion.get("rejected", []) or []),
        "provider_calls": int(promotion.get("provider_calls", 0) or 0),
    }


def build_memory_search_view(memory_store: Any, lookup: Any) -> dict[str, Any]:
    """Vue `potato memory search` : ce qui sort, ce qui est écarté, pourquoi."""
    del memory_store
    return {
        "view": MEMORY_VIEW,
        "query": lookup.query.as_dict(),
        "used": [item.as_dict() for item in lookup.used],
        "considered": [item.as_dict() for item in lookup.considered],
        "rejected": [dict(item) for item in lookup.rejected],
        "provider_calls": lookup.provider_calls,
    }


def build_memory_entry_view(entry: Any, validity: str) -> dict[str, Any]:
    """Vue `potato memory show` : une entrée, sa preuve et son état réel."""
    from memory import VALIDITY_DETAIL

    data = entry.as_dict()
    data.update({
        "view": MEMORY_ENTRY_VIEW,
        "validity": validity,
        "validity_detail": VALIDITY_DETAIL.get(validity, UNKNOWN),
        "authoritative": validity == "active",
    })
    return data


def _last_result(outcomes: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    verdict = outcomes[-1] if outcomes else None
    if verdict is None:
        return {"stage_id": None, "summary": "no stage has produced a verdict yet"}
    conclusion = verdict.get("conclusion") or {}
    result = conclusion.get("result") or {}
    return {
        "stage_id": verdict.get("stage_id"),
        "verdict": "succeeded" if verdict.get("succeeded") else (
            verdict.get("cause") or "failed"
        ),
        "result_status": result.get("status", UNKNOWN),
        "summary": ", ".join(str(item) for item in (result.get("why") or []))
                   or (verdict.get("cause") or UNKNOWN),
    }


def _pause(store: Any, record: Mapping[str, Any], cause: str | None,
           detail: Mapping[str, Any]) -> dict[str, Any] | None:
    """Pause reprenable (voir run_pause) : demandée pendant l'exécution, puis effective."""
    import run_pause

    if record["state"] == "blocked" and cause == "paused":
        return {"state": "paused", "note": dict(detail)}
    reader = getattr(store, "list_mission_controls", None)
    if (record["state"] in {"pending", "running"} and callable(reader)
            and run_pause.pause_state(reader(record["id"])) == run_pause.REQUESTED):
        return {"state": "requested", "note": None}
    return None


def _next_action(view: Mapping[str, Any], plan: Any) -> dict[str, Any]:
    state = view["state"]
    if state == "PAUSED":
        return {"actor": "human", "action": "resume the paused mission",
                "command": f"potato resume {plan.id}",
                "note": "nothing was delivered or cancelled; finished stages are kept"}
    if state == "RUNNING":
        label = view["progress"]["current_label"] or UNKNOWN
        return {
            "actor": "potato",
            "action": f"continue with stage {label}",
            "command": f"potato status {plan.id}",
            "note": "if no Polvito process is running, `potato resume` picks the "
                    "mission up where it stopped",
        }
    if state == "DONE":
        return {"actor": "none", "action": "nothing — the mission is complete",
                "command": f"potato inspect {plan.id}", "note": None}
    if state == "NEEDS_APPROVAL":
        approval = view["approval"] or {}
        return {"actor": "human", "action": approval.get("approval_required", UNKNOWN),
                "command": approval.get("resume"), "note": approval.get("why")}
    if state == "CANCELLED":
        return {"actor": "none", "action": "nothing — the mission was cancelled",
                "command": f"potato inspect {plan.id}", "note": None}
    blocked = view["blocked"] or {}
    resume = blocked.get("can_resume") or {}
    return {
        "actor": "human",
        "action": blocked.get("detail", UNKNOWN),
        "command": f"potato resume {plan.id}" if resume.get("possible") else None,
        "note": resume.get("condition"),
    }


def build_mission_list(store: Any, *, limit: int = 20) -> dict[str, Any]:
    """Vue `potato runs` : les missions récentes, rien de plus."""
    missions = sorted(
        store.list_missions(), key=lambda item: item["updated_at"], reverse=True
    )
    return {
        "view": MISSION_LIST_VIEW,
        "missions": [
            {"mission_id": item["id"], "objective": item["objective"],
             "state": STATES.get(item["state"], item["state"].upper()),
             "updated_at": item["updated_at"]}
            for item in missions[:limit]
        ],
        "total": len(missions),
    }
