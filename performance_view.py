"""Affichage des parcours de performance : tout est relu dans les preuves enregistrées.

Chaque issue garde ses mesures individuelles et leur dispersion. Le compte rendu
distingue amélioration mesurée, aucun gain, non concluant, mesure impossible et
variante incorrecte ; il rappelle qu'une mesure n'a de sens que sur cette machine et
dans ce protocole.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

import autonomous as auto
import performance_protocol as protocol_module
import run_pause

LIMITS = ("Limites : mesures prises sur cette machine, dans le confinement de la "
          "vérification officielle, à ce commit ; elles ne valent ni pour un autre "
          "environnement ni pour d'autres données. Le gain annoncé est celui du protocole "
          "figé, rien de plus.")


def _number(value: Any) -> str:
    return "-" if value is None else f"{value:.6g}"


OLD_TIMING = ("mesure d'un protocole antérieur (valeur éventuellement lue dans la sortie "
              "du programme) : non comparable aux mesures actuelles")


def series_line(label: str, entry: Mapping[str, Any], reported_unit: str = "") -> str:
    """Durées officielles (superviseur) ; la valeur imprimée par le programme suit sur
    une ligne à part (séparée par « \\n » : les appelants découpent), nommée comme telle."""

    samples = list(entry.get("samples") or [])
    summary = protocol_module.summary(samples)
    shown = ", ".join(_number(item) for item in samples) or "aucune"
    official = entry.get("timing") == protocol_module.TIMING
    unit = protocol_module.OFFICIAL_UNIT if official else ""
    text = f"  {label} : [{shown}]{' ' + unit if unit else ''}"
    if summary["count"]:
        text += (f" — médiane {_number(summary['median'])}, min {_number(summary['min'])}, "
                 f"max {_number(summary['max'])}, dispersion "
                 f"{_number(summary['spread_percent'])} %")
    if entry.get("failures"):
        text += f" ; échecs : {len(entry['failures'])} ({entry['failures'][0]['reason']})"
    if entry.get("integrity") is False:
        text += " ; fichiers figés différents de la référence"
    if not official:
        text += f" ({OLD_TIMING})"
    reported = list(entry.get("self_reported") or [])
    if official and reported:
        text += ("\n    déclaré par le programme (non vérifié, non utilisé pour classer) : ["
                 + ", ".join(_number(item) for item in reported) + "]"
                 + (f" {reported_unit}" if reported_unit else ""))
    return text


def decision_line(decision: Mapping[str, Any]) -> str:
    status = decision.get("status")
    label = protocol_module.STATUS_LABELS.get(str(status), str(status))
    if decision.get("gain_percent") is None:
        return f"Issue : {label}"
    text = (f"Issue : {label} — gain médian {decision['gain_percent']} % pour un seuil de "
            f"{decision['threshold_percent']} % ; séries "
            f"{'séparées' if decision.get('separated') else 'qui se recouvrent'}, bruit "
            f"{decision.get('noise_percent')} %")
    if decision.get("timing") == protocol_module.TIMING:
        return text + " (durée officielle prise par Polvito)"
    return text + f" ({OLD_TIMING})"


def plan_lines(plan: auto.Plan, runtime_root: Path) -> list[str]:
    performance = plan.performance or {}
    protocol = performance.get("protocol") or {}
    spent = auto.consumption(runtime_root, plan.plan_id)
    lines = [f"AMÉLIORATION MESURÉE (/hillclimb) — contrat {plan.plan_id[:8]}",
             f"Objectif : {plan.objective}"]
    if protocol:
        lines += protocol_module.lines(protocol, base_commit=plan.base_commit,
                                       workspace=plan.workspace,
                                       source=performance.get("source", ""))
        lines.append(f"  empreinte du protocole : {performance.get('digest', '')[:16]} "
                     f"({len(performance.get('hashes') or {})} fichier(s) figé(s))")
    lines.append("Vérification officielle à chaque variante : " + ", ".join(
        item["id"] for item in plan.recipes))
    lines.append(f"Périmètre d'écriture : {', '.join(plan.change_scope) or '-'} ; hors "
                 f"périmètre : {', '.join(plan.protected_paths)}")
    if plan.probes:
        lines.append("Contrôle de connexion : " + ", ".join(
            f"{item['profile']} {'OK' if item['ok'] else 'ÉCHEC'}" for item in plan.probes)
            + " (compté)")
    lines.append(f"Rédacteur : {plan.writer.get('profile')} ({plan.writer.get('model')})")
    if plan.state == auto.PREPARED:
        lines += [
            f"Limites : {plan.cycles} cycle(s) au plus ; {plan.model_cap} invocations de "
            f"modèles au total (déjà {spent['models']}) ; {plan.command_cap} commandes "
            f"locales (mesures + contrôles) ; {plan.minutes} min.",
            "Au lancement, avant tout rédacteur : protocole relu à la base, une mesure et "
            "les contrôles fonctionnels sur la base. Mesure impossible ou base en échec : "
            "rien n'est lancé.",
            "Chaque cycle : une variante isolée ; refusée si un contrôle échoue ou si elle "
            "touche aux fichiers figés ; sinon mesurée en alternance avec le meilleur état "
            "vérifié, gardée seulement sur une amélioration au seuil.",
            "À la fin : l'état retenu est remesuré contre la base puis vérifié ; sans gain "
            "confirmé, rien n'est livré. L'application au dépôt reste une confirmation "
            "séparée ; /commit aussi.",
        ]
    else:
        lines.append(f"Contrat non lancé ({plan.state}) : "
                     + ("; ".join(plan.reasons) or "raison non enregistrée"))
    return lines


def run_lines(store: Any, run: Any, runtime_root: Path) -> list[str]:
    from autonomous_driver import accepted_state, assessments, stop_reason
    from performance_driver import confirmed
    from verified_delivery import last_delivery

    contract = run.spec["autonomous"]
    performance = contract["performance"]
    protocol = performance["protocol"]
    unit = protocol["metric"].get("unit", "")
    history = assessments(store, run.id)
    lines = [f"AMÉLIORATION MESURÉE — {len(history)}/{contract['cycles']} cycle(s) joué(s) ; "
             "classement sur la durée officielle prise par Polvito (plus bas = mieux)"]
    for item in history:
        judged = item.get("performance") or {}
        verdict = "GARDÉE" if item.get("accepted") else "REFUSÉE (" + auto.REFUSAL_LABELS.get(
            (item.get("refusal") or {}).get("code", ""), str(item.get("refusal"))) + ")"
        lines.append(f"  cycle {item['cycle']} — {verdict}"
                     + (f" ; {judged['detail']}" if judged.get("detail") else ""))
        decision = judged.get("decision")
        if decision:
            official = decision.get("timing") == protocol_module.TIMING
            shown = protocol_module.OFFICIAL_UNIT if official else unit
            lines.append("    référence : " + _summary_text(decision["reference"], shown)
                         + " ; variante : " + _summary_text(decision["candidate"], shown)
                         + ("" if official else f" ({OLD_TIMING})"))
    accepted = accepted_state(history)
    lines.append(f"Meilleur état vérifié : cycle {accepted['cycle']}, artefact "
                 f"{accepted['artifact_id'][:8]}" if accepted else
                 "Meilleur état vérifié : la base (aucune variante ne l'a battue)")
    check = confirmed(store, run.id)
    if check:
        lines.append("Confirmation finale (base / état retenu, en alternance) :")
        for label, entry in check["series"].items():
            lines.extend(series_line(label, entry, unit).split("\n"))
        lines.append(decision_line(check["decision"]))
    stop = stop_reason(store, run.id)
    if stop:
        lines.append(f"Arrêt : {auto.STOP_LABELS.get(stop['reason'], stop['reason'])}")
    elif run_pause.pause_state(store.list_events(run.id)) == run_pause.IN_PAUSE:
        lines.append("Arrêt : en pause — /resume reprend sans rejouer les mesures faites")
    final = next((task for task in store.list_tasks(run.id) if task.kind == "verify"), None)
    delivery = last_delivery(store.list_events(run.id))
    if delivery and delivery.get("status") in {"applied", "already_applied"}:
        lines.append("Livraison : appliquée au dépôt après vérification finale.")
    elif check and check["status"] == "improvement" and final is not None \
            and final.state.value == "completed":
        lines.append("Livraison : variante vérifiée et gain confirmé, conservée hors du "
                     f"dépôt — application sur confirmation (potato apply {run.id}).")
    elif check:
        lines.append("Livraison : rien — gain non confirmé ("
                     + protocol_module.STATUS_LABELS.get(check["status"], check["status"])
                     + ").")
    elif stop and not accepted:
        lines.append("Livraison : rien — aucune variante n'a amélioré la référence.")
    else:
        lines.append("Livraison : rien pour l'instant.")
    spent = auto.consumption(runtime_root, run.id)
    lines.append(f"Dépense : modèles {spent['models']}/{contract['model_cap']} (contrôles "
                 f"{spent['probes']}, rédacteurs {spent['writers']}) ; commandes "
                 f"{spent['commands']}/{contract['command_cap']}")
    lines.append(LIMITS)
    return lines


def _summary_text(summary: Mapping[str, Any], unit: str) -> str:
    if not summary.get("count"):
        return "aucune mesure"
    return (f"médiane {_number(summary['median'])}{' ' + unit if unit else ''} "
            f"[{_number(summary['min'])} – {_number(summary['max'])}]")


def awaiting_application(store: Any, run: Any) -> bool:
    from performance_driver import confirmed
    from verified_delivery import last_delivery

    check = confirmed(store, run.id)
    final = next((task for task in store.list_tasks(run.id) if task.kind == "verify"), None)
    return bool(check and check["status"] == "improvement" and final is not None
                and final.state.value == "completed"
                and last_delivery(store.list_events(run.id)) is None)


def benchmark_lines(report: Mapping[str, Any]) -> list[str]:
    protocol = report["protocol"]
    unit = protocol["metric"].get("unit", "")
    lines = [f"MESURE (/benchmark) — rapport {report['id'][:8]} ; rien n'a été écrit",
             *protocol_module.lines(protocol, base_commit=report["base_commit"],
                                    workspace=report["workspace"],
                                    source=report.get("protocol_source", ""))]
    commits = {item["label"]: item["commit"] for item in report["subjects"]}
    for label, entry in report["series"].items():
        lines.extend(series_line(f"{label} ({commits[label][:12]})", entry, unit).split("\n"))
        verdicts = entry.get("correctness") or {}
        if verdicts:
            lines.append("    contrôles fonctionnels : " + ", ".join(
                f"{name} {value}" for name, value in verdicts.items()))
    for label, outcome in report["outcomes"].items():
        if label == "reference":
            if outcome["status"] != "measured":
                lines.append("Référence : " + protocol_module.STATUS_LABELS.get(
                    outcome["status"], outcome["status"]))
            continue
        lines.append(f"{label} contre la référence — " + decision_line(outcome))
    lines.append(LIMITS)
    return lines


def issue_lines(report: Mapping[str, Any]) -> list[str]:
    lines = [f"DIAGNOSTIC (/perf-issue) — rapport {report['id'][:8]} ; lecture seule, rien "
             "n'a été exécuté ni écrit", f"Symptôme : {report['symptom']}"]
    if report.get("state") != "analysed":
        return lines + ["Analyse non faite : " + "; ".join(report.get("reasons") or ["-"])]
    answer = report.get("answer") or {}
    lines.append(f"Analyse proposée par {report['analyst']['profile']} (modèle, non "
                 "vérifiée ; une cause non lue dans le code reste une hypothèse) :")
    for item in answer.get("diagnosis") or []:
        if isinstance(item, Mapping):
            lines.append(f"  - [{item.get('basis', '?')}] {item.get('finding')} "
                         f"({item.get('location', '-')})")
    for item in answer.get("hypotheses") or []:
        lines.append(f"  hypothèse : {item}")
    if report.get("protocol"):
        lines += protocol_module.lines(report["protocol"], base_commit=report["base_commit"],
                                       workspace=report["workspace"],
                                       source=report.get("protocol_source", ""))
    elif report.get("protocol_reasons"):
        lines.append("Protocole proposé refusé : " + "; ".join(report["protocol_reasons"]))
    else:
        lines.append("Aucun protocole de mesure : rien ne peut être mesuré tel quel.")
    if report.get("measured"):
        lines.extend(series_line("mesure de la base", report["measured"]["series"],
                                 report["protocol"]["metric"].get("unit", "")).split("\n"))
    if answer.get("proposed_objective"):
        lines.append(f"Travail borné proposé : « {answer['proposed_objective']} » "
                     f"({answer.get('suggested_cycles') or 1} cycle(s)).")
    return lines
