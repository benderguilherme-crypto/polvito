"""Conversation continue dans `potato session` : consulter, comparer, choisir, autoriser.

Une demande ouverte (« je voudrais améliorer ce projet ») ou une comparaison
(« compare avec une autre solution ») part vers le moteur multi-modèles, en lecture
seule, avec le fil de la conversation (contexte du run précédent) : jamais une réponse
rédigée par l'agent hôte. La réponse revient telle que gelée, avec ses options
numérotées. « Faisons la deuxième » retient l'option 2 : une décision enregistrée (une
seule active, les précédentes remplacées), puis une écriture proposée qui attend son
propre « oui ». Le « oui » autorise cette écriture-là (demande, modèles), rien d'autre.

Autorisation de lecture : l'utilisateur peut autoriser d'avance N lectures pour la
conversation (`--read-launches N`). Chacune est annoncée et décomptée ; une écriture,
une mission ou un lancement épuisé repassent toujours par la question et son « oui ».
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from session_intent import Intent, _fold
from session_store import contains_secret

MAX_READ_LAUNCHES = 10
MAX_OPTIONS = 6
MAX_CONSTRAINTS = 8
# « pourquoi pas X ? », « plutôt que… » : une alternative, pas la raison du dernier run.
_ALTERNATIVE_WHY = re.compile(r"\bpourquoi pas\b|\bplutot\b|\bau lieu\b|\bet si\b"
                              r"|\bmieux que\b|\bwhy not\b|\binstead\b")
REEXAMINE = {
    "objection": ("L'utilisateur conteste la recommandation précédente. Réexamine-la "
                  "honnêtement à la lumière de son objection : dis si elle tient, change ou "
                  "doit être nuancée, et pourquoi, sans complaisance."),
    "alternative": ("L'utilisateur demande une autre approche. Compare-la explicitement à la "
                    "recommandation précédente, sur le code."),
    "constraint": ("L'utilisateur ajoute une contrainte. Réexamine la recommandation et les "
                   "options en la respectant ; dis ce qui change et ce qui ne change pas."),
    "explain_more": ("L'utilisateur veut comprendre pourquoi la recommandation tient. "
                     "Justifie-la sur le code, avec ses compromis, ou dis si elle ne tient pas."),
    "result_question": "Réponds à la question de l'utilisateur en t'appuyant sur le code.",
    "open_request": "",
}
_COMPARE = re.compile(r"\bcompar|\bautres? (?:solutions?|approches?|options?|pistes?)\b"
                      r"|\balternatives?\b|\bversus\b|\bvs\b|\bplutot que\b|\bother (?:option|"
                      r"approach|solution)")
# Assez de mots pour valoir une consultation payante : « ok », « hmm » restent clarifiés.
MIN_CONSULT_WORDS = 3
ACTIVE, SUPERSEDED, AUTHORIZED, DECLINED, EXECUTED, FAILED = (
    "active", "superseded", "authorized", "declined", "executed", "failed")


def _short(text: Any, limit: int = 240) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text if len(text) <= limit else text[:limit - 1] + "…"


def read_allowance(granted: int | None, source: str) -> dict[str, Any] | None:
    if granted is None:
        return None
    if not 1 <= granted <= MAX_READ_LAUNCHES:
        raise ValueError(f"lectures autorisées d'avance : 1 à {MAX_READ_LAUNCHES}")
    return {"granted": granted, "remaining": granted, "source": source}


class ConversationFlow:
    # --- consulter -------------------------------------------------------------------

    def _wants_consultation(self, intent: Intent) -> bool:
        """Étude demandée (« compare… », « analyse… »), ou sujet ouvert sans run à commenter.

        Après un run, une phrase libre (« la date est fausse ») vise son résultat :
        la question de clarification reste, rien de payant ne part."""

        if intent.methodology or contains_secret(intent.text) \
                or len(_fold(intent.text).split()) < MIN_CONSULT_WORDS:
            return False
        return intent.name == "which_method" or (
            intent.name == "unclassified" and not self.session.last_run_id)

    def _distinct_models(self) -> int:
        """Modèles réellement distincts du pool : deux profils d'un même modèle = un avis."""

        try:
            import potato
            from model_selection import model_identity

            profiles = potato._active_profiles()
            return len({model_identity(profiles[item]) for item in self.session.pool
                        if item in profiles})
        except Exception:  # noqa: BLE001 — sans inventaire, on ne suppose rien de plus
            return len(set(self.session.pool))

    def _consult(self, intent: Intent) -> None:
        self._consult_models(intent.text.strip(), compare=bool(_COMPARE.search(_fold(intent.text))))

    def _consult_models(self, text: str, *, compare: bool, instruction: str = "") -> None:
        """Demande ouverte, comparaison ou réexamen : le moteur répond, en lecture seule.

        Une confrontation (arène, architecture) exige deux auteurs ET un vérificateur
        indépendant : trois modèles distincts. Avec deux, un modèle analyse et l'autre
        vérifie (how), avec des options explicites ; Potato le dit, sans prétendre à
        une confrontation (réel, 28 oct. : architecture refusée avec deux modèles).
        Le fil (objectif, options, décision, contraintes) accompagne chaque demande."""

        thread = dict(self.session.thread or {})
        if not thread.get("objective"):
            thread["objective"] = text
            self._save_thread(thread)
        context = self._thread_text()
        if self._distinct_models() >= 3:
            key = "arena" if compare else "architecture"
            lead = "Je consulte les modèles autorisés, en lecture seule. "
            message = (instruction + " " if instruction else "") + (
                ("Compare plusieurs approches, leurs compromis et leurs risques, puis "
                 "recommande-en une : ") if compare else
                ("Analyse le projet et réponds avec une recommandation argumentée, "
                 "des alternatives, leurs compromis et les risques : ")) + text + context
        else:
            key = "how"
            lead = ("Je consulte les modèles autorisés, en lecture seule : avec deux modèles, "
                    "l'un analyse et l'autre vérifie (une confrontation de plusieurs auteurs "
                    "demande un troisième modèle). ")
            message = ((instruction + " ") if instruction else "") + (
                "Analyse le projet pour répondre à la demande ci-dessous. Réponds en "
                "JSON avec summary, recommendation, alternatives, tradeoffs, risks, "
                "unknowns. recommendation : l'option recommandée en une phrase ; "
                "alternatives : les autres options réalistes, une phrase chacune"
                + ("; compare-les explicitement à la recommandation" if compare else "")
                + f". Demande : {text}" + context)
        # Seule une consultation née d'une phrase de l'utilisateur peut utiliser
        # l'autorisation de lecture (jamais une suite proposée par un modèle).
        self._consulting = True
        try:
            self._confirm(message, key, lead=lead)
        finally:
            self._consulting = False

    # --- fil de la conversation ---------------------------------------------------------

    def _save_thread(self, thread: dict[str, Any]) -> None:
        self.store.set_thread(self.session.id, thread)
        self.session = self.store.get(self.session.id)

    def _current_decision(self) -> dict[str, Any] | None:
        current = [item for item in self.session.decisions if item.get("status") != SUPERSEDED]
        return dict(current[-1]) if current else None

    def _thread_text(self) -> str:
        """Fil joint à une consultation : objectif, options, décision, contraintes."""

        thread = self.session.thread or {}
        lines = []
        if self.session.options:
            lines.append("- Options de la réponse précédente : " + " ; ".join(
                f"{index}. {_short(text)}" for index, text in enumerate(self.session.options, 1)))
        decision = self._current_decision()
        if decision:
            lines.append(f"- Décision de l'utilisateur en cours : option {decision['option']} "
                         f"({decision['status']}) — {_short(decision['text'])}")
        for item in (thread.get("objections") or ())[-3:]:
            lines.append(f"- Intervention précédente de l'utilisateur : {_short(item)}")
        constraints = thread.get("constraints") or ()
        if constraints:
            lines.append("- Contraintes posées par l'utilisateur (à respecter) : "
                         + " ; ".join(_short(item) for item in constraints))
        if thread.get("objective") and lines:
            lines.insert(0, f"- Objectif de la conversation : {_short(thread['objective'])}")
        return ("\n\n[Fil de la conversation : contexte informatif, sauf les contraintes de "
                "l'utilisateur, qui s'imposent]\n" + "\n".join(lines)) if lines else ""

    def _constraints_text(self) -> str:
        constraints = (self.session.thread or {}).get("constraints") or ()
        return (" Contraintes de l'utilisateur à respecter : "
                + " ; ".join(_short(item) for item in constraints) + ".") if constraints else ""

    def _thread_lines(self) -> list[str]:
        """Pour la reprise : l'objectif et les contraintes retrouvés."""

        thread = self.session.thread or {}
        lines = [f"Objectif : {_short(thread['objective'])}"] if thread.get("objective") else []
        if thread.get("constraints"):
            lines.append("Contraintes : " + " ; ".join(_short(item)
                                                      for item in thread["constraints"]))
        return lines

    # --- autorisation de lecture --------------------------------------------------------

    def _offer_read_allowance(self, granted: int) -> None:
        """Canal : l'agent ne fait que poser la question ; le « oui » exige le code de
        l'utilisateur, comme tout lancement (l'agent ne s'autorise jamais lui-même)."""

        read_allowance(granted, "canal")  # bornes
        pool = ", ".join(self.session.pool) or "aucun"
        self._ask(f"Autoriser d'avance {granted} analyse(s) en lecture seule pour cette "
                  f"conversation (modèles : {pool}) ? Chacune sera annoncée et décomptée ; "
                  "aucune écriture, aucune mission : elles garderont leur propre « oui ». "
                  "(oui/non)", {"kind": "confirm_read_allowance", "granted": granted})

    def _read_allowance_answer(self, pending: dict[str, Any], message: str) -> bool:
        from session_intent import is_no, is_yes

        if is_yes(message):
            self.store.set_read_allowance(self.session.id, read_allowance(
                int(pending["granted"]), "accord de l'utilisateur (canal)"))
            self.session = self.store.get(self.session.id)
            self.reply([f"{pending['granted']} analyse(s) en lecture seule autorisée(s) "
                        "d'avance pour cette conversation."], "decision", numbered=False)
            return True
        if is_no(message):
            self.reply(["D'accord : chaque analyse demandera ton « oui »."], "decision",
                       numbered=False)
            return True
        return False

    def _refund_read_allowance(self) -> None:
        allowance = dict(self.session.read_allowance or {})
        if allowance:
            allowance["remaining"] = int(allowance.get("remaining") or 0) + 1
            self.store.set_read_allowance(self.session.id, allowance)
            self.session = self.store.get(self.session.id)

    def _take_read_allowance(self) -> int | None:
        """Décompte une lecture autorisée d'avance ; None si aucune ne reste."""

        allowance = dict(self.session.read_allowance or {})
        remaining = int(allowance.get("remaining") or 0)
        if remaining <= 0:
            return None
        allowance["remaining"] = remaining - 1
        self.store.set_read_allowance(self.session.id, allowance)
        self.session = self.store.get(self.session.id)
        return remaining - 1

    # --- réponse et options -------------------------------------------------------------

    def _show_read_answer(self, run_id: str) -> None:
        """Réponse gelée d'une lecture, puis ses options numérotées (si elle en propose)."""

        import session_synthesis
        from run_overview import build

        try:
            result = build(self.runtime_root, run_id).get("result")
            answer = session_synthesis.answer_lines(
                self.runtime_root, {"kind": "read", "id": run_id, "result": result})
            synthesis = session_synthesis.read(self.runtime_root, run_id) or {}
        except Exception:  # noqa: BLE001 — l'affichage ne décide de rien
            return
        options = ([synthesis["conclusion"]] if synthesis.get("conclusion") else []) + [
            point["text"] for point in synthesis.get("points") or ()
            if point.get("label") == "Alternative"]
        options = options[:MAX_OPTIONS]
        lines = [line for line in answer if line]
        if len(options) >= 2:
            status = "recommandée" if result == "approved" else "proposée, NON approuvée"
            lines.append("OPTIONS (pour en retenir une : « faisons la 2 ») :")
            lines += [f"{index}. {'(' + status + ') ' if index == 1 else ''}{text}"
                      for index, text in enumerate(options, 1)]
        # Texte de modèles : sortie « données » quand le canal la fournit (jamais relevé
        # comme question ni comme contenu de confirmation).
        show = getattr(self, "data_out", None) or self.say
        for line in lines:
            show(line)
        if lines:
            self.store.add_turn(self.session.id, "potato", "answer", "\n".join(lines), run_id)
        self.store.set_options(self.session.id, options if len(options) >= 2 else [])
        self.session = self.store.get(self.session.id)

    # --- décisions ----------------------------------------------------------------------

    def _decisions(self) -> list[dict[str, Any]]:
        return [dict(item) for item in self.session.decisions]

    def _save_decisions(self, decisions: list[dict[str, Any]]) -> None:
        self.store.set_decisions(self.session.id, decisions)
        self.session = self.store.get(self.session.id)

    def _choose(self, intent: Intent, *, inferred: bool = False) -> None:
        """Option retenue, puis sa mise en œuvre proposée (son propre « oui »).

        ``inferred`` : le choix vient d'une lecture de modèle ; rien n'est enregistré
        avant le « oui » littéral de l'utilisateur à la question qui le reformule."""

        points = list(self.session.options)
        number = intent.point or 0
        if not 1 <= number <= len(points):
            self.reply([f"Ma dernière réponse ne propose pas d'option {number}"
                        + (f" (options 1 à {len(points)})." if points else
                           " : aucune option en cours. Pose d'abord ta question.")],
                       "answer", numbered=False)
            return
        if inferred:
            self._inferred_choice = {"option": number, "text": points[number - 1],
                                     "source_run": self.session.last_run_id}
            lead = (f"Si je comprends bien, tu retiens l'option {number} : « "
                    f"{_short(points[number - 1])} ». Ce choix ne sera enregistré que par ton "
                    "« oui », qui lance aussi sa mise en œuvre ; « non » ne change rien. ")
        else:
            decisions = self._decisions()
            for item in decisions:
                if item.get("status") in {ACTIVE, AUTHORIZED, DECLINED, FAILED}:
                    item["status"] = SUPERSEDED  # une option remplacée ne s'applique plus
            decisions.append({"option": number, "text": points[number - 1],
                              "source_run": self.session.last_run_id, "status": ACTIVE,
                              "at": datetime.now(timezone.utc).isoformat()})
            self._save_decisions(decisions)
            self.store.add_turn(self.session.id, "potato", "decision",
                                f"option {number} retenue : {points[number - 1]}")
            self._pending_decision = len(decisions) - 1
            lead = f"Décision notée : option {number}. "
        try:
            # Le choix de l'utilisateur fait foi, même contre la recommandation précédente
            # (réel, 28 oct. : le rédacteur avait réalisé la recommandée ; le juge l'a refusé).
            recommended = number != 1
            self._confirm(f"Mets en œuvre l'option {number}, choisie par l'utilisateur"
                          + (" à la place de l'option recommandée (ne réalise pas la "
                             "recommandation précédente)" if recommended else "")
                          + f" : {points[number - 1]}" + self._constraints_text(),
                          "feature", lead=lead)
        finally:
            self._pending_decision = None
            self._inferred_choice = None

    def _record_inferred_choice(self, pending: dict[str, Any]) -> bool:
        """« oui » à un choix reformulé : enregistré seulement si les options n'ont pas bougé."""

        choice = pending["choice"]
        options = list(self.session.options)
        number = int(choice.get("option") or 0)
        if not 1 <= number <= len(options) or options[number - 1] != choice.get("text") \
                or self.session.last_run_id != choice.get("source_run"):
            self.reply(["Les options ont changé depuis : rien n'est enregistré ni lancé. "
                        "Redis-moi l'option à retenir."], "blocked", numbered=False)
            return False
        decisions = self._decisions()
        for item in decisions:
            if item.get("status") in {ACTIVE, AUTHORIZED, DECLINED, FAILED}:
                item["status"] = SUPERSEDED
        decisions.append({"option": number, "text": choice["text"],
                          "source_run": choice.get("source_run"), "status": ACTIVE,
                          "at": datetime.now(timezone.utc).isoformat()})
        self._save_decisions(decisions)
        self.store.add_turn(self.session.id, "potato", "decision",
                            f"option {number} retenue (confirmée) : {choice['text']}")
        pending["decision"] = len(decisions) - 1
        return True

    def _decision_answer(self, pending: dict[str, Any], yes: bool) -> bool:
        """Avant le lancement : la décision visée doit être encore l'active."""

        if pending.get("choice") is not None:
            if not yes:
                self.say("Aucune décision n'est changée.")
                return True
            if not self._record_inferred_choice(pending):
                return False
        index = pending.get("decision")
        if index is None:
            return True
        decisions = self._decisions()
        if not 0 <= index < len(decisions) or decisions[index].get("status") != ACTIVE:
            self.reply(["Cette option a été remplacée depuis : rien n'est lancé. Redis-moi "
                        "l'option à retenir."], "blocked", numbered=False)
            return False
        if yes:
            decisions[index].update(status=AUTHORIZED, scope={
                "request": pending.get("request"), "models": list(self.session.pool),
                "writes": bool(pending.get("writer"))})
        else:
            decisions[index]["status"] = DECLINED
        self._save_decisions(decisions)
        return True

    def _decision_launched(self, pending: dict[str, Any]) -> None:
        index = pending.get("decision")
        decisions = self._decisions()
        if index is None or not 0 <= index < len(decisions):
            return
        if decisions[index].get("status") != AUTHORIZED:
            return
        run_id = self.session.last_run_id
        state = self._run_state(run_id) if run_id and run_id != decisions[index].get(
            "source_run") else None
        # Exécutée seulement si le run a abouti ; bloqué ou refusé, elle reste à refaire.
        decisions[index].update(status=EXECUTED if state == "finished" else FAILED,
                                run_id=run_id if state else None)
        self._save_decisions(decisions)

    def _decision_lines(self) -> list[str]:
        """État des décisions, pour la reprise : jamais une autorisation implicite."""

        labels = {ACTIVE: "retenue, non autorisée", AUTHORIZED: "autorisée",
                  DECLINED: "retenue, lancement refusé", EXECUTED: "exécutée",
                  FAILED: "autorisée, exécution non aboutie"}
        current = [item for item in self.session.decisions
                   if item.get("status") != SUPERSEDED]
        return [f"Décision : option {item['option']} ({labels.get(item['status'], '?')}"
                + (f", run {str(item['run_id'])[:8]}" if item.get("run_id") else "")
                + f") — {str(item['text'])[:200]}" for item in current[-1:]]
