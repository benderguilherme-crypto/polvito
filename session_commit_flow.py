"""Commit d'une livraison dans `potato session` : proposer, confirmer, constater.

Branché sur `PotatoSession` (proposition après un run livré, `/commit`, reprise
au démarrage). Les contrôles sont dans `session_commit`, l'exécution dans
`session_commit_git` ; ici seulement la conversation et l'historique.
"""

from __future__ import annotations

from typing import Any


class CommitFlow:
    def _propose_commit(self, *, run_id: str | None = None, message: str | None = None,
                        automatic: bool = False) -> None:
        """Proposition seule : rien n'est écrit avant un « oui » propre au commit."""

        import session_commit as commits

        for line in self._recover_commits():  # un commit interrompu est constaté d'abord
            self.say(line)
        launches = self.store.runs(self.session.id)
        labels = {item.run_id: (item.user_message, item.methodology) for item in launches}
        try:
            # Une mission compte par les runs de ses étapes, jamais par son identifiant.
            plan = commits.prepare(self.database, self.workspace,
                                   dict.fromkeys(self._lineage_run_ids()),
                                   run_id=run_id, message=message, labels=labels)
        except commits.CommitRefused as refused:
            if automatic and refused.quiet:
                return
            lead = ["Commit non proposé : " + refused.lines[0],
                    "/commit pour réessayer une fois corrigé."] if automatic else refused.lines
            self.reply(lead, "blocked", numbered=False, run_id=run_id)
            return
        self._ask("\n".join(commits.describe(plan)),
                  {"kind": "confirm_commit", "plan": plan.signature()})

    def _commit(self, plan: dict[str, Any]) -> None:
        import session_commit_git as executor

        try:
            result = executor.execute(self.database, plan)
            lines, outcome = result.lines, result.status
        except Exception as error:  # noqa: BLE001 — l'état réel est relu dans le journal
            lines = [f"Commit interrompu par une erreur ({type(error).__name__} : {error})."]
            try:
                from session_commit_recovery import recover

                found = recover(self.database, self.workspace)
                lines += [line for item in found for line in item.lines] or [
                    "Aucun commit de livraison n'a été retrouvé sur la branche ; "
                    "vérifie git status."]
            except Exception:  # noqa: BLE001 — sans journal lisible, on ne conclut rien
                lines.append("État du commit inconnu : vérifie git log et git status avant "
                             "de redemander /commit.")
            outcome = "incomplete"
        self.reply(lines, "commit" if outcome != "refused" else "blocked", numbered=False,
                   run_id=plan.get("run_id"))

    def _recover_commits(self) -> list[str]:
        try:
            from session_commit_recovery import recover

            found = recover(self.database, self.workspace)
        except Exception:  # noqa: BLE001 — une reprise illisible ne bloque pas la session
            return []
        for item in found:
            self.store.add_turn(self.session.id, "potato", "commit", "\n".join(item.lines),
                                item.run_id)
        return [line for item in found for line in item.lines]
