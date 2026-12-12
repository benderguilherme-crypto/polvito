"""Plafond d'appels donné par l'utilisateur dans la conversation.

L'utilisateur le dit avec ses mots (« 6 appels maximum », « budget 6 », /budget 6) ;
la règle est déterministe : aucun modèle ne fixe, ne relève ni ne retire un plafond.
Il couvre tout ce qui appelle un modèle ou lance une commande comptée : contrôles de
connexion, rôles, vérifications, réparations, reprises, et les appels propres à la
session (lecture d'un message, réponse rédigée).

Le governor l'applique à chaque run (`--budget` : contrôles de connexion compris) ; la
session le transmet avec un identifiant de run connu d'avance, puis relit au governor
ce que ce run a facturé. Ses propres appels sont comptés ici, avant chacun. Un mode qui
ne transmet pas ce plafond (mission, orchestration, mode dédié) est refusé sous plafond.
"""

from __future__ import annotations

import re
import uuid
from typing import Any, Callable

from session_intent import _fold

MAX_CALLS = 500
_NUMBER = r"(\d{1,4})"
_COMMAND = re.compile(rf"^/?budget\s+(?:de\s+)?{_NUMBER}(?:\s+appels?)?\s*[.!]?$")
_OFF = re.compile(r"^/?budget\s+(?:libre|aucun|sans plafond|off)\s*[.!]?$")
_CALLS = re.compile(rf"\b{_NUMBER}\s+appels?\b")
_LIMIT_WORDS = re.compile(r"\b(?:max|maxi|maximum|au plus|plafond|limite|budget|pas plus de|"
                          r"autorise|autorises|n'utilise que|seulement)\b")


class BudgetExhausted(RuntimeError):
    """Plus aucun appel sous le plafond de l'utilisateur."""


def parse(message: str) -> int | None:
    """Plafond dit par l'utilisateur ; 0 pour « budget libre » ; None sinon."""

    folded = " ".join(_fold(message).split())
    if _OFF.match(folded):
        return 0
    found = _COMMAND.match(folded)
    if found is None and _LIMIT_WORDS.search(folded) and len(folded.split()) <= 25:
        found = _CALLS.search(folded)
    if found is None:
        return None
    value = int(found.group(1))
    return value if 1 <= value <= MAX_CALLS else None


def _preflight(command: str, request: str, *, workspace: Any, runtime_root: Any,
               models: tuple[str, ...], budget: int, expected_base: str | None
               ) -> dict[str, Any]:
    """Programme que la commande compilera sous ce plafond : aucun appel, rien d'écrit."""

    import potato

    with potato._selected_profiles(list(models)):
        return potato.preflight_method(command, request, workspace=workspace,
                                       runtime_root=runtime_root, models=list(models),
                                       budget=budget, expected_base=expected_base)


class CallBudgetFlow:
    """Branché sur `PotatoSession` : plafond posé, transmis, compté, jamais relevé seul."""

    budget_estimator: Callable[..., dict[str, Any]] | None = None
    calls_reader: Callable[[list[str]], int] | None = None

    def _budget_message(self, message: str, dropped: dict[str, Any] | None) -> bool:
        """Un plafond posé ou abaissé s'applique aussitôt ; relevé ou retiré, il devient
        une question dont le « oui » est celui de l'utilisateur (code exigé par le canal,
        où c'est l'hôte qui écrit). La dépense déjà comptée n'est jamais effacée."""

        limit = parse(message)
        if limit is None:
            return False
        current = self.session.call_budget
        lines = []
        if dropped:
            lines.append("La question en attente est annulée : rien n'a été lancé. Redis ta "
                         "demande pour voir ce qu'elle coûte sous ce plafond.")
        if current and (limit == 0 or limit > int(current["limit"])):
            used = int(current["limit"]) - (self._calls_left() or 0)
            change = ("retirer le plafond d'appels" if limit == 0 else
                      f"relever le plafond de {current['limit']} à {limit} appels au total "
                      f"pour cette conversation ({used} déjà engagé(s), donc {limit - used} "
                      "de plus au plus)")
            if lines:
                self.reply(lines, "decision", numbered=False)
            self._ask(f"Tu veux {change} ? Je ne relève jamais un plafond sans ton « oui ». "
                      "(oui/non)", {"kind": "confirm_call_budget", "limit": limit})
            return True
        if limit == 0:
            lines.insert(0, "Aucun plafond d'appels n'est posé : rien à retirer.")
        else:
            self._set_call_limit(limit)
            lines[:0] = [f"Plafond noté : {limit} appel(s) au maximum pour cette conversation, "
                         "contrôles de connexion compris (appels de modèle, commandes de "
                         "vérification, réparations, reprises et mes propres lectures de tes "
                         "messages aussi). Avant chaque lancement, je te dis ce qu'il engage ; "
                         "s'il ne tient pas, rien ne part et je te le dis.",
                         "Il n'est jamais relevé sans ton « oui » : « budget N » pour le "
                         "changer, « budget libre » pour le retirer."]
        self.reply(lines, "decision", numbered=False)
        return True

    def _set_call_limit(self, limit: int) -> None:
        """Nouveau total autorisé ; ce qui a déjà été dépensé ou engagé reste compté."""

        budget = dict(self.session.call_budget or {"own": 0, "runs": []})
        budget["limit"] = limit
        self.store.set_call_budget(self.session.id, budget)
        self.session = self.store.get(self.session.id)

    def _budget_answer(self, pending: dict[str, Any], message: str) -> bool:
        from session_intent import is_no, is_yes

        if is_no(message):
            self.reply(["Plafond inchangé."], "decision", numbered=False)
            return True
        if not is_yes(message):
            return False
        if int(pending["limit"]) == 0:
            self.store.set_call_budget(self.session.id, None)
            self.session = self.store.get(self.session.id)
            line = ("Plafond d'appels retiré : seules les limites configurées du governor "
                    "s'appliquent désormais.")
        else:
            self._set_call_limit(int(pending["limit"]))
            line = (f"Plafond relevé à {pending['limit']} appel(s) au total ; il en reste "
                    f"{self._calls_left()}.")
        self.reply([line], "decision", numbered=False)
        return True

    def _calls_left(self) -> int | None:
        """Appels encore possibles sous le plafond ; None sans plafond."""

        budget = self.session.call_budget
        if not budget:
            return None
        reader = self.calls_reader or (lambda runs: __import__("session_bridge").committed_calls(
            self.runtime_root, self.database, runs))
        used = int(budget.get("own", 0)) + reader(list(budget.get("runs") or ()))
        return max(0, int(budget["limit"]) - used)

    def _budget_line(self) -> str | None:
        left = self._calls_left()
        if left is None:
            return None
        return (f"Plafond d'appels : {left} restant(s) sur "
                f"{self.session.call_budget['limit']} (connexions comprises).")

    def _budgeted(self, narrator: Any) -> Any:
        """Un appel propre à la session (lecture, réponse rédigée) : compté avant de
        partir, refusé quand le plafond est atteint (les règles répondent alors)."""

        if narrator is None or not self.session.call_budget:
            return narrator
        if (self._calls_left() or 0) < 1:
            return None

        def call(prompt: str) -> Any:
            self.session = self.store.get(self.session.id)
            if not self.session.call_budget or (self._calls_left() or 0) < 1:
                raise BudgetExhausted("plafond d'appels atteint")
            budget = dict(self.session.call_budget)
            budget["own"] = int(budget.get("own", 0)) + 1
            self.store.set_call_budget(self.session.id, budget)
            self.session = self.store.get(self.session.id)
            return narrator(prompt)

        return call

    def _budget_gate(self, command: str, request: str, *,
                     expected_base: str | None = None) -> str | None:
        """Avant la question d'un lancement : la phrase de coût, ou None si le lancement
        ne tient pas (le refus est déjà dit ; rien n'est demandé)."""

        left = self._calls_left()
        limit = self.session.call_budget["limit"]
        if left < 1:
            self.reply([f"Plafond d'appels atteint ({limit} sur {limit}) : rien n'est lancé. "
                        "Dis « budget N » pour autoriser de nouveaux appels."], "blocked",
                       numbered=False)
            return None
        estimator = self.budget_estimator or _preflight
        try:
            found = estimator(command, request, workspace=self.workspace,
                              runtime_root=self.runtime_root, models=tuple(self.session.pool),
                              budget=left, expected_base=expected_base)
        except Exception as error:  # noqa: BLE001 — le governor reste seul juge au lancement
            found = {"status": "undetermined", "reason": f"{type(error).__name__}: {error}"}
        if found.get("status") == "refused":
            reason = str(found.get("reason") or "refusé avant tout appel")
            needed = re.search(r"au moins (\d+) appels", reason)
            used = int(limit) - left
            if found.get("code") and not needed:
                # Refus étranger au plafond (interdiction ambiguë, vérification absente…).
                self.reply([f"Ce lancement serait refusé avant tout appel : {reason}. Rien n'a "
                            "été lancé ; précise ta demande et je la relance."], "blocked",
                           numbered=False)
                return None
            self.reply([f"Ce lancement ne tient pas dans ton plafond ({left} appel(s) restant(s) "
                        f"sur {limit}) : {reason.removeprefix('[potato] ')}. Rien n'a été "
                        "lancé, aucune vérification n'est retirée."
                        + (f" Pour l'autoriser, dis « budget {int(needed.group(1)) + used} »."
                           if needed else "")], "blocked", numbered=False)
            return None
        if found.get("status") != "compiled":
            return (f"Plafond : {left} appel(s) restant(s) sur {limit} ; coût non déterminable "
                    f"hors ligne ({found.get('reason', '?')}) : le governor arrêtera le travail "
                    f"au plafond, sans aucun appel de plus.")
        import potato

        verdict = potato.envelope_verdict(found)
        if not verdict["admissible"]:
            self.reply([f"Ce lancement ne tient pas dans ton plafond ({left} appel(s) restant(s) "
                        f"sur {limit}) : {verdict['reason']} Rien n'a été lancé. Pour "
                        f"l'autoriser, dis « budget {verdict['minimum'] + limit - left} »."],
                       "blocked",
                       numbered=False)
            return None
        parts = (f"{found.get('connection_checks', 0)} contrôle(s) de connexion, "
                 f"{found['planned']} appel(s) de modèle, {found.get('holds', 0)} commande(s) "
                 "de vérification")
        if verdict["repair_dropped"]:
            extra = (f" Attention : la réparation prévue en cas de refus du vérificateur "
                     f"({found['droppable_repair']} appels) ne tient pas sous ce plafond ; un "
                     "refus resterait définitif. Pour la financer, dis « budget "
                     f"{verdict['maximum'] + limit - left} ».")
        elif found.get("conditional"):
            extra = (f" Une réparation éventuelle (seulement si la vérification échoue) en "
                     f"ajouterait au plus {found['conditional']}, toujours sous le plafond.")
        else:
            extra = ""
        base = found["planned"] + found.get("holds", 0) + found.get("connection_checks", 0)
        most = base if verdict["repair_dropped"] else verdict["maximum"]
        return (f"Plafond : {left} appel(s) restant(s) sur {limit} ; ce lancement en engage "
                f"{base} ({parts}), au plus {most}.{extra}")

    def _budget_launch(self) -> dict[str, Any] | None:
        """Au lancement : plafond restant et identifiant du run, notés avant le départ ;
        {} sans plafond ; None si plus rien ne peut partir (refus déjà dit)."""

        if not self.session.call_budget:
            return {}
        left = self._calls_left()
        if left < 1:
            limit = self.session.call_budget["limit"]
            self.reply([f"Plafond d'appels atteint ({limit} sur {limit}) : rien n'a été lancé. "
                        "Dis « budget N » pour autoriser de nouveaux appels."], "blocked",
                       numbered=False)
            return None
        run_id = str(uuid.uuid4())
        budget = dict(self.session.call_budget)
        budget["runs"] = [*(budget.get("runs") or ()), run_id]
        self.store.set_call_budget(self.session.id, budget)
        self.session = self.store.get(self.session.id)
        return {"budget": left, "run_id": run_id}

    def _budget_refuses(self, what: str) -> bool:
        """Un mode qui ne transmet pas le plafond ne part pas sous plafond."""

        if not self.session.call_budget:
            return False
        self.reply([f"{what} ne s'exécute pas encore sous ton plafond d'appels : rien n'a été "
                    "lancé. Utilise une analyse, une comparaison ou une modification simple, "
                    "ou dis « budget libre » pour retirer le plafond."], "blocked",
                   numbered=False)
        return True

    def _budget_covers_resume(self, run_id: str | None) -> bool:
        budget = self.session.call_budget
        return not budget or (run_id is not None and run_id in (budget.get("runs") or ()))
