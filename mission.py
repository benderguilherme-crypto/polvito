"""Mission Mode : une façade durable sur le plan de contrôle existant.

Potato sait déjà compiler une méthodologie, l'admettre, l'exécuter, la vérifier
et la reprendre. Ce qui manquait, c'est qu'une demande naturelle enchaîne
plusieurs de ces parcours sans relais humain.

Mission Mode n'est donc pas un second ordonnanceur : il fige un plan d'étapes,
délègue chaque étape au `ProgramCoordinator`, lit les faits déjà produits par
la conclusion de run, et en déduit une issue terminale honnête.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Callable, Mapping, Sequence

from adaptive_authority import (
    ADAPTIVE_ACTIONS, DEFAULT_ADAPTIVE_ACTIONS, AdaptiveEnvelope,
    envelope_from_dict,
)


class MissionError(ValueError):
    """Une mission ne respecte pas son contrat."""


PLAN_VERSION = "mission.v1"

DONE = "done"
BLOCKED = "blocked"
NEEDS_APPROVAL = "needs_approval"
TERMINAL_OUTCOMES = (DONE, BLOCKED, NEEDS_APPROVAL)

# Causes structurées d'un blocage. La liste est fermée : « ça n'a pas marché »
# n'est pas une cause.
EVIDENCE_INSUFFICIENT = "evidence_insufficient"
VERIFICATION_FAILED = "verification_failed"
BUDGET_EXHAUSTED = "budget_exhausted"
PROVIDER_UNAVAILABLE = "provider_unavailable"
POLICY_DENIED = "policy_denied"
IMPLEMENTATION_FAILED = "implementation_failed"
STAGE_NOT_TERMINAL = "stage_not_terminal"
APPROVAL_REQUIRED = "approval_required"
# Un changement prouvé mais non intégré n'est ni un succès ni un échec : il
# attend un acte humain que Potato ne s'autorise pas à faire seul.
DELIVERY_NOT_READY = "delivery_not_ready"
DELIVERY_UNKNOWN = "delivery_applicability_unknown"
BLOCK_CAUSES = frozenset({
    EVIDENCE_INSUFFICIENT, VERIFICATION_FAILED, BUDGET_EXHAUSTED,
    PROVIDER_UNAVAILABLE, POLICY_DENIED, IMPLEMENTATION_FAILED,
    STAGE_NOT_TERMINAL, APPROVAL_REQUIRED, DELIVERY_UNKNOWN,
})
APPROVAL_CAUSES = frozenset({APPROVAL_REQUIRED, DELIVERY_NOT_READY})

# Verdicts d'étape. `pending_approval` n'est pas un demi-succès : l'étape a
# fait tout ce qu'elle pouvait faire sans décision humaine.
SUCCEEDED = "succeeded"
FAILED = "failed"
PENDING_APPROVAL = "pending_approval"

# Motifs que la conclusion de run oppose à un résultat vérifié. Ils viennent
# d'`observability`, seul module qui décide de la sémantique d'un run.
FAILED_RESULT_REASONS = frozenset({
    "stale_artifact_or_lineage",
    "required_verification_failed_or_inapplicable",
    "required_control_failed",
})

# Faits runtime lisibles par une transition. Aucun n'accorde un droit.
EXPLORATION_COMPLETED = "exploration_completed"
CAUSE_ESTABLISHED = "cause_established"
IMPLEMENTATION_COMPLETED = "implementation_completed"
VERIFICATION_PASSED = "verification_passed"
VERIFICATION_FAILED_FACT = "verification_failed"
REPAIR_AVAILABLE = "repair_available"
MISSION_FACTS = frozenset({
    EXPLORATION_COMPLETED, CAUSE_ESTABLISHED, IMPLEMENTATION_COMPLETED,
    VERIFICATION_PASSED, VERIFICATION_FAILED_FACT, REPAIR_AVAILABLE,
})


def _canonical(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        allow_nan=False,
    )


@dataclass(frozen=True)
class MissionStage:
    """Une étape = un parcours existant, avec sa condition d'entrée déclarée."""

    id: str
    methodology: str
    task_type: str
    write_intent: bool
    objective: str
    depends_on: tuple[str, ...] = ()
    # Faits runtime qui doivent tous être vrais pour entrer dans l'étape.
    entry_facts: tuple[str, ...] = ()
    # Faits qui interdisent l'étape ; une réparation n'a pas lieu si la
    # vérification est passée.
    blocking_facts: tuple[str, ...] = ()
    mandatory_verification: bool = False
    approval_required: bool = False
    required: bool = True
    invocation_envelope: int = 4
    # Unités de spécialistes figées au moment du plan. Leur présence dit que
    # cette étape est un fan-out borné, pas un agent solitaire.
    specialist_units: tuple[Mapping[str, Any], ...] = ()

    def __post_init__(self) -> None:
        unknown = (set(self.entry_facts) | set(self.blocking_facts)) - MISSION_FACTS
        if unknown:
            raise MissionError(f"unknown mission facts: {sorted(unknown)}")
        if self.invocation_envelope < 1:
            raise MissionError("stage envelope must be at least one invocation")


@dataclass(frozen=True)
class MissionBudget:
    """Enveloppe allouée avant exécution, réserve de vérification protégée."""

    total_invocations: int
    verification_reserve: int = 1

    def __post_init__(self) -> None:
        if self.total_invocations < 1:
            raise MissionError("mission budget must be at least one invocation")
        if self.verification_reserve < 0:
            raise MissionError("verification reserve cannot be negative")


@dataclass(frozen=True)
class MissionPlan:
    """Plan figé et versionné. Aucune replanification libre en cours de route."""

    id: str
    objective: str
    workspace: str
    base_commit: str
    task_type: str
    constraints: Mapping[str, Any]
    permissions: tuple[str, ...]
    budget: MissionBudget
    stages: tuple[MissionStage, ...]
    stop_conditions: tuple[str, ...]
    version: str = PLAN_VERSION
    # L'enveloppe adaptative fait partie de l'autorité figée : elle entre dans
    # le digest du plan, et aucune adaptation ne peut la réécrire.
    adaptive: AdaptiveEnvelope = field(default_factory=AdaptiveEnvelope)

    def __post_init__(self) -> None:
        if not self.stages:
            raise MissionError("a mission needs at least one stage")
        identifiers = [stage.id for stage in self.stages]
        if len(set(identifiers)) != len(identifiers):
            raise MissionError("mission stage identifiers must be unique")
        known: set[str] = set()
        for stage in self.stages:
            missing = set(stage.depends_on) - known
            if missing:
                raise MissionError(
                    f"stage {stage.id} depends on unknown stages: {sorted(missing)}"
                )
            known.add(stage.id)
        required = sum(
            stage.invocation_envelope for stage in self.stages if stage.required
        )
        if required + self.budget.verification_reserve > self.budget.total_invocations:
            raise MissionError(
                "mission budget cannot fund its required stages and the "
                "verification reserve"
            )

    def as_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["stages"] = [asdict(stage) for stage in self.stages]
        data["budget"] = asdict(self.budget)
        data["adaptive"] = asdict(self.adaptive)
        return data

    @property
    def digest(self) -> str:
        return "sha256:" + hashlib.sha256(
            (_canonical(self.as_dict()) + "\n").encode("utf-8")
        ).hexdigest()

    def stage(self, stage_id: str) -> MissionStage:
        for stage in self.stages:
            if stage.id == stage_id:
                return stage
        raise MissionError(f"unknown mission stage: {stage_id}")


def plan_from_dict(raw: Mapping[str, Any]) -> MissionPlan:
    """Reconstruit un plan figé sans refaire la classification."""
    try:
        if raw["version"] != PLAN_VERSION:
            raise MissionError(f"unsupported mission plan version: {raw['version']}")
        return MissionPlan(
            id=raw["id"], objective=raw["objective"], workspace=raw["workspace"],
            base_commit=raw["base_commit"], task_type=raw["task_type"],
            constraints=dict(raw["constraints"]),
            permissions=tuple(raw["permissions"]),
            budget=MissionBudget(**raw["budget"]),
            stages=tuple(
                MissionStage(
                    **{**item,
                       "depends_on": tuple(item.get("depends_on", ())),
                       "entry_facts": tuple(item.get("entry_facts", ())),
                       "blocking_facts": tuple(item.get("blocking_facts", ())),
                       "specialist_units": tuple(
                           dict(unit) for unit in item.get("specialist_units", ())
                       )}
                )
                for item in raw["stages"]
            ),
            stop_conditions=tuple(raw["stop_conditions"]),
            adaptive=envelope_from_dict(raw.get("adaptive")),
        )
    except (KeyError, TypeError) as error:
        raise MissionError("persisted mission plan is invalid") from error


# ── Composition des méthodologies existantes ────────────────────────────────
# Mission Mode ne duplique aucune méthodologie : il déclare dans quel ordre les
# parcours déjà présents s'enchaînent pour un type de tâche donné.

EXPLORE = "explore"
UNDERSTAND = "understand"
MAIN = "main"
REPAIR = "repair"
# Créneau d'adaptation réservé : son autorité est figée avec le plan, son sujet
# seul est décidé en cours de route, à partir de ce qui a été observé.
ADAPT = "adapt"

# Une synthèse s'ajoute toujours au fan-out : elle est comptée dans l'enveloppe.
SYNTHESIS_INVOCATIONS = 1

WRITING_TASK_TYPES = frozenset({"bug_fix", "feature", "refactoring"})
INVESTIGATION_METHOD = "figure-it-out"


def _explore_stage(objective: str, units: Sequence[Mapping[str, Any]],
                   methodology: str, *, terminal: bool) -> MissionStage:
    """Le fan-out remplace l'exploration solitaire, il ne s'y ajoute pas.

    Un spécialiste facultatif peut manquer sans condamner l'étape. L'étape,
    elle, est obligatoire quand elle porte à elle seule le livrable de la
    mission : sans quoi une exploration entièrement ratée conclurait terminé.
    """
    return MissionStage(
        id=EXPLORE, methodology=methodology, task_type="investigation",
        write_intent=False, objective=objective, mandatory_verification=False,
        required=terminal or any(unit.get("required") for unit in units),
        invocation_envelope=len(units) + SYNTHESIS_INVOCATIONS,
        specialist_units=tuple(dict(unit) for unit in units),
    )


def _adaptive_stage(objective: str, methodology: str, after: str,
                    envelope: AdaptiveEnvelope) -> MissionStage:
    """Le créneau réservé : lecture seule, facultatif, borné, jamais obligatoire.

    Son sujet n'est pas figé — il naîtra d'une observation — mais tout ce qui
    l'autorise l'est : la méthodologie, l'absence d'écriture, son enveloppe
    d'invocations et le fait qu'il ne peut jamais bloquer la mission.
    """
    return MissionStage(
        id=ADAPT, methodology=methodology, task_type="investigation",
        write_intent=False, objective=objective, depends_on=(after,),
        mandatory_verification=False, required=False,
        invocation_envelope=envelope.specialist_envelope,
    )


def compose_stages(
    task_type: str, methodology: str, objective: str, *, write_intent: bool,
    investigation_method: str = INVESTIGATION_METHOD,
    repair_enabled: bool = True,
    specialist_units: Sequence[Mapping[str, Any]] = (),
    adaptive: AdaptiveEnvelope | None = None,
) -> tuple[MissionStage, ...]:
    """Choisit les étapes. L'utilisateur ne les énumère pas lui-même."""
    envelope = adaptive or AdaptiveEnvelope()
    reserve = envelope.allows("LAUNCH_SPECIALIST") and (
        envelope.max_adaptive_specialists > 0
    )
    if not write_intent:
        if specialist_units:
            # L'exploration parallèle EST le livrable de l'analyse.
            explore = _explore_stage(objective, specialist_units, methodology,
                                     terminal=True)
            if not reserve:
                return (explore,)
            return (explore,
                    _adaptive_stage(objective, methodology, explore.id, envelope))
        # Une analyse se termine sur son rapport ; elle ne prétend rien livrer.
        return (
            MissionStage(
                id=MAIN, methodology=methodology, task_type=task_type,
                write_intent=False, objective=objective,
                mandatory_verification=False, invocation_envelope=6,
            ),
        )
    first = (
        _explore_stage(objective, specialist_units, investigation_method,
                       terminal=False)
        if specialist_units else
        MissionStage(
            id=UNDERSTAND, methodology=investigation_method, task_type="investigation",
            write_intent=False, objective=objective, mandatory_verification=False,
            required=False, invocation_envelope=2,
        )
    )
    stages = [first]
    if reserve:
        stages.append(
            _adaptive_stage(objective, investigation_method, first.id, envelope)
        )
    stages.append(
        MissionStage(
            id=MAIN, methodology=methodology, task_type=task_type, write_intent=True,
            objective=objective, depends_on=(first.id,),
            mandatory_verification=True, invocation_envelope=3,
        )
    )
    if repair_enabled and task_type in WRITING_TASK_TYPES:
        # Une seule réparation : une boucle qui se répare indéfiniment ne
        # prouve rien et dépense tout.
        stages.append(
            MissionStage(
                id=REPAIR, methodology=methodology, task_type=task_type,
                write_intent=True, objective=objective, depends_on=(MAIN,),
                entry_facts=(VERIFICATION_FAILED_FACT, REPAIR_AVAILABLE),
                blocking_facts=(VERIFICATION_PASSED,),
                mandatory_verification=True, required=False,
                invocation_envelope=3,
            )
        )
    return tuple(stages)


def affordable_units(
    units: Sequence[Mapping[str, Any]], budget: MissionBudget, *,
    other_required: int, min_specialists: int = 2,
) -> tuple[Mapping[str, Any], ...]:
    """Réduit le fan-out à ce que le budget finance, sans toucher l'obligatoire.

    Un spécialiste facultatif peut disparaître ; un spécialiste obligatoire, non.
    Si même le minimum ne tient pas, le plan est refusé avant tout lancement
    plutôt que lancé à moitié.
    """
    ordered = [dict(unit) for unit in units]
    required = [unit for unit in ordered if unit.get("required")]
    optional = [unit for unit in ordered if not unit.get("required")]
    available = budget.total_invocations - budget.verification_reserve - other_required
    while ordered and len(ordered) + SYNTHESIS_INVOCATIONS > available:
        if len(ordered) <= max(min_specialists, len(required)) or not optional:
            break
        dropped = optional.pop()
        ordered = [unit for unit in ordered if unit is not dropped]
    if ordered and len(ordered) + SYNTHESIS_INVOCATIONS > available:
        raise MissionError(
            "the mission budget cannot fund a bounded specialist swarm and its "
            "mandatory verification; refusing before any launch"
        )
    return tuple(ordered)


def compile_mission(
    *, mission_id: str, objective: str, workspace: str, base_commit: str,
    task_type: str, methodology: str, write_intent: bool,
    permissions: Sequence[str], budget: MissionBudget,
    constraints: Mapping[str, Any] | None = None,
    approval_required: bool = False,
    repair_enabled: bool = True,
    specialist_units: Sequence[Mapping[str, Any]] = (),
    swarm_decision: Mapping[str, Any] | None = None,
    adaptive: AdaptiveEnvelope | None = None,
) -> MissionPlan:
    """Fige un MissionPlan gouverné à partir d'une classification déjà faite."""
    units = tuple(specialist_units)
    if units:
        # Les autres étapes obligatoires sont financées avant le fan-out.
        other = 3 if write_intent else 0
        units = affordable_units(units, budget, other_required=other)
    envelope = adaptive or AdaptiveEnvelope()
    stages = compose_stages(
        task_type, methodology, objective, write_intent=write_intent,
        repair_enabled=repair_enabled, specialist_units=units,
        adaptive=envelope,
    )
    if approval_required:
        # L'approbation porte sur l'étape qui agit, jamais sur l'analyse.
        stages = tuple(
            replace(stage, approval_required=True) if stage.write_intent else stage
            for stage in stages
        )
    return MissionPlan(
        id=mission_id, objective=objective, workspace=workspace,
        base_commit=base_commit, task_type=task_type,
        constraints={**dict(constraints or {}),
                     **({"swarm": dict(swarm_decision)} if swarm_decision else {})},
        permissions=tuple(sorted(permissions)),
        budget=budget, stages=stages, adaptive=envelope,
        stop_conditions=(
            "required stage failed its mandatory verification",
            "mission budget cannot fund the next stage and its verification reserve",
            "an approval point was reached",
        ),
    )


# ── Lecture des faits runtime ───────────────────────────────────────────────


@dataclass(frozen=True)
class StageResult:
    """Ce qu'une étape a produit, lu depuis la conclusion de run existante."""

    stage_id: str
    run_id: str | None
    verdict: str
    cause: str | None
    conclusion: Mapping[str, Any] = field(default_factory=dict)
    invocations: int = 0
    profiles: tuple[Mapping[str, Any], ...] = ()
    findings: Mapping[str, Any] = field(default_factory=dict)

    @property
    def succeeded(self) -> bool:
        return self.verdict == SUCCEEDED

    def as_dict(self) -> dict[str, Any]:
        return {
            "stage_id": self.stage_id, "run_id": self.run_id,
            "verdict": self.verdict, "succeeded": self.succeeded,
            "cause": self.cause,
            "conclusion": dict(self.conclusion), "invocations": self.invocations,
            "profiles": [dict(item) for item in self.profiles],
            "findings": dict(self.findings),
        }


def evaluate_stage(stage: MissionStage, conclusion: Mapping[str, Any],
                   errors: Sequence[str] = ()) -> tuple[str, str | None]:
    """Traduit la conclusion existante en verdict d'étape, sans l'écraser.

    Les trois axes de la conclusion sont lus dans l'ordre où ils s'opposent :
    ce qui s'est déroulé, ce qui a été vérifié, puis ce qui peut être livré.
    Lire les deux premiers et ignorer le troisième, c'était annoncer terminé un
    changement que Potato lui-même déclarait non livré.
    """
    from observability import categorize_error

    execution = conclusion.get("execution")
    result = conclusion.get("result", {}) or {}
    delivery = conclusion.get("delivery", {}) or {}
    reasons = set(result.get("why", []) or [])
    if execution != "finished":
        for message in errors:
            category = categorize_error(message)
            if category in {"provider_unavailable", "rate_limited", "authentication"}:
                return FAILED, PROVIDER_UNAVAILABLE
            if category == "permission_denied":
                return FAILED, POLICY_DENIED
        if reasons & FAILED_RESULT_REASONS:
            return FAILED, VERIFICATION_FAILED
        if execution in {"running", "pending"}:
            return FAILED, STAGE_NOT_TERMINAL
        return FAILED, IMPLEMENTATION_FAILED
    if reasons & FAILED_RESULT_REASONS:
        return FAILED, VERIFICATION_FAILED
    if stage.mandatory_verification and result.get("status") != "verified":
        return FAILED, EVIDENCE_INSUFFICIENT

    applicable = delivery.get("applicable")
    if applicable is False:
        # Rien à livrer : une analyse vérifiée est terminée, et ne prétend rien.
        return SUCCEEDED, None
    if applicable is True:
        status = delivery.get("status")
        if status == "READY":
            return SUCCEEDED, None
        if status == "BLOCKED":
            return FAILED, IMPLEMENTATION_FAILED
        return PENDING_APPROVAL, DELIVERY_NOT_READY
    # Applicabilité inconnue : on ne peut honnêtement ni conclure ni nommer
    # l'acte humain qui manquerait.
    return FAILED, DELIVERY_UNKNOWN


def facts_from(results: Sequence[StageResult]) -> frozenset[str]:
    """Faits runtime déduits des étapes déjà terminées. Aucun droit nouveau."""
    facts: set[str] = set()
    for item in results:
        if item.stage_id == UNDERSTAND and item.succeeded:
            facts.add(CAUSE_ESTABLISHED)
        if item.stage_id == EXPLORE and item.succeeded:
            facts.update({EXPLORATION_COMPLETED, CAUSE_ESTABLISHED})
        if item.stage_id in {MAIN, REPAIR}:
            # Une livraison en attente veut dire que la vérification est passée :
            # ce n'est pas un échec, et cela n'ouvre pas de réparation.
            if item.succeeded or item.verdict == PENDING_APPROVAL:
                facts.update({IMPLEMENTATION_COMPLETED, VERIFICATION_PASSED})
                facts.discard(VERIFICATION_FAILED_FACT)
            elif item.cause in {VERIFICATION_FAILED, EVIDENCE_INSUFFICIENT}:
                facts.add(VERIFICATION_FAILED_FACT)
                facts.discard(VERIFICATION_PASSED)
    # Une réparation reste disponible tant qu'aucune n'a été tentée.
    if not any(item.stage_id == REPAIR for item in results):
        facts.add(REPAIR_AVAILABLE)
    return frozenset(facts)
