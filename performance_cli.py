"""`potato perf …` : mesurer (benchmark), comprendre (issue), améliorer (hillclimb).

benchmark et issue n'écrivent jamais dans le dépôt ; hillclimb écrit seulement dans
des clones isolés, et son résultat ne touche le dépôt que par `potato apply`.
Codes de sortie : 0 fait, 3 refusé avant toute dépense, 4 terminé sans résultat livrable.
"""

from __future__ import annotations

import argparse
import uuid

HELP = """sous-commandes :
  benchmark   MESURE SEULEMENT : protocole déclaré (ou --protocol-from), référence et
              variantes existantes (--compare), contrôles fonctionnels ; aucun modèle
  issue       LECTURE SEULE : prepare = 1 contrôle de connexion + 1 analyse ; measure =
              mesure de la base avec le protocole affiché, après ton accord
  hillclimb   PEUT ÉCRIRE (clones isolés) : prepare | run | resume ; application au
              dépôt par `potato apply`, confirmée à part"""


def run_perf_command(arguments: list[str]) -> None:
    import potato
    import autonomous as auto
    import autonomous_command
    import performance_command as perf
    import performance_view as view
    from autonomous import AutonomousRefused
    from final_report_render import terminal_safe

    parser = argparse.ArgumentParser(prog="polvito perf", epilog=HELP,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    kinds = parser.add_subparsers(dest="kind", required=True)
    bench = kinds.add_parser("benchmark", help="mesure seulement, rien n'est écrit")
    bench.add_argument("--workspace", default=".")
    bench.add_argument("--compare", action="append", default=[],
                       help="commit ou branche existante à comparer (répétable)")
    bench.add_argument("--protocol-from", help="protocole d'un /perf-issue accepté")
    bench.add_argument("--report-id")
    bench.add_argument("--expected-base")
    issue = kinds.add_parser("issue", help="diagnostic en lecture seule")
    issue_actions = issue.add_subparsers(dest="action", required=True)
    issue_prepare = issue_actions.add_parser("prepare")
    issue_prepare.add_argument("symptom")
    issue_prepare.add_argument("--workspace", default=".")
    issue_prepare.add_argument("--budget", type=int, required=True)
    issue_prepare.add_argument("--report-id")
    issue_prepare.add_argument("--expected-base")
    issue_prepare.add_argument("--user-preferences")
    potato._add_pool_arguments(issue_prepare, "profils autorisés (voir `potato profiles`)")
    issue_measure = issue_actions.add_parser("measure")
    issue_measure.add_argument("--report-id", required=True)
    climb = kinds.add_parser("hillclimb", help="améliorations bornées, vérifiées, mesurées")
    climb_actions = climb.add_subparsers(dest="action", required=True)
    climb_prepare = climb_actions.add_parser("prepare")
    climb_prepare.add_argument("objective")
    climb_prepare.add_argument("--workspace", default=".")
    climb_prepare.add_argument("--budget", type=int, required=True,
                               help="plafond d'invocations de modèles, contrôles compris")
    climb_prepare.add_argument("--cycles", type=int, default=2)
    climb_prepare.add_argument("--minutes", type=int, default=auto.DEFAULT_MINUTES)
    climb_prepare.add_argument("--protocol-from")
    climb_prepare.add_argument("--plan-id")
    climb_prepare.add_argument("--expected-base")
    climb_prepare.add_argument("--user-preferences")
    climb_prepare.add_argument("--quiet", action="store_true")
    potato._add_pool_arguments(climb_prepare, "profils autorisés (voir `potato profiles`)")
    climb_run = climb_actions.add_parser("run")
    climb_run.add_argument("--plan-id", required=True)
    climb_resume = climb_actions.add_parser("resume")
    climb_resume.add_argument("run_id")
    for item in (bench, issue_prepare, issue_measure, climb_prepare, climb_run, climb_resume):
        item.add_argument("--runtime-root")
        item.add_argument("--quiet-report", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(arguments)
    runtime_root = potato._runtime_root(args.runtime_root)
    runtime_root.mkdir(parents=True, exist_ok=True)

    def show(lines: list[str]) -> None:
        if not args.quiet_report:
            for line in lines:
                print(terminal_safe(line))

    try:
        if args.kind == "benchmark":
            report = perf.benchmark(workspace=args.workspace, runtime_root=runtime_root,
                                    compare=args.compare,
                                    report_id=args.report_id or str(uuid.uuid4()),
                                    expected_base=args.expected_base,
                                    protocol_from=args.protocol_from)
            show(view.benchmark_lines(report))
        elif args.kind == "issue" and args.action == "prepare":
            report = perf.prepare_issue(
                symptom=args.symptom, workspace=args.workspace, runtime_root=runtime_root,
                models=args.models, budget=args.budget,
                report_id=args.report_id or str(uuid.uuid4()),
                expected_base=args.expected_base,
                preferences=potato._user_preferences_argument(args.user_preferences))
            show(view.issue_lines(report))
            if report.get("state") != "analysed":
                raise SystemExit(4)
        elif args.kind == "issue":
            show(view.issue_lines(perf.measure_issue(report_id=args.report_id,
                                                     runtime_root=runtime_root)))
        elif args.action == "prepare":
            plan = perf.prepare_hillclimb(
                objective=args.objective, workspace=args.workspace, runtime_root=runtime_root,
                models=args.models, budget=args.budget, cycles=args.cycles,
                minutes=args.minutes, plan_id=args.plan_id or str(uuid.uuid4()),
                expected_base=args.expected_base, protocol_from=args.protocol_from,
                preferences=potato._user_preferences_argument(args.user_preferences))
            if not args.quiet:
                show(view.plan_lines(plan, runtime_root))
            if plan.state != auto.PREPARED:
                raise SystemExit(4)
        elif args.action == "run":
            status = autonomous_command.run(args.plan_id, runtime_root)
            if (getattr(status, "outcome", None) or {}).get("result") != "approved":
                raise SystemExit(4)
        else:
            autonomous_command.resume(args.run_id, runtime_root)
    except AutonomousRefused as error:
        print(terminal_safe(f"[potato] perf refusé ({error.code}) : {error.detail}. "
                            "Rien n'a été écrit."))
        raise SystemExit(3) from None
