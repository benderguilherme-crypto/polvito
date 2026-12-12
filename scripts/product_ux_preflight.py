#!/usr/bin/env python3
"""Préflight Product UX : run → status → inspect → models → capabilities.

Le runtime est réel — classification, plan figé, governor, admission, writer
isolé, vérification, réparation, conclusion, reprise. Seul le binaire du
fournisseur est remplacé, par le même double que le préflight Mission Mode.

Ce préflight ne vérifie pas que le moteur marche : c'est déjà fait ailleurs. Il
vérifie que le produit se lit — que chaque commande rend une vue cohérente, que
`--json` et le texte décrivent le même read model, et qu'aucune référence de
compte ne sort d'une vue.
"""

from __future__ import annotations

import io
import json
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import mission_preflight as base  # noqa: E402
import potato  # noqa: E402
import render  # noqa: E402
import runner  # noqa: E402
from mission_runner import MissionRunner  # noqa: E402
from store import SQLiteStore  # noqa: E402

SECTIONS = ("1. MISSION", "2. EXECUTION", "3. MODEL INTELLIGENCE",
            "4. ORCHESTRATION", "5. BUDGET", "6. EVIDENCE", "7. VERIFICATION",
            "8. CONCLUSION")
STATUS_SECTIONS = ("STATE", "PROGRESS", "BUDGET", "MODELS USED", "LAST RESULT",
                   "NEXT")
FORBIDDEN = ("auth-profile-north", "auth-profile-south", "auth-profile-east",
             '"auth_ref"', '"account"')


def _capture(function, *arguments):
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        value = function(*arguments)
    return buffer.getvalue(), value


def _command(name, arguments):
    dispatch = {
        "status": lambda: potato.run_runtime_command("status", arguments),
        "resume": lambda: potato.run_runtime_command("resume", arguments),
        "cancel": lambda: potato.run_runtime_command("cancel", arguments),
        "inspect": lambda: potato.run_inspect_command(arguments),
        "runs": lambda: potato.run_missions_command(arguments),
        "models": lambda: potato.run_models_command(arguments),
        "capabilities": lambda: potato.run_capabilities_command(arguments),
    }
    return _capture(dispatch[name])


def _check_parity(name, text, payload, renderer, failures):
    """Texte et JSON doivent décrire le même read model, sans divergence."""
    try:
        decoded = json.loads(payload)
    except json.JSONDecodeError:
        failures.append(f"{name}: la sortie --json n'est pas du JSON")
        return
    if renderer(decoded).strip() != text.strip():
        failures.append(f"{name}: le texte ne se redérive pas du read model JSON")
    for secret in FORBIDDEN:
        if secret in payload or secret in text:
            failures.append(f"{name}: une référence de compte est exposée ({secret})")


def _scenario(lines, failures, *, title, runtime_root, mission_id, expect_state,
              expect_cause=None):
    lines.append(f"=== {title} ===")
    text, view = _command("status", [mission_id, "--runtime-root", str(runtime_root)])
    payload, _ = _command(
        "status", [mission_id, "--runtime-root", str(runtime_root), "--json"])
    lines.append(f"  état          : {view['state']}")
    lines.append(f"  progression   : {view['progress']['completed']}"
                 f"/{view['progress']['total']} — "
                 f"{view['progress']['current_label'] or 'terminé'}")
    lines.append(f"  budget        : {view['budget']['spent']}"
                 f"/{view['budget']['total_invocations']} invocations")
    for model in view["models_used"]:
        lines.append(f"    {model['role']:<16} → {model['profile_id']}")
    lines.append(f"  prochaine     : [{view['next']['actor']}] "
                 f"{view['next']['action']}")
    if view["state"] != expect_state:
        failures.append(f"{title}: état {view['state']} au lieu de {expect_state}")
    if expect_cause is not None:
        observed = (view.get("blocked") or view.get("approval") or {})
        cause = observed.get("reason") or observed.get("stage_id")
        lines.append(f"  cause         : {cause}")
        if view.get("blocked") and view["blocked"]["reason"] != expect_cause:
            failures.append(
                f"{title}: cause {view['blocked']['reason']} au lieu de {expect_cause}")
    for section in STATUS_SECTIONS:
        if section not in text:
            failures.append(f"{title}: la section {section} manque dans status")
    _check_parity(f"{title}/status", text, payload, render.render_mission, failures)

    deep_text, deep = _command(
        "inspect", [mission_id, "--runtime-root", str(runtime_root)])
    deep_payload, _ = _command(
        "inspect", [mission_id, "--runtime-root", str(runtime_root), "--json"])
    for section in SECTIONS:
        if section not in deep_text:
            failures.append(f"{title}: la section {section} manque dans inspect")
    _check_parity(f"{title}/inspect", deep_text, deep_payload,
                  render.render_inspection, failures)
    invocations = [
        item for entry in deep["model_intelligence"] for item in entry["invocations"]
    ]
    roles = sorted({item["execution_role"] for item in invocations})
    lines.append(f"  rôles inspectés: {roles}")
    recorded = [item for item in invocations if item["selection"]["recorded"]]
    lines.append(f"  décisions de sélection tracées : {len(recorded)}"
                 f"/{len(invocations)}")
    if invocations and not roles:
        failures.append(f"{title}: inspect n'expose aucun rôle d'exécution")
    lines.append(f"  budget inspecté: plafond={deep['budget']['ceiling_invocations']} "
                 f"consommé={deep['budget']['consumed_invocations']} "
                 f"réserve={deep['budget']['mandatory_verification_reserve']}")
    lines.append("")
    return view, deep


def main() -> int:
    failures: list[str] = []
    lines: list[str] = []
    potato._PROFILE_OVERRIDE = dict(base.INVENTORY)

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        runtime_root = root / "runtime"
        runtime_root.mkdir()
        (runtime_root / "governor.json").write_text(json.dumps({
            "run": {"invocations": 10, "concurrency": 4, "retries": 0},
            "adhoc": {"invocations": 1}, "planning": {"invocations": 1},
        }))

        with mock.patch.object(runner, "_build_command", base._fake_command), \
             mock.patch.object(runner, "_cli_version", return_value="preflight"), \
             mock.patch.object(potato, "_active_registry", return_value=None), \
             mock.patch.object(potato, "_performance_snapshot", base._snapshot):

            # 1. `potato run` de bout en bout sur une demande naturelle.
            workspace, head = base._workspace(root, "natural")
            text, outcome = _capture(potato.run_mission_command, [
                "explique comment ce module compte les incréments",
                "--workspace", str(workspace),
                "--runtime-root", str(runtime_root), "--budget", "8",
                "--verification-reserve", "1",
            ])
            lines.append("=== potato run (demande naturelle) ===")
            for line in text.splitlines():
                if line.strip():
                    lines.append(f"  {line}")
            if "MISSION" not in text:
                failures.append("run: l'en-tête de mission manque")
            if '"tasks"' in text or '"spec_digest"' in text:
                failures.append("run: un dump interne pollue le journal compact")
            natural_id = None
            with SQLiteStore(runtime_root / "runtime.db") as store:
                natural_id = store.list_missions()[0]["id"]
            lines.append("")

            _scenario(lines, failures, title="mission analytique",
                      runtime_root=runtime_root, mission_id=natural_id,
                      expect_state="DONE")

            # 2. Mission écrivante vérifiée : livraison en attente d'un humain.
            workspace, head = base._workspace(root, "fix")
            plan = base._mission("corrige ce bug de compteur", workspace, head,
                                 task_type="bug_fix", methodology="bug-fix",
                                 write_intent=True)
            base._drive(runtime_root, workspace, plan, recipes=base.RECIPES)
            view, _ = _scenario(
                lines, failures, title="mission écrivante (NEEDS_APPROVAL)",
                runtime_root=runtime_root, mission_id=plan.id,
                expect_state="NEEDS_APPROVAL")
            approval = view["approval"] or {}
            for key in ("ready", "approval_required", "why", "effect", "resume"):
                if not approval.get(key):
                    failures.append(f"NEEDS_APPROVAL: le champ {key} est vide")
            if not str(approval.get("resume", "")).startswith("potato resume "):
                failures.append("NEEDS_APPROVAL: la commande de reprise est absente")

            # 3. Vérification impossible : réparation puis blocage nommé.
            workspace, head = base._workspace(root, "blocked")
            plan = base._mission("corrige ce bug impossible", workspace, head,
                                 task_type="bug_fix", methodology="bug-fix",
                                 write_intent=True)
            base._drive(runtime_root, workspace, plan,
                        recipes=base.FAILING_RECIPES)
            view, deep = _scenario(
                lines, failures, title="mission bloquée (verification_failed)",
                runtime_root=runtime_root, mission_id=plan.id,
                expect_state="BLOCKED", expect_cause="verification_failed")
            blocked = view["blocked"] or {}
            if "internal_error" in json.dumps(blocked):
                failures.append("BLOCKED: `internal_error` masque une cause précise")
            if not blocked.get("what_succeeded"):
                failures.append("BLOCKED: aucun travail utile n'est reconnu")
            if not blocked.get("evidence"):
                failures.append("BLOCKED: aucune preuve n'est référencée")
            lines.append(f"  réparations   : {deep['orchestration']['repairs_executed']}"
                         f"/{deep['orchestration']['maximum_repairs']}")
            lines.append("")

            # 4. Swarm de spécialistes : planifiés et exécutés doivent se lire.
            workspace, head = base._swarm_workspace(root, "swarm")
            objective = ("pourquoi cette api devient lente quand la base de "
                         "données est sollicitée en concurrence ?")
            decision, units, _ = potato._decompose(objective, str(workspace), False)
            from mission import MissionBudget, compile_mission
            from uuid import uuid4

            plan = compile_mission(
                mission_id=str(uuid4()), objective=objective,
                workspace=str(workspace), base_commit=head,
                task_type="investigation", methodology="figure-it-out",
                write_intent=False, permissions=["read_workspace"],
                budget=MissionBudget(total_invocations=10, verification_reserve=1),
                specialist_units=units, swarm_decision=decision.as_dict(),
            )
            base._drive(runtime_root, workspace, plan)
            view, deep = _scenario(
                lines, failures, title="mission swarm",
                runtime_root=runtime_root, mission_id=plan.id, expect_state="DONE")
            stage = deep["orchestration"]["stages"][0]
            executed = [unit for unit in stage["specialists_planned"]
                        if unit.get("executed") is True]
            lines.append(f"  spécialistes  : planifiés={len(stage['specialists_planned'])}"
                         f" observés={len(stage['specialists_observed'])}"
                         f" exécutés={len(executed)}")
            lines.append(f"  par unité     : "
                         f"{[(u.get('id'), u.get('executed'), u.get('observed_output')) for u in stage['specialists_planned']]}")
            lines.append(f"  lentilles     : "
                         f"{[item.get('axis_id') for item in deep['orchestration']['exploration_lenses']]}")
            if not stage["specialists_planned"]:
                failures.append("swarm: aucun spécialiste planifié dans inspect")
            if not executed:
                failures.append("swarm: aucun spécialiste exécuté dans inspect")
            outputs = {unit.get("observed_output")
                       for unit in stage["specialists_planned"]}
            if outputs == {"produced"}:
                failures.append(
                    "swarm: la panne d'un spécialiste ne se distingue pas de "
                    "ses résultats utiles")
            lines.append("")

            # 5. Crash puis reprise : l'état lu reste cohérent et reprenable.
            workspace, head = base._workspace(root, "recovery")
            plan = base._mission("corrige ce bug de compteur", workspace, head,
                                 task_type="bug_fix", methodology="bug-fix",
                                 write_intent=True)
            with SQLiteStore(runtime_root / "runtime.db") as store:
                store.create_mission(plan.id, plan.objective, plan.as_dict(),
                                     plan.digest, [s.id for s in plan.stages])
                store.set_mission_state(plan.id, "running")
            lines.append("=== crash avant le settle ===")
            text, view = _command(
                "status", [plan.id, "--runtime-root", str(runtime_root)])
            lines.append(f"  état relu     : {view['state']}")
            lines.append(f"  étape courante: {view['progress']['current_stage']}")
            if view["state"] != "RUNNING":
                failures.append("recovery: l'état après crash n'est pas RUNNING")
            resumed_text, resumed = _command(
                "resume", [plan.id, "--runtime-root", str(runtime_root)])
            lines.append(f"  après reprise : {resumed['state']}")
            if resumed["state"] == "RUNNING":
                failures.append("recovery: la reprise laisse la mission non terminale")
            for section in STATUS_SECTIONS:
                if section not in resumed_text:
                    failures.append(f"recovery: la section {section} manque")
            lines.append("")

            # 6. Panne fournisseur : jamais transformée en modèle incapable.
            def _dead_provider(invocation, execution_context):
                command, environment, shell = base._fake_command(
                    invocation, execution_context)
                # Message reconnu par la taxonomie existante : c'est bien une
                # panne d'infrastructure, pas un modèle jugé incapable.
                return ([sys.executable, "-c",
                         "import sys;"
                         " sys.stderr.write('service_unavailable: HTTP 503 from"
                         " the provider endpoint');"
                         " raise SystemExit(70)"], environment, shell)

            workspace, head = base._workspace(root, "provider-down")
            plan = base._mission("corrige ce bug pendant la panne", workspace, head,
                                 task_type="bug_fix", methodology="bug-fix",
                                 write_intent=True)
            with mock.patch.object(runner, "_build_command", _dead_provider):
                base._drive(runtime_root, workspace, plan, recipes=base.RECIPES)
            text, view = _command(
                "status", [plan.id, "--runtime-root", str(runtime_root)])
            lines.append("=== panne fournisseur ===")
            lines.append(f"  état          : {view['state']}")
            blocked = view.get("blocked") or {}
            lines.append(f"  cause         : {blocked.get('reason')}")
            lines.append(f"  détail        : {blocked.get('detail')}")
            if view["state"] != "BLOCKED":
                failures.append("panne fournisseur: la mission n'est pas bloquée")
            if blocked.get("reason") != "provider_unavailable":
                failures.append(
                    f"panne fournisseur: cause {blocked.get('reason')} au lieu de "
                    "provider_unavailable")
            for word in ("incapable", "unable", "bad model"):
                if word in json.dumps(blocked):
                    failures.append(
                        "panne fournisseur: la vue met en cause le modèle")
            lines.append("")

            # 7. Annulation : le chemin sûr existant, lu par la vue produit.
            workspace, head = base._workspace(root, "cancel")
            plan = base._mission("corrige ce bug puis annule", workspace, head,
                                 task_type="bug_fix", methodology="bug-fix",
                                 write_intent=True)
            with SQLiteStore(runtime_root / "runtime.db") as store:
                store.create_mission(plan.id, plan.objective, plan.as_dict(),
                                     plan.digest, [s.id for s in plan.stages])
            text, view = _command(
                "cancel", [plan.id, "--runtime-root", str(runtime_root)])
            lines.append("=== annulation ===")
            lines.append(f"  état          : {view['state']}")
            lines.append(f"  reprise       : "
                         f"{(view['blocked'] or {}).get('can_resume')}")
            if view["state"] != "CANCELLED":
                failures.append("cancel: la mission n'est pas annulée")

            # 8. Catalogues et liste des missions.
            lines.append("")
            lines.append("=== catalogues ===")
            # Les catalogues décrivent l'inventaire réel de l'installation :
            # l'inventaire simulé de ce préflight est retiré le temps de les lire.
            simulated = potato._PROFILE_OVERRIDE
            potato._PROFILE_OVERRIDE = None
            models_text, models = _command("models", [])
            models_payload, _ = _command("models", ["--json"])
            _check_parity("models", models_text, models_payload,
                          render.render_models, failures)
            statuses = sorted({
                role["status"] for profile in models["profiles"]
                for role in profile["roles"]
            })
            lines.append(f"  profils       : "
                         f"{[item['profile_id'] for item in models['profiles']]}")
            lines.append(f"  statuts de rôle: {statuses}")
            if "measured" not in statuses:
                failures.append("models: aucune mesure n'apparaît")
            if not {"declared", "insufficient_data"} & set(statuses):
                failures.append("models: rien ne distingue le déclaré du mesuré")

            capabilities_text, capabilities = _command("capabilities", [])
            capabilities_payload, _ = _command("capabilities", ["--json"])
            _check_parity("capabilities", capabilities_text, capabilities_payload,
                          render.render_capabilities, failures)
            observed = sorted({
                item["status"] for group in capabilities["groups"]
                for item in group["capabilities"]
            })
            lines.append(f"  capacités     : {observed}")
            if not all(item["why"] for group in capabilities["groups"]
                       for item in group["capabilities"]):
                failures.append("capabilities: une capacité n'a pas de raison")

            potato._PROFILE_OVERRIDE = simulated
            runs_text, runs = _command("runs", ["--runtime-root", str(runtime_root)])
            runs_payload, _ = _command(
                "runs", ["--runtime-root", str(runtime_root), "--json"])
            _check_parity("runs", runs_text, runs_payload,
                          render.render_mission_list, failures)
            lines.append(f"  missions      : {runs['total']}")
            observed_states = sorted({item["state"] for item in runs["missions"]})
            lines.append(f"  états observés: {observed_states}")
            if runs["total"] < 6:
                failures.append("runs: toutes les missions ne sont pas listées")

    print("\n".join(lines))
    if failures:
        print("PREFLIGHT PRODUCT UX BLOQUÉ")
        for item in failures:
            print(f"  - {item}")
        return 1
    print("PREFLIGHT PRODUCT UX OK — aucune invocation fournisseur réelle")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
