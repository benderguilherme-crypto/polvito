"""`/sketch` et `/validate-plan` dans `potato session` : lecture seule.

- /sketch [--options 2|3] <problème> : coût annoncé (contrôle préalable, sans appel),
  un « oui », puis le parcours architecture épinglé à la révision affichée ; résultat
  relu dans les preuves. `/sketch --show [run]` le relit sans modèle.
- /validate-plan <plan> : plan enregistré par Potato, contrôle préalable réel, aucun
  modèle, aucun « oui » nécessaire (rien n'est appelé ni exécuté).
- /validate-plan --budget N [--objective "…"] <texte | fichier du projet> : contrôles
  déterministes + un examen par modèle après un « oui » (2 appels annoncés).
- /validate-plan --show [rapport] : relit un rapport, sans modèle.
"""

from __future__ import annotations

import re
import shlex
import uuid
from pathlib import Path
from typing import Any

import session_bridge as bridge
import session_methods as methods
from session_store import contains_secret

KINDS = {"confirm_sketch", "confirm_plan_review"}
USAGE = {
    "sketch": "Usage : /sketch [--options 2|3] <problème> — lecture seule ; /sketch --show "
              "[run] relit un résultat.",
    "validate-plan": "Usage : /validate-plan <plan Polvito> (sans modèle) | /validate-plan "
                     "--budget N [--objective \"…\"] <texte ou fichier> | /validate-plan "
                     "--show [rapport].",
}


class PlanningFlow:
    planning_launcher = None  # remplaçable en test : (arguments, on_interrupt)

    def _planning_command(self, key: str, text: str) -> None:
        if contains_secret(text):
            self.say("Ton message semble contenir un secret : je ne l'envoie nulle part. "
                     "Reformule sans la valeur sensible.")
            return
        (self._sketch_command if key == "sketch" else self._plan_command)(text.strip())

    # --- /sketch -------------------------------------------------------------------------

    def _sketch_command(self, text: str) -> None:
        from session_explain import ExplainRefused

        words = text.split()
        if words[:1] == ["--show"]:
            self._sketch_show(words[1] if len(words) > 1 else None)
            return
        options = 2
        if words[:1] == ["--options"]:
            if len(words) < 3 or words[1] not in {"2", "3"}:
                self.say(USAGE["sketch"])
                return
            options, text = int(words[1]), text.split(None, 2)[2]
        if not text:
            self.say(USAGE["sketch"])
            return
        if not self._ensure_pool():
            return
        head = self._git_head()
        if head is None:
            self.say("Ce dossier n'est pas un dépôt Git : rien à esquisser.")
            return
        import sketch

        request = sketch.request_for(text, options)
        if sketch.becomes_arena(request):
            self.reply(["Ta formulation met des approches en concurrence (« comparer … "
                        "approches / alternatives ») : la méthode passerait en arène, qui "
                        "exige un juge indépendant des candidats. /sketch esquisse déjà "
                        "plusieurs options comparées par la synthèse : décris le problème "
                        "sans ce verbe (par exemple « deux options : … ou … »), ou utilise "
                        "/arena. Rien n'a été lancé."], "blocked", numbered=False)
            return
        try:
            cost = self._explain_cost("architecture", request, head)
        except ExplainRefused as refusal:
            self.reply([f"Esquisses {refusal} Rien n'a été lancé."], "blocked", numbered=False)
            return
        notice = " ".join(bridge.readonly_notice(self.workspace))
        self._ask(f"Esquisses d'architecture (méthode architecture, lecture seule, révision "
                  f"{head[:12]}, {options} options) : {cost}. {notice} Aucun run d'écriture "
                  "n'est préparé. Je lance ? (oui/non)",
                  {"kind": "confirm_sketch", "problem": text, "request": request,
                   "revision": head})

    def _git_head(self) -> str | None:
        import subprocess

        found = subprocess.run(["git", "-C", str(self.workspace), "rev-parse", "HEAD"],
                               capture_output=True, text=True, check=False)
        return found.stdout.strip() if found.returncode == 0 else None

    def _sketch_run(self, pending: dict[str, Any]) -> None:
        head = self._git_head()
        if head != pending["revision"]:
            self.reply([f"HEAD a changé depuis l'annonce ({pending['revision'][:12]} → "
                        f"{str(head)[:12]}) : confirmation périmée, rien n'a été lancé."],
                       "blocked", numbered=False)
            return
        method = methods.resolve("sketch")
        self.say("Profils retenus : " + self._pool_text(self.session.pool))
        target = self._supervise(
            method, pending["problem"], pending["request"], self.session.last_run_id,
            writer=False, start=lambda: self.launcher(
                request=pending["request"], methodology="sketch",
                models=",".join(self.session.pool), base_commit=pending["revision"],
                **self._frozen_preferences(method)))
        if target:
            self._sketch_show(target)

    def _sketch_show(self, reference: str | None) -> None:
        import sketch
        from store import SQLiteStore

        runs = [item for item in self.store.runs(self.session.id)
                if item.run_id and item.methodology == "sketch"][::-1]
        if reference:
            runs = [item for item in runs if item.run_id.startswith(reference)]
        if not runs:
            self.say("Aucune esquisse d'architecture dans cette session.")
            return
        with SQLiteStore(self.database, initialize=False) as store:
            run = store.get_run(runs[0].run_id)
            self.reply(sketch.lines(store, run, self.workspace), "sketch", numbered=False,
                       run_id=run.id)

    # --- /validate-plan --------------------------------------------------------------

    def _plan_child(self, arguments: list[str]) -> Any:
        if self.planning_launcher is not None:
            return self.planning_launcher(arguments, None)
        return bridge.child(self.runtime_root, ["validate-plan", *arguments], None)

    def _plan_command(self, text: str) -> None:
        import plan_review as review

        words = text.split()
        if not words:
            self.say(USAGE["validate-plan"])
            return
        if words[0] == "--show":
            try:
                report = (review.load_report(self.runtime_root, words[1]) if len(words) > 1
                          else self._last_plan_report())
            except review.PlanReviewRefused as error:
                self.say(f"{error.detail}.")
                return
            self.reply(review.lines(report), "plan", numbered=False)
            return
        if words[0] != "--budget":
            # Plan enregistré par Potato : contrôle préalable réel, aucun modèle.
            try:
                report = review.check_saved(self.runtime_root, words[0])
            except review.PlanReviewRefused as error:
                self.say(f"{error.detail}. " + USAGE["validate-plan"])
                return
            report["id"] = str(uuid.uuid4())
            review.save_report(self.runtime_root, report)
            self.reply(review.lines(report), "plan", numbered=False)
            return
        try:
            parts = shlex.split(text)
        except ValueError:
            parts = text.split()
        if len(parts) < 3 or not parts[1].isdigit():
            self.say(USAGE["validate-plan"])
            return
        budget, rest, objective = int(parts[1]), parts[2:], ""
        if rest[:1] == ["--objective"] and len(rest) >= 3:
            objective, rest = rest[1], rest[2:]
        source = " ".join(rest)
        candidate = (self.workspace / source).resolve() if re.fullmatch(r"[\w./-]+", source) \
            else None
        is_file = bool(candidate and candidate.is_file()
                       and Path(self.workspace).resolve() in candidate.parents)
        if budget < 2:
            self.say("Il faut au moins --budget 2 (1 contrôle de connexion, 1 examen). Rien "
                     "n'a été appelé.")
            return
        if not self._ensure_pool():
            return
        self._ask(f"Vérification d'un plan libre ({'fichier ' + source if is_file else 'texte'}"
                  "), lecture seule : contrôles déterministes, puis 1 contrôle de connexion et "
                  f"1 examen par modèle, comptés dans ton plafond de {budget}. Le plan est "
                  "traité comme une donnée : rien n'est exécuté. Je lance ? (oui/non)",
                  {"kind": "confirm_plan_review", "budget": budget, "objective": objective,
                   "file": source if is_file else None,
                   "text": None if is_file else source})

    def _plan_review_run(self, pending: dict[str, Any]) -> None:
        import plan_review as review

        if self._budget_refuses("La revue de plan par modèles"):
            return
        report_id = str(uuid.uuid4())
        arguments = ["review", "--budget", str(pending["budget"]), "--objective",
                     pending.get("objective") or "", "--workspace", str(self.workspace),
                     "--models", ",".join(self.session.pool), "--report-id", report_id,
                     "--quiet",
                     *(["--file", pending["file"]] if pending.get("file")
                       else ["--text", pending.get("text") or ""])]
        try:
            self._plan_child(arguments)
        except SystemExit:
            pass  # l'issue est relue dans le rapport enregistré
        try:
            report = review.load_report(self.runtime_root, report_id)
        except review.PlanReviewRefused:
            self.reply(["Vérification non faite (voir le message ci-dessus). Rien n'a été "
                        "exécuté."], "blocked", numbered=False)
            return
        self.reply(review.lines(report), "plan", numbered=False)

    def _last_plan_report(self) -> dict[str, Any]:
        import json

        import plan_review as review

        found = sorted((Path(self.runtime_root) / "plan-reviews").glob("*.json"),
                       key=lambda path: path.stat().st_mtime)
        if not found:
            raise review.PlanReviewRefused("report_missing", "aucun rapport de plan")
        return json.loads(found[-1].read_text(encoding="utf-8"))

    def _planning_answer(self, pending: dict[str, Any], message: str) -> bool:
        from session_intent import is_no, is_yes

        if is_no(message):
            self.reply(["D'accord, rien n'est lancé."], "decision", numbered=False)
            return True
        if not is_yes(message):
            return False
        if pending["kind"] == "confirm_sketch":
            self._sketch_run(pending)
        else:
            self._plan_review_run(pending)
        return True
