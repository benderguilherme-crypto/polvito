"""Choix des outils dans `potato session` : `/outils`, questions « quel outil… ? », et la
recommandation jointe à la confirmation d'une création de produit.

Aucun modèle ; une installation seulement par l'exécuteur supervisé (tool_install,
désactivé hors environnement jetable) après le code de confirmation. Une demande simple (bug, explication,
revue…) ne déclenche rien : ni lecture, ni ligne de plus. La découverte externe (registres
publics) n'a lieu qu'avec `/outils --decouvrir …`, et l'affichage dit ce qui est parti.

Jointe à la demande, la recommandation fait partie du texte montré mot pour mot avant le
« oui » : elle informe le run, elle n'autorise rien (tool_selection.request_block).
"""

from __future__ import annotations

from typing import Any

COMMANDS = {"outils", "tools", "outils-executer", "tools-run", "outils-revoquer", "tools-revoke"}
RUN_COMMANDS = {"outils-executer", "tools-run"}
KINDS = {"confirm_tool_plan", "confirm_sensitive_tool_action", "confirm_sensitive_tool_code"}
DISCOVER_FLAGS = {"--decouvrir", "--découvrir", "--discover"}
# Analyse par modèle d'une demande détaillée : au plus 3 appels sous Governor.
REASON_FLAGS = {"--raisonner", "--reason"}


class ToolsFlow:
    # --- orchestration supervisée (tool_actions, tool_execution) ----------------------

    def _tools_entry(self, name: str, argument: str) -> None:
        if name in {"outils-revoquer", "tools-revoke"}:
            from tool_consent import revoke

            done = argument.strip() and revoke(self.runtime_root, argument.strip(),
                                               authority=self._tool_authority())
            self.say(f"Autorisation {argument.strip()} révoquée." if done else
                     "Usage : /outils-revoquer <identifiant> — aucune autorisation active de ce "
                     "nom.")
            return
        (self._tools_run_command if name in RUN_COMMANDS else self._tools_command)(argument)

    def _tool_authority(self) -> Any:
        """Autorité de CETTE session (clé en mémoire du processus, jamais écrite)."""

        from tool_consent import Authority

        if getattr(self, "_tool_authority_key", None) is None:
            self._tool_authority_key = Authority()
        return self._tool_authority_key

    def _tool_plan(self, text: str) -> dict[str, Any]:
        import shutil
        from dataclasses import replace

        from tool_actions import ACTIONS_FILE, build_plan

        which = getattr(self, "tool_which", None) or shutil.which
        context = self._tool_context()
        if getattr(context, "actions", True) is None:
            context = replace(context, actions=ACTIONS_FILE, which=which)
        return build_plan(text, self.workspace, self.runtime_root, which=which,
                          runner=getattr(self, "tool_runner", None), context=context,
                          installer=getattr(self, "tool_installer", None),
                          authority=self._tool_authority(), session_id=self.session.id)

    def _tools_run_command(self, text: str) -> None:
        """Plan montré en entier ; un « oui » lance toutes ses étapes locales confinées.
        Une action sensible exige le code de confirmation remis hors de portée de l'agent ;
        sans exécuteur activé (tool_install), elle reste préparée."""

        from tool_actions import ExecutionRefused, plan_lines, sensitive_text
        from tool_consent import bound_action

        if not text.strip():
            self.say("Usage : /outils-executer <mission> — ex. « extrais le texte de "
                     "scan.png et range-le dans factures.db ».")
            return
        try:
            plan = self._tool_plan(text)
        except (ExecutionRefused, OSError, ValueError) as error:
            self.say(f"Plan impossible : {error}. Rien n'a été lancé.")
            return
        lines = plan_lines(plan)
        for line in lines:
            self.say(line)
        waiting = [item for item in plan["sensitive"]
                   if not item["consent"]["valid"] and not item.get("option")]
        if waiting:
            action = waiting[0]
            installable = (getattr(self, "tool_installer", None) is not None and
                           (action.get("operation") or {}).get("manager")) or (
                self._tool_gate() is not None and (action.get("operation") or {}).get("formula"))
            self._tools_ask(("Autorises-tu cette installation exacte ? Polvito la lancera, la vérifiera, "
                       "puis exécutera les étapes locales confinées du plan. Le code de "
                       "confirmation affiché par ton Mac sera exigé. (oui/non)") if installable
                      else ("Autorises-tu cette action sensible (code de confirmation exigé) ? "
                            "Exécuteur désactivé : rien ne sera exécuté. (oui/non)"),
                      {"kind": "confirm_sensitive_tool_action", "request": text,
                       "action": action, "bound": bound_action(action, plan, self.session.id),
                       "action_text": sensitive_text(action), "steps_after": _steps(plan)})
        elif plan["executable"]:
            self._tools_ask(f"Je lance ces {len(plan['steps'])} étapes locales confinées ? (oui/non)",
                      {"kind": "confirm_tool_plan", "request": text,
                       "plan_id": plan["plan_id"], "plan_text": "\n".join(lines)})

    def _tools_ask(self, question: str, pending: dict[str, Any]) -> None:
        """La question posée est gardée en mémoire : la base de session est modifiable, une
        réponse ne vaut que pour la question réellement montrée."""

        self._tool_asked = _normal(pending)
        self._ask(question, pending)

    def _tools_answer(self, pending: dict[str, Any], message: str) -> bool:
        from session_intent import is_no, is_yes
        from tool_consent import PLAN, bound_plan, record

        if pending["kind"] == "confirm_sensitive_tool_code":
            return self._tools_code_answer(message)
        if not (is_yes(message) or is_no(message)):
            return False
        asked, self._tool_asked = getattr(self, "_tool_asked", None), None
        if is_no(message):
            self.reply(["D'accord, rien n'est lancé ni enregistré."], "decision", numbered=False)
            return True
        if asked != _normal(pending):
            self.reply(["Rien n'est lancé ni autorisé : cette question n'est pas celle que "
                        "Polvito a posée dans cette session (modifiée hors de Polvito, ou session "
                        "redémarrée). Relance /outils-executer."], "blocked", numbered=False)
            return True
        from tool_consent import answer_source

        source = answer_source(self, pending)  # état de la session, jamais le texte reçu
        self.tool_code_confirmed = None        # un code vérifié sert à cette réponse seule
        from tool_actions import ExecutionRefused

        try:
            plan = self._tool_plan(pending["request"])
        except (ExecutionRefused, OSError, ValueError) as error:
            self.reply([f"Rien n'a été lancé ni autorisé : {error}."], "blocked", numbered=False)
            return True
        if pending["kind"] == "confirm_sensitive_tool_action":
            return self._tools_sensitive(pending, plan, source)
        try:
            if plan["plan_id"] != pending["plan_id"]:
                raise ExecutionRefused("le plan a changé depuis ta confirmation (outil, commit "
                                       "ou commande) : redemande /outils-executer")
            entry = record(self.runtime_root, PLAN, bound_plan(plan), source)
            self._tools_execute(plan, entry["id"])
        except (ExecutionRefused, OSError) as error:
            self.reply([f"Rien n'a été lancé : {error}."], "blocked", numbered=False)
        return True

    def _tools_execute(self, plan: dict[str, Any], consent_id: str,
                       before: list[str] | None = None) -> None:
        import shutil

        from tool_execution import execute, result_lines

        run = execute(plan, self.runtime_root, self.workspace, consent_id=consent_id,
                      which=getattr(self, "tool_which", None) or shutil.which,
                      runner=getattr(self, "tool_runner", None))
        self.reply([*(before or []), *result_lines(run)], "answer", numbered=False)

    def _tools_sensitive(self, pending: dict[str, Any], plan: dict[str, Any],
                         source: str) -> bool:
        from tool_consent import AUTHENTICATED, SENSITIVE, SOURCES, bound_action, record

        action = next((item for item in plan["sensitive"] if bound_action(
            item, plan, self.session.id) == pending.get("bound")), None)
        if action is None:
            self.reply(["Rien n'est autorisé : l'action a changé depuis la question (outil, "
                        "version, commande, dépendances, destination, données, commit ou "
                        "session). Relance /outils-executer pour une nouvelle confirmation."],
                       "blocked", numbered=False)
            return True
        gate = self._tool_gate()
        if gate is not None and (action.get("operation") or {}).get("formula"):
            return self._tools_via_gate(pending, action, gate, source)
        if source == "terminal_interactif":
            # Un terminal se simule : code exigé. La fenêtre montre l'action recalculée par
            # Potato, jamais le texte gardé dans la question (modifiable dans la base).
            from tool_actions import sensitive_text

            shown = sensitive_text(action) + (
                " Puis, confinées et sans réseau : " + " → ".join(
                    f"{tool} ({source} → {target})" for tool, source, target in _steps(plan))
                + "." if plan["steps"] else "")
            return self._tools_issue_code(pending, shown)
        bound = bound_action(action, plan, self.session.id)
        entry = record(self.runtime_root, SENSITIVE, bound, source,
                       authority=self._tool_authority() if source in AUTHENTICATED else None)
        if source not in AUTHENTICATED:
            self.reply([f"Réponse reçue de : {SOURCES[source]}. Elle est gardée comme telle "
                        "et n'autorise rien : seul le code de confirmation affiché par ton Mac "
                        "autorise une action sensible. Rien n'est exécuté."],
                       "blocked", numbered=False)
            return True
        installer = getattr(self, "tool_installer", None)
        if installer is None or not (action.get("operation") or {}).get("manager"):
            from tool_install import DISABLED

            self.reply([f"Accord authentifié enregistré ({SOURCES[source]}), lié à cette "
                        f"opération exacte (autorisation {entry['id']}, expire "
                        f"{entry['expires_at']}). Action non exécutée : {DISABLED}. Pour l'appliquer, "
                        f"lance toi-même : « {action['command']} », puis relance "
                        "/outils-executer."], "decision", numbered=False)
            return True
        from tool_install import result_lines

        result = installer.install(self.runtime_root, action["operation"], bound, entry["id"])
        lines = result_lines(result)
        if result["status"] != "installed_verified":
            self.reply(lines + ["La mission n'est pas lancée."], "blocked", numbered=False)
            return True
        return self._tools_after_install(pending, lines)

    def _tool_gate(self) -> Any:
        """Porte de confiance (potato_gate) : seulement si elle est fournie explicitement."""

        # Décision produit (25 oct 2026) : Potato recommande, l'utilisateur adopte. Aucune
        # porte n'est découverte d'office, même activée sur la machine : seule une porte
        # fournie explicitement (tests, intégration future décidée) peut être utilisée.
        return getattr(self, "tool_gate", None)

    def _tools_via_gate(self, pending: dict[str, Any], action: dict[str, Any], gate: Any,
                        source: str) -> bool:
        """La porte calcule l'opération, l'affiche et demande Touch ID : c'est ELLE qui
        recueille le consentement. Sa réponse n'est qu'une information : le plan est refait
        et l'outil revérifié par Potato."""

        request_id = gate.submit(action["operation"]["formula"],
                                 f"session {self.session.id[:8]} ({source})", pending["request"])
        self.say(f"Demande {request_id} transmise à la porte de confiance : elle affiche "
                 "l'opération exacte et demande ton Touch ID. Rien n'est installé sans lui.")
        result = gate.wait(request_id)
        lines = [f"Porte de confiance : {result.get('status')} — {result.get('detail')}."]
        if result.get("status") != "installed_verified":
            self.reply(lines + ["La mission n'est pas lancée."], "blocked", numbered=False)
            return True
        return self._tools_after_install(pending, lines, source)

    def _tools_after_install(self, pending: dict[str, Any], lines: list[str],
                             source: str = "humain_verifie") -> bool:
        """Installation vérifiée ≠ mission réussie : le plan est refait, revérifié (outils,
        langues, versions), puis lancé sur la même décision humaine authentifiée."""

        from tool_actions import ExecutionRefused
        from tool_consent import PLAN, bound_plan, record

        try:
            plan = self._tool_plan(pending["request"])
            if plan["executable"] and _steps(plan) != [list(item) for item in
                                                      pending.get("steps_after") or []]:
                # Étapes différentes de celles montrées avec la question : nouveau « oui ».
                from tool_actions import plan_lines

                lines += plan_lines(plan)
                for line in lines:
                    self.say(line)
                self._tools_ask(f"Les étapes ont changé après l'installation. Je lance ces "
                                f"{len(plan['steps'])} étapes locales confinées ? (oui/non)",
                                {"kind": "confirm_tool_plan", "request": pending["request"],
                                 "plan_id": plan["plan_id"], "plan_text": "\n".join(lines)})
                return True
            if not plan["executable"]:
                reasons = [item["reason"] for item in plan["sensitive"]] + plan["blocked"]
                self.reply(lines + ["Plan toujours non exécutable après l'installation : "
                                    + "; ".join(reasons) + "."], "blocked", numbered=False)
                return True
            entry = record(self.runtime_root, PLAN, bound_plan(plan), source)
            self._tools_execute(plan, entry["id"], before=lines)
        except (ExecutionRefused, OSError) as error:
            self.reply(lines + [f"Étapes non lancées : {error}."], "blocked", numbered=False)
        return True

    def _tools_issue_code(self, pending: dict[str, Any], shown: str) -> bool:
        """Terminal : le code part par la fenêtre du système (jamais par la sortie que lit
        un agent) et doit être retapé. Sans surface, l'action reste préparée."""

        import hashlib
        import secrets
        import time

        from channel_confirmation import (PRESENTATION_MAX_CHARS, PRESENTATION_MAX_LINES,
                                          displayed_lines, notify_user)
        from session_channel import pending_token

        issued = getattr(self, "_tool_codes_issued", 0)
        text = shown + "\n\nTape ce code dans ta session Polvito pour autoriser."
        if issued >= 3 or len(text) > PRESENTATION_MAX_CHARS or \
                displayed_lines(text) > PRESENTATION_MAX_LINES:
            self.reply(["Aucun code remis (trop de demandes dans cette session, ou action trop "
                        "longue pour être montrée en entier) : rien n'est autorisé."],
                       "blocked", numbered=False)
            return True
        code = secrets.token_hex(3)
        notifier = getattr(self, "code_notifier", None) or notify_user
        self._tool_codes_issued = issued + 1
        if not notifier(code, text):
            self.reply(["Aucune fenêtre du système n'a pu te remettre le code : l'action sensible "
                        "n'est pas autorisable ici, elle reste préparée. Rien n'est exécuté."],
                       "blocked", numbered=False)
            return True
        self._tool_code = {"token": pending_token(pending), "pending": pending, "wrong": 0,
                           "digest": hashlib.sha256(code.encode()).hexdigest(),
                           "issued": time.monotonic()}
        self._ask("Tape le code affiché par ton Mac (valable 15 minutes, 3 essais) :",
                  {"kind": "confirm_sensitive_tool_code", "request": pending["request"]})
        return True

    def _tools_code_answer(self, message: str) -> bool:
        import hashlib
        import hmac
        import time

        from channel_confirmation import CODE_TTL_SECONDS

        state = getattr(self, "_tool_code", None)
        if state is None:
            self.reply(["Aucun code en attente : rien n'est autorisé."], "blocked", numbered=False)
            return True
        if time.monotonic() - state["issued"] > CODE_TTL_SECONDS:
            self._tool_code = None
            self.reply(["Code expiré : rien n'est autorisé. Relance /outils-executer."],
                       "blocked", numbered=False)
            return True
        typed = hashlib.sha256(message.strip().lower().encode()).hexdigest()
        if not hmac.compare_digest(typed, state["digest"]):
            state["wrong"] += 1
            if state["wrong"] >= 3:
                self._tool_code = None
                self.reply(["Trois codes faux : la demande est close, rien n'est autorisé."],
                           "blocked", numbered=False)
                return True
            self._ask(f"Code faux ({state['wrong']}/3). Tape le code affiché par ton Mac :",
                      {"kind": "confirm_sensitive_tool_code", "request": state["pending"]["request"]})
            return True
        self._tool_code = None
        self.tool_code_confirmed = state["token"]
        self._tool_asked = _normal(state["pending"])  # gardée en mémoire avec le code
        return self._tools_answer(state["pending"], "oui")

    def _tool_context(self, *, network: bool = False) -> Any:
        from tool_discovery import Context

        factory = getattr(self, "tool_sources", None)  # sources contrôlées (tests)
        if factory is not None:
            return factory(network)
        return Context(workspace=self.workspace, runtime_root=self.runtime_root, network=network)

    def _tools_command(self, argument: str) -> None:
        words = argument.split()
        network = any(word in DISCOVER_FLAGS for word in words)
        reasoned = any(word in REASON_FLAGS for word in words)
        if reasoned and self._budget_refuses("L'analyse des outils par modèle (--raisonner)"):
            return
        text = " ".join(word for word in words
                        if word not in DISCOVER_FLAGS | REASON_FLAGS).strip()
        if not text:
            self.say("Usage : /outils [--decouvrir] <besoin> — compare les outils et plateformes "
                     "possibles (rien n'est installé). --decouvrir consulte aussi les registres "
                     "publics npm et MCP (seuls des mots de capacité sont envoyés).")
            return
        from tool_render import render
        from tool_selection import recommend

        context = self._tool_context(network=network)
        if getattr(context, "models", True) is None and getattr(self, "tool_sources", None) is None:
            from dataclasses import replace

            from tool_models import real_router

            # Même routeur qu'un run, interrogé sans appel : quels modèles pour quelles étapes.
            context = replace(context, models=lambda: real_router(self.workspace,
                                                                   self.runtime_root))
        level = "discover" if network else "compare"
        result = recommend(text, context, level=level)
        from types import SimpleNamespace

        from tool_render import _reasoned
        from tool_reasoning import render as render_reasoning

        reasoning, limits = _reasoned(
            text, result, context, level,
            SimpleNamespace(reason=3 if reasoned else 0, runtime_root=str(self.runtime_root)),
            context.models or (lambda: None), self.workspace)
        if reasoning is not None:
            result = reasoning[1]
        lines = render(result) or ["Aucun besoin d'outil reconnu dans ta demande."]
        if reasoning is not None:
            lines += render_reasoning(reasoning[0])
        lines += [f"Limite : {item.replace('`--reason`', '`--raisonner`')}" for item in limits]
        self.reply(lines, "answer", numbered=False)

    def _with_tool_choice(self, message: str, method: Any) -> str:
        """Demande d'une création de produit : recommandation montrée, puis jointe. Sinon la
        demande est rendue telle quelle, sans aucune lecture."""

        from tool_needs import level_for

        if method.key not in {"feature", "mission"} or level_for(message, method.key) is None:
            return message  # rien chargé ni lu pour une demande ordinaire
        from tool_render import BLOCK_HEAD, render, request_block
        from tool_selection import recommend

        if BLOCK_HEAD in message:
            return message
        try:
            result = recommend(message, self._tool_context(), methodology=method.key)
        except Exception as error:  # noqa: BLE001 — sans recommandation, la demande part telle quelle
            self.say(f"Choix des outils indisponible ({type(error).__name__}) : la demande est "
                     "montrée sans recommandation.")
            return message
        block = request_block(result)
        decision = result.decision
        if not block:
            # Rien de proposable : les limites disent pourquoi, la demande part telle quelle.
            for line in [item for item in render(result) if item.startswith("Limite")][:2]:
                self.say(line)
            return message
        # Une ligne seulement : la question montre déjà le bloc mot pour mot, et tout ce qui
        # précède doit tenir dans la fenêtre de confirmation du canal.
        self.say(f"Outils comparés sans modèle ({len(result.discovery.candidates)} candidats, "
                 f"{len(result.routes)} combinaison(s)) : proposition jointe à ta demande ; scores, "
                 "preuves et écartés : /outils " + message.split("\n", 1)[0][:80]
                 + (" (choix à préciser : réponds à la question jointe, ou ajoute --decouvrir "
                    "pour vérifier en ligne)" if decision is None or decision.level == "C"
                    else ""))
        return f"{message}\n\n{block}"


def _steps(plan: dict[str, Any]) -> list[list[str]]:
    return [[step["tool"], step["input"], step["output"]] for step in plan["steps"]]


def _normal(pending: dict[str, Any]) -> Any:
    import json

    return json.loads(json.dumps(pending, sort_keys=True, default=str))
