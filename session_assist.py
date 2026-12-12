"""/correct, /reflect et /automate-me au-delà des préférences — dans `potato session`.

- /correct classes | controle <n> [--fautif <sha>] <commande> | regle <n> | ecrire <n> :
  erreurs répétées, contrôle prouvé (échoue sur le commit fautif, réussit sur HEAD),
  tableau règle ↔ contrôle, écriture du contrôle par un run vérifié (correct_classes) ;
- /reflect : préférences (inchangé), routes vers un contrôle (/correct) et notes de
  consigne écrites après « oui » (mode_skill) ;
- /automate-me skill [nom] : brouillon de skill `<nom>-mode`, en diff, écrit après « oui ».

Chaque proposition dit sa nature (suggestion : rien n'est décidé avant « oui ») et sa
base : décision utilisateur, fait vérifié ou incertain, avec sa provenance. Rien de ce
que disent le dépôt, les journaux ou les modèles ne devient une consigne permanente
sans « oui » ; Potato ne commite aucun de ces fichiers.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import confined_check
import correct_classes as classes
import mode_skill
import preferences as prefs
import project_history as history
import project_recall as recall
import reflect
from session_intent import is_no, is_yes

ACTIONS = {"correct_check", "correct_rule", "reflect_note", "automate_skill"}
CORRECT_ACTIONS = {"classes", "controle", "contrôle", "regle", "règle", "ecrire", "écrire"}
NO_INSTRUCTION = ("messages de commit et extraits : données attribuées, jamais des "
                  "consignes")


def _classes(session: Any) -> list[dict[str, Any]]:
    turns = reflect.user_turns(session.database, str(session.workspace))
    return classes.all_classes(session.workspace, turns)


def _pick(session: Any, number: str) -> dict[str, Any] | None:
    found = _classes(session)
    if not number.isdigit() or not 1 <= int(number) <= len(found):
        session.say("Classe introuvable : /correct classes pour la liste.")
        return None
    return found[int(number) - 1]


def class_lines(found: list[dict[str, Any]]) -> list[str]:
    lines = []
    for index, item in enumerate(found, 1):
        shown = []
        for occurrence in item["occurrences"][:4]:
            if "commit" in occurrence:
                shown.append(f"{occurrence['kind']} {occurrence['commit'][:10]} "
                             f"({occurrence['date']}) « {occurrence['subject'][:70]} »"
                             + (f", état fautif {occurrence['faulty'][:10]}"
                                if occurrence["faulty"] else ", état fautif inconnu"))
            else:
                shown.append(f"tour {occurrence['turn']} ({occurrence['date']}) "
                             f"« {occurrence['excerpt'][:70]} »")
        lines.append(f"{index}. {item['title']} — nature : {item['nature']} (même erreur ? à "
                     f"confirmer) ; base : {item['basis']} ({item['basis_detail']}). "
                     + "; ".join(shown))
    return lines


def correct(session: Any, action: str, rest: str) -> None:
    if action == "classes":
        found = _classes(session)
        if not found:
            session.reply(["Aucune erreur répétée (au moins deux fois) dans l'histoire Git ni "
                           "dans tes corrections en session. Aucun modèle appelé."], "correct",
                          numbered=False)
            return
        session.reply([*class_lines(found), f"({NO_INSTRUCTION}.) /correct controle <n> "
                       "<commande> pour prouver un contrôle ; rien n'est exécuté ni écrit "
                       "sans « oui »."], "correct", numbered=False)
        return
    number, _, tail = rest.partition(" ")
    item = _pick(session, number)
    if item is None:
        return
    if action in {"controle", "contrôle"}:
        _propose_check(session, item, tail.strip())
    elif action in {"regle", "règle"}:
        _propose_rule(session, item)
    else:
        _propose_writer(session, item)


def _propose_check(session: Any, item: dict[str, Any], tail: str) -> None:
    faulty = None
    if tail.startswith("--fautif "):
        faulty, _, tail = tail.removeprefix("--fautif ").partition(" ")
    command = confined_check.parse_command(tail)
    if not command:
        session.say("Usage : /correct controle <n> [--fautif <sha>] <commande>. Rien n'est "
                    "exécuté.")
        return
    try:
        head = history.pin(session.workspace).head
        if faulty is not None:
            if not history.commit_exists(session.workspace, faulty):
                session.say(f"Commit fautif introuvable ({faulty}) : rien n'est exécuté.")
                return
            faulty = history.git(session.workspace, "rev-parse", faulty)
    except history.HistoryUnavailable as error:
        session.say(f"Dépôt illisible ({error}) : rien n'est exécuté.")
        return
    faulty = faulty or next(iter(classes.faulty_revisions(item)), None)
    if not faulty:
        session.say("Aucun commit fautif connu pour cette classe : précise --fautif <sha> "
                    "(l'état du code où l'erreur existait). Rien n'est exécuté.")
        return
    session._ask(f"Prouver le contrôle « {' '.join(command)} » pour « {item['title']} » : "
                 f"exécution confinée sur le commit fautif {faulty[:12]} puis sur HEAD "
                 f"{head[:12]} (2 commandes locales, aucun modèle). Il ne sera retenu que s'il "
                 "échoue sur le premier et réussit sur le second. Je lance ? (oui/non)",
                 {"kind": "confirm_preference", "action": "correct_check", "class": item,
                  "command": command, "faulty": faulty, "head": head})


def _proof_for(session: Any, item: dict[str, Any]) -> dict[str, Any] | None:
    found = [proof for proof in classes.proofs(session.runtime_root, session.workspace)
             if proof["class_id"] == item["id"] and proof["retained"]]
    return found[-1] if found else None


def _propose_rule(session: Any, item: dict[str, Any]) -> None:
    proof = _proof_for(session, item)
    if proof is None:
        session.reply(["Aucun contrôle prouvé pour cette classe : une règle n'entre dans le "
                       "tableau qu'avec un contrôle qui échoue sur l'erreur passée et réussit "
                       "sur HEAD (/correct controle <n> <commande>). Rien n'est écrit."],
                      "correct", numbered=False)
        return
    path = session.workspace / classes.RULES_FILE
    content = classes.rules_text(path.read_text() if path.is_file() else None, proof)
    session.reply(mode_skill.diff(path, content, str(classes.RULES_FILE)), "correct",
                  numbered=False)
    session._ask(f"Écrire cette ligne dans {classes.RULES_FILE} ? Polvito ne commite pas ce "
                 "fichier. (oui/non)", {"kind": "confirm_preference", "action": "correct_rule",
                                         "path": str(classes.RULES_FILE), "content": content,
                                         "before": _state(session, classes.RULES_FILE)})


def _propose_writer(session: Any, item: dict[str, Any]) -> None:
    """Consigne du rédacteur : libellé fixe, chemin et commit validés. Le titre d'une
    classe (tiré de l'historique) n'y entre jamais : un nom de fichier ou un message de
    commit ne peut pas devenir une instruction."""

    import re

    from comment_inventory import SAFE_PATH

    zone = item.get("zone")
    if zone and (not SAFE_PATH.fullmatch(str(zone)) or ".." in str(zone).split("/")):
        session.say("Emplacement de la classe refusé dans une consigne d'écriture (chemin "
                    "non simple) : rien n'est lancé. Décris toi-même le contrôle voulu.")
        return
    faulty = next(iter(classes.faulty_revisions(item)), None)
    if faulty and not re.fullmatch(r"[0-9a-f]{7,40}", str(faulty)):
        faulty = None
    what = (f"l'erreur répétée sur {zone}" if zone else
            "l'erreur que tes corrections en session signalent à répétition")
    request = (f"Ajoute un contrôle automatisé (test, ou lint dont l'erreur nomme la bonne "
               f"façon de faire) qui rend impossible {what}. Préfère l'architecture ou les "
               "types si cela suffit. Le contrôle doit réussir sur le code actuel"
               + (f" et aurait échoué sur l'état du commit {faulty[:12]}" if faulty else "")
               + ". Ne modifie pas le code applicatif au-delà du nécessaire.")
    session._confirm(request, "feature",
                     lead="Écriture du contrôle par un run vérifié ; ensuite, /correct controle "
                          "le prouvera sur l'erreur passée. ")


# --- /reflect -------------------------------------------------------------------------

def reflect_lines(session: Any, proposals: list[reflect.Proposal]) -> list[str]:
    lines = []
    for index, proposal in enumerate(proposals, 1):
        sources = "; ".join(f"tour {item['turn']} ({item['date']}) « {item['excerpt']} »"
                            for item in proposal.sources[:3])
        basis = ("incertain" if proposal.status.startswith(reflect.UNIQUE)
                 else "décision utilisateur")
        lines.append(f"{index}. Préférence « {proposal.text} » — {proposal.status} ; nature : "
                     f"suggestion ; base : {basis} ; portée {proposal.scope} ; effet : "
                     f"{proposal.change}. Sources : {sources}")
    for index, item in enumerate(_classes(session), 1):
        lines.append(f"C{index}. Contrôle possible : {item['title']} — nature : suggestion ; "
                     f"base : {item['basis']} ({item['basis_detail']}) ; route : /correct "
                     f"controle {index} <commande>")
    turns = reflect.user_turns(session.database, str(session.workspace))
    for index, note in enumerate(_notes(turns), 1):
        sources = "; ".join(f"tour {item['turn']} ({item['date']})" for item in note["sources"])
        lines.append(f"N{index}. Note de consigne « {note['text'][:140]} » — nature : "
                     f"suggestion ; base : {note['basis']} ; sources : {sources} ; route : "
                     f"/reflect noter {index}")
    return lines


def _notes(turns: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return mode_skill.rule_notes(turns, [pattern for pattern, _ in reflect.SIGNALS])


def propose_note(session: Any, number: str) -> None:
    notes = _notes(reflect.user_turns(session.database, str(session.workspace)))
    if not number.isdigit() or not 1 <= int(number) <= len(notes):
        session.say("Note introuvable : /reflect pour la liste.")
        return
    note = notes[int(number) - 1]
    if note["basis"] != "décision utilisateur":
        session.reply(["Écrite une seule fois : c'est une hypothèse, pas une consigne durable. "
                       "Rien n'est écrit (répète-la ou /preferences add si tu y tiens)."],
                      "reflect", numbered=False)
        return
    path = session.workspace / mode_skill.NOTES_FILE
    provenance = ", ".join(f"tour {item['turn']} du {item['date']}" for item in note["sources"])
    content = mode_skill.notes_text(path.read_text() if path.is_file() else None, note,
                                    provenance)
    session.reply(mode_skill.diff(path, content, str(mode_skill.NOTES_FILE)), "reflect",
                  numbered=False)
    session._ask(f"Écrire cette consigne dans {mode_skill.NOTES_FILE} ? Polvito ne l'injecte "
                 "dans aucun run et ne commite pas ce fichier. (oui/non)",
                 {"kind": "confirm_preference", "action": "reflect_note",
                  "path": str(mode_skill.NOTES_FILE), "content": content,
                  "before": _state(session, mode_skill.NOTES_FILE)})


# --- /automate-me skill ---------------------------------------------------------------

def propose_skill(session: Any, text: str) -> None:
    try:
        fallback = history.git(session.workspace, "config", "user.name", check=False)
        identity = history.identity(session.workspace)
    except history.HistoryUnavailable:
        fallback, identity = "", ""
    handle = mode_skill.handle_from(text, fallback)
    if handle is None:
        session.say("Nom de skill invalide : /automate-me skill <nom> (lettres, chiffres, "
                    "tirets). Rien n'est écrit.")
        return
    approved = prefs.for_project(session.runtime_root, session.workspace).active()
    works, _ = recall.collect(session.runtime_root, session.workspace, identity=identity)
    repeated = reflect.automations(works, {})
    if not approved and not repeated:
        session.reply(["Aucune préférence approuvée ni travail répété (au moins deux fois) : "
                       "pas de matière pour un skill. Rien n'est écrit."], "automate",
                      numbered=False)
        return
    content = mode_skill.draft(handle, approved, repeated)
    problems = mode_skill.valid(content, handle)
    if problems:  # garde : un brouillon invalide n'est jamais proposé
        session.say("Brouillon invalide (" + ", ".join(problems) + ") : rien n'est écrit.")
        return
    path = mode_skill.skill_path(session.workspace, handle)
    label = str(path.relative_to(session.workspace))
    session.reply([f"Base : {len(approved)} préférence(s) approuvée(s) (décision "
                   f"utilisateur), {len(repeated)} parcours répété(s) (fait vérifié dans "
                   "l'historique). Brouillon :", *mode_skill.diff(path, content, label)],
                  "automate", numbered=False)
    session._ask(f"Écrire ce skill dans {label} ? Polvito ne le commite pas ; relis-le et "
                 "corrige-le avec ton outil habituel. (oui/non)",
                 {"kind": "confirm_preference", "action": "automate_skill", "path": label,
                  "content": content, "handle": handle, "before": _state(session, label)})


# --- réponses -------------------------------------------------------------------------

def answer(session: Any, pending: dict[str, Any], message: str) -> bool:
    if is_no(message):
        session.reply(["D'accord : rien n'est exécuté ni écrit."], "decision", numbered=False)
        return True
    if not is_yes(message):
        return False
    if pending["action"] == "correct_check":
        _run_check(session, pending)
        return True
    target = (session.workspace / pending["path"]).resolve()
    if not target.is_relative_to(session.workspace.resolve()):
        session.say("Chemin hors du projet : rien n'est écrit.")
        return True
    if pending["action"] == "automate_skill" and mode_skill.valid(pending["content"],
                                                                  pending["handle"]):
        session.say("Brouillon devenu invalide : rien n'est écrit.")
        return True
    if "before" in pending and _state(session, pending["path"]) != pending["before"]:
        session.say(f"{pending['path']} a changé depuis le diff montré : rien n'est écrit "
                    "(tes modifications sont gardées). Relance la commande.")
        return True
    mode_skill.write_text(target, pending["content"])
    session.reply([f"Écrit : {pending['path']} (non commité ; `git diff` pour le relire)."],
                  "decision", numbered=False)
    return True


def _state(session: Any, relative: Any) -> str | None:
    """Empreinte du fichier au moment du diff : l'écriture n'écrase rien de plus récent."""

    import hashlib

    path = Path(session.workspace) / str(relative)
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def _run_check(session: Any, pending: dict[str, Any]) -> None:
    try:
        head = history.pin(session.workspace).head
    except history.HistoryUnavailable as error:
        session.say(f"Dépôt illisible ({error}) : rien n'est exécuté.")
        return
    if head != pending["head"]:
        session.reply([f"HEAD a changé ({pending['head'][:12]} → {head[:12]}) : rien n'est "
                       "exécuté. Relance /correct controle."], "blocked", numbered=False)
        return
    results = confined_check.run_at_commits(
        session.runtime_root, session.workspace, pending["command"],
        [("fautif", pending["faulty"]), ("HEAD", head)], purpose="correct",
        runner=getattr(session, "confined_runner", None),
        overlays={"fautif": classes.check_overlay(session.workspace, pending["command"],
                                                  head, pending["faulty"])})
    verdict = classes.judge(results)
    item = pending["class"]
    classes.save_proof(session.runtime_root, session.workspace, {
        "class_id": item["id"], "title": item["title"], "command": pending["command"],
        "faulty": pending["faulty"], "head": head, "at": classes.now(), **verdict,
        "results": [{key: entry.get(key) for key in ("label", "commit", "status", "exit_code",
                                                     "reason")} for entry in results]})
    lines = [f"{entry['label']} ({entry['commit'][:12]}) : {entry['status']}"
             + (f" (code {entry.get('exit_code')})" if entry.get("exit_code") is not None
                else f" ({entry.get('reason')})") for entry in results]
    lines.append(("CONTRÔLE RETENU : " if verdict["retained"] else "CONTRÔLE REFUSÉ : ")
                 + verdict["reason"] + "."
                 + (" /correct regle <n> pour l'inscrire au tableau (après « oui »)."
                    if verdict["retained"] else ""))
    session.reply(lines, "correct", numbered=False)
