"""Exécution d'une mission : enchaîner des parcours existants, sans les refaire.

Le runner ne planifie rien, ne classe rien et n'ordonnance aucune tâche. Il
parcourt les étapes figées du MissionPlan, délègue chacune au plan de contrôle
existant, lit la conclusion de run déjà produite, et s'arrête sur une issue
terminale honnête.
"""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import run_pause

from mission import (
    ADAPT, APPROVAL_REQUIRED, BLOCKED, BUDGET_EXHAUSTED, DELIVERY_NOT_READY,
    DONE, FAILED, NEEDS_APPROVAL, PENDING_APPROVAL, SUCCEEDED, MissionPlan,
    MissionStage, StageResult, evaluate_stage, facts_from, plan_from_dict,
)

# Causes d'arrêt propres à l'adaptation. Elles restent structurées : « ça n'a
# pas marché » n'est toujours pas une cause.
ADAPTIVE_STOP = "adaptive_stop"
# Pause reprenable : la mission est « blocked » avec cette cause, jamais annulée.
PAUSED = "paused"
STAGE_RUNNING_ELSEWHERE = "stage_running_elsewhere"


@dataclass(frozen=True)
class StageExecution:
    """Ce que le plan de contrôle rend après avoir exécuté une étape."""

    run_id: str
    conclusion: Mapping[str, Any]
    errors: tuple[str, ...] = ()
    invocations: int = 0
    profiles: tuple[Mapping[str, Any], ...] = ()
    findings: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class MissionOutcome:
    """Issue terminale : trois valeurs, et une cause structurée s'il y a blocage."""

    status: str
    cause: str | None = None
    detail: Mapping[str, Any] = field(default_factory=dict)
    stages: tuple[StageResult, ...] = ()
    invocations: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status, "cause": self.cause, "detail": dict(self.detail),
            "invocations": self.invocations,
            "stages": [item.as_dict() for item in self.stages],
        }


class MissionRunner:
    """Pilote une mission durable au-dessus du ProgramCoordinator existant."""

    def __init__(
        self, store: Any, *,
        # Sans lanceur d'étape, le runner ne sait que lire : c'est exactement
        # ce dont un read model a besoin, et il ne peut rien dépenser.
        stage_runner: Callable[
            [MissionPlan, MissionStage, Mapping[str, Any]], StageExecution
        ] | None = None,
        stage_resumer: Callable[[MissionPlan, MissionStage, str], StageExecution] | None = None,
        stage_canceller: Callable[[str], None] | None = None,
        approvals: Sequence[str] = (),
        # Sans contrôleur adaptatif, le moteur se comporte exactement comme
        # avant : le plan figé est parcouru, rien n'est observé, rien n'est
        # promu. L'adaptation est un collaborateur, jamais une seconde autorité.
        adaptive: Any = None,
        # Dossier runtime : un seul processus exécute une mission à la fois, et
        # une demande de pause sait si une exécution est vivante.
        lock_root: str | Path | None = None,
    ):
        self.store = store
        self.lock_root = Path(lock_root) if lock_root is not None else None
        self.stage_runner = stage_runner
        # Sans reprise dédiée, une étape déjà lancée est relue, jamais relancée.
        self.stage_resumer = stage_resumer
        # L'annulation d'une mission passe par l'annulation sûre déjà en place :
        # elle ne tue jamais un processus elle-même.
        self.stage_canceller = stage_canceller
        self.approvals = frozenset(approvals)
        self.adaptive = adaptive

    # ── Cycle de vie ────────────────────────────────────────────────────────

    def start(self, plan: MissionPlan) -> MissionOutcome:
        self.store.create_mission(
            plan.id, plan.objective, plan.as_dict(), plan.digest,
            [stage.id for stage in plan.stages],
        )
        with self._exclusive(plan.id) as owned:
            if not owned:  # impossible pour une mission neuve, gardé par symétrie
                return self._outcome_from_record(self.store.get_mission(plan.id))
            return self._drive(plan)

    def resume(self, mission_id: str) -> MissionOutcome:
        record = self.store.get_mission(mission_id)
        if record is None:
            raise KeyError(mission_id)
        if record["state"] == "cancelled":
            return self._outcome_from_record(record)
        with self._exclusive(mission_id) as owned:
            if not owned:
                # Une autre reprise exécute déjà cette mission : rien n'est relancé.
                return self._outcome_from_record(record)
            if run_pause.pause_state(self.store.list_mission_controls(mission_id)):
                self.store.append_mission_control(mission_id, run_pause.RESUMED)
            return self._drive(plan_from_dict(record["plan"]))

    def _exclusive(self, mission_id: str):
        if self.lock_root is None:
            return nullcontext(True)
        return run_pause.executor_lock(self.lock_root, f"mission-{mission_id}")

    def _pause_requested(self, mission_id: str) -> bool:
        return (run_pause.pause_state(self.store.list_mission_controls(mission_id))
                == run_pause.REQUESTED)

    def _paused(self, plan: MissionPlan, results: Sequence[StageResult], spent: int,
                stage: MissionStage | None = None, run_id: str | None = None,
                blocker: str | None = None) -> MissionOutcome:
        """Frontière sûre : étapes terminées gardées, étape en cours reprenable, rien livré."""

        done = {item.stage_id for item in results}
        note = {
            "completed": [item.stage_id for item in results],
            "remaining": [item.id for item in plan.stages if item.id not in done],
            "current_stage": stage.id if stage else None,
            "current_run": run_id,
            "run_note": (run_pause.last_note(self.store.list_events(run_id))
                         if run_id else None),
            "blocker": blocker,
            "next_action": f"potato resume {plan.id}",
        }
        self.store.append_mission_control(plan.id, run_pause.PAUSED, note)
        outcome = MissionOutcome(BLOCKED, cause=PAUSED, detail=note,
                                 stages=tuple(results), invocations=spent)
        # Pas de `_settle` : une pause ne conclut rien et ne promeut aucune mémoire.
        self.store.set_mission_state(plan.id, "blocked", outcome.as_dict())
        return outcome

    def cancel(self, mission_id: str) -> MissionOutcome:
        record = self.store.get_mission(mission_id)
        if record is None:
            raise KeyError(mission_id)
        cancelled_runs = []
        for stage in record["stages"]:
            if stage["state"] == "running" and stage["run_id"]:
                if self.stage_canceller is not None:
                    self.stage_canceller(stage["run_id"])
                cancelled_runs.append(stage["run_id"])
                self.store.set_mission_stage_state(
                    mission_id, stage["stage_id"], "failed",
                    {"stage_id": stage["stage_id"], "run_id": stage["run_id"],
                     "verdict": FAILED, "succeeded": False, "cause": "cancelled",
                     "conclusion": {}, "invocations": 0, "profiles": []},
                )
        outcome = MissionOutcome(
            BLOCKED, cause="cancelled",
            detail={"cancelled_at_stage": self._current_stage_id(record),
                    "cancelled_runs": cancelled_runs},
            stages=self._recorded_results(record),
        )
        self.store.set_mission_state(mission_id, "cancelled", outcome.as_dict())
        return outcome

    def status(self, mission_id: str) -> dict[str, Any]:
        """Vue simple : objectif, étape courante, budget, profils, dernier verdict."""
        record = self.store.get_mission(mission_id)
        if record is None:
            raise KeyError(mission_id)
        plan = plan_from_dict(record["plan"])
        results = self._recorded_results(record)
        spent = sum(item.invocations for item in results)
        profiles = [
            dict(profile) for item in results for profile in item.profiles
        ]
        last = results[-1] if results else None
        return {
            "mission_id": plan.id,
            "objective": plan.objective,
            "state": record["state"],
            "plan_digest": record["plan_digest"],
            "current_stage": self._current_stage_id(record),
            "completed_stages": [
                stage["stage_id"] for stage in record["stages"]
                if stage["state"] == "succeeded"
            ],
            "stages": [
                {"id": stage["stage_id"], "state": stage["state"],
                 "run_id": stage["run_id"]}
                for stage in record["stages"]
            ],
            "budget": {
                "total": plan.budget.total_invocations,
                "verification_reserve": plan.budget.verification_reserve,
                "spent": spent,
                "remaining": plan.budget.total_invocations - spent,
            },
            "profiles": profiles,
            "last_verdict": None if last is None else {
                "stage_id": last.stage_id, "succeeded": last.succeeded,
                "cause": last.cause, "conclusion": dict(last.conclusion),
            },
            "outcome": record["outcome"],
        }

    # ── Moteur ──────────────────────────────────────────────────────────────

    def _drive(self, plan: MissionPlan) -> MissionOutcome:
        # L'ordonnanceur de l'étape en cours lit aussi la pause de la mission.
        with run_pause.scope(lambda: self._pause_requested(plan.id)):
            return self._drive_stages(plan)

    def _drive_stages(self, plan: MissionPlan) -> MissionOutcome:
        self.store.set_mission_state(plan.id, "running")
        record = self.store.get_mission(plan.id)
        results: list[StageResult] = list(self._recorded_results(record))
        # Une étape en attente d'approbation n'est pas terminée : elle est
        # relue à la reprise, et non sautée.
        done_ids = {
            stage["stage_id"] for stage in record["stages"]
            if stage["state"] in {"succeeded", "failed", "skipped"}
        }
        spent = sum(item.invocations for item in results)

        for stage in plan.stages:
            if stage.id in done_ids:
                continue
            if self._pause_requested(plan.id):
                return self._paused(plan, results, spent)
            bound = self._bound_run(record, stage.id)
            if bound is None:
                units = self._adaptive_units(stage)
                if stage.id == ADAPT and not units:
                    # Le créneau réservé ne s'ouvre que si une décision déjà
                    # prise l'a lié à une question ouverte.
                    self.store.set_mission_stage_state(plan.id, stage.id, "skipped")
                    continue
                decision = self._admit(plan, stage, results, spent)
                if isinstance(decision, MissionOutcome):
                    if stage.id == ADAPT and decision.cause == BUDGET_EXHAUSTED:
                        # Une investigation adaptative facultative que le budget
                        # figé ne finance pas est abandonnée, jamais convertie
                        # en blocage de toute la mission.
                        self.store.set_mission_stage_state(
                            plan.id, stage.id, "skipped")
                        continue
                    return self._settle(plan, decision)
                if decision is False:
                    self.store.set_mission_stage_state(plan.id, stage.id, "skipped")
                    continue
                execution = self._launch(plan, stage, results, units=units)
            else:
                # Reprise : le run existe déjà, il est relu et non relancé.
                execution = self._resume_stage(plan, stage, bound)
            if execution.run_id and run_pause.pause_state(
                    self.store.list_events(execution.run_id)) == run_pause.IN_PAUSE:
                # Étape arrêtée à une frontière sûre : ni verdict, ni dépense comptée deux fois.
                # Une reprise refusée (garde, pool) reste en pause, avec sa cause nommée.
                return self._paused(plan, results, spent, stage, execution.run_id,
                                    blocker="; ".join(execution.errors) or None)
            if (execution.run_id and self.lock_root is not None
                    and run_pause.executing(self.lock_root, execution.run_id)):
                # Le run de l'étape est exécuté par un autre processus : aucun verdict sur
                # un run qui tourne encore, l'étape reste liée et reprenable.
                return self._settle(plan, MissionOutcome(
                    BLOCKED, cause=STAGE_RUNNING_ELSEWHERE,
                    detail={"stage_id": stage.id, "run_id": execution.run_id},
                    stages=tuple(results), invocations=spent))
            verdict, cause = evaluate_stage(
                stage, execution.conclusion, execution.errors
            )
            if verdict == PENDING_APPROVAL and self._applied(execution.run_id):
                # L'humain a intégré le changement vérifié (`potato apply`, SHA256 et
                # état Git contrôlés) : l'étape est livrée. Réel, mission a3f375a8 :
                # appliquée, elle restait « en attente d'approbation » à chaque reprise.
                verdict, cause = SUCCEEDED, None
            result = StageResult(
                stage.id, execution.run_id, verdict, cause,
                execution.conclusion, execution.invocations, execution.profiles,
                execution.findings,
            )
            results.append(result)
            spent += execution.invocations
            self.store.set_mission_stage_state(
                plan.id, stage.id,
                {SUCCEEDED: "succeeded", FAILED: "failed",
                 PENDING_APPROVAL: "running"}[verdict],
                result.as_dict(),
            )
            if verdict == PENDING_APPROVAL:
                return self._settle(plan, self._awaiting_delivery(
                    plan, stage, result, results, spent
                ))
            if verdict == FAILED and stage.required:
                remaining = [
                    item for item in plan.stages
                    if item.id not in {entry.stage_id for entry in results}
                ]
                if not self._recovery_possible(remaining, results):
                    return self._settle(plan, MissionOutcome(
                        BLOCKED, cause=cause, detail={"stage_id": stage.id},
                        stages=tuple(results), invocations=spent,
                    ))
            # L'observation vient après le verdict : la stratégie change à
            # partir de ce qui a été produit, jamais de ce qu'on espérait.
            adaptation = self._adapt(plan, stage, result, results, spent)
            if isinstance(adaptation, MissionOutcome):
                return self._settle(plan, adaptation)
            if adaptation is True:
                break
        return self._settle(plan, self._conclude(plan, results, spent))

    def _adapt(self, plan: MissionPlan, stage: MissionStage, result: StageResult,
               results: Sequence[StageResult], spent: int
               ) -> bool | MissionOutcome | None:
        """Fait décider le contrôleur, puis applique une action pré-autorisée.

        L'adaptation ne modifie jamais le plan : elle choisit la suite parmi ce
        que l'enveloppe figée autorisait déjà, et sa décision est persistée
        avant toute exécution.
        """
        if self.adaptive is None:
            return None
        decision = self.adaptive.after_stage(
            self.store, stage, result, results, spent
        )
        if decision is None:
            return None
        if decision.selected_action == "STOP":
            return MissionOutcome(
                BLOCKED, cause=ADAPTIVE_STOP,
                detail={"stage_id": stage.id, "trigger": decision.trigger,
                        "why": decision.rationale,
                        "decision_id": decision.decision_id},
                stages=tuple(results), invocations=spent,
            )
        if decision.selected_action == "CONCLUDE":
            return True
        return None

    def _adaptive_units(self, stage: MissionStage) -> list[Mapping[str, Any]]:
        if stage.id != ADAPT or self.adaptive is None:
            return []
        return self.adaptive.adaptive_units(self.store)

    def _applied(self, run_id: str | None) -> bool:
        from verified_delivery import last_delivery

        if not run_id:
            return False
        delivery = last_delivery(self.store.list_events(run_id)) or {}
        return delivery.get("status") in {"applied", "already_applied"}

    @staticmethod
    def _awaiting_delivery(plan: MissionPlan, stage: MissionStage,
                           result: StageResult, results: Sequence[StageResult],
                           spent: int) -> MissionOutcome:
        """Le changement est prouvé, l'intégration reste une décision humaine."""
        delivery = result.conclusion.get("delivery", {}) or {}
        return MissionOutcome(
            NEEDS_APPROVAL, cause=DELIVERY_NOT_READY,
            detail={
                "stage_id": stage.id,
                "ready": (
                    "the change was produced in an isolated workspace and every "
                    "required verification passed"
                ),
                "missing_action": (
                    "a human decides to integrate the verified change into "
                    f"{plan.workspace}"
                ),
                "why_potato_stops": (
                    "delivery is not applicable_ready in the run conclusion and "
                    "Potato never integrates, pushes or deploys on its own"
                ),
                "delivery_status": delivery.get("status"),
                "delivery_why": list(delivery.get("why", []) or []),
                "run_id": result.run_id,
                # Intégrer, c'est appliquer le run de l'étape ; la reprise constate
                # ensuite la livraison. `resume` seul ne faisait que reconstater
                # l'attente (réel, mission a3f375a8).
                "resume_with": (f"potato apply {result.run_id} --check, puis "
                                f"potato apply {result.run_id}, puis potato resume {plan.id}"
                                if result.run_id else f"potato resume {plan.id}"),
            },
            stages=tuple(results), invocations=spent,
        )

    def _admit(self, plan: MissionPlan, stage: MissionStage,
               results: Sequence[StageResult], spent: int) -> bool | MissionOutcome:
        """Conditions d'entrée, approbation, budget — dans cet ordre, avant dépense."""
        facts = facts_from(results)
        if set(stage.entry_facts) - facts:
            return False
        if set(stage.blocking_facts) & facts:
            return False
        if stage.approval_required and stage.id not in self.approvals:
            return MissionOutcome(
                NEEDS_APPROVAL, cause=APPROVAL_REQUIRED,
                detail={
                    "stage_id": stage.id,
                    "action": f"{stage.methodology} on {plan.workspace}",
                    "why": "this stage changes the repository",
                    "expected_effects": sorted(plan.permissions),
                    "resume_with": f"potato resume {plan.id} --approve {stage.id}",
                },
                stages=tuple(results), invocations=spent,
            )
        # La réserve de vérification n'est jamais dépensée par une étape amont.
        reserve = (
            plan.budget.verification_reserve
            if any(item.mandatory_verification and item.id != stage.id
                   for item in self._pending_after(plan, stage, results))
            else 0
        )
        remaining = plan.budget.total_invocations - spent
        if remaining < stage.invocation_envelope + reserve:
            return MissionOutcome(
                BLOCKED, cause=BUDGET_EXHAUSTED,
                detail={
                    "stage_id": stage.id, "remaining": remaining,
                    "required": stage.invocation_envelope + reserve,
                    "verification_reserve": reserve,
                },
                stages=tuple(results), invocations=spent,
            )
        return True

    @staticmethod
    def _pending_after(plan: MissionPlan, stage: MissionStage,
                       results: Sequence[StageResult]) -> list[MissionStage]:
        seen = {item.stage_id for item in results} | {stage.id}
        return [item for item in plan.stages if item.id not in seen]

    def _launch(self, plan: MissionPlan, stage: MissionStage,
                results: Sequence[StageResult],
                units: Sequence[Mapping[str, Any]] = ()) -> StageExecution:
        if self.stage_runner is None:
            raise MissionRunnerError(
                f"stage {stage.id} cannot be launched: this mission runner is "
                "read-only"
            )
        context = {
            "facts": sorted(facts_from(results)),
            "previous": [item.as_dict() for item in results],
            # Unités décidées à l'exécution pour le créneau réservé. Leur
            # autorité reste celle du plan figé ; seul leur sujet est nouveau.
            "units": [dict(item) for item in units],
        }
        execution = self.stage_runner(plan, stage, context)
        if execution.run_id:
            self.store.bind_mission_stage_run(plan.id, stage.id, execution.run_id)
        return execution

    def _resume_stage(self, plan: MissionPlan, stage: MissionStage,
                      run_id: str) -> StageExecution:
        if self.stage_resumer is None:
            raise MissionRunnerError(
                f"stage {stage.id} already launched run {run_id} and cannot be resumed"
            )
        return self.stage_resumer(plan, stage, run_id)

    @staticmethod
    def _recovery_possible(remaining: Sequence[MissionStage],
                           results: Sequence[StageResult]) -> bool:
        """Une étape de réparation encore admissible peut sauver la mission."""
        facts = facts_from(results)
        for stage in remaining:
            if set(stage.entry_facts) <= facts and not (
                set(stage.blocking_facts) & facts
            ):
                return True
        return False

    def _conclude(self, plan: MissionPlan, results: Sequence[StageResult],
                  spent: int) -> MissionOutcome:
        by_id = {item.stage_id: item for item in results}
        # La dernière étape agissante décide : une réparation réussie répare.
        acting = [
            item for item in results
            if plan.stage(item.stage_id).mandatory_verification
        ]
        if acting and acting[-1].verdict == PENDING_APPROVAL:
            return self._awaiting_delivery(
                plan, plan.stage(acting[-1].stage_id), acting[-1], results, spent
            )
        if acting and not acting[-1].succeeded:
            return MissionOutcome(
                BLOCKED, cause=acting[-1].cause,
                detail={"stage_id": acting[-1].stage_id},
                stages=tuple(results), invocations=spent,
            )
        # Une étape vérifiée qui réussit remplace celles dont elle dépend :
        # sinon une réparation réussie resterait éternellement bloquée par
        # l'échec qu'elle vient précisément de corriger.
        superseded: set[str] = set()
        for item in results:
            stage = plan.stage(item.stage_id)
            if item.succeeded and stage.mandatory_verification:
                superseded.update(stage.depends_on)
        # Une mission dont aucune étape n'a abouti n'est pas terminée, même si
        # chacune de ces étapes était facultative prise isolément.
        if results and not any(item.succeeded for item in results):
            last = results[-1]
            return MissionOutcome(
                BLOCKED, cause=last.cause or "stage_not_terminal",
                detail={"stage_id": last.stage_id,
                        "why": "no mission stage produced a usable result"},
                stages=tuple(results), invocations=spent,
            )
        for stage in plan.stages:
            if not stage.required or stage.id in superseded:
                continue
            item = by_id.get(stage.id)
            if item is None or not item.succeeded:
                return MissionOutcome(
                    BLOCKED,
                    cause=(item.cause if item is not None else "stage_not_terminal"),
                    detail={"stage_id": stage.id},
                    stages=tuple(results), invocations=spent,
                )
        return MissionOutcome(
            DONE,
            detail={
                "delivery_applicable": any(
                    stage.write_intent for stage in plan.stages
                    if stage.id in {item.stage_id for item in results
                                    if item.succeeded}
                ),
            },
            stages=tuple(results), invocations=spent,
        )

    def _settle(self, plan: MissionPlan, outcome: MissionOutcome) -> MissionOutcome:
        state = {
            DONE: "done", BLOCKED: "blocked", NEEDS_APPROVAL: "needs_approval",
        }[outcome.status]
        detail = dict(outcome.detail)
        if self.adaptive is not None:
            # Ce qui a été prouvé devient mémoire ici, sans appel supplémentaire
            # et sans changer l'issue : promouvoir n'est pas conclure.
            detail["memory"] = self.adaptive.promote(outcome, outcome.stages)
        outcome = MissionOutcome(
            outcome.status, outcome.cause, detail, outcome.stages,
            outcome.invocations,
        )
        self.store.set_mission_state(plan.id, state, outcome.as_dict())
        return outcome

    # ── Lecture de l'état persisté ──────────────────────────────────────────

    @staticmethod
    def _bound_run(record: Mapping[str, Any], stage_id: str) -> str | None:
        for stage in record["stages"]:
            if stage["stage_id"] == stage_id and stage["state"] == "running":
                return stage["run_id"]
        return None

    @staticmethod
    def _current_stage_id(record: Mapping[str, Any]) -> str | None:
        for stage in record["stages"]:
            if stage["state"] in {"pending", "running"}:
                return stage["stage_id"]
        return None

    @staticmethod
    def _recorded_results(record: Mapping[str, Any]) -> tuple[StageResult, ...]:
        results = []
        for stage in record["stages"]:
            outcome = stage.get("outcome")
            if not outcome or stage["state"] not in {"succeeded", "failed", "skipped"}:
                continue
            results.append(StageResult(
                outcome["stage_id"], outcome["run_id"],
                outcome.get("verdict",
                            SUCCEEDED if outcome.get("succeeded") else FAILED),
                outcome["cause"], outcome.get("conclusion", {}),
                outcome.get("invocations", 0),
                tuple(outcome.get("profiles", ())),
                outcome.get("findings", {}),
            ))
        return tuple(results)

    def _outcome_from_record(self, record: Mapping[str, Any]) -> MissionOutcome:
        outcome = record["outcome"] or {}
        return MissionOutcome(
            outcome.get("status", BLOCKED), outcome.get("cause"),
            outcome.get("detail", {}), self._recorded_results(record),
            outcome.get("invocations", 0),
        )


class MissionRunnerError(RuntimeError):
    """La mission ne peut pas continuer sans intervention du plan de contrôle."""


def request_mission_pause(store: Any, runtime_root: str | Path, mission_id: str
                          ) -> dict[str, Any]:
    """Demande durable de pause d'une mission en cours d'exécution (voir run_pause)."""

    record = store.get_mission(mission_id)
    if record is None:
        raise KeyError(mission_id)
    state = run_pause.pause_state(store.list_mission_controls(mission_id))
    if state == run_pause.IN_PAUSE and record["state"] == "blocked":
        return {"status": "already_paused"}
    if record["state"] not in {"pending", "running"}:
        return {"status": "refused", "reason": f"mission_{record['state']}"}
    if not run_pause.executing(Path(runtime_root), f"mission-{mission_id}"):
        return {"status": "refused", "reason": "not_executing"}
    if state == run_pause.REQUESTED:
        return {"status": "already_requested"}
    store.append_mission_control(mission_id, run_pause.PAUSE_REQUESTED)
    return {"status": "requested"}


def mission_display_state(store: Any, runtime_root: str | Path, mission_id: str,
                          raw_state: str) -> str:
    """« paused », « pause_requested » (exécution vivante) ou l'état brut."""

    record = store.get_mission(mission_id) if raw_state == "blocked" else None
    if record is not None and (record.get("outcome") or {}).get("cause") == PAUSED:
        return "paused"
    if (raw_state in {"pending", "running"}
            and run_pause.pause_state(store.list_mission_controls(mission_id))
            == run_pause.REQUESTED
            and run_pause.executing(Path(runtime_root), f"mission-{mission_id}")):
        return "pause_requested"
    return raw_state
