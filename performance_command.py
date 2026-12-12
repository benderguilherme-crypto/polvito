"""`potato perf benchmark|issue|measure|hillclimb` : mesurer, comprendre, améliorer.

- benchmark : MESURE SEULEMENT. Le protocole déclaré (`.potato/performance.json`), ou
  celui d'un /perf-issue accepté, mesure le commit de départ et, si demandé, des
  variantes existantes (commits, branches) en alternance, avec les contrôles
  fonctionnels de chacune. Aucun modèle, aucune écriture.
- issue : LECTURE SEULE. Contrôle de connexion puis UN appel de modèle en lecture seule
  qui diagnostique le symptôme et, sans protocole déclaré, en propose un. Rien n'est
  exécuté : une commande proposée n'est lancée (`measure`) qu'après avoir été affichée
  et acceptée.
- hillclimb : PEUT ÉCRIRE, dans des clones isolés seulement. Contrat figé (protocole,
  cycles, plafonds), contrôle de connexion du rédacteur ; puis `run` / `resume` du
  mode autonome. L'application au dépôt reste `potato apply`, confirmée à part.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Callable

import autonomous as auto
import performance_protocol as protocol_module
from autonomous import AutonomousRefused

REPORT_DIR = "performance"
ISSUE, BENCHMARK = "perf-issue", "benchmark"


def report_path(runtime_root: Path, report_id: str) -> Path:
    if not re.fullmatch(r"[0-9a-f-]{36}", report_id):
        raise AutonomousRefused("invalid_report_id", f"identifiant invalide : {report_id}")
    return Path(runtime_root) / REPORT_DIR / f"{report_id}.json"


def save_report(runtime_root: Path, report: dict[str, Any]) -> Path:
    path = report_path(runtime_root, report["id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=1),
                         encoding="utf-8")
    temporary.replace(path)
    return path


def load_report(runtime_root: Path, report_id: str) -> dict[str, Any]:
    path = report_path(runtime_root, report_id)
    if not path.is_file():
        raise AutonomousRefused("report_missing", f"rapport {report_id[:8]} introuvable")
    return json.loads(path.read_text(encoding="utf-8"))


def _recipes(workspace: Path, head: str) -> list[dict[str, Any]]:
    import potato

    verification = potato._writer_verification(workspace, head, None, "feature")
    return [] if verification.get("status") == "refused" else \
        [dict(item) for item in verification["recipes"]]


def resolve_protocol(workspace: Path, head: str, recipes: list[dict[str, Any]], *,
                     runtime_root: Path, protocol_from: str | None
                     ) -> tuple[dict[str, Any], str]:
    """Protocole figé et sa source : déclaré au commit de base, ou proposé par un
    /perf-issue sur la même base. Refus nommé sinon."""

    files = protocol_module.base_files(workspace, head)
    if protocol_from:
        report = load_report(runtime_root, protocol_from)
        if report.get("kind") != ISSUE or not report.get("protocol"):
            raise AutonomousRefused("no_protocol", f"/perf-issue {protocol_from[:8]} n'a "
                                    "pas de protocole valide")
        if report.get("base_commit") != head:
            raise AutonomousRefused("protocol_stale", "le protocole proposé visait la base "
                                    f"{str(report.get('base_commit'))[:12]}, HEAD est "
                                    f"{head[:12]} : relance /perf-issue")
        raw, source, proposed = report["protocol"], (
            f"proposé par /perf-issue {protocol_from[:8]}, affiché avant ton « oui »"), True
    else:
        try:
            raw = protocol_module.load_declared(workspace, head)
        except protocol_module.ProtocolRefused as error:
            raise AutonomousRefused("invalid_protocol", str(error)) from None
        if raw is None:
            raise AutonomousRefused(
                "no_protocol", f"aucun protocole de mesure déclaré "
                f"({protocol_module.PROTOCOL_PATH} commité) : déclare-le, ou demande "
                "d'abord /perf-issue qui en proposera un")
        source, proposed = protocol_module.PROTOCOL_PATH, False
    protocol, reasons = protocol_module.validate(raw, files=files, recipes=recipes,
                                                 proposed=proposed)
    if reasons:
        raise AutonomousRefused("invalid_protocol", "protocole refusé : " + "; ".join(reasons))
    return protocol, source


def _admit(runtime_root: Path, root: str, limit: int) -> None:
    import potato

    potato._admitted_runner(runtime_root).admit_run(root, [], invocation_limit=limit)


def _head(workspace: Path, expected_base: str | None) -> str:
    from autonomous_command import _check_workspace

    return _check_workspace(workspace, expected_base)


# --- benchmark ----------------------------------------------------------------------

def benchmark(*, workspace: str | Path, runtime_root: Path, compare: list[str],
              report_id: str, expected_base: str | None = None,
              protocol_from: str | None = None) -> dict[str, Any]:
    import performance_measure as measure
    from governor import BudgetRefused

    workspace = Path(workspace).resolve()
    head = _head(workspace, expected_base)
    recipes = _recipes(workspace, head)
    protocol, source = resolve_protocol(workspace, head, recipes, runtime_root=runtime_root,
                                        protocol_from=protocol_from)
    subjects = [("reference", head)]
    for index, ref in enumerate(compare, 1):
        found = subprocess.run(["git", "-C", str(workspace), "rev-parse", "--verify",
                                "--end-of-options", f"{ref}^{{commit}}"],
                               capture_output=True, text=True, check=False)
        if found.returncode != 0:
            raise AutonomousRefused("unknown_variant", f"variante inconnue : {ref}")
        subjects.append((f"variant-{index}", found.stdout.strip()))
    correctness = [item for item in [*recipes, *protocol_module.check_recipes(protocol)]
                   if item.get("required", True)]
    commands = len(subjects) * ((protocol["warmup"] + protocol["repetitions"])
                                + len(correctness))
    hashes = protocol_module.file_hashes_at(workspace, head, protocol)
    report = {"id": report_id, "kind": BENCHMARK, "workspace": str(workspace),
              "base_commit": head, "protocol": protocol, "protocol_source": source,
              "subjects": [{"label": label, "commit": commit} for label, commit in subjects],
              "correctness": [item["id"] for item in correctness],
              "planned_commands": commands, "simulated": False,
              "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    _admit(runtime_root, f"{report_id}:benchmark", commands)
    try:
        series = measure.measure_outside(
            runtime_root, f"{report_id}:benchmark", workspace, subjects=subjects,
            protocol=protocol, expected_hashes=hashes, correctness=correctness)
    except BudgetRefused as error:
        raise AutonomousRefused("insufficient_budget", str(error)) from None
    report["series"] = series
    report["outcomes"] = outcomes(series, protocol)
    save_report(runtime_root, report)
    return report


def outcomes(series: dict[str, Any], protocol: dict[str, Any]) -> dict[str, Any]:
    """Issue de chaque variante contre la référence (même protocole, même session)."""

    import performance_measure as measure

    reference = series["reference"]
    base_problem = measure.status_of(reference) or measure.correctness_status(reference)
    result = {"reference": {"status": base_problem or "measured",
                            "summary": protocol_module.summary(reference["samples"])}}
    for label, entry in series.items():
        if label == "reference":
            continue
        problem = (base_problem or measure.status_of(entry)
                   or measure.correctness_status(entry))
        result[label] = ({"status": problem} if problem else
                         protocol_module.decide(reference["samples"], entry["samples"],
                                                protocol))
    return result


# --- perf-issue ---------------------------------------------------------------------

def issue_prompt(symptom: str, files: list[str], recipes: list[dict[str, Any]],
                 declared: dict[str, Any] | None, programs: set[str]) -> str:
    return json.dumps({
        "role": ("Potato perf-issue analyst, read-only. Diagnose; propose only. Nothing you "
                 "propose runs before the user has seen it and said yes."),
        "symptom": symptom,
        "repository_files_at_base": files[:400],
        "official_verification_recipes": [{"id": item["id"], "command": item["command"]}
                                           for item in recipes],
        "declared_measurement_protocol": declared,
        "allowed_programs_for_a_proposed_protocol": sorted(programs),
        "output_contract": {
            "diagnosis": [{"finding": "string", "location": "path:line",
                           "basis": "read_in_code | hypothesis"}],
            "hypotheses": ["falsifiable statement about the cause"],
            "proposed_protocol": ("null when a protocol is declared; else {command, metric:"
                                  " {name, source: output|elapsed, pattern, direction: "
                                  "lower|higher, unit}, frozen_paths, repetitions, warmup, "
                                  "timeout_seconds, threshold_percent, checks}"),
            "proposed_objective": "one sentence for a bounded improvement attempt",
            "suggested_cycles": "integer 1..3",
        },
        "rules": (
            "Read the code; do not run anything and never present a timing as measured. "
            "A cause you did not read in the code is a hypothesis. A proposed protocol "
            "measures an existing script or entry point of the repository with existing "
            "data (frozen_paths must name existing files, including the tests that guard "
            "correctness). Potato always ranks on the elapsed time it measures itself; a "
            "metric printed by the command is only recorded as self-reported. Use only the allowed programs, no shell. Return one JSON object only."),
    }, ensure_ascii=False)


def prepare_issue(*, symptom: str, workspace: str | Path, runtime_root: Path, models: Any,
                  budget: int, report_id: str, expected_base: str | None = None,
                  call: Callable[..., Any] | None = None,
                  probe: Callable[..., Any] | None = None,
                  say: Callable[[str], None] = print, runner_backend: Any = None,
                  preferences: dict[str, Any] | None = None) -> dict[str, Any]:
    import potato
    import autonomous_checks as checks
    from autonomous import allowed_programs
    from governor import BudgetRefused
    from model_probe import render_probe_results
    from parallel_write_command import _call_planner, _planner_profile

    workspace = Path(workspace).resolve()
    head = _head(workspace, expected_base)
    if budget < 2:
        raise AutonomousRefused("insufficient_budget", "il faut au moins 2 invocations "
                                "(1 contrôle de connexion, 1 analyse)")
    try:
        pool, _ = potato._resolve_pool(models, interactive=False, label="perf-issue",
                                       maximum=potato._pool_limit(), stop=False)
    except potato.ModelChoiceRefused as error:
        raise AutonomousRefused(error.code, error.detail) from None
    recipes = _recipes(workspace, head)
    try:
        declared, source = resolve_protocol(workspace, head, recipes,
                                            runtime_root=runtime_root, protocol_from=None)
    except AutonomousRefused as error:
        if error.code != "no_protocol":
            raise
        declared, source = None, None
    report: dict[str, Any] = {
        "id": report_id, "kind": ISSUE, "workspace": str(workspace), "base_commit": head,
        "symptom": symptom, "protocol": declared, "protocol_source": source,
        "protocol_reasons": [], "state": "refused", "measured": None, "simulated": False,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    root = f"{report_id}:analysis"
    with potato._selected_profiles(pool):
        profiles = potato._active_profiles()
        analyst = _planner_profile(pool, profiles)
        if analyst is None:
            raise AutonomousRefused("no_analyst", "aucun profil du pool ne peut analyser "
                                    "(lecture + sortie structurée validées)")
        report["analyst"] = {"profile": analyst, "model": profiles[analyst].get("model")}
        _admit(runtime_root, root, 2)
        try:
            results = checks.governed_probes(runtime_root, root, [analyst], profiles,
                                             writers=[], probe=probe)
        except BudgetRefused as error:
            raise AutonomousRefused("insufficient_budget", str(error)) from None
        for line in render_probe_results(results):
            say(line)
        if not all(item.ok for item in results):
            report["reasons"] = [f"{analyst} n'a pas répondu correctement"]
            save_report(runtime_root, report)
            return report
        files = protocol_module.base_files(workspace, head)
        prompt = issue_prompt(symptom, files, recipes, declared, allowed_programs(recipes))
        if preferences:
            # Présentation seulement : le diagnostic reste jugé sur ses sources.
            payload = json.loads(prompt)
            payload["user_presentation_preferences"] = preferences.get("items", [])
            prompt = json.dumps(payload, ensure_ascii=False)
        admission = {"scope": "run", "root_run_id": root, "run_id": root,
                     "anchor_kind": "planning", "anchor_id": root, "phase": "analysis",
                     "role": "planner", "class": "planning", "evidence_contracts": []}
        try:
            if call is None:
                answer = _call_planner(profiles[analyst], workspace, runtime_root, prompt,
                                       admission, runner_backend=runner_backend)
            else:
                answer = call(profiles[analyst], workspace, runtime_root, prompt, admission)
        except Exception as error:  # noqa: BLE001 — l'échec est un état du rapport
            report["reasons"] = [f"analyse impossible : {type(error).__name__} : {error}"]
            save_report(runtime_root, report)
            return report
    report.update(state="analysed", answer=answer if isinstance(answer, dict) else None)
    proposed = answer.get("proposed_protocol") if isinstance(answer, dict) else None
    if declared is None and proposed:
        protocol, reasons = protocol_module.validate(proposed, files=files, recipes=recipes,
                                                     proposed=True)
        report.update(protocol=protocol, protocol_reasons=reasons,
                      protocol_source=f"proposé par {analyst} (non exécuté)")
    save_report(runtime_root, report)
    return report


def measure_issue(*, report_id: str, runtime_root: Path) -> dict[str, Any]:
    """Après le « oui » qui a montré la commande : mesure confinée de la base."""

    report = load_report(runtime_root, report_id)
    if report.get("kind") != ISSUE or not report.get("protocol"):
        raise AutonomousRefused("no_protocol", "aucun protocole valide à mesurer")
    measured = benchmark(workspace=report["workspace"], runtime_root=runtime_root,
                         compare=[], report_id=str(uuid.uuid4()),
                         expected_base=report["base_commit"],
                         protocol_from=None if report.get("protocol_source") ==
                         protocol_module.PROTOCOL_PATH else report_id)
    report["measured"] = {"benchmark_id": measured["id"],
                          "outcome": measured["outcomes"]["reference"],
                          "series": measured["series"]["reference"]}
    save_report(runtime_root, report)
    return report


# --- hillclimb ----------------------------------------------------------------------

def check_launch(plan: auto.Plan, workspace: Path, runtime_root: Path,
                              recipes: list[dict[str, Any]]) -> None:
    """hillclimb, après le « oui » et avant tout rédacteur : protocole intact, puis une
    mesure et les contrôles fonctionnels sur la base, confinés et comptés. Une mesure
    impossible ou une base déjà en échec arrêtent tout sans appel de modèle."""

    import performance_measure as measure
    from autonomous_command import preparation_root
    from governor import BudgetRefused

    performance = plan.performance
    protocol = performance["protocol"]
    hashes = protocol_module.file_hashes_at(workspace, plan.base_commit, protocol)
    if (hashes != performance["hashes"]
            or protocol_module.digest(protocol, hashes) != performance["digest"]):
        raise AutonomousRefused("protocol_changed", "le protocole de mesure ou ses fichiers "
                                "ont changé depuis la confirmation : prépare à nouveau")
    correctness = [item for item in [*recipes, *protocol_module.check_recipes(protocol)]
                   if item.get("required", True)]
    try:
        series = measure.measure_outside(
            runtime_root, preparation_root(plan.plan_id), workspace,
            subjects=[("base", plan.base_commit)],
            protocol={**protocol, "repetitions": 1, "warmup": 0}, expected_hashes=hashes,
            correctness=correctness)["base"]
    except BudgetRefused as error:
        raise AutonomousRefused("insufficient_budget",
                                f"mesure de la base non finançable : {error}") from None
    problem = measure.status_of(series) or measure.correctness_status(series)
    if problem:
        plan.state, plan.reasons = auto.NOT_EVALUABLE, [
            f"base : {protocol_module.STATUS_LABELS[problem]} "
            f"({json.dumps(series.get('failures') or series.get('correctness'))[:200]})"]
        auto.save_plan(runtime_root, plan)
        raise AutonomousRefused("measurement_not_possible", "; ".join(plan.reasons))



def prepare_hillclimb(*, objective: str, workspace: str | Path, runtime_root: Path,
                      models: Any, budget: int, cycles: int, minutes: int, plan_id: str,
                      expected_base: str | None = None, protocol_from: str | None = None,
                      probe: Callable[..., Any] | None = None,
                      say: Callable[[str], None] = print,
                      preferences: dict[str, Any] | None = None) -> auto.Plan:
    import potato
    import autonomous_checks as checks
    import parallel_write as pw
    from autonomous_command import _verification, compile_spec, preparation_root
    from governor import BudgetRefused
    from model_probe import render_probe_results
    from model_selection import run_invocation_limit
    from performance_driver import needs

    workspace = Path(workspace).resolve()
    auto.plan_path(runtime_root, plan_id)
    if not 1 <= cycles <= auto.MAX_CYCLES:
        raise AutonomousRefused("invalid_cycles", f"--cycles attend 1 à {auto.MAX_CYCLES}")
    if not 1 <= minutes <= auto.MAX_MINUTES:
        raise AutonomousRefused("invalid_minutes", f"--minutes attend 1 à {auto.MAX_MINUTES}")
    head = _head(workspace, expected_base)
    try:
        pool, _ = potato._resolve_pool(models, interactive=False, label="hillclimb",
                                       maximum=potato._pool_limit(), stop=False)
    except potato.ModelChoiceRefused as error:
        raise AutonomousRefused(error.code, error.detail) from None
    with potato._selected_profiles(pool):
        profiles = potato._active_profiles()
        writers = pw.writer_profiles(pool, profiles)
        if not writers:
            raise AutonomousRefused("no_qualified_writer", "aucun profil du pool n'est "
                                    "qualifié pour écrire (" + ", ".join(pool) + ")")
        verification = _verification(workspace, head, objective, performance_proof=False)
        recipes = [dict(item) for item in verification["recipes"]]
        protocol, source = resolve_protocol(workspace, head, recipes,
                                            runtime_root=runtime_root,
                                            protocol_from=protocol_from)
        hashes = protocol_module.file_hashes_at(workspace, head, protocol)
        envelope = needs(protocol, official=len(recipes), cycles=cycles, probes=1)
        if budget < envelope["minimum_models"]:
            raise AutonomousRefused(
                "insufficient_budget", f"plafond de {budget} invocations de modèles : il en "
                f"faut au moins {envelope['minimum_models']} (1 contrôle de connexion, 1 "
                "rédacteur) — rien n'a été appelé")
        plan = auto.Plan(
            plan_id=plan_id, objective=objective, workspace=str(workspace), base_commit=head,
            pool=list(pool), model_cap=int(budget), cycles=int(cycles), minutes=int(minutes),
            writer={"profile": writers[0], "model": profiles[writers[0]].get("model")},
            preparer={}, recipes=[{"id": item["id"], "command": list(item["command"]),
                                   "required": item.get("required", True)}
                                  for item in recipes],
            change_scope=list(verification["change_scope"]),
            protected_paths=[*verification["protected_paths"], *protocol["frozen_paths"]],
            created_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            preferences=preferences,
            performance={"protocol": protocol, "hashes": hashes, "source": source,
                         "digest": protocol_module.digest(protocol, hashes),
                         "checks": protocol_module.check_recipes(protocol)})
        plan.command_cap = envelope["command_cap"]
        plan.contracts_digest = auto.contracts_digest(compile_spec(plan, [], recipes,
                                                                   verification))
        prep = preparation_root(plan_id)
        _admit(runtime_root, prep, 1 + envelope["launch_commands"])
        try:
            results = checks.governed_probes(runtime_root, prep, [writers[0]], profiles,
                                             writers=[writers[0]], probe=probe)
        except BudgetRefused as error:
            raise AutonomousRefused("insufficient_budget",
                                    f"contrôle de connexion non finançable : {error}") from None
        for line in render_probe_results(results):
            say(line)
        plan.probes = [{"profile": item.profile_id, "ok": item.ok} for item in results]
        if not all(item.ok for item in results):
            plan.state, plan.reasons = auto.REFUSED, [f"{writers[0]} n'a pas répondu "
                                                      "correctement"]
        else:
            spent = auto.consumption(runtime_root, plan_id)
            envelope_left = (plan.model_cap - spent["models"]) + plan.command_cap
            configured = run_invocation_limit(runtime_root)
            if spent["models"] + 1 > plan.model_cap:
                plan.state, plan.reasons = auto.REFUSED, [
                    f"plafond de modèles atteint dès la préparation ({spent['models']}/"
                    f"{plan.model_cap})"]
            elif envelope_left > configured:
                plan.state, plan.reasons = auto.REFUSED, [
                    f"enveloppe du run ({envelope_left} invocations : modèles restants + "
                    f"{plan.command_cap} commandes) au-delà de la limite configurée du "
                    f"governor ({configured}) : réduis --cycles, les répétitions ou "
                    "--budget"]
            else:
                plan.state = auto.PREPARED
        auto.save_plan(runtime_root, plan)
        return plan
