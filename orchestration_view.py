"""Vue d'une orchestration : contrat avant le « oui », puis état durable de chaque objectif.

Tout est lu dans les preuves (contrat, tâches, événements, runs enfants, ledger du
governor, Git). « Terminé » ne confond jamais vérifié, appliqué, commité et fusionné.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import orchestration as orch
from orchestration_pr import describe as describe_pr


def plan_lines(plan: orch.Plan) -> list[str]:
    lines = [f"ORCHESTRATION — contrat {plan.plan_id[:8]} ({len(plan.objectives)} objectif(s))"]
    total = 0
    for item in plan.objectives:
        lines.append(f"  {item['id']}. /{item['method']} — {item['request']}")
        lines.append(f"     projet : {item['project']} @ {item['base_commit'][:12] or '?'} ; "
                     f"méthode : {item['methodology'] or '?'} ; "
                     + ("écrit : applique sa livraison vérifiée à ce projet"
                        if item["writer"] else "lecture seule"))
        if item.get("pr"):
            lines.append(f"     {describe_pr(item['pr'])} : le travail et ses preuves portent "
                         "sur ce commit exact ; si la PR change, ce « oui » ne vaut plus")
        if item["depends_on"]:
            lines.append(f"     attend le résultat vérifié de : {', '.join(item['depends_on'])}")
        if item["serialized_after"]:
            lines.append(f"     intégré après : {', '.join(item['serialized_after'])} (même "
                         "projet, une écriture à la fois)")
        lines.append(f"     part du plafond : {item['budget']} invocations + {item['probes']} "
                     "contrôle(s) de connexion")
        envelope = item.get("envelope") or {}
        if envelope.get("status") == "compiled":
            lines.append(
                f"     enveloppe vérifiée hors ligne : {envelope['planned']} tâche(s) de "
                f"modèle du parcours + {envelope['conditional']} de correction (seulement si la "
                f"vérification échoue, sans garantie, dans la limite de la part) ; "
                f"{envelope['holds']} commande(s) officielle(s) réservée(s) ; limite du "
                f"travail {envelope['work_limit']} (run {envelope['run_limit']})")
        elif envelope.get("status") == "undetermined":
            lines.append(f"     enveloppe non déterminable hors ligne ({envelope['reason']}) : "
                         "contrôlée au lancement")
        if item["gate"]:
            options = "; ".join(f"« {key} » : {effect}"
                                for key, effect in item["gate"]["options"].items())
            lines.append(f"     décision requise avant lancement : « {item['gate']['question']}"
                         f" » — {options}")
        frozen = (item.get("preferences") or {}).get("items") or []
        if frozen:
            # Préférences du projet de cet objectif, figées dans le contrat.
            lines.append("     préférences figées (présentation seulement) : " + " ; ".join(
                f"« {entry['text']} » (v{entry['version']}, #{entry['id']})"
                for entry in frozen))
        total += item["budget"] + item["probes"]
    lines.append(f"Profils autorisés : {', '.join(plan.pool)}")
    lines.append(f"Plafond global : {plan.cap} invocations (modèles et commandes des travaux, "
                 f"contrôles de connexion et reprises compris) ; somme des parts : {total} — "
                 "une part non dépensée revient au plafond ; parallélisme : "
                 f"{plan.parallel} objectif(s) à la fois")
    if plan.max_duration_seconds:
        from orchestration_campaign import describe_duration

        lines.append(f"Durée maximale : {describe_duration(plan.max_duration_seconds)} ; "
                     "échéance fixée au lancement, jamais repoussée par une reprise. Passée "
                     "l'échéance, aucun objectif ne démarre ni ne reprend, un travail en cours "
                     "est mis en pause (reprenable à part).")
    lines.append("Décisions déjà nécessaires : " + ("; ".join(plan.decisions_needed)
                                                   or "aucune"))
    lines.append(f"Consignes v1 : {plan.guidance or '(aucune)'}")
    if plan.state == orch.PREPARED:
        lines.append("Ce « oui » autorise ces exécutions, chacune vérifiée par Polvito. Il "
                     "n'autorise ni /commit, ni /publish, ni /merge, et ne répond à aucune "
                     "question à ta place.")
    else:
        lines.append(f"Contrat non lancé ({plan.state}) : " + "; ".join(plan.reasons))
    return lines


def _committed(project: str, files: dict[str, str | None]) -> str:
    """Commité seulement si HEAD contient exactement le contenu livré (empreintes)."""

    import hashlib
    import subprocess

    if not files:
        return "sans objet"
    for path, digest in files.items():
        shown = subprocess.run(["git", "-C", project, "show", f"HEAD:{path}"],
                               capture_output=True, check=False)
        if digest is None:
            if shown.returncode == 0:
                return "non (suppression livrée absente de HEAD)"
        elif shown.returncode != 0 or hashlib.sha256(shown.stdout).hexdigest() != digest:
            return "non (livraison non commitée)"
    return "oui (HEAD contient le contenu livré)"


def objective_states(store: Any, run: Any, runtime_root: Path) -> list[dict[str, Any]]:
    import run_pause
    from models import TaskState
    from process_identity import _persisted_process_status

    tasks, events = store.list_tasks(run.id), store.list_events(run.id)
    asked = orch.questions(tasks, events)
    open_questions = {item["objective"]: item for item in asked if "answer" not in item}
    answered: dict[str, list[dict[str, Any]]] = {}
    for item in asked:
        if "answer" in item:
            answered.setdefault(item["objective"], []).append(item)
    skipped = {event.payload["objective"]: event.payload for event in events
               if event.event_type == orch.SKIPPED_EVENT}
    parent_paused = run_pause.pause_state(events) is not None
    finished: set[str] = set()
    rows = []
    for item in run.spec["orchestration"]["objectives"]:
        identifier = item["id"]
        task = store.get_task_by_step(run.id, item["task"])
        result = orch.outcome(events, identifier)
        launched = orch.launches(events, identifier)
        child = launched[-1]["child_run_id"] if launched else None
        row = {"id": identifier, "method": item["method"], "project": item["project"],
               "depends_on": item["depends_on"],
               "pr": item.get("pr"), "answered": answered.get(identifier, []),
               "child": child, "outcome": result, "question": open_questions.get(identifier),
               "guidance_version": launched[0].get("guidance_version") if launched else None}
        if identifier in skipped:
            row["state"], row["why"] = "cancelled", skipped[identifier]["reason"]
        elif result:
            row["state"] = result["status"]
        elif identifier in open_questions:
            row["state"] = "awaiting_decision"
        elif launched:
            alive = (_persisted_process_status(launched[-1].get("process") or {})
                     == "process_identity_match" or run_pause.executing(runtime_root, child))
            child_events = store.list_events(child) if store.connection.execute(
                "SELECT 1 FROM runs WHERE id = ?", (child,)).fetchone() else []
            row["state"] = ("running" if alive else
                            "paused" if parent_paused or run_pause.pause_state(child_events)
                            else "pending")
        elif task.state is TaskState.RUNNING:
            row["state"] = "running"
        else:
            needed = item["depends_on"]
            row["state"] = ("ready" if all(parent in finished for parent in needed)
                            and run.state.value not in {"finished", "cancelled"}
                            else "pending")
        if row["state"] == "done":
            finished.add(identifier)
        rows.append(row)
    return rows


def status_lines(runtime_root: Path, plan_id: str) -> list[str]:
    from orchestration_driver import committed
    from store import SQLiteStore

    import orchestration_pr

    with SQLiteStore(Path(runtime_root) / "runtime.db", initialize=False) as store:
        run = store.get_run(plan_id)
        for item in run.spec["orchestration"]["objectives"]:
            # Un résultat lié à une PR qui a changé depuis est périmé, et tracé comme tel.
            orchestration_pr.revalidate(store, plan_id, item)
        events = store.list_events(plan_id)
        rows = objective_states(store, run, runtime_root)
        spent = orch.consumption(runtime_root, events)
        engaged = committed(runtime_root, events)
        versions = orch.guidance_versions(run.spec, events)
    cap = run.spec["orchestration"]["cap"]
    lines = [f"ORCHESTRATION {plan_id[:8]} — programme {run.state.value}"]
    for row in rows:
        label = orch.STATE_LABELS[row["state"]]
        lines.append(f"  {row['id']}. /{row['method']} — {label}"
                     + (f" ({row['why']})" if row.get("why") else ""))
        if row["child"] and row["child"] != "-":
            lines.append(f"     preuves : run {row['child']} (potato report {row['child']})"
                         + (f" ; consignes v{row['guidance_version']}"
                            if row["guidance_version"] else ""))
        frozen = (orch.objective_of(run.spec, row["id"]).get("preferences") or {}) \
            .get("items") or []
        if frozen:
            lines.append("     préférences figées dans le contrat : " + " ; ".join(
                f"« {entry['text']} » (v{entry['version']})" for entry in frozen))
        result = row["outcome"]
        if row["pr"]:
            lines.append(f"     {describe_pr(row['pr'])} ; preuves rattachées à ce commit"
                         + (f" ; {result['pr_check']}" if (result or {}).get("pr_check")
                            else ""))
        if result and result["status"] == "done":
            files = dict(result.get("files") or {})
            lines.append(f"     vérifié : oui ; livraison : "
                         f"{result.get('delivery') or 'aucune (lecture seule)'} ; commit : "
                         f"{_committed(row['project'], files)} ; "
                         + ("PR : liée, rien n'y est publié ni fusionné par l'orchestration"
                            if row["pr"] else "PR : aucune (l'orchestration ne publie rien)"))
        elif result:
            lines.append(f"     raison : {result.get('reason')}")
        for item in row["answered"]:
            lines.append(f"     décision : « {item['question']} » → « {item['answer']} » "
                         "(enregistrée)")
        if row["question"]:
            options = "; ".join(f"« {key} » : {effect}"
                                for key, effect in row["question"]["options"].items())
            lines.append(f"     question : {row['question']['question']} — {options} "
                         f"(/orchestrate answer {row['id']} <réponse>)")
    lines.append(f"Plafond : {engaged}/{cap} engagés ; dépensé : modèles {spent['models']} "
                 f"(dont contrôles {spent['probes']}), commandes {spent['commands']}"
                 + (f", {spent['unknown_outcome']} à l'issue inconnue (comptées)"
                    if spent["unknown_outcome"] else ""))
    lines.append(f"Consignes en vigueur : v{versions[-1]['version']} "
                 f"({versions[-1]['text'] or 'aucune'})")
    lines.extend(campaign_lines(runtime_root, plan_id, run, rows, engaged, cap))
    return lines


def campaign_lines(runtime_root: Path, plan_id: str, run: Any, rows: list[dict[str, Any]],
                   engaged: int, cap: int) -> list[str]:
    """Échéance, exécutant d'arrière-plan et raison d'arrêt, lus dans les preuves."""

    import orchestration_campaign as campaign

    lines = []
    deadline = campaign.deadline_of(run.spec)
    if deadline is not None:
        left = deadline - campaign.CLOCK()
        lines.append(f"Échéance : {campaign.format_instant(deadline)} ("
                     + (f"reste {campaign.describe_duration(max(60, int(left)))})"
                        if left > 0 else "atteinte)"))
    background = campaign.background_line(runtime_root, plan_id)
    if background:
        lines.append(background)
    lines.append("État de la campagne : " + campaign.stop_reason(
        rows, run.spec, run.state.value, engaged, cap))
    return lines


def summary_line(runtime_root: Path, plan_id: str) -> str | None:
    from store import SQLiteStore

    try:
        with SQLiteStore(Path(runtime_root) / "runtime.db", initialize=False) as store:
            run = store.get_run(plan_id)
            if not isinstance(run.spec.get("orchestration"), dict):
                return None
            rows = objective_states(store, run, runtime_root)
    except Exception:  # noqa: BLE001 — l'affichage ne décide de rien
        return None
    counts: dict[str, int] = {}
    for row in rows:
        counts[row["state"]] = counts.get(row["state"], 0) + 1
    return "orchestration : " + ", ".join(f"{orch.STATE_LABELS[key]} {value}"
                                         for key, value in counts.items())
