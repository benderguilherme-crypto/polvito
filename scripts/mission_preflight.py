#!/usr/bin/env python3
"""Préflight Mission Mode : la chaîne complète, zéro fournisseur.

Le seul élément remplacé est le binaire du fournisseur : tout le reste est le
vrai plan de contrôle — classification, MissionPlan figé, compilation des
méthodologies, governor, admission, identité de processus, artefacts,
vérification, réparation, conclusion, reprise.

Le faux fournisseur répond selon le rôle demandé dans le prompt, écrit dans le
workspace isolé quand il est writer, et n'a aucun nom de modèle réel.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock
from uuid import uuid4

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import potato  # noqa: E402
import runner  # noqa: E402
from mission import MissionBudget, compile_mission  # noqa: E402
from mission_runner import MissionRunner  # noqa: E402
from store import SQLiteStore  # noqa: E402


def _profile(profile_id, family, *, writer):
    state = "validated" if writer else "rejected"
    return {
        "id": profile_id, "adapter": f"adapter-{family}", "model": f"model-{family}",
        "family": family, "auth_ref": f"auth-{profile_id}",
        "options": {
            "available": True,
            "quota": {"max_concurrency": 2, "account_max_concurrency": 2,
                      "max_retries": 0, "backoff_seconds": 0},
            "qualifications": {
                key: 0.5 for key in (
                    "general", "investigation", "bug_fix", "feature", "review",
                    "judge", "synthesis", "architecture", "planning",
                )
            },
        },
        "capabilities": {
            "read_workspace": "validated", "structured_output": "validated",
            "review": "validated", "judge": "validated",
            "write_isolated_workspace": state, "execute_commands": state,
            "write_code": state,
        },
    }


INVENTORY = {
    "profile-north": _profile("profile-north", "family-north", writer=False),
    "profile-south": _profile("profile-south", "family-south", writer=True),
    "profile-east": _profile("profile-east", "family-east", writer=False),
}


SPECIALIST_SCRIPT = {
    "persistence": {
        "findings": ["the cache entry is never rewritten after a restart"],
        "evidence": ["store.py:12"],
        "unknowns": ["whether the schema migration ran"],
    },
    "concurrency": {
        "findings": ["the lock is released before the write completes"],
        "evidence": ["worker.py:8"],
        "ruled_out": ["the cache entry is never rewritten after a restart"],
        "remaining_gap": "no reproduction under real parallel load",
    },
    "external_api": {"findings": [], "evidence": [], "unknowns": ["nothing observable"]},
}
FAILING_SPECIALIST = "external_api"


def _canned_output(prompt: str) -> tuple[str, bool]:
    """Réponse structurée du faux fournisseur, choisie par le rôle du prompt."""
    # Le brief d'un spécialiste voyage comme chaîne JSON imbriquée : ses
    # guillemets sont échappés dans le prompt final.
    plain = prompt.replace("\\", "")

    def has(role):
        return f'"role": "{role}"' in plain or f'"execution_role": "{role}"' in plain

    # Le prompt de synthèse cite les identifiants des spécialistes : il doit
    # donc être reconnu avant eux, sinon la synthèse répond comme un spécialiste.
    if "Potato readonly swarm synthesizer" in plain:
        return json.dumps({
            "agreements": ["the write path is the suspect area"],
            "conflicts": ["concurrency ruled out what persistence reports"],
            "missing_coverage": ["no reproduction under real parallel load"],
            "key_findings": ["the lock is released before the write completes"],
            "recommendation": "instrument the write path under contention",
        }), False
    for specialist_id, payload in SPECIALIST_SCRIPT.items():
        if f'"specialist_id": "{specialist_id}"' in plain:
            if specialist_id == FAILING_SPECIALIST:
                # Panne fournisseur simulée : sortie vide, jamais une note métier.
                return "", False
            return json.dumps(payload), False

    if has("final_verifier"):
        return json.dumps({"verdict": "passed", "findings": [],
                           "evidence": ["module.py"]}), False
    if has("repair_producer"):
        return json.dumps({"summary": "repaired", "evidence": ["module.py"],
                           "changes": ["module.py"]}), False
    if has("how_synthesizer"):
        return json.dumps({"architecture": [], "flow": [], "contracts": [],
                           "evidence": ["module.py"], "unknowns": [],
                           "summary": "synthesized",
                           "key_concepts": ["counter (module.py)"]}), False
    if has("causal_synthesizer"):
        return json.dumps({"established_facts": ["the counter never resets"],
                           "hypotheses": [], "proven_historical_reasons": [],
                           "plausible_reasons": [], "unknowns": [],
                           "evidence": ["module.py"],
                           "conclusion": "the reset path is missing",
                           "sources_consulted": ["code: module.py"]}), False
    if has("explorer"):
        return json.dumps({"findings": ["reset is never called"],
                           "evidence": ["module.py"], "unknowns": []}), False
    if has("investigator") or has("architecture_analyst"):
        return json.dumps({"facts": ["reset is never called"], "hypotheses": [],
                           "historical_reasons": [], "plausible_reasons": [],
                           "unknowns": [], "evidence": ["module.py"]}), False
    if has("arena_candidate"):
        return json.dumps({"approach": "durable log", "assumptions": [],
                           "trade_offs": [], "evidence": ["module.py"]}), False
    if has("arena_judge"):
        return json.dumps({"winner": "candidate_A", "reasons": ["clearer recovery"],
                           "evidence": ["module.py"]}), False
    # Écriture : le writer modifie réellement son workspace isolé.
    return "applied the missing reset", True


def _fake_command(invocation, execution_context):
    """Remplace le binaire fournisseur par un processus local inoffensif."""
    output, writes = _canned_output(invocation.prompt)
    script = ["import pathlib, sys"]
    if writes:
        script.append(
            "p = pathlib.Path('module.py');"
            " p.write_text(p.read_text() + '\\nRESET = True\\n')"
        )
    script.append(f"sys.stdout.write({output!r})")
    # Le vrai constructeur de commande crée ce répertoire avant de lancer ;
    # sans cela le processus échoue par intermittence, et la panne serait
    # imputée au spécialiste au lieu du double.
    temporary = Path(execution_context.log_dir) / "tmp"
    temporary.mkdir(parents=True, exist_ok=True)
    environment = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(Path.home()),
        "TMPDIR": str(temporary),
    }
    return [sys.executable, "-c", "\n".join(script)], environment, False


def _workspace(root: Path, name: str) -> tuple[Path, str]:
    workspace = root / name
    workspace.mkdir(parents=True)
    (workspace / "module.py").write_text(
        "COUNTER = 0\n\n\ndef bump():\n    global COUNTER\n    COUNTER += 1\n",
        encoding="utf-8",
    )
    (workspace / "check.py").write_text(
        "import module\nassert hasattr(module, 'RESET'), 'reset is missing'\n",
        encoding="utf-8",
    )
    for command in (("init", "-q"), ("add", "-A")):
        subprocess.run(["git", *command], cwd=workspace, check=True)
    subprocess.run(
        ["git", "-c", "user.email=a@b", "-c", "user.name=t", "commit", "-q", "-m", "base"],
        cwd=workspace, check=True,
    )
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=workspace,
                          check=True, capture_output=True, text=True).stdout.strip()
    return workspace, head


def _swarm_workspace(root: Path, name: str) -> tuple[Path, str]:
    """Trois axes réellement distincts, chacun dans sa propre matière."""
    workspace = root / name
    workspace.mkdir(parents=True)
    (workspace / "store.py").write_text(
        "import sqlite3\n\n\ndef save(row):\n"
        "    connection = sqlite3.connect('app.db')\n"
        "    connection.execute('INSERT INTO jobs VALUES (?)', (row,))\n"
        "    connection.commit()\n",
        encoding="utf-8",
    )
    (workspace / "worker.py").write_text(
        "import threading\n\nLOCK = threading.Lock()\n\n\n"
        "def run(job):\n    with LOCK:\n        pass\n    return job\n",
        encoding="utf-8",
    )
    (workspace / "api_client.py").write_text(
        "import requests\n\n\ndef fetch(url):\n"
        "    return requests.get(url, timeout=5).json()\n",
        encoding="utf-8",
    )
    for command in (("init", "-q"), ("add", "-A")):
        subprocess.run(["git", *command], cwd=workspace, check=True)
    subprocess.run(
        ["git", "-c", "user.email=a@b", "-c", "user.name=t", "commit", "-q", "-m", "base"],
        cwd=workspace, check=True,
    )
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=workspace,
                          check=True, capture_output=True, text=True).stdout.strip()
    return workspace, head


def _swarm_report(runtime_root: Path, outcome) -> dict | None:
    """Relit le rapport mécanique persisté par l'exécution du swarm."""
    import sqlite3

    run_ids = [item.run_id for item in outcome.stages if item.run_id]
    if not run_ids:
        return None
    connection = sqlite3.connect(
        f"file:{runtime_root / 'runtime.db'}?mode=ro", uri=True
    )
    try:
        rows = connection.execute(
            "SELECT payload_json FROM events WHERE run_id IN "
            f"({','.join('?' * len(run_ids))}) AND event_type LIKE 'swarm%'",
            run_ids,
        ).fetchall()
    except sqlite3.Error:
        return None
    finally:
        connection.close()
    for (payload,) in rows:
        data = json.loads(payload)
        synthesis = data.get("synthesis") or {}
        if isinstance(synthesis, dict) and synthesis.get("mechanical_report"):
            return synthesis["mechanical_report"]
    # Le rapport de synthèse est gelé tel quel : il porte le rapport mécanique
    # à sa racine, à côté du texte produit par le synthétiseur.
    for path in sorted((runtime_root / "reports").rglob("result.json")):
        data = json.loads(path.read_text())
        if isinstance(data, dict) and isinstance(data.get("mechanical_report"), dict):
            return data["mechanical_report"]
    return None


def _mission(objective, workspace, head, *, task_type, methodology, write_intent,
             budget=10, reserve=1):
    return compile_mission(
        mission_id=str(uuid4()), objective=objective, workspace=str(workspace),
        base_commit=head, task_type=task_type, methodology=methodology,
        write_intent=write_intent,
        permissions=(["read_workspace", "write_isolated_workspace",
                      "execute_commands", "write_code"] if write_intent
                     else ["read_workspace"]),
        budget=MissionBudget(total_invocations=budget, verification_reserve=reserve),
    )


RECIPES = [{
    "id": "reset-present", "command": [sys.executable, "check.py"],
    "expect": "success", "required": True,
}]

# Une recette qui échoue toujours : elle force le chemin de réparation.
FAILING_RECIPES = [{
    "id": "impossible", "command": [sys.executable, "-c", "raise SystemExit(1)"],
    "expect": "success", "required": True,
}]


def _measurement(profile_id, role, ok, task_fail):
    samples = ok + task_fail
    return {
        "profile_id": profile_id, "provider_id": f"provider-{profile_id}",
        "dimension": "role", "key": role, "sample_count": samples,
        "success_count": ok, "task_failure_count": task_fail,
        "infra_failure_count": 0,
        "success_rate": round(ok / samples, 6), "mean_duration_seconds": 1.0,
        "status": "measured",
        "provenance": {"record_count": samples, "digest": "0" * 64},
    }


def _snapshot():
    """Mesures fictives : chaque rôle a un gagnant différent et admissible."""
    from performance import PerformanceSnapshot

    return PerformanceSnapshot({"min_samples": 3, "qualifications": [
        _measurement("profile-north", "investigation", 38, 2),
        _measurement("profile-south", "investigation", 18, 22),
        _measurement("profile-east", "investigation", 19, 21),
        _measurement("profile-east", "review", 37, 3),
        _measurement("profile-north", "review", 17, 23),
        _measurement("profile-south", "review", 18, 22),
        # Seul `profile-south` sait écrire : la mesure ne peut pas le contourner.
        _measurement("profile-south", "bug_fix", 36, 4),
    ]})


def _recorded_roles(runtime_root):
    """Rôles réellement enregistrés jusqu'à l'observation fournisseur."""
    import sqlite3
    from collections import Counter

    database = runtime_root / "governor.db"
    if not database.exists():
        return Counter()
    connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    try:
        rows = connection.execute(
            "SELECT observation_json FROM provider_observations"
        ).fetchall()
    finally:
        connection.close()
    return Counter(
        (json.loads(row[0]).get("role"), json.loads(row[0]).get("profile_id"))
        for row in rows
    )


def _drive(runtime_root, workspace, plan, *, recipes=None, approvals=()):
    with SQLiteStore(runtime_root / "runtime.db") as store:
        runner_ = MissionRunner(
            store,
            stage_runner=potato._mission_stage_runner(
                runtime_root, str(workspace), recipes
            ),
            stage_resumer=potato._mission_stage_resumer(runtime_root),
            approvals=approvals,
        )
        outcome = runner_.start(plan)
        return outcome, runner_.status(plan.id)


def _resume(runtime_root, workspace, mission_id, *, recipes=None):
    with SQLiteStore(runtime_root / "runtime.db") as store:
        runner_ = MissionRunner(
            store,
            stage_runner=potato._mission_stage_runner(
                runtime_root, str(workspace), recipes
            ),
            stage_resumer=potato._mission_stage_resumer(runtime_root),
        )
        return runner_.resume(mission_id), runner_.status(mission_id)


def main() -> int:
    failures: list[str] = []
    lines: list[str] = []
    potato._PROFILE_OVERRIDE = dict(INVENTORY)

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        runtime_root = root / "runtime"
        runtime_root.mkdir()
        (runtime_root / "governor.json").write_text(json.dumps({
            # La concurrence doit couvrir le fan-out planifié : sinon un
            # spécialiste est refusé à l'admission et le préflight mesure la
            # configuration du governor au lieu du swarm.
            "run": {"invocations": 10, "concurrency": 4, "retries": 0},
            "adhoc": {"invocations": 1}, "planning": {"invocations": 1},
        }))

        with mock.patch.object(runner, "_build_command", _fake_command), \
             mock.patch.object(runner, "_cli_version", return_value="preflight"), \
             mock.patch.object(potato, "_active_registry", return_value=None), \
             mock.patch.object(potato, "_performance_snapshot", _snapshot):

            # 1. Mission analytique : une seule étape, aucune prétention de livraison.
            workspace, head = _workspace(root, "analysis")
            plan = _mission("explique comment ce module compte", workspace, head,
                            task_type="investigation", methodology="how",
                            write_intent=False)
            lines.append(f"=== mission analytique ({plan.id[:8]}) ===")
            lines.append(f"  étapes planifiées : {[s.id for s in plan.stages]}")
            outcome, status = _drive(runtime_root, workspace, plan)
            lines.append(f"  issue             : {outcome.status} "
                         f"cause={outcome.cause or '-'}")
            lines.append(f"  invocations       : {outcome.invocations}")
            for item in outcome.stages:
                lines.append(f"   - {item.stage_id:12s} run={item.run_id} "
                             f"succès={item.succeeded} cause={item.cause or '-'}")
            for profile in status["profiles"]:
                lines.append(f"     rôle {str(profile['role']):18s} "
                             f"→ {profile['profile_id']}")
            if outcome.status != "done":
                failures.append(f"mission analytique: {outcome.status}/{outcome.cause}")
            if outcome.detail.get("delivery_applicable"):
                failures.append("une analyse readonly prétend livrer")
            lines.append("")

            # 2. Mission écrivante : comprendre, implémenter, vérifier.
            workspace, head = _workspace(root, "fix")
            plan = _mission("corrige ce bug de compteur", workspace, head,
                            task_type="bug_fix", methodology="bug-fix",
                            write_intent=True)
            lines.append(f"=== mission écrivante ({plan.id[:8]}) ===")
            lines.append(f"  étapes planifiées : {[s.id for s in plan.stages]}")
            lines.append(f"  plan figé         : {plan.digest}")
            outcome, status = _drive(runtime_root, workspace, plan, recipes=RECIPES)
            lines.append(f"  issue             : {outcome.status} "
                         f"cause={outcome.cause or '-'}")
            lines.append(f"  invocations       : {outcome.invocations}")
            for item in outcome.stages:
                conclusion = item.conclusion or {}
                lines.append(
                    f"   - {item.stage_id:12s} succès={item.succeeded} "
                    f"execution={conclusion.get('execution')} "
                    f"result={(conclusion.get('result') or {}).get('status')} "
                    f"cause={item.cause or '-'}"
                )
            roles = {profile["role"] for profile in status["profiles"]}
            lines.append(f"  rôles exécutés    : {sorted(roles)}")
            if outcome.status != "needs_approval":
                failures.append(
                    f"mission écrivante: issue {outcome.status}, attendu "
                    "needs_approval (changement vérifié mais non livré)"
                )
            if outcome.cause != "delivery_not_ready":
                failures.append(f"mission écrivante: cause {outcome.cause}")
            if not any(item.stage_id == "understand" for item in outcome.stages):
                failures.append("l'étape de compréhension n'a pas été composée")
            written = outcome.stages[-1].conclusion.get("delivery", {})
            lines.append(f"  livraison         : applicable={written.get('applicable')} "
                         f"status={written.get('status')}")
            lines.append("")

            # 3. Reprise : la même mission ne rejoue pas ce qui est terminé.
            lines.append("=== reprise ===")
            resumed, resumed_status = _resume(
                runtime_root, workspace, plan.id, recipes=RECIPES
            )
            lines.append(f"  issue après reprise: {resumed.status} "
                         f"cause={resumed.cause or '-'}")
            same = (
                resumed.status == outcome.status
                and [item.stage_id for item in resumed.stages]
                == [item.stage_id for item in outcome.stages]
                and [item.run_id for item in resumed.stages]
                == [item.run_id for item in outcome.stages]
            )
            lines.append(f"  invocations reprise: {resumed.invocations} "
                         f"(vs {outcome.invocations})")
            lines.append(f"  décision rejouée   : {same}")
            if not same:
                failures.append("la reprise ne rejoue pas la même mission")
            if resumed_status["plan_digest"] != plan.digest:
                failures.append("le plan figé a changé pendant la reprise")
            lines.append("")

            # 4. Approbation : une étape écrivante sous approbation ne lance rien.
            workspace, head = _workspace(root, "approval")
            guarded = compile_mission(
                mission_id=str(uuid4()), objective="corrige ce bug de compteur",
                workspace=str(workspace), base_commit=head, task_type="bug_fix",
                methodology="bug-fix", write_intent=True,
                permissions=["read_workspace", "write_isolated_workspace"],
                budget=MissionBudget(total_invocations=10, verification_reserve=1),
                approval_required=True,
            )
            lines.append(f"=== approbation ({guarded.id[:8]}) ===")
            held, held_status = _drive(runtime_root, workspace, guarded, recipes=RECIPES)
            lines.append(f"  issue             : {held.status} cause={held.cause or '-'}")
            lines.append(f"  étape en attente  : {held.detail.get('stage_id')}")
            lines.append(f"  reprise proposée  : {held.detail.get('resume_with')}")
            if held.status != "needs_approval":
                failures.append(f"approbation: issue {held.status}")
            if any(item.stage_id == "main" for item in held.stages):
                failures.append("une étape sous approbation a été lancée")
            lines.append("")

            # 5. Vérification impossible : la réparation existe, puis le blocage.
            workspace, head = _workspace(root, "repair")
            broken = _mission("corrige ce bug de compteur", workspace, head,
                              task_type="bug_fix", methodology="bug-fix",
                              write_intent=True, budget=14, reserve=1)
            lines.append(f"=== réparation ({broken.id[:8]}) ===")
            failed, _ = _drive(runtime_root, workspace, broken,
                               recipes=FAILING_RECIPES)
            attempted = [item.stage_id for item in failed.stages]
            lines.append(f"  étapes exécutées  : {attempted}")
            lines.append(f"  issue             : {failed.status} "
                         f"cause={failed.cause or '-'}")
            if failed.status != "blocked":
                failures.append(f"réparation: issue {failed.status}, attendu blocked")
            if attempted.count("repair") != 1:
                failures.append(
                    f"réparation lancée {attempted.count('repair')} fois, attendu 1"
                )
            if failed.cause not in {"verification_failed", "evidence_insufficient"}:
                failures.append(f"réparation: cause inattendue {failed.cause}")
            lines.append("")

            # 5bis. Swarm : décider, décomposer, exécuter en parallèle, synthétiser.
            workspace, head = _swarm_workspace(root, "swarm")
            objective = ("pourquoi cette api devient lente quand la base de "
                         "données est sollicitée en concurrence ?")
            decision, units, _ = potato._decompose(objective, str(workspace), False)
            lines.append("=== specialist swarm ===")
            lines.append(f"  décision          : {decision.as_dict()['swarm']}")
            lines.append(f"  raison            : {decision.reason}")
            for axis in decision.axes:
                lines.append(f"   - axe {axis.axis_id:14s} matière={list(axis.files)}")
            for axis_id, why in decision.rejected:
                lines.append(f"   - rejeté {axis_id:11s} {why}")
            if not decision.needed:
                failures.append("le swarm n'a pas été jugé utile sur trois axes réels")
            swarm_plan = compile_mission(
                mission_id=str(uuid4()), objective=objective,
                workspace=str(workspace), base_commit=head,
                task_type="investigation", methodology="figure-it-out",
                write_intent=False, permissions=["read_workspace"],
                budget=MissionBudget(total_invocations=10, verification_reserve=1),
                specialist_units=units, swarm_decision=decision.as_dict(),
            )
            lines.append(f"  étapes planifiées : {[s.id for s in swarm_plan.stages]}")
            lines.append(f"  spécialistes      : "
                         f"{[u['id'] for u in swarm_plan.stages[0].specialist_units]}")
            swarm_outcome, swarm_status = _drive(runtime_root, workspace, swarm_plan)
            lines.append(f"  issue             : {swarm_outcome.status} "
                         f"cause={swarm_outcome.cause or '-'}")
            lines.append(f"  invocations       : {swarm_outcome.invocations}")
            for profile in swarm_status["profiles"]:
                lines.append(f"   - {str(profile['role']):18s} → {profile['profile_id']}")
            report = _swarm_report(runtime_root, swarm_outcome)
            if report is None:
                failures.append("aucun rapport mécanique de swarm persisté")
            else:
                lines.append(f"  établis           : "
                             f"{[i['finding'] for i in report['established']]}")
                lines.append(f"  contradictions    : "
                             f"{[i['contradiction'] for i in report['contradictions']]}")
                lines.append(f"  apports uniques   : "
                             f"{[i['specialist_id'] for i in report['unique_contributions']]}")
                lines.append(f"  manques           : "
                             f"{[i['gap'] for i in report['gaps']]}")
                lines.append(f"  couverture        : {report['coverage']}")
                if not report["contradictions"]:
                    failures.append("une contradiction déclarée a été masquée")
                if FAILING_SPECIALIST not in report["coverage"]["failed"]:
                    failures.append("la panne d'un spécialiste n'est pas signalée")
                if report["coverage"]["failed_required"]:
                    failures.append("un spécialiste obligatoire a échoué sans blocage")
                if len(report["unique_contributions"]) < 2:
                    failures.append("moins de deux spécialistes ont apporté du distinct")
            if swarm_outcome.status != "done":
                failures.append(f"swarm: issue {swarm_outcome.status}")
            lines.append("")

            # 6. Les rôles canoniques atteignent réellement la mesure.
            lines.append("=== rôles enregistrés jusqu'à l'observation ===")
            recorded = _recorded_roles(runtime_root)
            for (role, profile_id), count in sorted(
                recorded.items(), key=lambda item: str(item[0])
            ):
                lines.append(f"  {str(role):20s} {str(profile_id):16s} ×{count}")
            observed_roles = {role for role, _ in recorded}
            if "worker" in observed_roles:
                failures.append("une invocation est encore enregistrée sous `worker`")
            if len(observed_roles - {None}) < 2:
                failures.append("les rôles ne sont pas segmentés dans les observations")
            chosen = {
                role: {profile for item_role, profile in recorded if item_role == role}
                for role in observed_roles
            }
            distinct = {next(iter(value)) for value in chosen.values() if len(value) == 1}
            lines.append(f"  profils distincts : {sorted(distinct)}")
            if len(distinct) < 2:
                failures.append(
                    "un seul profil pour tous les rôles : la mesure ne différencie rien"
                )
            lines.append("")

    print("\n".join(lines))
    if failures:
        print("PREFLIGHT BLOQUÉ")
        for item in failures:
            print(f"  - {item}")
        return 1
    print("PREFLIGHT OK — aucune invocation fournisseur")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
