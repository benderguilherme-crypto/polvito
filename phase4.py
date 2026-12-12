"""Contrats Phase 4 compilés sur le ProgramCoordinator existant.

Ce module ne possède volontairement aucun ordonnanceur. Il décrit des DAG
durables et les adapters métier appelés pendant l'exécution des tâches.
"""

from __future__ import annotations

import json
import hashlib
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence

import local_authority
from local_adapters import LocalAdapterError
from policy import CapabilityNotValidatedError, authorize
from program import ProgramTaskOutcome


PHASE4_PLAYBOOKS = (
    "perf-issue",
    "hillclimb",
    "runtime-forensics",
    "trace-forensics",
    "prototype",
    "visual-parity",
    "authoring-a-skill",
    "babysit",
    "shipping",
    "autonomous-run",
    "orchestrate",
    "autopilot-full",
    "autopilot-stack",
    "multi-phase-plan",
    "worktree-cleanup",
    "opening-a-pr",
)

NATIVE_SUPERSEDED = {
    "eval": "benchmark.py:BenchmarkHarness",
    "pause-safely": "program.py:ProgramCoordinator.cancel",
    "session-pickup": "program.py:ProgramCoordinator.resume",
}

EXTERNAL_DEPENDENCIES = {
    "runtime-forensics": "runtime_instrumentation_adapter",
    "visual-parity": "visual_driver",
    "opening-a-pr": "forge_adapter",
    "babysit": "forge_adapter",
    "shipping": "delivery_adapter",
}
# Playbooks exécutables seulement par leur commande dédiée : le contrat (critères
# vérifiables ou protocole de mesure, plafonds) y est préparé et confirmé avant le
# lancement. perf-issue y mesure et analyse sans programme ; hillclimb est le
# programme à cycles du mode autonome, jugé par le protocole de mesure figé.
DEDICATED_ENTRYPOINTS = {"autonomous-run": "potato autonomous-run",
                         "hillclimb": "potato perf hillclimb",
                         "perf-issue": "potato perf issue"}


class RuntimeContractError(ValueError):
    pass


class VisualDriver(Protocol):
    def launch(self, context: Mapping[str, Any]) -> Mapping[str, Any]: ...
    def health(self, context: Mapping[str, Any]) -> Mapping[str, Any]: ...
    def states(self, context: Mapping[str, Any]) -> Sequence[str]: ...
    def capture(self, context: Mapping[str, Any]) -> Mapping[str, Any]: ...
    def compare(self, context: Mapping[str, Any]) -> Mapping[str, Any]: ...
    def cleanup(self, context: Mapping[str, Any]) -> Mapping[str, Any]: ...


class ForgeAdapter(Protocol):
    def inspect(self, context: Mapping[str, Any]) -> Mapping[str, Any]: ...
    def find_existing(self, context: Mapping[str, Any]) -> Mapping[str, Any] | None: ...
    def create(self, context: Mapping[str, Any]) -> Mapping[str, Any]: ...
    def fetch(self, context: Mapping[str, Any]) -> Mapping[str, Any]: ...
    def comments_checks(self, context: Mapping[str, Any]) -> Mapping[str, Any]: ...


class RuntimeInstrumentationAdapter(Protocol):
    def identity(self, context: Mapping[str, Any]) -> Mapping[str, Any]: ...
    def health(self, context: Mapping[str, Any]) -> Mapping[str, Any]: ...
    def capture(self, context: Mapping[str, Any]) -> Mapping[str, Any]: ...
    def cleanup(self, context: Mapping[str, Any]) -> Mapping[str, Any]: ...


class DeliveryAdapter(Protocol):
    def find_receipt(self, context: Mapping[str, Any]) -> Mapping[str, Any] | None: ...
    def deliver(self, context: Mapping[str, Any]) -> Mapping[str, Any]: ...


class PerformanceDriver(Protocol):
    def baseline(self, context: Mapping[str, Any]) -> Mapping[str, Any]: ...
    def measure_after(self, context: Mapping[str, Any]) -> Mapping[str, Any]: ...
    def correctness(self, context: Mapping[str, Any]) -> Mapping[str, Any]: ...


@dataclass(frozen=True)
class RuntimePath:
    playbook: str
    tasks: list[dict[str, Any]]
    contract: dict[str, Any]

    def invalidate_for_revision(self, changed: set[str]) -> set[str]:
        """Invalide uniquement les nœuds modifiés et leurs descendants."""

        affected = set(changed)
        progress = True
        while progress:
            progress = False
            for task in self.tasks:
                if task["id"] not in affected and affected.intersection(task["depends_on"]):
                    affected.add(task["id"])
                    progress = True
        return affected


def _task(
    identifier: str,
    action: str,
    objective: str,
    dependencies: Sequence[str] = (),
    *,
    kind: str = "agent_readonly",
    required: bool = True,
    **metadata: Any,
) -> dict[str, Any]:
    task = {
        "id": identifier,
        "kind": kind,
        "objective": objective,
        "depends_on": list(dependencies),
        "required": required,
        "phase4_action": action,
        **metadata,
    }
    if kind == "integration" and "requires_ready_dependencies" not in metadata:
        task["requires_ready_dependencies"] = False
    return task


def _linear(playbook: str, rows: Sequence[tuple[str, str, str]], *, kinds: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []
    previous: str | None = None
    for identifier, action, objective in rows:
        tasks.append(_task(
            identifier,
            action,
            objective,
            () if previous is None else (previous,),
            kind=(kinds or {}).get(identifier, "agent_readonly"),
            runtime_path=playbook,
        ))
        previous = identifier
    return tasks


PROTOTYPE_VARIANTS_CONTRACT = {
    "variants": [{"name": "string", "purpose": "string", "language": "python",
                  "code": "string (complete program, no prose, no fences)"}],
}
PROTOTYPE_DECISION_CONTRACT = {
    "variants_explored": "list",
    "observations": [{"variant": "string", "result": "string", "basis": "executed",
                      "execution_ref": "string"}],
    "tradeoffs": "list",
    "recommendation": "string",
    "scratch_path": "string",
    "throwaway": "string",
}
# Exécutions locales comptées par le Governor sur le plafond du run : une par variante.
# Leur nombre n'est connu qu'après « variants » ; le financement d'avant admission
# réserve ce maximum, et « observe » refuse d'en exécuter davantage (pt-pf, 20 oct.).
PROTOTYPE_MAX_VARIANTS = 4
PROTOTYPE_REPAIR_CRITERIA = (
    "The recorded executions reach you with their execution_ref. Keep every variant "
    "and every observation they establish, with the same execution_ref; never run, "
    "add or rename an execution, and never cite one this run did not record.",
    "Correct only what the blocking findings contest: a statement or a quotation the "
    "executions or the authorized sources do not establish is removed, or written as "
    "not established; quote code exactly as written, or not at all.",
)
FORENSICS_CONTRACT = {
    "signal_captured": "string",
    "reduced_finding": "string",
    "mechanism_proof": "string",
    "source_location": "list",
    "evidence": "list",
    "limitations": "list",
}


def _phase4_role(playbook: str, identifier: str, action: str, objective: str,
                 dependencies: Sequence[str], *, role: str,
                 output_contract: Mapping[str, Any]) -> dict[str, Any]:
    """Étape de modèle qui reçoit le contenu borné de ses entrées (rôle multi-agent)."""

    from multi_agent import _role_task

    task = _role_task(identifier, objective, methodology=playbook, role=role,
                      depends_on=dependencies, output_contract=output_contract,
                      routing_plan=None)
    task.update(phase4_action=action, runtime_path=playbook)
    return task


def _phase4_verifier(playbook: str, reviewed: str, *,
                     repair_continuation: str | None = None) -> dict[str, Any]:
    """Vérification finale indépendante du livrable d'un parcours en lecture seule.

    Sans elle, un tel parcours ne pouvait conclure qu'en « terminé sans
    vérification », jamais APPROVED. Même vérificateur que les méthodes
    multi-agents ; l'affectation des profils lui interdit l'auteur qu'il relit.
    """

    from multi_agent import _final_verifier

    task = _final_verifier(playbook, reviewed, None, None,
                           repair_continuation=repair_continuation)
    task.update(phase4_action="phase4.verify", runtime_path=playbook, phase4_terminal=True)
    return task


def _units(raw: object, default: Sequence[str]) -> list[dict[str, Any]]:
    source = list(raw) if isinstance(raw, (list, tuple)) and raw else list(default)
    result: list[dict[str, Any]] = []
    previous: str | None = None
    for index, item in enumerate(source):
        if isinstance(item, str):
            unit = {"id": item, "depends_on": [] if previous is None else [previous]}
        elif isinstance(item, Mapping):
            unit = dict(item)
        else:
            raise RuntimeContractError("units must contain strings or objects")
        identifier = unit.get("id")
        dependencies = unit.get("depends_on", [])
        if not isinstance(identifier, str) or not identifier:
            raise RuntimeContractError("unit id is required")
        if not isinstance(dependencies, list) or not all(isinstance(value, str) for value in dependencies):
            raise RuntimeContractError("unit dependencies must be a string list")
        result.append({**unit, "id": identifier, "depends_on": dependencies, "index": index})
        previous = identifier
    identifiers = {item["id"] for item in result}
    if len(identifiers) != len(result):
        raise RuntimeContractError("unit ids must be unique")
    if any(set(item["depends_on"]) - identifiers for item in result):
        raise RuntimeContractError("unit dependency is missing")
    return result


def _cycle_tasks(maximum: int, writer_objective: str) -> list[dict[str, Any]]:
    """Programme à cycles (mode autonome, hillclimb). Un cycle = write-k (rédacteur
    isolé parti de l'état accepté) puis cycle-k (vérification, acceptation ou refus,
    décision d'arrêt). Les cycles non joués sont sautés ; stop puis verify décident
    de la livraison."""

    tasks: list[dict[str, Any]] = []
    previous: str | None = None
    cycles: list[str] = []
    for iteration in range(1, maximum + 1):
        write, cycle = f"write-{iteration}", f"cycle-{iteration}"
        tasks.append(_task(
            write, "autonomous.write", writer_objective.format(k=iteration),
            () if previous is None else (previous,), kind="writer", required=False,
            autonomous_cycle=iteration, bind_source_snapshots_only=True,
        ))
        tasks.append(_task(
            cycle, "autonomous.iteration",
            f"Cycle {iteration}: verify, accept or refuse, decide whether to stop",
            (write,), kind="integration", soft_dependencies=[write],
            minimum_successful_soft_dependencies=0, autonomous_cycle=iteration,
        ))
        cycles.append(cycle)
        previous = cycle
    tasks.append(_task(
        "stop", "autonomous.stop",
        "Assemble the accepted state if the goal is met; else stop with the reason",
        cycles, kind="integration", soft_dependencies=list(cycles),
        minimum_successful_soft_dependencies=1, phase4_terminal=True,
        bind_source_snapshots_only=True,
    ))
    tasks.append(_task(
        "verify", "autonomous.verify",
        "Official verification of the accepted state: recipes and success criteria",
        # Seul l'état de code assemblé est jugé : les preuves de mesure de la
        # confirmation (hillclimb) restent rattachées à stop.
        ("stop",), kind="verify", bind_source_snapshots_only=True,
    ))
    return tasks


def compile_runtime_path(
    playbook: str,
    *,
    request: str,
    options: Mapping[str, Any] | None = None,
) -> RuntimePath:
    """Compile un playbook Phase 4 vers le schéma du ProgramCoordinator."""

    if playbook not in PHASE4_PLAYBOOKS:
        raise RuntimeContractError(f"unsupported Phase 4 playbook: {playbook}")
    if not request.strip():
        raise RuntimeContractError("request is required")
    opts = dict(options or {})
    contract: dict[str, Any] = {
        "version": "phase4.v1",
        "playbook": playbook,
        "objective": " ".join(request.split()),
        "external_dependency": EXTERNAL_DEPENDENCIES.get(playbook),
        "safe_cancel": True,
        "durable_recovery": True,
        "lineage_required": True,
        "official_verification_required": True,
    }

    if playbook == "perf-issue":
        allow_write = bool(opts.get("allow_write", False))
        rows = [
            ("baseline", "perf.baseline", "Freeze protocol, environment, variance and baseline measurements"),
            ("diagnose", "perf.diagnose", "Measure and diagnose the performance bottleneck"),
            ("hypothesis", "perf.hypothesis", "State one falsifiable performance hypothesis"),
        ]
        if allow_write:
            rows.append(("change", "perf.change", "Apply one isolated authorized change"))
        rows.extend([
            ("measure-after", "perf.measure_after", "Measure after using the frozen comparable protocol"),
            ("correctness", "perf.correctness", "Run the correctness guard with official verification"),
            ("conclusion", "perf.conclusion", "Conclude only from comparable before and after evidence"),
        ])
        tasks = _linear(playbook, rows, kinds={"change": "integration"})
        contract.update({
            "mode": "authorized_isolated_change" if allow_write else "readonly_recommendation",
            "comparable_measurements_required": True,
            "variance_required": True,
            "correctness_guard": True,
        })
    elif playbook == "hillclimb":
        # Même programme que le mode autonome : chaque cycle mesure la variante contre
        # le meilleur état vérifié, au protocole figé ; stop confirme le gain contre la
        # base avant la vérification finale (voir performance_driver).
        maximum = int(opts.get("max_iterations", 3))
        if not 1 <= maximum <= 9:
            raise RuntimeContractError("hillclimb max_iterations must be 1..9")
        tasks = _cycle_tasks(maximum, "Cycle {k}: one isolated change that should improve "
                                      "the frozen metric without changing behaviour")
        contract.update({
            "finish_predicate": "a variant beats the base under the frozen protocol, "
                                "confirmed by an interleaved re-measurement",
            "acceptance": "official checks pass, protocol files intact, metric gain "
                          "above the threshold without overlap against the best state",
            "stop_predicates": ["budget_exhausted", "max_cycles", "duration_exhausted",
                                "no_progress", "repeated_failure",
                                "human_decision_required"],
            "max_iterations": maximum,
            "best_known_checkpoint": True,
            "keep_or_revert_required": True,
            "checkpoint_policy": "every_cycle",
            "delivery": "separate_human_confirmation",
        })
    elif playbook == "runtime-forensics":
        # Capturer n'est pas diagnostiquer : la capture réelle (adaptateur local
        # autorisé) va à un modèle qualifié, dont le diagnostic est relu par un
        # vérificateur indépendant.
        tasks = [
            _task(
                "forensics", "runtime.forensics",
                "Identify, inspect, capture and clean up the authorized runtime instance",
                kind="integration", runtime_path=playbook,
            ),
            _phase4_role(playbook, "diagnose", "runtime.diagnose", (
                "Diagnose from the runtime capture in the upstream artifact: reduce it to "
                "the smoking gun, prove the mechanism from the captured signal, map it to "
                "file, function and line in the authorized sources. No fix."),
                ("forensics",), role="investigator", output_contract=FORENSICS_CONTRACT),
            _phase4_verifier(playbook, "diagnose"),
        ]
        contract.update({
            "required_capability": "system_instrumentation",
            "authorized_instance": opts.get("authorized_instance"),
            "arguments": list(opts.get("arguments", ())),
            "timeout_seconds": opts.get("timeout_seconds", 20),
            "production_access_implicit": False,
        })
    elif playbook == "trace-forensics":
        tasks = _linear(playbook, [
            ("validate", "trace.validate", "Validate the existing trace and its provenance"),
            ("parse", "trace.parse", "Parse the trace without contacting a live runtime"),
            ("attribute", "trace.attribute", "Attribute events and preserve queries and filters"),
            ("correlate", "trace.correlate", "Correlate observations to exact code and build version"),
            ("synthesize", "trace.synthesize", "Synthesize findings and analysis limitations"),
        ])
        tasks.append(_phase4_verifier(playbook, "synthesize"))
        contract.update({"live_runtime_access": False, "trace_provenance_required": True, "build_version_required": True})
    elif playbook == "prototype":
        # W2 (pt-2) : variantes non rapportées et sortie « observée » sans exécution.
        # Les variantes sont du code structuré ; l'observation est une exécution
        # mécanique confinée, enregistrée comme commande du run ; la décision cite ces
        # exécutions, et le core le contrôle (qualification_checks).
        tasks = [
            _task("question", "prototype.question", "Define the disposable prototype question",
                  runtime_path=playbook),
            _task("scratch", "prototype.scratch", "Create an isolated scratch workspace",
                  ("question",), kind="integration", runtime_path=playbook),
            _phase4_role(playbook, "variants", "prototype.variants", (
                "Build at least two and at most "
                f"{PROTOTYPE_MAX_VARIANTS} bounded, throwaway prototype variants that answer "
                "the question. Each variant is one self-contained Python 3 program, standard "
                "library only, run from the repository root without network, that prints "
                "the measurements the decision needs."), ("scratch",), role="investigator",
                output_contract=PROTOTYPE_VARIANTS_CONTRACT),
            _task("observe", "prototype.observe",
                  "Run every variant, confined, and record its real output",
                  ("variants",), kind="integration", runtime_path=playbook),
            _phase4_role(playbook, "decide", "prototype.decide", (
                "Decide from the recorded executions only: report every variant explored, "
                "each observation with basis executed and the execution_ref of its "
                "recorded run, the trade-offs, the recommendation, the scratch path, and "
                "say plainly that the prototype is throwaway."), ("variants", "observe"),
                role="investigator", output_contract=PROTOTYPE_DECISION_CONTRACT),
            _task("cleanup", "prototype.cleanup", "Clean the isolated scratch workspace",
                  ("decide",), kind="integration", runtime_path=playbook),
        ]
        # W2-R1 (pt-3) : variantes et mesures justes, décision refusée pour une citation
        # inexacte et des affirmations non sourcées, sans issue. Même branche unique que
        # technical-writing : refus exploitable → une réparation de la décision, qui
        # reçoit les exécutions enregistrées sans en relancer aucune → review neuve.
        from multi_agent import (FIRST_REVIEW_ID, REPAIR_REVIEW_ID, REPAIR_TASK_ID,
                                 _repair_continuation)

        tasks.append(_phase4_verifier(playbook, "decide", repair_continuation=REPAIR_TASK_ID))
        repair, final_review = _repair_continuation(
            playbook, None, reviewed="decide", review=FIRST_REVIEW_ID,
            output_contract=PROTOTYPE_DECISION_CONTRACT, producer=None, reviewer=None,
            producer_criteria=PROTOTYPE_REPAIR_CRITERIA)
        repair["depends_on"] = [*repair["depends_on"], "observe"]
        repair.update(phase4_action="prototype.repair", runtime_path=playbook)
        final_review.update(phase4_action="phase4.verify", runtime_path=playbook,
                            phase4_terminal=True)
        tasks.extend((repair, final_review))
        contract.update({
            # Financée avant lancement avec ses deux appels, ou retirée en entier
            # (ProgramCoordinator._fit_phase4_repair) : jamais à moitié.
            "repair_continuation": {"review": FIRST_REVIEW_ID, "repair": REPAIR_TASK_ID,
                                    "final_review": REPAIR_REVIEW_ID, "maximum_repairs": 1},
            "local_command_maximum": PROTOTYPE_MAX_VARIANTS,
            "disposable": True,
            "automatically_deliverable": False,
            "authoritative_production_artifact": False,
            "cleanup_authorized": bool(opts.get("cleanup_authorized", False)),
        })
    elif playbook == "visual-parity":
        # La comparaison de pixels est la vérification du parcours : une tâche
        # `verify`, jamais l'avis d'un modèle.
        tasks = [_task(
            "visual-run", "visual.run",
            "Launch, health-check, capture, compare and clean up with an immutable baseline",
            kind="verify", runtime_path=playbook,
        )]
        contract.update({"required_capability": "visual_driver", "blocked_reason": "visual_driver_unavailable", "baseline_immutable": True,
                         "states": opts.get("states"), "viewport": list(opts.get("viewport", (800, 600)))})
    elif playbook == "authoring-a-skill":
        tasks = _linear(playbook, [
            ("need", "skill.need", "Define the skill need and compatible playbooks"),
            ("candidate", "skill.candidate", "Create a versioned SkillSpec candidate with provenance"),
            ("examples", "skill.examples", "Add positive and negative examples"),
            ("contract", "skill.contract", "Validate permissions and evidence requirements"),
            ("oracle", "skill.oracle", "Create the verification oracle"),
            ("eval", "skill.eval", "Run local evaluation"),
            ("review", "skill.review", "Independently review the candidate artifact"),
        ], kinds={"candidate": "writer", "contract": "verify", "oracle": "verify", "eval": "verify", "review": "review"})
        contract.update({
            "auto_activate": False,
            "promotion_requires_approval": True,
            "skill_spec_fields": ["version", "provenance", "tests", "permissions", "evidence_requirements", "compatible_playbooks"],
        })
    elif playbook == "multi-phase-plan":
        phases = _units(opts.get("phases"), ("objective", "phases", "dependencies", "finish-predicates", "verification", "compile-dag"))
        tasks = [
            _task(item["id"], "multi_phase.compile", f"Compile phase {item['id']} with finish predicate and verification", item["depends_on"], phase_revision=int(opts.get("revision", 1)))
            for item in phases
        ]
        contract.update({"revision": int(opts.get("revision", 1)), "scheduler": "ProgramCoordinator", "selective_evidence_invalidation": True})
    elif playbook == "orchestrate":
        units = _units(opts.get("units"), ("programme", "integration", "closure"))
        tasks = [
            _task(item["id"], "orchestrate.unit", f"Execute durable programme unit {item['id']}", item["depends_on"], context_relay=["artifact", "context", "evidence", "version"])
            for item in units
        ]
        contract.update({"scheduler": "ProgramCoordinator", "partial_is_valid": True, "pause_resume_recover": True})
    elif playbook == "autonomous-run":
        # Un cycle = write-k (rédacteur isolé parti de l'état accepté) puis cycle-k
        # (vérification officielle + critères, acceptation, décision d'arrêt).
        # Les cycles non joués sont sautés ; stop puis verify décident de la livraison.
        maximum = int(opts.get("max_iterations", 3))
        if not 1 <= maximum <= 9:
            raise RuntimeContractError("autonomous max_iterations must be 1..9")
        tasks = _cycle_tasks(maximum, "Cycle {k}: smallest change toward the next unmet "
                                      "success criterion")
        contract.update({
            "finish_predicate": "every_success_criterion_passes_on_the_accepted_state",
            "acceptance": "official recipes pass, no criterion regresses, one more passes",
            "stop_predicates": ["finished", "budget_exhausted", "max_cycles",
                                "duration_exhausted", "no_progress", "repeated_failure",
                                "human_decision_required"],
            "max_iterations": maximum,
            "checkpoint_policy": "every_cycle",
            "allowed_capabilities": ["read_workspace", "write_isolated_workspace",
                                     "execute_commands", "write_code"],
            "recovery_policy": "resume_from_durable_checkpoint_without_budget_reset",
            "delivery": "separate_human_confirmation",
        })
    elif playbook == "autopilot-stack":
        units = _units(opts.get("units"), ("unit-1", "unit-2"))
        tasks = []
        previous_verification: str | None = None
        verification_ids: list[str] = []
        for item in units:
            dependencies = [] if previous_verification is None else [previous_verification]
            tasks.append(_task(
                item["id"], "stack.implement",
                f"Implement ordered stack unit {item['id']} from its exact verified base",
                dependencies, kind="writer", stack_index=item["index"],
                topology_owner="potato",
            ))
            verification_id = f"verify-{item['id']}"
            verification_ids.append(verification_id)
            tasks.append(_task(
                verification_id, "stack.verify",
                f"Officially verify stack unit {item['id']}",
                (item["id"],), kind="verify",
            ))
            previous_verification = verification_id
        tasks.extend([
            _task("integrate", "stack.integrate", "Integrate the ordered stack with one topology manager", verification_ids, kind="integration", requires_ready_dependencies=True),
            _task("review", "stack.review", "Run composed verification and produce a reviewable stack", ("integrate",), kind="review"),
        ])
        contract.update({"topology_managers": 1, "implicit_remote_rebase_or_push": False, "descendant_evidence_invalidation": True})
    elif playbook == "autopilot-full":
        units = _units(opts.get("units"), ("unit-a", "unit-b"))
        tasks = []
        review_ids = []
        for index, item in enumerate(units):
            owner = str(item.get("owner", f"owner-{index + 1}"))
            verifier = str(item.get("verifier", f"verifier-{index + 1}"))
            if owner == verifier:
                verifier += "-independent"
            tasks.append(_task(item["id"], "full.implement", f"Implement isolated unit {item['id']}", (), kind="writer", owner=owner, isolated_writer=True, exact_base=opts.get("base_commit")))
            review_id = f"verify-{item['id']}"
            review_ids.append(review_id)
            tasks.append(_task(review_id, "full.verify", f"Independently verify unit {item['id']}", (item["id"],), kind="review", owner=owner, verifier=verifier))
        tasks.append(_task("integrate", "full.integrate", "Integrate independently verified units", review_ids, kind="integration", requires_ready_dependencies=True))
        contract.update({"optional_authorized_delivery": True, "writer_self_verdict_forbidden": True})
    elif playbook == "worktree-cleanup":
        dry_run = bool(opts.get("dry_run", True))
        tasks = _linear(playbook, [
            ("inventory", "cleanup.inventory", "Inventory worktrees without mutation"),
            ("ownership", "cleanup.ownership", "Resolve Potato ownership and identity"),
            ("classify", "cleanup.classify", "Classify active, recoverable and stale worktrees"),
            ("cleanup", "cleanup.apply", "Produce a dry-run cleanup plan or apply an explicitly authorized plan"),
        ], kinds={"inventory": "integration", "ownership": "integration", "classify": "integration", "cleanup": "integration"})
        contract.update({"dry_run": dry_run, "dry_run_required": True, "idempotent": True, "never_delete": ["unowned", "active", "recovery_artifact", "unknown_identity"], "approval_required": not dry_run, "required_capability": "worktree_cleanup" if not dry_run else None, "workspace_inventory": list(opts.get("workspace_inventory", []))})
    elif playbook == "opening-a-pr":
        tasks = _linear(playbook, [
            ("verified-artifact", "pr.verify_artifact", "Require an exactly identified verified artifact"),
            ("reconcile", "pr.reconcile", "Inspect remote, base and head then look up an existing PR"),
            ("package-evidence", "pr.package_evidence", "Package fresh evidence for review"),
            ("authorize", "pr.authorize", "Require explicit forge write authorization"),
            ("create", "pr.create", "Create or reconcile the pull request and persist its receipt"),
        ], kinds={"verified-artifact": "integration", "reconcile": "integration", "authorize": "integration", "create": "integration"})
        contract.update({
            "required_capability": "forge_write",
            "approval_required": True,
            "blocked_reason": "forge_adapter_unavailable",
            "reconcile_before_create": True,
            "verified_artifact": opts.get("verified_artifact"),
            "verification_id": opts.get("verification_id"),
            "source_run_id": opts.get("source_run_id"),
            "expected_base_commit": opts.get("expected_base_commit"),
            "target": opts.get("target"),
        })
    elif playbook == "babysit":
        maximum = int(opts.get("max_cycles", 5))
        if maximum <= 0:
            raise RuntimeContractError("max_cycles must be positive")
        tasks = _linear(playbook, [
            ("load-pr", "babysit.load", "Load the identified existing pull request"),
            ("poll", "babysit.poll", "Poll checks, reviews, conflicts and head SHA within the cycle budget"),
            ("conclude", "babysit.conclude", "Conclude merge-ready or explain the blocker"),
        ], kinds={"load-pr": "integration", "poll": "integration"})
        contract.update({"max_cycles": maximum, "head_change_invalidates_evidence": True, "blocked_reason": "forge_adapter_unavailable"})
    elif playbook == "shipping":
        tasks = _linear(playbook, [
            ("artifact", "shipping.artifact", "Identify the exact verified artifact and target"),
            ("reconcile", "shipping.reconcile", "Reconcile the current base and remote state"),
            ("fresh-verification", "shipping.verify", "Require fresh official verification"),
            ("authorize", "shipping.authorize", "Require explicit delivery authority"),
            ("deliver", "shipping.deliver", "Deliver once and persist the remote receipt"),
        ], kinds={"artifact": "integration", "reconcile": "integration", "fresh-verification": "integration", "authorize": "integration", "deliver": "integration"})
        contract.update({
            "required_capability": "delivery_write",
            "approval_required": True,
            "blocked_reason": "delivery_adapter_unavailable",
            "states": ["verified", "reviewable", "pr_created", "merge_ready", "delivered"],
            "verified_artifact": opts.get("verified_artifact"),
            "verification_id": opts.get("verification_id"),
            "source_run_id": opts.get("source_run_id"),
            "expected_base_commit": opts.get("expected_base_commit"),
            "target": opts.get("target"),
        })
    else:
        raise AssertionError(playbook)

    if len(tasks) > 20:
        raise RuntimeContractError("compiled path exceeds ProgramCoordinator task limit")
    if not any(task.get("phase4_terminal") for task in tasks):
        tasks[-1]["phase4_terminal"] = True
    return RuntimePath(playbook, tasks, contract)


@dataclass(frozen=True)
class RuntimeDescriptor:
    playbook: str
    execution_mode: str
    compiler: Any = None
    executor_handler: Any = None
    native_endpoint: str | None = None
    external_dependency: str = "none"
    external_reads: tuple[str, ...] = ()


def runtime_descriptors(catalog: Any) -> dict[str, RuntimeDescriptor]:
    from playbooks import compile as compile_playbook
    from program import ProgramCoordinator

    descriptors = {
        name: RuntimeDescriptor(
            name,
            catalog.resolve(name).execution_mode,
            compiler=compile_runtime_path,
            executor_handler=Phase4ProgramExecutor.execute,
            external_dependency=EXTERNAL_DEPENDENCIES.get(name, "none"),
            external_reads=(
                ("visual_driver",) if name == "visual-parity" else
                ("forge_read",) if name in {"opening-a-pr", "babysit"} else
                ("delivery_adapter.inspect (delivery_write capability)",) if name == "shipping" else
                ("system_instrumentation",) if name == "runtime-forensics" else ()
            ),
        )
        for name in PHASE4_PLAYBOOKS
    }
    for name in ("investigation", "bug-fix", "feature", "refactoring"):
        descriptors[name] = RuntimeDescriptor(
            name, catalog.resolve(name).execution_mode,
            compiler=compile_playbook, executor_handler=ProgramCoordinator.start,
        )
    for name, endpoint in NATIVE_SUPERSEDED.items():
        descriptors[name] = RuntimeDescriptor(
            name, "native_superseded", native_endpoint=endpoint,
        )
    return descriptors


class SelectionCoverageError(RuntimeContractError):
    """Une méthodologie sélectionnable n'a pas de parcours d'exécution tenable."""


def _role_capability_rows(methodology: str, profiles: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Compile la forme réelle d'une méthodologie multi-agents et la confronte
    aux profils admis : capacités validées puis indépendance du vérificateur."""

    from multi_agent import MULTI_AGENT_METHODS, compile_multi_agent_tasks
    from policy import authorize

    if methodology not in MULTI_AGENT_METHODS:
        return []
    candidates = sorted(profiles)
    routing_plan = {
        "task_type": "investigation", "complexity": "medium", "risk": "medium",
        "topology": "solo", "needs_write": False,
        "team": {
            "candidates": candidates, "writer": None,
            "reviewer": None, "judge": None, "synthesizer": None,
        },
    }
    compiled = compile_multi_agent_tasks(
        methodology,
        request=f"preflight shape probe for {methodology}",
        repository_path=".",
        routing_plan=routing_plan,
    )
    by_id = {task["id"]: task for task in compiled.tasks}
    rows: list[dict[str, Any]] = []
    for task in compiled.tasks:
        required = set(task.get("required_capabilities", ()))
        profile_id = task.get("profile")
        profile = profiles.get(profile_id) if profile_id else None
        missing: list[str] = []
        if profile is not None:
            try:
                authorize(profile, required)
            except Exception:
                missing = sorted(
                    name
                    for name in required
                    if profile["capabilities"].get(name) != "validated"
                )
        independent = True
        if task.get("multi_agent", {}).get("role") == "final_verifier":
            independent = not any(
                by_id.get(dependency, {}).get("profile") == profile_id
                for dependency in task.get("depends_on", ())
            )
        rows.append({
            "task": task["id"],
            "role": task.get("multi_agent", {}).get("role"),
            "profile": profile_id,
            "required_capabilities": sorted(required),
            "missing_capabilities": missing,
            "independent": independent,
        })
    return rows


def selection_coverage(catalog: Any, profiles: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Confronte le vocabulaire sélectionnable au parcours réellement compilé.

    ``parity_matrix`` n'inspecte que ``playbook_names()`` : les méthodologies
    portées par une *skill* (``how``, ``why``, ``architect``, ``interrogate``)
    en sortaient silencieusement alors qu'elles sont sélectionnables. On part
    donc de ``METHODOLOGY_TASK_TYPES``, la table qui déclare les méthodologies
    routables, et on descend jusqu'aux conditions de lancement.
    """

    from methodology import METHODOLOGY_TASK_TYPES
    from multi_agent import MULTI_AGENT_METHODS

    descriptors = runtime_descriptors(catalog)
    rows: list[dict[str, Any]] = []
    for name in sorted(METHODOLOGY_TASK_TYPES):
        row: dict[str, Any] = {
            "methodology": name,
            "task_type": METHODOLOGY_TASK_TYPES[name],
            "roles": [],
            "blocked_reason": None,
        }
        try:
            entry = catalog.resolve(name)
        except Exception as error:
            row.update(status="unresolved_methodology", kind="unknown",
                       runtime_path="none", blocked_reason=str(error))
            rows.append(row)
            continue
        row["kind"] = entry.kind
        row["execution_role"] = entry.execution_role
        descriptor = descriptors.get(name)
        if descriptor is not None and descriptor.native_endpoint is not None:
            row.update(status="native_superseded", runtime_path=descriptor.native_endpoint)
        elif descriptor is not None and descriptor.compiler is not None:
            row.update(status="executable", runtime_path=descriptor.execution_mode)
        elif name in MULTI_AGENT_METHODS:
            row.update(status="executable", runtime_path="multi_agent_program")
        elif entry.execution_mode:
            row.update(status="executable", runtime_path=entry.execution_mode)
        else:
            row.update(status="runtime_not_implemented", runtime_path="none",
                       blocked_reason="no compiler, no native endpoint")
        roles = _role_capability_rows(name, profiles)
        row["roles"] = roles
        unsatisfied = [item for item in roles if item["missing_capabilities"]]
        dependent = [item for item in roles if not item["independent"]]
        if row["status"] == "executable" and unsatisfied:
            row["status"] = "unsatisfied_capabilities"
            row["blocked_reason"] = (
                "admitted profiles lack validated capabilities: "
                + ", ".join(
                    f"{item['task']}->{'/'.join(item['missing_capabilities'])}"
                    for item in unsatisfied
                )
            )
        elif row["status"] == "executable" and dependent:
            row["status"] = "unsatisfied_independence"
            row["blocked_reason"] = (
                "final verification would review its own source with profile "
                + str(dependent[0]["profile"])
            )
        rows.append(row)
    return rows


def require_executable_selection(
    catalog: Any,
    profiles: Mapping[str, Any],
    *,
    methodologies: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Échoue explicitement plutôt que de laisser une méthodologie passer.

    Une méthodologie absente des descripteurs ne peut plus sauter le contrôle :
    elle est examinée, et son refus éventuel est nommé avec sa raison.
    """

    rows = selection_coverage(catalog, profiles)
    wanted = None if methodologies is None else set(methodologies)
    if wanted is not None:
        known = {row["methodology"] for row in rows}
        unknown = sorted(wanted - known)
        if unknown:
            raise SelectionCoverageError(
                f"methodologies are not routable and were never checked: {unknown}"
            )
        rows = [row for row in rows if row["methodology"] in wanted]
    blocked = [row for row in rows if row["status"] not in {"executable", "native_superseded"}]
    if blocked:
        detail = "; ".join(
            f"{row['methodology']}: {row['status']} ({row['blocked_reason']})"
            for row in blocked
        )
        raise SelectionCoverageError(f"selection is not executable: {detail}")
    return rows


def parity_matrix(catalog: Any) -> list[dict[str, str]]:
    descriptors = runtime_descriptors(catalog)
    rows: list[dict[str, str]] = []
    for name in catalog.playbook_names():
        descriptor = descriptors.get(name)
        wired = descriptor is not None and (
            descriptor.native_endpoint is not None
            or (
                descriptor.compiler is not None
                and callable(descriptor.compiler)
                and callable(descriptor.executor_handler)
                and (
                    name not in PHASE4_PLAYBOOKS
                    or Phase4ProgramExecutor.playbook_is_wired(name)
                )
            )
        )
        if not wired:
            status = "runtime_not_implemented"
            path = "none"
        elif descriptor.native_endpoint is not None:
            status = "native_superseded"
            path = descriptor.native_endpoint
        elif name in DEDICATED_ENTRYPOINTS:
            status = "executable_via_dedicated_command"
            path = DEDICATED_ENTRYPOINTS[name]
        elif descriptor.external_dependency != "none":
            status = "executable_but_blocked_without_capability"
            path = f"phase4:{name}"
        else:
            status = "executable"
            path = descriptor.execution_mode
        rows.append({
            "playbook": name,
            "runtime_path": path,
            "status": status,
            "verification": "official evidence + lineage",
            "external_dependency": descriptor.external_dependency if descriptor else "none",
            "external_reads": (
                ",".join(descriptor.external_reads)
                if descriptor and descriptor.external_reads else "none"
            ),
        })
    return rows


class EffectAuthority:
    """Porte de policy unique pour tout adapter pouvant produire un effet externe."""

    def authorize(
        self,
        profile: Mapping[str, Any],
        capability: str,
        *,
        approvals: set[str],
    ) -> frozenset[str]:
        if capability not in approvals:
            raise RuntimeContractError(f"human approval required for {capability}")
        try:
            return authorize(profile, {capability})
        except CapabilityNotValidatedError as error:
            raise RuntimeContractError(str(error)) from error


class Phase4ProgramExecutor:
    """Actions métier du ProgramCoordinator, sans jamais ordonnancer de tâches."""

    MECHANICAL_ACTIONS = frozenset({
        "perf.baseline", "perf.measure_after", "perf.correctness", "perf.conclusion",
        "runtime.forensics", "visual.run",
        "prototype.scratch", "prototype.cleanup", "prototype.observe",
        "pr.verify_artifact", "pr.reconcile", "pr.authorize", "pr.create",
        "babysit.load", "babysit.poll",
        "shipping.artifact", "shipping.reconcile", "shipping.verify",
        "shipping.authorize", "shipping.deliver",
        "cleanup.inventory", "cleanup.ownership", "cleanup.classify", "cleanup.apply",
        "autonomous.write", "autonomous.iteration", "autonomous.stop", "autonomous.verify",
    })
    GENERIC_LLM_ACTIONS = frozenset({
        "perf.diagnose", "perf.hypothesis", "perf.change",
        "trace.validate", "trace.parse", "trace.attribute", "trace.correlate", "trace.synthesize",
        "prototype.question", "prototype.variants", "prototype.decide", "prototype.repair",
        "skill.need", "skill.candidate", "skill.examples", "skill.contract",
        "skill.oracle", "skill.eval", "skill.review",
        "multi_phase.compile", "orchestrate.unit", "runtime.diagnose", "phase4.verify",
        "stack.implement", "stack.verify", "stack.integrate", "stack.review",
        "full.implement", "full.verify", "full.integrate",
        "pr.package_evidence", "babysit.conclude",
    })

    def __init__(
        self,
        delegate: Any,
        *,
        adapters: Mapping[str, Any] | None = None,
        profiles: Mapping[str, Mapping[str, Any]] | None = None,
        approvals: Sequence[str] = (),
        runner_backend: Any = None,
        runtime_root: str | Path | None = None,
        store_path: str | Path | None = None,
    ) -> None:
        self.delegate = delegate
        self.adapters = dict(adapters or {})
        self.profiles = dict(profiles or {})
        self.approvals = set(approvals)
        self.runner_backend = runner_backend
        self.runtime_root = Path(runtime_root or ".").resolve()
        self.store_path = str(store_path or "")

    def execute(self, run: Any, task: Any, attempt: Any) -> ProgramTaskOutcome:
        action = str(task.metadata.get("phase4_action", ""))
        context = {
            "run_id": run.id,
            "attempt_id": attempt.id,
            "task_id": getattr(task, "id", str(task.step)),
            "task": str(task.step),
            "contract": run.spec.get("phase4_contract", {}),
            **dict(task.metadata),
        }
        if action.startswith("perf.") and action in self.MECHANICAL_ACTIONS:
            return self._execute_performance(run, task, attempt, context)
        if action == "visual.run":
            driver = self.adapters.get("visual")
            if driver is None:
                return ProgramTaskOutcome("failed", reason="visual_driver_unavailable")
            environment = self._local_environment(run, task, attempt)
            try:
                result = self._adapter_call(
                    "visual_driver",
                    lambda: self.run_visual(driver, context["contract"], environment),
                    context, target=str(context["contract"].get("states") or ""),
                )
            except (RuntimeContractError, LocalAdapterError) as error:
                return ProgramTaskOutcome("failed", reason=str(error))
            if result.get("match") is not True:
                return ProgramTaskOutcome("failed", output=json.dumps(result, sort_keys=True), reason="visual_mismatch")
            if self.store_path:
                return self._completed_with_report(run, task, attempt, result,
                                                   role="visual_parity_comparison")
            return self._completed(run, task, attempt, result)
        if action == "prototype.observe":
            return self._prototype_observe(run, task, attempt)
        if action in {"prototype.scratch", "prototype.cleanup"}:
            scratch = self.runtime_root / "scratch" / str(run.id)
            if action == "prototype.scratch":
                scratch.mkdir(parents=True, exist_ok=True)
                result = {"scratch_workspace": str(scratch), "isolated": True}
            elif not context["contract"].get("cleanup_authorized"):
                # Sans autorisation, rien n'est supprimé : le brouillon reste, et le
                # prototype n'échoue plus sur sa dernière étape (27 oct.).
                result = {
                    "scratch_workspace": str(scratch),
                    "cleanup_authorized": False,
                    "cleaned": False,
                    "kept": scratch.exists(),
                }
            else:
                if scratch.exists():
                    shutil.rmtree(scratch)
                result = {
                    "scratch_workspace": str(scratch),
                    "cleanup_authorized": True,
                    "cleaned": not scratch.exists(),
                }
            return self._with_policy_verification(
                run, task, attempt,
                ProgramTaskOutcome("completed", output=json.dumps(result, sort_keys=True)),
            )
        if action == "runtime.forensics":
            driver = self.adapters.get("runtime_instrumentation")
            if driver is None:
                return ProgramTaskOutcome("failed", reason="runtime_instrumentation_adapter_unavailable")
            environment = self._local_environment(run, task, attempt)
            try:
                result = self._adapter_call(
                    "system_instrumentation",
                    lambda: self.run_runtime_forensics(driver, context["contract"], environment),
                    context, target=str(context["contract"].get("authorized_instance") or ""),
                )
            except (RuntimeContractError, LocalAdapterError) as error:
                return ProgramTaskOutcome("failed", reason=str(error))
            return self._completed_with_report(
                run, task, attempt, result, role="runtime_forensics_capture"
            )
        if action == "pr.reconcile":
            forge = self.adapters.get("forge")
            if forge is None:
                return ProgramTaskOutcome("failed", reason="forge_adapter_unavailable")
            try:
                result = self._adapter_call(
                    "forge_read",
                    lambda: {"inspection": forge.inspect(context), "existing": forge.find_existing(context)},
                    context,
                )
            except RuntimeContractError as error:
                return ProgramTaskOutcome("failed", reason=str(error))
            return self._with_policy_verification(
                run, task, attempt,
                ProgramTaskOutcome("completed", output=json.dumps(result, sort_keys=True)),
            )
        if action == "pr.verify_artifact":
            try:
                result = self._validated_delivery_evidence(context["contract"])
            except RuntimeContractError as error:
                return ProgramTaskOutcome("failed", reason=str(error))
            return ProgramTaskOutcome("completed", output=json.dumps(result, sort_keys=True))
        if action == "pr.authorize":
            try:
                self._policy_check("forge_write", approval_required=True)
            except RuntimeContractError as error:
                return ProgramTaskOutcome("failed", reason=str(error))
            return ProgramTaskOutcome("completed", output='{"authorized": true}')
        if action == "pr.create":
            forge = self.adapters.get("forge")
            if forge is None:
                return ProgramTaskOutcome("failed", reason="forge_adapter_unavailable")
            try:
                result = self._adapter_call(
                    "forge_write",
                    lambda: self.reconcile_pr(forge, context["contract"], context),
                    context,
                    approval_required=True,
                )
            except RuntimeContractError as error:
                return ProgramTaskOutcome("failed", reason=str(error))
            return self._with_policy_verification(
                run, task, attempt,
                ProgramTaskOutcome("completed", output=json.dumps(result, sort_keys=True)),
            )
        if action == "babysit.poll":
            forge = self.adapters.get("forge")
            if forge is None:
                return ProgramTaskOutcome("failed", reason="forge_adapter_unavailable")
            try:
                result = self._adapter_call(
                    "forge_read",
                    lambda: self.babysit(forge, context["contract"], context),
                    context,
                )
            except RuntimeContractError as error:
                return ProgramTaskOutcome("failed", reason=str(error))
            return self._with_policy_verification(
                run, task, attempt,
                ProgramTaskOutcome("completed", output=json.dumps(result, sort_keys=True)),
            )
        if action == "babysit.load":
            forge = self.adapters.get("forge")
            if forge is None:
                return ProgramTaskOutcome("failed", reason="forge_adapter_unavailable")
            try:
                result = self._adapter_call(
                    "forge_read", lambda: forge.fetch(context), context
                )
            except RuntimeContractError as error:
                return ProgramTaskOutcome("failed", reason=str(error))
            return ProgramTaskOutcome("completed", output=json.dumps(result, sort_keys=True))
        if action in {"shipping.artifact", "shipping.verify", "shipping.authorize", "shipping.reconcile"}:
            contract = context["contract"]
            if action in {"shipping.artifact", "shipping.verify"}:
                try:
                    result = self._validated_delivery_evidence(contract)
                except RuntimeContractError as error:
                    return ProgramTaskOutcome("failed", reason=str(error))
                return ProgramTaskOutcome("completed", output=json.dumps(result, sort_keys=True))
            if action == "shipping.authorize":
                try:
                    self._policy_check("delivery_write", approval_required=True)
                except RuntimeContractError as error:
                    return ProgramTaskOutcome("failed", reason=str(error))
            if action == "shipping.reconcile":
                delivery = self.adapters.get("delivery")
                if delivery is None:
                    return ProgramTaskOutcome("failed", reason="delivery_adapter_unavailable")
                inspect = getattr(delivery, "inspect", None)
                try:
                    result = self._adapter_call(
                        "delivery_write",
                        lambda: inspect(context) if callable(inspect) else {"reconciled": True},
                        context,
                    )
                except RuntimeContractError as error:
                    return ProgramTaskOutcome("failed", reason=str(error))
                expected_base = contract.get("expected_base_commit")
                if expected_base and result.get("base_commit") != expected_base:
                    return ProgramTaskOutcome("failed", reason="delivery_base_changed")
                return ProgramTaskOutcome("completed", output=json.dumps(result, sort_keys=True))
            return ProgramTaskOutcome("completed", output=json.dumps({"guard": action, "passed": True}, sort_keys=True))
        if action == "shipping.deliver":
            delivery = self.adapters.get("delivery")
            if delivery is None:
                return ProgramTaskOutcome("failed", reason="delivery_adapter_unavailable")
            try:
                result = self._adapter_call(
                    "delivery_write",
                    lambda: self.ship(delivery, context["contract"], {
                        **context,
                        "authorized": True,
                        "fresh_evidence": self._validated_delivery_evidence(context["contract"]),
                    }),
                    context,
                    approval_required=True,
                )
            except RuntimeContractError as error:
                return ProgramTaskOutcome("failed", reason=str(error))
            return self._with_policy_verification(
                run, task, attempt,
                ProgramTaskOutcome("completed", output=json.dumps(result, sort_keys=True)),
            )
        if action.startswith("cleanup."):
            plan = self.cleanup_plan(context["contract"].get("workspace_inventory", []))
            if action == "cleanup.apply" and not context["contract"].get("dry_run", True):
                try:
                    result = self._adapter_call(
                        "worktree_cleanup",
                        lambda: self.apply_cleanup(
                            context["contract"].get("workspace_inventory", []),
                            self.runtime_root,
                        ),
                        context,
                        approval_required=True,
                    )
                except RuntimeContractError as error:
                    return ProgramTaskOutcome("failed", reason=str(error))
                return self._with_policy_verification(
                    run, task, attempt,
                    ProgramTaskOutcome("completed", output=json.dumps(result, sort_keys=True)),
                )
            return self._with_policy_verification(
                run, task, attempt,
                ProgramTaskOutcome("completed", output=json.dumps({**plan, "stage": action}, sort_keys=True)),
            )
        if action in {"autonomous.write", "autonomous.verify"}:
            # Rédacteur et vérification ordinaires du programme (autonomous_driver).
            return self.delegate.execute(run, task, attempt)
        if action == "autonomous.iteration":
            from autonomous_driver import assess_cycle

            return assess_cycle(self, run, task, attempt)
        if action == "autonomous.stop":
            from autonomous_driver import finish

            return self._with_policy_verification(run, task, attempt,
                                                  finish(self, run, task, attempt))
        if action == "orchestrate.unit" and isinstance(run.spec.get("orchestration"), Mapping):
            # Orchestration d'objectifs : chaque unité pilote un run enfant de méthode.
            from orchestration_driver import run_objective

            return self._with_policy_verification(
                run, task, attempt, run_objective(self, run, task, attempt))
        if action in self.GENERIC_LLM_ACTIONS:
            return self._with_policy_verification(
                run, task, attempt, self.delegate.execute(run, task, attempt)
            )
        return ProgramTaskOutcome("failed", reason=f"phase4_handler_unavailable:{action}")

    @classmethod
    def playbook_is_wired(cls, playbook: str) -> bool:
        try:
            path = compile_runtime_path(playbook, request=f"descriptor check for {playbook}")
        except (RuntimeContractError, ValueError):
            return False
        known = cls.MECHANICAL_ACTIONS | cls.GENERIC_LLM_ACTIONS
        return bool(path.tasks) and all(
            task.get("phase4_action") in known for task in path.tasks
        )

    def _completed(
        self, run: Any, task: Any, attempt: Any, result: Mapping[str, Any]
    ) -> ProgramTaskOutcome:
        return self._with_policy_verification(
            run, task, attempt,
            ProgramTaskOutcome("completed", output=json.dumps(result, sort_keys=True)),
        )

    def _completed_with_report(
        self,
        run: Any,
        task: Any,
        attempt: Any,
        result: Mapping[str, Any],
        *,
        role: str,
    ) -> ProgramTaskOutcome:
        if not self.store_path:
            raise RuntimeContractError("phase4 durable store unavailable")
        from models import ArtifactKind
        from store import SQLiteStore

        report_path = (
            self.runtime_root / "phase4-artifacts" / str(run.id)
            / f"{task.step}-{attempt.id}.json"
        )
        report_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(dict(result), ensure_ascii=False, sort_keys=True) + "\n"
        report_path.write_text(payload, encoding="utf-8")
        with SQLiteStore(self.store_path, initialize=False) as store:
            artifact = store.record_artifact(
                run.id, ArtifactKind.REPORT, str(report_path),
                task_id=task.id, attempt_id=attempt.id,
                metadata={
                    "sha256": hashlib.sha256(payload.encode()).hexdigest(),
                    "role": role,
                    "base_commit": run.spec.get("base_commit"),
                },
                require_authoritative_attempt=True,
            )
        outcome = ProgramTaskOutcome(
            "completed", output=json.dumps(result, sort_keys=True),
            artifact_ids=(artifact.id,),
        )
        return self._with_policy_verification(run, task, attempt, outcome)

    def _latest_state(self, run_id: str, event_type: str) -> dict[str, Any] | None:
        if not self.store_path:
            return None
        from store import SQLiteStore

        with SQLiteStore(self.store_path, initialize=False) as store:
            matches = [
                event.payload for event in store.list_events(run_id)
                if event.event_type == event_type
            ]
        return dict(matches[-1]) if matches else None

    def _record_state(
        self,
        run: Any,
        task: Any,
        attempt: Any,
        event_type: str,
        state: Mapping[str, Any],
    ) -> None:
        if not self.store_path:
            raise RuntimeContractError("phase4 durable store unavailable")
        from store import SQLiteStore

        with SQLiteStore(self.store_path, initialize=False) as store:
            store.append_event(
                run.id, event_type, dict(state), task_id=task.id, attempt_id=attempt.id
            )

    def _execute_performance(
        self, run: Any, task: Any, attempt: Any, context: Mapping[str, Any]
    ) -> ProgramTaskOutcome:
        action = str(context["phase4_action"])
        state = self._latest_state(run.id, "phase4.performance_state") or {}
        driver = self.adapters.get("performance")
        if action != "perf.conclusion" and driver is None:
            return ProgramTaskOutcome("failed", reason="performance_driver_unavailable")
        try:
            if action == "perf.baseline":
                baseline = dict(driver.baseline(context))
                state = {"before": baseline}
            elif action == "perf.measure_after":
                state["after"] = dict(driver.measure_after(context))
            elif action == "perf.correctness":
                correctness = dict(driver.correctness(context))
                state["correctness"] = correctness
                if isinstance(state.get("after"), Mapping):
                    state["after"] = {
                        **dict(state["after"]),
                        "correctness": bool(
                            correctness.get("passed", correctness.get("verified", False))
                        ),
                    }
            else:
                result = self.evaluate_performance(state.get("before"), state.get("after"))
                state["result"] = result
                self._record_state(run, task, attempt, "phase4.performance_state", state)
                return self._completed(run, task, attempt, result)
            self._record_state(run, task, attempt, "phase4.performance_state", state)
        except (RuntimeContractError, AttributeError, TypeError, ValueError) as error:
            return ProgramTaskOutcome("failed", reason=str(error))
        return self._completed(run, task, attempt, state)

    def _validated_delivery_evidence(
        self, contract: Mapping[str, Any]
    ) -> dict[str, Any]:
        artifact_id = contract.get("verified_artifact")
        verification_id = contract.get("verification_id")
        source_run_id = contract.get("source_run_id")
        target = contract.get("target")
        if not all(isinstance(value, str) and value for value in (
            artifact_id, verification_id, source_run_id, target
        )):
            raise RuntimeContractError("authoritative_artifact_evidence_required")
        if not self.store_path:
            raise RuntimeContractError("phase4 durable store unavailable")
        from models import RunState, TaskState
        from program import verification_is_applicable
        from store import RecordNotFoundError, SQLiteStore

        try:
            with SQLiteStore(self.store_path, initialize=False) as store:
                source_run = store.get_run(source_run_id)
                artifact = store.get_artifact(artifact_id)
                verification = store.get_verification(verification_id)
                base_commit = str(
                    contract.get("expected_base_commit")
                    or source_run.spec.get("base_commit", "")
                )
                recipe = verification.details.get("recipe")
                task_record = store.get_task(artifact.task_id) if artifact.task_id else None
                applicable = (
                    source_run.state is RunState.FINISHED
                    and artifact.run_id == source_run_id
                    and verification.run_id == source_run_id
                    and source_run.spec.get("base_commit") == base_commit
                    and task_record is not None
                    and task_record.state is TaskState.COMPLETED
                    and artifact.metadata.get("base_commit") == base_commit
                    and isinstance(recipe, Mapping)
                    and verification_is_applicable(
                        store, verification, artifact, recipe, base_commit
                    )
                )
        except (RecordNotFoundError, KeyError, ValueError) as error:
            raise RuntimeContractError("authoritative_artifact_evidence_required") from error
        if not applicable:
            raise RuntimeContractError("authoritative_artifact_evidence_stale_or_invalid")
        return {
            "artifact_id": artifact_id,
            "verification_id": verification_id,
            "source_run_id": source_run_id,
            "target": target,
            "base_commit": base_commit,
            "authoritative": True,
            "fresh": True,
        }

    def _with_policy_verification(
        self,
        run: Any,
        task: Any,
        attempt: Any,
        outcome: ProgramTaskOutcome,
    ) -> ProgramTaskOutcome:
        if (
            outcome.status != "completed"
            or not task.metadata.get("phase4_terminal", False)
            or not self.store_path
        ):
            return outcome
        from models import VerificationKind, VerificationVerdict
        from store import SQLiteStore

        with SQLiteStore(self.store_path, initialize=False) as store:
            verification = store.record_verification(
                run.id,
                VerificationKind.POLICY,
                VerificationVerdict.PASSED,
                task_id=task.id,
                attempt_id=attempt.id,
                details={
                    "policy_id": "phase4_runtime_contract",
                    "requirement_id": "phase4:closure",
                    "phase": "closure",
                    "required": True,
                    "playbook": run.spec["phase4_contract"]["playbook"],
                    "lineage_required": True,
                },
                require_authoritative_attempt=True,
            )
        return ProgramTaskOutcome(
            outcome.status,
            output=outcome.output,
            artifact_ids=outcome.artifact_ids,
            verification_ids=(*outcome.verification_ids, verification.id),
            reason=outcome.reason,
        )

    PROTOTYPE_TIMEOUT = 120

    def _prototype_observe(self, run: Any, task: Any, attempt: Any) -> ProgramTaskOutcome:
        """Exécute chaque variante (code structuré, jamais extrait d'une prose), confinée
        dans le dossier jetable, admise par le Governor, et enregistre chaque exécution
        comme commande du run : la décision ne peut citer que ces exécutions."""

        import runner
        import subprocess
        import time
        from local_adapters import LocalAdapterError, export_revision
        from models import VerificationKind, VerificationVerdict
        from store import SQLiteStore
        from verify import VerificationEnvironmentError, confined_command

        admission = getattr(self.runner_backend, "command_admission", None)
        if not self.store_path or admission is None:
            return ProgramTaskOutcome("failed", reason="prototype_observe_governor_unavailable")
        with SQLiteStore(self.store_path, initialize=False) as store:
            payloads, _ = self.delegate._bound_input_payloads(store, run, task, attempt)
        variants: list[Any] = []
        for item in payloads:
            content = item.get("content")
            result = content.get("result") if isinstance(content, Mapping) else None
            if isinstance(result, Mapping) and isinstance(result.get("variants"), list):
                variants = result["variants"]
        runnable = [
            item for item in variants
            if isinstance(item, Mapping) and isinstance(item.get("name"), str)
            and item["name"].strip() and isinstance(item.get("code"), str)
            and item["code"].strip() and not item["code"].lstrip().startswith("```")
            and str(item.get("language", "python")).lower() == "python"
        ]
        names = [item["name"] for item in runnable]
        if len(runnable) < 2 or len(runnable) != len(variants) or len(set(names)) != len(names) \
                or len(runnable) > PROTOTYPE_MAX_VARIANTS:
            # Livrable ambigu (prose, langage inconnu, doublon) ou au-delà du maximum
            # financé avant l'admission : rien n'est exécuté.
            return ProgramTaskOutcome("failed", reason="prototype_variants_unrunnable")
        scratch = self.runtime_root / "scratch" / str(run.id)
        if not scratch.is_dir():
            return ProgramTaskOutcome("failed", reason="prototype_scratch_missing")
        python = shutil.which("python3", path="/opt/homebrew/bin:/usr/bin") or "python3"
        records, verification_ids = [], []
        for index, variant in enumerate(runnable, start=1):
            try:
                record = self._run_variant(run, task, attempt, admission, scratch, python,
                                           index, variant)
            except (LocalAdapterError, VerificationEnvironmentError) as error:
                return ProgramTaskOutcome("failed", reason=str(error))
            with SQLiteStore(self.store_path, initialize=False) as store:
                verification = store.record_verification(
                    run.id, VerificationKind.COMMAND,
                    VerificationVerdict.PASSED if record["exit_code"] == 0
                    else VerificationVerdict.FAILED,
                    task_id=task.id, attempt_id=attempt.id,
                    details={"recipe": {"id": f"prototype-variant-{index}",
                                        "command": ["python3", f"variant_{index}.py"]},
                             **record, "required": False},
                    require_authoritative_attempt=True)
            verification_ids.append(verification.id)
            records.append({**record, "execution_ref": verification.id})
        result = {"scratch_path": str(scratch), "executions": records,
                  "confinement": "seatbelt: no network, no /Users read, writes limited to "
                                 "the scratch folder"}
        outcome = self._completed_with_report(run, task, attempt, result,
                                              role="prototype_observation")
        return ProgramTaskOutcome(outcome.status, output=outcome.output,
                                  artifact_ids=outcome.artifact_ids,
                                  verification_ids=(*outcome.verification_ids, *verification_ids),
                                  reason=outcome.reason)

    OUTPUT_LIMIT = 8_000_000  # octets par flux : au-delà, le noyau arrête l'écriture

    def _run_variant(self, run: Any, task: Any, attempt: Any, admission: Any,
                     scratch: Path, python: str, index: int,
                     variant: Mapping[str, Any]) -> dict[str, Any]:
        """Une variante : copie neuve du commit de base (aucune variante précédente n'a
        pu l'atteindre), programme et profil dans un dossier de l'hôte que le bac à
        sable lit sans pouvoir l'écrire, sorties plafonnées par le noyau, groupe de
        processus tué en entier à la fin."""

        import os
        import resource
        import signal
        import subprocess
        import tempfile
        import time

        import runner
        from local_adapters import _hostile_file, export_revision
        from verify import SANDBOX_EXEC, _seatbelt_string, confined_command

        copy = export_revision(run.spec["repository_path"], run.spec["base_commit"],
                               scratch / f"repository-{attempt.id}-{index}")
        host = Path(tempfile.mkdtemp(prefix="potato-variant-")).resolve()
        try:
            data = variant["code"].encode("utf-8")
            program = host / f"variant_{index}.py"
            descriptor = os.open(program, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                 0o444)
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(data)
            # Profil des vérifications (pas de réseau, /Users illisible hors copie), plus :
            # aucun dossier d'hôte des variantes lisible sauf ce programme, et aucun
            # nouveau processus (rien ne survit à la variante hors de son groupe).
            confined_command([python], copy, (), host / "base.sb")
            profile = (host / "base.sb").read_text(encoding="utf-8") + (
                '(deny file-read* (regex #"/potato-variant-[^/]+(/|$)"))\n'
                f"(allow file-read* (literal {_seatbelt_string(str(program))}))\n"
                "(deny process-fork)\n")
            (host / "variant.sb").write_text(profile, encoding="utf-8")
            launched = [str(SANDBOX_EXEC), "-f", str(host / "variant.sb"),
                        python, "-I", "-B", str(program)]
            outputs = {name: os.open(host / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                                     | os.O_NOFOLLOW, 0o600) for name in ("stdout", "stderr")}
            limit = self.OUTPUT_LIMIT

            def bounded():
                resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))

            lease = admission.begin(
                root_run_id=str(getattr(run, "root_run_id", None) or run.id), run_id=run.id,
                store_path=self.store_path, task_id=task.id, attempt_id=attempt.id,
                phase="prototype.observe", recipe_id=f"variant-{index}",
                contracts=run.spec.get("evidence_contracts", []))
            started = time.monotonic()
            process = None
            try:
                runner.claim_admission_token(lease.token, lease.governor.database_path,
                                             allowed_classes=frozenset({"command"}))
                process = subprocess.Popen(
                    launched, cwd=copy, stdin=subprocess.DEVNULL, stdout=outputs["stdout"],
                    stderr=outputs["stderr"], start_new_session=True, preexec_fn=bounded,
                    env={"PATH": "/usr/bin:/bin", "HOME": str(copy), "TMPDIR": str(copy) + "/",
                         "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"})
                lease.started(process.pid)
                try:
                    code = process.wait(timeout=self.PROTOTYPE_TIMEOUT)
                except subprocess.TimeoutExpired:
                    code = None
            finally:
                if process is not None:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait()
                for descriptor in outputs.values():
                    os.close(descriptor)
                lease.settle()
            stdout = _hostile_file(host / "stdout", host, limit) or b""
            stderr = _hostile_file(host / "stderr", host, limit) or b""
            return {"variant": variant["name"], "exit_code": code,
                    "elapsed_seconds": round(time.monotonic() - started, 3),
                    "stdout": stdout[-6000:].decode(errors="replace"),
                    "stderr": stderr[-2000:].decode(errors="replace"),
                    "code_sha256": hashlib.sha256(program.read_bytes()).hexdigest()}
        finally:
            shutil.rmtree(host, ignore_errors=True)

    def _local_environment(self, run: Any, task: Any, attempt: Any) -> dict[str, Any]:
        """Ce qu'un adaptateur local reçoit : le dépôt et le commit de base du run
        (jamais le checkout vivant) et le dossier de preuves de cette tentative."""

        return {
            "repository_path": run.spec.get("repository_path"),
            "base_commit": run.spec.get("base_commit"),
            "evidence_dir": str(self.runtime_root / "phase4-artifacts" / str(run.id)
                                / f"{task.step}-{attempt.id}-evidence"),
        }

    def _local_effect(self, capability: str, callback: Any, context: Mapping[str, Any],
                      target: str) -> Any:
        """Effet local : autorisation du run vérifiée, admis par le Governor, tracé.

        Aucun profil de modèle n'est consulté : une qualification ne donne jamais
        le droit d'agir sur la machine (local_authority)."""

        import runner
        from store import SQLiteStore

        if not self.store_path:
            raise RuntimeContractError("phase4 durable store unavailable")
        with SQLiteStore(self.store_path, initialize=False) as store:
            run = store.get_run(context["run_id"])
            try:
                grant = local_authority.require(
                    run.spec, store.list_events(run.id), capability, target)
            except local_authority.LocalAuthorityRefused as error:
                raise RuntimeContractError(f"local_authorization_refused: {error}") from error
        admission = getattr(self.runner_backend, "command_admission", None)
        if admission is None:
            # Jamais d'effet hors du Governor.
            raise RuntimeContractError("local_action_governor_unavailable")
        lease = admission.begin(
            root_run_id=str(getattr(run, "root_run_id", None) or run.id), run_id=run.id,
            store_path=self.store_path, task_id=context["task_id"],
            attempt_id=context["attempt_id"], phase=f"local_action:{grant['action']}",
            recipe_id=grant["action"], contracts=run.spec.get("evidence_contracts", []),
        )
        try:
            runner.claim_admission_token(lease.token, lease.governor.database_path,
                                         allowed_classes=frozenset({"command"}))
            with SQLiteStore(self.store_path, initialize=False) as store:
                store.append_event(run.id, local_authority.USED,
                                   {**grant, "reservation_id": lease.reservation_id},
                                   task_id=context["task_id"], attempt_id=context["attempt_id"])
            return callback()
        finally:
            lease.settle()

    def _adapter_call(
        self,
        capability: str,
        callback: Any,
        context: Mapping[str, Any],
        *,
        approval_required: bool = False,
        target: str | None = None,
    ) -> Any:
        if capability in local_authority.LOCAL_CAPABILITIES:
            return self._local_effect(capability, callback, context, target or "")
        profile, permissions = self._policy_check(
            capability, approval_required=approval_required
        )
        if self.runner_backend is None or not hasattr(self.runner_backend, "prepare"):
            return callback()

        import runner

        self.runtime_root.mkdir(parents=True, exist_ok=True)
        execution_context = runner.ExecutionContext(
            workspace=self.runtime_root,
            permissions=permissions,
            log_dir=self.runtime_root / "external-effects" / str(context["attempt_id"]),
            admission={
                "scope": "run",
                "root_run_id": context["run_id"],
                "run_id": context["run_id"],
                "store_path": self.store_path,
                "anchor_kind": "attempt",
                "anchor_id": context["attempt_id"],
                "attempt_id": context["attempt_id"],
                "task_id": context["task_id"],
                "phase": str(context.get("phase4_action", "external_effect")),
                "role": "external_adapter",
                "class": "work",
                "access_binding_id": f"{profile['id']}:external",
            },
        )
        prepared = self.runner_backend.prepare(
            runner.RunnerInvocation(profile, "Potato Phase 4 external adapter"),
            execution_context,
        )
        token = prepared.admission_token
        try:
            runner.claim_admission_token(
                token,
                prepared.governor_path,
                allowed_classes=frozenset({"work"}),
            )
            return callback()
        finally:
            self.runner_backend.governor.settle(token.reservation_id, outcome_known=True)

    def _policy_check(
        self,
        capability: str,
        *,
        approval_required: bool = False,
    ) -> tuple[Mapping[str, Any], frozenset[str]]:
        profile = next((
            item for item in self.profiles.values()
            if item.get("capabilities", {}).get(capability) == "validated"
        ), None)
        if profile is None:
            raise RuntimeContractError(f"capability unavailable: {capability}")
        if approval_required:
            permissions = EffectAuthority().authorize(
                profile, capability, approvals=self.approvals
            )
        else:
            try:
                permissions = authorize(profile, {capability})
            except CapabilityNotValidatedError as error:
                raise RuntimeContractError(str(error)) from error
        return profile, permissions

    @staticmethod
    def run_visual(driver: VisualDriver, contract: Mapping[str, Any],
                   environment: Mapping[str, Any] | None = None) -> dict[str, Any]:
        context = {**dict(environment or {}), "contract": dict(contract)}
        launched = False
        try:
            driver.launch(context)
            launched = True
            health = driver.health(context)
            if not health.get("healthy"):
                raise RuntimeContractError("visual_driver_unhealthy")
            states = list(driver.states(context))
            candidate = driver.capture({**context, "states": states})
            comparison = dict(driver.compare({**context, "candidate": candidate, "states": states}))
            return {"states": states, "candidate": candidate, **comparison, "baseline_rewritten": False}
        finally:
            if launched:
                driver.cleanup(context)

    @staticmethod
    def evaluate_performance(
        before: Mapping[str, Any] | None,
        after: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        if not before or not after or before.get("value") is None or after.get("value") is None:
            return {"status": "insufficient_data", "comparable": False, "gain_claimed": False}
        comparable_fields = ("protocol", "environment", "metric")
        comparable = (
            all(
                before.get(field) is not None
                and before.get(field) == after.get(field)
                for field in comparable_fields
            )
            and all(
                isinstance(measurement.get("value"), (int, float))
                and isinstance(measurement.get("variance"), (int, float))
                for measurement in (before, after)
            )
        )
        if not comparable:
            return {"status": "insufficient_data", "comparable": False, "gain_claimed": False}
        if not after.get("correctness", True):
            return {"status": "regression", "comparable": True, "gain_claimed": False, "correctness": False}
        delta = float(before["value"]) - float(after["value"])
        known_variance = max(
            abs(float(before.get("variance", 0) or 0)),
            abs(float(after.get("variance", 0) or 0)),
        )
        status = (
            "improvement" if delta > known_variance else
            "regression" if delta < -known_variance else
            "insufficient_data"
        )
        return {
            "status": status,
            "comparable": True,
            "gain_claimed": status == "improvement",
            "delta": delta,
            "known_variance": known_variance,
            "correctness": True,
        }

    @staticmethod
    def run_runtime_forensics(
        driver: RuntimeInstrumentationAdapter,
        contract: Mapping[str, Any],
        environment: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        instance = contract.get("authorized_instance")
        if not instance:
            raise RuntimeContractError("runtime_instance_unidentified")
        context = {**dict(environment or {}), "contract": dict(contract),
                   "authorized_instance": instance}
        captured: Mapping[str, Any] | None = None
        try:
            identity = dict(driver.identity(context))
            if identity.get("identity") != instance:
                raise RuntimeContractError("runtime_identity_mismatch")
            health = dict(driver.health(context))
            captured = dict(driver.capture(context))
            return {"identity": identity, "health": health, "capture": captured, "capture_persisted": True}
        finally:
            driver.cleanup({**context, "capture": captured})

    @staticmethod
    def cleanup_plan(records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        protected = {"unowned", "active", "recoverable", "unknown_identity"}
        eligible = sorted({
            str(record["path"])
            for record in records
            if record.get("owned_by_potato") is True
            and record.get("classification") == "stale"
            and record.get("identity_known") is True
            and not record.get("recovery_required", False)
        })
        retained = sorted({
            str(record["path"])
            for record in records
            if str(record.get("classification")) in protected
            or record.get("owned_by_potato") is not True
            or record.get("identity_known") is not True
            or record.get("recovery_required", False)
        })
        return {"dry_run": True, "eligible": eligible, "retained": retained, "idempotency_key": json.dumps(eligible)}

    @staticmethod
    def apply_cleanup(
        records: Sequence[Mapping[str, Any]],
        runtime_root: str | Path,
    ) -> dict[str, Any]:
        from workspace import WriterWorkspace, destroy_writer_clone

        root = Path(runtime_root).resolve()
        allowed = (root / "workspaces").resolve()
        plan = Phase4ProgramExecutor.cleanup_plan(records)
        removed: list[str] = []
        by_path = {str(record.get("path")): record for record in records}
        for raw_path in plan["eligible"]:
            target = Path(raw_path).resolve()
            if target == allowed or not target.is_relative_to(allowed):
                raise RuntimeContractError("cleanup target is outside Potato workspaces")
            record = by_path[raw_path]
            run_id = record.get("run_id")
            attempt_id = record.get("attempt_id")
            source_path = record.get("source_path")
            base_commit = record.get("base_commit")
            if not all(isinstance(value, str) and value for value in (
                run_id, attempt_id, source_path, base_commit
            )):
                raise RuntimeContractError("cleanup identity is incomplete")
            expected = allowed / run_id / attempt_id
            if target != expected.resolve():
                raise RuntimeContractError("cleanup identity does not match target")
            if target.exists():
                destroy_writer_clone(WriterWorkspace(
                    target, Path(source_path).resolve(), base_commit, run_id, attempt_id
                ))
                removed.append(str(target))
        return {"dry_run": False, "removed": removed, "idempotent": True}

    @staticmethod
    def apply_once(adapter: Any, context: Mapping[str, Any]) -> Mapping[str, Any]:
        existing = adapter.find_receipt(context)
        return existing if existing is not None else adapter.apply(context)

    @staticmethod
    def reconcile_pr(forge: ForgeAdapter, contract: Mapping[str, Any], context: Mapping[str, Any]) -> Mapping[str, Any]:
        inspection = forge.inspect(context)
        expected_base = contract.get("expected_base_commit")
        current_base = inspection.get("base_commit")
        if expected_base and current_base != expected_base:
            raise RuntimeContractError("forge_base_changed")

        class ForgeEffect:
            def find_receipt(self, effect_context: Mapping[str, Any]) -> Mapping[str, Any] | None:
                return forge.find_existing(effect_context)

            def apply(self, effect_context: Mapping[str, Any]) -> Mapping[str, Any]:
                return forge.create(effect_context)

        return Phase4ProgramExecutor.apply_once(ForgeEffect(), context)

    @staticmethod
    def babysit(forge: ForgeAdapter, contract: Mapping[str, Any], context: Mapping[str, Any]) -> dict[str, Any]:
        maximum = int(contract["max_cycles"])
        original_sha = context.get("head_sha")
        current_sha = original_sha
        invalidated = None
        last: Mapping[str, Any] = {}
        for cycle in range(1, maximum + 1):
            last = forge.fetch(context)
            observed_sha = last.get("head_sha")
            if current_sha and observed_sha and observed_sha != current_sha:
                invalidated = current_sha
            current_sha = observed_sha or current_sha
            merge_ready = (
                last.get("checks") == "passed"
                and last.get("reviews") == "approved"
                and not last.get("conflicts", False)
            )
            if merge_ready:
                return {"status": "merge_ready", "cycles": cycle, "head_sha": current_sha, "invalidated_sha": invalidated, "state": dict(last)}
            if last.get("conflicts") or last.get("checks") == "failed":
                return {"status": "blocked", "cycles": cycle, "head_sha": current_sha, "invalidated_sha": invalidated, "state": dict(last)}
        return {"status": "max_cycles", "cycles": maximum, "head_sha": current_sha, "invalidated_sha": invalidated, "state": dict(last)}

    @staticmethod
    def ship(delivery: DeliveryAdapter, contract: Mapping[str, Any], context: Mapping[str, Any]) -> Mapping[str, Any]:
        if not context.get("fresh_evidence"):
            raise RuntimeContractError("fresh verification required")
        if not context.get("authorized"):
            raise RuntimeContractError("explicit delivery authority required")
        class DeliveryEffect:
            def find_receipt(self, effect_context: Mapping[str, Any]) -> Mapping[str, Any] | None:
                return delivery.find_receipt(effect_context)

            def apply(self, effect_context: Mapping[str, Any]) -> Mapping[str, Any]:
                return delivery.deliver(effect_context)

        return Phase4ProgramExecutor.apply_once(DeliveryEffect(), context)
