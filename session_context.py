"""Réponses de session fondées sur les preuves d'un run, jamais sur la seule conversation.

Ordre d'autorité des sources (du plus fort au plus faible) :
1. artefact APPROVED (fichiers vérifiés) ou conclusion gelée d'un run readonly ;
2. preuves de vérification officielles ;
3. livraison réelle (statut, fichiers appliqués) ;
4. FinalReport ;
5. décisions et métadonnées du run (plan, topologie, verdict du juge) ;
6. transcript de la session.

Les réponses à sujet connu (fichiers, tests, décisions, limites, résumé) sont
déterministes. Une question ouverte peut être rédigée par un modèle readonly,
admissible pour des données locales ; chaque point doit citer un extrait exact
d'une source, sinon il est retiré. Sans point prouvé : « pas dans les preuves ».
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from session_store import scrub

MAX_SOURCE_CHARS = 30_000
MAX_DOSSIER_CHARS = 120_000
GENERIC_LIMIT_MARKERS = ("non déterminé automatiquement", "not determined automatically",
                         "aucune limite prouvée automatiquement",
                         "no limit proven automatically")
UNDEFINED_MARKERS = ("undefined", "non défini", "non definie", "non définie", "indéfini",
                     "inconnu", "unknown", "indéterminé", "à définir", "to be defined", "tbd")
AUTHORITY = ("FILE", "SYNTHESIS", "TESTS", "DELIVERY", "REPORT", "DECISIONS", "REQUEST",
             "TRANSCRIPT")


@dataclass
class Answer:
    lines: list[str]
    points: list[str] = field(default_factory=list)
    found: bool = True
    source: str = "evidence"


# --- Faits d'un run ---------------------------------------------------------------

def gather(runtime_root: str | Path, run_id: str) -> dict[str, Any]:
    """Faits persistés d'un run, lus sans rien écrire. Ce qui manque reste absent."""

    from final_report import ReportUnavailable, collect_evidence
    from final_report_render import stored_report
    from program import ProgramCoordinator
    from store import SQLiteStore

    root = Path(runtime_root)
    facts: dict[str, Any] = {"run_id": run_id}
    with SQLiteStore(root / "runtime.db") as store:
        run = store.get_run(run_id)
        spec = run.spec
        plan = spec.get("decision_plan") or {}
        facts.update({
            "state": run.state.value, "request": str(spec.get("request") or ""),
            "methodology": plan.get("selected_methodology") or spec.get("playbook"),
            "writer": (spec.get("methodology_binding") or {}).get("execution_role") == "writer",
            "base_commit": spec.get("base_commit"),
        })
        try:
            outcome = ProgramCoordinator(store, runtime_root=root).outcome(run_id) or {}
        except Exception:  # noqa: BLE001 — un run ancien peut ne pas avoir de bilan
            outcome = {}
        facts["result"] = outcome.get("result")
        facts["delivery"] = (outcome.get("delivery") or {}).get("status")
        verdicts = [item.verdict.value for item in store.list_verifications(run_id)]
        facts["verifications"] = {name: verdicts.count(name)
                                  for name in ("passed", "failed", "inconclusive")}
        if facts["writer"] and facts["result"] == "approved":
            try:
                evidence = collect_evidence(store, run_id, outcome)
            except (ReportUnavailable, Exception):  # noqa: BLE001 — artefact illisible : pas de fichiers
                evidence = None
            if evidence is not None:
                facts["files"] = {kind: list(evidence[kind])
                                  for kind in ("created", "modified", "deleted")}
                facts["added"] = dict(evidence["added"])
                facts["recipes"] = list(evidence["recipes"])
                facts["repairs"] = dict(evidence["repairs"])
                facts["delivery"] = evidence["delivery"]["status"]
                facts["modified_since"] = list(evidence["delivery"]["modified_since"])
        report = stored_report(store, run_id)
        facts["report"] = report.as_dict() if report is not None else None
        facts["decisions"] = {
            "reasons": [str(item) for item in plan.get("decision_reasons") or ()],
            "rejected": [str(item) for item in plan.get("rejected_alternatives") or ()],
            "topology": plan.get("topology_requested") or plan.get("topology_proposed"),
            "profiles": sorted({str(item.get("payload", {}).get("profile_id"))
                                for item in store.list_decisions(run_id)
                                if item.get("decision_type") == "profile_selected"
                                and item.get("payload", {}).get("profile_id")}),
            "judge": _judge(store, run_id),
        }
    facts["synthesis"] = _synthesis(root, run_id)
    return facts


def gather_mission(runtime_root: str | Path, mission_id: str) -> dict[str, Any]:
    """Faits d'une mission : son état, ses étapes, et les preuves de sa dernière étape exécutée.

    Les preuves détaillées (fichiers, recettes, synthèse, rapport) sont celles du
    run de la dernière étape qui en a un ; sans étape exécutée, elles restent absentes.
    """

    from store import SQLiteStore
    from views import build_mission_view, stage_state

    root = Path(runtime_root)
    with SQLiteStore(root / "runtime.db") as store:
        record = store.get_mission(mission_id)
        if record is None:
            raise KeyError(mission_id)
        # Vue officielle (`potato status`) : état lisible des étapes (une attente
        # d'approbation n'est pas « running ») et action suivante avec sa commande.
        try:
            view = build_mission_view(store, mission_id)
        except Exception:  # noqa: BLE001 — sans vue : même règle d'état, aucune action inventée
            view = {"state": None, "next": None, "progress": {"stages": []}}
    planned = {str(stage.get("id")): stage for stage in (record["plan"].get("stages") or ())}
    shown = {stage["id"]: stage["state"] for stage in view["progress"]["stages"]}
    stages = [{"id": stage["stage_id"], "state": shown.get(stage["stage_id"], stage_state(stage)),
               "run_id": stage["run_id"],
               "methodology": (planned.get(stage["stage_id"]) or {}).get("methodology")}
              for stage in record["stages"]]
    executed = [stage for stage in stages if stage["run_id"]]
    evidence = executed[-1] if executed else None
    if evidence is not None:
        facts = gather(root, evidence["run_id"])
    else:
        facts = {"run_id": mission_id, "state": record["state"], "request": record["objective"],
                 "methodology": None, "writer": False, "result": None, "delivery": None,
                 "verifications": {}, "report": None, "synthesis": None,
                 "decisions": {"reasons": [], "rejected": [], "topology": None,
                               "profiles": [], "judge": None}}
    outcome = record.get("outcome") or {}
    facts["mission"] = {"id": mission_id, "objective": record["objective"],
                        "state": record["state"], "status": outcome.get("status"),
                        "cause": outcome.get("cause"), "stages": stages,
                        "next": dict(view.get("next") or {}),
                        "evidence_stage": evidence["id"] if evidence else None,
                        "evidence_run": evidence["run_id"] if evidence else None}
    return facts


def mission_lines(facts: Mapping[str, Any], language: str) -> list[str]:
    """Entête d'une réponse sur une mission : son issue, ses étapes, la source des preuves."""

    mission = facts.get("mission")
    if not mission:
        return []
    fr = language == "fr"
    status = str(mission.get("status") or mission.get("state") or "?").upper()
    cause = f" ({mission['cause']})" if mission.get("cause") else ""
    stages = ", ".join(
        f"{stage['id']} [{stage.get('methodology') or '?'}] {stage['state']}"
        + (f" (run {stage['run_id'][:8]})" if stage.get("run_id") else "")
        for stage in mission.get("stages") or ())
    lines = [(f"Mission : {_short(mission['objective'], 160)} — {status}{cause}." if fr else
              f"Mission: {_short(mission['objective'], 160)} — {status}{cause}."),
             (f"Étapes : {stages or 'aucune'}." if fr else f"Stages: {stages or 'none'}.")]
    lines += mission_next(facts, language)
    if mission.get("evidence_stage"):
        lines.append(f"Preuves détaillées : étape {mission['evidence_stage']} "
                     f"(run {mission['evidence_run'][:8]})." if fr else
                     f"Detailed evidence: stage {mission['evidence_stage']} "
                     f"(run {mission['evidence_run'][:8]}).")
    else:
        lines.append("Aucune étape exécutée : pas de preuve détaillée." if fr else
                     "No stage executed: no detailed evidence.")
    return lines


def mission_next(facts: Mapping[str, Any], language: str) -> list[str]:
    """Action suivante de la vue officielle quand elle revient à un humain, avec sa commande."""

    step = (facts.get("mission") or {}).get("next") or {}
    if step.get("actor") != "human":
        return []
    action = _short(step.get("action") or "?", 240)
    command = f" → {step['command']}" if step.get("command") else ""
    return [f"Action suivante (humain) : {action}{command}" if language == "fr" else
            f"Next action (human): {action}{command}"]


def _judge(store: Any, run_id: str) -> dict[str, Any] | None:
    from models import ArtifactKind

    for artifact in store.list_artifacts(run_id):
        if artifact.kind is not ArtifactKind.REPORT:
            continue
        try:
            payload = json.loads(Path(artifact.location).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        result = payload.get("result")
        if payload.get("role") == "arena_judge" and isinstance(result, dict):
            return {"verdict": str(result.get("verdict") or ""),
                    "reasons": [str(item) for item in result.get("reasons") or ()][:5]}
    return None


def _synthesis(root: Path, run_id: str) -> dict[str, Any] | None:
    """Synthèse lue selon le schéma réel de son rôle (session_synthesis), ou None."""

    try:
        import session_synthesis

        return session_synthesis.read(root, run_id)
    except Exception:  # noqa: BLE001 — pas de synthèse lisible : rien n'est inventé
        return None


APPLIED = {"applied", "already_applied"}


def delivery_text(facts: Mapping[str, Any], language: str) -> str:
    """Ce que la livraison a réellement fait, selon son état ; jamais une écriture supposée.

    L'état brut enregistré reste cité entre parenthèses : il est vérifiable.
    """

    status, fr = facts.get("delivery"), language == "fr"
    if status in APPLIED and facts.get("modified_since"):
        changed = "; ".join(facts["modified_since"])
        return (f"livraison appliquée ({status}) puis MODIFIÉE après la vérification ({changed}) "
                ": l'état actuel du dépôt n'est pas celui que Polvito a vérifié et approuvé"
                if fr else
                f"delivery applied ({status}) then MODIFIED after verification ({changed}): "
                "the repository's current state is not the one Polvito verified and approved")
    if status in APPLIED:
        return (f"livraison appliquée dans le dépôt ({status} ; Polvito ne commite pas)" if fr
                else f"delivery applied to the repository ({status}; Polvito never commits)")
    if not facts.get("writer"):
        return "aucune livraison (lecture seule)" if fr else "no delivery (read-only)"
    shown = status or ("non enregistrée" if fr else "not recorded")
    if facts.get("result") == "approved" and status in (None, "not_applied"):
        return (f"aucune livraison dans le dépôt ({shown}) : le changement vérifié existe "
                "seulement dans un clone isolé" if fr else
                f"no delivery to the repository ({shown}): the verified change exists only "
                "in an isolated clone")
    if status == "human_required":
        return ("livraison refusée ou en attente d'un humain (human_required) : rien n'est "
                "confirmé dans le dépôt" if fr else "delivery refused or waiting for a human "
                "(human_required): nothing is confirmed in the repository")
    return (f"aucune livraison dans le dépôt ({shown})" if fr else
            f"no delivery to the repository ({shown})")


# --- Réponses déterministes --------------------------------------------------------

L = {
    "fr": {
        "no_run": "Aucun run dans cette session pour l'instant : je n'ai rien à expliquer.",
        "not_found": "Je ne trouve pas cette information dans les preuves du run {run}.",
        "available": "Disponible : {items}.",
        "readonly": "Ce run était en lecture seule ({method}) : il n'a modifié aucun fichier.",
        "not_approved": "Aucun fichier livré : le run n'est pas APPROVED (résultat : {result}).",
        "delivery": "{status}.",
        "created": "créé", "modified": "modifié", "deleted": "supprimé",
        "method": "Méthodologie : {method}.", "reason": "Raison : {text}",
        "topology": "Topologie : {topology}.", "rejected": "Alternative écartée : {text}",
        "judge": "Juge de l'arène (aveugle) : {verdict} retenu.", "judge_reason": "Raison du juge : {text}",
        "profiles": "Profils utilisés : {profiles}.",
        "no_decision": "Aucune raison de décision n'est enregistrée pour ce run.",
        "unnamed": "recette sans nom", "unknown": "non enregistrée",
        "no_undefined": "Les preuves de ce run ne listent aucune règle précise non définie.",
        "generic_limit": "Le rapport signale seulement une limite générale : {text}",
        "open_question": "Question ouverte : {text}",
        "contested": "La synthèse contient des contradictions non résolues.",
        "no_tests": "Aucune recette officielle enregistrée pour l'artefact de ce run.",
        "recipe": "{recipe} : {verdict}{summary}{required}", "required": " (obligatoire)",
        "repairs": "Réparations automatiques : {count} ronde(s), {state}.",
        "verifications": "Vérifications : {passed} réussie(s), {failed} échouée(s).",
        "request": "Demande : {text}", "result": "Résultat : {result} — {delivery}.",
        "next": "Prochaine étape : {text}", "built": "Construit : {text}",
        "transcript_only": "D'après la conversation (non vérifié par les preuves) : {text}",
        "no_synthesis": "Synthèse : absente des preuves de ce run ({method}).",
        "unreadable_synthesis": "Synthèse présente ({role}) mais sans champ lisible.",
        "verifier": "Vérification indépendante de la synthèse : {verdict}.",
        "study": "Pour l'étudier dans le code : /how <question>, ou /why pour une cause.",
    },
    "en": {
        "no_run": "No run in this session yet: nothing to explain.",
        "not_found": "I can't find this information in the evidence of run {run}.",
        "available": "Available: {items}.",
        "readonly": "This run was read-only ({method}): it changed no file.",
        "not_approved": "No file delivered: the run is not APPROVED (result: {result}).",
        "delivery": "{status}.",
        "created": "created", "modified": "modified", "deleted": "deleted",
        "method": "Methodology: {method}.", "reason": "Reason: {text}",
        "topology": "Topology: {topology}.", "rejected": "Rejected alternative: {text}",
        "judge": "Arena judge (blind): {verdict} selected.", "judge_reason": "Judge reason: {text}",
        "profiles": "Profiles used: {profiles}.",
        "no_decision": "No decision reason is recorded for this run.",
        "unnamed": "unnamed recipe", "unknown": "not recorded",
        "no_undefined": "This run's evidence lists no specific undefined rule.",
        "generic_limit": "The report only states a general limit: {text}",
        "open_question": "Open question: {text}",
        "contested": "The synthesis holds unresolved contradictions.",
        "no_tests": "No official recipe recorded for this run's artifact.",
        "recipe": "{recipe}: {verdict}{summary}{required}", "required": " (required)",
        "repairs": "Automatic repairs: {count} round(s), {state}.",
        "verifications": "Verifications: {passed} passed, {failed} failed.",
        "request": "Request: {text}", "result": "Result: {result} — {delivery}.",
        "next": "Next step: {text}", "built": "Built: {text}",
        "transcript_only": "From the conversation (not verified by evidence): {text}",
        "no_synthesis": "Synthesis: absent from this run's evidence ({method}).",
        "unreadable_synthesis": "Synthesis present ({role}) but with no readable field.",
        "verifier": "Independent check of the synthesis: {verdict}.",
        "study": "To study it in the code: /how <question>, or /why for a cause.",
    },
}


def _short(text: Any, limit: int = 240) -> str:
    value = re.sub(r"\s+", " ", str(text)).strip()
    return value if len(value) <= limit else value[: limit - 1] + "…"


def answer_files(facts: Mapping[str, Any], language: str) -> Answer:
    label = L[language]
    if not facts.get("writer"):
        return Answer([label["readonly"].format(method=facts.get("methodology"))])
    files = facts.get("files")
    if not files:
        return Answer([label["not_approved"].format(result=facts.get("result") or facts["state"])])
    points = [f"{label[kind]} : {path}" if language == "fr" else f"{label[kind]}: {path}"
              for kind in ("created", "modified", "deleted") for path in files[kind]]
    status = delivery_text(facts, language)
    return Answer([*points, label["delivery"].format(status=status[:1].upper() + status[1:])],
                  points=points)


# « Pourquoi recommandes-tu … ? » après une consultation : d'abord les raisons de fond
# figées dans la réponse (justification, compromis, risques), puis la méthode.
WHY_LABELS = ("Justification", "Compromis", "Risque", "Alternative")


def _untrusted(text: str) -> str:
    """Texte de modèles affiché en ligne : marqué, sans contrôle, incapable d'imiter une
    question (« (oui/non) » réécrit) — même neutralisation que la sortie « données »."""

    from final_report_render import model_quote

    return model_quote(text)


def _recommendation_reasons(facts: Mapping[str, Any]) -> list[str]:
    synthesis = facts.get("synthesis") or {}
    reasons = [item for item in synthesis.get("points") or ()
               if item.get("label") in WHY_LABELS]
    if not synthesis.get("conclusion") or not reasons:
        return []
    verdict = ("vérifiée" if synthesis.get("verifier_verdict") == "passed"
               else "NON approuvée par la vérification indépendante")
    return [_untrusted(f"{synthesis.get('main_label') or 'Conclusion'} ({verdict}, rédigée "
                       f"par les modèles) : {_short(synthesis['conclusion'], 400)}"),
            *(_untrusted(f"{item['label']} : {_short(item['text'], 400)}")
              for item in reasons[:8])]


def answer_why(facts: Mapping[str, Any], language: str) -> Answer:
    label, decisions = L[language], facts.get("decisions") or {}
    substance = _recommendation_reasons(facts)
    lines = [label["method"].format(method=facts.get("methodology") or label["unknown"])]
    points = [label["reason"].format(text=_short(item)) for item in decisions.get("reasons", ())]
    if substance:
        lines = [*substance, *lines]
    if decisions.get("topology"):
        lines.append(label["topology"].format(topology=decisions["topology"]))
    judge = decisions.get("judge")
    if judge and judge.get("verdict"):
        lines.append(label["judge"].format(verdict=judge["verdict"]))
        points += [label["judge_reason"].format(text=_short(item, 400))
                   for item in judge.get("reasons", ())[:3]]
    points += [label["rejected"].format(text=_short(item))
               for item in decisions.get("rejected", ())]
    if decisions.get("profiles"):
        lines.append(label["profiles"].format(profiles=", ".join(decisions["profiles"])))
    if not points and not decisions.get("topology") and not judge and not substance:
        return Answer([*lines, label["no_decision"]], found=False)
    return Answer([*lines, *points], points=[*substance, *points])


def answer_undefined(facts: Mapping[str, Any], language: str) -> Answer:
    label = L[language]
    report = facts.get("report") or {}
    points, generic = [], []
    for section in ("rules", "not_done"):
        for item in report.get(section) or ():
            text = str(item)
            if any(marker in text.lower() for marker in GENERIC_LIMIT_MARKERS):
                generic.append(text)
            elif section == "not_done" or any(m in text.lower() for m in UNDEFINED_MARKERS):
                points.append(_short(text, 400))
    # Points ouverts de la relecture de la version vérifiée : texte de modèle, marqué.
    for declared in report.get("declared") or ():
        if declared.get("role") == "reviewer":
            points += [_untrusted(label["open_question"].format(
                text=_short(f"{declared.get('profile')} : {point.get('text', '')}", 400)))
                for point in declared.get("points") or ()
                if point.get("kind") in {"ambiguity", "uncertain"}]
    synthesis = facts.get("synthesis") or {}
    points += [_untrusted(label["open_question"].format(text=_short(text)))
               for text in synthesis.get("open_questions") or ()]
    for question in synthesis.get("required_questions") or ():
        text = question.get("question") or question.get("text") or json.dumps(question,
                                                                                ensure_ascii=False)
        points.append(_untrusted(label["open_question"].format(text=_short(text))))
    lines = list(points)
    if synthesis.get("contested"):
        lines.append(label["contested"])
    if not lines:
        lines.append(label["no_undefined"])
        lines += [label["generic_limit"].format(text=text) for text in generic[:1]]
        return Answer(lines, found=False)
    return Answer(lines, points=points)


def answer_tests(facts: Mapping[str, Any], language: str) -> Answer:
    label = L[language]
    lines = []
    for recipe in facts.get("recipes") or ():
        summary = f" ({recipe['summary']})" if recipe.get("summary") else ""
        required = label["required"] if recipe.get("required") == "yes" else ""
        name = recipe["recipe"] if recipe.get("recipe") not in (None, "", "?") else label["unnamed"]
        lines.append(label["recipe"].format(recipe=name, verdict=recipe["verdict"],
                                            summary=summary, required=required))
    repairs = facts.get("repairs") or {}
    if repairs.get("executed"):
        lines.append(label["repairs"].format(count=repairs["executed"],
                                             state="ok" if repairs.get("repaired") else "ko"))
    if not lines:
        counts = facts.get("verifications") or {}
        if any(counts.values()):
            return Answer([label["verifications"].format(passed=counts.get("passed", 0),
                                                         failed=counts.get("failed", 0))])
        return Answer([label["no_tests"]], found=False)
    return Answer(lines, points=list(lines))


def synthesis_lines(synthesis: Mapping[str, Any], language: str) -> list[str]:
    """Réponse principale du synthétiseur, son contrôle, puis ses points, dans l'ordre du schéma."""

    label = L[language]
    lines = []
    if synthesis.get("conclusion"):
        lines.append(f"{synthesis.get('main_label') or 'Conclusion'} : "
                     f"{_short(synthesis['conclusion'], 400)}")
    if synthesis.get("verifier_verdict"):
        lines.append(label["verifier"].format(verdict=synthesis["verifier_verdict"]))
    lines += [f"{point['label']} : {_short(point['text'])}"
              for point in synthesis.get("points") or ()]
    if not synthesis.get("readable", True):
        lines.append(label["unreadable_synthesis"].format(role=synthesis.get("role")))
    return lines


def answer_summary(facts: Mapping[str, Any], language: str, lines: int | None = None) -> Answer:
    label = L[language]
    # Une mission ajoute son entête (issue, étapes, source) : 8 lignes par défaut.
    limit = max(1, min(lines or (8 if facts.get("mission") else 5), 12))
    report = facts.get("report") or {}
    synthesis = facts.get("synthesis") or {}
    out = mission_lines(facts, language)
    out += [label["request"].format(text=_short(facts.get("request", "").splitlines()[0]
                                                if facts.get("request") else "?", 160)),
            label["result"].format(result=(facts.get("result") or facts["state"]).upper(),
                                   delivery=delivery_text(facts, language))]
    out += [label["built"].format(text=_short(item)) for item in report.get("built") or ()]
    if synthesis:
        out += synthesis_lines(synthesis, language)
    elif not facts.get("writer") and facts.get("methodology"):
        # Une lecture sans synthèse gelée : l'absence est dite, rien n'est inventé.
        out.append(label["no_synthesis"].format(method=facts["methodology"]))
    out += answer_tests(facts, language).lines if facts.get("recipes") else []
    if report.get("next_step"):
        out.append(label["next"].format(text=_short(report["next_step"])))
    return Answer(out[:limit])


DETERMINISTIC: dict[str, Callable[..., Answer]] = {
    "files": answer_files, "why": answer_why, "undefined": answer_undefined,
    "tests": answer_tests,
}


# --- Réponse rédigée par un modèle, contrôlée par citations ------------------------

def sources(facts: Mapping[str, Any], turns: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    """Sources citables, dans l'ordre d'autorité ; le transcript vient en dernier."""

    found: dict[str, str] = {}
    for path, text in (facts.get("added") or {}).items():
        found[f"FILE:{path}"] = text
    if facts.get("synthesis"):
        found["SYNTHESIS"] = json.dumps(facts["synthesis"], ensure_ascii=False)
    if facts.get("recipes"):
        found["TESTS"] = json.dumps(facts["recipes"], ensure_ascii=False)
    found["DELIVERY"] = json.dumps({"result": facts.get("result"), "state": facts.get("state"),
                                    "delivery": facts.get("delivery"),
                                    "files": facts.get("files")}, ensure_ascii=False)
    if facts.get("report"):
        found["REPORT"] = json.dumps({key: facts["report"].get(key) for key in (
            "requested", "built", "how_it_works", "rules", "examples", "not_done",
            "next_step")}, ensure_ascii=False)
    found["DECISIONS"] = json.dumps(facts.get("decisions") or {}, ensure_ascii=False)
    found["REQUEST"] = str(facts.get("request") or "")
    found["TRANSCRIPT"] = "\n".join(f"{turn['role']}: {turn['text']}" for turn in turns)
    budget, bounded = MAX_DOSSIER_CHARS, {}
    for key, text in found.items():
        # Expurger d'abord, sans borne ; borner ensuite. Le transcript garde ses
        # messages les plus récents ; un budget épuisé ne donne rien, jamais tout.
        cleaned, room = scrub(text, None), min(MAX_SOURCE_CHARS, max(budget, 0))
        shown = "" if room == 0 else (cleaned[-room:] if key == "TRANSCRIPT" else cleaned[:room])
        budget -= len(shown)
        bounded[key] = shown
    return bounded


def answer_prompt(question: str, dossier: Mapping[str, str], language: str,
                  max_items: int = 6) -> str:
    item = {"text": "one short sentence answering part of the question",
            "evidence": [{"source": "one key of the dossier", "quote": "exact substring"}]}
    return json.dumps({
        "role": ("Potato session assistant. Read-only. Answer the operator's follow-up "
                 "question about a Potato run using ONLY the dossier. You change nothing."),
        "language": "French" if language == "fr" else "English",
        "authority_order": list(AUTHORITY),
        "rules": [
            "Use only the dossier. If the answer is not in it, return not_found: true and no items.",
            "Every item cites at least one exact quote (>= 8 characters, copied verbatim).",
            "Sources earlier in authority_order win: if TRANSCRIPT contradicts another "
            "source, follow the other source and never repeat the transcript claim.",
            "Do not invent file names, identifiers or numbers.",
            "Plain language, short sentences, no JSON in the text.",
        ],
        "output_contract": {"not_found": False, "items": [item]},
        "max_items": max_items,
        "question": question,
        "dossier": dict(dossier),
    }, ensure_ascii=False)


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", str(text)).strip().lower()


_PATH = re.compile(r"[\w.-]+(?:/[\w.-]+)+|\b[\w-]+\.(?:py|pyi|js|jsx|ts|tsx|go|rs|java|"
                   r"kt|rb|php|sh|sql|json|ya?ml|toml|ini|cfg|md|html|css|txt|csv)\b")


def validate_answer(raw: Any, dossier: Mapping[str, str], facts: Mapping[str, Any],
                    language: str) -> list[str] | None:
    """Points prouvés, ou None : rien d'invérifiable n'est jamais affiché."""

    from bounded_output import decode_structured_output

    payload = decode_structured_output(raw).payload if isinstance(raw, str) else raw
    if not isinstance(payload, Mapping) or payload.get("not_found") is True:
        return None
    items = payload.get("items")
    if not isinstance(items, list) or not items:
        return None
    normalized = {key: _normalize(text) for key, text in dossier.items()}
    files = {path for kind in ("created", "modified", "deleted")
             for path in (facts.get("files") or {}).get(kind, ())}
    names = {path.rsplit("/", 1)[-1] for path in files}
    kept, rejected = [], 0
    for item in items[:8]:
        problem = None
        if not isinstance(item, Mapping) or not str(item.get("text") or "").strip():
            problem = "malformed"
        quotes = item.get("evidence") if isinstance(item, Mapping) else None
        cited: list[str] = []
        cited_sources: set[str] = set()
        if problem is None and (not isinstance(quotes, list) or not quotes):
            problem = "no_evidence"
        for quote in quotes or ():
            if problem:
                break
            source = str(quote.get("source", "")) if isinstance(quote, Mapping) else ""
            text = _normalize(quote.get("quote", "")) if isinstance(quote, Mapping) else ""
            if source not in normalized or len(text) < 8 or text not in normalized[source]:
                problem = "quote_not_found"
            cited.append(text)
            cited_sources.add(source)
        statement = str(item.get("text", "")) if isinstance(item, Mapping) else ""
        if problem is None:
            for mention in _PATH.findall(statement):
                mention = mention.strip(".")
                if mention not in files and mention not in names \
                        and _normalize(mention) not in " ".join(cited):
                    problem = "unknown_file"
            for number in re.findall(r"(?<![\w.,])\d+(?:[.,]\d+)?(?![\w.,]*\d)", statement):
                if not re.search(rf"(?<![\d.,]){re.escape(number)}(?![\d.,]*\d)", " ".join(cited)):
                    problem = "unsupported_number"
        if problem:
            rejected += 1
            continue
        text = re.sub(r"\s+", " ", statement).strip()
        if cited_sources == {"TRANSCRIPT"}:
            text = L[language]["transcript_only"].format(text=text)
        kept.append(text)
    if not kept or rejected * 3 > len(items[:8]):
        return None
    return kept


def model_answer(question: str, facts: Mapping[str, Any], turns: Sequence[Mapping[str, Any]],
                 language: str, narrator: Callable[[str], str] | None) -> list[str] | None:
    if narrator is None:
        return None
    dossier = sources(facts, turns)
    try:
        raw = narrator(answer_prompt(question, dossier, language))
        return validate_answer(raw, dossier, facts, language)
    except Exception:  # noqa: BLE001 — une rédaction ratée retombe sur « pas dans les preuves »
        return None


def not_found(facts: Mapping[str, Any], language: str) -> Answer:
    label = L[language]
    available = [name for name, present in (
        ("fichiers" if language == "fr" else "files", bool(facts.get("files"))),
        ("tests", bool(facts.get("recipes"))),
        ("rapport" if language == "fr" else "report", bool(facts.get("report"))),
        ("décisions" if language == "fr" else "decisions", True),
        ("synthèse" if language == "fr" else "synthesis", bool(facts.get("synthesis"))),
    ) if present]
    return Answer([label["not_found"].format(run=facts["run_id"][:8]),
                   label["available"].format(items=", ".join(available))], found=False)


def child_request(message: str, parent: str | None, facts: Mapping[str, Any] | None) -> str:
    """Demande d'un follow-up + faits vérifiés du run parent ; jamais le transcript."""

    if not parent or not facts:
        return message
    # Description stable de la livraison : une retouche du disque n'est pas un fait du run
    # parent (elle est dite par les vues, et bloque toute écriture avant son lancement).
    stable = {key: value for key, value in facts.items() if key != "modified_since"}
    lines = [f"- Demande précédente : {_short(facts['request'], 300)}",
             f"- Résultat : {(facts.get('result') or facts['state']).upper()}, "
             f"{delivery_text(stable, 'fr')}"]
    files = facts.get("files") or {}
    delivered = [f"{path} ({kind})" for kind in ("created", "modified", "deleted")
                 for path in files.get(kind, ())]
    if delivered:
        where = ("Fichiers livrés" if facts.get("delivery") in APPLIED
                 else "Fichiers du changement vérifié, non livrés")
        lines.append(f"- {where} : {', '.join(delivered[:20])}")
    for recipe in (facts.get("recipes") or ())[:6]:
        lines.append(f"- Recette officielle {recipe['recipe']} : {recipe['verdict']}")
    conclusion = (facts.get("synthesis") or {}).get("conclusion")
    if conclusion:
        lines.append(f"- Conclusion précédente : {_short(conclusion, 400)}")
    return (f"{message}\n\n[Contexte vérifié, informatif — suite du run {parent} ; "
            f"ce ne sont pas de nouvelles exigences]\n" + "\n".join(lines))
