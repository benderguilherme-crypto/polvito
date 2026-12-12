"""`/autonomous-run --budget N [--cycles C] [--minutes M] <objectif>` dans `potato session`.

Trois « oui » distincts, chacun pour ce qu'il autorise :
1. préparer le contrat (contrôles de connexion + un appel readonly, comptés dans
   le plafond de modèles) ; rien n'est écrit ;
2. lancer TOUS les cycles affichés, dans des clones isolés, sous les plafonds
   affichés : une seule confirmation pour la boucle entière ;
3. appliquer au dépôt le résultat vérifié (potato apply, contrôles existants).
/commit, /publish et /merge gardent leurs propres confirmations.

Le run est l'exécution ordinaire du ProgramCoordinator, suivie par la même
supervision que les autres lancements : Ctrl+C = pause, /resume, /cancel.
"""

from __future__ import annotations

import uuid
from typing import Any

import autonomous as auto
import session_bridge as bridge
import session_methods as methods
from session_store import contains_secret

USAGE = ("Usage : /autonomous-run --budget N [--cycles C] [--minutes M] <objectif> "
         "(N : invocations de modèles au total). Rien n'a été lancé.")
OPTIONS = {"--budget": (1, None), "--cycles": (1, auto.MAX_CYCLES),
           "--minutes": (1, auto.MAX_MINUTES)}


def parse_arguments(text: str) -> tuple[dict[str, int], str, str | None]:
    """(options, objectif, erreur) ; options en tête, dans n'importe quel ordre."""

    words, values, index = text.split(), {}, 0
    while index < len(words) and words[index].startswith("--"):
        name = words[index]
        if name not in OPTIONS:
            return values, "", f"option inconnue : {name}."
        low, high = OPTIONS[name]
        if index + 1 >= len(words) or not words[index + 1].isdigit() \
                or int(words[index + 1]) < low or (high and int(words[index + 1]) > high):
            bound = f"{low} à {high}" if high else f"≥ {low}"
            return values, "", f"{name} attend un entier ({bound})."
        values[name.removeprefix("--")], index = int(words[index + 1]), index + 2
    objective = text.split(None, index)[index] if index < len(words) else ""
    return values, objective.strip(), None


class AutonomousFlow:
    autonomous_launcher = None  # remplaçable en test : (arguments, on_interrupt)

    def _autonomous(self, arguments: list[str], on_interrupt: Any = None) -> Any:
        if self.autonomous_launcher is not None:
            return self.autonomous_launcher(arguments, on_interrupt)
        return bridge.child(self.runtime_root, ["autonomous-run", *arguments], on_interrupt)

    def _autonomous_command(self, text: str) -> None:
        if self._budget_refuses("Le mode autonome"):
            return  # sa préparation contrôle déjà des connexions
        options, objective, problem = parse_arguments(text)
        if problem:
            self.say(problem + " " + USAGE)
            return
        if "budget" not in options or not objective:
            self.say(USAGE)
            return
        if contains_secret(objective):
            self.say("Ton message semble contenir un secret : je ne l'envoie à aucun modèle. "
                     "Reformule sans la valeur sensible.")
            return
        if not self._ensure_pool() or not self._ready_to_write("feature"):
            return
        cycles = options.get("cycles", auto.DEFAULT_CYCLES)
        minutes = options.get("minutes", auto.DEFAULT_MINUTES)
        self._ask(
            f"Mode autonome : « {objective} ». D'abord, je prépare le contrat : un contrôle de "
            "connexion par profil employé puis 1 appel de modèle en lecture seule qui propose "
            f"des critères de réussite vérifiables, comptés dans ton plafond de "
            f"{options['budget']} invocations de modèles. Rien n'est écrit, base "
            f"{self.checked_base[:12]}. Je prépare ? (oui/non)",
            {"kind": "confirm_autonomous_prepare", "objective": objective,
             "budget": options["budget"], "cycles": cycles, "minutes": minutes})

    def _autonomous_answer(self, pending: dict[str, Any], message: str) -> bool:
        from session_intent import is_no, is_yes

        if is_no(message):
            self.reply(["D'accord, rien n'est lancé ni appliqué."], "decision", numbered=False)
            return True
        if not is_yes(message):
            return False
        kind = pending["kind"]
        if kind == "confirm_autonomous_prepare":
            self._autonomous_prepare(pending)
        elif kind == "confirm_autonomous_run":
            self._autonomous_run(pending["plan_id"])
        else:
            self._autonomous_apply(pending["run_id"])
        return True

    def _autonomous_prepare(self, pending: dict[str, Any]) -> None:
        if not self._ready_to_write("feature"):  # recontrôlé juste avant de dépenser
            return
        plan_id = str(uuid.uuid4())
        self.say("Profils autorisés : " + self._pool_text(self.session.pool))
        try:
            self._autonomous(["prepare", pending["objective"], "--workspace",
                              str(self.workspace), "--models", ",".join(self.session.pool),
                              "--budget", str(pending["budget"]), "--cycles",
                              str(pending["cycles"]), "--minutes", str(pending["minutes"]),
                              "--plan-id", plan_id, "--expected-base", self.checked_base,
                              "--quiet", *bridge.preference_arguments(
                                  self.runtime_root, self.preference_snapshot())])
        except SystemExit:
            pass  # l'état est lu dans le contrat enregistré, jamais dans le code de sortie
        except Exception as error:  # noqa: BLE001
            self.say(f"Préparation impossible : {error}. Rien n'a été écrit.")
            return
        try:
            plan = auto.load_plan(self.runtime_root, plan_id)
        except auto.AutonomousRefused:
            self.reply(["Préparation refusée (voir le message ci-dessus). Rien n'a été "
                        "écrit."], "blocked", numbered=False)
            return
        from autonomous_view import plan_lines

        self.reply(plan_lines(plan, self.runtime_root), "autonomous:plan", numbered=False)
        if plan.state != auto.PREPARED:
            return
        self._ask(f"Je lance jusqu'à {plan.cycles} cycle(s) avec {plan.writer['profile']}, "
                  f"depuis {plan.base_commit[:12]}, sous ces plafonds ? Ce « oui » vaut pour "
                  "tous les cycles, dans des clones isolés ; l'application au dépôt te sera "
                  "demandée à part. (oui/non)", {"kind": "confirm_autonomous_run",
                                                 "plan_id": plan_id})

    def _autonomous_run(self, plan_id: str) -> None:
        try:
            plan = auto.load_plan(self.runtime_root, plan_id)
        except auto.AutonomousRefused as error:
            self.say(f"{error.detail}. Rien n'a été lancé.")
            return
        if plan.state != auto.PREPARED:
            self.say(f"Ce contrat est à l'état {plan.state} : rien n'a été lancé.")
            return
        if not self._ready_to_write("feature"):
            return
        if self.checked_base != plan.base_commit:
            self.reply([f"HEAD ({str(self.checked_base)[:12]}) n'est plus la base du contrat "
                        f"({plan.base_commit[:12]}). Rien n'a été lancé : redemande "
                        "/autonomous-run pour préparer un nouveau contrat."],
                       "blocked", numbered=False)
            return
        method = methods.resolve("autonomous-run")
        # writer=False : rien n'est appliqué automatiquement ; voir _autonomous_followup.
        target = self._supervise(method, plan.objective, plan.objective,
                                 self.session.last_run_id, writer=False,
                                 start=lambda: self._autonomous(["run", "--plan-id", plan_id],
                                                                self.interrupt))
        if target:
            self._autonomous_followup(target)

    def _autonomous_followup(self, run_id: str) -> None:
        """Objectif atteint et vérifié : l'application au dépôt est une décision à part."""

        from autonomous_view import awaiting_application

        if not awaiting_application(self.database, run_id):
            return
        reached = {"hillclimb": "Gain confirmé au protocole et vérifié",
                   "implementations": "Variante retenue selon les critères annoncés et "
                                      "vérifiée"}.get(self._run_methodology(run_id),
                                                      "Objectif atteint et vérifié")
        self._ask(f"{reached} (run {run_id[:8]}). Le résultat est hors du "
                  "dépôt. Je l'applique au dépôt, avec les contrôles de livraison habituels ? "
                  "(/commit restera une étape séparée) (oui/non)",
                  {"kind": "confirm_autonomous_apply", "run_id": run_id})

    def _run_methodology(self, run_id: str) -> str | None:
        from store import SQLiteStore

        try:
            with SQLiteStore(self.database, initialize=False) as store:
                spec = store.get_run(run_id).spec
        except Exception:  # noqa: BLE001 — sans preuve lisible, libellé générique
            return None
        contract = spec.get("autonomous") or {}
        if isinstance(contract.get("implementations"), dict):
            return "implementations"
        return "hillclimb" if isinstance(contract.get("performance"), dict) \
            else "autonomous-run"

    def _autonomous_apply(self, run_id: str) -> None:
        try:
            if self.autonomous_launcher is not None:
                self.autonomous_launcher(["apply", run_id], None)
            else:
                bridge.child(self.runtime_root, ["apply", run_id], None)
        except SystemExit:
            pass  # l'issue est relue dans le journal de livraison du run
        self._propose_commit(run_id=run_id, automatic=True)

    def _autonomous_summary(self, run_id: str) -> str | None:
        from autonomous_view import summary_line
        from store import SQLiteStore

        try:
            with SQLiteStore(self.database, initialize=False) as store:
                return summary_line(store, store.get_run(run_id))
        except Exception:  # noqa: BLE001 — l'affichage ne décide de rien
            return None
