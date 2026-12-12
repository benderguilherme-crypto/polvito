"""Adaptive Engineering : changer la prochaine action, pas l'autorité.

Le MissionPlan reste figé. Ce module ne le réécrit jamais : il observe ce que
l'exécution vient de produire, reconnaît une situation déclarée, et choisit
une action parmi celles que l'enveloppe adaptative a pré-autorisées avant tout
lancement.

La décision elle-même est déterministe et ne coûte aucune invocation : elle se
lit dans des faits déjà persistés — hypothèses réfutées, questions ouvertes,
recouvrements de portée, budget restant. Seule l'action choisie peut, ensuite,
dépenser — et elle passe alors par Model Intelligence comme n'importe quelle
autre invocation.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from adaptive_authority import ADAPTIVE_ACTIONS, AdaptiveEnvelope

# ── Situations reconnues ────────────────────────────────────────────────────
# La liste est fermée. « Le modèle pense qu'il faudrait réfléchir » n'en fait
# pas partie : un déclencheur est un fait sur des sorties gelées.

EVIDENCE_MISSING = "evidence_missing"
HYPOTHESIS_REFUTED = "hypothesis_refuted"
CONTRADICTION_FOUND = "contradiction_found"
VERIFICATION_FAILED = "verification_failed"
REQUIRED_RISK_UNCOVERED = "required_risk_uncovered"
SPECIALIST_REQUIRED_FAILED = "specialist_required_failed"
REPEATED_FAILURE = "repeated_failure_without_new_information"
MULTIPLE_ALTERNATIVES = "multiple_plausible_alternatives"
EXPERIMENT_RESULT = "experiment_result_available"
BUDGET_LOW = "budget_low"
SUFFICIENT_EVIDENCE = "sufficient_evidence_reached"

# Ordre de précédence : arrêter une boucle passe avant réparer, protéger la
# vérification obligatoire passe avant tout travail facultatif.
TRIGGER_PRECEDENCE = (
    REPEATED_FAILURE, VERIFICATION_FAILED, BUDGET_LOW, SPECIALIST_REQUIRED_FAILED,
    REQUIRED_RISK_UNCOVERED, HYPOTHESIS_REFUTED, CONTRADICTION_FOUND,
    EVIDENCE_MISSING, MULTIPLE_ALTERNATIVES, EXPERIMENT_RESULT,
    SUFFICIENT_EVIDENCE,
)

CONTINUE = "CONTINUE"
ACQUIRE_CONTEXT = "ACQUIRE_CONTEXT"
QUERY_MEMORY = "QUERY_MEMORY"
LAUNCH_SPECIALIST = "LAUNCH_SPECIALIST"
RUN_SMALL_EXPERIMENT = "RUN_SMALL_EXPERIMENT"
COMPARE_ALTERNATIVES = "COMPARE_ALTERNATIVES"
REPAIR = "REPAIR"
VERIFY = "VERIFY"
CONCLUDE = "CONCLUDE"
STOP = "STOP"
TERMINAL_ACTIONS = frozenset({CONCLUDE, STOP})

# Ce que chaque action cherche à obtenir. La phrase sort dans `inspect` : une
# action choisie dit toujours ce qu'elle espérait apprendre.
ACTION_PURPOSE = {
    CONTINUE: "execute the next stage the frozen plan already authorizes",
    ACQUIRE_CONTEXT: "read more of the already authorized local material",
    QUERY_MEMORY: "look locally for knowledge this repository already proved",
    LAUNCH_SPECIALIST: "read material no specialist of the frozen plan covered",
    RUN_SMALL_EXPERIMENT: "observe one bounded outcome that discriminates",
    COMPARE_ALTERNATIVES: "contrast two defended options on the same question",
    REPAIR: "fix what a verification demonstrated to be wrong",
    VERIFY: "run the verification the mission contract requires",
    CONCLUDE: "stop spending: what remains open cannot change the conclusion",
    STOP: "stop honestly rather than spend without new information",
}

# Échelles de décision. La première action recevable l'emporte ; toutes les
# autres sortent avec leur motif d'exclusion.
LADDERS = {
    REPEATED_FAILURE: (STOP,),
    VERIFICATION_FAILED: (REPAIR, VERIFY, STOP),
    BUDGET_LOW: (VERIFY, CONCLUDE, STOP),
    SPECIALIST_REQUIRED_FAILED: (LAUNCH_SPECIALIST, CONCLUDE, STOP),
    REQUIRED_RISK_UNCOVERED: (
        LAUNCH_SPECIALIST, RUN_SMALL_EXPERIMENT, QUERY_MEMORY, CONCLUDE, STOP),
    HYPOTHESIS_REFUTED: (
        LAUNCH_SPECIALIST, RUN_SMALL_EXPERIMENT, COMPARE_ALTERNATIVES,
        QUERY_MEMORY, CONCLUDE, STOP),
    CONTRADICTION_FOUND: (LAUNCH_SPECIALIST, QUERY_MEMORY, CONCLUDE, STOP),
    EVIDENCE_MISSING: (
        LAUNCH_SPECIALIST, ACQUIRE_CONTEXT, QUERY_MEMORY, CONCLUDE, STOP),
    MULTIPLE_ALTERNATIVES: (
        COMPARE_ALTERNATIVES, RUN_SMALL_EXPERIMENT, LAUNCH_SPECIALIST, CONTINUE,
        CONCLUDE),
    EXPERIMENT_RESULT: (CONTINUE, CONCLUDE),
    SUFFICIENT_EVIDENCE: (CONCLUDE, CONTINUE),
}

OPEN = "OPEN"
SUPPORTED = "SUPPORTED"
REFUTED = "REFUTED"
UNRESOLVED = "UNRESOLVED"


@dataclass(frozen=True)
class HypothesisState:
    """Une piste de la mission, et ce que les preuves en ont fait."""

    hypothesis_id: str
    statement: str
    status: str = OPEN
    evidence_for: tuple[str, ...] = ()
    evidence_against: tuple[str, ...] = ()
    source: str = ""
    # Pourquoi ce verdict suit des preuves, et ce qui le trancherait encore.
    causal_rationale: str = ""
    missing_evidence: tuple[str, ...] = ()
    # Ce que le spécialiste a appris de vrai dans son domaine, qui ne décide
    # jamais à lui seul du statut causal.
    domain_findings: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "hypothesis_id": self.hypothesis_id, "statement": self.statement,
            "status": self.status, "evidence_for": list(self.evidence_for),
            "evidence_against": list(self.evidence_against), "source": self.source,
            "causal_rationale": self.causal_rationale,
            "missing_evidence": list(self.missing_evidence),
            "domain_findings": len(self.domain_findings),
        }


@dataclass(frozen=True)
class OpenQuestion:
    """Une question restée sans réponse, et la matière qu'elle désigne."""

    question_id: str
    statement: str
    required_for_conclusion: bool = False
    evidence_needed: tuple[str, ...] = ()
    implicated_paths: tuple[str, ...] = ()
    source: str = ""
    # Le sujet visé, nommé comme concept : une question peut désigner un
    # comportement, une frontière, un flux ou une étape sans connaître le
    # fichier qui l'implémente.
    target_concept: str = ""
    scope_exhausted: bool = False
    why_axis_insufficient: str = ""

    @property
    def conceptually_uncovered(self) -> bool:
        """La portée actuelle est épuisée et la question vise un sujet nommé."""
        return bool(self.target_concept) and self.scope_exhausted

    def as_dict(self) -> dict[str, Any]:
        return {
            "question_id": self.question_id, "statement": self.statement,
            "required_for_conclusion": self.required_for_conclusion,
            "evidence_needed": list(self.evidence_needed),
            "implicated_paths": list(self.implicated_paths), "source": self.source,
            "target_concept": self.target_concept,
            "scope_exhausted": self.scope_exhausted,
            "why_axis_insufficient": self.why_axis_insufficient,
        }


@dataclass(frozen=True)
class Observation:
    """L'état lu, jamais raconté : tout vient de sorties déjà gelées."""

    mission_id: str
    stage_id: str
    run_id: str | None = None
    verdict: str = ""
    cause: str | None = None
    hypotheses: tuple[HypothesisState, ...] = ()
    open_questions: tuple[OpenQuestion, ...] = ()
    findings: Mapping[str, Any] = field(default_factory=dict)
    covered_paths: tuple[str, ...] = ()
    pending_stages: tuple[str, ...] = ()
    pending_required: bool = False
    pending_verification: bool = False
    repair_available: bool = False
    budget_remaining: int = 0
    verification_reserve: int = 0
    adaptive_specialists_launched: int = 0
    attempted_actions: tuple[str, ...] = ()
    established_count: int = 0
    established_before: int = 0
    experiment_results: tuple[Mapping[str, Any], ...] = ()
    memory_used: int = 0
    memory_queried: bool = False
    permissions: tuple[str, ...] = ()
    # Ce que la mission ferait ensuite sans aucune adaptation. C'est la seule
    # référence honnête pour dire si la stratégie a réellement changé.
    baseline_next_action: str = "conclude"
    # Matière du dépôt qu'aucun spécialiste lancé n'avait en portée.
    uncovered_material: tuple[str, ...] = ()
    acquired_context: tuple[str, ...] = ()

    @property
    def refuted(self) -> tuple[HypothesisState, ...]:
        return tuple(item for item in self.hypotheses if item.status == REFUTED)

    @property
    def still_open(self) -> tuple[HypothesisState, ...]:
        return tuple(item for item in self.hypotheses if item.status == OPEN)

    @property
    def mandatory_questions(self) -> tuple[OpenQuestion, ...]:
        return tuple(
            item for item in self.open_questions if item.required_for_conclusion
        )

    @property
    def uncovered_paths(self) -> tuple[str, ...]:
        covered = set(self.covered_paths)
        return tuple(sorted({
            path for question in self.mandatory_questions
            for path in question.implicated_paths if path not in covered
        }))

    @property
    def uncovered_concepts(self) -> tuple[str, ...]:
        """Sujets obligatoires que la portée actuelle ne peut plus atteindre."""
        return tuple(sorted({
            question.target_concept for question in self.mandatory_questions
            if question.conceptually_uncovered
        }))

    @property
    def reachable_material(self) -> tuple[str, ...]:
        """Matière qu'un spécialiste supplémentaire pourrait réellement lire."""
        covered = set(self.covered_paths)
        return tuple(item for item in self.uncovered_material if item not in covered)

    def as_dict(self) -> dict[str, Any]:
        return {
            "mission_id": self.mission_id, "stage_id": self.stage_id,
            "run_id": self.run_id, "verdict": self.verdict, "cause": self.cause,
            "hypotheses": [item.as_dict() for item in self.hypotheses],
            "open_questions": [item.as_dict() for item in self.open_questions],
            "uncovered_paths": list(self.uncovered_paths),
            "uncovered_concepts": list(self.uncovered_concepts),
            "baseline_next_action": self.baseline_next_action,
            "budget_remaining": self.budget_remaining,
            "verification_reserve": self.verification_reserve,
            "established_findings": self.established_count,
            "memory_used": self.memory_used,
        }


@dataclass(frozen=True)
class AdaptiveDecision:
    """Le journal de stratégie : une décision, ses écartées et son autorité."""

    mission_id: str
    sequence: int
    trigger: str
    selected_action: str
    rationale: str
    candidate_actions: tuple[str, ...] = ()
    excluded_actions: tuple[Mapping[str, Any], ...] = ()
    observed_state_refs: Mapping[str, Any] = field(default_factory=dict)
    action_payload: Mapping[str, Any] = field(default_factory=dict)
    budget_before: int = 0
    authority_snapshot: Mapping[str, Any] = field(default_factory=dict)
    run_id: str | None = None
    decision_id: str = ""
    created_at: str = ""
    provider_calls: int = 0
    # Ce que la mission aurait fait sans adaptation, et si la décision change
    # réellement cela. Enregistrer une décision qui mène au même pas suivant
    # n'est pas une adaptation : c'est un journal.
    baseline_next_action: str = "conclude"
    strategy_changed: bool = False
    change_reason: str = ""
    expected_information_gain: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "decision_id": self.decision_id, "mission_id": self.mission_id,
            "sequence": self.sequence, "run_id": self.run_id,
            "trigger": self.trigger, "selected_action": self.selected_action,
            "purpose": ACTION_PURPOSE.get(self.selected_action, ""),
            "rationale": self.rationale,
            "candidate_actions": list(self.candidate_actions),
            "excluded_actions": [dict(item) for item in self.excluded_actions],
            "observed_state_refs": dict(self.observed_state_refs),
            "action_payload": dict(self.action_payload),
            "budget_before": self.budget_before,
            "authority_snapshot": dict(self.authority_snapshot),
            "baseline_next_action": self.baseline_next_action,
            "selected_adaptive_action": self.selected_action,
            "strategy_changed": self.strategy_changed,
            "change_reason": self.change_reason,
            "expected_information_gain_description": self.expected_information_gain,
            "created_at": self.created_at, "provider_calls": self.provider_calls,
        }


def decision_from_dict(raw: Mapping[str, Any]) -> AdaptiveDecision:
    return AdaptiveDecision(
        mission_id=str(raw["mission_id"]), sequence=int(raw["sequence"]),
        trigger=str(raw["trigger"]), selected_action=str(raw["selected_action"]),
        rationale=str(raw.get("rationale", "")),
        candidate_actions=tuple(raw.get("candidate_actions", ())),
        excluded_actions=tuple(dict(item)
                               for item in raw.get("excluded_actions", ())),
        observed_state_refs=dict(raw.get("observed_state_refs", {})),
        action_payload=dict(raw.get("action_payload", {})),
        budget_before=int(raw.get("budget_before", 0)),
        authority_snapshot=dict(raw.get("authority_snapshot", {})),
        run_id=raw.get("run_id"), decision_id=str(raw.get("decision_id", "")),
        created_at=str(raw.get("created_at", "")),
        baseline_next_action=str(raw.get("baseline_next_action", "conclude")),
        strategy_changed=bool(raw.get("strategy_changed", False)),
        change_reason=str(raw.get("change_reason", "")),
        expected_information_gain=str(
            raw.get("expected_information_gain_description", "")
        ),
    )


# ── Déclencheurs ────────────────────────────────────────────────────────────


def detect_triggers(observation: Observation) -> tuple[str, ...]:
    """Situations reconnues dans l'observation. Aucune n'accorde de droit."""
    findings = observation.findings or {}
    coverage = findings.get("coverage", {}) or {}
    found: set[str] = set()
    # Une piste réfutée, une contradiction ou plusieurs alternatives ne sont des
    # situations à trancher que tant que la conclusion n'est pas atteignable.
    # Sans ce garde-fou, une mission déjà concluante s'arrêterait sur un détail.
    unresolved = bool(observation.mandatory_questions) or (
        observation.established_count == 0
    )
    if observation.refuted and unresolved:
        found.add(HYPOTHESIS_REFUTED)
    if findings.get("contradictions") and unresolved:
        found.add(CONTRADICTION_FOUND)
    if observation.mandatory_questions:
        found.add(EVIDENCE_MISSING)
    # Une matière hors périmètre se reconnaît à un fichier nommé, ou à un
    # sujet nommé dont la portée actuelle est épuisée. Exiger un nom de
    # fichier revenait à n'adapter que lorsque la réponse était déjà connue.
    if observation.uncovered_paths or observation.uncovered_concepts:
        found.add(REQUIRED_RISK_UNCOVERED)
    if coverage.get("failed_required"):
        found.add(SPECIALIST_REQUIRED_FAILED)
    if observation.cause in {"verification_failed", "evidence_insufficient"}:
        found.add(VERIFICATION_FAILED)
    if len(observation.still_open) >= 2 and unresolved:
        found.add(MULTIPLE_ALTERNATIVES)
    if observation.experiment_results:
        found.add(EXPERIMENT_RESULT)
    needed = observation.verification_reserve + (
        1 if observation.pending_verification else 0
    )
    if observation.pending_stages and observation.budget_remaining <= needed:
        found.add(BUDGET_LOW)
    # Une même action déjà tentée deux fois sans nouvelle constatation ne
    # devient pas utile la troisième fois.
    repeats = [
        action for action in set(observation.attempted_actions)
        if observation.attempted_actions.count(action) >= 2
    ]
    if repeats and observation.established_count <= observation.established_before:
        found.add(REPEATED_FAILURE)
    # Conclure n'est une décision que si elle évite un travail encore prévu.
    if (not observation.mandatory_questions and observation.established_count > 0
            and not observation.pending_verification
            and not observation.pending_required and observation.pending_stages):
        found.add(SUFFICIENT_EVIDENCE)
    return tuple(item for item in TRIGGER_PRECEDENCE if item in found)


# ── Recevabilité de chaque action ───────────────────────────────────────────


def _specialist_admissible(observation: Observation,
                           envelope: AdaptiveEnvelope) -> tuple[bool, str]:
    if observation.adaptive_specialists_launched >= envelope.max_adaptive_specialists:
        return False, "the frozen envelope already spent its adaptive specialist"
    if not observation.mandatory_questions:
        named = [item for item in observation.open_questions if item.implicated_paths]
        covered = set(observation.covered_paths)
        if named and all(set(item.implicated_paths) <= covered for item in named):
            return False, (
                "every material the open questions name was already in scope of "
                "a launched specialist"
            )
        return False, "no open question blocks the conclusion"
    if not observation.uncovered_paths and not (
        observation.uncovered_concepts and observation.reachable_material
    ):
        if observation.uncovered_concepts:
            return False, (
                "no material of this repository remains outside the scope a "
                "launched specialist already held"
            )
        return False, (
            "every material the open questions name was already in scope of a "
            "launched specialist"
        )
    required = envelope.specialist_envelope + observation.verification_reserve
    if observation.budget_remaining < required:
        return False, (
            f"the remaining budget ({observation.budget_remaining}) cannot fund "
            f"this specialist and the verification reserve ({required} needed)"
        )
    return True, ""


def _experiment_admissible(observation: Observation,
                           envelope: AdaptiveEnvelope) -> tuple[bool, str]:
    if not envelope.experiments:
        return False, "no experiment was pre-authorized by the frozen envelope"
    if "execute_commands" not in observation.permissions:
        return False, "this mission never held the right to execute commands"
    discriminating = [
        item for item in envelope.experiments
        if item.get("question") and item.get("outcomes") and item.get("changes")
    ]
    if not discriminating:
        return False, (
            "no pre-authorized experiment declares its question, its possible "
            "outcomes and what each outcome would change"
        )
    if observation.budget_remaining < observation.verification_reserve:
        return False, "the verification reserve must stay funded before any experiment"
    return True, ""


def admissibility(observation: Observation,
                  envelope: AdaptiveEnvelope) -> dict[str, tuple[bool, str]]:
    """Recevabilité de chaque action du menu, avec son motif de refus."""
    verdicts: dict[str, tuple[bool, str]] = {}
    for action in ADAPTIVE_ACTIONS:
        if action == STOP:
            # S'arrêter n'exerce aucune autorité : c'est toujours recevable.
            verdicts[action] = (True, "")
            continue
        if not envelope.allows(action):
            verdicts[action] = (False, "not pre-authorized by the frozen envelope")
            continue
        if action == CONTINUE:
            verdicts[action] = (
                (True, "") if observation.pending_stages
                else (False, "no stage of the frozen plan remains")
            )
        elif action == ACQUIRE_CONTEXT:
            verdicts[action] = (
                (False, "this mission cannot read the workspace")
                if "read_workspace" not in observation.permissions else
                (True, "") if (observation.mandatory_questions
                               and (observation.uncovered_paths
                                    or observation.reachable_material))
                else (False, "no open question points at material left to read")
            )
        elif action == QUERY_MEMORY:
            verdicts[action] = (
                (False, "local memory was already consulted for this observation")
                if observation.memory_queried else
                (True, "") if envelope.memory_enabled
                else (False, "memory is disabled for this mission")
            )
        elif action == LAUNCH_SPECIALIST:
            verdicts[action] = _specialist_admissible(observation, envelope)
        elif action == RUN_SMALL_EXPERIMENT:
            verdicts[action] = _experiment_admissible(observation, envelope)
        elif action == COMPARE_ALTERNATIVES:
            verdicts[action] = (
                (True, "") if len(observation.still_open) >= 2
                else (False, "fewer than two alternatives remain defensible")
            )
        elif action == REPAIR:
            verdicts[action] = (
                (True, "") if observation.repair_available
                else (False, "no repair continuation is open on this mission")
            )
        elif action == VERIFY:
            verdicts[action] = (
                (False, "no mandatory verification is pending")
                if not observation.pending_verification else
                (True, "") if observation.budget_remaining >= 1
                else (False, "the frozen budget can no longer fund the mandatory "
                             "verification this mission requires")
            )
        elif action == CONCLUDE:
            verdicts[action] = (
                (False, "an open question still blocks the conclusion")
                if observation.mandatory_questions else
                (False, "a required stage of the frozen plan has not run yet")
                if observation.pending_required else
                (True, "") if observation.established_count
                else (False, "nothing was established that a conclusion could rest on")
            )
        else:
            verdicts[action] = (True, "")
    return verdicts


def decide(observation: Observation, envelope: AdaptiveEnvelope,
           *, sequence: int) -> AdaptiveDecision | None:
    """Choisit la prochaine action. Déterministe, explicable, zéro invocation."""
    if not envelope.enabled:
        return None
    triggers = detect_triggers(observation)
    if not triggers:
        return None
    trigger = triggers[0]
    ladder = LADDERS[trigger]
    verdicts = admissibility(observation, envelope)
    excluded: list[dict[str, Any]] = []
    selected = None
    for action in ladder:
        admissible, reason = verdicts[action]
        if admissible:
            selected = action
            break
        excluded.append({"action": action, "why": reason})
    if selected is None:
        # Le menu est borné : quand rien n'est recevable, on s'arrête en le
        # disant, jamais en improvisant une action hors enveloppe.
        selected = STOP
        excluded = [item for item in excluded if item["action"] != STOP]
    changed, change_reason = strategy_change(selected, observation)
    return AdaptiveDecision(
        mission_id=observation.mission_id, sequence=sequence, trigger=trigger,
        selected_action=selected,
        rationale=_rationale(trigger, selected, observation),
        baseline_next_action=observation.baseline_next_action,
        strategy_changed=changed, change_reason=change_reason,
        expected_information_gain=_information_gain(selected, observation),
        candidate_actions=tuple(ladder), excluded_actions=tuple(excluded),
        observed_state_refs=observation.as_dict(),
        action_payload={}, budget_before=observation.budget_remaining,
        authority_snapshot={
            "permissions": list(observation.permissions),
            "allowed_actions": list(envelope.allowed_actions),
            "max_adaptive_specialists": envelope.max_adaptive_specialists,
            "specialist_envelope": envelope.specialist_envelope,
            "verification_reserve": observation.verification_reserve,
        },
        run_id=observation.run_id,
    )


# Actions qui ouvrent un travail que le parcours figé n'aurait pas fait.
NEW_WORK_ACTIONS = frozenset({
    LAUNCH_SPECIALIST, RUN_SMALL_EXPERIMENT, COMPARE_ALTERNATIVES,
})
# Actions qui ferment un travail que le parcours figé aurait fait.
CLOSING_ACTIONS = frozenset({CONCLUDE, STOP})
# Actions qui exécutent une étape déjà prévue : elles ne changent rien.
PLANNED_ACTIONS = {REPAIR: "repair", VERIFY: "verify"}


def strategy_change(action: str, observation: Observation) -> tuple[bool, str]:
    """Dit si la décision mène réellement ailleurs que le parcours figé.

    Sans cette comparaison, enregistrer CONCLUDE sur une mission qui aurait
    conclu de toute façon se lirait comme une adaptation. Ce n'en est pas une.
    """
    baseline = observation.baseline_next_action
    if action in NEW_WORK_ACTIONS:
        return True, (
            f"without adaptation the mission would {baseline}; this opens work "
            "the frozen plan never assigned"
        )
    if action == ACQUIRE_CONTEXT:
        if observation.uncovered_paths or observation.reachable_material:
            return True, (
                f"without adaptation the mission would {baseline} without ever "
                "reading the material an open obligation points at"
            )
        return False, "the acquisition would read material already covered"
    if action in CLOSING_ACTIONS:
        if baseline == "conclude":
            return False, (
                "the frozen plan had nothing left to run: the mission would "
                "have ended the same way"
            )
        return True, (
            f"without adaptation the mission would {baseline}; that work can no "
            "longer change the conclusion"
        )
    if action in PLANNED_ACTIONS:
        if baseline == PLANNED_ACTIONS[action]:
            return False, "this stage was already the next step of the frozen plan"
        return True, f"the frozen plan would {baseline} instead of this stage"
    return False, "the next step of the frozen plan is unchanged"


def _information_gain(action: str, observation: Observation) -> str:
    """Ce que l'action espère apprendre, en clair. Aucun score inventé."""
    if action == LAUNCH_SPECIALIST:
        concepts = ", ".join(observation.uncovered_concepts)
        material = ", ".join(observation.uncovered_paths) or (
            f"{len(observation.reachable_material)} file(s) no specialist read"
        )
        return (
            f"whether {concepts or 'the open obligation'} explains the symptom, "
            f"by reading {material}"
        )
    if action == ACQUIRE_CONTEXT:
        return (
            "the content of the material an open obligation points at, without "
            "spending an invocation"
        )
    if action == QUERY_MEMORY:
        return "whether this repository already proved something about the question"
    if action in CLOSING_ACTIONS:
        return "nothing further: what remains open cannot change the conclusion"
    return ACTION_PURPOSE.get(action, "")


def _rationale(trigger: str, action: str, observation: Observation) -> str:
    """Une phrase qui tient debout sans relire le code."""
    if action == LAUNCH_SPECIALIST:
        target = ", ".join(observation.uncovered_paths) or ", ".join(
            observation.uncovered_concepts
        ) or "an uncovered obligation"
        return (
            f"{trigger}: {len(observation.refuted)} causal hypothesis/hypotheses "
            f"were refuted and an open obligation points at {target}, which no "
            "specialist of the frozen plan could reach"
        )
    if action == STOP:
        return (
            f"{trigger}: no pre-authorized action can bring new information "
            "within the frozen budget and authority"
        )
    if action == CONCLUDE:
        return (
            f"{trigger}: every mandatory obligation is covered and what remains "
            "open cannot change the conclusion"
        )
    if action == REPAIR:
        return f"{trigger}: a verification demonstrated what must be fixed"
    return f"{trigger}: {ACTION_PURPOSE.get(action, action)}"
