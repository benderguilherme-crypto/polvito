"""Rendu du bilan (`run_overview`) et action suivante compatible avec l'état réel."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from run_overview import APPLIED, T


def _fr(language: str) -> bool:
    return language != "en"


def _publish_possible(workspace: str) -> bool:
    try:
        from session_forge import github_remote

        github_remote(Path(workspace))
        return True
    except Exception:  # noqa: BLE001 — pas de remote GitHub unique : /publish indisponible
        return False


def next_actions(overview: dict[str, Any], language: str = "fr") -> list[str]:
    """Actions réellement disponibles ; jamais une action déjà faite ni impossible."""

    fr, run = _fr(language), overview["id"]
    if overview.get("in_mission"):
        return ["décidée par la mission (action ci-dessus) : son étape ne s'applique ni ne se "
                "relance à part" if fr else "decided by the mission (action above): its stage "
                "is not applied or re-launched on its own"]
    if overview["evidence"] != "ok":
        return [f"potato report {run} --technical pour lire le détail brut ; aucune action "
                "n'est proposée sur des preuves absentes ou illisibles" if fr else
                f"potato report {run} --technical for the raw detail; no action is offered "
                "on missing or unreadable evidence"]
    if overview["kind"] == "mission":
        step = overview.get("next_view") or {}
        if not step.get("command"):
            return [step.get("action") or ("aucune action enregistrée" if fr else
                                           "no recorded action")]
        return [(f"{step.get('action')} (vue officielle de la mission) → {step['command']}"
                 if fr else f"{step.get('action')} (official mission view) → {step['command']}")]
    if overview["kind"] == "orchestration":
        return _orchestration_next(overview, fr)
    resume = overview.get("resume")
    if resume == "paused":
        return ["/resume : reprend sans rejouer les tâches terminées" if fr else
                "/resume: continues without replaying finished tasks"]
    if resume == "resumable":
        return ["/status pour suivre ; /resume seulement si son processus s'est arrêté" if fr
                else "/status to follow; /resume only if its process stopped"]
    if resume == "terminal" or overview["state"] == "cancelled":
        return ["relance la demande explicitement (nouveau run, coût annoncé avant ton "
                "« oui ») : /resume ne le relancera pas" if fr else
                "re-launch the request explicitly (new run, cost shown before your yes): "
                "/resume will not restart it"]
    result = overview.get("result")
    if overview.get("factual") == "refuted":
        # Aucune suite ne s'appuie sur un résultat que la grille indépendante réfute.
        return ["ne t'appuie pas sur ce résultat : la grille indépendante le réfute ; "
                "relis ses constats avant toute décision" if fr else
                "do not rely on this result: the independent grid refutes it; review its "
                "findings before any decision"]
    if result == "approved" and not overview["writer"]:
        return ["pose tes questions (réponses tirées des preuves, sans modèle) ; pour "
                "modifier le code, décris le changement" if fr else
                "ask your questions (answered from evidence, no model); to change code, "
                "describe the change"]
    if result == "approved" and overview.get("modified_since"):
        run = overview["id"]
        return [f"retouches non vérifiées : git stash puis potato apply {run} rétablit la version "
                "vérifiée ; pour faire vérifier les retouches, commite d'abord cette version "
                "(/commit) puis demande-les à Polvito" if fr else
                f"unverified edits: git stash then potato apply {run} restores the verified "
                "version; to have the edits verified, commit that version first (/commit) then "
                "ask Polvito for them"]
    if result == "approved":
        return _delivery_next(overview, fr)
    if result == "finished_unverified":
        return ["relis le résultat : il n'a pas de vérification indépendante" if fr else
                "review the result: it has no independent verification"]
    actions = [f"reconnecte {item['profile']} : {item['reconnect']}"
               for item in overview.get("missing") or [] if item.get("reconnect")]
    return actions + ["rien n'est livré : relance la demande explicitement (nouveau run)" if fr
                      else "nothing is delivered: re-launch the request explicitly (new run)"]


def _delivery_next(overview: dict[str, Any], fr: bool) -> list[str]:
    run, delivery = overview["id"], overview.get("delivery")
    if delivery == "human_required":
        return [f"potato apply {run} --check : montre ce qui bloque l'application" if fr else
                f"potato apply {run} --check: shows what blocks the application"]
    if delivery not in APPLIED:
        return [f"le changement vérifié n'existe que dans un clone : potato apply {run} --check "
                f"puis potato apply {run}" if fr else
                f"the verified change exists only in a clone: potato apply {run} --check then "
                f"potato apply {run}"]
    if overview.get("merged"):
        return ["rien : livraison fusionnée" if fr else "nothing: delivery merged"]
    if overview.get("published"):
        return ["/pr (état des vérifications de la PR) puis /merge" if fr else
                "/pr (PR checks) then /merge"]
    if any(item["on_branch"] for item in overview["commits"]) or overview.get("integration"):
        if _publish_possible(overview["workspace"]):
            return ["/publish : pousse la branche et ouvre la PR (après ton « oui »)" if fr else
                    "/publish: pushes the branch and opens the PR (after your yes)"]
        return ["rien d'obligatoire : livraison commitée (pas de remote GitHub pour /publish)"
                if fr else "nothing required: delivery committed (no GitHub remote for /publish)"]
    return ["/commit : commite exactement les fichiers livrés (après ton « oui »)" if fr else
            "/commit: commits exactly the delivered files (after your yes)"]


def _committed(item: dict[str, Any]) -> bool:
    return any(entry["on_branch"] for entry in item.get("commits") or []) \
        or bool(item.get("integration"))


def _objective_text(item: dict[str, Any], fr: bool) -> str:
    import orchestration as orch

    state = orch.STATE_LABELS.get(item["state"], item["state"]) if fr else item["state"]
    text = f"{item['id']} /{item['method']} {state}"
    if not item.get("child"):
        return text
    if item.get("evidence") != "ok":
        return text + (" (preuves du run enfant illisibles)" if fr else
                       " (child run evidence unreadable)")
    if item.get("writer") and item.get("delivery") in APPLIED:
        done = _committed(item)
        text += (f" (appliqué, {'commité' if done else 'non commité'})" if fr else
                 f" (applied, {'committed' if done else 'not committed'})")
    elif item.get("writer") and item.get("result") == "approved":
        text += " (vérifié, clone seulement)" if fr else " (verified, clone only)"
    return text + f" [run {item['child'][:8]}]"


def _orchestration_next(overview: dict[str, Any], fr: bool) -> list[str]:
    objectives = overview.get("objectives") or []
    questions = [item["id"] for item in objectives if item["state"] == "awaiting_decision"]
    if questions:
        return [f"/orchestrate answer {questions[0]} <réponse>" if fr else
                f"/orchestrate answer {questions[0]} <answer>"]
    actions = []
    open_ = [item["id"] for item in objectives
             if item["state"] in {"pending", "ready", "running", "paused"}]
    if open_ and overview["state"] not in {"finished", "cancelled"}:
        # La reprise ne relance rien de terminé (réussi ou échoué) : seulement ce qui reste.
        actions.append(f"/orchestrate resume : reprend {', '.join(open_)} sous le même plafond"
                       if fr else f"/orchestrate resume: continues {', '.join(open_)} under "
                       "the same cap")
    to_commit = [item["id"] for item in objectives if item.get("writer")
                 and item.get("delivery") in APPLIED and not _committed(item)]
    if to_commit:
        actions.append(f"/commit : livraison(s) appliquée(s) non commitée(s) de l'objectif "
                       f"{', '.join(to_commit)}" if fr else
                       f"/commit: applied, uncommitted delivery of objective "
                       f"{', '.join(to_commit)}")
    failed = [item["id"] for item in objectives if item["state"] in {"failed", "stale"}]
    if failed:
        actions.append(f"objectif(s) {', '.join(failed)} non abouti(s) : relance-les "
                       "explicitement (nouveau run) ; les objectifs réussis restent valables"
                       if fr else f"objective(s) {', '.join(failed)} did not succeed: re-launch "
                       "them explicitly (new run); successful objectives remain valid")
    return actions or ["rien d'autre : chaque objectif est terminé" if fr else
                       "nothing else: every objective is finished"]


def _executed(overview: dict[str, Any], words: dict[str, Any]) -> str:
    if overview["state"] == "finished":
        return f"{words['steps']['executed']} ✓"
    state = words["execution"].get(overview["execution"], overview["execution"])
    return f"{words['steps']['executed']} ✗ ({state})"  # parti, pas allé au bout


def _ladder(overview: dict[str, Any], words: dict[str, Any]) -> str:
    steps = words["steps"]
    if not overview["writer"]:
        verified = overview.get("result") == "approved"
        return (f"{_executed(overview, words)} · {steps['verified']} "
                f"{'✓' if verified else '✗'} · {words['readonly']}")
    applied = overview.get("delivery") in APPLIED
    approved = overview.get("result") == "approved"
    parts = [_executed(overview, words),
             f"{steps['verified']} {'✓' if approved else '✗'}",
             (f"{steps['applied']} ✓" if applied else
              f"{steps['clone']} ({overview.get('delivery') or 'not_applied'})" if approved
              else f"{steps['applied']} ✗")]
    commits = [item for item in overview["commits"] if item["exists"]]
    on_branch = [item for item in commits if item["on_branch"]]
    if on_branch:
        parts.append(f"{steps['committed']} ✓ ({on_branch[-1]['sha'][:10]} "
                     f"{on_branch[-1]['branch']})")
    elif overview.get("integration"):
        parts.append(f"{steps['committed']} ✓ ({overview['integration'][:10]}, hors /commit)")
    elif commits:
        parts.append(f"{steps['committed']} ? ({commits[-1]['sha'][:10]} absent de la branche)")
    else:
        parts.append(f"{steps['committed']} ✗")
    published = overview.get("published")
    parts.append(f"{steps['published']} " + (
        f"✓ ({published['branch']}" + (f", PR #{published['pr']}" if published.get("pr") else "")
        + ")" if published else "✗"))
    parts.append(f"{steps['merged']} {'✓' if overview.get('merged') else '✗'}")
    return " · ".join(parts)


def _calls_text(calls: dict[str, Any], fr: bool) -> str:
    if not calls["recorded_roots"]:
        return ("non enregistrés au registre du governor : total inconnu (jamais « zéro »)"
                if fr else "not recorded in the governor ledger: total unknown (never “zero”)") \
            + (f" ; au moins {calls['narrations']} rédaction(s) du compte rendu final par modèle"
               if fr and calls.get("narrations") else
               f"; at least {calls['narrations']} final report narration(s) by a model"
               if calls.get("narrations") else "")
    text = (f"{calls['models']} appel(s) de modèles enregistrés" if fr else
            f"{calls['models']} recorded model call(s)")
    if calls["probes"]:
        text += (f" (dont {calls['probes']} contrôle(s) de connexion)" if fr else
                 f" (including {calls['probes']} connection check(s))")
    text += (f", {calls['commands']} commande(s) locale(s) ; plafond {calls['limit']}" if fr
             else f", {calls['commands']} local command(s); cap {calls['limit']}")
    if calls["unknown_outcome"]:
        text += (f" ; {calls['unknown_outcome']} à l'issue inconnue (comptées)" if fr else
                 f"; {calls['unknown_outcome']} with unknown outcome (counted)")
    if calls.get("narrations"):
        text += (f" ; + {calls['narrations']} rédaction(s) du compte rendu final par modèle "
                 "(budget ad hoc, hors plafond du run)" if fr else
                 f"; + {calls['narrations']} final report narration(s) by a model (ad hoc "
                 "budget, outside the run cap)")
    if calls["recorded_roots"] < calls["roots"]:
        text += (f" ; registre partiel ({calls['recorded_roots']}/{calls['roots']} budgets)"
                 if fr else f"; partial ledger ({calls['recorded_roots']}/{calls['roots']})")
    if not calls["probes_governed"]:
        text += (" ; contrôles de connexion du lancement non enregistrés : total exact inconnu, "
                 "seule la partie ci-dessus est connue" if fr else
                 "; launch connection checks are not recorded: exact total unknown, only the "
                 "part above is known")
    return text


def lines(overview: dict[str, Any], language: str | None = None) -> list[str]:
    language = language or overview.get("language") or "fr"
    words, fr = T["en" if language == "en" else "fr"], _fr(language)
    run = overview["id"]
    if overview["evidence"] != "ok":
        state = {"missing": "ABSENTES" if fr else "MISSING",
                 "unreadable": "ILLISIBLES" if fr else "UNREADABLE"}[overview["evidence"]]
        return [f"{words['title']} — {run[:8]}",
                f"{words['evidence']} : {state} ({overview.get('detail')}) — "
                + ("ce n'est pas la preuve que rien n'a été fait" if fr else
                   "this does not prove that nothing was done"),
                f"{words['next']} : " + "; ".join(next_actions(overview, language))]
    out = [f"{words['title']} — {words['kinds'][overview['kind']]} {run[:8]}"
           + (f" ({overview['methodology']})" if overview.get("methodology") else ""),
           f"{words['request']} : « {(overview.get('request') or '').strip()[:200]} »"]
    if overview["kind"] == "mission":
        out.append(f"{words['state']} : {overview['state']}"
                   + (f" ({overview['cause']})" if overview.get("cause") else ""))
        out.append(f"{words['stages']} : " + " ; ".join(
            f"{stage['id']} {words['stage_states'].get(stage['state'], stage['state'])}"
            + (f" (run {stage['run_id'][:8]})"
                                                 if stage["run_id"] else "")
            for stage in overview["stages"]))
    else:
        out.append(f"{words['project']} : {overview['workspace']} (base "
                   f"{str(overview.get('base_commit') or '?')[:12]})")
        result = words["results"].get(overview.get("result"), overview.get("result") or "?")
        if overview.get("factual") == "refuted":
            result += (" — RÉFUTÉ par la grille indépendante" if fr else
                       " — REFUTED by the independent grid")
        if overview.get("modified_since"):
            result += (" — MODIFIÉ DEPUIS (état actuel non vérifié)" if fr else
                       " — MODIFIED SINCE (current state not verified)")
        execution = words["execution"].get(overview["execution"], overview["execution"])
        out.append(f"{words['state']} : {execution} — {result}")
        tasks = overview["tasks"]
        out.append(f"{words['work']} : " + (", ".join(
            f"{count} {words['tasks'].get(state, state)}" for state, count in
            sorted(tasks.items())) or words["none"]))
        commands, reviews = overview["commands"], overview["reviews"]
        verdict = words["verdicts"].get(overview.get("verification"),
                                        overview.get("verification") or words["unknown"])
        out.append(f"{words['verification']} : {verdict} — "
                   + (f"commandes {commands['passed']} réussie(s), {commands['failed']} "
                      f"échouée(s) ; relectures {reviews['passed']} favorable(s), "
                      f"{reviews['failed']} défavorable(s)" if fr else
                      f"commands {commands['passed']} passed, {commands['failed']} failed; "
                      f"reviews {reviews['passed']} positive, {reviews['failed']} negative"))
        if overview["kind"] == "orchestration":
            out.append(f"{words['objectives']} : " + " ; ".join(
                _objective_text(item, fr) for item in overview.get("objectives") or []))
        files = overview.get("files")
        if files is not None:
            shown = [f"{words['file_kinds'].get(kind, kind)} {', '.join(paths[:6])}"
                     + (f" (+{len(paths) - 6})" if len(paths) > 6 else "")
                     for kind, paths in files.items() if paths]
            out.append(f"{words['files']} : " + (" ; ".join(shown) or words["none"]))
        if overview["kind"] != "orchestration":  # livraisons : par objectif, ci-dessus
            out.append(f"{words['delivery']} : {_ladder(overview, words)}")
        if overview.get("published", {}).get("url"):
            out.append(f"PR : {overview['published']['url']}")
        blocked = [reason for reason in overview.get("reasons") or []]
        out.append(f"{words['blocked']} : {', '.join(blocked) if blocked else words['none']}")
    out.append(f"{words['calls']} : {_calls_text(overview['calls'], fr)}")
    for note in overview.get("notes") or []:
        out.append(("Attention : " if fr else "Note: ") + note["fr" if fr else "en"])
    out.append(f"{words['next']} : " + " ; ".join(next_actions(overview, language)))
    stage = overview.get("evidence_stage")
    if stage:
        out += ["", *("  " + line for line in lines(stage, language))]
    return out


def reopening_line(overview: dict[str, Any], language: str = "fr") -> str | None:
    """Une ligne pour la réouverture d'une session : livraison et action suivante."""

    if overview["evidence"] != "ok":
        return lines(overview, language)[1]
    words = T["en" if language == "en" else "fr"]
    head = (f"{words['state']} : {overview['state']}"
            if overview["kind"] in {"mission", "orchestration"}
            else f"{words['delivery']} : {_ladder(overview, words)}")
    return f"{head} — {words['next'].lower()} : " + " ; ".join(next_actions(overview, language))
