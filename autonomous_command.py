"""`potato autonomous-run prepare|run|resume` : mode autonome borné.

prepare : contrôles hors ligne (dépôt propre, vérification déclarée, rédacteur
qualifié, plafonds tenables), contrôles de connexion puis UN appel readonly qui
propose des critères de réussite vérifiables. Ces appels sont réservés dans le
governor sous `<plan>:preparation` et comptés dans le plafond de modèles du mode.

run : relit le contrat, recontrôle la base et la vérification, puis confie le
programme `autonomous-run` au ProgramCoordinator sous l'identifiant du plan,
admis avec ce qui reste du plafond de modèles + le plafond de commandes. Rien
n'est appliqué au dépôt : l'application reste `potato apply <run>`, confirmée.

resume : un contrôle de connexion du rédacteur, réservé sur le même budget,
puis la reprise ordinaire du programme ; rien de terminé n'est rejoué.
"""

from __future__ import annotations

import argparse
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import autonomous as auto
import autonomous_checks as checks
from autonomous import AutonomousRefused

PREP_SUFFIX = auto.PREPARATION_SUFFIX
PLANNER_TIMEOUT_SECONDS = 300


def preparation_root(plan_id: str) -> str:
    return plan_id + PREP_SUFFIX


def _check_workspace(workspace: Path, expected_base: str | None) -> str:
    from parallel_write import ParallelWriteRefused
    from parallel_write_command import _check_workspace as check

    try:
        return check(workspace, expected_base)
    except ParallelWriteRefused as error:
        raise AutonomousRefused(error.code, error.detail) from None


def planner_prompt(objective: str, files: list[str], recipes: list[dict[str, Any]],
                   programs: set[str], change_scope: list[str]) -> str:
    import json

    return json.dumps({
        "role": ("Potato autonomous-run preparer. Propose only; the core validates the "
                 "criteria and fixes them before launch."),
        "objective": objective,
        "repository_files_at_base": files[:400],
        "declared_change_scope": change_scope,
        "official_verification_recipes": [
            {"id": item["id"], "command": item["command"]} for item in recipes],
        "allowed_programs_for_criteria": sorted(programs),
        "maximum_criteria": auto.MAX_CRITERIA,
        "output_contract": {
            "evaluable": "boolean",
            "reason": "short string",
            "criteria": [{
                "id": "lowercase slug (a-z, 0-9, -)",
                "description": "one observable result of the objective",
                "command": "argv list; exit code 0 if and only if the result is reached",
            }],
        },
        "rules": (
            "Turn the objective into success criteria that a command can check on the "
            "repository. Order them in the sequence the work must be done: a later "
            "criterion may depend on an earlier one. Each command must test the objective "
            "itself (for example an assertion importing the new code), not merely run the "
            "existing test suite: green tests alone do not prove the objective is done. "
            "Every command must FAIL on the repository as it is at base and pass only once "
            "the objective's work is done: never add a criterion that preserves existing "
            "behaviour (the official recipes and the no-regression rule already guard it); "
            "a criterion already met at base makes the whole run refused at launch. "
            "Use only the allowed programs, no shell. If the objective cannot be checked "
            "this way, return evaluable=false and explain. Do not write code. Return one "
            "JSON object only."),
    }, ensure_ascii=False)


def _call_planner(profile: dict[str, Any], workspace: Path, runtime_root: Path,
                  prompt: str, admission: dict[str, Any], *, runner_backend: Any = None
                  ) -> dict[str, Any]:
    from parallel_write_command import _call_planner as call

    return call(profile, workspace, runtime_root, prompt, admission,
                runner_backend=runner_backend)


def compile_spec(plan: auto.Plan, criteria: list[dict[str, Any]],
                 recipes: list[dict[str, Any]], verification: dict[str, Any]) -> dict[str, Any]:
    import potato
    from catalog import Catalog
    from methodology import MethodologyCatalog
    from playbooks import compile as compile_methodology
    from supermode import SuperMode

    catalog = MethodologyCatalog(potato.ROOT)
    # hillclimb : même programme à cycles, jugé par le protocole de mesure figé ; ses
    # fichiers sont hors du périmètre d'écriture (chemins protégés, restaurés et
    # refusés à la congélation d'un rédacteur).
    methodology = "hillclimb" if plan.performance else "autonomous-run"
    decision = SuperMode(catalog).plan(plan.objective, explicit_methodology=methodology,
                                       selection_source="explicit")
    if decision.state != "ready" or decision.selected_methodology != methodology:
        raise AutonomousRefused("methodology_not_ready",
                                f"décision de méthode non exécutable ({decision.state})")
    if plan.performance:
        from performance_protocol import check_recipes

        protocol = plan.performance["protocol"]
        extra = check_recipes(protocol)
        protected = [*verification["protected_paths"], *protocol["frozen_paths"]]
    else:
        extra = auto.criteria_recipes(criteria, required=True)
        protected = verification["protected_paths"]
    compiled = compile_methodology(
        methodology, catalog=Catalog(potato.ROOT), methodology_catalog=catalog,
        decision_plan=decision.as_dict(), request=plan.objective,
        repository_path=plan.workspace, base_commit=plan.base_commit,
        recipes=[*recipes, *extra],
        change_scope=verification["change_scope"],
        protected_paths=protected,
        verification_source=verification["source"], profile_id=plan.writer["profile"],
        selection_source=decision.selection_source,
        runtime_options={"max_iterations": plan.cycles},
    ).program_spec
    if plan.implementations:
        # /arena --implementations : mêmes tâches que le mode autonome, mais chaque
        # rédacteur part de la base sans attendre le cycle précédent (variantes
        # indépendantes, ordonnancées en parallèle par le programme).
        for task in compiled["tasks"]:
            if task.get("kind") == "writer":
                task["depends_on"] = []
                task["objective"] = (f"Independent implementation {task['autonomous_cycle']}"
                                     f" of {plan.cycles}: the full objective from the base")
    return compiled


def _verification(workspace: Path, base: str, objective: str | None = None, *,
                  performance_proof: bool = True) -> dict[str, Any]:
    """``objective`` : ses interdictions de modifier sont protégées, et il est soumis à
    la preuve de performance s'il en demande une, sauf ``performance_proof=False`` (plan
    hillclimb : son protocole de mesure figé en tient lieu)."""
    import potato

    verification = potato._writer_verification(workspace, base, None, "feature",
                                                objective=objective,
                                                performance_proof=performance_proof)
    if verification.get("code") not in (None, "official_verification_absent"):
        raise AutonomousRefused(verification["code"], verification["detail"])
    if verification.get("status") == "refused":
        raise AutonomousRefused("official_verification_absent",
                                "aucune vérification officielle déclarée "
                                f"({potato.PROJECT_VERIFICATION_PATH})")
    return verification


def prepare(*, objective: str, workspace: str | Path, runtime_root: Path, models: Any,
            budget: int, cycles: int = auto.DEFAULT_CYCLES,
            minutes: int = auto.DEFAULT_MINUTES, plan_id: str,
            expected_base: str | None = None, call: Callable[..., Any] | None = None,
            probe: Callable[..., Any] | None = None, say: Callable[[str], None] = print,
            runner_backend: Any = None, preferences: dict[str, Any] | None = None
            ) -> auto.Plan:
    import potato
    import parallel_write as pw
    from model_probe import render_probe_results
    from governor import BudgetRefused
    from model_selection import run_invocation_limit
    from parallel_write_command import _git, _planner_profile

    workspace = Path(workspace).resolve()
    auto.plan_path(runtime_root, plan_id)
    if budget < 1:
        raise AutonomousRefused("invalid_budget", "--budget attend un entier ≥ 1")
    if not 1 <= cycles <= auto.MAX_CYCLES:
        raise AutonomousRefused("invalid_cycles", f"--cycles attend 1 à {auto.MAX_CYCLES}")
    if not 1 <= minutes <= auto.MAX_MINUTES:
        raise AutonomousRefused("invalid_minutes", f"--minutes attend 1 à {auto.MAX_MINUTES}")
    head = _check_workspace(workspace, expected_base)
    try:
        pool, _ = potato._resolve_pool(models, interactive=False, label="autonomous-run",
                                       maximum=potato._pool_limit(), stop=False)
    except potato.ModelChoiceRefused as error:
        raise AutonomousRefused(error.code, error.detail) from None
    with potato._selected_profiles(pool):
        profiles = potato._active_profiles()
        writers = pw.writer_profiles(pool, profiles)
        if not writers:
            raise AutonomousRefused(
                "no_qualified_writer", "aucun profil du pool n'est qualifié pour écrire ("
                + ", ".join(pool) + ")")
        preparer = _planner_profile(pool, profiles)
        if preparer is None:
            raise AutonomousRefused("no_planner", "aucun profil du pool ne peut préparer les "
                                    "critères (lecture + sortie structurée validées)")
        verification = _verification(workspace, head, objective)
        recipes = [dict(item) for item in verification["recipes"]]
        relief = next((item for item in writers[1:] if str(profiles[item].get("model"))
                       != str(profiles[writers[0]].get("model"))), None)
        checked = list(dict.fromkeys([preparer, writers[0], *([relief] if relief else [])]))
        minimum = auto.needs(cycles=1, recipes=len(recipes), criteria=1,
                             probes=len(checked))["minimum_models"]
        if budget < minimum:
            raise AutonomousRefused(
                "insufficient_budget", f"plafond de {budget} invocations de modèles : il en "
                f"faut au moins {minimum} ({len(checked)} contrôle(s) de connexion, 1 "
                "préparation, 1 rédacteur)")
        plan = auto.Plan(
            plan_id=plan_id, objective=objective, workspace=str(workspace), base_commit=head,
            pool=list(pool), model_cap=int(budget), cycles=int(cycles), minutes=int(minutes),
            writer={"profile": writers[0], "model": profiles[writers[0]].get("model")},
            preparer={"profile": preparer, "model": profiles[preparer].get("model")},
            relief_writer=({"profile": relief, "model": profiles[relief].get("model")}
                           if relief else None),
            recipes=[{"id": item["id"], "command": list(item["command"]),
                      "required": item.get("required", True)} for item in recipes],
            change_scope=list(verification["change_scope"]),
            protected_paths=list(verification["protected_paths"]),
            created_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            preferences=preferences)
        prep = preparation_root(plan_id)
        # Préparation : contrôles + 1 appel de modèle + chaque critère sur la base.
        potato._admitted_runner(runtime_root).admit_run(
            prep, [], invocation_limit=len(checked) + 1 + auto.MAX_CRITERIA)
        try:
            results = checks.governed_probes(runtime_root, prep, checked, profiles,
                                             writers=[writers[0], *([relief] if relief else [])],
                                             probe=probe)
        except BudgetRefused as error:
            raise AutonomousRefused("insufficient_budget",
                                    f"contrôles de connexion non finançables : {error}") from None
        for line in render_probe_results(results):
            say(line)
        plan.probes = [{"profile": item.profile_id, "ok": item.ok} for item in results]
        failed = [item.profile_id for item in results if not item.ok]
        if failed:
            plan.state, plan.reasons = auto.REFUSED, [
                ", ".join(failed) + " n'a/n'ont pas répondu correctement"]
            auto.save_plan(runtime_root, plan)
            return plan
        files = [line for line in _git(workspace, "ls-tree", "-r", "--name-only", head)
                 .splitlines() if line]
        prompt = planner_prompt(objective, files, recipes, auto.allowed_programs(recipes),
                                plan.change_scope)
        admission = {"scope": "run", "root_run_id": prep, "run_id": prep,
                     "anchor_kind": "planning", "anchor_id": prep, "phase": "preparation",
                     "role": "planner", "class": "planning", "evidence_contracts": []}
        try:
            if call is None:
                proposal = _call_planner(profiles[preparer], workspace, runtime_root, prompt,
                                         admission, runner_backend=runner_backend)
            else:
                proposal = call(profiles[preparer], workspace, runtime_root, prompt, admission)
        except Exception as error:  # noqa: BLE001 — l'échec est un état du plan
            plan.reasons = [f"préparation impossible : {type(error).__name__} : {error}"]
            auto.save_plan(runtime_root, plan)
            return plan
        state, criteria, reasons = auto.validate_criteria(proposal, recipes)
        plan.state, plan.reasons, plan.criteria = state, reasons, criteria
        if state == auto.PREPARED:
            plan.command_cap = auto.needs(cycles=cycles, recipes=len(recipes),
                                          criteria=len(criteria),
                                          probes=len(checked))["command_cap"]
            plan.contracts_digest = auto.contracts_digest(
                compile_spec(plan, criteria, recipes, verification))
            spent = auto.consumption(runtime_root, plan_id)
            envelope = (plan.model_cap - spent["models"]
                        + plan.command_cap - spent["commands"])
            configured = run_invocation_limit(runtime_root)
            if spent["models"] + 1 > plan.model_cap:
                plan.state, plan.reasons = auto.REFUSED, [
                    f"plafond de modèles atteint dès la préparation ({spent['models']}/"
                    f"{plan.model_cap}) : aucun cycle ne pourrait être financé"]
            elif envelope > configured:
                # La politique du governor n'est jamais élargie : le contrat doit y tenir.
                plan.state, plan.reasons = auto.REFUSED, [
                    f"enveloppe du run ({envelope} invocations : modèles restants + "
                    f"{plan.command_cap} commandes) au-delà de la limite configurée du "
                    f"governor ({configured}) : réduis --cycles ou --budget"]
        auto.save_plan(runtime_root, plan)
        return plan


def run(plan_id: str, runtime_root: Path, *, runner_backend: Any = None,
        now: datetime | None = None) -> Any:
    import potato
    from catalog import Catalog
    from governor import BudgetRefused
    from model_selection import run_invocation_limit
    from program import ProgramCoordinator
    from store import SQLiteStore

    plan = auto.load_plan(runtime_root, plan_id)
    if plan.state != auto.PREPARED:
        raise AutonomousRefused("plan_not_launchable",
                                f"plan {plan_id[:8]} : état {plan.state}, rien à lancer")
    with SQLiteStore(runtime_root / "runtime.db") as store:
        if store.connection.execute("SELECT 1 FROM runs WHERE id = ?", (plan_id,)).fetchone():
            raise AutonomousRefused("already_launched", f"le run {plan_id[:8]} existe déjà : "
                                    f"reprends-le (potato resume {plan_id})")
        workspace = Path(plan.workspace)
        _check_workspace(workspace, plan.base_commit)
        with potato._selected_profiles(plan.selection()):
            verification = _verification(workspace, plan.base_commit, plan.objective,
                                         performance_proof=not plan.performance)
            recipes = [dict(item) for item in verification["recipes"]]
            compiled = compile_spec(plan, plan.criteria, recipes, verification)
            if auto.contracts_digest(compiled) != plan.contracts_digest:
                raise AutonomousRefused("verification_changed", "la vérification officielle "
                                        "a changé depuis la préparation : prépare à nouveau")
            started = now or datetime.now(timezone.utc)
            plan.launched_at = started.strftime("%Y-%m-%dT%H:%M:%SZ")
            plan.deadline = (started + timedelta(minutes=plan.minutes)).isoformat()
            spec = auto.program_spec(compiled, plan)
            spent = auto.consumption(runtime_root, plan_id)
            envelope = (plan.model_cap - spent["models"]) + (plan.command_cap - spent["commands"])
            configured = run_invocation_limit(runtime_root)
            if spent["models"] + 1 > plan.model_cap or envelope > configured:
                # Jamais réduit en silence par le governor : refus lisible avant tout appel.
                raise AutonomousRefused("envelope_changed", f"enveloppe {envelope} pour une "
                                        f"limite configurée de {configured} (modèles "
                                        f"{spent['models']}/{plan.model_cap}) : prépare à "
                                        "nouveau")
            spec["invocation_budget"] = envelope
            if plan.performance:
                # Protocole et fichiers figés relus à la base : rien ne change après le
                # « oui » (ni le plan, ni les données, ni le seuil).
                from performance_command import check_launch

                check_launch(plan, workspace, runtime_root, recipes)
                already, broken = [], []
            else:
                # Les commandes des critères ne s'exécutent qu'après le « oui » qui les
                # a montrées, confinées : un critère déjà satisfait ne prouve rien.
                try:
                    baseline = checks.baseline_results(
                        runtime_root, preparation_root(plan_id), workspace,
                        plan.base_commit, plan.criteria)
                except BudgetRefused as error:
                    raise AutonomousRefused("insufficient_budget", f"critères non "
                                            f"exécutables sur la base : {error}") from None
                already = [name for name, value in baseline.items() if value == "passed"]
                broken = [name for name, value in baseline.items()
                          if value == "environment"]
            if already or broken:
                plan.state = auto.NOT_EVALUABLE
                plan.reasons = ([f"{name} : déjà satisfait sur la base, avant tout travail — "
                                 "ne prouve pas l'objectif" for name in already]
                                + [f"{name} : inexécutable sur la base (programme absent, "
                                   "confinement indisponible ou délai dépassé)"
                                   for name in broken])
                auto.save_plan(runtime_root, plan)
                raise AutonomousRefused("criteria_not_evaluable", "; ".join(plan.reasons))
            spent = auto.consumption(runtime_root, plan_id)
            spec["invocation_budget"] = (plan.model_cap - spent["models"]) \
                + (plan.command_cap - spent["commands"])
            coordinator = ProgramCoordinator(
                store, profiles=potato._active_profiles(), runtime_root=runtime_root,
                runner_backend=runner_backend or potato._admitted_runner(runtime_root),
                catalog=Catalog(potato.ROOT), progress=potato._program_progress)
            try:
                status = coordinator.start(spec, run_id=plan_id)
            finally:
                # Lancé dès que le run existe : il se reprend, il ne se relance pas.
                if store.connection.execute("SELECT 1 FROM runs WHERE id = ?",
                                            (plan_id,)).fetchone():
                    plan.state = auto.LAUNCHED
                    auto.save_plan(runtime_root, plan)
            potato._print_program_status(status, runtime_root=runtime_root)
            potato._show_final_report(coordinator, status, use_model=False)
    return status


def resume(run_id: str, runtime_root: Path, *, runner_backend: Any = None,
           probe: Callable[..., Any] | None = None, say: Callable[[str], None] = print) -> Any:
    """Reprise : contrôle de connexion compté dans le plafond, rien de terminé rejoué."""

    import potato
    from catalog import Catalog
    from governor import BudgetRefused
    import run_pause
    from autonomous_driver import MIN_CYCLE_SECONDS, remaining_seconds
    from model_probe import render_probe_results
    from models import AttemptState, RunState, TaskState
    from program import ProgramCoordinator, compute_frontier
    from store import SQLiteStore

    with SQLiteStore(runtime_root / "runtime.db") as store:
        run_record = store.get_run(run_id)
        contract = run_record.spec.get("autonomous")
        if not isinstance(contract, dict):
            raise AutonomousRefused("not_autonomous", f"{run_id[:8]} n'est pas un run autonome")
        selection = list(run_record.spec.get("model_selection") or [])
        with potato._selected_profiles(selection):
            profiles = potato._active_profiles()
            backend = runner_backend or potato._admitted_runner(runtime_root)
            coordinator = ProgramCoordinator(
                store, profiles=profiles, runtime_root=runtime_root, runner_backend=backend,
                catalog=Catalog(potato.ROOT), progress=potato._program_progress)
            frontier = compute_frontier(store, run_id)
            paused = run_pause.pause_state(store.list_events(run_id)) == run_pause.IN_PAUSE
            # Rien à reprendre (arrêt enregistré, approbation attendue) : aucun appel.
            pending = paused or frontier.runnable or frontier.running
            # Seul un rédacteur encore à jouer appellera un modèle : lui seul justifie un
            # contrôle de connexion, s'il reste du temps et du plafond pour les deux.
            # Sinon la reprise part sans appel : le rédacteur refusera de dépasser le
            # plafond et le cycle s'arrêtera avec sa vraie raison, sans bloquer le run.
            writes = [task for task in store.list_tasks(run_id)
                      if task.metadata.get("autonomous_cycle") is not None
                      and task.kind == "writer"
                      and task.state in {TaskState.PENDING, TaskState.RUNNING, TaskState.BLOCKED}
                      and (store.get_latest_attempt(task.id) is None
                           or store.get_latest_attempt(task.id).state is not AttemptState.FAILED)]
            spent = auto.consumption(runtime_root, run_id)
            needs_writer = (bool(writes)
                            and remaining_seconds(contract) >= MIN_CYCLE_SECONDS / 2
                            and spent["models"] + 2 <= int(contract["model_cap"]))
            if not pending or run_record.state in {RunState.CANCELLED, RunState.FINISHED}:
                status = coordinator.status(run_id)
            elif not needs_writer:
                status = coordinator.resume(run_id)
            else:
                writer = contract["writer"]["profile"]
                relief = (contract.get("relief_writer") or {}).get("profile")
                checked = [writer, *([relief] if relief else [])]
                try:
                    results = checks.governed_probes(runtime_root, run_id, checked, profiles,
                                              writers=checked, probe=probe)
                except BudgetRefused as error:
                    raise AutonomousRefused("insufficient_budget", str(error)) from None
                for line in render_probe_results(results):
                    say(line)
                if not all(item.ok for item in results):
                    raise AutonomousRefused("model_probe_failed", ", ".join(
                        item.profile_id for item in results if not item.ok)
                        + " n'a pas répondu correctement")
                status = coordinator.resume(run_id)
            potato._print_program_status(status, runtime_root=runtime_root)
            potato._show_final_report(coordinator, status, use_model=False)
    return status


def run_autonomous_command(arguments: list[str]) -> None:
    import potato
    from autonomous_view import plan_lines
    from final_report_render import terminal_safe

    parser = argparse.ArgumentParser(prog="polvito autonomous-run")
    actions = parser.add_subparsers(dest="action", required=True)
    prepare_parser = actions.add_parser("prepare", help="contrat proposé, rien d'écrit")
    prepare_parser.add_argument("objective")
    prepare_parser.add_argument("--workspace", default=".")
    prepare_parser.add_argument("--budget", type=int, required=True,
                                help="plafond d'invocations de modèles, contrôles compris")
    prepare_parser.add_argument("--cycles", type=int, default=auto.DEFAULT_CYCLES)
    prepare_parser.add_argument("--minutes", type=int, default=auto.DEFAULT_MINUTES)
    prepare_parser.add_argument("--plan-id", default=None)
    prepare_parser.add_argument("--expected-base")
    prepare_parser.add_argument("--quiet", action="store_true")
    prepare_parser.add_argument("--user-preferences",
                                help="préférences de présentation approuvées, figées dans le "
                                     "contrat (fichier JSON)")
    potato._add_pool_arguments(prepare_parser, "profils autorisés (voir `potato profiles`)")
    run_parser = actions.add_parser("run", help="lance un contrat préparé")
    run_parser.add_argument("--plan-id", required=True)
    resume_parser = actions.add_parser("resume", help="reprend un run autonome")
    resume_parser.add_argument("run_id")
    for item in (prepare_parser, run_parser, resume_parser):
        item.add_argument("--runtime-root")
    args = parser.parse_args(arguments)
    runtime_root = potato._runtime_root(args.runtime_root)
    runtime_root.mkdir(parents=True, exist_ok=True)
    try:
        if args.action == "prepare":
            plan = prepare(objective=args.objective, workspace=args.workspace,
                           runtime_root=runtime_root, models=args.models, budget=args.budget,
                           cycles=args.cycles, minutes=args.minutes,
                           plan_id=args.plan_id or str(uuid.uuid4()),
                           expected_base=args.expected_base,
                           preferences=potato._user_preferences_argument(
                               args.user_preferences))
            if not args.quiet:
                for line in plan_lines(plan, runtime_root):
                    print(terminal_safe(line))
            if plan.state != auto.PREPARED:
                raise SystemExit(4)
            print(f"Pour lancer : potato autonomous-run run --plan-id {plan.plan_id}")
        elif args.action == "run":
            status = run(auto.resolve_plan_id(runtime_root, args.plan_id), runtime_root)
            if (getattr(status, "outcome", None) or {}).get("result") != "approved":
                raise SystemExit(4)
        else:
            resume(auto.resolve_plan_id(runtime_root, args.run_id), runtime_root)
    except AutonomousRefused as error:
        print(terminal_safe(f"[potato] mode autonome refusé ({error.code}) : {error.detail}. "
                            "Rien n'a été écrit."))
        raise SystemExit(3) from None
