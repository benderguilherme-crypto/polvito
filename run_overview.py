"""Bilan compact d'un run ou d'une mission, lu dans les états officiels, sans modèle.

Le bilan ne crée aucune vérité nouvelle : il relit le run (état, tâches, bilan du
coordinateur), ses vérifications, sa livraison, les commits de livraison de session
(`potato_delivery_commits`, `potato_delivery_integrations`), le journal GitHub
(`potato_forge_actions`) et le registre du governor. Chaque marche est établie par
sa propre preuve : proposé → exécuté → vérifié → (clone seulement | appliqué) →
commité → publié → fusionné. Une preuve absente ou illisible est dite, jamais
transformée en « rien n'a été fait ».

L'action suivante découle de l'état : reprendre seulement ce qui est reprenable,
relancer explicitement ce qui exige un nouveau run, commiter seulement une
livraison appliquée et pas encore commitée, ne jamais reproposer ce qui est fait.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, Mapping

import session_bridge as bridge
import session_context as context

APPLIED = {"applied", "already_applied"}
STEPS = ("executed", "verified", "applied", "committed", "published", "merged")
GOVERNED_PROBES = {"autonomous", "implementations", "performance", "orchestration"}
GENERIC_NEXT = ("Relire puis commiter", "Review then commit")  # point 8 du FinalReport

T = {
    "fr": {
        "title": "BILAN", "request": "Demande", "project": "Projet", "state": "État",
        "work": "Travail exécuté", "verification": "Vérification finale", "files": "Fichiers",
        "delivery": "Livraison", "blocked": "Blocage", "calls": "Appels", "next": "Prochaine action",
        "objectives": "Objectifs", "stages": "Étapes", "evidence": "Preuves",
        "kinds": {"read": "lecture", "write": "écriture", "mission": "mission",
                  "orchestration": "orchestration", "swarm": "écriture parallèle",
                  "autonomous": "mode autonome", "implementations": "implémentations concurrentes",
                  "performance": "performance (hillclimb)"},
        "steps": {"executed": "exécuté", "verified": "vérifié", "clone": "clone seulement",
                  "applied": "appliqué", "committed": "commité", "published": "publié",
                  "merged": "fusionné"},
        "verdicts": {"passed": "réussie", "failed": "ÉCHOUÉE",
                     "absent": "absente (aucune décision finale enregistrée)",
                     "not_planned": "non prévue (pas de vérificateur indépendant)",
                     "inconclusive": "non concluante"},
        "results": {"approved": "approuvé", "not_approved": "NON approuvé",
                    "finished_unverified": "terminé sans vérification indépendante"},
        "readonly": "lecture seule : rien à livrer",
        "none": "aucun", "unknown": "inconnu",
        "execution": {"finished": "terminé", "blocked": "bloqué", "paused": "en pause",
                      "running": "en cours", "pending": "en attente", "cancelled": "annulé"},
        "tasks": {"completed": "terminée(s)", "failed": "en échec", "skipped": "sautée(s)",
                  "pending": "non lancée(s)", "running": "en cours", "blocked": "bloquée(s)",
                  "cancelled": "annulée(s)"},
        "file_kinds": {"created": "créés", "modified": "modifiés", "deleted": "supprimés"},
        "stage_states": {"succeeded": "réussie", "awaiting approval": "en attente "
                         "d'approbation", "pending": "non lancée", "running": "en cours",
                         "failed": "en échec", "skipped": "sautée", "cancelled": "annulée"},
    },
    "en": {
        "title": "OVERVIEW", "request": "Request", "project": "Project", "state": "State",
        "work": "Work executed", "verification": "Final verification", "files": "Files",
        "delivery": "Delivery", "blocked": "Blocker", "calls": "Calls", "next": "Next action",
        "objectives": "Objectives", "stages": "Stages", "evidence": "Evidence",
        "kinds": {"read": "read-only", "write": "write", "mission": "mission",
                  "orchestration": "orchestration", "swarm": "parallel write",
                  "autonomous": "autonomous mode", "implementations": "competing implementations",
                  "performance": "performance (hillclimb)"},
        "steps": {"executed": "executed", "verified": "verified", "clone": "clone only",
                  "applied": "applied", "committed": "committed", "published": "published",
                  "merged": "merged"},
        "verdicts": {"passed": "passed", "failed": "FAILED",
                     "absent": "absent (no final decision recorded)",
                     "not_planned": "not planned (no independent verifier)",
                     "inconclusive": "inconclusive"},
        "results": {"approved": "approved", "not_approved": "NOT approved",
                    "finished_unverified": "finished without independent verification"},
        "readonly": "read-only: nothing to deliver",
        "none": "none", "unknown": "unknown",
        "execution": {}, "tasks": {}, "file_kinds": {}, "stage_states": {},
    },
}


# --- Lecture ------------------------------------------------------------------------


def spec_writes(spec: Mapping[str, Any]) -> bool:
    """Un run qui peut écrire dans le projet ; sinon, lecture seule : rien à livrer."""

    return ((spec.get("methodology_binding") or {}).get("execution_role") == "writer"
            or isinstance(spec.get("parallel_write"), dict)
            or isinstance(spec.get("autonomous"), dict)
            or any(isinstance(task, Mapping) and task.get("kind") == "writer"
                   for task in spec.get("tasks", ())))

def _kind(spec: dict[str, Any], writer: bool) -> str:
    autonomous = spec.get("autonomous")
    if isinstance(spec.get("orchestration"), dict):
        return "orchestration"
    if isinstance(spec.get("parallel_write"), dict):
        return "swarm"
    if isinstance(autonomous, dict):
        return ("implementations" if isinstance(autonomous.get("implementations"), dict) else
                "performance" if isinstance(autonomous.get("performance"), dict) else
                "autonomous")
    return "write" if writer else "read"


def _calls(runtime_root: Path, roots: list[str], kind: str) -> dict[str, Any]:
    """Appels enregistrés au governor, par nature ; jamais « zéro » faute de registre."""

    from autonomous import consumption
    from observability import UNKNOWN, read_budget_status

    found = {"models": 0, "probes": 0, "commands": 0, "unknown_outcome": 0, "limit": 0,
             "recorded_roots": 0, "roots": len(roots)}
    for root in roots:
        if read_budget_status(runtime_root, root).get("status") == UNKNOWN:
            continue
        found["recorded_roots"] += 1
        counts = consumption(runtime_root, root)
        for key in ("models", "probes", "commands", "unknown_outcome", "limit"):
            found[key] += counts[key]
    found["probes_governed"] = kind in GOVERNED_PROBES
    return found


def _publication(database: Path, workspace: str, commits: list[str]) -> dict[str, Any]:
    """Publication et fusion d'un commit de livraison, d'après le journal GitHub."""

    import project_history as history

    if not commits:
        return {}
    try:
        with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as connection:
            connection.row_factory = sqlite3.Row
            rows = [dict(row) for row in connection.execute(
                "SELECT * FROM potato_forge_actions WHERE workspace = ? ORDER BY id",
                (workspace,))]
    except sqlite3.Error:
        return {}  # aucun journal GitHub : rien n'a été publié par Potato
    found: dict[str, Any] = {}
    for row in rows:
        contains = any(history.commit_exists(workspace, row["head_sha"])
                       and history.is_ancestor(workspace, commit, row["head_sha"])
                       for commit in commits)
        if row["kind"] == "publish" and row["state"] in {"pushed", "pr_open"} and contains:
            found["published"] = {"branch": row["source_branch"], "pr": row["pr_number"],
                                  "url": row["pr_url"], "state": row["state"]}
        if (row["kind"] == "merge" and row["state"] == "merged" and found.get("published")
                and row["pr_number"] == found["published"].get("pr")):
            found["merged"] = {"pr": row["pr_number"]}
    return found


GRID_SIGNAL = "grid/independent"  # graded_outcomes.GRID_SIGNAL


def _independent_grade(root: Path, run_id: str) -> dict[str, Any] | None:
    """Note brute d'une grille indépendante enregistrée pour ce run (governor.db), lue
    avant toute attribution : une imputation neutralisée ne masque jamais un FAIL."""

    path = root / "governor.db"
    if not path.is_file():
        return None
    try:
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as connection:
            if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND "
                                  "name='outcome_observations'").fetchone() is None:
                return None
            rows = connection.execute(
                "SELECT context_json FROM outcome_observations WHERE run_id = ? AND signal = ?",
                (run_id, GRID_SIGNAL)).fetchall()
    except sqlite3.Error as error:
        return {"grade": "unreadable", "grids": [], "detail": type(error).__name__}
    grades, grids = set(), set()
    for (encoded,) in rows:
        try:
            found = json.loads(encoded) if encoded else {}
        except ValueError:
            continue
        # La note du livrable, pas la justesse d'un relecteur sur ce livrable.
        if not isinstance(found, dict) or "review_verdict" in found:
            continue
        grades.add(str(found.get("grade")))
        grids.add(str(found.get("grid_id")))
    if not grades:
        return None
    grade = "FAIL" if "FAIL" in grades else "PASS" if "PASS" in grades else "NEUTRAL"
    return {"grade": grade, "grids": sorted(grids)}


def _identity_issues(artifacts: list[Any]) -> dict[str, list[str]]:
    """Profils dont un appel a servi un autre modèle, ou n'a confirmé aucun modèle."""

    found: dict[str, set[str]] = {"mismatch": set(), "unconfirmed": set()}
    for artifact in artifacts:
        status = artifact.metadata.get("served_identity")
        if status in found:
            found[status].add(str(artifact.metadata.get("profile_id") or "?"))
    return {status: sorted(profiles) for status, profiles in found.items() if profiles}


def build(runtime_root: str | Path, target: str) -> dict[str, Any]:
    """Bilan d'un run ou d'une mission ; ``evidence`` dit si les preuves sont lisibles."""

    root = Path(runtime_root)
    database = root / "runtime.db"
    overview: dict[str, Any] = {"id": target, "evidence": "ok", "notes": []}
    if not database.is_file():
        return {**overview, "evidence": "missing", "detail": "runtime.db absent"}
    try:
        if bridge.is_mission(database, target):
            return _mission(root, target, overview)
        return _run(root, target, overview)
    except (KeyError, LookupError):
        return {**overview, "evidence": "missing", "detail": f"{target[:8]} introuvable"}
    except Exception as error:  # noqa: BLE001 — preuve illisible : dite, jamais « rien fait »
        from store import RecordNotFoundError

        if isinstance(error, RecordNotFoundError):
            return {**overview, "evidence": "missing", "detail": f"{target[:8]} introuvable"}
        return {**overview, "evidence": "unreadable",
                "detail": f"{type(error).__name__}: {str(error)[:160]}"}



def _run(root: Path, run_id: str, overview: dict[str, Any]) -> dict[str, Any]:
    import project_recall as recall
    from program import ProgramCoordinator
    from store import SQLiteStore

    database = root / "runtime.db"
    with SQLiteStore(database, initialize=False) as store:
        run = store.get_run(run_id)
        spec = run.spec
        tasks = store.list_tasks(run_id)
        try:
            outcome = ProgramCoordinator(store, runtime_root=root).outcome(run_id) or {}
        except Exception as error:  # noqa: BLE001 — bilan illisible : dit tel quel
            outcome = {}
            overview["notes"].append({
                "fr": f"bilan du coordinateur illisible ({type(error).__name__})",
                "en": f"coordinator outcome unreadable ({type(error).__name__})"})
        verifications = store.list_verifications(run_id)
        # Rédactions du compte rendu final par un modèle : appel ad hoc, hors budget du run,
        # que seul l'événement conservé rattache au run (au moins un appel chacune).
        narrations = sum(1 for event in store.list_events(run_id)
                         if event.event_type == "final_report.generated"
                         and str(event.payload.get("source") or "").startswith("model:"))
        identity = _identity_issues(store.list_artifacts(run_id))
    writer = spec_writes(spec)
    facts = context.gather(root, run_id)
    workspace = str(spec.get("repository_path") or "")
    states: dict[str, int] = {}
    for task in tasks:
        states[task.state.value] = states.get(task.state.value, 0) + 1
    commands = {"passed": 0, "failed": 0, "inconclusive": 0}
    reviews = {"passed": 0, "failed": 0, "inconclusive": 0}
    for item in verifications:
        bucket = commands if item.kind.value == "command" else reviews \
            if item.kind.value == "review" else None
        if bucket is not None:
            bucket[item.verdict.value] = bucket.get(item.verdict.value, 0) + 1
    commits = recall._commits(database, Path(workspace), run_id) if workspace else []
    integration = _integration(database, run_id, workspace)
    on_branch = [item["sha"] for item in commits if item["on_branch"]]
    if integration and integration not in on_branch:
        on_branch.append(integration)
    delivery = facts.get("delivery")
    kind = _kind(spec, writer)
    overview.update({
        "kind": kind, "methodology": facts.get("methodology"),
        "request": request_text(facts.get("request") or ""),
        "workspace": workspace, "base_commit": spec.get("base_commit"),
        "state": run.state.value, "execution": outcome.get("execution", run.state.value),
        "result": outcome.get("result"), "verification": outcome.get("verification"),
        "reasons": list(outcome.get("reasons") or []), "tasks": states,
        "commands": commands, "reviews": reviews, "writer": writer,
        "files": facts.get("files"), "delivery": delivery,
        "modified_since": list(facts.get("modified_since") or ()),
        "commits": commits, "integration": integration,
        "missing": [item for item in (outcome.get("candidates") or {}).get("missing", [])],
        "pause": outcome.get("pause"),
        "resume": bridge.resume_kind(database, run_id),
        "calls": _orchestration_calls(root, run_id, spec) if kind == "orchestration"
        else _calls(root, [run_id], kind),
        "language": _language(request_text(facts.get("request") or "")),
    })
    overview["calls"]["narrations"] = narrations
    reevaluation = outcome.get("reevaluation")
    if reevaluation:
        # Le verdict historique fait foi ; la lecture actuelle est dite à part.
        overview["notes"].append({
            "fr": f"réévaluation selon les règles actuelles (v{reevaluation['rules']}) : "
                  f"{reevaluation['result']} — ce n'est pas le résultat exécuté, rien n'a été "
                  "livré par elle",
            "en": f"re-evaluation under current rules (v{reevaluation['rules']}): "
                  f"{reevaluation['result']} — not the executed result, nothing was delivered",
        })
    if identity.get("mismatch"):
        names = ", ".join(identity["mismatch"])
        overview["notes"].append({
            "fr": f"modèle servi DIFFÉRENT du modèle demandé ({names}) : ces résultats ne "
                  "prouvent rien du modèle demandé et ne sont imputés à aucun profil",
            "en": f"served model DIFFERENT from the requested one ({names}): these results "
                  "prove nothing about the requested model and are credited to no profile"})
    if identity.get("unconfirmed"):
        names = ", ".join(identity["unconfirmed"])
        overview["notes"].append({
            "fr": f"identité du modèle non confirmée ({names}) : résultats non vérifiés pour "
                  "le modèle demandé",
            "en": f"model identity unconfirmed ({names}): results not verified for the "
                  "requested model"})
    grade = _independent_grade(root, run_id)
    if grade is not None:
        overview["independent_grade"] = grade
        if overview["result"] == "approved" and grade["grade"] == "FAIL":
            # APPROVED dit ce que le vérificateur a accepté ; la grille indépendante dit
            # ce qui est juste. Les deux restent écrits, jamais fondus en une réussite.
            overview["factual"] = "refuted"
            overview["notes"].append({
                "fr": "APPROUVÉ par le vérificateur mais RÉFUTÉ par la grille indépendante ("
                      + ", ".join(grade["grids"]) + ") : ce n'est pas une réussite factuelle",
                "en": "APPROVED by the verifier but REFUTED by the independent grid ("
                      + ", ".join(grade["grids"]) + "): not a factual success"})
    if overview["modified_since"]:
        # APPROVED certifie la version vérifiée, jamais une retouche postérieure.
        changed = "; ".join(overview["modified_since"])
        overview["notes"].append({
            "fr": f"fichiers livrés modifiés APRÈS la vérification ({changed}) : APPROUVÉ ne "
                  "couvre que la version vérifiée, pas l'état actuel du dépôt",
            "en": f"delivered files modified AFTER verification ({changed}): APPROVED covers "
                  "only the verified version, not the repository's current state"})
    overview.update(_publication(database, workspace, on_branch))
    if kind == "orchestration":
        overview["objectives"] = _objectives(root, run_id)
    report = facts.get("report")
    if report and (report.get("validation") or {}).get("delivery") != delivery:
        then = (report.get("validation") or {}).get("delivery")
        overview["notes"].append({
            "fr": f"le compte rendu final conservé a été rédigé quand la livraison était "
                  f"« {then} » ; l'état relu maintenant est « {delivery} »",
            "en": f"the stored final report was written when the delivery was “{then}”; "
                  f"the state read now is “{delivery}”"})
    if report and on_branch and (report.get("next_step") or "").startswith(GENERIC_NEXT):
        overview["notes"].append({
            "fr": "le point « prochaine étape » du compte rendu final (commiter) est déjà "
                  "fait : suis la prochaine action de ce bilan",
            "en": "the final report's “next step” (commit) is already done: follow this "
                  "overview's next action"})
    if writer and overview["result"] == "approved" and facts.get("files") is None:
        overview["notes"].append({"fr": "artefact vérifié illisible : liste des fichiers "
                                        "indisponible",
                                  "en": "verified artifact unreadable: file list unavailable"})
    return overview


def _integration(database: Path, run_id: str, workspace: str) -> str | None:
    try:
        with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as connection:
            row = connection.execute(
                "SELECT integration_commit FROM potato_delivery_integrations WHERE run_id = ? "
                "AND workspace = ?", (run_id, workspace)).fetchone()
    except sqlite3.Error:
        return None
    return row[0] if row else None


def _orchestration_calls(root: Path, run_id: str, spec: dict[str, Any]) -> dict[str, Any]:
    """Dépense de tous les runs enfants et de leurs contrôles (vue de l'orchestration)."""

    import orchestration as orch
    from store import SQLiteStore

    with SQLiteStore(root / "runtime.db", initialize=False) as store:
        spent = orch.consumption(root, store.list_events(run_id))
    return {"models": spent["models"], "probes": spent["probes"],
            "commands": spent["commands"], "unknown_outcome": spent["unknown_outcome"],
            "limit": int(spec["orchestration"].get("cap") or 0), "roots": 1,
            "recorded_roots": 1, "probes_governed": True}


def _objectives(root: Path, run_id: str) -> list[dict[str, Any]]:
    """États officiels des objectifs ; pour chaque run enfant, sa livraison relue."""

    from orchestration_view import objective_states
    from store import SQLiteStore

    with SQLiteStore(root / "runtime.db", initialize=False) as store:
        rows = objective_states(store, store.get_run(run_id), root)
    found = []
    for row in rows:
        item = {"id": row["id"], "method": row["method"], "state": row["state"],
                "child": row["child"] if row["child"] not in (None, "-") else None}
        if item["child"]:
            child = build(root, item["child"])
            item.update({key: child.get(key) for key in
                         ("evidence", "writer", "result", "delivery", "commits",
                          "integration")})
        found.append(item)
    return found


def _mission(root: Path, mission_id: str, overview: dict[str, Any]) -> dict[str, Any]:
    facts = context.gather_mission(root, mission_id)
    mission = facts["mission"]
    stage_runs = [stage["run_id"] for stage in mission["stages"] if stage["run_id"]]
    overview.update({
        "kind": "mission", "request": request_text(mission["objective"]),
        "state": mission["state"],
        "status": mission.get("status"), "cause": mission.get("cause"),
        "stages": mission["stages"], "next_view": mission.get("next") or {},
        "calls": _calls(root, stage_runs, "mission"),
        "language": _language(mission["objective"] or ""),
    })
    if mission.get("evidence_run"):
        stage = build(root, mission["evidence_run"])
        stage["in_mission"] = mission_id  # l'action suivante se décide au niveau de la mission
        overview["evidence_stage"] = stage
    return overview


def request_text(text: str) -> str:
    """La demande de l'utilisateur, sans le contexte que Potato y a joint (lignée, faits)."""

    head = str(text or "").split("\n\n[", 1)[0]
    return " ".join(head.split())


def _language(text: str) -> str:
    from final_report import detect_language

    return detect_language(text)
