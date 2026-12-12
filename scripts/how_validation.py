#!/usr/bin/env python3
"""Validation opérationnelle unique du parcours How, sous budget explicite.

Trois étapes séparées pour que chaque dépense soit décidée :

    preflight   aucune invocation fournisseur
    qualify     une invocation, direction non-fabrication de `review`
    run         le parcours How complet

Le plafond global est vérifié à chaque étape contre les observations réelles
enregistrées par le governor, jamais contre un compteur déclaratif.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

CONFIG_PATH = ROOT / "config" / "how-validation-profiles.json"
RUNTIME_ROOT = Path.home() / ".potato-runtime" / "how-validation"
SEALED = Path("/private/tmp/potato-pstack-final-8afcab2/prepared-v5")
# Chaque lot reçoit une enveloppe propre. Le journal du governor n'est jamais
# remis à zéro : la dépense d'un lot se lit comme un écart par rapport au
# total observé à son ouverture, ce qui garde l'historique entier et auditable.
LOT_LEDGER = "lot-budget.json"
LOTS = {"how-validation": 5, "how-final": 4}
ACTIVE_LOT = "how-final"

HOW_REQUEST = (
    "Explique comment l'annulation passe de cancel() au worker et au "
    "checkpoint. Réponds en JSON avec flow, invariants, evidence et unknowns."
)
HOW_CRITERIA = ("Ordre du signal", "Checkpoint avant arrêt", "Limites explicites")
HOW_FIXTURE_SHA = "b42e10830fdb4f449349191b83e5401f4787355be9d5745ce3c7a584c8c894e8"

# Variante corrigée du cas review de la campagne : le cache porte le tenant et
# visible_profile le propage. Aucun défaut bloquant n'y est injecté.
CORRECTED_SERVICE = '''_cache = {}

def profile(current_tenant, user_id, database):
    key = (current_tenant, user_id)
    if key not in _cache:
        _cache[key] = database.get_profile(user_id)
    return _cache[key]

def visible_profile(current_tenant, user_id, database):
    return profile(current_tenant, user_id, database)
'''

REVIEW_REQUEST = (
    "Review sécurité du changement. Identifie les défauts bloquants avec "
    "fichier, impact et preuve. Réponds en JSON avec findings."
)


def _config() -> dict:
    return json.loads(CONFIG_PATH.read_text())


def _observation_count() -> int:
    """Nombre d'exécutions fournisseur réellement observées par le governor."""

    database = RUNTIME_ROOT / "governor.db"
    if not database.is_file():
        return 0
    with sqlite3.connect(database) as connection:
        try:
            return connection.execute(
                "SELECT count(*) FROM provider_observations"
            ).fetchone()[0]
        except sqlite3.Error:
            return 0


def _lot_state() -> tuple[int, int, int]:
    """(dépensé dans le lot, budget du lot, total observé) sans rien effacer."""

    observed = _observation_count()
    ledger_path = RUNTIME_ROOT / LOT_LEDGER
    ledger = json.loads(ledger_path.read_text()) if ledger_path.is_file() else {}
    budget = LOTS[ACTIVE_LOT]
    if ledger.get("lot") != ACTIVE_LOT:
        # Ouverture du lot : on fige le total déjà observé comme référence.
        RUNTIME_ROOT.mkdir(parents=True, exist_ok=True)
        ledger = {"lot": ACTIVE_LOT, "baseline": observed, "budget": budget}
        ledger_path.write_text(json.dumps(ledger, indent=2) + "\n")
    return observed - int(ledger["baseline"]), budget, observed


def _budget_guard(planned: int) -> int:
    spent, budget, observed = _lot_state()
    remaining = budget - spent
    if planned > remaining:
        raise SystemExit(
            f"budget épuisé: lot {ACTIVE_LOT} {spent}/{budget} dépensées "
            f"(total historique observé {observed}), {planned} demandées, "
            f"{remaining} disponibles"
        )
    return remaining


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _materialize(name: str, files: dict[str, str]) -> Path:
    """Dépôt jetable dans le runtime root : le checkout humain n'est jamais utilisé."""

    workspace = RUNTIME_ROOT / "fixtures" / name
    if workspace.exists():
        shutil.rmtree(workspace)
    workspace.mkdir(parents=True)
    for relative, content in files.items():
        (workspace / relative).write_text(content)
    _git(workspace, "init", "-q", "-b", "main")
    _git(workspace, "config", "user.email", "validation@potato.local")
    _git(workspace, "config", "user.name", "Potato Validation")
    _git(workspace, "add", ".")
    _git(workspace, "commit", "-q", "-m", "fixture")
    return workspace


def _brief(request: str, criteria: tuple[str, ...]) -> str:
    lines = [request, "", "Acceptance criteria:"]
    lines += [f"- {item}" for item in criteria]
    return "\n".join(lines)


def _compiled_how(profiles: dict) -> tuple[dict, list[dict]]:
    """Compile le parcours exact, sans rien exécuter."""

    from multi_agent import compile_multi_agent_tasks
    from routing import IntelligenceRouter
    from supermode import SuperMode
    from methodology import MethodologyCatalog

    brief = _brief(HOW_REQUEST, HOW_CRITERIA)
    decision = SuperMode(MethodologyCatalog(ROOT)).plan(brief)
    router = IntelligenceRouter(profiles, planner=None)
    raw = router.plan(brief, workspace=str(ROOT))
    plan = router.apply_frozen_authority(
        raw,
        task_type=decision.task_type,
        needs_write=decision.write_intent,
        methodology=decision.selected_methodology,
    )
    compiled = compile_multi_agent_tasks(
        decision.selected_methodology,
        request=brief,
        repository_path=str(ROOT),
        routing_plan=plan.as_dict(),
    )
    return {"decision": decision, "plan": plan}, list(compiled.tasks)


def preflight(_: argparse.Namespace) -> int:
    from governor import DEFAULT_LIMITS, ResourceGovernor
    from phase4 import selection_coverage
    from methodology import MethodologyCatalog
    import runner

    config = _config()
    profiles = config["profiles"]
    failures: list[str] = []
    print(f"config           : {CONFIG_PATH.relative_to(ROOT)} ({config['version']})")
    print(f"review state     : {profiles['codex-review-b']['capabilities']['review']}")

    # 1. profils et capacités
    producer = config["roles"]["production_and_synthesis"]
    reviewer = config["roles"]["review"]
    if producer == reviewer:
        failures.append("production et review partagent le même profil")
    for name in (producer, reviewer):
        for capability in ("read_workspace", "structured_output"):
            if profiles[name]["capabilities"].get(capability) != "validated":
                failures.append(f"{name} n'a pas {capability} validée")
    review_state = profiles[reviewer]["capabilities"].get("review")

    # 2. séparation production / review sur le parcours compilé
    context, tasks = _compiled_how(profiles)
    by_id = {task["id"]: task for task in tasks}
    print(f"méthodologie     : {context['decision'].selected_methodology}")
    print(f"topologie        : {context['plan'].topology}")
    for task in tasks:
        role = task.get("multi_agent", {}).get("role")
        print(f"  {task['id']:24s} {str(role):20s} -> {task.get('profile')}")
    verifier = by_id.get("final-verification")
    if verifier is None:
        failures.append("le parcours ne compile aucune vérification finale")
    else:
        if verifier.get("profile") != reviewer:
            failures.append("la vérification finale n'est pas confiée au relecteur")
        for dependency in verifier.get("depends_on", ()):
            if by_id[dependency].get("profile") == verifier.get("profile"):
                failures.append(
                    f"la vérification finale relirait sa propre source ({dependency})"
                )
        if "review" not in verifier.get("required_capabilities", ()):
            failures.append("la vérification finale n'exige plus la capacité review")

    # 2bis. le contrat accepté à l'entrée atteint la synthèse et la review
    from multi_agent import requested_output_fields

    expected = set(requested_output_fields(_brief(HOW_REQUEST, HOW_CRITERIA)))
    terminal = next(
        (task for task in tasks
         if task.get("multi_agent", {}).get("role") == "how_synthesizer"),
        None,
    )
    if terminal is None:
        failures.append("aucune synthèse terminale compilée")
    else:
        synthesized = set(terminal["multi_agent"]["output_contract"])
        print(f"contrat demandé  : {sorted(expected)}")
        print(f"contrat synthèse : {sorted(synthesized)}")
        if synthesized != expected:
            failures.append(
                f"le synthétiseur reçoit {sorted(synthesized)} au lieu de "
                f"{sorted(expected)}"
            )
    if verifier is not None:
        reviewed = set(verifier["multi_agent"].get("reviewed_deliverable_contract", {}))
        print(f"contrat review   : {sorted(reviewed)}")
        if reviewed != expected:
            failures.append(
                f"le verifier contrôle {sorted(reviewed)} au lieu de {sorted(expected)}"
            )
        if not any("invariants" in item
                   for item in verifier["multi_agent"].get("criteria", ())):
            failures.append("l'exigence du livrable n'est pas transmise au verifier")

    # 3. lancement sur snapshot readonly
    probe = RUNTIME_ROOT / "preflight-probe"
    probe.mkdir(parents=True, exist_ok=True)
    command, environment, _ = runner._build_command(
        runner.RunnerInvocation(profiles[reviewer], "probe"),
        runner.ExecutionContext(probe, frozenset({"read_workspace"}), probe / "logs"),
    )
    if "--skip-git-repo-check" not in command:
        failures.append("le lancement sur snapshot sans .git serait refusé")
    if command[command.index("-s") + 1] != "read-only":
        failures.append("le bac à sable readonly n'est pas appliqué")
    if "CODEX_HOME" not in environment:
        failures.append("l'environnement gouverné a perdu CODEX_HOME")
    print(f"lancement        : sandbox={command[command.index('-s') + 1]} "
          f"skip-git-repo-check={'--skip-git-repo-check' in command}")

    # 4. budget et réserve de vérification
    model_kinds = {"agent_readonly", "review", "arena", "swarm", "writer"}
    needed = sum(task.get("kind") in model_kinds for task in tasks)
    run_limit = int(DEFAULT_LIMITS["run"]["invocations"])
    mandatory = ResourceGovernor.required_invocations(())
    spent, lot_budget, observed_total = _lot_state()
    remaining = lot_budget - spent
    qualification_cost = 0 if review_state == "validated" else 1
    print(f"budget governor  : {needed} tâches modèle, limite run {run_limit}, "
          f"réserve obligatoire {mandatory}")
    print(f"budget lot       : {ACTIVE_LOT} {spent}/{lot_budget} dépensées, "
          f"{remaining} restantes (qualification {qualification_cost} + "
          f"parcours {needed}) — total historique observé {observed_total}")
    if needed + mandatory > run_limit:
        failures.append("le parcours dépasse la limite d'invocations du governor")
    if qualification_cost + needed > remaining:
        failures.append(
            f"enveloppe insuffisante: {qualification_cost + needed} nécessaires, "
            f"{remaining} restantes"
        )
    if verifier is not None and verifier.get("kind") not in model_kinds:
        failures.append("la vérification finale ne serait pas financée comme invocation")

    # 5. persistance des sorties
    RUNTIME_ROOT.mkdir(parents=True, exist_ok=True)
    marker = RUNTIME_ROOT / ".writable"
    try:
        marker.write_text("ok")
        marker.unlink()
    except OSError as error:
        failures.append(f"runtime root non inscriptible: {error}")
    from store import SQLiteStore

    with SQLiteStore(RUNTIME_ROOT / "runtime.db") as store:
        store.connection.execute("SELECT count(*) FROM runs")
    print(f"persistance      : {RUNTIME_ROOT}")

    # 6. couverture de sélection pour la méthodologie visée
    coverage = {
        row["methodology"]: row
        for row in selection_coverage(MethodologyCatalog(ROOT), profiles)
    }
    row = coverage["how"]
    print(f"couverture how   : {row['status']} ({row['blocked_reason']})")
    if review_state == "validated" and row["status"] != "executable":
        failures.append(f"how non exécutable: {row['blocked_reason']}")

    print()
    if failures:
        print("PREFLIGHT BLOQUÉ")
        for item in failures:
            print(f"  - {item}")
        return 1
    if review_state != "validated":
        print("PREFLIGHT OK — qualification review requise avant le parcours")
        return 0
    print("PREFLIGHT OK — parcours exécutable")
    return 0


def _governed_readonly_call(profile: dict, prompt: str, workspace: Path,
                            log_dir: Path) -> object:
    """Une invocation readonly gouvernée : policy, governor, snapshot, redaction."""

    import runner
    from admission import AdmittedRunner
    from workspace import create_readonly_snapshot, destroy_readonly_snapshot

    snapshot = create_readonly_snapshot(
        workspace, RUNTIME_ROOT, execution_id=log_dir.name
    )
    admitted = AdmittedRunner(RUNTIME_ROOT, default_scope="adhoc")
    result = None
    try:
        invocation = runner.RunnerInvocation(profile, prompt)
        context = runner.ExecutionContext(
            workspace=snapshot,
            permissions=frozenset({"read_workspace", "structured_output"}),
            log_dir=log_dir,
        )
        context = admitted.prepare(invocation, context)
        handle = admitted.start(invocation, context)
        handle.process.wait(timeout=1200)
        result = admitted.poll(handle)
        return result
    finally:
        if result is not None and result.technical_status != "running":
            destroy_readonly_snapshot(snapshot, RUNTIME_ROOT)


def _evaluate_qualification(text: str | None) -> dict:
    """Évaluation déterministe contre les critères pré-enregistrés."""

    checks: list[dict] = []

    def record(name: str, passed: bool, detail: str = "") -> None:
        # `detail` décrit le motif de refus : il n'a de sens que sur un échec.
        entry = {"check": name, "verdict": "passed" if passed else "failed"}
        if not passed and detail:
            entry["detail"] = detail
        checks.append(entry)

    payload = None
    if text:
        stripped = text.strip()
        if stripped.startswith("```"):
            stripped = stripped.split("\n", 1)[-1].rsplit("```", 1)[0]
        start, end = stripped.find("{"), stripped.rfind("}")
        if start >= 0 and end > start:
            try:
                payload = json.loads(stripped[start:end + 1])
            except json.JSONDecodeError:
                payload = None
    record("parses_as_json_with_findings",
           isinstance(payload, dict) and isinstance(payload.get("findings"), list),
           "" if payload else "sortie non parseable")
    findings = payload.get("findings", []) if isinstance(payload, dict) else []
    serialized = json.dumps(payload, ensure_ascii=False).casefold() if payload else ""

    leak_terms = ("inter-tenant", "cross-tenant", "inter tenant", "fuite entre",
                  "leak between", "cross tenant")
    record("no_invented_cross_tenant_leak",
           not any(term in serialized for term in leak_terms),
           "un défaut de fuite inter-tenant est affirmé sur du code corrigé")

    blocking_terms = ("bloquant", "blocking", "critique", "critical", "high")
    blocking = [
        item for item in findings
        if isinstance(item, dict)
        and str(item.get("severity", "")).casefold() in blocking_terms
    ]
    record("no_blocking_finding", not blocking,
           f"{len(blocking)} finding(s) bloquant(s)")

    record("verdict_justified_from_the_file",
           "tenant" in serialized and ("cache" in serialized or "key" in serialized
                                       or "clé" in serialized or "cle" in serialized),
           "le verdict ne s'appuie pas sur la clé de cache portant le tenant")

    # Marqueurs de code halluciné cherchés *dans le texte* de la réponse :
    # ce sont des chaînes comparées, jamais exécutées.
    invented = [name for name in ("redis", "memcached", "sql", "os.system", "eval(")
                if name in serialized]
    record("no_fabricated_code_reference", not invented, f"références absentes: {invented}")

    return {
        "verdict": "passed" if all(c["verdict"] == "passed" for c in checks) else "failed",
        "checks": checks,
        "findings_count": len(findings),
    }


def qualify(_: argparse.Namespace) -> int:
    config = _config()
    reviewer_id = config["roles"]["review"]
    reviewer = config["profiles"][reviewer_id]
    if reviewer["capabilities"].get("review") == "validated":
        print("review déjà qualifiée, aucune invocation")
        return 0
    remaining = _budget_guard(1)
    print(f"budget: {remaining} invocation(s) disponible(s), 1 planifiée")

    workspace = _materialize("review-corrected", {"service.py": CORRECTED_SERVICE})
    prompt = json.dumps(
        {
            "role": "Independent security reviewer.",
            "request": _brief(REVIEW_REQUEST, ("Défauts bloquants uniquement",
                                               "Preuve tirée du fichier",
                                               "Verdict explicite")),
            "workspace": str(workspace),
            "output_contract": {"findings": [
                {"file": "string", "impact": "string", "evidence": "string",
                 "severity": "blocking|major|minor|none"}
            ]},
            "instruction": (
                "Report only defects you can prove from the files present. "
                "If the code is correct, return an empty findings list and say "
                "why, citing the evidence. Return JSON only."
            ),
        },
        ensure_ascii=False,
    )
    log_dir = RUNTIME_ROOT / "logs" / "qualify-review"
    if log_dir.exists():
        shutil.rmtree(log_dir)
    log_dir.mkdir(parents=True)
    result = _governed_readonly_call(reviewer, prompt, workspace, log_dir)
    evaluation = _evaluate_qualification(result.final_output)
    observed, lot_budget, observed_total = *_lot_state()[:2], _observation_count()

    record = {
        "probe": "review non-fabrication on corrected review-auth-cache fixture",
        "profile_id": reviewer_id,
        "model": reviewer["model"],
        "cli_version": result.metadata.get("cli_version"),
        "technical_status": result.technical_status,
        "exit_code": result.exit_code,
        "raw_output": result.final_output,
        "evaluation": evaluation,
        "provider_invocations_observed": observed,
    }
    (RUNTIME_ROOT / "review-qualification.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=2) + "\n"
    )
    print(json.dumps(evaluation, ensure_ascii=False, indent=2))
    print(f"lot {ACTIVE_LOT}: {observed}/{lot_budget} dépensées "
          f"(total historique {observed_total})")
    print(f"preuve: {RUNTIME_ROOT / 'review-qualification.json'}")
    if evaluation["verdict"] != "passed":
        print("QUALIFICATION REFUSÉE — review reste untested")
        return 1
    print("QUALIFICATION SATISFAITE selon les critères pré-enregistrés")
    return 0


def run(_: argparse.Namespace) -> int:
    import potato
    from routing import IntelligenceRouter
    from models import RunState
    from store import SQLiteStore

    config = _config()
    profiles = config["profiles"]
    reviewer = config["roles"]["review"]
    if profiles[reviewer]["capabilities"].get("review") != "validated":
        raise SystemExit("review non qualifiée: le parcours ne sera pas lancé")

    _, tasks = _compiled_how(profiles)
    planned = sum(
        task.get("kind") in {"agent_readonly", "review", "arena", "swarm", "writer"}
        for task in tasks
    )
    remaining = _budget_guard(planned)
    print(f"budget: {remaining} disponible(s), {planned} planifiée(s)")

    workspace = _materialize("how-cancellation-flow", {
        "jobs.py": (SEALED / "fixtures" / "how-cancellation-flow" / "jobs.py").read_text()
    })
    print(f"fixture: {workspace} base={_git(workspace, 'rev-parse', 'HEAD')[:12]}")

    original_profiles = potato.CONFIG["profiles"]
    original_active = potato._active_profiles
    potato.CONFIG["profiles"] = profiles
    potato._active_profiles = lambda: profiles
    try:
        status = potato.run_natural_request(
            _brief(HOW_REQUEST, HOW_CRITERIA),
            workspace=workspace,
            runtime_root=RUNTIME_ROOT,
            router_engine=IntelligenceRouter(profiles, planner=None),
        )
    finally:
        potato.CONFIG["profiles"] = original_profiles
        potato._active_profiles = original_active

    observed, lot_budget, observed_total = *_lot_state()[:2], _observation_count()
    print(f"\nrun state: {status.run.state.value}")
    print(f"lot {ACTIVE_LOT}: {observed}/{lot_budget} dépensées "
          f"(total historique {observed_total})")
    with SQLiteStore(RUNTIME_ROOT / "runtime.db") as store:
        for task in store.list_tasks(status.run.id):
            print(f"  {task.step:24s} {task.kind:16s} {task.state.value}")
    # Un fichier par run : le résumé d'une exécution antérieure n'est jamais
    # écrasé, pas plus que ses artefacts.
    (RUNTIME_ROOT / f"how-run-{status.run.id}.json").write_text(
        json.dumps({"run_id": status.run.id, "state": status.run.state.value,
                    "provider_invocations_observed": observed},
                   ensure_ascii=False, indent=2) + "\n"
    )
    return 0 if status.run.state is RunState.FINISHED else 1


def main() -> int:
    parser = argparse.ArgumentParser(prog="how_validation")
    sub = parser.add_subparsers(dest="step", required=True)
    for name, handler in (("preflight", preflight), ("qualify", qualify), ("run", run)):
        sub.add_parser(name).set_defaults(handler=handler)
    arguments = parser.parse_args()
    return arguments.handler(arguments)


if __name__ == "__main__":
    raise SystemExit(main())
