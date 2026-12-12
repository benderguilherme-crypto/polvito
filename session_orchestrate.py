"""`/orchestrate` dans `potato session` : plusieurs objectifs, une vue commune.

  /orchestrate add [--after 1] [--project P] [--budget N] [--decision "Q ?"] [--pr o/r#N]
                   /méthode demande
  /orchestrate list | remove N | clear | consigne <texte>
  /orchestrate start --budget N [--parallel P] [--duree 6h] [--arriere-plan]
                                                 contrat affiché, puis un seul « oui »
  /orchestrate status | answer N <réponse> | resume [--arriere-plan] | cancel [N]

Le « oui » autorise les exécutions présentées ; jamais /commit, /publish ni /merge,
et jamais une réponse à une question à la place de l'utilisateur. Les consignes ne
viennent que de cette commande : une sortie de modèle ne les modifie pas.
"""

from __future__ import annotations

import json
import shlex
import uuid
from pathlib import Path
from typing import Any

import orchestration as orch
import session_bridge as bridge
import session_methods as methods
from session_store import contains_secret

USAGE = ("Usage : /orchestrate add [--after 1] [--project P] [--decision \"question ?\"] "
         "[--pr owner/repo#N] /méthode demande ; puis /orchestrate start --budget N [--parallel P] "
         "[--duree 6h] [--arriere-plan]. "
         "Aussi : list, remove N, clear, consigne <texte>, status, answer N <réponse>, "
         "resume, cancel [N].")


class OrchestrateFlow:
    orchestrate_launcher = None  # remplaçable en test : (arguments, on_interrupt)

    # --- brouillon -----------------------------------------------------------------

    def _draft_path(self) -> Path:
        return Path(self.runtime_root) / "orchestrations" / f"draft-{self.session.id}.json"

    def _draft(self) -> dict[str, Any]:
        path = self._draft_path()
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
        return {"objectives": [], "guidance": "", "orchestration": None}

    def _save_draft(self, draft: dict[str, Any]) -> None:
        path = self._draft_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(draft, ensure_ascii=False, indent=1), encoding="utf-8")

    def _orchestrate(self, arguments: list[str], on_interrupt: Any = None) -> Any:
        if self.orchestrate_launcher is not None:
            return self.orchestrate_launcher(arguments, on_interrupt)
        return bridge.child(self.runtime_root, ["orchestrate", *arguments], on_interrupt)

    # --- commande ------------------------------------------------------------------

    def _orchestrate_command(self, text: str) -> None:
        action, _, rest = text.strip().partition(" ")
        rest = rest.strip()
        draft = self._draft()
        if contains_secret(rest):
            self.say("Ton message semble contenir un secret : rien n'est enregistré. "
                     "Reformule sans la valeur sensible.")
            return
        if action == "add":
            try:
                orch.parse_objective(rest)
            except orch.OrchestrationRefused as error:
                self.say(f"{error.detail}. {USAGE}")
                return
            draft["objectives"].append(rest)
            self._save_draft(draft)
            self._orchestrate_list(draft)
        elif action == "list":
            self._orchestrate_list(draft)
        elif action == "remove" and rest.isdigit() and 1 <= int(rest) <= len(draft["objectives"]):
            draft["objectives"].pop(int(rest) - 1)
            self._save_draft(draft)
            self._orchestrate_list(draft)
        elif action == "clear":
            self._save_draft({"objectives": [], "guidance": "", "orchestration": None})
            self.say("Brouillon d'orchestration vidé.")
        elif action == "consigne" and rest:
            self._orchestrate_guidance(draft, rest)
        elif action == "start":
            self._orchestrate_prepare(draft, rest)
        elif action == "status" and draft.get("orchestration"):
            from orchestration_view import status_lines

            self.reply(status_lines(self.runtime_root, draft["orchestration"]),
                       "orchestrate:status", numbered=False)
        elif action in {"status", "answer", "resume", "cancel"} \
                and not draft.get("orchestration"):
            # Rien à lire ni à reprendre : le dire, au lieu de réafficher l'aide.
            self.say("Aucune orchestration lancée dans cette session. Prépare-la avec "
                     "/orchestrate add …, puis /orchestrate start --budget N.")
        elif action == "answer" and draft.get("orchestration"):
            self._orchestrate_answer(draft["orchestration"], rest)
        elif action == "resume" and draft.get("orchestration"):
            background = rest == "--arriere-plan"
            self._ask("Je reprends l'orchestration" + (" en arrière-plan" if background else "")
                      + " ? Rien de terminé n'est relancé ; chaque objectif en attente de "
                      "décision reste en attente ; l'échéance et le plafond restent ceux du "
                      "contrat. (oui/non)",
                      {"kind": "confirm_orchestrate_resume", "plan_id": draft["orchestration"],
                       "background": background})
        elif action == "cancel" and draft.get("orchestration"):
            target = rest if rest.isdigit() else None
            what = f"l'objectif {target} (et ses dépendants)" if target else \
                "toute l'orchestration (les objectifs terminés restent terminés)"
            self._ask(f"J'annule {what} ? (oui/non)", {"kind": "confirm_orchestrate_cancel",
                                                       "plan_id": draft["orchestration"],
                                                       "objective": target})
        else:
            self.say(USAGE)

    def _orchestrate_list(self, draft: dict[str, Any]) -> None:
        lines = [f"Brouillon d'orchestration ({len(draft['objectives'])} objectif(s)) :"]
        lines += [f"  {index}. {item}" for index, item in enumerate(draft["objectives"], 1)]
        lines.append(f"Consignes : {draft.get('guidance') or '(aucune)'}")
        lines.append("Lance-le avec /orchestrate start --budget N [--parallel P].")
        self.reply(lines, "orchestrate:draft", numbered=False)

    def _orchestrate_guidance(self, draft: dict[str, Any], text: str) -> None:
        if not draft.get("orchestration"):
            draft["guidance"] = " ".join(text.split())
            self._save_draft(draft)
            self.say(f"Consignes v1 du brouillon : {draft['guidance']}")
            return
        if getattr(self, "driven_by_channel", False):
            self.say("Refusé : une session pilotée par le canal n'enregistre pas de décision "
                     "de l'utilisateur sans question (oui/non) ; il la tape dans sa session "
                     "interactive.")
            return
        from orchestration_command import guidance

        result = guidance(draft["orchestration"], self.runtime_root, text)
        self.say(f"Consignes v{result['version']} enregistrées. Les recevront : objectif(s) "
                 f"{', '.join(result['future']) or 'aucun restant'}. Gardent leur version : "
                 f"{', '.join(result['kept']) or 'aucun'} (déjà lancés, y compris s'ils "
                 "sont repris).")

    def _orchestrate_prepare(self, draft: dict[str, Any], rest: str) -> None:
        words = shlex.split(rest)
        background = "--arriere-plan" in words
        words = [word for word in words if word != "--arriere-plan"]
        options = {words[index]: words[index + 1] for index in range(0, len(words) - 1, 2)}
        if "--budget" not in options or not options["--budget"].isdigit():
            self.say(USAGE)
            return
        if not draft["objectives"]:
            self.say("Aucun objectif : ajoute-les avec /orchestrate add … " + USAGE)
            return
        if not self._ensure_pool():
            return
        plan_id = str(uuid.uuid4())
        try:
            self._orchestrate(["prepare", *sum((["--objective", item]
                                                for item in draft["objectives"]), []),
                               "--workspace", str(self.workspace), "--models",
                               ",".join(self.session.pool), "--budget", options["--budget"],
                               "--parallel", options.get("--parallel", "2"),
                               "--guidance", draft.get("guidance", ""), "--plan-id", plan_id,
                               *(["--max-duration", options["--duree"]]
                                 if "--duree" in options else []), "--quiet"])
        except SystemExit:
            pass  # l'état est lu dans le contrat enregistré
        try:
            plan = orch.load_plan(self.runtime_root, plan_id)
        except orch.OrchestrationRefused:
            self.reply(["Préparation refusée (voir ci-dessus). Rien n'a été lancé."],
                       "blocked", numbered=False)
            return
        from orchestration_view import plan_lines

        self.reply(plan_lines(plan), "orchestrate:plan", numbered=False)
        if plan.state != orch.PREPARED:
            return
        self._ask(f"Je lance ces {len(plan.objectives)} objectif(s), au plus {plan.parallel} "
                  f"à la fois, sous le plafond global de {plan.cap} invocations"
                  + (", en arrière-plan" if background else "") + " ? (oui/non)",
                  {"kind": "confirm_orchestrate_run", "plan_id": plan_id,
                   "background": background})

    def _orchestrate_answer(self, plan_id: str, rest: str) -> None:
        if getattr(self, "driven_by_channel", False):
            self.say("Refusé : une session pilotée par le canal n'enregistre pas de décision "
                     "de l'utilisateur sans question (oui/non) ; il la tape dans sa session "
                     "interactive.")
            return
        from orchestration_command import answer

        objective, _, choice = rest.partition(" ")
        try:
            result = answer(plan_id, self.runtime_root, objective, choice.strip())
        except orch.OrchestrationRefused as error:
            self.say(f"{error.detail}.")
            return
        self.say(f"Décision enregistrée pour l'objectif {objective} : « {result['choice']} » — "
                 f"{result['effect']}."
                 + (f" Non lancés : {', '.join(result['skipped'])}." if result["skipped"]
                    else ""))
        self._ask("Je reprends l'orchestration maintenant ? (oui/non)",
                  {"kind": "confirm_orchestrate_resume", "plan_id": plan_id})

    # --- confirmations -------------------------------------------------------------

    def _orchestrate_answer_pending(self, pending: dict[str, Any], message: str) -> bool:
        from session_intent import is_no, is_yes

        if is_no(message):
            self.reply(["D'accord, rien n'est lancé."], "decision", numbered=False)
            return True
        if not is_yes(message):
            return False
        kind, plan_id = pending["kind"], pending["plan_id"]
        if kind == "confirm_orchestrate_cancel":
            from orchestration_command import cancel

            skipped = cancel(plan_id, self.runtime_root, pending.get("objective"))
            self.say(f"Annulation enregistrée ; non lancés : {', '.join(skipped) or 'aucun'}.")
            return True
        if pending.get("background"):
            # Même commande, processus détaché : l'état se relit avec /orchestrate status.
            if kind == "confirm_orchestrate_run":
                draft = self._draft()
                draft["orchestration"] = plan_id
                self._save_draft(draft)
            self._orchestrate(["run" if kind == "confirm_orchestrate_run" else "resume",
                               plan_id, "--background"])
            return True
        if kind == "confirm_orchestrate_resume":
            # Reprise ordinaire du run (`potato resume`) : verrou d'exécutant, enfants repris
            # par leur pilote, contrôles de connexion comptés dans le plafond.
            self._run_control("resume", plan_id)
            return True
        draft = self._draft()
        draft["orchestration"] = plan_id
        self._save_draft(draft)
        method = methods.resolve("orchestrate")
        plan = orch.load_plan(self.runtime_root, plan_id)
        self._supervise(method, plan.title, plan.title, self.session.last_run_id,
                        writer=False,
                        start=lambda: self._orchestrate(["run", plan_id], self.interrupt))
        return True

    def _orchestrate_summary(self, run_id: str) -> str | None:
        from orchestration_view import summary_line

        return summary_line(self.runtime_root, run_id)
