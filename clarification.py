"""Consulter l'utilisateur seulement quand il le faut, puis reprendre le travail relu.

Réel (29 oct., campagne de validation, run fdce0d6b) : la relecture de conformité avait
noté « forme du rapport non précisée, choix du rédacteur » ; Potato a pourtant approuvé
et appliqué, et le juge caché attendait une autre forme. La relecture classe désormais
chaque incertitude ; le core seul décide de ce qui devient une question :

- `blocking` : la demande laisse ouvert un choix qui change une interface publique, une
  règle métier ou un résultat important, avec des options réelles. Une question est
  posée AVANT toute approbation ou application ; le travail relu est conservé.
- `assumption` : un choix raisonnable, gardé et affiché comme hypothèse, jamais comme
  exigence ; le travail continue sans déranger l'utilisateur.
- `note` : une réserve informative.

Une question mal formée, sans options ou sur un détail interne n'est jamais posée : elle
redevient une hypothèse. Au plus MAX_QUESTIONS par run, une seule ronde. La réponse
(décision enregistrée) confirme le choix relu, ou ouvre une seule révision du même
changement, revérifiée puis relue ; aucune autre exigence n'est inventée.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Mapping, Sequence

REVIEW_ID = "conformity-review"
REVISION_ID = "clarify"
REVISION_VERIFY_ID = "verify-clarified"
REVISION_REVIEW_ID = "conformity-review-clarified"
ANSWERED = "clarification_answered"
IMPORTANT = frozenset({"interface", "business_rule", "result"})
KINDS = ("blocking", "assumption", "note")
MAX_QUESTIONS = 2
MAX_OPTIONS = 4
REQUESTED = "clarification.requested"

CRITERIA: tuple[str, ...] = (
    "Also return `ambiguities` (a list; empty when nothing is open). Classify every open "
    "point there, one entry each: {item, kind, affects, "
    "question, options, current_choice}. `kind` is `blocking`, `assumption` or `note`; "
    "`affects` is `interface`, `business_rule`, `result` or `internal`.",
    "`blocking` ONLY when the request leaves a choice open AND that choice changes a public "
    "interface, a business rule or an important result AND a wrong guess would make the "
    "delivery unusable for the user. Then write one short natural `question` for the "
    "user, 2 to 4 real `options`, and the diff's `current_choice` (one of the options).",
    "A reasonable default the user would not need to confirm is an `assumption`; a remark "
    "is a `note`. Never ask what the request or the repository already answers; never ask "
    "about internal details. When in doubt, it is an assumption, not a question.",
)
NO_NEW_QUESTION = (
    "The user already answered the clarification questions (`confirmed_clarifications`): "
    "they are explicit requirements now. Do not ask again: every remaining open point is "
    "an `assumption` or a `note`, never `blocking`.",
)


def _text(value: Any, limit: int = 300) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()[:limit]


def _fold(text: str) -> str:
    folded = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", folded.casefold()).strip(" .!?»«\"'")


def triage(payload: Mapping[str, Any] | None, *, may_ask: bool = True) -> dict[str, Any]:
    """Questions à poser, hypothèses retenues, réserves : décidé par le core, jamais par
    la seule déclaration du relecteur."""

    questions: list[dict[str, Any]] = []
    assumptions: list[str] = []
    notes: list[str] = []
    items = (payload or {}).get("ambiguities")
    for item in items if isinstance(items, list) else ():
        if not isinstance(item, Mapping):
            continue
        label = _text(item.get("item") or item.get("question"))
        kind = str(item.get("kind") or "").strip().lower()
        affects = str(item.get("affects") or "").strip().lower()
        question = _text(item.get("question"), 400)
        current = _text(item.get("current_choice"))
        raw = item.get("options") if isinstance(item.get("options"), list) else []
        options = list(dict.fromkeys(_text(option) for option in raw if _text(option)))
        if current and current not in options:
            options.insert(0, current)
        well_formed = (kind == "blocking" and affects in IMPORTANT and question
                       and current and 2 <= len(options) <= MAX_OPTIONS)
        if well_formed and may_ask and len(questions) < MAX_QUESTIONS:
            questions.append({"question_id": f"q{len(questions) + 1}", "item": label,
                              "affects": affects, "question": question,
                              "options": options, "current_choice": current})
        elif kind in {"blocking", "assumption"} and (current or label):
            assumptions.append(f"{label} — choix retenu : {current}" if current and label
                               else current or label)
        elif label:
            notes.append(label)
    return {"questions": questions, "assumptions": assumptions, "notes": notes}


def resolve_answer(question: Mapping[str, Any], message: str) -> dict[str, Any]:
    """Réponse de l'utilisateur à une question : numéro d'option, texte d'une option, ou
    formulation libre (gardée telle quelle, jamais réinterprétée)."""

    options = list(question.get("options") or ())
    text = str(message or "").strip()
    folded = _fold(text)
    number = re.fullmatch(r"(?:option\s*)?(\d)", folded)
    chosen = None
    if number and 1 <= int(number.group(1)) <= len(options):
        chosen = int(number.group(1)) - 1
    else:
        # Le texte exact d'abord : « OK » et « ok » peuvent être deux options distinctes.
        chosen = next((index for index, option in enumerate(options) if option == text),
                      next((index for index, option in enumerate(options)
                            if _fold(option) == folded), None))
    answer = options[chosen] if chosen is not None else text
    current = str(question.get("current_choice") or "")
    return {"question_id": question.get("question_id"), "answer": answer,
            "option": chosen + 1 if chosen is not None else None,
            "keeps_current": answer == current if chosen is not None
            else folded == _fold(current)}


def requested(events: Sequence[Any]) -> list[dict[str, Any]]:
    """Questions posées dans ce run (la dernière ronde fait foi)."""

    asked = [event.payload for event in events if event.event_type == REQUESTED]
    return [dict(item) for item in (asked[-1].get("questions") or ())] if asked else []


def answers(events: Sequence[Any]) -> dict[str, dict[str, Any]]:
    """Réponses enregistrées par l'utilisateur, par question (la dernière fait foi)."""

    from program import DECISION_RECORDED

    found: dict[str, dict[str, Any]] = {}
    for event in events:
        payload = event.payload
        if (event.event_type == DECISION_RECORDED
                and payload.get("task") == REVISION_ID
                and isinstance(payload.get("question_id"), str)):
            found[str(payload["question_id"]).rsplit(":", 1)[-1]] = dict(payload)
    return found


def state(events: Sequence[Any]) -> dict[str, Any]:
    """none (rien à demander), awaiting (question posée), answered (toutes répondues)."""

    questions = requested(events)
    if not questions:
        return {"status": "none", "questions": [], "answers": {}}
    given = answers(events)
    status = "answered" if all(item["question_id"] in given for item in questions) \
        else "awaiting"
    return {"status": status, "questions": questions, "answers": given,
            "revision": status == "answered" and any(
                not given[item["question_id"]].get("keeps_current") for item in questions)}


def confirmed(events: Sequence[Any]) -> list[dict[str, str]]:
    """Réponses de l'utilisateur, devenues exigences explicites du travail révisé."""

    current = state(events)
    return [{"question": item["question"],
             "answer": current["answers"][item["question_id"]]["answer"]}
            for item in current["questions"] if item["question_id"] in current["answers"]]


def question_lines(questions: Sequence[Mapping[str, Any]]) -> list[str]:
    """Une question naturelle, ses options numérotées, le choix déjà fait."""

    lines: list[str] = []
    for item in questions:
        lines.append(f"Question {item['question_id'][1:]} : {item['question']}")
        lines += [f"  {index}. {option}"
                  + (" (choix actuel du travail relu)"
                     if option == item.get("current_choice") else "")
                  for index, option in enumerate(item.get("options") or (), 1)]
    return lines


def record_answer(store: Any, run_id: str, message: str,
                  number: int | None = None) -> dict[str, Any]:
    """Enregistre la réponse de l'utilisateur (décision durable du run) à la question
    `number`, sinon à la première question encore ouverte. Rien n'est lancé ici."""

    from program import DECISION_RECORDED

    current = state(store.list_events(run_id))
    open_questions = [item for item in current["questions"]
                      if item["question_id"] not in current["answers"]]
    if number is not None:
        open_questions = [item for item in current["questions"]
                          if item["question_id"] == f"q{number}"]
    if not open_questions:
        return {"status": "nothing_to_answer", "questions": current["questions"]}
    question = open_questions[0]
    answer = resolve_answer(question, message)
    if not answer["answer"]:
        return {"status": "empty_answer", "question": question}
    store.append_event(run_id, DECISION_RECORDED, {
        "task": REVISION_ID, "question_id": f"{REVISION_ID}:{question['question_id']}",
        **{key: value for key, value in answer.items() if key != "question_id"},
        "by": "user",
    })
    after = state(store.list_events(run_id))
    remaining = [item for item in after["questions"] if item["question_id"] not in after["answers"]]
    return {"status": "recorded", "question": question, "answer": answer,
            "remaining": remaining, "complete": after["status"] == "answered",
            "revision": bool(after.get("revision"))}


def answer_lines(result: Mapping[str, Any]) -> list[str]:
    """Ce que Potato dit après une réponse : ce qu'il retient, puis ce qu'il va faire."""

    if result["status"] == "nothing_to_answer":
        return ["Aucune question ouverte sur ce run."]
    if result["status"] == "empty_answer":
        return ["Réponse vide : rien n'est enregistré."]
    answer = result["answer"]
    lines = [f"Noté : « {answer['answer']} »"
             + (" (le choix déjà fait, confirmé)." if answer["keeps_current"]
                else " — le changement relu sera révisé en conséquence.")]
    if result["remaining"]:
        lines += ["Encore une question avant de continuer :",
                  *question_lines(result["remaining"][:1])]
    elif result["revision"]:
        lines.append("Je reprends le travail relu (sans repartir de zéro) : révision, "
                     "vérification officielle, puis nouvelle relecture indépendante.")
    else:
        lines.append("Tes réponses confirment le travail relu : je le conclus sans "
                     "nouvel appel de modèle.")
    return lines


def run_answer_command(arguments: Sequence[str]) -> None:
    """`potato answer <run> <réponse> [--question N]` : enregistre, puis reprend le run."""

    import argparse

    import potato
    from store import SQLiteStore

    parser = argparse.ArgumentParser(prog="polvito answer")
    parser.add_argument("target")
    parser.add_argument("answer", nargs="+")
    parser.add_argument("--question", type=int)
    parser.add_argument("--runtime-root")
    args = parser.parse_args(list(arguments))
    root = potato._runtime_root(args.runtime_root)
    with SQLiteStore(root / "runtime.db") as store:
        result = record_answer(store, args.target, " ".join(args.answer), args.question)
    for line in answer_lines(result):
        print(line)
    if result["status"] == "recorded" and result["complete"]:
        potato.run_runtime_command("resume", [args.target, "--runtime-root", str(root)])
