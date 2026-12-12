"""`potato arena-implementations prepare|run|resume` (`/arena --implementations N`).

prepare : contrôles hors ligne (dépôt propre, vérification déclarée, rédacteurs
qualifiés, budget et enveloppe du governor tenables) AVANT tout appel, puis un
contrôle de connexion par profil employé, réservé sous `<plan>:preparation` et
compté dans le plafond. Aucun appel de préparation : l'objectif et les critères de
comparaison sont figés tels qu'affichés.

run / resume : ceux du mode autonome (autonomous_command), sur le même contrat :
base et vérification recontrôlées (confirmation périmée = refus), rien de terminé
rejoué, application au dépôt toujours séparée (`potato apply`, puis /commit).
"""

from __future__ import annotations

import argparse
import time
import uuid
from pathlib import Path
from typing import Any, Callable

import autonomous as auto
import autonomous_checks as checks
import implementations as impl
from autonomous import AutonomousRefused


def prepare(*, objective: str, workspace: str | Path, runtime_root: Path, models: Any,
            budget: int, count: int = 2, minutes: int = auto.DEFAULT_MINUTES,
            plan_id: str, expected_base: str | None = None,
            probe: Callable[..., Any] | None = None, say: Callable[[str], None] = print,
            preferences: dict[str, Any] | None = None) -> auto.Plan:
    import potato
    import parallel_write as pw
    from autonomous_command import (_check_workspace, _verification, compile_spec,
                                    preparation_root)
    from governor import BudgetRefused
    from model_probe import render_probe_results
    from model_selection import run_invocation_limit
    from parallel_write_command import _planner_profile, _pool_limits, _run_concurrency

    workspace = Path(workspace).resolve()
    auto.plan_path(runtime_root, plan_id)
    if not 2 <= count <= impl.MAX_IMPLEMENTATIONS:
        raise AutonomousRefused("invalid_count", "--implementations attend 2 à "
                                f"{impl.MAX_IMPLEMENTATIONS} variantes")
    if budget < 1 or not 1 <= minutes <= auto.MAX_MINUTES:
        raise AutonomousRefused("invalid_budget", "--budget ≥ 1 et --minutes de 1 à "
                                f"{auto.MAX_MINUTES} attendus")
    head = _check_workspace(workspace, expected_base)
    try:
        pool, _ = potato._resolve_pool(models, interactive=False, label="arena",
                                       maximum=potato._pool_limit(), stop=False)
    except potato.ModelChoiceRefused as error:
        raise AutonomousRefused(error.code, error.detail) from None
    with potato._selected_profiles(pool):
        profiles = potato._active_profiles()
        qualified = pw.writer_profiles(pool, profiles)
        if not qualified:
            raise AutonomousRefused("no_qualified_writer", "aucun profil du pool n'est "
                                    "qualifié pour écrire (" + ", ".join(pool) + ")")
        writers = [qualified[index % len(qualified)] for index in range(count)]
        readers = [item for item in pool if item not in qualified] or list(pool)
        judge = _planner_profile(readers, profiles) or _planner_profile(pool, profiles)
        if judge is None:
            raise AutonomousRefused("no_judge", "aucun profil du pool ne peut juger "
                                    "(lecture + sortie structurée validées)")
        verification = _verification(workspace, head, objective)
        recipes = [dict(item) for item in verification["recipes"]]
        checked = list(dict.fromkeys([*writers, judge]))
        envelope = impl.needs(count=count, recipes=len(recipes), probes=len(checked))
        if budget < envelope["models"]:
            raise AutonomousRefused(
                "insufficient_budget", f"plafond de {budget} invocations de modèles : il en "
                f"faut {envelope['models']} ({len(checked)} contrôle(s) de connexion, "
                f"{count} rédacteurs, 1 juge) — rien n'a été appelé")
        configured = run_invocation_limit(runtime_root)
        if budget - len(checked) + envelope["command_cap"] > configured:
            raise AutonomousRefused(
                "envelope_too_large", f"enveloppe du run ({budget - len(checked)} modèles + "
                f"{envelope['command_cap']} commandes) au-delà de la limite configurée du "
                f"governor ({configured}) — rien n'a été appelé")
        _, problem = pw.capacity(writers, profiles,
                                 pool_limits=_pool_limits(potato._active_registry()),
                                 run_concurrency=_run_concurrency(runtime_root))
        plan = auto.Plan(
            plan_id=plan_id, objective=objective, workspace=str(workspace), base_commit=head,
            pool=list(pool), model_cap=int(budget), cycles=count, minutes=int(minutes),
            writer={"profile": writers[0], "model": profiles[writers[0]].get("model")},
            preparer={"profile": judge, "model": profiles[judge].get("model")},
            recipes=[{"id": item["id"], "command": list(item["command"]),
                      "required": item.get("required", True)} for item in recipes],
            change_scope=list(verification["change_scope"]),
            protected_paths=list(verification["protected_paths"]),
            command_cap=envelope["command_cap"],
            created_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            preferences=preferences,
            implementations={
                "count": count, "writers": writers,
                "writer_models": [profiles[item].get("model") for item in writers],
                "judge": {"profile": judge, "model": profiles[judge].get("model")},
                "criteria": [dict(item) for item in impl.CRITERIA],
                "parallel": 1 if problem else count,
                "parallel_limit": problem or "",
                "corrections": 0, "needs": envelope})
        prep = preparation_root(plan_id)
        potato._admitted_runner(runtime_root).admit_run(prep, [],
                                                        invocation_limit=len(checked))
        try:
            results = checks.governed_probes(runtime_root, prep, checked, profiles,
                                             writers=sorted(set(writers)), probe=probe)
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
        else:
            plan.contracts_digest = auto.contracts_digest(
                compile_spec(plan, [], recipes, verification))
            plan.state = auto.PREPARED
        auto.save_plan(runtime_root, plan)
        return plan


def run_implementations_command(arguments: list[str]) -> None:
    import potato
    from autonomous_command import resume, run
    from final_report_render import terminal_safe
    from implementations_view import plan_lines

    parser = argparse.ArgumentParser(prog="polvito arena-implementations")
    actions = parser.add_subparsers(dest="action", required=True)
    prepare_parser = actions.add_parser("prepare", help="contrat affiché, rien d'écrit")
    prepare_parser.add_argument("objective")
    prepare_parser.add_argument("--workspace", default=".")
    prepare_parser.add_argument("--budget", type=int, required=True,
                                help="plafond d'invocations de modèles, contrôles compris")
    prepare_parser.add_argument("--implementations", type=int, default=2)
    prepare_parser.add_argument("--minutes", type=int, default=auto.DEFAULT_MINUTES)
    prepare_parser.add_argument("--plan-id", default=None)
    prepare_parser.add_argument("--expected-base")
    prepare_parser.add_argument("--quiet", action="store_true")
    prepare_parser.add_argument("--user-preferences")
    potato._add_pool_arguments(prepare_parser, "profils autorisés (voir `potato profiles`)")
    run_parser = actions.add_parser("run", help="lance un contrat préparé")
    run_parser.add_argument("--plan-id", required=True)
    resume_parser = actions.add_parser("resume", help="reprend sans rien rejouer")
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
                           count=args.implementations, minutes=args.minutes,
                           plan_id=args.plan_id or str(uuid.uuid4()),
                           expected_base=args.expected_base,
                           preferences=potato._user_preferences_argument(
                               args.user_preferences))
            if not args.quiet:
                for line in plan_lines(plan, runtime_root):
                    print(terminal_safe(line))
            if plan.state != auto.PREPARED:
                raise SystemExit(4)
        elif args.action == "run":
            status = run(args.plan_id, runtime_root)
            if (getattr(status, "outcome", None) or {}).get("result") != "approved":
                raise SystemExit(4)
        else:
            resume(args.run_id, runtime_root)
    except AutonomousRefused as error:
        print(terminal_safe(f"[potato] implémentations concurrentes refusées ({error.code}) : "
                            f"{error.detail}. Rien n'a été écrit."))
        raise SystemExit(3) from None
