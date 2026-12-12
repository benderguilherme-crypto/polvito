"""`/swarm --write --budget N <objectif>` depuis `potato session`.

Deux « oui » distincts, comme pour tout ce qui dépense ou écrit :
1. préparer le découpage (contrôles de connexion + un appel readonly compté
   dans le plafond) ; rien n'est écrit ;
2. lancer les rédacteurs affichés, sur la base Git affichée, sous le plafond
   affiché. Le run est l'exécution ordinaire du ProgramCoordinator, suivie par
   la même supervision que les autres lancements (pause, rattachement, /commit).

`/swarm` sans `--write` ne lance rien : le swarm en lecture seule reste celui
des spécialistes de /how et /why.
"""

from __future__ import annotations

import uuid
from typing import Any

import parallel_write as pw
import session_bridge as bridge
import session_methods as methods
from session_store import contains_secret

USAGE = "Usage : /swarm --write --budget N <objectif>. Rien n'a été lancé."


def parse_swarm_arguments(text: str) -> tuple[bool, int | None, str, str | None]:
    """(écriture, budget, objectif, erreur) ; options en tête, dans n'importe quel ordre."""

    words = text.split()
    write, budget, index = False, None, 0
    while index < len(words) and words[index].startswith("--"):
        if words[index] == "--write":
            write, index = True, index + 1
        elif words[index] == "--budget":
            if index + 1 >= len(words) or not words[index + 1].isdigit() \
                    or int(words[index + 1]) < 1:
                return write, None, "", "--budget attend un nombre entier d'invocations (≥ 1)."
            budget, index = int(words[index + 1]), index + 2
        else:
            return write, budget, "", f"option inconnue : {words[index]}."
    objective = text.split(None, index)[index] if index < len(words) else ""
    return write, budget, objective.strip(), None


def swarm_child(runtime_root: Any, arguments: list[str], on_interrupt: Any = None) -> int:
    return bridge.child(runtime_root, ["swarm-write", *arguments], on_interrupt)


class SwarmFlow:
    swarm_launcher = None  # remplaçable en test : (action, arguments, on_interrupt)

    def _swarm(self, arguments: list[str], on_interrupt: Any = None) -> Any:
        if self.swarm_launcher is not None:
            return self.swarm_launcher(arguments, on_interrupt)
        return swarm_child(self.runtime_root, arguments, on_interrupt)

    def _swarm_command(self, text: str) -> None:
        if self._budget_refuses("Le Swarm"):
            return  # sa préparation appelle déjà des modèles (connexions, découpage)
        write, budget, objective, problem = parse_swarm_arguments(text)
        if problem:
            self.say(problem + " " + USAGE)
            return
        if not write:
            self.say("Le swarm en lecture seule reste celui des spécialistes de /how et /why "
                     "(lancés en parallèle quand la question s'y prête). Pour faire écrire "
                     "plusieurs agents en parallèle : /swarm --write --budget N <objectif>.")
            return
        if budget is None or not objective:
            self.say(USAGE)
            return
        if contains_secret(objective):
            self.say("Ton message semble contenir un secret : je ne l'envoie à aucun modèle. "
                     "Reformule sans la valeur sensible.")
            return
        if not self._ensure_pool() or not self._ready_to_write("feature"):
            return
        self._ask(
            f"Écriture parallèle : « {objective} ». D'abord, je prépare le découpage : un "
            f"contrôle de connexion par profil employé (hors plafond), puis 1 appel de modèle "
            f"en lecture seule compté dans ton plafond de {budget} invocations. Rien n'est "
            f"écrit, base {self.checked_base[:12]}. Je prépare ? (oui/non)",
            {"kind": "confirm_swarm_prepare", "objective": objective, "budget": budget})

    def _ensure_pool(self) -> bool:
        if self.session.pool:
            return True
        try:
            pool, source = self.pool_resolver()
        except Exception as error:  # noqa: BLE001 — refus du choix : rien n'est lancé
            self.say(f"Choix des modèles refusé : {error}. Rien n'a été lancé. "
                     "Utilise /pool <profils> (voir `potato profiles`).")
            return False
        self.store.set_pool(self.session.id, pool, source)
        self.session = self.store.get(self.session.id)
        return True

    def _swarm_answer(self, pending: dict[str, Any], message: str) -> bool:
        from session_intent import is_no, is_yes

        if is_no(message):
            self.reply(["D'accord, rien n'est lancé."], "decision", numbered=False)
            return True
        if not is_yes(message):
            return False
        if pending["kind"] == "confirm_swarm_prepare":
            self._swarm_prepare(pending["objective"], int(pending["budget"]))
        else:
            self._swarm_run(pending["plan_id"])
        return True

    def _swarm_prepare(self, objective: str, budget: int) -> None:
        if not self._ready_to_write("feature"):  # recontrôlé juste avant de dépenser
            return
        plan_id = str(uuid.uuid4())
        self.say("Profils autorisés : " + self._pool_text(self.session.pool))
        try:
            self._swarm(["prepare", objective, "--workspace", str(self.workspace),
                         "--models", ",".join(self.session.pool), "--budget", str(budget),
                         "--plan-id", plan_id, "--expected-base", self.checked_base,
                         "--quiet", *bridge.preference_arguments(
                             self.runtime_root, self.preference_snapshot())])
        except SystemExit:
            pass  # l'état est lu dans le plan enregistré, jamais dans le code de sortie
        except Exception as error:  # noqa: BLE001
            self.say(f"Préparation impossible : {error}. Rien n'a été écrit.")
            return
        try:
            plan = pw.load_plan(self.runtime_root, plan_id)
        except pw.ParallelWriteRefused:
            self.reply(["Préparation refusée avant tout appel de modèle (voir le message "
                        "ci-dessus). Rien n'a été écrit."], "blocked", numbered=False)
            return
        from parallel_write_view import plan_lines

        lines = plan_lines(plan, self.runtime_root)
        self.reply(lines, "swarm:plan", numbered=False)
        if plan.state != pw.PREPARED:
            return
        writers = sorted({unit["writer"] for unit in plan.units})
        self._ask(f"Je lance ces {len(plan.units)} rédacteurs en même temps ({', '.join(writers)}),"
                  f" depuis {plan.base_commit[:12]}, plafond {plan.budget} invocations ? Le "
                  "résultat assemblé ne sera appliqué au dépôt que s'il passe la vérification "
                  "officielle. (oui/non)", {"kind": "confirm_swarm_run", "plan_id": plan_id})

    def _swarm_run(self, plan_id: str) -> None:
        try:
            plan = pw.load_plan(self.runtime_root, plan_id)
        except pw.ParallelWriteRefused as error:
            self.say(f"{error.detail}. Rien n'a été lancé.")
            return
        if plan.state != pw.PREPARED:
            self.say(f"Ce plan est à l'état {plan.state} : rien n'a été lancé.")
            return
        if not self._ready_to_write("feature"):
            return
        if self.checked_base != plan.base_commit:
            self.reply([f"HEAD ({str(self.checked_base)[:12]}) n'est plus la base du plan "
                        f"({plan.base_commit[:12]}). Rien n'a été lancé : redemande "
                        "/swarm --write pour préparer un nouveau découpage."],
                       "blocked", numbered=False)
            return
        method = methods.resolve("swarm")
        self._supervise(method, plan.objective, plan.objective,
                        self.session.last_run_id, writer=True,
                        start=lambda: self._swarm(["run", "--plan-id", plan_id],
                                                  self.interrupt))
