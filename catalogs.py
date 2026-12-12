"""Catalogues produit : quels modèles Potato a, et ce qu'il sait vraiment faire.

Ces deux vues sont des lectures. Elles n'attribuent aucune note globale, ne
convertissent jamais une qualification déclarée en qualification mesurée, et
n'affichent aucune référence d'authentification. Une capacité n'est marquée
disponible que si le mécanisme réel de qualification l'accepte — lier la
méthodologie, puis trouver un profil admissible — et jamais parce qu'un
fichier existe.
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any, Mapping, Sequence

MODEL_CATALOG_VIEW = "potato.models.v1"
CAPABILITY_CATALOG_VIEW = "potato.capabilities.v1"

UNKNOWN = "unknown"
DECLARED = "declared"
MEASURED = "measured"
INSUFFICIENT = "insufficient_data"
UNAVAILABLE = "unavailable"

AVAILABLE_STATUS = "AVAILABLE"
LIMITED_STATUS = "LIMITED"
UNAVAILABLE_STATUS = "UNAVAILABLE"


# ── Catalogue des modèles ───────────────────────────────────────────────────


def _measurements(payload: Mapping[str, Any], profile_id: str) -> list[dict[str, Any]]:
    return [
        {"dimension": item.get("dimension", UNKNOWN), "key": item.get("key", UNKNOWN),
         "status": item.get("status", UNKNOWN),
         "sample_count": item.get("sample_count", 0),
         "success_rate": item.get("success_rate"),
         "mean_duration_seconds": item.get("mean_duration_seconds"),
         "task_failure_count": item.get("task_failure_count"),
         "infra_failure_count": item.get("infra_failure_count")}
        for item in payload.get("qualifications", [])
        if item.get("profile_id") == profile_id
    ]


def _role_rows(profile: Mapping[str, Any],
               measured: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Une ligne par rôle connu, avec la provenance exacte de ce qu'on en sait."""
    declared = profile.get("options", {}).get("qualifications", {}) or {}
    by_key: dict[str, Mapping[str, Any]] = {}
    for item in measured:
        if item["dimension"] in {"role", "benchmark_category"}:
            # Une mesure mesurée prime sur une mesure insuffisante du même rôle.
            current = by_key.get(item["key"])
            if current is None or (current["status"] != MEASURED
                                   and item["status"] == MEASURED):
                by_key[item["key"]] = item
    available = profile.get("options", {}).get("available", True)
    rows = []
    for key in sorted(set(declared) | set(by_key)):
        observation = by_key.get(key)
        if not available:
            status = UNAVAILABLE
        elif observation is None:
            status = DECLARED
        else:
            status = observation["status"]
        rows.append({
            "role": key, "status": status,
            "declared": declared.get(key),
            "sample_count": None if observation is None else observation["sample_count"],
            "success_rate": None if observation is None else observation["success_rate"],
            "mean_duration_seconds": (
                None if observation is None else observation["mean_duration_seconds"]
            ),
        })
    return rows


def build_model_catalog(
    inventory: Mapping[str, Mapping[str, Any]],
    *, qualifications: Mapping[str, Any] | None = None,
    health: Mapping[str, Any] | None = None,
    profile_id: str | None = None,
) -> dict[str, Any]:
    """Vue `potato models` : aucun secret, aucune note globale inventée."""
    payload = qualifications or {"qualifications": []}
    declared_health = dict(health or {})
    profiles = []
    for identifier in sorted(inventory):
        if profile_id is not None and identifier != profile_id:
            continue
        profile = inventory[identifier]
        measured = _measurements(payload, identifier)
        launch = next(
            (item for item in measured
             if item["dimension"] == "technical" and item["key"] == "launch"),
            None,
        )
        statuses = {item["status"] for item in measured}
        data_status = (
            MEASURED if MEASURED in statuses
            else INSUFFICIENT if INSUFFICIENT in statuses
            else "no_observation"
        )
        available = profile.get("options", {}).get("available", True)
        profiles.append({
            "profile_id": identifier,
            "provider": profile.get("adapter", UNKNOWN),
            "family": profile.get("family", UNKNOWN),
            "model": profile.get("model", UNKNOWN),
            "availability": "available" if available else "unavailable",
            "health": {
                "declared": (
                    "healthy" if declared_health.get(identifier, True) else "unhealthy"
                ) if identifier in declared_health else UNKNOWN,
                "measured_launch": None if launch is None else {
                    "status": launch["status"],
                    "sample_count": launch["sample_count"],
                    "success_rate": launch["success_rate"],
                },
            },
            "measured_data_status": data_status,
            "capabilities": dict(profile.get("capabilities", {})),
            "roles": _role_rows(profile, measured),
            "measurements": measured,
        })
    return {
        "view": MODEL_CATALOG_VIEW,
        "min_samples": payload.get("min_samples", UNKNOWN),
        "vocabulary": [DECLARED, MEASURED, INSUFFICIENT, UNAVAILABLE],
        "profiles": profiles,
    }


# ── Catalogue des capacités ─────────────────────────────────────────────────

# Chaque capacité est adossée à un mécanisme réel : une méthodologie du
# catalogue, ou une sonde déterministe du runtime. Rien n'est déclaré
# disponible sur la seule présence d'un fichier.
METHODOLOGY = "methodology"
RUNTIME = "runtime"
MISSION = "mission"

CAPABILITY_GROUPS = (
    ("ANALYZE", (
        ("How", METHODOLOGY, "skill.how", "explain how a system works"),
        ("Why", METHODOLOGY, "skill.why", "establish the cause of a behaviour"),
        ("Investigation", METHODOLOGY, "skill.figure-it-out",
         "investigate an open question in a repository"),
        ("Architecture", METHODOLOGY, "skill.architect",
         "analyse an architecture and its trade-offs"),
        ("Performance", METHODOLOGY, "playbook.perf-issue",
         "analyse a performance problem"),
        ("Review", METHODOLOGY, "skill.interrogate", "review a change"),
    )),
    ("CHANGE", (
        ("Bug fix", METHODOLOGY, "playbook.bug-fix", "fix a defect and prove it"),
        ("Feature", METHODOLOGY, "playbook.feature", "implement a feature"),
        ("Refactoring", METHODOLOGY, "playbook.refactoring",
         "restructure code without changing behaviour"),
        ("Test-driven fix", METHODOLOGY, "skill.tdd",
         "drive a fix from a failing test"),
    )),
    ("PARALLEL INTELLIGENCE", (
        ("Arena", METHODOLOGY, "skill.arena",
         "make several models compete and judge the result"),
        ("Specialist swarm", RUNTIME, "swarm",
         "split a question into bounded specialists and synthesize"),
        ("Independent review", METHODOLOGY, "skill.interrogate",
         "have a second model review the first"),
    )),
    ("AUTONOMY", (
        ("Mission mode", MISSION, "bug_fix",
         "carry a natural request through several stages without a human relay"),
        ("Targeted repair", MISSION, "repair",
         "repair once when a mandatory verification fails"),
        ("Resume / recovery", RUNTIME, "recovery",
         "pick a mission up exactly where it stopped"),
        ("Safe cancel", RUNTIME, "cancel",
         "stop a mission without killing a recycled process"),
    )),
    ("CONTROL", (
        ("Governor", RUNTIME, "governor", "hold the invocation ledger"),
        ("Admission", RUNTIME, "admission", "reserve before spending"),
        ("Verification", RUNTIME, "verification", "run the official recipes"),
        ("Evidence / provenance", RUNTIME, "evidence",
         "bind every claim to a recorded artifact"),
    )),
)


def _runtime_probe(name: str) -> tuple[str, str]:
    """Sondes déterministes, sans fournisseur et sans effet sur un dépôt."""
    try:
        if name == "governor":
            from governor import ResourceGovernor

            with tempfile.TemporaryDirectory() as directory:
                governor = ResourceGovernor(Path(directory) / "probe")
                if not governor.database_path.is_file():
                    return UNAVAILABLE_STATUS, "the governor ledger could not be opened"
            return AVAILABLE_STATUS, "ledger opened and reconciled on a throwaway root"
        if name == "admission":
            from admission import AdmittedRunner

            with tempfile.TemporaryDirectory() as directory:
                AdmittedRunner(Path(directory) / "probe")
            return AVAILABLE_STATUS, "admission constructed over a live governor"
        if name == "verification":
            from verify import RECIPE_EXPECTATIONS, OfficialVerifier

            if not RECIPE_EXPECTATIONS or OfficialVerifier is None:
                return UNAVAILABLE_STATUS, "no official recipe expectation is declared"
            return AVAILABLE_STATUS, (
                f"{len(RECIPE_EXPECTATIONS)} official recipe expectations declared"
            )
        if name == "evidence":
            from evidence import validate_contracts

            validate_contracts([
                {"requirement_id": "probe", "claim": "the probe contract binds",
                 "method": "policy", "method_ref": "probe",
                 "required_kind": "policy", "required": True,
                 "independence": [], "limitations": []},
            ])
            return AVAILABLE_STATUS, "evidence contracts validate and bind"
        if name == "recovery":
            from program import ProgramCoordinator

            if not callable(getattr(ProgramCoordinator, "resume", None)):
                return UNAVAILABLE_STATUS, "the coordinator exposes no resume path"
            return AVAILABLE_STATUS, "the coordinator resume path is reachable"
        if name == "cancel":
            import os

            from process_identity import process_identity

            identity = process_identity(os.getpid())
            if identity is None:
                return LIMITED_STATUS, (
                    "this platform does not expose a strong process identity; "
                    "cancel refuses rather than risking a recycled pid"
                )
            return AVAILABLE_STATUS, "strong process identity is readable on this host"
        if name == "swarm":
            from swarm import decide_decomposition

            if not callable(decide_decomposition):
                return UNAVAILABLE_STATUS, "the swarm decision path is missing"
            return AVAILABLE_STATUS, "the bounded decomposition path is reachable"
    except Exception as error:  # la sonde échoue : la capacité n'est pas offerte
        return UNAVAILABLE_STATUS, f"{type(error).__name__}: {error}"
    return UNKNOWN, f"no probe is declared for {name}"


def _methodology_probe(identifier: str, *, catalog: Any, selector: Any) -> tuple[str, str]:
    from methodology import MethodologyError

    try:
        binding = catalog.bind(identifier)
    except MethodologyError as error:
        return UNAVAILABLE_STATUS, str(error)
    capabilities = list(binding.required_capabilities)
    role = (binding.compatible_task_types or ("general",))[0]
    decision = selector(role, capabilities)
    if decision.selected is None:
        reasons = sorted({reason for _, reason in decision.excluded}) or ["no candidate"]
        return UNAVAILABLE_STATUS, "no admissible profile: " + ", ".join(reasons)
    if decision.confidence != MEASURED:
        return LIMITED_STATUS, (
            f"{decision.selected} is admissible but ranked on declared "
            f"qualifications ({decision.confidence})"
        )
    return AVAILABLE_STATUS, f"{decision.selected} selected on measured evidence"


def _mission_probe(kind: str, *, catalog: Any, selector: Any) -> tuple[str, str]:
    from mission import MissionBudget, MissionError, REPAIR, compose_stages

    try:
        stages = compose_stages(
            "bug_fix", "playbook.bug-fix", "probe", write_intent=True,
        )
        MissionBudget(total_invocations=10, verification_reserve=1)
    except MissionError as error:
        return UNAVAILABLE_STATUS, str(error)
    if kind == "repair":
        if not any(stage.id == REPAIR for stage in stages):
            return UNAVAILABLE_STATUS, "no repair stage is composed for a writing task"
        return _methodology_probe("playbook.bug-fix", catalog=catalog, selector=selector)
    return _methodology_probe("playbook.bug-fix", catalog=catalog, selector=selector)


def build_capability_catalog(*, catalog: Any, selector: Any) -> dict[str, Any]:
    """Vue `potato capabilities` : ce qui est réellement utilisable, et pourquoi."""
    groups = []
    for name, entries in CAPABILITY_GROUPS:
        rows = []
        for label, kind, reference, description in entries:
            if kind == METHODOLOGY:
                status, why = _methodology_probe(
                    reference, catalog=catalog, selector=selector
                )
            elif kind == MISSION:
                status, why = _mission_probe(
                    reference, catalog=catalog, selector=selector
                )
            else:
                status, why = _runtime_probe(reference)
            rows.append({
                "capability": label, "description": description,
                "status": status, "why": why,
                "backed_by": {"kind": kind, "reference": reference},
            })
        groups.append({"group": name, "capabilities": rows})
    return {"view": CAPABILITY_CATALOG_VIEW, "groups": groups}
