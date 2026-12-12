"""`potato validate-plan check <plan> | review --budget N … | show <rapport>`."""

from __future__ import annotations

import argparse
import uuid
from pathlib import Path

import plan_review as review


def run_validate_plan_command(arguments: list[str]) -> None:
    import potato
    from final_report_render import terminal_safe

    parser = argparse.ArgumentParser(prog="polvito validate-plan")
    actions = parser.add_subparsers(dest="action", required=True)
    check = actions.add_parser("check", help="plan enregistré par Polvito : contrôle "
                                             "préalable réel, aucun modèle")
    check.add_argument("plan")
    free = actions.add_parser("review", help="plan libre : contrôles + 1 examen par modèle")
    free.add_argument("--budget", type=int, required=True)
    free.add_argument("--objective", default="")
    source = free.add_mutually_exclusive_group(required=True)
    source.add_argument("--file")
    source.add_argument("--text")
    free.add_argument("--workspace", default=".")
    free.add_argument("--report-id")
    free.add_argument("--quiet", action="store_true")
    potato._add_pool_arguments(free, "profils autorisés (voir `potato profiles`)")
    show = actions.add_parser("show", help="relit un rapport enregistré, aucun modèle")
    show.add_argument("report")
    for item in (check, free, show):
        item.add_argument("--runtime-root")
    args = parser.parse_args(arguments)
    runtime_root = potato._runtime_root(args.runtime_root)
    runtime_root.mkdir(parents=True, exist_ok=True)
    try:
        if args.action == "check":
            report = review.check_saved(runtime_root, args.plan)
            report["id"] = str(uuid.uuid4())
            review.save_report(runtime_root, report)
        elif args.action == "review":
            workspace = Path(args.workspace).resolve()
            if args.file:
                path = (workspace / args.file).resolve()
                if workspace not in path.parents or not path.is_file():
                    raise review.PlanReviewRefused("plan_file", "fichier de plan absent ou "
                                                   "hors du projet")
                text = path.read_text(encoding="utf-8", errors="replace")
            else:
                text = args.text
            report = review.review_free(
                text=text, objective=args.objective, workspace=workspace,
                runtime_root=runtime_root, models=args.models, budget=args.budget,
                report_id=args.report_id or str(uuid.uuid4()))
            if args.quiet:
                return
        else:
            report = review.load_report(runtime_root, args.report)
        for line in review.lines(report):
            print(terminal_safe(line))
    except review.PlanReviewRefused as error:
        print(terminal_safe(f"[potato] vérification de plan refusée ({error.code}) : "
                            f"{error.detail}. Rien n'a été appelé ni exécuté."))
        raise SystemExit(3) from None
