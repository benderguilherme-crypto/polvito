"""Single budgeted admission path for provider process launches."""

from __future__ import annotations

import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Mapping, Sequence
from uuid import uuid4

import runner
from governor import BudgetRefused, ResourceGovernor
from policy import authorize
from store import SQLiteStore
from evidence import EvidenceEvaluator, validate_contracts
from performance import PerformanceSnapshot
from registry import validate_operator_pin
from execution_roles import evidence_keys
from selection import (
    SelectionConstraints, SelectionDecision, resolve_policy, select_profile_for_role,
)


class _LiveLaunch(str):
    """Identifiant de réservation avec le contexte technique du lancement."""

    def __new__(cls, reservation_id: str, profile_id: str, provider_id: str,
                access_binding_id: str, started_at: float,
                role: str = "agent", model_requested: str | None = None) -> _LiveLaunch:
        launch = super().__new__(cls, reservation_id)
        launch.reservation_id = reservation_id
        launch.profile_id = profile_id
        launch.provider_id = provider_id
        launch.access_binding_id = access_binding_id
        launch.started_at = started_at
        # Le rôle vient de la même métadonnée que la réservation : il segmente
        # la mesure sans rien changer à l'autorité qui a déjà admis ce profil.
        launch.role = role
        # Le modèle demandé au lancement : une mesure ne se mélange plus entre
        # deux configurations successives d'un même profil.
        launch.model_requested = model_requested
        return launch


class CommandLease:
    """A real local command reservation with a core-issued token."""

    def __init__(self, governor: ResourceGovernor, reservation_id: str,
                 token: runner.AdmissionToken):
        self.governor = governor
        self.reservation_id = reservation_id
        self.token = token

    def started(self, pid: int) -> None:
        self.governor.process_started(self.reservation_id, pid)

    def settle(self, outcome_known: bool = True) -> str:
        return self.governor.settle(self.reservation_id, outcome_known=outcome_known)


class CommandAdmission:
    """Admit each verification recipe as a local command execution."""

    def __init__(self, runtime_root: str | Path):
        self.governor = ResourceGovernor(runtime_root)

    def begin(self, *, root_run_id: str, run_id: str, store_path: str,
              task_id: str, attempt_id: str, phase: str, recipe_id: str,
              contracts: Sequence[Mapping[str, Any]] = (),
              requirement_id: str | None = None) -> CommandLease:
        validate_contracts(contracts)
        self.governor.admit_run(root_run_id, contracts)
        candidate = {"profile_id": "local-command", "access_binding_id": "local-process"}
        if not self.governor.can_fund(candidate, root_run_id=root_run_id,
                                      requirement_id=requirement_id):
            raise BudgetRefused("verification command cannot be funded")
        reservation = self.governor.reserve(
            candidate, root_run_id=root_run_id, run_id=run_id, store_path=store_path,
            anchor_kind="attempt", anchor_id=attempt_id, attempt_id=attempt_id,
            task_id=task_id, launch_sequence=0, phase=phase, role="verifier",
            execution_class=("mandatory_command" if requirement_id else "command"),
            requirement_id=requirement_id,
            expected_contribution=recipe_id,
        )
        token = runner.AdmissionToken(
            reservation.id, root_run_id, candidate["profile_id"],
            frozenset({"execute_commands"}), time.time() + 120,
        )
        return CommandLease(self.governor, reservation.id, token)


class AdmittedRunner:
    """Own reservation, token assembly, process observation and settlement."""

    def __init__(self, runtime_root: str | Path, *, backend: Any = runner,
                 default_scope: str = "adhoc", registry: Any = None,
                 snapshot: Any = None, selection_policy: Any = None,
                 constraints: Any = None):
        self.governor = ResourceGovernor(runtime_root)
        self.command_admission = CommandAdmission(runtime_root)
        self.backend = backend
        self.default_scope = default_scope
        self.registry = registry
        self.snapshot = snapshot or PerformanceSnapshot.empty()
        self.selection_policy = resolve_policy(selection_policy)
        self.constraints = (
            constraints if isinstance(constraints, SelectionConstraints)
            else SelectionConstraints.build(constraints)
        )
        self.evidence_evaluator = EvidenceEvaluator(self.governor, registry)
        self._live: dict[int, _LiveLaunch] = {}

    def describe(self, profile: Mapping[str, Any]) -> dict[str, Any]:
        return self.backend.describe(profile)

    def admit_run(self, run_id: str,
                  contracts: Sequence[Mapping[str, Any]] = (), *,
                  invocation_limit: int | None = None) -> None:
        validate_contracts(contracts)
        self.governor.admit_run(run_id, contracts, scope="run",
                                invocation_limit=invocation_limit)

    def ranked_candidates(
        self, profiles: Mapping[str, Mapping[str, Any]],
        capabilities: set[str], qualification: str,
        *, data_policy: str = "local", task_type: str | None = None,
    ) -> tuple[str, ...]:
        """Même logique de sélection que la planification, pas un second classement."""
        return self.selection(
            profiles, capabilities, qualification, data_policy=data_policy,
            task_type=task_type,
        ).ranked

    def selection(
        self, profiles: Mapping[str, Mapping[str, Any]],
        capabilities: set[str], role: str,
        *, data_policy: str = "local", taken: Sequence[str] = (),
        task_type: str | None = None,
    ) -> SelectionDecision:
        return select_profile_for_role(
            profiles, role=role, required_capabilities=capabilities,
            evidence_keys=evidence_keys(role, task_type=task_type),
            declared_key=role, snapshot=self.snapshot, policy=self.selection_policy,
            constraints=self.constraints, registry=self.registry,
            data_policy=data_policy, taken=taken,
            count=max(1, len(profiles)),
        )

    @staticmethod
    def _journal(metadata: Mapping[str, Any], decision_type: str,
                 payload: Mapping[str, Any]) -> None:
        store_path = metadata.get("store_path")
        run_id = metadata.get("run_id")
        if not store_path or not run_id:
            return
        with SQLiteStore(store_path) as store:
            store.record_decision(
                run_id, decision_type, payload,
                task_id=metadata.get("task_id"),
                attempt_id=metadata.get("attempt_id"),
            )

    def prepare(self, invocation: runner.RunnerInvocation,
                context: runner.ExecutionContext) -> runner.ExecutionContext:
        """Reserve before the caller acquires its in-process quota slot."""
        metadata = dict(context.admission or {})
        profile = invocation.profile
        permissions = authorize(profile, context.permissions)
        if permissions != context.permissions:
            raise PermissionError("admission permissions differ")
        scope = metadata.get("scope", self.default_scope)
        root_run_id = metadata.get("root_run_id") or f"{scope}:{uuid4()}"
        run_id = metadata.get("run_id", root_run_id)
        anchor_kind = metadata.get("anchor_kind", "planning" if scope == "planning" else "adhoc")
        anchor_id = metadata.get("anchor_id", root_run_id)
        requirement_id = metadata.get("requirement_id")
        candidate = {
            "profile_id": profile["id"],
            "access_binding_id": metadata.get("access_binding_id", f"{profile['id']}:access"),
        }
        if self.registry is not None and profile["id"] in self.registry.profiles:
            registered = self.registry.profiles[profile["id"]]
            binding = self.registry.bindings[registered.access_binding_id]
            candidate["access_binding_id"] = binding.id
            candidate["pool_ids"] = binding.pool_ids
            candidate["pool_limits"] = {
                pool_id: self.registry.pools[pool_id].limits
                for pool_id in binding.pool_ids
            }
        pin = validate_operator_pin(metadata)
        if pin is not None and pin != profile["id"]:
            self._journal(metadata, "budget_refused", {
                "reason": "operator_pin_mismatch", "operator_pin": pin,
                "profile_id": profile["id"],
            })
            raise BudgetRefused("operator pin does not match candidate")
        self.governor.admit_run(root_run_id, metadata.get("evidence_contracts", ()), scope=scope)
        if not self.governor.can_fund(
            candidate, root_run_id=root_run_id, requirement_id=requirement_id,
            parent_reservation_id=metadata.get("parent_reservation_id"),
        ):
            self._journal(metadata, "budget_refused", {
                "profile_id": profile["id"], "requirement_id": requirement_id,
            })
            # Pool plein : le dire, plutôt qu'un budget épuisé.
            raise self.governor.concurrency_refusal(
                candidate, root_run_id=root_run_id, requirement_id=requirement_id,
                parent_reservation_id=metadata.get("parent_reservation_id"),
            ) or BudgetRefused("candidate cannot be funded")
        reservation = self.governor.reserve(
            candidate, root_run_id=root_run_id, run_id=run_id,
            store_path=str(metadata.get("store_path", "")), anchor_kind=anchor_kind,
            anchor_id=anchor_id, attempt_id=metadata.get("attempt_id"),
            task_id=metadata.get("task_id"),
            launch_sequence=int(metadata.get("launch_sequence", 0)),
            parent_reservation_id=metadata.get("parent_reservation_id"),
            phase=str(metadata.get("phase", "execute")),
            role=str(metadata.get("role", "agent")),
            execution_class=str(metadata.get(
                "class", "mandatory_review" if requirement_id is not None
                and metadata.get("role") == "reviewer" else
                "planning" if scope == "planning" else
                "adhoc" if scope == "adhoc" else "work"
            )),
            requirement_id=requirement_id,
            envelope=metadata.get("envelope", {}),
            affects_decision=bool(metadata.get("affects_decision", True)),
        )
        try:
            self._journal(metadata, "profile_selected", {
                "profile_id": profile["id"],
                "operator_pin": pin,
                "portability_reducing": pin is not None,
            })
            self._journal(metadata, "budget_reserved", {
                "reservation_id": reservation.id, "profile_id": profile["id"],
            })
            if metadata.get("parent_reservation_id"):
                self._journal(metadata, "fallback_readmitted", {
                    "reservation_id": reservation.id,
                    "parent_reservation_id": metadata["parent_reservation_id"],
                })
        except Exception:
            self.governor.settle(reservation.id)
            raise
        token = runner.AdmissionToken(
            reservation.id, root_run_id, profile["id"], permissions,
            time.time() + 120,
        )
        return replace(
            context, admission_token=token, governor_path=self.governor.database_path
        )

    def cancel_prepared(self, context: runner.ExecutionContext) -> None:
        token = context.admission_token
        if token is not None:
            self.governor.settle(token.reservation_id)

    def start(self, invocation: runner.RunnerInvocation,
              context: runner.ExecutionContext) -> Any:
        admitted_context = context if context.admission_token is not None else self.prepare(invocation, context)
        reservation_id = admitted_context.admission_token.reservation_id
        started_at = time.monotonic()
        try:
            handle = self.backend.start(invocation, admitted_context)
        except BaseException:
            self.governor.settle(reservation_id)
            raise
        process = getattr(handle, "process", None)
        pid = getattr(process, "pid", None)
        if type(pid) is int and pid > 0:
            self.governor.process_started(reservation_id, pid)
        profile = invocation.profile
        profile_id = profile["id"]
        if self.registry is not None and profile_id in self.registry.profiles:
            registered = self.registry.profiles[profile_id]
            binding = self.registry.bindings[registered.access_binding_id]
            provider_id = binding.provider_id
            access_binding_id = binding.id
        else:
            # Convention legacy déjà utilisée par lift_router_json et prepare.
            provider_id = profile.get("adapter", profile_id)
            metadata = admitted_context.admission or {}
            access_binding_id = metadata.get("access_binding_id", f"{profile_id}:access")
        requested = profile.get("model")
        self._live[id(handle)] = _LiveLaunch(
            reservation_id, profile_id, provider_id, access_binding_id,
            started_at, str((admitted_context.admission or {}).get("role", "agent")),
            model_requested=str(requested) if requested else None,
        )
        return handle

    def _settle_if_finished(self, handle: Any, result: runner.RunnerResult) -> None:
        if result.technical_status == "running":
            return
        launch = self._live.pop(id(handle), None)
        if launch is not None:
            self.governor.settle(launch.reservation_id)
            observation = {
                "profile_id": launch.profile_id,
                "role": launch.role,
                "technical_status": result.technical_status,
                "error_code": result.error_code,
                "exit_code": result.exit_code,
                "duration_seconds": round(max(0.0, time.monotonic() - launch.started_at), 3),
            }
            # Champs ajoutés seulement quand l'information existe : le modèle
            # demandé au lancement, et ceux que la réponse dit avoir servis.
            if getattr(launch, "model_requested", None):
                observation["model_requested"] = launch.model_requested
            served = (getattr(result, "metadata", None) or {}).get("observed_models")
            if isinstance(served, (list, tuple)) and served and all(
                isinstance(item, str) and item for item in served
            ):
                observation["model_served"] = list(served)
            # Provenance de la catégorie d'échec (marqueur reconnu, ligne masquée).
            evidence = (getattr(result, "metadata", None) or {}).get("error_evidence")
            if isinstance(evidence, Mapping):
                observation["error_evidence"] = dict(evidence)
            self.governor.observe_provider(
                launch.provider_id, launch.access_binding_id, observation,
            )

    def poll(self, handle: Any) -> runner.RunnerResult:
        result = self.backend.poll(handle)
        self._settle_if_finished(handle, result)
        return result

    def execution_event(self, handle: Any, kind: str, details: Mapping[str, Any]) -> None:
        # Le moteur transmet la cause avant l'arrêt, sans lancer ni réadmettre d'appel.
        callback = getattr(self.backend, "execution_event", None)
        if callback is not None:
            callback(handle, kind, details)

    def stop(self, handle: Any, force: bool = False) -> runner.RunnerResult:
        result = self.backend.stop(handle, force=force)
        self._settle_if_finished(handle, result)
        return result
