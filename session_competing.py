"""`/arena --implementations N --budget B <objectif>` dans `potato session`.

Préparer (contrôles de connexion comptés), lancer les N variantes, appliquer la
variante retenue : trois « oui » distincts ; /commit garde le sien. `/arena --show
[run]` relit le résultat dans les preuves, sans modèle. Sans `--implementations`,
/arena garde son comportement (propositions jugées, puis un seul rédacteur).
"""

from __future__ import annotations

import uuid
from typing import Any

import autonomous as auto
import implementations as impl
import session_bridge as bridge
import session_methods as methods
from session_performance import parse
from session_store import contains_secret

OPTIONS = {"--implementations": (2, impl.MAX_IMPLEMENTATIONS), "--budget": (1, None),
           "--minutes": (1, auto.MAX_MINUTES)}
USAGE = ("Usage : /arena --implementations N --budget B [--minutes M] <objectif> — N "
         "solutions écrites dans des clones isolés, vérifiées, une retenue ; /arena --launch "
         "<contrat> lance un contrat préparé ; /arena --show [run] relit un résultat sans "
         "modèle.")
KINDS = {"confirm_impl_prepare", "confirm_impl_run"}


class CompetingFlow:
    def _competing_command(self, text: str) -> None:
        words = text.split()
        if words[:1] == ["--show"]:
            self._competing_show(words[1] if len(words) > 1 else None)
            return
        if self._budget_refuses("La comparaison d'implémentations"):
            return  # sa préparation contrôle déjà des connexions
        if words[:1] == ["--launch"]:
            self._competing_relaunch(words[1] if len(words) > 1 else "")
            return
        options, objective, problem = parse(text, OPTIONS, set())
        if problem or "budget" not in options or "implementations" not in options \
                or not objective:
            self.say((problem or "") + " " + USAGE)
            return
        if contains_secret(objective):
            self.say("Ton message semble contenir un secret : je ne l'envoie nulle part. "
                     "Reformule sans la valeur sensible.")
            return
        if not self._ensure_pool() or not self._ready_to_write("feature"):
            return
        self._ask(f"Implémentations concurrentes : « {objective} », {options['implementations']} "
                  "variantes. D'abord je prépare le contrat (rien n'est écrit) : un contrôle de "
                  "connexion par profil employé, compté dans ton plafond de "
                  f"{options['budget']}. Base {self.checked_base[:12]}. Je prépare ? (oui/non)",
                  {"kind": "confirm_impl_prepare", "objective": objective,
                   "count": options["implementations"], "budget": options["budget"],
                   "minutes": options.get("minutes", auto.DEFAULT_MINUTES)})

    def _competing_child(self, arguments: list[str], on_interrupt: Any = None) -> Any:
        if getattr(self, "competing_launcher", None) is not None:
            return self.competing_launcher(arguments, on_interrupt)
        return bridge.child(self.runtime_root, ["arena-implementations", *arguments],
                            on_interrupt)

    def _competing_prepare(self, pending: dict[str, Any]) -> None:
        from implementations_view import plan_lines

        if not self._ready_to_write("feature"):
            return
        plan_id = str(uuid.uuid4())
        try:
            self._competing_child([
                "prepare", pending["objective"], "--workspace", str(self.workspace),
                "--models", ",".join(self.session.pool), "--budget", str(pending["budget"]),
                "--implementations", str(pending["count"]), "--minutes",
                str(pending["minutes"]), "--plan-id", plan_id, "--expected-base",
                self.checked_base, "--quiet",
                *bridge.preference_arguments(self.runtime_root, self.preference_snapshot())])
        except SystemExit:
            pass  # l'issue est relue dans le plan enregistré
        try:
            plan = auto.load_plan(self.runtime_root, plan_id)
        except auto.AutonomousRefused:
            self.reply(["Préparation refusée (voir le message ci-dessus). Rien n'a été "
                        "écrit."], "blocked", numbered=False)
            return
        self.reply(plan_lines(plan, self.runtime_root), "arena:plan", numbered=False)
        if plan.state != auto.PREPARED:
            return
        self.say(f"Pour vérifier ce plan avant de l'engager : /validate-plan {plan_id[:8]} "
                 f"(sans modèle), puis /arena --launch {plan_id[:8]}.")
        self._ask_competing_run(plan)

    def _competing_relaunch(self, reference: str) -> None:
        """Confirmation de lancement redemandée pour un contrat préparé (après examen)."""

        from implementations_view import plan_lines

        found = sorted((self.runtime_root / "autonomous").glob(f"{reference}*.json")) \
            if len(reference) >= 8 else []
        if len(found) != 1:
            self.say("Contrat introuvable : /arena --launch <identifiant d'au moins 8 "
                     "caractères>.")
            return
        plan = auto.load_plan(self.runtime_root, found[0].stem)
        if not plan.implementations or plan.state != auto.PREPARED:
            self.say(f"Ce contrat n'est pas un contrat d'implémentations prêt ({plan.state}) : "
                     "rien n'a été lancé.")
            return
        if not self._ready_to_write("feature"):
            return
        self.reply(plan_lines(plan, self.runtime_root), "arena:plan", numbered=False)
        self._ask_competing_run(plan)

    def _ask_competing_run(self, plan: Any) -> None:
        self._ask(f"Je lance les {plan.cycles} variantes depuis {plan.base_commit[:12]}, sous "
                  "ces plafonds et ces critères figés ? Ce « oui » vaut pour toutes les "
                  "variantes et le juge, dans des clones isolés ; l'application au dépôt te "
                  "sera demandée à part. (oui/non)",
                  {"kind": "confirm_impl_run", "plan_id": plan.plan_id})

    def _competing_run(self, plan_id: str) -> None:
        try:
            plan = auto.load_plan(self.runtime_root, plan_id)
        except auto.AutonomousRefused as error:
            self.say(f"{error.detail}. Rien n'a été lancé.")
            return
        if plan.state != auto.PREPARED or not plan.implementations:
            self.say(f"Ce contrat est à l'état {plan.state} : rien n'a été lancé.")
            return
        if not self._ready_to_write("feature"):
            return
        if self.checked_base != plan.base_commit:
            self.reply([f"HEAD ({str(self.checked_base)[:12]}) n'est plus la base du contrat "
                        f"({plan.base_commit[:12]}) : confirmation périmée, rien n'a été "
                        "lancé."], "blocked", numbered=False)
            return
        target = self._supervise(
            methods.resolve("arena"), plan.objective, plan.objective,
            self.session.last_run_id, writer=False,
            start=lambda: self._competing_child(["run", "--plan-id", plan_id],
                                                self.interrupt))
        if target:
            self._competing_show(target)
            self._autonomous_followup(target)

    def _competing_show(self, reference: str | None) -> None:
        from implementations_view import run_lines
        from store import SQLiteStore

        target = self._competing_target(reference)
        if target is None:
            self.say("Aucun run d'implémentations concurrentes trouvé dans cette session.")
            return
        with SQLiteStore(self.database, initialize=False) as store:
            run = store.get_run(target)
            self.reply(run_lines(store, run, self.runtime_root), "arena:result",
                       numbered=False, run_id=target)

    def _competing_target(self, reference: str | None) -> str | None:
        from store import SQLiteStore

        candidates = [item.run_id for item in self.store.runs(self.session.id)
                      if item.run_id][::-1]
        if reference:
            candidates = [item for item in candidates if item.startswith(reference)]
        with SQLiteStore(self.database, initialize=False) as store:
            for run_id in candidates:
                try:
                    spec = store.get_run(run_id).spec
                except Exception:  # noqa: BLE001 — run illisible : on passe
                    continue
                if impl.contract_of(spec.get("autonomous") or {}):
                    return run_id
        return None

    def _competing_answer(self, pending: dict[str, Any], message: str) -> bool:
        from session_intent import is_no, is_yes

        if is_no(message):
            self.reply(["D'accord, rien n'est lancé ni écrit."], "decision", numbered=False)
            return True
        if not is_yes(message):
            return False
        if pending["kind"] == "confirm_impl_prepare":
            self._competing_prepare(pending)
        else:
            self._competing_run(pending["plan_id"])
        return True
