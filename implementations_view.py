"""Affichage des implémentations concurrentes : contrat avant le « oui », puis compte
rendu relu dans les preuves (jamais dans un message), sans appel de modèle."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

import autonomous as auto
import implementations as impl

DIFFERENCES = ("Comparer des approches : /arena <demande> (propositions jugées, puis un seul "
               "rédacteur) · comparer des implémentations : /arena --implementations N "
               "(N solutions écrites et vérifiées, une retenue) · répartir un travail : "
               "/swarm --write (rédacteurs sur des parties différentes, assemblées) · "
               "optimiser : /hillclimb (variantes successives mesurées au protocole).")


def plan_lines(plan: auto.Plan, runtime_root: Path) -> list[str]:
    contract = plan.implementations or {}
    needs = contract.get("needs") or {}
    writers = contract.get("writers") or []
    models = contract.get("writer_models") or []
    judge = contract.get("judge") or {}
    families = sorted(set(writers))
    lines = [f"IMPLÉMENTATIONS CONCURRENTES (/arena --implementations) — contrat "
             f"{plan.plan_id[:8]}",
             f"Objectif : {plan.objective}",
             "Critère d'acceptation : toutes les vérifications officielles passent sur la "
             "variante (" + ", ".join(item["id"] for item in plan.recipes) + ")",
             f"Projet : {plan.workspace} ; commit de départ : {plan.base_commit}",
             f"Variantes : {len(writers)}, chacune dans son clone isolé, toutes parties de ce "
             "commit avec la même demande"]
    for index, (writer, model) in enumerate(zip(writers, models), 1):
        lines.append(f"  variante {index} : rédacteur {writer} ({model})")
    if len(families) == 1 and len(writers) > 1:
        lines.append(f"  (deux agents du même profil {families[0]} : un seul fournisseur)")
    lines += [
        f"Juge : {judge.get('profile')} ({judge.get('model')}), lecture seule, candidats "
        "anonymisés ; appelé seulement si au moins deux variantes admissibles diffèrent",
        f"Périmètre d'écriture : {', '.join(plan.change_scope) or '-'} ; hors périmètre "
        f"(vérifications figées) : {', '.join(plan.protected_paths) or '-'}",
        "Vérifications communes : " + ", ".join(
            " ".join(item["command"]) for item in plan.recipes),
        "Critères de comparaison (figés, inchangeables après les résultats) :"]
    for item in contract.get("criteria") or []:
        kind = ("mécanique, décidé par Polvito" if item["kind"] == "mechanical"
                else "qualitatif, apprécié par le juge avec références")
        lines.append(f"  {item['id']} — {item['description']} ({kind})")
    lines.append("  performance : hors contrat (aucune mesure ajoutée) — /benchmark "
                 "compare des commits au protocole déclaré")
    parallel = contract.get("parallel", 1)
    lines.append(f"Parallélisme effectif : {parallel} rédacteur(s) à la fois"
                 + (f" (limite : {contract.get('parallel_limit')})"
                    if contract.get("parallel_limit") else ""))
    spent = auto.consumption(runtime_root, plan.plan_id)
    if plan.probes:
        lines.append("Contrôle de connexion : " + ", ".join(
            f"{item['profile']} {'OK' if item['ok'] else 'ÉCHEC'}" for item in plan.probes)
            + " (compté)")
    lines.append(f"Budget : {plan.model_cap} invocations de modèles au total (déjà "
                 f"{spent['models']}) = {needs.get('probes')} contrôle(s) + "
                 f"{needs.get('writers')} rédacteurs + 1 juge éventuel ; aucune correction "
                 f"(une variante en échec reste refusée) ; {plan.command_cap} commandes "
                 f"locales ; {plan.minutes} min.")
    lines.append("Issues possibles : aucune admissible (rien livré) ; une seule (« seule "
                 "valide », sans départage) ; identiques ; départagées ; égalité ou preuves "
                 "insuffisantes (rien livré automatiquement). Aucune fusion de candidats.")
    if plan.state == auto.PREPARED:
        lines.append("L'application au dépôt de l'artefact retenu reste une confirmation "
                     "séparée ; /commit aussi.")
    else:
        lines.append(f"Contrat non lancé ({plan.state}) : "
                     + ("; ".join(plan.reasons) or "raison non enregistrée"))
    return lines


def _candidate_line(item: Mapping[str, Any], writer: str) -> list[str]:
    facts = item.get("facts") or {}
    head = (f"  variante {item['cycle']} ({writer}) — "
            + ("ADMISSIBLE" if item.get("accepted") else
               "REFUSÉE (" + auto.REFUSAL_LABELS.get(
                   (item.get("refusal") or {}).get("code", ""),
                   str((item.get("refusal") or {}).get("code"))) + ")"))
    lines = [head]
    if item.get("artifact_id"):
        lines.append(f"    artefact {item['artifact_id'][:8]} (sha256 "
                     f"{str(item.get('artifact_sha256'))[:12]}) ; fichiers : "
                     f"{', '.join(facts.get('files') or []) or '-'} ; +{facts.get('lines_added', 0)}"
                     f" / -{facts.get('lines_removed', 0)} lignes")
    for name, verdict, vid in item.get("checks") or []:
        lines.append(f"    {name} : {verdict} (vérification {str(vid)[:8]})")
    detail = (item.get("refusal") or {}).get("detail")
    if detail and not item.get("accepted"):
        lines.append(f"    détail : {detail}")
    return lines


def run_lines(store: Any, run: Any, runtime_root: Path) -> list[str]:
    from autonomous_driver import assessments
    from verified_delivery import last_delivery

    contract = run.spec["autonomous"]
    competing = contract["implementations"]
    writers = competing.get("writers") or []
    history = assessments(store, run.id)
    lines = [f"IMPLÉMENTATIONS CONCURRENTES — run {run.id[:8]} ; {len(history)}/"
             f"{competing['count']} variante(s) vérifiée(s) ; base {run.spec['base_commit'][:12]}",
             f"Objectif : {contract['objective']}"]
    for item in history:
        lines += _candidate_line(item, writers[item["cycle"] - 1]
                                 if item["cycle"] <= len(writers) else "?")
    selection = impl.recorded_selection(store, run.id)
    if selection:
        lines.append("Issue : " + impl.STATUS_LABELS.get(selection["status"],
                                                         selection["status"]))
        lines.append("  critère mécanique : vérifications officielles — admissibles : "
                     + (", ".join(f"variante {cycle}" for cycle in selection["admissible"])
                        or "aucune"))
        labels = selection.get("labels") or {}
        if labels:
            lines.append("  anonymisation du juge : " + ", ".join(
                f"{label} = variante {cycle}" for label, cycle in sorted(labels.items())))
        answer = selection.get("answer") if isinstance(selection.get("answer"), Mapping) else {}
        for row in answer.get("criteria") or []:
            if isinstance(row, Mapping):
                lines.append(f"  appréciation du juge — {row.get('criterion')} : favorise "
                             f"{row.get('favours')} ; {str(row.get('assessment'))[:240]} "
                             f"[{', '.join(str(ref) for ref in row.get('evidence') or [])}]")
        for missing in answer.get("missing_information") or []:
            lines.append(f"  information manquante (selon le juge) : {str(missing)[:200]}")
        for problem in selection.get("problems") or []:
            lines.append(f"  réponse du juge refusée : {problem}")
        if selection.get("detail"):
            lines.append(f"  détail : {selection['detail']}")
        if selection.get("selected_artifact_id"):
            lines.append(f"Retenue : variante {selection['selected_cycle']}, artefact "
                         f"{selection['selected_artifact_id'][:8]} — c'est exactement lui "
                         "qui est vérifié puis livrable (aucune fusion)")
    final = next((task for task in store.list_tasks(run.id) if task.kind == "verify"), None)
    delivery = last_delivery(store.list_events(run.id))
    if delivery and delivery.get("status") in {"applied", "already_applied"}:
        same = bool(selection and delivery.get("artifact_sha256")
                    and delivery.get("artifact_sha256") == selection.get("selected_sha256"))
        lines.append(f"Livraison : appliquée au dépôt (artefact assemblé "
                     f"{str(delivery.get('artifact_id'))[:8]}, sha256 "
                     f"{str(delivery.get('artifact_sha256'))[:12]}) — "
                     + ("même contenu que la variante retenue" if same else
                        "empreinte différente de la variante retenue : à examiner"))
    elif final is not None and final.state.value == "completed":
        lines.append("Livraison : artefact retenu vérifié, conservé hors du dépôt — "
                     f"application sur confirmation (potato apply {run.id}).")
    else:
        lines.append("Livraison : rien — " + ("aucun artefact retenu." if selection
                                               else "choix pas encore fait."))
    spent = auto.consumption(runtime_root, run.id)
    lines.append(f"Dépense : modèles {spent['models']}/{contract['model_cap']} (contrôles "
                 f"{spent['probes']}, rédacteurs {spent['writers']}, juge {spent['judges']}) ;"
                 f" commandes {spent['commands']}/{contract['command_cap']}")
    lines.append("Les candidats non retenus restent consultables ici, avec leurs preuves.")
    return lines


def summary_line(store: Any, run: Any) -> str:
    from autonomous_driver import assessments

    competing = run.spec["autonomous"]["implementations"]
    history = assessments(store, run.id)
    selection = impl.recorded_selection(store, run.id)
    admissible = sum(1 for item in history if item.get("accepted"))
    chosen = (f", retenue : variante {selection['selected_cycle']}"
              if selection and selection.get("selected_cycle") else "")
    return (f"implémentations : {len(history)}/{competing['count']} vérifiée(s), "
            f"{admissible} admissible(s), issue : "
            f"{(selection or {}).get('status', 'en cours')}{chosen}")
