"""`potato swarm-write prepare|run` : écriture parallèle par plusieurs rédacteurs.

prepare : contrôles hors ligne (dépôt propre, vérification déclarée, rédacteurs
qualifiés, simultanéité possible, budget suffisant), contrôle de connexion des
profils employés, puis UN appel readonly qui propose le découpage. Cet appel
est réservé dans le governor sous l'identifiant du futur run, admis d'emblée
avec le plafond demandé : la préparation est comptée dans le même budget que
la rédaction, les vérifications et les réparations. Le plan est écrit dans le
runtime ; rien n'est écrit dans le dépôt.

run : relit le plan, recontrôle la base et la vérification, puis confie le
programme compilé (parallel_write.program_spec) au ProgramCoordinator, sous ce
même identifiant. Livraison, rapport et sortie : ceux des méthodes d'écriture.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Callable

import parallel_write as pw
from parallel_write import ParallelWriteRefused

PLANNER_TIMEOUT_SECONDS = 300
MAX_LISTED_FILES = 400


def _git(workspace: Path, *arguments: str) -> str:
    return subprocess.run(["git", "-C", str(workspace), *arguments], check=True,
                          capture_output=True, text=True).stdout


def _check_workspace(workspace: Path, expected_base: str | None) -> str:
    try:
        head = _git(workspace, "rev-parse", "HEAD").strip()
        dirty = [line for line in _git(workspace, "status", "--porcelain",
                                       "--untracked-files=no").splitlines() if line.strip()]
    except (OSError, subprocess.CalledProcessError) as error:
        raise ParallelWriteRefused("not_a_git_workspace",
                                   "ce workspace n'est pas un dépôt git") from error
    if expected_base and head != expected_base:
        raise ParallelWriteRefused("base_changed", f"HEAD ({head[:12]}) n'est plus la base "
                                   f"contrôlée ({expected_base[:12]})")
    if dirty:
        raise ParallelWriteRefused("dirty_workspace", "le dépôt a des modifications non "
                                   "commitées : Polvito part toujours d'un commit propre")
    return head


def base_program(objective: str, workspace: Path, base_commit: str,
                 first_writer: str | None) -> dict[str, Any]:
    """Programme `feature` (solo) compilé comme pour /feature : mêmes recettes,
    même périmètre déclaré, mêmes contrats de preuve."""

    import potato
    from catalog import Catalog
    from methodology import MethodologyCatalog
    from playbooks import compile as compile_methodology
    from supermode import SuperMode

    methodology_catalog = MethodologyCatalog(potato.ROOT)
    decision = SuperMode(methodology_catalog).plan(
        objective, explicit_methodology="feature", selection_source="explicit")
    if decision.state != "ready" or decision.selected_methodology != "feature":
        raise ParallelWriteRefused("methodology_not_ready",
                                   f"décision de méthode non exécutable ({decision.state})")
    verification = potato._writer_verification(workspace, base_commit, None, "feature",
                                                objective=objective)
    if verification.get("code") not in (None, "official_verification_absent"):
        raise ParallelWriteRefused(verification["code"], verification["detail"])
    if verification.get("status") == "refused":
        raise ParallelWriteRefused("official_verification_absent",
                                   f"aucune vérification officielle déclarée "
                                   f"({potato.PROJECT_VERIFICATION_PATH})")
    return compile_methodology(
        "feature", catalog=Catalog(potato.ROOT), methodology_catalog=methodology_catalog,
        decision_plan=decision.as_dict(), request=objective,
        repository_path=str(workspace), base_commit=base_commit,
        recipes=verification["recipes"], change_scope=verification["change_scope"],
        protected_paths=verification["protected_paths"],
        verification_source=verification["source"], profile_id=first_writer,
        selection_source=decision.selection_source,
    ).program_spec


def _recipes(spec: dict[str, Any]) -> list[dict[str, Any]]:
    verify = next(task for task in spec["tasks"] if task.get("id") == pw.VERIFY_TASK)
    return [dict(item) for item in verify.get("recipes", [])]


def _planner_profile(pool: list[str], profiles: dict[str, Any]) -> str | None:
    eligible = [item for item in pool if item in profiles
                and (profiles[item].get("options") or {}).get("available", True)
                and all((profiles[item].get("capabilities") or {}).get(name) == "validated"
                        for name in ("read_workspace", "structured_output"))]
    if not eligible:
        return None
    return max(eligible, key=lambda item: (
        float(((profiles[item].get("options") or {}).get("qualifications") or {})
              .get("planning", 0)), -pool.index(item)))


def _pool_limits(registry: Any) -> Callable[[str], dict[str, Any]]:
    def limits(profile_id: str) -> dict[str, Any]:
        if registry is None or profile_id not in registry.profiles:
            return {}
        binding = registry.bindings[registry.profiles[profile_id].access_binding_id]
        return {pool_id: dict(registry.pools[pool_id].limits) for pool_id in binding.pool_ids}
    return limits


def _run_concurrency(runtime_root: Path) -> int | None:
    from governor import DEFAULT_LIMITS

    path = runtime_root / "governor.json"
    config = json.loads(path.read_text()) if path.exists() else DEFAULT_LIMITS
    value = (config.get("run") or {}).get("concurrency")
    return int(value) if value is not None else None


def planner_prompt(objective: str, files: list[str], spec: dict[str, Any],
                   maximum: int) -> str:
    return json.dumps({
        "role": ("Potato parallel-write planner. Propose only; the core validates "
                 "everything and assigns the writers."),
        "objective": objective,
        "repository_files_at_base": files[:MAX_LISTED_FILES],
        "declared_change_scope": spec.get("change_scope", ["**"]),
        "protected_paths": spec.get("protected_paths", []),
        "official_verification_recipes": [
            {"id": item["id"], "command": item["command"]} for item in _recipes(spec)],
        "maximum_units": maximum,
        "output_contract": {
            "parallel": "boolean",
            "reason": "short string",
            "units": [{
                "id": "lowercase slug (a-z, 0-9, -)",
                "objective": "self-contained objective for ONE writer",
                "paths": "exact repository-relative files this writer alone creates or modifies",
            }],
        },
        "rules": (
            "Split the objective only into units that independent writers can write at "
            "the same time, each in its own clone, without seeing the others' work. Every "
            "file belongs to exactly one unit; put each unit's tests in its own paths. "
            "If fewer than 2 independent units exist, return parallel=false and explain. "
            "Do not write code. Return one JSON object only."),
    }, ensure_ascii=False)


def _call_planner(profile: dict[str, Any], workspace: Path, runtime_root: Path,
                  prompt: str, admission: dict[str, Any], *,
                  runner_backend: Any = None) -> dict[str, Any]:
    import potato
    from planner import RunnerPlanner

    planner = RunnerPlanner(profile, workspace, runtime_root / "planner-logs",
                            runner_backend=runner_backend
                            or potato._admitted_runner(runtime_root),
                            timeout_seconds=PLANNER_TIMEOUT_SECONDS)
    return planner.complete(prompt, admission=admission)


def prepare(*, objective: str, workspace: str | Path, runtime_root: Path, models: Any,
            budget: int, plan_id: str, expected_base: str | None = None,
            call: Callable[..., dict[str, Any]] | None = None,
            probe: Callable[..., Any] | None = None,
            say: Callable[[str], None] = print, runner_backend: Any = None,
            preferences: dict[str, Any] | None = None) -> pw.Plan:
    import potato
    from model_probe import probe_profile, probe_profiles, render_probe_results
    from model_selection import run_invocation_limit

    workspace = Path(workspace).resolve()
    pw.plan_path(runtime_root, plan_id)  # identifiant validé avant toute action
    if budget < 1:
        raise ParallelWriteRefused("invalid_budget", "--budget attend un entier ≥ 1")
    head = _check_workspace(workspace, expected_base)
    pool, _ = potato._resolve_pool(models, interactive=False, label="swarm --write",
                                   maximum=potato._pool_limit(), stop=False)
    with potato._selected_profiles(pool):
        profiles = potato._active_profiles()
        writers, writer_selection = pw.rank_writers(pool, profiles, **potato._engine_inputs())
        if not writers:
            raise ParallelWriteRefused(
                "no_qualified_writer",
                "aucun profil du pool n'est qualifié pour écrire (" + ", ".join(pool)
                + ") : seul un profil aux capacités d'écriture validées peut être rédacteur")
        spec = base_program(objective, workspace, head, writers[0])
        recipes = _recipes(spec)
        pairs = pw.assign_writers([pw.Unit("a", "", ()), pw.Unit("b", "", ())], writers)
        limits_of = _pool_limits(potato._active_registry())
        concurrency = _run_concurrency(runtime_root)
        _, problem = pw.capacity([item.writer for item in pairs], profiles,
                                 pool_limits=limits_of, run_concurrency=concurrency)
        if problem:
            raise ParallelWriteRefused(
                "not_simultaneous", "deux rédacteurs ne pourraient pas écrire en même temps ("
                + problem + ") : Polvito ne présente pas une exécution séquentielle comme "
                "du parallélisme")
        maximum = 2
        for size in range(pw.MAX_UNITS, 2, -1):
            trial = pw.assign_writers([pw.Unit(str(index), "", ()) for index in range(size)],
                                      writers)
            if pw.capacity([item.writer for item in trial], profiles, pool_limits=limits_of,
                           run_concurrency=concurrency)[1] is None:
                maximum = size
                break
        planner_id = _planner_profile(pool, profiles)
        if planner_id is None:
            raise ParallelWriteRefused("no_planner", "aucun profil du pool ne peut préparer "
                                       "le découpage (lecture + sortie structurée validées)")
        checked = list(dict.fromkeys([planner_id, *writers]))
        # Les contrôles de connexion partent avant le run : déduits du plafond, jamais en sus.
        cap = min(budget, run_invocation_limit(runtime_root)) - len(checked)
        minimum = pw.needs(2, recipes)["minimum"]
        if cap < minimum:
            raise ParallelWriteRefused(
                "insufficient_budget",
                f"plafond effectif {cap} après {len(checked)} contrôle(s) de connexion : il "
                f"faut au moins {minimum + len(checked)} invocations ({len(checked)} "
                f"connexion(s), 1 préparation, 2 rédacteurs, {len(recipes)} commande(s) de "
                "vérification)")
        results = probe_profiles(checked, profiles, probe=probe or probe_profile,
                                 writers=writers)
        for line in render_probe_results(results):
            say(line)
        failed = [item.profile_id for item in results if not item.ok]
        if failed:
            raise ParallelWriteRefused("model_probe_failed", ", ".join(failed)
                                       + " n'a/n'ont pas répondu correctement")
        plan = pw.Plan(
            plan_id=plan_id, objective=objective, workspace=str(workspace), base_commit=head,
            budget=cap, pool=list(pool), state=pw.INVALID, preferences=preferences,
            planner={"profile": planner_id, "model": profiles[planner_id].get("model")},
            recipes=[{"id": item["id"], "required": item.get("required", True)}
                     for item in recipes],
            contracts_digest=pw.contracts_digest(spec),
            probes=[{"profile": item.profile_id, "ok": item.ok} for item in results],
            created_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            writer_selection=writer_selection,
        )
        # Le futur run est admis maintenant : la préparation est sa première dépense.
        potato._admitted_runner(runtime_root).admit_run(
            plan_id, spec.get("evidence_contracts", []), invocation_limit=cap)
        files = [line for line in _git(workspace, "ls-tree", "-r", "--name-only", head)
                 .splitlines() if line]
        prompt = planner_prompt(objective, files, spec, maximum)
        admission = {"scope": "run", "root_run_id": plan_id, "run_id": plan_id,
                     "anchor_kind": "planning", "anchor_id": plan_id,
                     "phase": "preparation", "role": "planner", "class": "planning",
                     "evidence_contracts": spec.get("evidence_contracts", [])}
        try:
            if call is None:
                proposal = _call_planner(profiles[planner_id], workspace, runtime_root,
                                         prompt, admission, runner_backend=runner_backend)
            else:
                proposal = call(profiles[planner_id], workspace, runtime_root, prompt,
                                admission)
        except Exception as error:  # noqa: BLE001 — l'échec est un état du plan
            plan.reasons = [f"préparation impossible : {type(error).__name__} : {error}"]
            pw.save_plan(runtime_root, plan)
            return plan
        state, units, reasons = pw.validate_proposal(
            proposal, change_scope=spec.get("change_scope", ["**"]),
            protected_paths=spec.get("protected_paths", []))
        plan.state, plan.reasons = state, reasons
        if state == "parallel":
            units = pw.assign_writers(units, writers)
            limits, problem = pw.capacity([item.writer for item in units], profiles,
                                          pool_limits=limits_of, run_concurrency=concurrency)
            plan.units = [{"id": item.id, "objective": item.objective,
                           "paths": list(item.paths), "writer": item.writer,
                           "model": profiles[item.writer].get("model")} for item in units]
            plan.needs = pw.needs(len(units), recipes)
            plan.capacity = {"simultaneous": len(units), "limits": limits}
            plan.state = pw.PREPARED
            if problem:
                plan.state, plan.reasons = pw.REFUSED, [
                    f"écritures non simultanées : {problem}"]
            elif plan.needs["minimum"] > cap:
                plan.state, plan.reasons = pw.REFUSED, [
                    f"budget insuffisant : {plan.needs['minimum']} invocations nécessaires, "
                    f"plafond {cap}"]
        pw.save_plan(runtime_root, plan)
        return plan


def run(plan_id: str, runtime_root: Path, *, runner_backend: Any = None) -> Any:
    import potato
    from catalog import Catalog
    from program import ProgramCoordinator
    from store import SQLiteStore

    plan = pw.load_plan(runtime_root, plan_id)
    if plan.state not in {pw.PREPARED, pw.LAUNCHED}:
        raise ParallelWriteRefused("plan_not_launchable",
                                   f"plan {plan_id[:8]} : état {plan.state}, rien à lancer")
    database = runtime_root / "runtime.db"
    with SQLiteStore(database) as store:
        if store.connection.execute("SELECT 1 FROM runs WHERE id = ?",
                                    (plan_id,)).fetchone():
            raise ParallelWriteRefused(
                "already_launched", f"le run {plan_id[:8]} existe déjà : reprends-le "
                f"(potato resume {plan_id}) ; aucune contribution n'est relancée")
        workspace = Path(plan.workspace)
        _check_workspace(workspace, plan.base_commit)
        with potato._selected_profiles(plan.selection()):
            spec = base_program(plan.objective, workspace, plan.base_commit,
                                plan.units[0]["writer"])
            if pw.contracts_digest(spec) != plan.contracts_digest:
                raise ParallelWriteRefused("verification_changed",
                                           "la vérification officielle a changé depuis la "
                                           "préparation : prépare à nouveau")
            from preferences import freeze

            # Version figée à la préparation : un changement ultérieur vaut pour la suite.
            spec = freeze(pw.program_spec(spec, plan), plan.preferences)
            plan.state = pw.LAUNCHED
            pw.save_plan(runtime_root, plan)
            coordinator = ProgramCoordinator(
                store, profiles=potato._active_profiles(), runtime_root=runtime_root,
                runner_backend=runner_backend or potato._admitted_runner(runtime_root),
                catalog=Catalog(potato.ROOT), progress=potato._program_progress)
            status = coordinator.start(spec, run_id=plan_id)
            status = potato._deliver_after_run(coordinator, status)
            potato._print_program_status(status, runtime_root=runtime_root)
            # Compte rendu sans modèle : aucun appel hors du plafond annoncé.
            potato._show_final_report(coordinator, status, use_model=False)
    potato._exit_if_not_delivered(status)
    return status


@contextlib.contextmanager
def _selection_reading(potato: Any, args: Any):
    """Lecture demandée pour la préparation seulement ; sans option, rien ne change."""
    from selection_trial import TrialError, load_trial

    wanted = (args.selection_reading, args.selection_snapshot, args.selection_snapshot_sha256)
    if all(item is None for item in wanted):
        yield
        return
    try:
        if args.selection_reading is None:
            raise TrialError("--selection-reading manquant")
        trial = load_trial(args.selection_reading, args.selection_snapshot,
                           args.selection_snapshot_sha256, runtime_root=args.runtime_root,
                           active_runtime=potato._runtime_root(None),
                           active_snapshot=potato.ROOT / "qualifications.json")
    except TrialError as error:
        raise ParallelWriteRefused("selection_reading_refused", str(error)) from None
    previous = potato._SELECTION_TRIAL
    potato._SELECTION_TRIAL = trial
    try:
        yield
    finally:
        potato._SELECTION_TRIAL = previous


def run_swarm_write_command(arguments: list[str]) -> None:
    import potato
    from parallel_write_view import plan_lines

    parser = argparse.ArgumentParser(prog="polvito swarm-write")
    actions = parser.add_subparsers(dest="action", required=True)
    prepare_parser = actions.add_parser("prepare", help="découpage proposé, rien d'écrit")
    prepare_parser.add_argument("objective")
    prepare_parser.add_argument("--workspace", default=".")
    prepare_parser.add_argument("--budget", type=int, required=True)
    prepare_parser.add_argument("--plan-id", default=None)
    prepare_parser.add_argument("--expected-base")
    prepare_parser.add_argument("--quiet", action="store_true",
                                help="n'affiche pas le plan (la session le relit elle-même)")
    prepare_parser.add_argument("--user-preferences",
                                help="préférences de présentation approuvées, figées dans le "
                                     "plan (fichier JSON)")
    potato._add_pool_arguments(prepare_parser, "profils autorisés (voir `potato profiles`)")
    # Lecture du sélecteur pour ce seul plan (même contrat que les commandes de méthode :
    # instantané figé, empreinte exigée, runtime isolé). Les rédacteurs sont choisis à la
    # préparation : c'est là seulement que la lecture agit.
    prepare_parser.add_argument("--selection-reading", choices=("current", "calibrated"))
    prepare_parser.add_argument("--selection-snapshot")
    prepare_parser.add_argument("--selection-snapshot-sha256")
    run_parser = actions.add_parser("run", help="lance un plan préparé")
    run_parser.add_argument("--plan-id", required=True)
    for item in (prepare_parser, run_parser):
        item.add_argument("--runtime-root")
    args = parser.parse_args(arguments)
    runtime_root = potato._runtime_root(args.runtime_root)
    runtime_root.mkdir(parents=True, exist_ok=True)
    try:
        if args.action == "prepare":
            with _selection_reading(potato, args):
                plan = prepare(objective=args.objective, workspace=args.workspace,
                               runtime_root=runtime_root, models=args.models,
                               budget=args.budget, plan_id=args.plan_id or str(uuid.uuid4()),
                               expected_base=args.expected_base,
                               preferences=potato._user_preferences_argument(
                                   args.user_preferences))
            if not args.quiet:
                from final_report_render import terminal_safe

                for line in plan_lines(plan, runtime_root):
                    print(terminal_safe(line))
            if plan.state != pw.PREPARED:
                raise SystemExit(4)
        else:
            run(args.plan_id, runtime_root)
    except ParallelWriteRefused as error:
        print(f"[potato] écriture parallèle refusée ({error.code}) : {error.detail}. "
              "Rien n'a été écrit.")
        raise SystemExit(3) from None
