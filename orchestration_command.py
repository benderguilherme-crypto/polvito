"""`potato orchestrate prepare|run|resume|status|answer|guidance|cancel`.

prepare : contrat sans appel de modèle (objectifs, dépendances, projets, bases,
méthodes, profils, plafond global, parallélisme, décisions déjà nécessaires).
run : le programme `orchestrate` sous l'identifiant du contrat, une seule fois.
answer / guidance : seules commandes qui enregistrent une décision ou une consigne,
toujours venues de l'utilisateur ; jamais d'une sortie de modèle.
"""

from __future__ import annotations

import argparse
import time
import uuid
from pathlib import Path
from typing import Any, Sequence

import orchestration as orch
from orchestration import OrchestrationRefused

ABANDON = {orch.NO, "abandonner"}


def _coordinator(store: Any, runtime_root: Path, runner_backend: Any = None) -> Any:
    import potato
    from catalog import Catalog
    from program import ProgramCoordinator

    return ProgramCoordinator(
        store, profiles=potato._active_profiles(), runtime_root=runtime_root,
        runner_backend=runner_backend or potato._admitted_runner(runtime_root),
        catalog=Catalog(potato.ROOT), progress=potato._program_progress)


def prepare(*, objectives: Sequence[str], workspace: str | Path, runtime_root: Path,
            models: Any, cap: int, parallel: int, guidance: str = "",
            plan_id: str | None = None, max_duration: str | None = None) -> orch.Plan:
    import potato
    import preferences as prefs

    import orchestration_campaign as campaign

    drafts = [orch.parse_objective(line) for line in objectives]
    duration = campaign.parse_duration(max_duration) if max_duration else None
    try:
        pool, _ = potato._resolve_pool(models, interactive=False, label="orchestrate",
                                       maximum=potato._pool_limit(), stop=False)
    except potato.ModelChoiceRefused as error:
        raise OrchestrationRefused(error.code, error.detail) from None
    with potato._selected_profiles(pool):
        from model_selection import run_invocation_limit

        def preflight(objective: dict[str, Any]) -> dict[str, Any]:
            import session_methods

            return potato.preflight_method(
                session_methods.resolve(objective["method"]).command, objective["request"],
                workspace=objective["project"], runtime_root=runtime_root, models=pool,
                budget=objective["budget"], expected_base=objective["base_commit"],
                connections_apart=True)  # part « probes » allouée à part

        plan = orch.prepare(drafts, plan_id=plan_id or str(uuid.uuid4()),
                            workspace=workspace, pool=pool, cap=cap, parallel=parallel,
                            guidance=guidance, run_limit=run_invocation_limit(runtime_root),
                            preflight=preflight,
                            # Portée résolue depuis le projet de chaque objectif, avant
                            # tout clone : un projet sans préférence n'en reçoit aucune.
                            preferences_of=lambda project: prefs.snapshot_for(
                                runtime_root, project), max_duration_seconds=duration)
    plan.created_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    orch.save_plan(runtime_root, plan)
    return plan


def run(plan_id: str, runtime_root: Path, *, runner_backend: Any = None) -> Any:
    import orchestration_campaign as campaign
    import potato
    from store import SQLiteStore

    plan = orch.load_plan(runtime_root, plan_id)
    if plan.state != orch.PREPARED:
        raise OrchestrationRefused("plan_not_launchable",
                                   f"orchestration {plan_id[:8]} : état {plan.state}")
    with SQLiteStore(runtime_root / "runtime.db") as store:
        if store.connection.execute("SELECT 1 FROM runs WHERE id = ?", (plan_id,)).fetchone():
            raise OrchestrationRefused("already_launched", f"{plan_id[:8]} existe déjà : "
                                       f"reprends-la (potato orchestrate resume {plan_id})")
        # Le programme parent n'appelle aucun modèle : chaque enfant restreint ses profils.
        spec = orch.program_spec(plan)
        spec["invocation_budget"] = plan.cap
        # Échéance absolue fixée maintenant, enregistrée avec le programme.
        campaign.fix_deadline(spec)
        coordinator = _coordinator(store, runtime_root, runner_backend)
        try:
            status = coordinator.start(spec, run_id=plan_id)
        finally:
            if store.connection.execute("SELECT 1 FROM runs WHERE id = ?",
                                        (plan_id,)).fetchone():
                plan.state = orch.LAUNCHED
                orch.save_plan(runtime_root, plan)
    return status


def resume(plan_id: str, runtime_root: Path, *, runner_backend: Any = None) -> Any:
    """Une seule reprise à la fois (verrou d'exécutant) ; rien de terminé n'est relancé."""

    import run_pause
    from orchestration_driver import PAUSE_HOLD, release
    from store import SQLiteStore

    with SQLiteStore(runtime_root / "runtime.db") as store:
        run_record = store.get_run(plan_id)
        if not isinstance(run_record.spec.get("orchestration"), dict):
            raise OrchestrationRefused("not_orchestration", f"{plan_id[:8]} n'est pas une "
                                       "orchestration")
        if not run_pause.executing(runtime_root, plan_id):
            # Reprendre lève les attentes posées par une pause (enfants repris ensuite).
            release(store, plan_id, PAUSE_HOLD)
        return _coordinator(store, runtime_root, runner_backend).resume(plan_id)


def _dependents(spec: dict[str, Any], objective_id: str) -> list[str]:
    found, frontier = [], [objective_id]
    while frontier:
        current = frontier.pop()
        for item in spec["orchestration"]["objectives"]:
            if current in item["depends_on"] and item["id"] not in found:
                found.append(item["id"])
                frontier.append(item["id"])
    return found


def skip(store: Any, run: Any, objective_id: str, reason: str) -> list[str]:
    """Objectif non lancé (abandon, annulation) et ses dépendants : SKIPPED, tracé."""

    from models import TaskState
    from orchestration_driver import close_objective

    skipped = []
    for identifier in [objective_id, *_dependents(run.spec, objective_id)]:
        task = store.get_task_by_step(run.id, orch.TASK_PREFIX + identifier)
        if task.state in {TaskState.PENDING, TaskState.BLOCKED}:
            store.set_task_state(task.id, TaskState.SKIPPED)
            store.append_event(run.id, "task.skipped", {
                "task": orch.TASK_PREFIX + identifier, "reason": reason}, task_id=task.id)
            store.append_event(run.id, orch.SKIPPED_EVENT, {
                "objective": identifier, "reason": reason,
                "because_of": None if identifier == objective_id else objective_id},
                task_id=task.id)
            close_objective(store, run.id, identifier)  # part rendue au plafond
            skipped.append(identifier)
    return skipped


def answer(plan_id: str, runtime_root: Path, objective_id: str, choice: str) -> dict[str, Any]:
    """Réponse de l'utilisateur à la question ouverte d'un objectif ; rien d'autre."""

    from program import DECISION_RECORDED
    from store import SQLiteStore

    with SQLiteStore(runtime_root / "runtime.db") as store:
        run = store.get_run(plan_id)
        tasks, events = store.list_tasks(plan_id), store.list_events(plan_id)
        open_questions = [item for item in orch.questions(tasks, events)
                          if item.get("objective") == objective_id and "answer" not in item]
        if not open_questions:
            raise OrchestrationRefused("no_question", f"l'objectif {objective_id} n'attend "
                                       "aucune décision")
        question = open_questions[-1]
        options = question["options"]
        if choice not in options:
            raise OrchestrationRefused("invalid_choice", "réponses possibles : " + " ; ".join(
                f"« {key} » ({effect})" for key, effect in options.items()))
        store.append_event(plan_id, DECISION_RECORDED, {
            "question_id": question["question_id"], "objective": objective_id,
            "choice": choice, "by": "user"})
        skipped = skip(store, run, objective_id, f"decision:{choice}") \
            if choice in ABANDON else []
    return {"question": question["question"], "choice": choice, "effect": options[choice],
            "skipped": skipped}


def guidance(plan_id: str, runtime_root: Path, text: str) -> dict[str, Any]:
    """Nouvelle version des consignes ; dit quels objectifs la recevront."""

    from store import SQLiteStore

    text = " ".join(text.split())
    if not text:
        raise OrchestrationRefused("guidance_empty", "consigne vide")
    with SQLiteStore(runtime_root / "runtime.db") as store:
        run = store.get_run(plan_id)
        events = store.list_events(plan_id)
        store.append_event(plan_id, orch.GUIDANCE_EVENT, {"text": text, "by": "user"})
        version = len(orch.guidance_versions(run.spec, events)) + 1
        launched = {item["objective"] for event in events
                    if event.event_type == orch.LAUNCHED_EVENT for item in [event.payload]}
        skipped = {event.payload["objective"] for event in events
                   if event.event_type == orch.SKIPPED_EVENT}
        future = [item["id"] for item in run.spec["orchestration"]["objectives"]
                  if item["id"] not in launched and item["id"] not in skipped]
    return {"version": version, "future": future, "kept": sorted(launched)}


def cancel(plan_id: str, runtime_root: Path, objective_id: str | None = None) -> list[str]:
    """Annule l'orchestration (ou un objectif) ; chaque run enfant vivant est annulé par sa
    propre commande ; rien de terminé n'est défait."""

    import run_pause
    from orchestration_driver import _run_now
    from process_identity import stop_persisted_process_group
    from store import SQLiteStore

    with SQLiteStore(runtime_root / "runtime.db") as store:
        run = store.get_run(plan_id)
        events = store.list_events(plan_id)
        targets = [item["id"] for item in run.spec["orchestration"]["objectives"]
                   if objective_id in (None, item["id"])]
        if objective_id is None and not store.has_event(plan_id, "run.cancel_requested"):
            store.append_event(plan_id, "run.cancel_requested", {"by": "user"})
        done = []
        for identifier in targets:
            if orch.outcome(events, identifier):
                continue
            launched = orch.launches(events, identifier)
            if launched:
                child = launched[-1]["child_run_id"]
                exists = store.connection.execute("SELECT state FROM runs WHERE id = ?",
                                                  (child,)).fetchone()
                if exists and exists[0] not in {"finished", "cancelled"}:
                    _run_now(["cancel", child], runtime_root / "orchestrations" / plan_id
                             / "control.log", runtime_root)
                elif not exists and launched[-1].get("process"):
                    # Enfant encore sans run (contrôles de connexion) : arrêté directement.
                    stop_persisted_process_group(launched[-1]["process"])
            done.extend(skip(store, run, identifier, "cancelled_by_user"))
        executing = run_pause.executing(runtime_root, plan_id)
    if objective_id is None and not executing:
        with SQLiteStore(runtime_root / "runtime.db") as store:
            _coordinator(store, runtime_root).cancel(plan_id)
    return done


def background(plan_id: str, runtime_root: Path, action: str, show: Any) -> dict[str, Any]:
    """`run|resume --background` : même commande, processus détaché ; rien n'est lancé
    si le contrat n'est pas lançable ou si un exécutant vit déjà."""

    import orchestration_campaign as campaign

    if action == "run" and orch.load_plan(runtime_root, plan_id).state != orch.PREPARED:
        raise OrchestrationRefused("plan_not_launchable", f"orchestration {plan_id[:8]} "
                                   "déjà lancée ou refusée : reprends-la avec resume")
    record = campaign.launch_background(plan_id, runtime_root, action)
    show([f"Orchestration {plan_id[:8]} : `{action}` continue en arrière-plan (processus "
          f"{record['pid']}, journal {record['log']}). État : potato orchestrate status "
          f"{plan_id}"])
    return record


def run_orchestrate_command(arguments: list[str]) -> None:
    import potato
    from final_report_render import terminal_safe
    from orchestration_view import plan_lines, status_lines

    parser = argparse.ArgumentParser(prog="polvito orchestrate")
    actions = parser.add_subparsers(dest="action", required=True)
    prepare_parser = actions.add_parser("prepare", help="contrat, aucun appel de modèle")
    prepare_parser.add_argument("--objective", action="append", required=True,
                                help='"[--after 1] [--project P] [--decision \\"Q ?\\"] '
                                     '[--pr owner/repo#N] /méthode demande"')
    prepare_parser.add_argument("--workspace", default=".")
    prepare_parser.add_argument("--budget", type=int, required=True,
                                help="plafond global d'invocations, contrôles compris")
    prepare_parser.add_argument("--parallel", type=int, default=2)
    prepare_parser.add_argument("--guidance", default="")
    prepare_parser.add_argument("--max-duration", help="durée maximale (90m, 6h, 2h30m) ; "
                                "l'échéance est fixée au lancement")
    prepare_parser.add_argument("--plan-id")
    prepare_parser.add_argument("--quiet", action="store_true")
    potato._add_pool_arguments(prepare_parser, "profils autorisés (voir `potato profiles`)")
    for name in ("run", "resume", "status"):
        actions.add_parser(name).add_argument("plan_id")
    for name in ("run", "resume"):
        actions.choices[name].add_argument("--background", action="store_true",
                                           help="processus détaché ; suivre avec status")
    answer_parser = actions.add_parser("answer")
    answer_parser.add_argument("plan_id")
    answer_parser.add_argument("objective")
    answer_parser.add_argument("choice")
    guidance_parser = actions.add_parser("guidance")
    guidance_parser.add_argument("plan_id")
    guidance_parser.add_argument("text")
    cancel_parser = actions.add_parser("cancel")
    cancel_parser.add_argument("plan_id")
    cancel_parser.add_argument("--objective")
    for sub in actions.choices.values():
        sub.add_argument("--runtime-root")
    args = parser.parse_args(arguments)
    runtime_root = potato._runtime_root(args.runtime_root)
    runtime_root.mkdir(parents=True, exist_ok=True)

    def show(lines: list[str]) -> None:
        for line in lines:
            print(terminal_safe(line), flush=True)

    try:
        if args.action == "prepare":
            plan = prepare(objectives=args.objective, workspace=args.workspace,
                           runtime_root=runtime_root, models=args.models, cap=args.budget,
                           parallel=args.parallel, guidance=args.guidance,
                           plan_id=args.plan_id, max_duration=args.max_duration)
            if not args.quiet:
                show(plan_lines(plan))
            if plan.state != orch.PREPARED:
                raise SystemExit(4)
            return
        if args.action == "answer":
            result = answer(args.plan_id, runtime_root, args.objective, args.choice)
            show([f"Décision enregistrée pour l'objectif {args.objective} : « {result['choice']} "
                  f"» — {result['effect']}."]
                 + ([f"Non lancés : objectif(s) {', '.join(result['skipped'])}."]
                    if result["skipped"] else []))
            return
        if args.action == "guidance":
            result = guidance(args.plan_id, runtime_root, args.text)
            show([f"Consignes v{result['version']} enregistrées. La recevront : "
                  f"{', '.join(result['future']) or 'aucun objectif restant'}. Gardent leur "
                  f"version : {', '.join(result['kept']) or 'aucun'} (déjà lancés)."])
            return
        if args.action == "cancel":
            skipped = cancel(args.plan_id, runtime_root, args.objective)
            show([f"Annulation demandée ; non lancés : {', '.join(skipped) or 'aucun'}."])
        elif getattr(args, "background", False):
            background(args.plan_id, runtime_root, args.action, show)
            return
        elif args.action == "run":
            run(args.plan_id, runtime_root)
        elif args.action == "resume":
            resume(args.plan_id, runtime_root)
        show(status_lines(runtime_root, args.plan_id))
    except OrchestrationRefused as error:
        print(terminal_safe(f"[potato] orchestration refusée ({error.code}) : {error.detail}. "
                            "Rien n'a été lancé."), flush=True)
        raise SystemExit(3) from None
