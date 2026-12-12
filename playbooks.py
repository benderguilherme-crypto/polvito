"""Compile fixed methodology into the existing program workflow; never execute."""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from catalog import Catalog
from catalog_checks import operator_pin as validate_pin, validate_workflow_selection
from evidence import validate_contracts
from verification_repair import compile_verification_repairs
from methodology import (
    MethodologyCatalog,
    MethodologyError,
    MethodologyNotExecutable,
    PSTACK_PLAYBOOKS,
)
from multi_agent import (
    is_verified_swarm,
    MULTI_AGENT_METHODS,
    compile_multi_agent_tasks,
    compile_writer_arena_tasks,
    CONFORMITY_REVIEW_ID,
    CONTEST_REVIEW_ID,
    CONTEST_REVISION_ID,
    CONTEST_VERIFY_ID,
    clarification_round,
    conformity_review,
    contest_round,
)


PLAYBOOK_BINDINGS = {
    "how": ("how", "pstack-how"),
    "why": ("why", "pstack-why"),
    "bug-fix-causal-diagnosis": (
        "how", "why", "tdd", "bug-fix-causal-diagnosis", "decision-journal",
        "pstack-bug-fix", "pstack-tdd",
    ),
    "tdd": ("how", "tdd", "decision-journal", "pstack-tdd"),
    "feature": ("how", "feature", "decision-journal", "pstack-feature"),
    "refactoring": ("how", "refactoring", "decision-journal", "pstack-refactoring"),
    "project-verification": (
        "how", "project-verification", "decision-journal", "pstack-prove-it-works",
    ),
    "decision-journal": ("decision-journal",),
}
CATALOGUED_PLAYBOOKS = PSTACK_PLAYBOOKS


class PlaybookCompileError(ValueError):
    pass


@dataclass(frozen=True)
class CompiledPlaybook:
    program_spec: dict[str, Any]
    evidence_contracts: tuple[dict[str, Any], ...]
    catalog_binding: dict[str, dict[str, str]]


def compile(
    playbook_id: str,
    *,
    catalog: Catalog,
    request: str,
    repository_path: str,
    base_commit: str,
    recipes: Sequence[Mapping[str, Any]] = (),
    change_scope: Sequence[str] = ("**",),
    profile_id: str | None = None,
    operator_pin: str | None = None,
    selection: Mapping[str, Any] | None = None,
    methodology_catalog: MethodologyCatalog | None = None,
    methodology_ids: Sequence[str] | None = None,
    routing_plan: Mapping[str, Any] | None = None,
    selection_source: str = "explicit",
    decision_plan: Mapping[str, Any] | None = None,
    runtime_options: Mapping[str, Any] | None = None,
    protected_paths: Sequence[str] = (),
    verification_source: Mapping[str, Any] | None = None,
) -> CompiledPlaybook:
    if not request.strip() or not repository_path or not base_commit:
        raise PlaybookCompileError("request, repository_path and base_commit are required")
    methodology_catalog = methodology_catalog or MethodologyCatalog(catalog.repo_root)
    from supermode import DecisionPlanError, SuperMode, validate_decision_plan

    try:
        if decision_plan is None:
            frozen_decision = SuperMode(methodology_catalog).plan(
                request,
                explicit_methodology=playbook_id,
                selection_source=selection_source,
                topology_hint=(routing_plan or {}).get("topology"),
            ).as_dict()
        else:
            frozen_decision = validate_decision_plan(decision_plan)
    except (DecisionPlanError, MethodologyError) as error:
        raise PlaybookCompileError(str(error)) from error
    if frozen_decision["selected_methodology"] != playbook_id:
        raise PlaybookCompileError(
            "decision plan methodology does not match compiled methodology"
        )
    if frozen_decision["normalized_objective"] != " ".join(request.split()):
        raise PlaybookCompileError("decision plan objective does not match request")
    if frozen_decision["state"] != "ready":
        if frozen_decision["state"] == "methodology_not_runtime_implemented":
            raise MethodologyNotExecutable(
                f"methodology {playbook_id} is catalogued but not implemented "
                "for the ProgramCoordinator runtime"
            )
        raise PlaybookCompileError("ambiguous decision plan cannot be compiled")
    frozen_methodology_ids = tuple(dict.fromkeys((
        *(f"skill.{item}" for item in frozen_decision["applicable_skills"]),
        *(
            f"principle.{item}"
            for item in frozen_decision["applicable_principles"]
        ),
    )))
    try:
        methodology_binding = json.loads(json.dumps(
            methodology_catalog.bind(
                playbook_id,
                methodology_ids=frozen_methodology_ids,
                require_executable=True,
            ).as_dict(),
            ensure_ascii=False,
        ))
    except MethodologyNotExecutable:
        raise
    except MethodologyError as error:
        raise PlaybookCompileError(str(error)) from error
    if methodology_ids:
        bound_source_ids = {
            source["id"] for source in methodology_binding["sources"]
        }
        missing_ids = [
            identifier
            for identifier in methodology_ids
            if methodology_catalog.resolve(identifier).id not in bound_source_ids
        ]
        if missing_ids:
            raise PlaybookCompileError(
                "methodology ids are not present in the frozen decision plan: "
                + ", ".join(missing_ids)
            )
    validate_workflow_selection(selection or {})
    pin = validate_pin({"operator_pin": operator_pin})
    legacy_binding_ids = PLAYBOOK_BINDINGS.get(playbook_id, ())
    binding = catalog.binding(legacy_binding_ids)
    binding.update(catalog.lock_prompt_sources())
    frozen_recipes = [copy.deepcopy(dict(recipe)) for recipe in recipes]
    identifiers: set[str] = set()
    contracts: list[dict[str, Any]] = []
    for recipe in frozen_recipes:
        recipe_id = recipe.get("id")
        command = recipe.get("command")
        if (not isinstance(recipe_id, str) or not recipe_id or recipe_id in identifiers
                or not isinstance(command, list) or not command
                or not all(isinstance(part, str) and part for part in command)):
            raise PlaybookCompileError("recipe ids and commands must be unique and non-empty")
        identifiers.add(recipe_id)
        if recipe.get("required", True):
            requirement_id = f"check:{recipe_id}"
            recipe["requirement_id"] = requirement_id
            contracts.append({
                "requirement_id": requirement_id,
                "claim": f"The {recipe_id} verification command satisfies its expected result",
                "method": "command", "method_ref": recipe_id,
                "required_kind": "executed", "required": True,
                "independence": [],
                "limitations": ["The result applies only to this command and run snapshot"],
            })
    is_writing = methodology_binding["execution_role"] == "writer"
    multi_agent_topology = None
    phase4_contract = None
    from phase4 import PHASE4_PLAYBOOKS, compile_runtime_path

    if playbook_id in PHASE4_PLAYBOOKS:
        options = copy.deepcopy(dict(runtime_options or {}))
        path = compile_runtime_path(playbook_id, request=request, options=options)
        tasks = [copy.deepcopy(task) for task in path.tasks]
        writer_tasks = [task for task in tasks if task["kind"] == "writer"]
        if is_writing and not writer_tasks:
            raise PlaybookCompileError("writing Phase 4 playbook has no isolated writer task")
        if not is_writing and writer_tasks:
            raise PlaybookCompileError("readonly Phase 4 playbook requested writer authority")
        for task in tasks:
            if task["kind"] == "writer":
                task["change_scope"] = list(change_scope)
                task["required_capabilities"] = list(
                    methodology_binding["required_capabilities"]
                )
                if pin is not None:
                    task["profile"] = pin
                elif profile_id is not None:
                    task["profile"] = profile_id
            elif task["kind"] == "verify":
                task["recipes"] = copy.deepcopy(frozen_recipes)
        phase4_contract = copy.deepcopy(path.contract)
        contracts.append({
            "requirement_id": "phase4:closure",
            "claim": "The bounded Phase 4 workflow reached its governed closure",
            "method": "policy",
            "method_ref": "phase4_runtime_contract",
            "required_kind": "policy",
            "required": True,
            "independence": [],
            "limitations": [
                "This policy proof establishes workflow closure, not business correctness"
            ],
        })
    elif playbook_id in MULTI_AGENT_METHODS or is_verified_swarm(playbook_id, routing_plan):
        if is_writing:
            raise PlaybookCompileError("multi-agent readonly methodology requested writer authority")
        if frozen_recipes:
            raise PlaybookCompileError("read-only methodology cannot add command recipes")
        multi_agent = compile_multi_agent_tasks(
            playbook_id,
            request=request.strip(),
            repository_path=repository_path,
            routing_plan=routing_plan,
        )
        tasks = [copy.deepcopy(task) for task in multi_agent.tasks]
        multi_agent_topology = copy.deepcopy(dict(multi_agent.topology))
    elif is_writing:
        if not frozen_recipes:
            raise PlaybookCompileError("writing playbooks require fixed verification recipes")
        topology = routing_plan.get("topology") if routing_plan else "solo"
        if topology == "arena":
            if routing_plan is None:
                raise PlaybookCompileError("writer Arena requires a frozen routing plan")
            arena_program = compile_writer_arena_tasks(
                playbook_id,
                request=request,
                routing_plan=routing_plan,
                change_scope=change_scope,
                required_capabilities=methodology_binding["required_capabilities"],
                profile_id=pin or profile_id,
            )
            verify_task = {
                "id": "verify", "kind": "verify", "objective": "Run the fixed checks",
                "depends_on": ["implement"], "required": True, "recipes": frozen_recipes,
            }
            writer = next(task for task in arena_program.tasks if task["id"] == "implement")
            judge = next(task for task in arena_program.tasks if task["id"] == "judge")
            candidates = [task for task in arena_program.tasks
                          if (task.get("multi_agent") or {}).get("role") == "arena_candidate"]
            multi_agent_topology = copy.deepcopy(dict(arena_program.topology))
            if len(candidates) == 1:
                # Méthode proportionnée (une seule approche) : une proposition puis un
                # juge sans comparaison n'apportaient rien (réel, 29 oct. : 4 appels au
                # lieu de 2). Un rédacteur, puis la relecture indépendante par un autre
                # modèle, avec la même vérification officielle et les mêmes réparations.
                writer = {key: copy.deepcopy(value) for key, value in writer.items()
                          if key not in {"depends_on", "soft_dependencies",
                                         "minimum_successful_soft_dependencies",
                                         "multi_agent"}}
                writer["depends_on"] = []
                writer["objective"] = request.strip()
                arena_tasks: list[dict[str, Any]] = [writer]
                multi_agent_topology = {
                    "kind": "writer-and-reviewer", "arena": False, "fanout": 1,
                    "proportionate": True,
                    "writer": writer.get("profile"), "reviewer": judge.get("profile")}
            else:
                arena_tasks = list(arena_program.tasks)
            repairs = compile_verification_repairs(
                writer_task=writer, verify_task=verify_task, methodology=playbook_id,
            )
            tasks = [*arena_tasks, verify_task, *repairs]
            # Le juge, tenu hors de la production, relit le changement livré contre la
            # demande d'origine (multi_agent.CONFORMITY_CRITERIA), et dit ce qui exige de
            # consulter l'utilisateur (clarification).
            tasks.append(conformity_review(
                playbook_id, routing_plan, judge.get("profile"),
                writers=[item["id"] for item in tasks if item.get("kind") == "writer"],
                checks=[item["id"] for item in tasks if item.get("kind") == "verify"],
                contestable=True))
            tasks += clarification_round(playbook_id, routing_plan, judge.get("profile"),
                                         writer=writer, verify=verify_task)
            # Un refus exploitable est réexaminé une fois (voir multi_agent.contest_round) ;
            # le governor la finance avant lancement, ou la retire en entier.
            tasks += contest_round(playbook_id, routing_plan, judge.get("profile"),
                                   writer=writer, verify=verify_task)
            multi_agent_topology = {**dict(multi_agent_topology or {}), "repair_continuation": {
                "review": CONFORMITY_REVIEW_ID, "repair": CONTEST_REVISION_ID,
                "checks": [CONTEST_VERIFY_ID], "final_review": CONTEST_REVIEW_ID,
                "maximum_repairs": 1}}
        else:
            writer_task: dict[str, Any] = {
                "id": "implement",
                "kind": "writer",
                "objective": request.strip(),
                "depends_on": [], "required": True,
                "change_scope": list(change_scope),
                "required_capabilities": list(
                    methodology_binding["required_capabilities"]
                ),
            }
            if pin is not None:
                writer_task["profile"] = pin
            elif profile_id is not None:
                writer_task["profile"] = profile_id
            if routing_plan is not None:
                writer_task["routing_plan"] = copy.deepcopy(dict(routing_plan))
                writer_task["task_type"] = routing_plan.get("task_type", playbook_id)
            verify_task = {
                "id": "verify", "kind": "verify", "objective": "Run the fixed checks",
                "depends_on": ["implement"], "required": True, "recipes": frozen_recipes,
            }
            # Un échec imputable au code ouvre jusqu'à trois réparations bornées.
            tasks = [writer_task, verify_task, *compile_verification_repairs(
                writer_task=writer_task, verify_task=verify_task, methodology=playbook_id,
            )]
    else:
        if frozen_recipes:
            raise PlaybookCompileError("read-only methodology cannot add command recipes")
        topology = routing_plan.get("topology") if routing_plan else "solo"
        task_kind = {
            "solo": "agent_readonly",
            "arena": "arena",
            "swarm": "swarm",
        }.get(topology)
        if task_kind is None:
            raise PlaybookCompileError(f"unsupported routing topology: {topology}")
        task = {
            "id": "analyse", "kind": task_kind, "objective": request.strip(),
            "depends_on": [], "required": True,
            "required_capabilities": list(
                methodology_binding["required_capabilities"]
            ),
        }
        if routing_plan is not None:
            task["routing_plan"] = copy.deepcopy(dict(routing_plan))
        tasks = [task]
        if playbook_id == "technical-writing" and task_kind == "agent_readonly":
            # Un document technique rédigé seul ne pouvait finir qu'« sans
            # vérification ». W2 tw-1 : affirmations contredites par le code, refus
            # terminal. Le document rend ses affirmations sourcées (path:line), un
            # vérificateur indépendant le relit contre les sources, et une seule
            # correction bornée suit un refus exploitable.
            from multi_agent import (
                FIRST_REVIEW_ID, REPAIR_TASK_ID, TECHNICAL_WRITING_CONTRACT,
                TECHNICAL_WRITING_CRITERIA, _final_verifier, _repair_continuation,
                _role_task)

            writer = _role_task(
                "analyse", request.strip(), methodology=playbook_id, role="technical_writer",
                output_contract=TECHNICAL_WRITING_CONTRACT, routing_plan=None,
                criteria=TECHNICAL_WRITING_CRITERIA)
            if "routing_plan" in task:
                writer["routing_plan"] = task["routing_plan"]
            tasks = [writer,
                     _final_verifier(playbook_id, "analyse", None, None,
                                     repair_continuation=REPAIR_TASK_ID),
                     *_repair_continuation(
                         playbook_id, None, reviewed="analyse", review=FIRST_REVIEW_ID,
                         output_contract=TECHNICAL_WRITING_CONTRACT, producer=None,
                         reviewer=None, producer_criteria=TECHNICAL_WRITING_CRITERIA)]
    validate_contracts(contracts)
    program_spec = {
        "workflow": "program.v2c",
        "request": request.strip(),
        "repository_path": repository_path,
        "base_commit": base_commit,
        "playbook": playbook_id,
        "selection_source": frozen_decision["selection_source"],
        "decision_plan": frozen_decision,
        "methodology_binding": methodology_binding,
        "catalog_binding": binding,
        "evidence_contracts": contracts,
        "tasks": tasks,
    }
    if is_writing:
        # L'autorité d'écriture du run est persistée avec lui.
        program_spec["change_scope"] = list(change_scope)
    if protected_paths:
        # Le référentiel d'acceptation est figé dans le run, avant le writer.
        program_spec["protected_paths"] = list(protected_paths)
    if verification_source is not None:
        program_spec["verification_source"] = dict(verification_source)
    if multi_agent_topology is not None:
        program_spec["multi_agent_topology"] = multi_agent_topology
    if phase4_contract is not None:
        program_spec["phase4_contract"] = phase4_contract
    if pin is not None:
        program_spec["operator_pin"] = pin
    return CompiledPlaybook(program_spec, tuple(copy.deepcopy(contracts)), binding)
