"""Écriture examinée, puis appliquée sur un « oui » distinct (session pilotée depuis ORCA).

Avec `hold_delivery`, un run d'écriture APPROVED n'écrit rien dans le projet
(`potato <méthode> --hold-delivery`). La session montre alors ce qui a été vérifié
— fichiers, diff figé, recettes officielles, relecture indépendante — et pose une
question propre à l'application. Le « oui » passe par `potato apply <run>` : mêmes
contrôles de livraison (artefact vérifié, base exacte, empreintes relues), rien
d'indexé ni de commité. `/commit` reste une étape séparée, proposée ensuite.

Seules des preuves structurées servent (artefact vérifié, vérifications, journal de
livraison) ; un texte de modèle n'est jamais une preuve.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import session_bridge as bridge
from session_intent import is_no, is_yes

DIFF_LIMIT = 64 * 1024  # au-delà, le diff complet reste lisible par `potato report`
SHOWN_DIFF_LINES = 160  # aperçu dans la conversation ; l'interface montre tout le diff


def _model_label(profile_id: str | None) -> str:
    if not profile_id:
        return "modèle inconnu"
    try:
        import runner

        profile = (runner.CONFIG.get("profiles") or {}).get(profile_id) or {}
    except Exception:  # noqa: BLE001 — libellé seulement
        profile = {}
    label = profile.get("model_label") or profile.get("model")
    return f"{label} ({profile_id})" if label else profile_id


def review_package(database: Path, run_id: str) -> dict[str, Any] | None:
    """Ce qu'un humain examine avant d'appliquer ; None si rien n'est applicable."""

    from final_report import ReportUnavailable, collect_evidence
    from program import ProgramCoordinator
    from store import SQLiteStore
    from verified_delivery import verified_artifact
    from verify import verify_candidate_artifact

    database = Path(database)
    with SQLiteStore(database, initialize=False) as store:
        coordinator = ProgramCoordinator(store, runtime_root=database.parent)
        outcome = coordinator.outcome(run_id)
        try:
            evidence = collect_evidence(store, run_id, outcome)
        except ReportUnavailable:
            return None
        run = store.get_run(run_id)
        artifact, verified_sha = verified_artifact(store, run)
        _manifest, diff = verify_candidate_artifact(artifact, str(run.spec.get("base_commit")))
        writer = reviewer = None
        verdict = None
        for task in store.list_tasks(run_id):
            if str(getattr(task.step, "value", task.step)) == "implement":
                writer = task.metadata.get("profile") or writer
        # Relecture du paquet vérifié lui-même : la dernière fait foi.
        for proof in store.list_verifications(run_id):
            if (proof.kind.value != "review" or not proof.attempt_id
                    or proof.details.get("artifact_id") != artifact.id):
                continue
            reviewer = store.get_task(store.get_attempt(proof.attempt_id).task_id) \
                .metadata.get("profile") or reviewer
            verdict = proof.verdict.value
        check = coordinator.deliver(run_id, check_only=True)
    text = diff.decode("utf-8", "replace")
    conformity = outcome.get("conformity") or {}
    return {
        "run_id": run_id,
        "artifact_sha256": verified_sha,
        "base_commit": evidence["base_commit"],
        "files": {"created": evidence["created"], "modified": evidence["modified"],
                  "deleted": evidence["deleted"]},
        "diff": text[:DIFF_LIMIT],
        "diff_truncated": len(text) > DIFF_LIMIT,
        "tests": evidence["recipes"],
        "writer": _model_label(writer),
        "reviewer": _model_label(reviewer),
        "review_verdict": verdict,
        "independent": bool(writer and reviewer and writer != reviewer),
        "met": [str(item) for item in (conformity.get("met") or [])][:12],
        "assumptions": [str(item) for item in (conformity.get("assumptions") or [])][:8],
        "applicable": check.get("status") == "ready",
        "blocker": None if check.get("status") == "ready" else
        str(check.get("status")) + (f" ({check['reason']})" if check.get("reason") else ""),
    }


def review_lines(review: dict[str, Any]) -> list[str]:
    """Résumé lisible (fichiers, tests, relecture) ; le diff est donné à part."""

    files = review["files"]
    lines = [f"RÉSULTAT VÉRIFIÉ À EXAMINER (run {review['run_id'][:8]}) — rien n'est encore "
             "écrit dans ton projet."]
    for label, key in (("créé", "created"), ("modifié", "modified"), ("supprimé", "deleted")):
        lines += [f"  {label} : {path}" for path in files[key]]
    passed = [item for item in review["tests"] if item["verdict"] == "passed"]
    lines.append(f"Tests (recettes officielles du projet) : {len(passed)}/{len(review['tests'])} "
                 "réussies.")
    for item in review["tests"]:
        status = "réussie" if item["verdict"] == "passed" else item["verdict"]
        lines.append(f"  {item['recipe']} : {status}"
                     + (f" — {item['summary']}" if item.get("summary") else ""))
    lines.append(f"Rédigé par {review['writer']}.")
    lines.append(f"Vérification indépendante : {review['reviewer']}, verdict "
                 f"{review['review_verdict'] or 'absent'}"
                 + ("" if review["independent"] else " — PAS indépendante du rédacteur") + ".")
    if review["met"]:
        lines.append("Exigences déclarées remplies par la relecture :")
        lines += [f"  - {item}" for item in review["met"]]
    if review["assumptions"]:
        lines.append("Choix retenus, à confirmer par toi :")
        lines += [f"  - {item}" for item in review["assumptions"]]
    if not review["applicable"]:
        lines.append(f"Application impossible en l'état : {review['blocker']}.")
    return lines


class ApplyFlow:
    """Proposition d'application après examen ; le « oui » ne vaut que pour elle."""

    def _propose_apply(self, run_id: str) -> None:
        try:
            review = review_package(self.database, run_id)
        except Exception as error:  # noqa: BLE001 — sans preuve lisible, rien n'est proposé
            self.reply([f"Résultat vérifié illisible ({type(error).__name__}) : rien n'est "
                        "appliqué. potato report " + run_id[:8] + " pour le détail."],
                       "blocked", numbered=False, run_id=run_id)
            return
        if review is None:
            return  # non approuvé : rien à appliquer (le rapport du run l'a dit)
        self.reply(review_lines(review), "review", numbered=False, run_id=run_id)
        emit = self.data_out or self.say  # diff : donnée non fiable, jamais une question
        diff = review["diff"].splitlines()
        emit(f"Diff vérifié ({len(diff)} lignes"
             + (", tronqué" if review["diff_truncated"] else "") + ") :")
        for line in diff[:SHOWN_DIFF_LINES]:
            emit(line)
        if len(diff) > SHOWN_DIFF_LINES:
            emit(f"[… {len(diff) - SHOWN_DIFF_LINES} lignes de plus : potato report "
                 f"{run_id[:8]}]")
        if not review["applicable"]:
            return
        self._ask(f"J'applique ces modifications au projet {self.workspace.name} ? Seuls les "
                  "fichiers listés sont écrits, depuis l'artefact vérifié ; rien n'est indexé "
                  "ni commité (le commit sera une question à part). (oui/non)",
                  {"kind": "confirm_apply", "run_id": run_id,
                   "artifact_sha256": review["artifact_sha256"]})

    def _apply_answer(self, pending: dict[str, Any], message: str) -> bool:
        run_id = pending["run_id"]
        if is_no(message):
            self.reply(["D'accord : rien n'est appliqué, ton projet reste inchangé. Le "
                        "résultat vérifié reste consultable (potato report "
                        f"{run_id[:8]})."], "decision", numbered=False, run_id=run_id)
            return True
        if not is_yes(message):
            return False
        try:
            current = review_package(self.database, run_id)
        except Exception:  # noqa: BLE001 — échec fermé
            current = None
        if current is None or current["artifact_sha256"] != pending.get("artifact_sha256"):
            self.reply(["Le résultat vérifié a changé depuis ta décision : rien n'est "
                        "appliqué."], "blocked", numbered=False, run_id=run_id)
            return True
        try:
            bridge.child(self.runtime_root, ["apply", run_id], None)
        except SystemExit:
            pass  # l'issue réelle est relue dans le journal de livraison
        self.reply(self._applied_lines(run_id), "delivery", numbered=False, run_id=run_id)
        self._propose_commit(run_id=run_id, automatic=True)
        return True

    def _applied_lines(self, run_id: str) -> list[str]:
        from store import SQLiteStore
        from verified_delivery import DELIVERED, last_delivery

        with SQLiteStore(self.database, initialize=False) as store:
            delivery = last_delivery(store.list_events(run_id)) or {}
        if delivery.get("status") in DELIVERED:
            files = delivery.get("files") or {}
            return [f"Appliqué au projet : {len(files)} fichier(s), empreintes et git status "
                    "relus ; rien d'indexé ni de commité.",
                    *[f"  {path}" for path in files]]
        return [f"Application non réalisée : {delivery.get('status') or 'aucune issue'}"
                + (f" ({delivery.get('reason')})" if delivery.get("reason") else "")
                + ". Ton projet n'a pas reçu ces modifications."]
