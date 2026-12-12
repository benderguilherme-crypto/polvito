"""`potato session` : parler à Potato dans une conversation durable.

Chaque message est rangé par `session_intent` : question (réponse readonly depuis
les preuves du dernier run ou de la dernière mission), action (méthode ou mission
reliée à la précédente, confirmée puis lancée par la commande existante),
contrôle, ou ambigu (une seule question). La session n'exécute rien elle-même :
tout passe par `potato` (session_bridge, session_launch).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, Callable

import session_bridge as bridge
import session_context as context
import session_methods as methods
from final_report_render import terminal_safe
from session_intent import (ACTION, CONTROL, QUESTION, Intent, action_methodology,
                            classify, is_no, is_yes, _fold)
from session_commit_flow import CommitFlow
from session_explain import COMMANDS as EXPLAIN_COMMANDS, ExplainFlow
from session_preferences import COMMANDS as PREFERENCE_COMMANDS, PreferencesFlow
from session_quality import COMMANDS as QUALITY_COMMANDS, KINDS as QUALITY_KINDS, QualityFlow
from session_forge_flow import ForgeFlow
from session_launch import LaunchFlow
from session_autonomous import AutonomousFlow
from session_apply import ApplyFlow
from session_performance import KINDS as PERFORMANCE_KINDS, PerformanceFlow
from session_competing import KINDS as COMPETING_KINDS, CompetingFlow
from session_planning import KINDS as PLANNING_KINDS, PlanningFlow
from session_setup import KINDS as SETUP_KINDS, SetupFlow
from session_interview import (COMMANDS as INTERVIEW_COMMANDS, KINDS as INTERVIEW_KINDS,
                               InterviewFlow)
from session_tools import COMMANDS as TOOL_COMMANDS, KINDS as TOOL_KINDS, ToolsFlow
from tool_needs import asks_tool_choice
from session_watch import KINDS as WATCH_KINDS, WatchFlow
from session_orchestrate import OrchestrateFlow
from session_swarm import SwarmFlow
from session_conversation import ConversationFlow, read_allowance
from session_budget import CallBudgetFlow
from session_budget import parse as parse_budget
from session_understanding import UnderstandingFlow
from session_store import SessionStore, contains_secret

PROMPT = "Polvito > "
ACTIVE_STATES = {"pending", "running", "blocked", "paused", "pause_requested",
                 *(bridge.MISSION_PREFIX + state
                   for state in ("pending", "running", "paused", "pause_requested"))}
PAUSED_STATES = {"paused", bridge.MISSION_PREFIX + "paused"}
FORGE_COMMANDS = {"publish", "pr", "merge", "fix-ci"}
GENERIC_NEXT = ("Relire puis commiter", "Review then commit", "Résoudre la livraison",
                "Resolve the delivery")



class PotatoSession(LaunchFlow, CommitFlow, ForgeFlow, SwarmFlow, AutonomousFlow,
                    PerformanceFlow, OrchestrateFlow, ExplainFlow, PreferencesFlow,
                    CompetingFlow, PlanningFlow, SetupFlow, QualityFlow, WatchFlow,
                    InterviewFlow, ToolsFlow, ConversationFlow, UnderstandingFlow,
                    CallBudgetFlow, ApplyFlow):
    def __init__(self, workspace: str | Path, runtime_root: str | Path, *,
                 new: bool = False, models: Any = None,
                 out: Callable[[str], None] = print, read: Callable[[str], str] = input,
                 launcher: Callable[..., Any] | None = None,
                 control: Callable[[str, str], None] | None = None,
                 narrator_factory: Callable[[tuple[str, ...]], Any] | None = None,
                 pool_resolver: Callable[[], tuple[list[str], str]] | None = None,
                 model_notices: Callable[[Path], list[str]] | None = None,
                 pool_describer: Callable[[Any], list[str]] | None = None,
                 auto_qualification: Callable[[Path], list[str]] | None = None,
                 auto_announcements: Callable[[Path], list[str]] | None = None,
                 pauser: Callable[[Path, str], tuple[str, list[str]]] | None = None,
                 forge_factory: Callable[[str], Any] | None = None,
                 setup_notices: Callable[[Path, Path], list[str]] | None = None,
                 read_launches: int | None = None, offer_read_launches: int | None = None):
        self.workspace = Path(workspace).resolve()
        self.runtime_root = Path(runtime_root).resolve()
        self.database = self.runtime_root / "runtime.db"
        self.out, self.read = out, read
        self.launcher = launcher or self._launch_with_potato
        self.control = control or self._control_with_potato
        # Demande de pause : même chemin que `potato pause` (voir run_pause).
        self.pauser = pauser or bridge.request_pause
        self.interrupt: Callable[[], bool] | None = None  # Ctrl+C pendant un lancement
        self.data_out: Callable[[str], None] | None = None  # canal : texte non fiable à part
        # Surface ORCA : une écriture APPROVED attend un « oui » d'application (session_apply).
        self.hold_delivery = False
        # GitHub via `gh` déjà authentifié (aucun jeton lu ici) ; remplaçable en test.
        self.forge_factory = forge_factory or _github_forge
        self.narrator_factory = narrator_factory or self._report_narrator
        self.pool_resolver = pool_resolver or self._resolve_pool_interactively
        self.pool_describer = pool_describer or (
            lambda pool: bridge.describe_pool(self.runtime_root, pool))
        self.store = SessionStore(self.database)
        self.checked_base: str | None = None  # commit contrôlé, imposé au run lancé
        latest = None if new else self.store.latest_for(self.workspace)
        self.notices: list[str] = []
        if latest is not None and bridge.held_elsewhere(latest.owner):
            # Un autre terminal vivant parle déjà dans cette session : pas de partage
            # silencieux des confirmations, des points ni du dernier run.
            self.notices.append(f"La session {latest.id[:8]} est ouverte dans un autre "
                                "terminal : nouvelle session créée ici.")
            latest = None
        self.resumed = latest is not None
        self.session = latest or self.store.create(self.workspace)
        self.store.claim(self.session.id, bridge.current_owner())
        if self.session.pending:
            # Une confirmation laissée par un terminal fermé ne vaut plus rien.
            self.store.set_pending(self.session.id, None)
            self.notices.append("Une confirmation en attente de la session précédente a été "
                                "annulée : rien n'a été lancé.")
        # Découverte hors ligne des modèles annoncés : informative, elle ne
        # change ni le pool de la session ni les profils sélectionnables.
        self.notices.extend((model_notices or _offline_model_notices)(self.runtime_root))
        # Qualification automatique (si `auto_trigger` est allumé) : évaluée hors
        # ligne, lancée en arrière-plan ; ni le pool ni les runs n'en dépendent.
        self.auto_announcements = auto_announcements or _auto_announcements
        if self.session.call_budget:
            # Plafond d'appels de l'utilisateur : aucune campagne lancée en arrière-plan.
            self.notices.extend(self.auto_announcements(self.runtime_root))
        else:
            self.notices.extend((auto_qualification or _auto_qualification)(self.runtime_root))
        # Préparation du projet (sans rien exécuter) : ce qui bloque l'écriture, et /setup.
        self.notices.extend((setup_notices or _setup_notices)(self.workspace, self.runtime_root))
        # Surveillances de PR : actives, ou arrêtées depuis la dernière ouverture.
        self.notices.extend(_watch_notices(self.database, self.workspace))
        if models:
            self._set_pool(models, explicit=True)
        elif not self.session.pool or self.session.pool_source == "team_config":
            # Équipe durable : la conversation la reprend sans redemander le pool. Un pool
            # choisi pour cette conversation (--models, /pool) n'est jamais remplacé.
            self._adopt_team()
        self._pending_decision: int | None = None
        self._inferred_choice: dict[str, Any] | None = None  # choix lu par un modèle
        self._asked = ""  # dernière question posée, mot pour mot
        self._consulting = False
        if self.resumed and self.session.read_allowance:
            # Comme une confirmation en attente : une autorisation d'avance ne survit
            # pas à la fermeture ; l'utilisateur la redonne s'il le veut.
            self.store.set_read_allowance(self.session.id, None)
            self.session = self.store.get(self.session.id)
            self.notices.append("Les lectures autorisées d'avance de la session précédente "
                                "sont annulées : chaque analyse demandera ton « oui ».")
        # Canal : la question est posée à l'ouverture de la conversation (affichée par le
        # canal, en entier), et son « oui » exige le code de l'utilisateur.
        self._offer_on_start = offer_read_launches
        if read_launches is not None:
            # Donnée par l'utilisateur à l'ouverture (ou par l'agent sur son accord) :
            # des lectures seulement, décomptées, montrées à chaque usage.
            self.store.set_read_allowance(self.session.id, read_allowance(
                read_launches, "ouverture de la session"))
            self.notices.append(f"Lectures autorisées d'avance : {read_launches} (analyses "
                                "et comparaisons en lecture seule ; toute écriture garde son "
                                "« oui »).")
        self._bind_unbound_launches()
        self.notices.extend(self._recover_commits())
        self.session = self.store.get(self.session.id)
        self.notices.extend(self._interview_notice())  # entretien interrompu : /entretien

    # --- affichage -------------------------------------------------------------------

    def say(self, text: str = "") -> None:
        for line in str(text).split("\n"):
            self.out(terminal_safe(line))

    def reply(self, lines: list[str], intent: str, *, numbered: bool = True,
              run_id: str | None = None) -> None:
        shown = [f"{index}. {line}" for index, line in enumerate(lines, 1)] if numbered \
            else list(lines)
        for line in shown:
            self.say(line)
        if numbered:
            self.store.set_points(self.session.id, lines)
        self.store.add_turn(self.session.id, "potato", intent, "\n".join(shown), run_id)

    def banner(self) -> None:
        session = self.session
        runs = self.store.runs(session.id)
        if self.resumed:
            self.say(f"Session reprise ({session.id[:8]}) — {self.workspace}")
            self.say(f"{len(runs)} run(s) dans cette session.")
            if session.last_run_id:
                state = self._run_state(session.last_run_id) or "inconnu"
                self.say(f"Dernier run : {session.last_run_id[:8]} — {bridge.state_label(state)}")
                summary = self._reopening_summary(session.last_run_id)
                if summary:
                    self.say(summary)
                if state in PAUSED_STATES:
                    self.say("Ce run est en pause. Tape /resume pour le reprendre : les tâches "
                             "terminées ne seront pas rejouées.")
                elif bridge.resume_kind(self.database, session.last_run_id) == "terminal":
                    self.say(bridge.TERMINAL_HINT)
                elif state in ACTIVE_STATES:
                    self.say("Ce run n'est pas terminé. Tape /resume pour le reprendre : "
                             "Polvito vérifiera d'abord si son processus est encore vivant.")
            turns = [turn for turn in self.store.recent_turns(session.id, 12)
                     if not turn["text"].startswith("/") and turn["intent"] != "status"]
            for turn in turns[-4:]:
                prefix = "toi" if turn["role"] == "user" else "potato"
                self.say(f"  [{prefix}] {turn['text'].splitlines()[0][:120]}")
            for line in self._thread_lines() + self._decision_lines():
                self.say(line)
            if self._budget_line():
                self.say(self._budget_line())
            if session.options:
                self.say(f"Options de la dernière consultation : 1 à {len(session.options)} "
                         "(« faisons la 2 » pour en retenir une).")
        else:
            self.say(f"Nouvelle session ({session.id[:8]}) — {self.workspace}")
        if session.pool:
            self.say(f"Modèles autorisés : {self._pool_text(session.pool)}")
        for notice in self.notices:
            self.say(notice)
        self.say("Parle normalement. /help pour l'aide, /exit pour quitter.")

    def loop(self) -> None:
        self.banner()
        if self._offer_on_start is not None:
            self._offer_read_allowance(self._offer_on_start)
            self._offer_on_start = None
        while True:
            try:
                message = self.read(PROMPT)
            except EOFError:
                self.handle("/exit")
                return
            except KeyboardInterrupt:
                self.say("\n(Ctrl+C) Session conservée. /exit pour quitter.")
                continue
            try:
                if not self.handle(message):
                    return
            except KeyboardInterrupt:
                self.say("\n(Ctrl+C) Réponse interrompue. Session conservée.")
            for line in self.auto_announcements(self.runtime_root):
                self.say(line)

    def handle(self, message: str) -> bool:
        """Traite un message ; False quand la session doit se fermer."""

        self.session = self.store.get(self.session.id)
        if not message.strip():
            return True
        self.store.add_turn(self.session.id, "user", "message", message)
        pending = self.session.pending
        if pending:
            self.store.set_pending(self.session.id, None)
            if parse_budget(message) is None and self._answer_pending(pending, message):
                return True
        if self._budget_message(message, pending):
            return True  # plafond d'appels : dit par l'utilisateur, jamais deviné
        intent = classify(message)
        if intent.kind == CONTROL:
            return self._control(intent)
        if self._interpretable(intent):
            # Formulation libre : un modèle du pool la lit ; la session rejoue sa lecture
            # sur ses chemins (questions, analyses, « oui » littéral avant tout lancement).
            reading = self._interpret(intent)
            if reading is not None:
                self._follow(reading, intent, pending)
                return True
        if intent.kind == QUESTION and asks_tool_choice(intent.text):
            self._tools_command(intent.text)  # « quel outil … ? » : comparaison sans modèle
        elif intent.kind == QUESTION:
            self._question(intent)
        elif intent.kind == ACTION and intent.name == "choose":
            self._choose(intent)  # « faisons la deuxième » : décision, puis son « oui »
        elif intent.kind == ACTION and intent.name == "why":
            # « cherche pourquoi … » : même chemin que /why (sources épinglées d'abord).
            self._explain_command("why", intent.text)
        elif intent.kind == ACTION:
            self._action(intent)
        else:
            self._clarify(intent)
        return True

    # --- clarification -------------------------------------------------------------

    def _ask(self, question: str, pending: dict[str, Any]) -> None:
        self._asked = question
        self.store.set_pending(self.session.id, pending)
        self.say(question)
        self.store.add_turn(self.session.id, "potato", "clarification", question)

    def _clarify(self, intent: Intent) -> None:
        if self._wants_consultation(intent):
            # Demande ouverte ou comparaison : le moteur répond (lecture seule), plutôt
            # que de demander à l'utilisateur de choisir une méthode interne.
            self._consult(intent)
            return
        if intent.name == "which_method":
            self._ask("Que veux-tu que je lance ? /how (comprendre le fonctionnement), /why "
                      "(trouver une cause), /architecture, /review, /arena (comparer des "
                      "approches) ou /mission. Rien n'est lancé sans ton « oui ».",
                      {"kind": "reformulate"})
            return
        # Proposer un run n'a de sens que s'il pourrait partir : vérifié en silence.
        if intent.methodology and not contains_secret(intent.text) and not bridge.write_blockers(
                self.workspace, intent.methodology, after_run=False)[0]:
            if self._maybe_offer_interview(intent.text, intent.methodology, None):
                return
            self._confirm(intent.text, intent.methodology,
                          lead="Je ne modifie rien sans ton accord. ")
            return
        self._ask("Tu veux une réponse sur le dernier run, ou que je lance quelque chose ? "
                  "Pour une modification, commence par le verbe (ex. « corrige … », "
                  "« ajoute … ») ; pour étudier le code, /how ou /why (voir /help).",
                  {"kind": "reformulate"})

    def _answer_pending(self, pending: dict[str, Any], message: str) -> bool:
        kind = pending.get("kind")
        if kind == "confirm_call_budget":
            return self._budget_answer(pending, message)  # relevé : le « oui » de l'utilisateur
        if kind == "confirm_action":
            if is_yes(message):
                if not self._decision_answer(pending, True):
                    return True
                self._launch(pending["message"], pending["methodology"],
                             writer=pending.get("writer"), budget=pending.get("budget"),
                             confirmed=pending.get("request"))
                self._decision_launched(pending)
                return True
            if is_no(message):
                self._decision_answer(pending, False)
                self.reply(["D'accord, rien n'est lancé."], "decision", numbered=False)
                return True
        if kind == "confirm_read_allowance":
            return self._read_allowance_answer(pending, message)
        if kind == "clarification_answer":
            # Précision demandée avant approbation : la réponse relance le travail relu.
            return self._clarification_answer(pending, message)
        if kind in TOOL_KINDS:
            # Plan d'outils ou action sensible : chacun son propre « oui » (session_tools).
            return self._tools_answer(pending, message)
        if kind in INTERVIEW_KINDS:
            # Entretien facultatif : aucun de ses « oui » ne lance ni ne dépense (session_interview).
            return self._interview_answer(pending, message)
        if kind in {"confirm_preference", "preference_choice"}:
            # Préférence : texte exact et portée affichés, puis « oui » (session_preferences).
            return self._preferences_answer_pending(pending, message)
        if kind in {"confirm_explain", "recall_choice"}:
            # Analyse d'explication confirmée, ou choix d'un travail retrouvé (session_explain).
            return self._explain_answer_pending(pending, message)
        if kind in {"confirm_swarm_prepare", "confirm_swarm_run"}:
            # Préparer et lancer ont chacun leur « oui » (session_swarm).
            return self._swarm_answer(pending, message)
        if kind in {"confirm_orchestrate_run", "confirm_orchestrate_resume",
                    "confirm_orchestrate_cancel"}:
            return self._orchestrate_answer_pending(pending, message)
        if kind in QUALITY_KINDS:
            # Référence remplacée, capture lancée, réponse GitHub : chacun son « oui ».
            return self._quality_answer(pending, message)
        if kind in COMPETING_KINDS:
            # Préparer puis lancer les variantes : deux « oui » (session_competing).
            return self._competing_answer(pending, message)
        if kind in WATCH_KINDS:
            # Contrat de surveillance : son propre « oui », recalculé (session_watch).
            return self._watch_answer(pending, message)
        if kind in SETUP_KINDS:
            # Exécuter les recettes montrées, puis (après un échec) enregistrer : deux « oui ».
            return self._setup_answer(pending, message)
        if kind in PLANNING_KINDS:
            # Esquisses d'architecture et revue de plan : leur « oui » (session_planning).
            return self._planning_answer(pending, message)
        if kind in PERFORMANCE_KINDS:
            # Mesurer, diagnostiquer, préparer, lancer : chacun son « oui » (session_performance).
            return self._performance_answer(pending, message)
        if kind in {"confirm_autonomous_prepare", "confirm_autonomous_run",
                    "confirm_autonomous_apply"}:
            # Préparer, lancer tous les cycles, appliquer : trois « oui » distincts.
            return self._autonomous_answer(pending, message)
        if kind == "confirm_apply":
            # Écriture examinée (ORCA) : son « oui » ne vaut que pour l'application.
            return self._apply_answer(pending, message)
        if kind == "confirm_commit":
            # Confirmation propre au commit : le « oui » d'un run ne la vaut jamais.
            if is_yes(message):
                self._commit(pending["plan"])
                return True
            if is_no(message):
                self.reply(["D'accord : les fichiers livrés restent en place, rien n'est "
                            "commité. /commit quand tu voudras."], "decision", numbered=False)
                return True
            return False
        if kind in {"confirm_publish", "confirm_merge", "confirm_fix"}:
            # Chaque action GitHub a son propre « oui » : aucun ne vaut pour une autre.
            answer = _fold(message).strip(" .!")
            if answer in {"oui", "yes"} or is_no(message):
                self._forge_answer(pending, answer in {"oui", "yes"})
                return True
            self.store.set_pending(self.session.id, pending)  # la question reste posée
            self.say("Réponds exactement « oui » ou « non » : rien n'est envoyé à GitHub "
                     "sans ton accord.")
            return True
        if kind in {"confirm_cancel", "confirm_resume"}:
            if is_yes(message):
                self._run_control(kind.removeprefix("confirm_"), pending["run_id"])
                return True
            self.reply(["D'accord : le run reste tel quel."], "decision", numbered=False)
            return is_no(message)
        return False  # pas une réponse : le message est traité normalement

    # --- contrôles -------------------------------------------------------------------

    def _control(self, intent: Intent) -> bool:
        name = intent.name
        arguments = intent.text.strip().split(None, 1)
        last = self.session.last_run_id
        if name in PREFERENCE_COMMANDS and intent.text.lstrip().startswith("/"):
            self._preferences_command(name, arguments[1] if len(arguments) > 1 else "")
            return True
        if name in EXPLAIN_COMMANDS and intent.text.lstrip().startswith("/"):
            self._explain_command(name, arguments[1] if len(arguments) > 1 else "")
            return True
        if name in QUALITY_COMMANDS and intent.text.lstrip().startswith("/"):
            # Contrôles de qualité : sans modèle d'abord (session_quality).
            self._quality_command(name, arguments[1] if len(arguments) > 1 else "")
            return True
        if methods.resolve(name) is not None and intent.text.lstrip().startswith("/"):
            self._method_command(name, arguments[1] if len(arguments) > 1 else "")
            return True
        if name in INTERVIEW_COMMANDS and intent.text.lstrip().startswith("/"):
            self._interview_command()
            return True
        if name in TOOL_COMMANDS and intent.text.lstrip().startswith("/"):
            self._tools_entry(name, arguments[1] if len(arguments) > 1 else "")
            return True
        if name == "setup":
            # Seule la forme /setup porte des options ; une phrase n'en donne jamais.
            self._setup_command(arguments[1] if intent.text.lstrip().startswith("/")
                                and len(arguments) > 1 else "")
            return True
        if name in {"exit", "quit"}:
            self.store.mark_exited(self.session.id)
            self.say("Session sauvegardée. Pour reprendre : "
                     f"potato session --workspace \"{self.workspace}\"")
            return False
        if name == "help":
            self.say(methods.help_text())
        elif name == "status":
            self._status()
        elif name == "runs":
            self._runs()
        elif name == "pool":
            if len(arguments) > 1:
                self._set_pool(arguments[1], explicit=True)
            self.say("Modèles autorisés : " + (self._pool_text(self.session.pool) or
                                               "aucun (choisis-les au premier run)"))
        elif name == "new":
            self.store.mark_exited(self.session.id)
            self.session = self.store.create(self.workspace)
            self.store.claim(self.session.id, bridge.current_owner())
            self.resumed = False
            self.say(f"Nouvelle session ({self.session.id[:8]}).")
        elif name == "commit":
            # Seul `/commit "…"` fixe le message ; « commite la livraison » n'en donne pas.
            message = (arguments[1].strip().strip("\"'«» ")
                       if intent.text.lstrip().startswith("/") and len(arguments) > 1 else None)
            self._propose_commit(message=message or None)
        elif name in {"watch", "stack"} and intent.text.lstrip().startswith("/"):
            # Surveillance et pile de PR : lectures, ou contrat confirmé (session_watch).
            argument = arguments[1].strip() if len(arguments) > 1 else ""
            (self._watch_command if name == "watch" else self._stack_command)(argument)
        elif name in FORGE_COMMANDS:
            # Seule la forme /commande porte un argument ; une phrase n'en donne jamais.
            slash = intent.text.lstrip().startswith("/")
            self._forge_command(name, arguments[1].strip()
                                if slash and len(arguments) > 1 else "")
        elif not last:
            self.say("Aucun run dans cette session pour l'instant.")
        elif name == "report":
            if bridge.is_mission(self.database, last):
                # Bilan d'ensemble de la mission d'abord (états officiels, sans modèle).
                for line in self._overview_lines(last):
                    self.say(line)
                # Le bilan d'une mission est sa vue ; le rapport est celui de sa dernière étape.
                self._run_control("status", last)
                stages = bridge.mission_stage_runs(self.database, last)
                if stages:
                    self._run_control("report", stages[0])
                else:
                    self.say("Aucune étape exécutée : pas de rapport de run.")
            else:
                self._run_control("report", last)
        elif name == "resume":
            if bridge.resume_kind(self.database, last) == "terminal":
                self.say(f"Rien à reprendre pour le run {last[:8]} (bloqué). "
                         + bridge.TERMINAL_HINT)
            elif self._run_state(last) in ACTIVE_STATES and intent.text.startswith("/"):
                self._run_control("resume", last)
            elif self._run_state(last) in ACTIVE_STATES:
                self._ask(f"Reprendre le run {last[:8]} ? Il pourra écrire dans le dépôt "
                          "s'il est approuvé. (oui/non)", {"kind": "confirm_resume", "run_id": last})
            else:
                self.say(f"Rien à reprendre : le run {last[:8]} est "
                         f"{bridge.state_label(self._run_state(last))}.")
                facts = self._facts(last) if bridge.is_mission(self.database, last) else None
                for line in context.mission_next(facts or {}, "fr"):  # vue officielle de la mission
                    self.say(line + " (hors de la session).")
        elif name == "pause":
            self._pause(last)
        elif name == "cancel":
            if self._run_state(last) in ACTIVE_STATES:
                self._ask(f"Annuler définitivement le run {last[:8]} ? (oui/non)",
                          {"kind": "confirm_cancel", "run_id": last})
            else:
                self.say(f"Rien à annuler : le run {last[:8]} est "
                         f"{bridge.state_label(self._run_state(last))}.")
        elif name == "continue":
            self._continue(last)
        else:
            self.say(methods.help_text())
        return True

    def _status(self) -> None:
        runs = self.store.runs(self.session.id)
        self.say(f"Session {self.session.id[:8]} — {self.workspace}")
        self.say(f"Runs : {len(runs)} — modèles : {', '.join(self.session.pool) or 'non choisis'}")
        if self.session.last_run_id:
            self._run_control("status", self.session.last_run_id)
        self.store.add_turn(self.session.id, "potato", "status", f"{len(runs)} run(s)")

    def _runs(self) -> None:
        runs = self.store.runs(self.session.id)
        if not runs:
            self.say("Aucun run dans cette session.")
        for index, item in enumerate(runs, 1):
            run_id = item.run_id[:8] if item.run_id else "non relié"
            parent = f" ← {item.parent_run_id[:8]}" if item.parent_run_id else ""
            state = (bridge.state_label(self._run_state(item.run_id)) if item.run_id
                     else item.outcome or "?")
            self.say(f"{index}. {run_id} [{item.methodology}] {state}{parent} — "
                     f"{item.user_message.splitlines()[0][:80]}")
            if item.methodology == "swarm" and item.run_id:
                from parallel_write_view import summary_line

                detail = summary_line(self.runtime_root, item.run_id)
                if detail:
                    self.say(f"   {detail}")
            if item.methodology == "orchestrate" and item.run_id:
                detail = self._orchestrate_summary(item.run_id)
                if detail:
                    self.say(f"   {detail}")
            if item.methodology in {"autonomous-run", "hillclimb", "arena"} and item.run_id:
                detail = self._autonomous_summary(item.run_id)
                if detail:
                    self.say(f"   {detail}")

    def _continue(self, last: str) -> None:
        if self._run_state(last) in ACTIVE_STATES:
            self._ask(f"Le run {last[:8]} n'est pas terminé. Je le reprends ? (oui/non)",
                      {"kind": "confirm_resume", "run_id": last})
            return
        facts = self._facts(last)
        next_step = ((facts or {}).get("report") or {}).get("next_step") or ""
        if next_step and not next_step.startswith(GENERIC_NEXT) and not contains_secret(next_step):
            self._confirm(next_step, action_methodology(_fold(next_step)) or "feature",
                          lead="Prochaine étape proposée par le rapport. ")
            return
        self.say(f"Le run {last[:8]} est terminé. Dis-moi quelle étape lancer ensuite "
                 "(ex. « ajoute … », « corrige le point 2 »).")

    def _pause(self, last: str) -> None:
        """/pause hors d'un lancement : seulement si un autre processus exécute le run."""

        _, lines = self.pauser(self.runtime_root, last)
        self.say(" ".join(lines))
        self.store.add_turn(self.session.id, "potato", "control:pause", " ".join(lines), last)

    def _run_control(self, command: str, run_id: str) -> None:
        if command == "resume" and not self._budget_covers_resume(run_id):
            # Sous plafond, seul un run lancé sous ce plafond reprend (borné par lui).
            self._budget_refuses(f"La reprise du run {run_id[:8]}, lancé hors de ce plafond,")
            return
        self.control(command, run_id)
        self.session = self.store.get(self.session.id)
        self.store.add_turn(self.session.id, "potato", f"control:{command}", command, run_id)
        if command == "resume":
            # Une reprise qui atteint l'objectif propose l'application, à part.
            self._autonomous_followup(run_id)

    # --- questions ----------------------------------------------------------------

    def _question(self, intent: Intent, *, offer: bool = False) -> bool:
        """Réponse depuis les preuves ; ``offer`` : rien n'est dit si elles ne suffisent
        pas (l'appelant lance alors un nouvel examen). Vrai si une réponse a été donnée."""

        last = self.session.last_run_id
        language = intent.language
        if not last:
            if not offer:
                self.reply([context.L[language]["no_run"], context.L[language]["study"]],
                           "answer", numbered=False)
            return False
        facts = self._facts(last)
        if facts is None:
            if not offer:
                self.reply([context.L[language]["not_found"].format(run=last[:8])], "answer",
                           numbered=False)
            return False
        question = intent.text
        if intent.point:
            points = self.session.points
            if not 1 <= intent.point <= len(points):
                self.reply([f"Ma dernière réponse n'a pas de point {intent.point}."], "answer",
                           numbered=False)
                return True
            question += f" (point {intent.point} : « {points[intent.point - 1]} »)"
        if facts.get("mission") and intent.name != "summary":
            # Une réponse sur une mission dit d'abord de quelle étape viennent les preuves.
            self.reply(context.mission_lines(facts, language), "answer", numbered=False,
                       run_id=last)
        if intent.name in context.DETERMINISTIC:
            answer = context.DETERMINISTIC[intent.name](facts, language)
        elif intent.name == "summary":
            answer = context.answer_summary(facts, language, intent.lines)
        else:
            turns = self.store.recent_turns(self.session.id, 12)
            # Une mission est lue à travers le run de sa dernière étape exécutée.
            evidence_run = facts["mission"]["evidence_run"] if facts.get("mission") else last
            lines = context.model_answer(question, facts, turns, language,
                                         self._narrator(evidence_run)) \
                if evidence_run and not contains_secret(question) else None
            answer = context.Answer(lines, source="model") if lines \
                else context.not_found(facts, language)
        if offer and not answer.found:
            return False
        self.reply(answer.lines, "answer", run_id=last)
        if not answer.found:
            self.reply([context.L[language]["study"]], "answer", numbered=False, run_id=last)
        return answer.found

    def _facts(self, run_id: str) -> dict[str, Any] | None:
        try:
            if bridge.is_mission(self.database, run_id):
                return context.gather_mission(self.runtime_root, run_id)
            return context.gather(self.runtime_root, run_id)
        except Exception:  # noqa: BLE001 — run illisible : la réponse le dira
            return None

    def _overview_lines(self, target: str) -> list[str]:
        from run_overview import build
        from run_overview_view import lines

        try:
            return lines(build(self.runtime_root, target)) + [""]
        except Exception as error:  # noqa: BLE001 — le détail suit de toute façon
            return [f"Bilan indisponible ({type(error).__name__})."]

    def _reopening_summary(self, target: str) -> str | None:
        from run_overview import build
        from run_overview_view import reopening_line

        try:
            return reopening_line(build(self.runtime_root, target))
        except Exception:  # noqa: BLE001 — l'accueil ne bloque jamais la session
            return None

    def _narrator(self, run_id: str | None = None) -> Any:
        # Seuls les profils autorisés dans la session ET déjà admis pour ce run
        # lisent ses preuves ; sans pool explicite, aucun modèle.
        pool = bridge.admitted_for_run(self.database, run_id, self.session.pool)
        if not pool:
            return None
        try:
            return self._budgeted(self.narrator_factory(pool))  # compté sous plafond
        except Exception:  # noqa: BLE001 — sans narrateur admissible : réponses déterministes
            return None

    # --- branchements sur Potato (session_bridge) ------------------------------------

    def _run_state(self, run_id: str | None) -> str | None:
        return bridge.run_state(self.database, run_id)

    def _bind_unbound_launches(self) -> None:
        """Après un crash : relie un lancement jamais conclu à son run, sans ambiguïté.

        Les runs déjà reliés sont exclus ; le dernier run ne recule jamais vers
        un lancement plus ancien que celui qu'il désigne déjà.
        """

        reattached = False
        for launch in self.store.unbound_launches(self.session.id):
            if methods.resolve(launch.methodology or "") is None:
                continue  # lancement d'une version inconnue : jamais relié au hasard
            run_id = self._find_launched(launch.methodology, launch.request,
                                         launch.launched_at, self.store.bound_run_ids())
            if run_id and self.store.bind_run(launch.launch_id, run_id):
                self.store.set_outcome(launch.launch_id, "reattached")
                reattached = True
        bound = [item for item in self.store.runs(self.session.id) if item.run_id]
        if reattached and bound:
            self.store.set_last_run(self.session.id, bound[-1].run_id)

    def _set_pool(self, models: Any, *, explicit: bool) -> None:
        try:
            pool, source = bridge.resolve_pool(models)
        except Exception as error:  # noqa: BLE001
            self.say(f"Pool refusé : {getattr(error, 'detail', None) or error}. "
                     "Corrige avec /pool <profils> (voir `potato profiles`).")
            return
        self.store.set_pool(self.session.id, pool, source)
        self.store.add_turn(self.session.id, "potato", "decision",
                            f"modèles autorisés : {', '.join(pool)}")
        self.session = self.store.get(self.session.id)

    def _adopt_team(self) -> None:
        try:
            pool = bridge.team_pool(self.runtime_root)
        except Exception as error:  # noqa: BLE001 — dit, jamais remplacé en silence
            pool, problem = None, f"{error}"
        else:
            problem = None
        if pool is None:
            if self.session.pool and self.session.pool_source == "team_config":
                # Équipe retirée ou inutilisable : son ancien pool ne sert plus à rien.
                self.store.set_pool(self.session.id, [], "team_withdrawn")
                self.session = self.store.get(self.session.id)
                self.notices.append("L'équipe durable a été retirée ou n'est plus utilisable : "
                                    "cette conversation n'a plus de modèles autorisés.")
            if problem:
                self.notices.append(problem)
            return
        if list(pool.split(",")) == list(self.session.pool):
            return
        self._set_pool(pool, explicit=False)
        self.notices.append("Modèles de ton équipe durable (potato team show) : Polvito "
                            "choisit le modèle de chaque rôle parmi eux.")

    def _pool_text(self, pool: Any) -> str:
        try:
            return "; ".join(self.pool_describer(tuple(pool)))
        except Exception:  # noqa: BLE001 — l'affichage ne bloque jamais la session
            return ", ".join(pool)

    def _resolve_pool_interactively(self) -> tuple[list[str], str]:
        return bridge.resolve_pool_interactively()

    def _control_with_potato(self, command: str, run_id: str) -> None:
        message = bridge.control(self.runtime_root, command, run_id)
        if message:
            self.say(message)

    def _report_narrator(self, pool: tuple[str, ...]) -> Any:
        return bridge.report_narrator(self.runtime_root, pool)


def _github_forge(slug: str) -> Any:
    from github_forge import GitHubForge

    return GitHubForge(slug)


def _offline_model_notices(runtime_root: Path) -> list[str]:
    import model_discovery
    import potato

    try:
        profiles = potato._active_profiles()
    except Exception as error:  # noqa: BLE001 — une notice ne bloque pas la session
        return [f"modèles (hors ligne) : découverte ignorée ({type(error).__name__})."]
    return model_discovery.offline_notices(runtime_root, profiles, once=True)


def _watch_notices(database: Path, workspace: Path) -> list[str]:
    import pr_watch

    try:
        return pr_watch.unseen_notices(database, workspace)
    except Exception as error:  # noqa: BLE001 — une notice ne bloque pas la session
        return [f"surveillances de PR illisibles ({type(error).__name__})."]


def _setup_notices(workspace: Path, runtime_root: Path) -> list[str]:
    from setup_command import banner_lines

    return banner_lines(workspace, runtime_root)


def _auto_qualification(runtime_root: Path) -> list[str]:
    import potato

    return potato._auto_qualification_lines(runtime_root)


def _auto_announcements(runtime_root: Path) -> list[str]:
    try:
        import auto_qualification_trigger as trigger

        return trigger.announcements(runtime_root)
    except Exception:  # noqa: BLE001 — une annonce ne bloque pas la session
        return []


def run_session_command(arguments: list[str]) -> None:
    import potato

    parser = argparse.ArgumentParser(prog="polvito session",
                                     description="Conversation persistante avec Polvito.")
    parser.add_argument("--workspace", default=".")
    parser.add_argument("--runtime-root")
    parser.add_argument("--new", action="store_true", help="ignore la session récente")
    potato._add_pool_arguments(parser, "profils autorisés pour toute la session (voir "
                               "`potato profiles`) ; sinon choisis au premier run")
    parser.add_argument("--read-launches", type=int,
                        help="lectures (analyses, comparaisons) autorisées d'avance pour la "
                             "conversation, 1 à 10 ; une écriture garde toujours son « oui »")
    args = parser.parse_args(arguments)
    # Toute la session (pool, sélection, profils auto) lit le runtime demandé ;
    # ses enfants reçoivent le même `--runtime-root`.
    with potato._command_runtime(args.runtime_root):
        session = PotatoSession(args.workspace, potato._runtime_root(args.runtime_root),
                                new=args.new, models=args.models,
                                read_launches=args.read_launches)
        try:
            session.loop()
        finally:
            session.store.close()


if __name__ == "__main__":
    run_session_command(sys.argv[1:])
