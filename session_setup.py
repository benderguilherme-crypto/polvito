"""`/setup` dans `potato session` : préparer le projet sans quitter la conversation.

Le diagnostic et la proposition s'affichent sans rien exécuter. Un premier « oui »
exécute les recettes montrées (confinées, sur une copie du commit) puis enregistre
la configuration si elles réussissent ; un second « oui », distinct, est demandé
pour l'enregistrer malgré un échec. Toute réponse revérifie l'empreinte de la
proposition : si le projet a changé entre-temps, rien ne part.
"""

from __future__ import annotations

import shlex
from typing import Any

import project_setup_run as setup_run
import project_usage_run as usage_run
import setup_command
import usage_command
from session_intent import is_no, is_yes
from session_store import contains_secret

KINDS = {"confirm_setup", "confirm_setup_save", "confirm_usage"}
USAGE = ("Usage : /setup [--command \"<commande de test>\"]… [--recheck] — diagnostic et "
         "proposition sans rien exécuter ; exécution seulement après ton « oui ». "
         "/setup --usage [--feature <id>]… : scénarios d'usage (.potato/usage.json).")


class SetupFlow:
    setup_runner = None  # remplaçable en test seulement (contrat de run_confined_measure)

    def _setup_command(self, text: str) -> None:
        if contains_secret(text):
            self.say("Ton message semble contenir un secret : rien n'est exécuté. Mets la "
                     "valeur dans l'environnement du projet, pas dans la commande.")
            return
        try:
            words = shlex.split(text)
        except ValueError:
            self.say(USAGE)
            return
        commands, recheck, features, usage = [], False, [], False
        while words:
            word = words.pop(0)
            if word == "--command" and words:
                commands.append(words.pop(0))
            elif word == "--recheck":
                recheck = True
            elif word == "--usage":
                usage = True
            elif word == "--feature" and words:
                features.append(words.pop(0))
            else:
                self.say(USAGE)
                return
        if usage or features:
            if commands or recheck:
                self.say(USAGE)
                return
            self._usage_command(features)
            return
        try:
            shown = setup_command.show(self.workspace, self.runtime_root, commands,
                                       recheck=recheck)
        except Exception as error:  # noqa: BLE001 — le diagnostic ne casse pas la session
            self.say(f"Diagnostic impossible ({type(error).__name__} : {error}). Rien n'a été "
                     "exécuté ni écrit.")
            return
        try:
            extra = usage_command.show(self.workspace, self.runtime_root).lines
        except Exception:  # noqa: BLE001 — l'état des scénarios reste facultatif ici
            extra = []
        self.reply(shown.lines + ([""] + extra + ["(/setup --usage pour les exécuter)"]
                                  if extra else []), "setup", numbered=False)
        if shown.question and shown.proposal:
            self._ask(shown.question, {"kind": "confirm_setup", "commands": commands,
                                       "signature": shown.proposal["signature"],
                                       "snapshot": shown.snapshot})

    def _usage_command(self, features: list[str]) -> None:
        try:
            shown = usage_command.show(self.workspace, self.runtime_root, features)
        except usage_run.UsageRefused as error:
            self.reply(error.lines, "blocked", numbered=False)
            return
        except Exception as error:  # noqa: BLE001 — l'affichage ne casse pas la session
            self.say(f"Lecture des scénarios impossible ({type(error).__name__} : {error}). "
                     "Rien n'a été exécuté.")
            return
        self.reply(shown.lines, "setup", numbered=False)
        if shown.question and shown.signature:
            self._ask(shown.question, {"kind": "confirm_usage", "signature": shown.signature,
                                       "features": list(shown.features)})

    def _usage_answer(self, pending: dict[str, Any], message: str) -> bool:
        if is_no(message):
            self.reply(["D'accord : rien n'a été exécuté."], "decision", numbered=False)
            return True
        if not is_yes(message):
            return False
        try:
            result = usage_command.confirm(self.workspace, self.runtime_root,
                                           pending["signature"], pending["features"],
                                           runner=self.setup_runner)
        except usage_run.UsageRefused as error:
            self.reply(error.lines, "blocked", numbered=False)
            return True
        self.reply(result["lines"], "setup", numbered=False)
        return True

    def _setup_answer(self, pending: dict[str, Any], message: str) -> bool:
        kind = pending["kind"]
        if kind == "confirm_usage":
            return self._usage_answer(pending, message)
        if is_no(message):
            self.reply(["D'accord : rien n'a été exécuté ni écrit." if kind == "confirm_setup"
                        else "D'accord : rien n'est écrit ; l'échec reste mémorisé."],
                       "decision", numbered=False)
            return True
        if not is_yes(message):
            return False
        arguments = (self.workspace, self.runtime_root, pending["signature"],
                     pending.get("commands") or [])
        try:
            if kind == "confirm_setup":
                result = setup_command.confirm(*arguments, snapshot=pending.get("snapshot"),
                                               runner=self.setup_runner)
                lines = result["lines"]
            else:
                result = None
                lines = setup_command.save_failing(*arguments, snapshot=pending.get("snapshot"))
        except setup_run.SetupRefused as error:
            self.reply(error.lines, "blocked", numbered=False)
            return True
        self.reply(lines, "setup", numbered=False)
        if result and result["can_save_failing"]:
            self._ask("Une recette échoue sur le commit vérifié. Enregistrer quand même la "
                      "configuration ? Elle restera marquée en échec et aucun run d'écriture "
                      "ne sera approuvé tant qu'elle ne passe pas. (oui/non)",
                      {**pending, "kind": "confirm_setup_save"})
        return True
