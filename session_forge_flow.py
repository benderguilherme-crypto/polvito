"""GitHub dans `potato session` : /publish, /pr, /fix-ci <budget>, /merge.

Chaque écriture distante a sa confirmation propre, posée sur un plan affiché et
recalculé après le « oui » : publier (push + PR) n'autorise jamais le merge ; le
merge exige son propre « oui » sur la PR et les commits affichés. /pr est une
lecture immédiate : la session reste réactive, l'état lu est journalisé.
"""

from __future__ import annotations

from typing import Any

import ci_diagnostics
import session_forge as forge
import session_forge_merge as merges


class ForgeFlow:
    def _forge_command(self, name: str, argument: str) -> None:
        try:
            if name == "publish":
                plan = forge.plan_publish(self.database, self.workspace, self.forge_factory,
                                          argument or None)
                self._ask("\n".join(forge.describe_publish(plan)),
                          {"kind": "confirm_publish", "plan": plan.signature()})
            elif name == "pr":
                _, lines = merges.observe(self.database, self.workspace, self.forge_factory)
                self.reply(lines, "forge", numbered=False)
            elif name == "merge":
                plan = merges.plan_merge(self.database, self.workspace, self.forge_factory)
                self._ask("\n".join(merges.describe_merge(plan)),
                          {"kind": "confirm_merge", "plan": plan.signature()})
            elif name == "fix-ci":
                budget = int(argument) if argument.strip().isdigit() else None
                plan = merges.plan_fix(self.database, self.workspace, self.forge_factory,
                                       budget)
                # Tout ce qui sera transmis est affiché, sans troncature.
                self._ask("\n".join(ci_diagnostics.describe(plan, merges.MAX_FIX_ROUNDS)),
                          {"kind": "confirm_fix", "plan": plan})
        except forge.ForgeRefused as refused:
            self.reply(refused.lines, "blocked", numbered=False)

    def _forge_answer(self, pending: dict[str, Any], yes: bool) -> None:
        kind, plan = pending["kind"], pending["plan"]
        if not yes:
            self.say({"confirm_publish": "D'accord : rien n'est publié.",
                      "confirm_merge": "D'accord : la PR n'est pas fusionnée.",
                      "confirm_fix": "D'accord : aucune correction lancée."}[kind])
            return
        try:
            if kind == "confirm_publish":
                lines = forge.execute_publish(self.database, plan, self.forge_factory)
            elif kind == "confirm_merge":
                lines = merges.execute_merge(self.database, plan, self.forge_factory)
            else:
                # Recalculé après le « oui » : la moindre différence avec ce qui a été
                # affiché (commit, PR, tour, budget, consigne, diagnostics) l'invalide.
                fresh = merges.plan_fix(self.database, self.workspace, self.forge_factory,
                                        plan["budget"])
                if fresh != plan:
                    raise forge.ForgeRefused(["La confirmation de correction est périmée "
                                              "(la PR, sa CI ou ses diagnostics ont changé). "
                                              "Redemande /fix-ci."])
                before = self.session.last_run_id
                self._launch(plan["instruction"], "bug-fix", writer=True,
                             budget=plan["budget"], exact=True,
                             diagnostics=plan["diagnostics"])
                if self.session.last_run_id and self.session.last_run_id != before:
                    merges.record_fix(self.database, plan,
                                      merges._published(self.database, self.workspace))
                else:
                    self.say("Aucun run de correction n'a démarré : aucun tour n'est compté.")
                return
        except forge.ForgeRefused as refused:
            lines = refused.lines
        except Exception as error:  # noqa: BLE001 — l'état distant est relu, jamais supposé
            lines = [f"Action GitHub interrompue ({type(error).__name__} : {error}). "
                     "/pr relira l'état réel avant toute nouvelle action."]
        self.reply(lines, "forge", numbered=False)
