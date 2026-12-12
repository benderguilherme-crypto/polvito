"""/preferences, /correct, /reflect, /automate-me dans `potato session` — sans modèle.

Toute mémorisation durable affiche le texte exact et sa portée, puis attend un « oui ».
Une consigne ponctuelle ne passe jamais par ici : elle vaut pour sa demande seulement,
et prime sur une préférence enregistrée. Rien ici n'écrit dans CLAUDE.md, AGENTS.md
ni dans les réglages des clients, et rien ne lance de travail.
"""

from __future__ import annotations

from typing import Any

import preferences as prefs
import project_history as history
import project_recall as recall
import reflect
import session_assist as assist
from memory import utc_now
from session_intent import _fold, is_no, is_yes
from session_store import contains_secret

COMMANDS = {"preferences", "correct", "reflect", "automate-me"}
USAGE = ("Usage : /preferences [add [--global] <texte> | edit <n> <texte> | disable <n> | "
         "delete <n> | history <n>] — disable et delete invalident la préférence sans "
         "l'effacer : elle reste dans l'historique")


class PreferencesFlow:
    # --- accès ------------------------------------------------------------------------

    def _preferences(self) -> prefs.Preferences:
        return prefs.for_project(self.runtime_root, self.workspace)

    def _provenance(self, origin: str) -> str:
        return f"session {self.session.id[:8]} · {origin} · {utc_now()[:19]}"

    def preference_snapshot(self) -> dict[str, Any] | None:
        """Préférences actives figées pour un nouveau travail (None s'il n'y en a pas)."""

        return prefs.snapshot_for(self.runtime_root, self.workspace)

    def _preferences_command(self, name: str, text: str) -> None:
        if contains_secret(text):
            self.say("Ton message semble contenir un secret : rien n'est enregistré.")
            return
        {"preferences": self._preferences_manage, "correct": self._correct,
         "reflect": self._reflect, "automate-me": self._automate}[name](text.strip())

    # --- /preferences ------------------------------------------------------------------

    def _preferences_manage(self, text: str) -> None:
        action, _, rest = text.partition(" ")
        rest = rest.strip()
        store = self._preferences()
        active = store.active()
        if not action or action == "list":
            lines = [prefs.render(item, index) for index, item in enumerate(active, 1)]
            self.reply(lines or ["Aucune préférence active pour ce projet. "
                                 "/preferences add <texte> pour en proposer une."],
                       "preferences", numbered=False)
            return
        if action == "add":
            scope = prefs.GLOBAL if rest.startswith("--global") else prefs.PROJECT
            body = rest.removeprefix("--global").strip()
            self._propose_preference("add", body, scope)
            return
        if action == "history" and not rest:
            # Tout l'historique, préférences désactivées ou supprimées comprises.
            entries = store.all()
            self.reply([prefs.render(item) + f" — {item.status}"
                        + (f" ({item.reason})" if item.reason else "") for item in entries]
                       or ["Aucune préférence enregistrée pour ce projet."], "preferences",
                       numbered=False)
            return
        number, _, body = rest.partition(" ")
        if not number.isdigit() or not 1 <= int(number) <= len(active):
            self.say(f"Préférence introuvable ({number or '?'}) : /preferences pour la liste. "
                     + USAGE)
            return
        target = active[int(number) - 1]
        if action == "history":
            self.reply([prefs.render(item) + (f" — {item.status}"
                                              + (f" ({item.reason})" if item.reason else ""))
                        for item in store.history(target.lineage)], "preferences",
                       numbered=False)
        elif action == "edit" and body.strip():
            self._propose_preference("edit", body.strip(), target.scope, target)
        elif action in {"disable", "delete"}:
            self._propose_preference(action, target.text, target.scope, target)
        else:
            self.say(USAGE)

    def _propose_preference(self, action: str, text: str, scope: str,
                            target: prefs.Preference | None = None, origin: str = "explicit"
                            ) -> None:
        if action in {"add", "edit"}:
            problem = prefs.refusal(text)
            if problem:
                self.reply([f"Refusé : {problem}. Rien n'est enregistré."], "preferences",
                           numbered=False)
                return
        where = ("globale (tous les projets de ce runtime)" if scope == prefs.GLOBAL
                 else "ce projet")
        question = {
            "add": f"Mémoriser la préférence « {text} » (portée : {where}) ?",
            "edit": f"Remplacer « {target.text if target else ''} » par « {text} » (portée : "
                    f"{where}, nouvelle version v{(target.version if target else 0) + 1}) ?",
            "disable": f"Désactiver « {text} » ? Elle n'agira plus sur les nouveaux travaux.",
            "delete": f"Supprimer « {text} » ? Elle n'agira plus ; sa trace reste dans "
                      "l'historique des versions.",
        }[action]
        self._ask(question + " Elle ne vaut que pour la présentation et les conventions, "
                  "jamais pour un budget ou une autorisation. (oui/non)",
                  {"kind": "confirm_preference", "action": action, "text": text,
                   "scope": scope, "target": target.memory_id if target else None,
                   "origin": origin})

    def _preferences_answer_pending(self, pending: dict[str, Any], message: str) -> bool:
        if pending.get("action") in assist.ACTIONS:  # contrôle, règle, note, skill
            return assist.answer(self, pending, message)
        kind = pending.get("kind")
        if kind == "preference_choice":
            choice = _fold(message).strip("#")
            options = pending.get("candidates") or []
            if choice.isdigit() and 1 <= int(choice) <= len(options):
                target = self._find(options[int(choice) - 1])
                if target is not None:
                    self._propose_preference("edit", pending["text"], target.scope, target,
                                             origin="correct")
                return True
            return False
        if is_no(message):
            self.reply(["D'accord : rien n'est enregistré ni modifié."], "decision",
                       numbered=False)
            return True
        if not is_yes(message):
            return False
        store = self._preferences()
        target = self._find(pending.get("target")) if pending.get("target") else None
        provenance = self._provenance(pending.get("origin") or "explicit")
        try:
            if pending["action"] == "add":
                saved = store.add(pending["text"], scope=pending["scope"],
                                  origin=pending.get("origin") or "explicit",
                                  provenance=provenance)
                line = f"Préférence enregistrée : {prefs.render(saved)}."
            elif target is None:
                line = "Cette préférence n'est plus active : rien n'est modifié."
            elif pending["action"] == "edit":
                saved = store.edit(target, pending["text"],
                                   origin=pending.get("origin") or "explicit",
                                   provenance=provenance)
                line = (f"Nouvelle version : {prefs.render(saved)}. L'ancienne reste dans "
                        "l'historique ; les runs passés gardent celle qu'ils ont utilisée.")
            else:
                store.disable(target, "supprimée" if pending["action"] == "delete"
                              else "désactivée")
                line = (f"Préférence {'supprimée' if pending['action'] == 'delete' else 'désactivée'}"
                        " : elle n'agit plus sur les nouveaux travaux.")
        except prefs.PreferenceRefused as refused:
            line = f"Refusé : {refused}. Rien n'est enregistré."
        self.reply([line], "preferences", numbered=False)
        return True

    def _find(self, memory_id: str | None) -> prefs.Preference | None:
        return next((item for item in self._preferences().active()
                     if item.memory_id == memory_id), None)

    # --- /correct -------------------------------------------------------------------

    def _correct(self, text: str) -> None:
        """Corrige une préférence mémorisée ; jamais une preuve ni un résultat passé."""

        action, _, rest = text.partition(" ")
        if action in assist.CORRECT_ACTIONS:  # erreurs répétées et contrôles prouvés
            assist.correct(self, action, rest.strip())
            return
        if not text:
            self.say("Usage : /correct <n>: <nouveau texte>, ou /correct <correction> "
                     "(préférence) ; /correct classes | controle <n> [--fautif <sha>] "
                     "<commande> | regle <n> | ecrire <n> (erreurs répétées).")
            return
        active = self._preferences().active()
        head, separator, body = text.partition(":")
        if separator and head.strip().isdigit():
            number = int(head.strip())
            if not 1 <= number <= len(active):
                self.say("Préférence introuvable : /preferences pour la liste.")
                return
            self._propose_preference("edit", body.strip(), active[number - 1].scope,
                                     active[number - 1], origin="correct")
            return
        if not active:
            self.reply(["Aucune préférence mémorisée à corriger. Les résultats et preuves "
                        "passés ne se réécrivent pas ; pour l'avenir : /preferences add …"],
                       "preferences", numbered=False)
            return
        words = set(reflect._terms(text))
        scored = sorted(((len(words & reflect._terms(item.text)), index, item)
                         for index, item in enumerate(active, 1)), reverse=True)
        best = [item for score, _, item in scored if score and score == scored[0][0]]
        if len(best) == 1 and len(active) >= 1:
            self._propose_preference("edit", text, best[0].scope, best[0], origin="correct")
            return
        candidates = best or active
        self.reply([prefs.render(item, index) for index, item in enumerate(candidates, 1)],
                   "preferences", numbered=False)
        self._ask("Quelle préférence cette correction remplace-t-elle ? Réponds par son "
                  f"numéro (texte proposé : « {text} »).",
                  {"kind": "preference_choice", "text": text,
                   "candidates": [item.memory_id for item in candidates]})

    # --- /reflect et /automate-me ---------------------------------------------------------

    def _reflect(self, text: str) -> None:
        turns = reflect.user_turns(self.database, str(self.workspace))
        proposals = reflect.reflect(turns, [item.text for item in self._preferences().active()])
        action, _, number = text.partition(" ")
        if action in {"accepter", "accept"} and number.strip().isdigit():
            index = int(number) - 1
            if not 0 <= index < len(proposals) or proposals[index].status == reflect.EXPRESSED:
                self.say("Proposition introuvable ou déjà active : /reflect pour la liste.")
                return
            self._propose_preference("add", proposals[index].text, prefs.PROJECT,
                                     origin="reflect")
            return
        if action in {"noter", "note"}:
            assist.propose_note(self, number.strip())
            return
        lines = assist.reflect_lines(self, proposals)
        if not lines:
            self.reply(["Aucune préférence, erreur répétée ni consigne répétée dans "
                        "l'historique de ce projet (messages de l'utilisateur et Git "
                        "seulement ; aucun modèle appelé)."], "reflect", numbered=False)
            return
        lines.append("Rien n'est enregistré. /reflect accepter <n> (préférence), /correct "
                     "controle <n> <commande> (contrôle), /reflect noter <n> (consigne) : "
                     "chacun confirmé par « oui ». Aucun modèle appelé.")
        self.reply(lines, "reflect", numbered=False)

    def _automate(self, text: str) -> None:
        if text.split()[:1] == ["skill"]:  # brouillon de skill <nom>-mode, après « oui »
            assist.propose_skill(self, text.removeprefix("skill").strip())
            return
        try:
            identity = history.identity(self.workspace)
        except history.HistoryUnavailable:
            identity = ""
        works, _ = recall.collect(self.runtime_root, self.workspace, identity=identity)
        proposals = reflect.automations(works, _invocations(self.runtime_root))
        action, _, number = text.partition(" ")
        if action in {"preparer", "préparer", "prepare"} and number.strip().isdigit():
            index = int(number) - 1
            if not 0 <= index < len(proposals):
                self.say("Proposition introuvable : /automate-me pour la liste.")
                return
            command = proposals[index].extra["command"]
            if command.startswith("/orchestrate add "):
                # Préparation existante : un brouillon, sans lancement ni appel.
                self._orchestrate_command(command.removeprefix("/orchestrate "))
                self.say("Brouillon préparé. Rien n'est lancé : /orchestrate start --budget N "
                         "affichera le contrat et attendra ton « oui ».")
            else:
                self.say(f"Pour une écriture, tape toi-même : {command} — le contrat, les "
                         "critères et le budget s'afficheront avant ton « oui ».")
            return
        if not proposals:
            self.reply(["Aucune répétition assez nette dans l'historique de ce projet pour "
                        "proposer une automatisation. Aucun modèle appelé, rien n'est lancé."],
                       "automate", numbered=False)
            return
        lines = []
        for index, proposal in enumerate(proposals, 1):
            extra = proposal.extra
            runs = ", ".join(f"run {item['run']} ({item['date']})" for item in proposal.sources)
            lines.append(f"{index}. {proposal.text} Preuves : {runs}. Parcours : "
                         f"{extra['command']}. Paramètres : {', '.join(extra['parameters'])}. "
                         f"Décisions humaines : {', '.join(extra['decisions'])}. Budget : "
                         f"{extra['budget']}. Limites : {', '.join(extra['limits'])}.")
        lines.append("Rien n'est installé ni lancé. /automate-me preparer <n> prépare un "
                     "brouillon dans le parcours existant, toujours soumis à ta confirmation.")
        self.reply(lines, "automate", numbered=False)


def _invocations(runtime_root) -> dict[str, int]:
    """Invocations de modèles réservées par run racine (registre du governor)."""

    import sqlite3
    from contextlib import closing
    from pathlib import Path

    database = Path(runtime_root) / "governor.db"
    if not database.is_file():
        return {}
    try:
        with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as connection:
            rows = connection.execute(
                "SELECT root_run_id, COUNT(*) FROM reservations WHERE class NOT IN "
                "('command', 'mandatory_command') GROUP BY root_run_id").fetchall()
    except sqlite3.Error:
        return {}
    return {str(run): int(count) for run, count in rows}
