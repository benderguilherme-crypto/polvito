"""Outcomes attribués par une grille indépendante, pour les rôles sans recette officielle.

Les recettes officielles ne jugent que les artefacts de code (rédacteur, et
reviewer par vrai/faux accept). Une synthèse ou un rapport en lecture seule n'en
a pas : sans autre preuve, ces rôles restent ``insufficient_data``. Une grille
indépendante et déterministe (jamais un modèle) peut juger un artefact précis ;
ce module en tire des outcomes, sans rien inventer :

* l'auteur de l'artefact noté reçoit success / failure / neutral, sous son rôle
  d'exécution réel (contrat compilé) — un READY global n'attribue rien à
  personne d'autre ;
* le reviewer qui a relu exactement cet artefact (même empreinte) est jugé sur
  la justesse de son verdict : accepter un livrable que la grille rejette est un
  faux accept, le rejeter est juste ; accepter un livrable que la grille accepte
  est juste ; le rejeter reste neutre, car une grille partielle ne réfute pas
  un rejet (le rejet peut viser ce qu'elle ne mesure pas) ;
* le juge Arena dont les candidats comparés ont été notés est jugé sur son choix
  (`judge_choice_events`) : choisir un candidat juste contre un candidat faux est un
  succès, choisir un faux contre un juste ou refuser un juste est un échec ; tous
  justes ou tous faux, rien ne distingue la décision (neutre) : un juge n'est jamais
  crédité du seul succès du candidat qu'il approuve. Égalité, preuve insuffisante,
  jugement inexploitable, candidat choisi non évaluable ou candidats non notés :
  neutre, avec son motif ;
* un artefact non noté, un rôle inconnu ou une empreinte différente : rien.

Le rôle de l'auteur se lit dans l'artefact, sinon dans le rôle canonique de sa tâche
(contrat compilé, puis genre : un rédacteur ne le porte que là). Un run d'un runtime isolé (bras de
campagne) se note avec ``source`` : sa base est lue en lecture seule, les outcomes vont
au governor du runtime visé.

Couverture des méthodes (``record_run_coverage``) : un run tenté sans livrable noté
n'est plus absent des mesures. Sa catégorie se lit dans ses enregistrements officiels
(état, évènements), jamais devinée ni jugée par un modèle : refus de sécurité appliqué,
échec technique ou de protocole, ou inconnu. Aucune n'est un échec de justesse : seule
une grille indépendante le démontre. Signal propre au niveau run, lu seulement par la
mesure des méthodes (jamais une qualité de profil).

Lecture seule : l'écriture append-only appartient au ResourceGovernor.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Mapping

from execution_roles import JUDGE, REVIEWER, UNCLASSIFIED, from_contract_role, resolve_role
from models import VerificationKind, VerificationVerdict
from outcomes import (FALSE_ACCEPT_SIGNAL, SERVED_MODEL_MISMATCH, TRUE_ACCEPT_SIGNAL,
                      OutcomeEvent, _RunEvidence, _served, dedup_key, served_mismatch,
                      unverified_identity)

GRADE_SCHEMA = "potato.independent_grade.v1"
GRID_SIGNAL = "grid/independent"
GRADES = {"PASS": "success", "FAIL": "failure", "NEUTRAL": "neutral",
          "NOT_EVALUABLE": "neutral"}
# Une grille notée par un modèle n'est pas indépendante du système jugé.
INDEPENDENT_GRADERS = frozenset({"deterministic", "human"})


class GradeError(ValueError):
    """Le fichier de notes ne permet aucune attribution sûre."""


def _text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise GradeError(f"{name}: texte non vide attendu")
    return value


def load_grade(path: str | Path) -> dict[str, Any]:
    """Notes d'une grille figée : schéma, grille identifiée, artefacts notés."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise GradeError(f"notes illisibles : {error}") from error
    if not isinstance(raw, dict) or raw.get("schema") != GRADE_SCHEMA:
        raise GradeError(f"schéma {GRADE_SCHEMA} attendu")
    _text(raw.get("grid_id"), "grid_id")
    sha = _text(raw.get("grid_sha256"), "grid_sha256")
    if len(sha) != 64 or any(char not in "0123456789abcdef" for char in sha):
        raise GradeError("grid_sha256 : empreinte SHA-256 complète attendue")
    if raw.get("grader") not in INDEPENDENT_GRADERS:
        raise GradeError("grader : « deterministic » ou « human » attendu (jamais un modèle)")
    items = raw.get("artifacts")
    if not isinstance(items, list) or not items:
        raise GradeError("artifacts : au moins un artefact noté attendu")
    for item in items:
        if not isinstance(item, dict):
            raise GradeError("artifacts : objets attendus")
        _text(item.get("artifact_id"), "artifact_id")
        _text(item.get("artifact_sha256"), "artifact_sha256")
        if item.get("grade") not in GRADES:
            raise GradeError(f"grade : une valeur de {sorted(GRADES)} attendue")
    return raw


def _event(evidence: _RunEvidence, grade: Mapping[str, Any], *, signal: str, result: str,
           role: str, profile_id: str, artifact: Any, sha: str, anchors: tuple,
           attempt_id: str | None, task_id: str | None, verification_ids: tuple,
           metadata: Mapping[str, Any], neutral_reason: str | None,
           context: Mapping[str, Any], event_type: str) -> OutcomeEvent:
    unverified = unverified_identity(metadata)
    if unverified is not None:
        # Note juste, auteur ou relecteur servi par un autre modèle ou sans modèle servi
        # rapporté : gardée, jamais imputée.
        result, neutral_reason = "neutral", unverified
    return OutcomeEvent(
        dedup_key=dedup_key(run_id=evidence.run.id, signal=signal, profile_id=profile_id,
                            role=role, artifact_id=artifact.id, artifact_sha256=sha,
                            anchors=(grade["grid_sha256"], *anchors)),
        signal=signal, result=result, role=role, profile_id=profile_id,
        runtime_db=evidence.store.database_path, run_id=evidence.run.id,
        root_run_id=evidence.root_run_id, task_id=task_id, attempt_id=attempt_id,
        artifact_id=artifact.id, artifact_sha256=sha, verification_ids=verification_ids,
        decision_id=evidence.decision_id,
        model_requested=evidence.requested_model(attempt_id, event_type, profile_id, metadata),
        model_served=_served(metadata), methodology=evidence.methodology,
        task_type=evidence.task_type, neutral_reason=neutral_reason,
        context={"grid_id": grade["grid_id"], "grid_sha256": grade["grid_sha256"],
                 "grader": grade["grader"], **context},
    )


def _method_context(spec: Mapping[str, Any]) -> dict[str, Any]:
    """Méthode réellement exécutée pour ce livrable : nourrit `method_learning`."""
    from method_learning import executed_topology

    decision = spec.get("decision_plan") if isinstance(spec.get("decision_plan"), Mapping) else {}
    return {"topology": executed_topology(spec),
            "decided_task_type": decision.get("task_type"),
            "selection_source": decision.get("selection_source")}


def grid_events(store: Any, run_id: str, grade: Mapping[str, Any]) -> tuple[list[OutcomeEvent],
                                                                          list[dict[str, str]]]:
    """Outcomes attribuables et artefacts écartés (avec leur motif). Lecture seule."""
    evidence = _RunEvidence(store, run_id)
    events: list[OutcomeEvent] = []
    skipped: list[dict[str, str]] = []
    graded: dict[str, tuple[str, str]] = {}
    # Un appel du run servi par un autre modèle : la méthode exécutée n'est pas celle
    # des profils annoncés, ce run ne compte pour aucune méthode (qualification).
    substituted = sorted({str(item.metadata.get("profile_id") or "?")
                          for item in evidence.artifacts.values() if served_mismatch(item.metadata)})
    run_context = {"served_mismatch_profiles": substituted} if substituted else {}
    # Un appel du run sans modèle servi rapporté : la méthode exécutée n'est pas prouvée
    # être celle des profils annoncés non plus (même règle que la substitution).
    uncertain = sorted({str(item.metadata.get("profile_id") or "?")
                        for item in evidence.artifacts.values()
                        if item.metadata.get("served_identity") == "unconfirmed"})
    if uncertain:
        run_context["unconfirmed_identity_profiles"] = uncertain
    for item in grade["artifacts"]:
        artifact = evidence.artifacts.get(item["artifact_id"])
        metadata = artifact.metadata if artifact is not None else {}
        sha = metadata.get("sha256")
        profile_id = metadata.get("profile_id")
        task = evidence.tasks.get(artifact.task_id) if artifact is not None else None
        # Rôle canonique de la tâche (contrat compilé, puis genre) : celui qui segmente
        # déjà les mesures à l'exécution ; jamais déduit d'un modèle.
        role = from_contract_role(metadata.get("multi_agent_role")) or (
            resolve_role(task.metadata, task.kind) if task is not None else None)
        role = None if role == UNCLASSIFIED else role
        reason = ("artifact_not_in_run" if artifact is None
                  else "artifact_sha256_mismatch" if sha != item["artifact_sha256"]
                  else "no_profile" if not isinstance(profile_id, str) or not profile_id
                  else "unknown_execution_role" if role is None else None)
        if reason:
            skipped.append({"artifact_id": item["artifact_id"], "reason": reason})
            continue
        result = GRADES[item["grade"]]
        graded[artifact.id] = (sha, item["grade"])
        for upstream in evidence.upstream_snapshots(artifact):
            # Réparé depuis un code d'identité contredite ou non rapportée : même statut.
            if unverified_identity(upstream.metadata) is not None:
                metadata = {**metadata, "served_identity": upstream.metadata["served_identity"]}
                break
        events.append(_event(
            evidence, grade, signal=GRID_SIGNAL, result=result, role=role,
            profile_id=profile_id, artifact=artifact, sha=sha, anchors=(),
            attempt_id=artifact.attempt_id, task_id=artifact.task_id, verification_ids=(),
            metadata=metadata,
            neutral_reason=f"grid_{item['grade'].lower()}" if result == "neutral" else None,
            context={"grade": item["grade"], **_method_context(evidence.run.spec),
                     **run_context},
            event_type="writer.attempt_created",
        ))
    for review in evidence.verifications:
        if review.kind is not VerificationKind.REVIEW:
            continue
        details = review.details
        target = details.get("candidate_artifact_id") or details.get("artifact_id")
        target_sha = details.get("candidate_artifact_sha256") or details.get("artifact_sha256")
        if target not in graded or graded[target][0] != target_sha:
            continue
        report = evidence.artifacts.get(details.get("report_artifact_id") or "")
        metadata = report.metadata if report is not None else {}
        profile_id = details.get("reviewer_profile") or metadata.get("profile_id")
        if not isinstance(profile_id, str) or not profile_id:
            skipped.append({"artifact_id": str(details.get("report_artifact_id")),
                            "reason": "reviewer_unattributed"})
            continue
        role = from_contract_role(metadata.get("multi_agent_role")) or REVIEWER
        grid = graded[target][1]
        verdict = review.verdict
        signals: list[tuple[str, str, str | None]] = []
        if GRADES[grid] == "neutral" or verdict not in (VerificationVerdict.PASSED,
                                                        VerificationVerdict.FAILED):
            signals.append((GRID_SIGNAL, "neutral", "grid_or_verdict_inconclusive"))
        elif verdict is VerificationVerdict.PASSED:
            correct = grid == "PASS"
            signals.append((GRID_SIGNAL, "success" if correct else "failure", None))
            signals.append((TRUE_ACCEPT_SIGNAL if correct else FALSE_ACCEPT_SIGNAL,
                            "success" if correct else "failure", None))
        elif grid == "FAIL":
            signals.append((GRID_SIGNAL, "success", None))  # rejet juste
        else:
            signals.append((GRID_SIGNAL, "neutral", "rejection_beyond_grid"))
        artifact = evidence.artifacts[target]
        for signal, result, neutral in signals:
            events.append(_event(
                evidence, grade, signal=signal, result=result, role=role,
                profile_id=profile_id, artifact=artifact, sha=target_sha,
                anchors=(review.id,), attempt_id=review.attempt_id, task_id=review.task_id,
                verification_ids=(review.id,), metadata=metadata, neutral_reason=neutral,
                context={"grade": grid, "review_verdict": verdict.value},
                event_type="review.attempt_created",
            ))
    from arena_outcomes import arena_judges

    for judge in arena_judges(evidence):
        if judge.id in graded:
            continue  # rapport du juge noté directement : cette note fait foi
        event, problem = judge_choice_events(evidence, grade, judge, graded)
        if event is not None:
            events.append(event)
        elif problem is not None:
            skipped.append({"artifact_id": judge.id, "reason": problem})
    return events, skipped


def _judge_result(decision: Mapping[str, Any],
                  grades: Mapping[str, str]) -> tuple[str, str | None]:
    """Justesse d'un choix de juge d'après les seules notes des candidats comparés."""
    mapping = decision.get("mapping") or {}
    known = {label: grade for label, grade in grades.items() if grade in ("PASS", "FAIL")}
    passing = {label for label, grade in known.items() if grade == "PASS"}
    failing = set(known) - passing
    complete = len(mapping) >= 2 and set(known) == set(mapping)
    reason = decision.get("reason")
    if reason is None:
        chosen = known.get(decision.get("winner"))
        if chosen == "PASS":
            return ("success", None) if failing else ("neutral", "judge_no_discrimination")
        if chosen == "FAIL":
            if passing:
                return "failure", None  # un faux préféré à un juste
            # Aucun juste parmi les évalués : rien ne distingue la décision.
            return "neutral", ("judge_all_failing" if complete else "judge_others_not_graded")
        return "neutral", "judge_winner_not_graded"
    if reason == "none_admissible":
        if passing:
            return "failure", None  # refus d'un candidat évalué juste
        return "neutral", ("judge_all_failing" if complete else "judge_others_not_graded")
    if reason in ("tie", "insufficient_evidence"):
        return "neutral", f"judge_{reason}"
    # Jugement inexploitable (aveuglement, indépendance, protocole) : visible, jamais
    # un échantillon de justesse ; la fiabilité de protocole le mesure déjà.
    return "neutral", f"judgement_unusable:{reason}"


def judge_choice_events(evidence: Any, grade: Mapping[str, Any], judge: Any,
                        graded: Mapping[str, tuple[str, str]]) -> tuple[OutcomeEvent | None,
                                                                       str | None]:
    """Outcome du juge sur son choix, si au moins un candidat comparé est noté."""
    from arena_outcomes import _judgement

    decision = _judgement(evidence, judge)
    mapping = decision.get("mapping") or {}
    grades = {label: graded[artifact][1] for label, artifact in mapping.items()
              if artifact in graded}
    if not grades:
        return None, None  # aucune preuve sur ses candidats : rien à mesurer
    metadata = judge.metadata
    profile_id = metadata.get("profile_id")
    if not isinstance(profile_id, str) or not profile_id:
        return None, "judge_unattributed"
    result, neutral = _judge_result(decision, grades)
    anchors = tuple(sorted(f"{artifact}:{graded[artifact][0]}"
                           for artifact in mapping.values() if artifact in graded))
    return _event(
        evidence, grade, signal=GRID_SIGNAL, result=result, role=JUDGE,
        profile_id=profile_id, artifact=judge, sha=metadata.get("sha256"), anchors=anchors,
        attempt_id=judge.attempt_id, task_id=judge.task_id, verification_ids=(),
        metadata=metadata, neutral_reason=neutral,
        context={"judge_verdict": decision.get("winner") or decision.get("reason"),
                 "candidate_grades": dict(sorted(grades.items()))},
        event_type="judge.attempt_created",
    ), None


def record_grade(runtime_root: str | Path, run_id: str, grade_path: str | Path, *,
                 apply: bool = False, governor_factory: Any = None,
                 source: str | Path | None = None) -> dict[str, Any]:
    """Simulation par défaut ; ``apply`` confie l'écriture append-only au governor.

    ``source`` : base runtime d'où lire le run (lecture seule), si ce n'est pas celle
    du runtime visé ; jamais son governor.db."""
    root = Path(runtime_root).resolve()
    grade = load_grade(grade_path)
    store = _open_run_store(root, run_id, source)
    events, skipped = grid_events(store, run_id, grade)
    report = {
        "mode": "apply" if apply else "dry_run", "run_id": run_id,
        "source": str(Path(source).resolve()) if source is not None else None,
        "grid_id": grade["grid_id"], "grid_sha256": grade["grid_sha256"],
        "grade_file_sha256": hashlib.sha256(Path(grade_path).read_bytes()).hexdigest(),
        "events": [{"role": item.role, "profile_id": item.profile_id, "signal": item.signal,
                    "result": item.result, "neutral_reason": item.neutral_reason,
                    "artifact_id": item.artifact_id} for item in events],
        "skipped": skipped, "created": 0,
    }
    if apply and events:
        if governor_factory is None:
            from governor import ResourceGovernor

            governor_factory = ResourceGovernor
        report["created"] = int(governor_factory(root).record_outcomes(events))
    return report


def _open_run_store(root: Path, run_id: str, source: str | Path | None) -> Any:
    """Base qui porte le run : celle du runtime visé, ou ``source`` en lecture seule."""
    from store import SQLiteStore

    if source is not None:
        from outcome_backfill import BackfillError, open_readonly_store

        if Path(source).resolve() == root / "governor.db":
            raise GradeError("governor.db est la cible, jamais une source")
        try:
            store = open_readonly_store(source)
        except BackfillError as error:
            raise GradeError(str(error)) from None
    else:
        store = SQLiteStore(str(root / "runtime.db"), initialize=False)
    try:
        store.get_run(run_id)
    except Exception as error:  # noqa: BLE001 — run absent : rien n'est attribué
        raise GradeError(f"run {run_id} absent de la base lue ({type(error).__name__})") from None
    return store


RUN_SIGNAL = "run/method_coverage"
RUN_ROLE = "run"
SECURITY_REFUSAL = "security_refusal"
TECHNICAL_FAILURE = "technical_failure"
UNKNOWN = "unknown"
COVERAGE_CATEGORIES = (SECURITY_REFUSAL, TECHNICAL_FAILURE, UNKNOWN)
# Protections qui refusent un changement ou un lancement : le refus est la garantie
# appliquée, pas une erreur du modèle ni une justesse démontrée.
_SECURITY_EVENTS = frozenset({"writer.change_scope_rejected", "review.permission_refused"})
_SECURITY_ERRORS = frozenset({"ChangeScopeError", "ProtectedPathError", "WithheldPathError",
                              "DirtySourceRepositoryError", "SanitizedWorkspaceError",
                              "BudgetRefused"})


def run_category(run: Any, events: list[Any]) -> tuple[str, str]:
    """(catégorie, motif) d'un run tenté sans note de grille, d'après ses seuls
    enregistrements ; un refus de protection prime sur le blocage qu'il cause."""
    state = str(getattr(run.state, "value", run.state))
    types = {event.event_type for event in events}
    if state in {"pending", "running"}:
        return UNKNOWN, f"run_not_terminal:{state}"
    for event in events:
        if event.event_type in _SECURITY_EVENTS:
            detail = event.payload.get("error_type") or event.payload.get("error") or ""
            return SECURITY_REFUSAL, f"{event.event_type}:{str(detail)[:120]}"
    failures = [event.payload for event in events if event.event_type == "task.failed"]
    for payload in failures:
        reason = str(payload.get("reason") or "")
        if reason.split(":", 1)[0].strip() in _SECURITY_ERRORS:
            return SECURITY_REFUSAL, f"task.failed:{reason[:120]}"
    if state == "cancelled" or ("attempt.interrupted" in types and state != "finished"):
        return UNKNOWN, "interrupted_or_cancelled"
    if state == "finished":
        # Livré ou non, un run terminé n'est juste que si une grille le dit.
        return UNKNOWN, ("delivered_without_independent_grade" if "delivery.applied" in types
                         else "finished_without_delivery")
    if failures:
        return TECHNICAL_FAILURE, f"task.failed:{str(failures[0].get('reason') or '')[:120]}"
    return (TECHNICAL_FAILURE if state == "blocked" else UNKNOWN), f"run_{state}_without_reason"


def run_coverage_event(store: Any, run_id: str) -> OutcomeEvent:
    """Un seul enregistrement de couverture par run (append-only : le premier reste)."""
    evidence = _RunEvidence(store, run_id)
    category, reason = run_category(evidence.run, store.list_events(run_id))
    artifact_id = f"run:{run_id}"
    return OutcomeEvent(
        dedup_key=dedup_key(run_id=run_id, signal=RUN_SIGNAL, profile_id=None, role=RUN_ROLE,
                            artifact_id=artifact_id, artifact_sha256=None, anchors=()),
        signal=RUN_SIGNAL, result="neutral", role=RUN_ROLE, profile_id=None,
        runtime_db=store.database_path, run_id=run_id, root_run_id=evidence.root_run_id,
        task_id=None, attempt_id=None, artifact_id=artifact_id, artifact_sha256=None,
        verification_ids=(), decision_id=evidence.decision_id,
        methodology=evidence.methodology, task_type=evidence.task_type,
        neutral_reason=category,
        context={"category": category, "reason": reason,
                 "run_state": str(getattr(evidence.run.state, "value", evidence.run.state)),
                 **_method_context(evidence.run.spec)},
    )


def record_run_coverage(runtime_root: str | Path, run_id: str, *, apply: bool = False,
                        governor_factory: Any = None,
                        source: str | Path | None = None) -> dict[str, Any]:
    """Catégorie d'un run tenté, tirée de ses enregistrements ; simulation par défaut."""
    root = Path(runtime_root).resolve()
    store = _open_run_store(root, run_id, source)
    try:
        if not isinstance(store.get_run(run_id).spec.get("decision_plan"), Mapping):
            raise GradeError(
                f"run {run_id} sans decision_plan : méthode inconnue, rien n'est compté")
        event = run_coverage_event(store, run_id)
    finally:
        store.connection.close()
    report = {"mode": "apply" if apply else "dry_run", "run_id": run_id,
              "source": str(Path(source).resolve()) if source is not None else None,
              "category": event.context["category"], "reason": event.context["reason"],
              "topology": event.context["topology"],
              "task_type": event.context["decided_task_type"], "created": 0}
    if apply:
        if governor_factory is None:
            from governor import ResourceGovernor

            governor_factory = ResourceGovernor
        report["created"] = int(governor_factory(root).record_outcomes([event]))
    return report
