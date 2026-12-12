"""Entretien facultatif avant de construire un nouveau projet, dans `potato session`.

Déclencheur sans modèle : seule une demande de création d'un produit entier (site,
application, plateforme…) peu détaillée reçoit la proposition « approfondir ? ».
Toute autre demande suit le chemin habituel, sans ligne ni chargement de plus.

- NON : la confirmation de lancement habituelle, avec la demande telle quelle.
- OUI : 3 à 5 questions avec réponses recommandées (module `interview_questions`,
  chargé seulement ici), une seconde série seulement pour un projet large, puis un
  résumé. Son « oui » mène à la confirmation de lancement habituelle : aucun « oui »
  de l'entretien n'autorise une dépense, une écriture, un push ou un déploiement.

La demande d'origine reste en tête, mot pour mot : ses consignes et interdictions ne
sont jamais retirées par le résumé. Les réponses vivent dans la session
(`interview_json`) : un entretien interrompu se reprend par /entretien, et une réponse
déjà donnée dans ce projet n'est pas redemandée.
"""

from __future__ import annotations

import re
from typing import Any

from session_intent import _fold, _strip_lead, is_no, is_yes
from session_store import contains_secret

KINDS = {"interview_offer", "interview_round", "interview_summary"}
COMMANDS = {"entretien", "interview"}
CHANNEL_SOURCE = "transmis par l'agent via le canal, non vérifié"

_CREATE = re.compile(r"^(?:cree[rz]?|creer|construi[st]|construire|developpe[rz]?|fais|faire|"
                     r"fabrique[rz]?|monte[rz]?|concois|concevoir|implemente[rz]?|build|create|"
                     r"make|develop|design|implement)\b")
_PRODUCT = re.compile(r"\b(?:site|website|landing|vitrine|plateforme|platform|application|"
                      r"app|appli|logiciel|saas|crm|erp|boutique|e-?commerce|marketplace|"
                      r"portail|intranet|dashboard|tableau de bord|systeme|system|chatbot)\b")
_DEEP = re.compile(r"\b(?:plateforme|platform|logiciel|saas|crm|erp|marketplace|intranet|"
                   r"systeme|system|complete?|entreprise|gestion)\b")
_DETAILED_WORDS = 30
_DETAILED_SEPARATORS = 4


def offer_level(text: str, methodology: str | None) -> str | None:
    """« deep », « offer » ou None ; règles fixes, aucun modèle, aucune lecture du dépôt."""

    if methodology not in {"feature", "mission"}:
        return None
    folded = _fold(text)
    lead = _strip_lead(folded)
    lead = re.sub(r"^(\S+?)-(?:moi|nous)\b", r"\1", lead)  # « crée-moi » → « crée »
    if not _CREATE.match(lead) or not _PRODUCT.search(lead):
        return None
    separators = text.count(",") + text.count(";") + text.count("\n")
    if len(folded.split()) >= _DETAILED_WORDS or separators >= _DETAILED_SEPARATORS:
        return None  # demande déjà détaillée : rien à approfondir
    return "deep" if _DEEP.search(lead) else "offer"


class InterviewFlow:
    # --- proposition -------------------------------------------------------------------

    def _maybe_offer_interview(self, message: str, key: str, budget: int | None) -> bool:
        level = offer_level(message, key)
        if level is None or not self._interview_launchable(message, key):
            return False
        state = {"request": message, "methodology": key, "budget": budget, "level": level,
                 "stage": "offered", "answers": {}, "notes": [], "round": 0}
        self.store.set_interview(self.session.id, state)
        size = ("quelques décisions importantes, en deux séries au plus" if level == "deep"
                else "3 à 5 questions")
        self._ask(f"Souhaites-tu approfondir ton projet avant de commencer ? ({size}, "
                  "aucun modèle appelé.) Sinon je pars de ta demande telle quelle. (oui/non)",
                  {"kind": "interview_offer"})
        return True

    def _interview_launchable(self, message: str, key: str) -> bool:
        """Le lancement serait-il possible ? Sinon l'entretien ne servirait à rien : la
        confirmation habituelle dit pourquoi. Contrôles existants, en silence, sans modèle."""

        import session_bridge as bridge
        import session_methods as methods

        method = methods.resolve(key)
        if method is None:
            return False
        try:
            seen = methods.preview(method, self._compose(message, self.session.last_run_id,
                                                         method))
        except Exception:  # noqa: BLE001 — la confirmation habituelle affichera l'erreur
            return False
        if not seen.ready:
            return False
        return not (seen.writer and bridge.write_blockers(
            self.workspace, seen.methodology, after_run=False)[0])

    # --- réponses ----------------------------------------------------------------------

    def _interview_answer(self, pending: dict[str, Any], message: str) -> bool:
        state = self.store.get(self.session.id).interview
        if not state or state.get("stage") in {None, "done", "skipped"}:
            return False
        kind = pending.get("kind")
        if kind == "interview_offer":
            if is_no(message):
                self._finish_interview(state, "skipped")
                return True
            if is_yes(message):
                self._interview_round(state)
                return True
            return False
        if contains_secret(message):
            self.store.set_pending(self.session.id, pending)  # la question reste posée
            self.say("Ta réponse semble contenir un secret : elle n'est pas gardée. "
                     "Réponds sans la valeur sensible.")
            return True
        if kind == "interview_round":
            if _fold(message) in {"stop", "arrete", "arrete l'entretien", "non"}:
                self._interview_summary(state)  # réponses déjà données, rien de plus
                return True
            import interview_questions as bank

            answers, note = self._interview_provenance(
                *bank.parse_answers(message, state["asked"]))
            state["answers"].update(answers)
            if note:
                state["notes"].append(note)
            self.store.set_interview(self.session.id, state)
            self._interview_round(state)
            return True
        if kind == "interview_summary":
            if is_yes(message):
                self._finish_interview(state, "done")
                return True
            if is_no(message):
                state["stage"] = "summary"
                self.store.set_interview(self.session.id, state)
                self.reply(["D'accord, rien n'est lancé. Tes réponses sont gardées : "
                            "/entretien pour revoir le résumé."], "decision", numbered=False)
                return True
            import interview_questions as bank

            answers, note = bank.parse_answers(message, state["order"])
            changed = {qid: item for qid, item in answers.items() if item["source"] == "toi"}
            if not changed and not note:
                return False
            changed, note = self._interview_provenance(changed, note)
            state["answers"].update(changed)
            if note:
                state["notes"].append(note)
            self.store.set_interview(self.session.id, state)
            self._interview_summary(state)
            return True
        return False

    # --- étapes ------------------------------------------------------------------------

    def _interview_round(self, state: dict[str, Any]) -> None:
        import interview_questions as bank

        if "open" not in state:
            folded = _fold(state["request"])
            state["kind"] = bank.project_kind(folded, state["level"] == "deep")
            open_ids, known = bank.plan(
                state["request"], state["kind"], preferences=self._interview_preferences(),
                previous=self.store.interview_answers(self.workspace, exclude=self.session.id),
                facts=bank.project_facts(self.workspace))
            state.update({"open": open_ids, "known": known})
        second = state["round"] >= 1
        if state["round"] >= 2 or (second and state["level"] != "deep"):
            self._interview_summary(state)
            return
        ids = bank.round_of(state["open"], state["answers"], second=second)
        if not ids:
            if not second and state["level"] == "deep":
                state["round"] = 1
                self._interview_round(state)
                return
            self._interview_summary(state)
            return
        state.update({"stage": "round", "round": state["round"] + 1, "asked": ids})
        self.store.set_interview(self.session.id, state)
        lines = bank.render_round(ids, first=not second, known=state["known"])
        for line in lines[:-1]:
            self.say(line)
        self._ask(lines[-1], {"kind": "interview_round"})

    def _interview_summary(self, state: dict[str, Any]) -> None:
        import interview_questions as bank

        answers = {**state.get("known", {}), **state["answers"]}
        state.update({"stage": "summary", "order": bank.summary_order(answers)})
        self.store.set_interview(self.session.id, state)
        self.say("Résumé de ton projet :")
        for line in bank.summary_lines(state["request"], answers, state["notes"]):
            self.say(line)
        self._ask("Rien n'est lancé ni dépensé à cette étape. Je passe à la planification "
                  "avec ce résumé ? (oui/non) — ou corrige un point (ex. « 2: … »).",
                  {"kind": "interview_summary"})

    def _finish_interview(self, state: dict[str, Any], stage: str) -> None:
        message = state["request"]
        if stage == "done":
            import interview_questions as bank

            answers = {**state.get("known", {}), **state["answers"]}
            message = bank.enriched_request(state["request"], answers, state["notes"])
        state["stage"] = stage
        self.store.set_interview(self.session.id, state)
        # Le lancement garde son propre « oui » (et son code par le canal).
        self._confirm(message, state["methodology"], budget=state.get("budget"))

    def _interview_command(self) -> None:
        state = self.store.get(self.session.id).interview
        if not state or state.get("stage") in {None, "done", "skipped"}:
            self.say("Aucun entretien en cours dans cette session.")
            return
        self.say(f"Reprise de l'entretien : « {state['request']} ».")
        if state["stage"] == "offered":
            self._interview_round(state)
        elif state["stage"] == "round":
            state["round"] -= 1  # la série interrompue est reposée, réponses gardées
            self._interview_round(state)
        else:
            self._interview_summary(state)

    def _interview_provenance(self, answers: dict[str, dict[str, str]],
                    note: str) -> tuple[dict[str, dict[str, str]], str]:
        """Par le canal, l'agent écrit à la place de l'utilisateur : ses réponses restent
        marquées comme telles dans le résumé et dans la demande confirmée."""

        if not getattr(self, "driven_by_channel", False):
            return answers, note
        for item in answers.values():
            if item["source"] == "toi":
                item["source"] = CHANNEL_SOURCE
        return answers, (f"{note} ({CHANNEL_SOURCE})" if note else note)

    def _interview_preferences(self) -> list[str]:
        snapshot = self.preference_snapshot() or {}
        return [str(item.get("text", "")) for item in snapshot.get("items", [])]

    def _interview_notice(self) -> list[str]:
        state = self.session.interview
        if not state or state.get("stage") in {None, "done", "skipped"}:
            return []
        return [f"Un entretien était en cours (« {state['request'][:60]} », "
                f"{len(state.get('answers', {}))} réponse(s) gardée(s)). "
                "Tape /entretien pour le reprendre."]
