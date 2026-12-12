"""Affichage du mode autonome : contrat avant le « oui », puis état du run.

Tout est lu dans les preuves enregistrées (plan du runtime, événements du
programme, ledger du governor) ; rien n'est déduit d'un message de modèle.
"""

from __future__ import annotations

import shlex
from pathlib import Path
from typing import Any

import autonomous as auto
import run_pause
from autonomous_driver import accepted_state, assessments, stop_reason


def _profile(item: dict[str, Any]) -> str:
    return f"{item.get('profile')} ({item.get('model')})" if item.get("model") \
        else str(item.get("profile"))


def _spent_text(spent: dict[str, int], model_cap: int, command_cap: int) -> str:
    text = (f"modèles {spent['models']}/{model_cap} (contrôles de connexion "
            f"{spent['probes']}, préparation {spent['preparation']}, rédacteurs "
            f"{spent['writers']}) ; commandes locales {spent['commands']}/{command_cap}")
    if spent["unknown_outcome"]:
        text += f" ; {spent['unknown_outcome']} à l'issue inconnue (comptée)"
    return text


def plan_lines(plan: auto.Plan, runtime_root: Path) -> list[str]:
    spent = auto.consumption(runtime_root, plan.plan_id)
    lines = [f"MODE AUTONOME — contrat {plan.plan_id[:8]}",
             f"Objectif : {plan.objective}",
             f"Base Git : {plan.base_commit}"]
    if plan.probes:
        lines.append("Contrôles de connexion : " + ", ".join(
            f"{item['profile']} {'OK' if item['ok'] else 'ÉCHEC'}" for item in plan.probes)
            + " (comptés dans le plafond de modèles)")
    if plan.criteria:
        lines.append("Critères de réussite (chacun vérifié par une commande, figés avant "
                     "le lancement, dans cet ordre) :")
        for index, item in enumerate(plan.criteria, 1):
            lines.append(f"  {index}. {item['id']} — {item['description']}")
            lines.append(f"     vérifié par : {shlex.join(item['command'])}")
    lines.append("Vérification officielle à chaque cycle : " + ", ".join(
        f"{item['id']}{'' if item.get('required', True) else ' (facultative)'}"
        for item in plan.recipes))
    lines.append(f"Périmètre d'écriture : {', '.join(plan.change_scope) or '-'}"
                 + (f" ; chemins protégés : {', '.join(plan.protected_paths)}"
                    if plan.protected_paths else ""))
    lines.append(f"Profils : rédacteur {_profile(plan.writer)} (qualifié pour écrire) ; "
                 f"préparation {_profile(plan.preparer)}")
    if plan.relief_writer:
        lines.append(f"Relève : après un cycle refusé, {_profile(plan.relief_writer)} écrit le "
                     "cycle suivant (autre modèle, autre approche) ; deux refus de suite arrêtent")
    if plan.state == auto.PREPARED:
        affordable = max(0, min(plan.cycles, plan.model_cap - spent["models"]))
        lines.append(f"Limites : {plan.model_cap} invocations de modèles au total (déjà "
                     f"{spent['models']} : contrôles {spent['probes']}, préparation "
                     f"{spent['preparation']}) ; {plan.command_cap} commandes locales ; "
                     f"{plan.cycles} cycle(s) ; {plan.minutes} min")
        lines.append(f"  → le reste du plafond finance au plus {affordable} cycle(s) ; "
                     "une reprise après pause coûte 1 contrôle de connexion.")
        lines.append("Au lancement, avant tout rédacteur, chaque critère est exécuté sur la "
                     "base, confiné comme la vérification officielle : s'il passe déjà, rien "
                     "n'est lancé.")
        lines.append("Chaque cycle : la cible est le premier critère non atteint ; un résultat "
                     "est accepté si la vérification officielle passe, si aucun critère n'est "
                     "perdu et si au moins un critère de plus passe. Accepté, il devient la base "
                     "du cycle suivant ; refusé, il reste une preuve et l'état accepté ne change "
                     "pas.")
        lines.append("Arrêts : objectif atteint avec preuves ; plafond de modèles, de "
                     "commandes, de cycles ou de durée ; deux cycles sans progrès ou même échec "
                     "répété ; décision humaine ; pause (Ctrl+C) ou annulation (/cancel).")
        lines.append("Ce « oui » autorise les cycles dans des clones isolés. Il n'autorise ni "
                     "l'application au dépôt (confirmation séparée), ni /commit, /publish ou "
                     "/merge.")
    else:
        lines.append(f"Contrat non lancé ({plan.state}) : " + ("; ".join(plan.reasons)
                                                              or "raison non enregistrée"))
    return lines


def run_lines(store: Any, run: Any, runtime_root: Path) -> list[str]:
    from verified_delivery import last_delivery

    contract = run.spec.get("autonomous")
    if not isinstance(contract, dict):
        return []
    if isinstance(contract.get("implementations"), dict):
        from implementations_view import run_lines as competing_lines

        return competing_lines(store, run, runtime_root)
    if isinstance(contract.get("performance"), dict):
        from performance_view import run_lines as performance_lines

        return performance_lines(store, run, runtime_root)
    history = assessments(store, run.id)
    criteria = [item["id"] for item in contract["criteria"]]
    lines = [f"MODE AUTONOME — {len(history)}/{contract['cycles']} cycle(s) joué(s)"]
    for item in history:
        verdict = ("ACCEPTÉ" if item.get("accepted") else
                   "REFUSÉ (" + auto.REFUSAL_LABELS.get(item["refusal"]["code"],
                                                       item["refusal"]["code"])
                   + (f" : {item['refusal']['detail']}" if item["refusal"].get("detail")
                      else "") + ")")
        candidate = f", candidat {item['artifact_id'][:8]}" if item.get("artifact_id") else ""
        lines.append(f"  cycle {item['cycle']} — cible {item.get('target') or '-'} — "
                     f"{verdict}{candidate} ; critères atteints : "
                     f"{', '.join(item.get('criteria_passed') or []) or 'aucun'}")
    accepted = accepted_state(history)
    reached = accepted["criteria_passed"] if accepted else []
    lines.append(
        f"État accepté : cycle {accepted['cycle']}, artefact {accepted['artifact_id'][:8]} "
        f"({len(reached)}/{len(criteria)} critères)" if accepted else
        "État accepté : aucun (la base Git reste le dernier état vérifié)")
    remaining = [name for name in criteria if name not in reached]
    lines.append("Restant : " + (", ".join(remaining) if remaining else "aucun critère"))
    stop = stop_reason(store, run.id)
    state = run.state.value
    if stop:
        lines.append(f"Arrêt : {auto.STOP_LABELS.get(stop['reason'], stop['reason'])} "
                     f"({stop['reason']}, cycle {stop['cycle']})")
    elif run_pause.pause_state(store.list_events(run.id)) == run_pause.IN_PAUSE:
        lines.append("Arrêt : en pause — /resume reprend sans rejouer les cycles terminés")
    elif state == "cancelled":
        lines.append("Arrêt : annulé")
    else:
        lines.append(f"Arrêt : aucun pour l'instant (run {state})")
    lines.append("Dépense : " + _spent_text(auto.consumption(runtime_root, run.id),
                                            int(contract["model_cap"]),
                                            int(contract["command_cap"])))
    if contract.get("deadline"):
        lines.append(f"Échéance : {contract['deadline']} ({contract['minutes']} min)")
    delivery = last_delivery(store.list_events(run.id))
    final = next((task for task in store.list_tasks(run.id) if task.kind == "verify"), None)
    if delivery and delivery.get("status") in {"applied", "already_applied"}:
        lines.append("Livraison : appliquée au dépôt après vérification finale "
                     f"({len(delivery.get('files') or {})} fichier(s))")
    elif stop and stop["reason"] == "finished" and (final is None
                                                    or final.state.value != "completed"):
        lines.append("Livraison : critères atteints dans les cycles, mais la vérification "
                     f"finale n'est pas verte ({final.state.value if final else 'absente'}) "
                     "— rien n'est livrable.")
    elif stop and stop["reason"] == "finished":
        lines.append("Livraison : résultat vérifié conservé hors du dépôt, NON appliqué — "
                     f"application sur confirmation (potato apply {run.id}).")
    elif accepted:
        lines.append(f"Livraison : rien d'appliqué ; le travail accepté (cycle "
                     f"{accepted['cycle']}) reste dans l'artefact {accepted['artifact_id'][:8]}"
                     " hors du dépôt.")
    else:
        lines.append("Livraison : rien d'appliqué, aucun travail accepté.")
    return lines


def summary_line(store: Any, run: Any) -> str | None:
    contract = run.spec.get("autonomous")
    if not isinstance(contract, dict):
        return None
    if isinstance(contract.get("implementations"), dict):
        from implementations_view import summary_line as competing

        return competing(store, run)
    history = assessments(store, run.id)
    accepted = accepted_state(history)
    stop = stop_reason(store, run.id)
    if isinstance(contract.get("performance"), dict):
        from performance_driver import confirmed

        check = confirmed(store, run.id)
        return (f"hillclimb : {len(history)}/{contract['cycles']} cycle(s), variante gardée : "
                f"{'cycle ' + str(accepted['cycle']) if accepted else 'aucune'}, "
                f"confirmation : {check['status'] if check else 'aucune'}")
    return (f"autonome : {len(history)}/{contract['cycles']} cycle(s), critères "
            f"{len(accepted['criteria_passed']) if accepted else 0}/{len(contract['criteria'])}"
            f", arrêt : {stop['reason'] if stop else 'aucun'}")


def awaiting_application(database: Path, run_id: str) -> bool:
    """Objectif atteint, vérification finale verte, rien encore appliqué."""

    from models import RunState
    from store import SQLiteStore
    from verified_delivery import last_delivery

    if not Path(database).is_file():
        return False
    try:
        with SQLiteStore(database, initialize=False) as store:
            run = store.get_run(run_id)
            if not isinstance(run.spec.get("autonomous"), dict) \
                    or run.state is not RunState.FINISHED:
                return False
            if isinstance(run.spec["autonomous"].get("implementations"), dict):
                final = next((task for task in store.list_tasks(run_id)
                              if task.kind == "verify"), None)
                return bool(final is not None and final.state.value == "completed"
                            and last_delivery(store.list_events(run_id)) is None)
            if isinstance(run.spec["autonomous"].get("performance"), dict):
                from performance_view import awaiting_application as measured

                return measured(store, run)
            stop = stop_reason(store, run_id)
            return bool(stop and stop["reason"] == "finished"
                        and last_delivery(store.list_events(run_id)) is None)
    except Exception:  # noqa: BLE001 — sans preuve lisible, rien n'est proposé
        return False
