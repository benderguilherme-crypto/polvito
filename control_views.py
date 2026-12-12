"""Les quatre écrans du Control Center, projetés depuis les read models.

Chaque fonction ici assemble et joint ce que `views`, `inspection`,
`catalogs` et la mémoire ont déjà produit. Aucune règle métier n'est
recopiée : un état, une conclusion ou une mesure absente est rapportée telle
quelle, jamais complétée par déduction.
"""

from __future__ import annotations

from collections import Counter
from typing import Any, Mapping, Sequence

from control import (DASHBOARD_VIEW, FILTERS, MEMORY_VIEW, MISSION_VIEW,
                     MISSIONS_VIEW, MODELS_VIEW, NOT_AVAILABLE, NOT_REPORTED,
                     UNKNOWN, VERIFIED_SUCCESS_DEFINITION, WINDOW_LABEL,
                     ControlError, ControlReader, available_actions,
                     elapsed_seconds)

TERMINAL = {"DONE", "BLOCKED", "CANCELLED"}
MEASURED = "measured"
INSUFFICIENT = "insufficient_data"


def _elapsed(view: Mapping[str, Any]) -> float | None:
    budget = view["budget"]
    ended = None if view["state"] == "RUNNING" else budget.get("updated_at")
    return elapsed_seconds(budget.get("started_at"), ended)


def _active_row(view: Mapping[str, Any]) -> dict[str, Any]:
    progress = view["progress"]
    budget = view["budget"]
    return {
        "mission_id": view["mission_id"], "objective": view["objective"],
        "state": view["state"], "current_stage": progress["current_label"] or UNKNOWN,
        "elapsed_seconds": _elapsed(view),
        "invocations": {"used": budget["spent"], "budget": budget["total_invocations"]},
    }


def _attention_rows(views: Sequence[Mapping[str, Any]],
                    catalog: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Ce qui attend une décision humaine, plus les fournisseurs indisponibles."""
    rows = []
    for view in views:
        if view["state"] == "NEEDS_APPROVAL":
            approval = view.get("approval") or {}
            rows.append({
                "kind": "approval", "mission_id": view["mission_id"],
                "objective": view["objective"],
                "detail": approval.get("approval_required", UNKNOWN),
                "why": approval.get("why", UNKNOWN),
            })
        elif view["state"] == "BLOCKED":
            blocked = view.get("blocked") or {}
            rows.append({
                "kind": "blocked", "mission_id": view["mission_id"],
                "objective": view["objective"],
                "detail": blocked.get("reason", UNKNOWN),
                "why": blocked.get("detail", UNKNOWN),
            })
    for profile in catalog.get("profiles", []):
        if profile["availability"] != "available" or \
                profile["health"]["declared"] == "unhealthy":
            rows.append({
                "kind": "provider_unavailable", "mission_id": None,
                "objective": profile["profile_id"],
                "detail": f"{profile['provider']} / {profile['family']}",
                "why": f"availability={profile['availability']} "
                       f"health={profile['health']['declared']}",
            })
    return rows


def _role_statuses(catalog: Mapping[str, Any]) -> dict[str, set[str]]:
    statuses: dict[str, set[str]] = {}
    for profile in catalog.get("profiles", []):
        for row in profile["roles"]:
            statuses.setdefault(row["role"], set()).add(row["status"])
    return statuses


def _model_snapshot(catalog: Mapping[str, Any]) -> dict[str, Any]:
    healthy, unavailable = [], []
    for profile in catalog.get("profiles", []):
        target = (unavailable if profile["availability"] != "available"
                  or profile["health"]["declared"] == "unhealthy" else healthy)
        target.append(profile["profile_id"])
    statuses = _role_statuses(catalog)
    return {
        "healthy_providers": sorted(healthy),
        "unavailable_providers": sorted(unavailable),
        "roles_measured": sorted(k for k, v in statuses.items() if MEASURED in v),
        "roles_needing_calibration": sorted(
            k for k, v in statuses.items() if MEASURED not in v),
    }


def _memory_snapshot(memory: Mapping[str, Any]) -> dict[str, Any]:
    counts = Counter(row["validity"] for row in memory["rows"])
    recent = sorted(memory["rows"], key=lambda item: item["created_at"],
                    reverse=True)[:3]
    return {
        "available": memory["available"], "note": memory.get("note"),
        "workspace": memory["workspace"],
        "active": counts.get("active", 0), "stale": counts.get("stale", 0),
        "invalidated": counts.get("invalidated", 0),
        "superseded": counts.get("superseded", 0),
        "recent": [{"memory_id": item["memory_id"], "kind": item["kind"],
                    "statement": item["statement"], "validity": item["validity"]}
                   for item in recent],
    }


def _signals(catalog: Mapping[str, Any], views: Sequence[Mapping[str, Any]],
             snapshot: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Trois lignes au plus, calculées uniquement depuis des données lues."""
    # « Le mieux mesuré » veut dire le mieux observé, pas le plus performant :
    # classer d'abord sur le nombre d'échantillons évite de présenter une
    # réussite élevée sur deux essais comme la meilleure connaissance acquise.
    best = None
    for profile in catalog.get("profiles", []):
        for row in profile["roles"]:
            if row["status"] != MEASURED:
                continue
            key = (row["sample_count"] or 0, row["success_rate"] or 0)
            if best is None or key > best[0]:
                best = (key, profile["profile_id"], row)
    if best is None:
        measured = {"signal": "most measured role", "measured": False,
                    "detail": "no role has measured data yet; selection still "
                              "ranks on declared qualifications"}
    else:
        _, profile_id, row = best
        samples = row["sample_count"]
        rate = row["success_rate"]
        measured = {
            "signal": "most measured role", "measured": True,
            "detail": f"{profile_id} on role {row['role']}: "
                      + (f"n={samples}" if samples else "an unreported sample count")
                      + (f", success {rate:.0%}" if rate is not None
                         else ", no success rate reported"),
        }
    pending = snapshot["roles_needing_calibration"]
    calibration = {
        "signal": "calibration gap", "measured": bool(pending),
        "detail": (f"{len(pending)} role(s) have no measured evidence: "
                   + ", ".join(pending[:6]) + ("…" if len(pending) > 6 else ""))
        if pending else "every known role carries measured evidence",
    }
    causes = Counter(
        (view.get("blocked") or {}).get("reason", UNKNOWN)
        for view in views if view["state"] == "BLOCKED"
    )
    top = causes.most_common(1)
    blocking = {
        "signal": "frequent blocking cause", "measured": bool(top),
        "detail": (f"{top[0][0]} — {top[0][1]} mission(s) in this window"
                   if top else "no mission is blocked in this window"),
    }
    return [measured, calibration, blocking]


def build_dashboard(reader: ControlReader) -> dict[str, Any]:
    """Écran principal : compréhensible en quelques secondes, sans invention."""
    views = reader.mission_views()
    catalog = reader.model_catalog()
    memory = reader.memory_entries()
    states = Counter(view["state"] for view in views)
    terminal = [view for view in views if view["state"] in TERMINAL]
    verified = [
        view for view in terminal
        if view["state"] == "DONE"
        and (view["last_result"] or {}).get("result_status") == "verified"
    ]
    durations = [value for value in (_elapsed(view) for view in terminal)
                 if value is not None]
    snapshot = _model_snapshot(catalog)
    return {
        "view": DASHBOARD_VIEW,
        "window": {"label": WINDOW_LABEL, "missions": len(views)},
        "kpis": {
            "active_missions": states.get("RUNNING", 0),
            "verified_success": {
                "numerator": len(verified), "denominator": len(terminal),
                "percent": (round(100 * len(verified) / len(terminal))
                            if terminal else None),
                "definition": VERIFIED_SUCCESS_DEFINITION,
            },
            "needs_approval": states.get("NEEDS_APPROVAL", 0),
            "blocked": states.get("BLOCKED", 0),
            "avg_duration": {
                "seconds": (sum(durations) / len(durations)) if durations else None,
                "sample": len(durations),
            },
            "invocations": {
                "used": sum(view["budget"]["spent"] for view in views),
                "budget": sum(view["budget"]["total_invocations"] for view in views),
            },
            "cost": {"available": False, "note": NOT_REPORTED},
        },
        "active": [_active_row(view) for view in views if view["state"] == "RUNNING"],
        "attention": _attention_rows(views, catalog),
        "intelligence": {
            "models": snapshot, "memory": _memory_snapshot(memory),
            "signals": _signals(catalog, views, snapshot),
        },
    }


def build_missions(reader: ControlReader, state: str = "all") -> dict[str, Any]:
    """Liste des missions récentes, filtrée par un état connu et rien d'autre."""
    if state not in FILTERS:
        raise ControlError(f"unknown filter: {state}", status=400)
    wanted = FILTERS[state]
    plans = reader.mission_plans()
    rows = []
    for view in reader.mission_views():
        if wanted is not None and view["state"] != wanted:
            continue
        plan = plans.get(view["mission_id"], {})
        rows.append({
            "mission_id": view["mission_id"], "objective": view["objective"],
            "state": view["state"],
            "task_type": plan.get("task_type", UNKNOWN),
            "methodology": plan.get("methodology", UNKNOWN),
            "current_stage": _current_stage(view),
            "models": sorted({item["profile_id"] for item in view["models_used"]}),
            "invocations": {"used": view["budget"]["spent"],
                            "budget": view["budget"]["total_invocations"]},
            "duration_seconds": _elapsed(view),
            "updated_at": view["budget"]["updated_at"],
        })
    return {"view": MISSIONS_VIEW, "filter": state,
            "filters": sorted(FILTERS), "missions": rows}


def _current_stage(view: Mapping[str, Any]) -> str | None:
    """L'étape en cours, ou la dernière qui a conclu. Jamais « unknown ».

    Une mission terminée n'a pas d'étape courante : le dire est exact, alors
    qu'afficher `unknown` laisserait croire qu'on n'a pas su la lire.
    """
    if view["progress"]["current_label"]:
        return view["progress"]["current_label"]
    concluded = [stage for stage in view["progress"]["stages"]
                 if stage["state"] in {"succeeded", "failed", "awaiting approval"}]
    return concluded[-1]["label"] if concluded else None


def _timeline(inspection: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Les étapes du plan figé, dans l'ordre, avec ce qu'elles ont conclu."""
    conclusions = {item["stage_id"]: item
                   for item in inspection["conclusion"]["stages"]}
    rows = []
    for stage in inspection["execution"]["stages"]:
        conclusion = conclusions.get(stage["id"], {})
        rows.append({
            "stage_id": stage["id"], "label": stage["label"],
            "state": stage["state"], "run_id": stage["run_id"],
            "invocations": stage["invocations"],
            "methodology": stage["methodology"],
            "approval_required": stage["approval_required"],
            "conclusion": {
                "execution": conclusion.get("execution", UNKNOWN),
                "result": conclusion.get("result", {}) or {},
                "delivery": conclusion.get("delivery", {}) or {},
                "cause": conclusion.get("cause"),
            },
        })
    return rows


def _models_used(status: Mapping[str, Any],
                 inspection: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Modèles réellement invoqués, avec la raison figée de leur choix.

    La source est la ligne d'invocation de l'inspection : elle porte le rôle
    d'exécution canonique, le profil résolu et la décision de sélection. Un
    profil que seule l'étape connaît est ajouté ensuite, sans raison inventée ;
    un profil resté `unknown` n'ouvre aucune ligne supplémentaire, car c'est
    la même invocation vue avec moins de résolution.
    """
    rows: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for stage in inspection["model_intelligence"]:
        for invocation in stage["invocations"]:
            selected = invocation["selected"]
            key = (invocation["execution_role"], selected["profile_id"])
            if key in seen:
                continue
            seen.add(key)
            selection = invocation["selection"]
            if selection.get("recorded"):
                rationale = "; ".join(selection.get("rationale", [])) or UNKNOWN
                reason = f"{selection.get('confidence', UNKNOWN)} — {rationale}"
            else:
                reason = selection.get("why", UNKNOWN)
            rows.append({
                "role": invocation["execution_role"],
                "profile_id": selected["profile_id"],
                "provider": selected["provider"], "family": selected["family"],
                "model": selected["model"], "reason": reason,
            })
    known = {profile for _, profile in seen}
    for item in status["models_used"]:
        if item["profile_id"] in known or item["profile_id"] == UNKNOWN:
            continue
        rows.append({**item, "reason":
                     "reported by the stage; no invocation row carries a "
                     "selection decision for it"})
    return rows


def _swarm(inspection: Mapping[str, Any]) -> list[dict[str, Any]] | None:
    """Spécialistes réellement exécutés. Un swarm seulement planifié n'en est pas un."""
    rows = []
    for stage in inspection["orchestration"]["stages"]:
        finished = {item["unit_id"]: item for item in stage["specialists_finished"]}
        started = {item["unit_id"]: item for item in stage["specialists_started"]}
        for unit in stage["specialists_planned"]:
            if unit.get("executed") is not True:
                continue
            identifier = unit.get("id", UNKNOWN)
            rows.append({
                "stage_id": stage["stage_id"], "unit_id": identifier,
                "scope": unit.get("objective") or unit.get("scope") or UNKNOWN,
                # Le profil préféré du plan n'est pas le modèle qui a tourné :
                # seule la trace de démarrage le nomme.
                "profile_id": started.get(identifier, {}).get(
                    "profile_id", UNKNOWN),
                "status": finished.get(identifier, {}).get(
                    "status", unit.get("observed_output", UNKNOWN)),
            })
    return rows or None


def _swarm_planned(inspection: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Unités figées au plan dont l'exécution n'est pas prouvée sur cette étape.

    Le dire est plus honnête que ne rien dire : un swarm planifié dont la
    trace ne revient pas n'est ni un swarm exécuté ni un swarm absent.
    """
    return [
        {"stage_id": stage["stage_id"],
         "units": [unit.get("id", UNKNOWN) for unit in stage["specialists_planned"]
                   if unit.get("executed") is not True]}
        for stage in inspection["orchestration"]["stages"]
        if any(unit.get("executed") is not True
               for unit in stage["specialists_planned"])
    ]


def _verification(inspection: Mapping[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for stage in inspection["verification"]:
        required = stage["required_checks"]
        rows.append({
            "stage_id": stage["stage_id"],
            "applicable": [item for item in required if item["applicable"] is True],
            "not_executed": [
                item for item in required
                if item["applicable"] is True
                and item["verdict"] not in {"passed", "failed"}
            ],
            "executed_but_not_applicable": stage["executed_but_not_applicable"],
            "declared_but_unsatisfied": stage["declared_but_unsatisfied"],
            "independent_review": stage["independent_review"],
        })
    return rows


def _evidence(inspection: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Seulement ce qui se lit d'un coup d'œil : faits, sources, contradictions."""
    rows = []
    for stage, epistemic in zip(inspection["evidence"], inspection["epistemic"]):
        rows.append({
            "stage_id": stage["stage_id"],
            "key_findings": [item.get("statement", UNKNOWN)
                             for item in epistemic["local"]["facts"]][:8],
            "sources": stage["sources"][:8],
            "contradictions": stage["contradictions"],
            "unresolved": [item.get("question", UNKNOWN)
                           for item in epistemic["local"]["open_questions"]][:8],
            "causal_status": epistemic["global"]["causal_status"],
            "causal_status_why": epistemic["global"]["causal_status_why"],
        })
    return rows


def build_mission(reader: ControlReader, mission_id: str) -> dict[str, Any]:
    """Mission Detail : un écran qui explique le run, sans seconde autorité."""
    status = reader.mission_view(mission_id)
    inspection = reader.inspection(mission_id)
    return {
        "view": MISSION_VIEW, "mission_id": mission_id,
        "status": status, "inspection": inspection,
        "elapsed_seconds": _elapsed(status),
        "actions": available_actions(status),
        "timeline": _timeline(inspection),
        "models_used": _models_used(status, inspection),
        "swarm": _swarm(inspection),
        "swarm_planned": _swarm_planned(inspection),
        "verification": _verification(inspection),
        "evidence": _evidence(inspection),
        "consumption": {
            "invocations": {"used": status["budget"]["spent"],
                            "budget": status["budget"]["total_invocations"]},
            "verification_reserve": status["budget"]["verification_reserve"],
            "cost": NOT_REPORTED, "tokens": NOT_REPORTED,
            "per_profile": sorted(Counter(
                item["selected"]["profile_id"]
                for stage in inspection["model_intelligence"]
                for item in stage["invocations"]
            ).items()),
        },
    }


def build_models(reader: ControlReader) -> dict[str, Any]:
    """Écran MODELS : déclaré, mesuré et insufficient_data restent distincts."""
    catalog = reader.model_catalog()
    return {"view": MODELS_VIEW, "catalog": catalog,
            "summary": _model_snapshot(catalog)}


def build_memory(reader: ControlReader, query: str = "",
                 kind: str = "") -> dict[str, Any]:
    """Écran MEMORY : une mémoire périmée n'est jamais un fait d'aujourd'hui."""
    from memory import KINDS

    if kind and kind not in KINDS:
        raise ControlError(f"unknown memory kind: {kind}", status=400)
    memory = reader.memory_entries(query=query, kind=kind)
    counts = Counter(row["validity"] for row in memory["rows"])
    return {
        "view": MEMORY_VIEW, "query": query, "kind": kind,
        "kinds": sorted(KINDS), "available": memory["available"],
        "note": memory.get("note"), "workspace": memory["workspace"],
        "kpis": {name: counts.get(name, 0)
                 for name in ("active", "stale", "invalidated", "superseded")},
        "rows": memory["rows"],
    }
