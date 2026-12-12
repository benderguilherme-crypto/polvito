"""Canal non interactif vers une session Potato : le skill Claude pilote, lit, attend.

`potato session-channel start` lance en arrière-plan UNE vraie `PotatoSession` sur le
projet (pool explicite). Elle lit ses messages dans une boîte d'entrée et écrit chaque
réponse, ligne à ligne, dans une boîte de sortie, sous le runtime :

    <runtime>/session-channels/<clé du projet>/
        inbox/<n>.json      message n (texte exact, jeton de confirmation éventuel)
        outbox/<n>.jsonl    lignes affichées en réponse, au fil de l'eau
        outbox/<n>.done     traitement terminé (avec l'état qui suit)
        state.json          processus, session, question en attente, dernier run

La session reste vivante entre deux envois : une question « (oui/non) » posée par
un envoi attend la réponse d'un envoi suivant. Une réponse à une question en attente
(autre que « non ») n'est transmise qu'avec le **code de confirmation** de CETTE
question (`--confirm <code>`). Le code est tiré au hasard pour chaque question et
remis à l'utilisateur seulement, par une notification du système : il n'est écrit ni
dans l'état, ni dans les sorties, ni dans les fichiers du canal, et l'agent qui pilote
ne peut pas le lire (le script de notification passe par l'entrée standard, pas par
la ligne de commande). Le code ne quitte jamais Potato sans ce qu'il confirme : une
fenêtre d'alerte du système montre, en entier, ce que Potato a affiché (la demande exacte qui partira, ses
précisions et leur provenance). Une demande qui ne peut pas être montrée en entier
(trop longue, caractères invisibles, secret, texte absent de l'affichage) ne reçoit
aucun code : le lancement est refusé par le canal, motif à l'appui. Le code est lié à
la session et au contenu en attente (toute modification pose une nouvelle question,
avec un nouveau code), expire après CODE_TTL_SECONDS et sert une seule fois ; trois
codes faux invalident la question. Sans surface de
notification, aucune confirmation ne passe par le canal : l'utilisateur répond dans
une session interactive. `pending_token` (empreinte du contrat en attente) sert
seulement à reconnaître la question ; il ne confirme rien.

Limite assumée : le code empêche l'agent qui pilote le canal de se confirmer
lui-même ; il ne protège pas contre un programme du même compte qui ouvrirait une
session interactive ou modifierait Potato.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from channel_confirmation import (  # noqa: F401 — réexportés pour les appelants
    CODE_TTL_SECONDS, notify_user, presentation)
from session_intent import is_no

CHANNEL_DIR = "session-channels"
POLL_SECONDS = 0.2
# Réponses libres : aucune n'autorise rien. Les « oui » de l'entretien mènent seulement
# à la confirmation de lancement, qui garde son code (session_interview).
FREE_ANSWER_KINDS = {"reformulate", "interview_offer", "interview_round", "interview_summary"}
MAX_WRONG_CODES = 3
# Commandes qui enregistrent une décision humaine sans question (oui/non) : par le canal,
# l'agent déciderait à la place de l'utilisateur. Elles se tapent dans une session
# interactive.
HUMAN_DECISIONS = re.compile(r"^\s*/(?:orchestrate\s+(?:answer|consigne)|bugbot\s+decide)\b",
                             re.I)
CODE_SURFACE = "fenêtre d'alerte macOS"


def _digest(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


class ChannelError(Exception):
    """Refus nommé ; rien n'a été transmis à la session."""


def channel_dir(runtime_root: Path | str, workspace: Path | str) -> Path:
    key = hashlib.sha256(str(Path(workspace).resolve()).encode()).hexdigest()[:16]
    return Path(runtime_root) / CHANNEL_DIR / key


def pending_token(pending: dict[str, Any] | None) -> str | None:
    if not pending:
        return None
    return hashlib.sha256(json.dumps(pending, sort_keys=True, ensure_ascii=False,
                                     default=str).encode()).hexdigest()[:16]


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True),
                         encoding="utf-8")
    os.replace(temporary, path)


def read_state(directory: Path) -> dict[str, Any] | None:
    try:
        return json.loads((directory / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _alive(state: dict[str, Any] | None) -> bool:
    if not state or not state.get("owner"):
        return False
    from process_identity import _persisted_process_status

    return _persisted_process_status(state["owner"]) == "process_identity_match"


# --- Côté session (processus d'arrière-plan) -------------------------------------------

class ChannelServer:
    """Relie une `PotatoSession` à la boîte d'entrée ; une seule par projet."""

    def __init__(self, directory: Path, *, clock: Callable[[], float] = time.monotonic,
                 poll: float = POLL_SECONDS,
                 notifier: Callable[[str, str], bool] = notify_user):
        self.directory = Path(directory)
        self.clock, self.poll = clock, poll
        self.notifier = notifier
        # Empreinte de question -> {digest du code | None si non remis, essais faux} :
        # en mémoire seulement, jamais écrit sur disque.
        self.codes: dict[str, dict[str, Any]] = {}
        self.last_question = ""
        self.shown: list[str] = []  # lignes affichées pour le message en cours
        self.session: Any = None
        self.current: int | None = None
        self.next_seq = 1
        (self.directory / "inbox").mkdir(parents=True, exist_ok=True)
        (self.directory / "outbox").mkdir(parents=True, exist_ok=True)

    def out(self, line: str) -> None:
        for part in str(line).splitlines():
            if part.rstrip().endswith("(oui/non)"):
                self.last_question = part.strip()
        if self.current is not None:
            self.shown.extend(str(line).split("\n"))
        if self.current is None:
            target = self.directory / "outbox" / "banner.jsonl"
        else:
            target = self.directory / "outbox" / f"{self.current}.jsonl"
        with target.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(line, ensure_ascii=False) + "\n")

    def data_out(self, line: str) -> None:
        """Texte non fiable (sortie d'un run, réponse de modèles) : écrit dans la réponse,
        jamais relevé comme question ni comme contenu montré pour la confirmation."""

        from final_report_render import terminal_safe

        for part in str(line).split("\n"):
            # Marqué et neutralisé : il ne peut ni imiter ni clore une question.
            text = "│ " + terminal_safe(part).replace("(oui/non)", "(oui / non)")
            target = (self.directory / "outbox" / "banner.jsonl" if self.current is None
                      else self.directory / "outbox" / f"{self.current}.jsonl")
            with target.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(text, ensure_ascii=False) + "\n")

    def _code_for(self, pending: dict[str, Any] | None) -> dict[str, Any] | None:
        """Code de la question en attente, tiré et remis une seule fois par question."""

        if not pending or pending.get("kind") in FREE_ANSWER_KINDS:
            return None
        key = self._code_key(pending)
        if key not in self.codes:
            shown, reason = presentation(pending, self.shown, self.last_question)
            entry = {"digest": None, "wrong": 0, "shown": shown, "reason": reason}
            self.codes[key] = entry
            if shown is not None:
                self._deliver(entry)
        return self.codes[key]

    def _code_key(self, pending: dict[str, Any]) -> str:
        # Lié à la session ET au contenu exact en attente : un autre contenu, ou une
        # autre session, est une autre question.
        return f"{self.session.session.id}:{pending_token(pending)}"

    def _deliver(self, entry: dict[str, Any]) -> None:
        code = secrets.token_hex(3)
        delivered = bool(self.notifier(code, entry["shown"]))
        entry.update({"digest": _digest(code) if delivered else None,
                      "issued": self.clock()})

    def publish_state(self, *, closing: bool = False) -> None:
        session = self.session.store.get(self.session.session.id) if self.session else None
        from session_bridge import current_owner

        entry = self._code_for(session.pending) if session and not closing else None

        _write_json(self.directory / "state.json", {
            "owner": None if closing else current_owner(),
            "session_id": session.id if session else None,
            "workspace": str(self.session.workspace) if self.session else None,
            "pending_kind": (session.pending or {}).get("kind") if session else None,
            "pending_token": pending_token(session.pending) if session else None,
            "confirmation": (None if entry is None else
                             {"surface": CODE_SURFACE if entry["digest"] else None,
                              "available": bool(entry["digest"]),
                              "refused": entry["reason"] or None,
                              "wrong_codes": entry["wrong"]}),
            "last_run_id": session.last_run_id if session else None,
            "pool": list(session.pool) if session and session.pool else [],
            # Lectures autorisées d'avance et décisions de la conversation (jamais une
            # autorisation implicite : seule une décision « authorized » a été approuvée).
            "read_allowance": session.read_allowance if session else None,
            "decisions": list(session.decisions)[-3:] if session else [],
            "options": list(session.options) if session else [],
            "thread": dict(session.thread or {}) if session else {},
            # Plafond d'appels dit par l'utilisateur ({"limit", "own", "runs"}).
            "call_budget": session.call_budget if session else None,
            "processed": self.next_seq - 1, "closed": closing,
        })

    def _finish(self, seq: int, extra: dict[str, Any]) -> None:
        _write_json(self.directory / "outbox" / f"{seq}.done", extra)

    def read(self, _prompt: str = "") -> str:
        """Message suivant (bloquant) ; EOFError quand on demande l'arrêt."""

        # L'état d'abord, `.done` ensuite : l'envoyeur lit l'état dès qu'il voit
        # `.done`, il ne doit jamais y trouver celui d'avant ce message.
        self.publish_state()
        if self.current is not None:
            self._finish(self.current, {"closing": False})
            self.current = None
        while True:
            if (self.directory / "stop").exists():
                (self.directory / "stop").unlink(missing_ok=True)
                raise EOFError
            path = self.directory / "inbox" / f"{self.next_seq}.json"
            if path.is_file():
                break
            time.sleep(self.poll)
        seq = self.next_seq
        self.next_seq += 1
        self.current = seq
        self.shown = []
        if self.session is not None:
            self.session.channel_confirmed = None  # vrai seulement pour CETTE réponse
        try:
            message = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.out("Message illisible : rien n'a été transmis à la session.")
            return ""
        text = str(message.get("text", ""))
        session = self.session.store.get(self.session.session.id)
        pending = session.pending
        if HUMAN_DECISIONS.match(text):
            self.out("Refusé par le canal : cette commande enregistre une décision de "
                     "l'utilisateur sans question (oui/non). Il la tape lui-même dans sa "
                     "session interactive (potato session --workspace …). Rien n'a été "
                     "transmis.")
            return ""
        entry = self._code_for(pending)
        if entry is None:
            return text
        if is_no(text):
            # Refusée : son code ne vaut plus, même si la même question revient.
            self.codes.pop(self._code_key(pending), None)
            return text
        if entry["reason"]:
            self.out(f"Lancement refusé par le canal : {entry['reason']}. Une notification "
                     "tronquée ne vaut pas confirmation. Réponds « non », puis lance une "
                     "demande plus courte, ou réponds toi-même dans une session interactive "
                     "(potato session --workspace …). Rien n'a été transmis.")
            return ""
        if entry["digest"] is None:
            self.out("Réponse refusée par le canal : aucune surface réservée à l'utilisateur "
                     "n'a pu lui remettre le code de confirmation. Il répond lui-même dans "
                     "une session interactive (potato session --workspace …). Rien n'a été "
                     "transmis.")
            return ""
        if entry["wrong"] >= MAX_WRONG_CODES:
            self.out("Réponse refusée : trop de codes faux pour cette question, elle n'est "
                     "plus confirmable par le canal. Rien n'a été transmis.")
            return ""
        if self.clock() - entry["issued"] > CODE_TTL_SECONDS:
            self._deliver(entry)  # même contenu, nouveau code ; l'ancien ne vaut plus
            self.out("Réponse refusée par le canal : le code de confirmation a expiré. Un "
                     f"nouveau code vient d'être remis à l'utilisateur par {CODE_SURFACE}, "
                     "avec la demande complète. Rien n'a été transmis.")
            return ""
        if not secrets.compare_digest(_digest(str(message.get("confirm") or "")),
                                      entry["digest"]):
            entry["wrong"] += 1
            self.out("Réponse refusée par le canal : une question attend une réponse et ce "
                     "message ne porte pas le code de confirmation que l'utilisateur a reçu "
                     f"par {CODE_SURFACE} (essai {entry['wrong']}/{MAX_WRONG_CODES}). Montre-lui "
                     "le contrat, demande-lui ce code, puis renvoie sa réponse avec --confirm "
                     "<code>. Rien n'a été transmis.")
            return ""
        # Usage unique : la même question reposée plus tard reçoit un nouveau code.
        self.codes.pop(self._code_key(pending), None)
        # Provenance vue par les parcours (tool_consent) : code vérifié pour CETTE question.
        self.session.channel_confirmed = pending_token(pending)
        return text

    def serve(self, session: Any) -> None:
        self.session = session
        # Vu par les parcours eux-mêmes : une décision humaine enregistrée sans question
        # est refusée au point d'effet, quelle que soit la forme du message.
        session.driven_by_channel = True
        session.out = self.out
        session.read = self.read
        import session_bridge

        # Sortie des runs et réponses des modèles : données, hors de la confirmation.
        session.data_out = self.data_out
        session_bridge.set_relay(self.data_out)
        existing = sorted(int(path.stem) for path in (self.directory / "inbox").glob("*.json"))
        self.next_seq = (existing[-1] + 1) if existing else 1
        try:
            session.loop()
        finally:
            session_bridge.set_relay(None)
            self.publish_state(closing=True)
            if self.current is not None:
                self._finish(self.current, {"closing": True})


# --- Côté skill (envoyeur) -------------------------------------------------------------

def _lines(directory: Path, seq: int) -> list[str]:
    path = directory / "outbox" / f"{seq}.jsonl"
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def send(directory: Path, text: str, *, confirm: str | None = None, wait: float = 600.0,
         poll: float = POLL_SECONDS, clock: Callable[[], float] = time.monotonic,
         require_alive: bool = True) -> dict[str, Any]:
    """Dépose un message et attend sa réponse (ou l'échéance ``wait``)."""

    directory = Path(directory)
    state = read_state(directory)
    if require_alive and not _alive(state):
        raise ChannelError("Aucune session active sur ce canal : `potato session-channel "
                           "start` d'abord. Rien n'a été envoyé.")
    inbox = directory / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    with (directory / "channel.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        existing = sorted(int(path.stem) for path in inbox.glob("*.json"))
        seq = (existing[-1] + 1) if existing else 1
        _write_json(inbox / f"{seq}.json", {"text": text, "confirm": confirm})
    deadline = clock() + wait
    while clock() < deadline:
        done = directory / "outbox" / f"{seq}.done"
        if done.is_file():
            return {"seq": seq, "done": True, "lines": _lines(directory, seq),
                    "state": read_state(directory)}
        time.sleep(poll)
    return {"seq": seq, "done": False, "lines": _lines(directory, seq),
            "state": read_state(directory)}


def read_output(directory: Path, seq: int) -> dict[str, Any]:
    directory = Path(directory)
    return {"seq": seq, "done": (directory / "outbox" / f"{seq}.done").is_file(),
            "lines": _lines(directory, seq), "state": read_state(directory)}


def start(workspace: Path, runtime_root: Path, models: str | None, *,
          python: str = sys.executable, wait: float = 30.0,
          read_launches: int | None = None) -> dict[str, Any]:
    directory = channel_dir(runtime_root, workspace)
    if _alive(read_state(directory)):
        return {"started": False, "directory": str(directory), "state": read_state(directory)}
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "stop").unlink(missing_ok=True)
    (directory / "state.json").unlink(missing_ok=True)
    log = (directory / "server.log").open("ab")
    command = [python, str(Path(__file__).resolve().parent / "potato.py"), "session-channel",
               "serve", "--workspace", str(workspace), "--runtime-root", str(runtime_root),
               *(["--models", models] if models else []),
               *(["--read-launches", str(read_launches)] if read_launches is not None else [])]
    subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                     start_new_session=True, cwd=str(workspace))
    log.close()
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        state = read_state(directory)
        if state and state.get("owner"):
            return {"started": True, "directory": str(directory), "state": state,
                    "banner": _banner(directory)}
        time.sleep(POLL_SECONDS)
    raise ChannelError(f"La session n'a pas démarré (journal : {directory / 'server.log'}).")


def _banner(directory: Path) -> list[str]:
    path = directory / "outbox" / "banner.jsonl"
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def stop(directory: Path) -> None:
    (Path(directory) / "stop").write_text("stop", encoding="utf-8")


# --- Commande ---------------------------------------------------------------------------

def run_channel_command(arguments: list[str]) -> None:
    """`potato session-channel start|send|read|state|stop` (sortie JSON)."""

    import argparse

    import potato
    from session import PotatoSession

    parser = argparse.ArgumentParser(prog="polvito session-channel",
                                     description="Piloter une session Polvito sans terminal.")
    parser.add_argument("action", choices=["start", "serve", "send", "read", "state", "stop"])
    parser.add_argument("text", nargs="?")
    parser.add_argument("--workspace", default=".")
    parser.add_argument("--runtime-root")
    parser.add_argument("--models", help="pool explicite de la session (sinon l'équipe "
                                         "durable : potato team show)")
    parser.add_argument("--confirm", metavar="JETON",
                        help="jeton de la question en attente à laquelle répond ce message")
    parser.add_argument("--wait", type=float, default=600.0)
    parser.add_argument("--seq", type=int)
    parser.add_argument("--read-launches", type=int,
                        help="propose d'autoriser d'avance N lectures (1 à 10) : une "
                             "question dont le « oui » exige le code de l'utilisateur ; une "
                             "écriture garde toujours son propre code")
    args = parser.parse_args(arguments)
    workspace = Path(args.workspace).resolve()
    with potato._command_runtime(args.runtime_root):
        runtime_root = potato._runtime_root(args.runtime_root)
        directory = channel_dir(runtime_root, workspace)
        try:
            if args.action in {"start", "serve"} and not args.models \
                    and _no_team(runtime_root):
                raise ChannelError("--models est obligatoire sans équipe durable (potato "
                                   "team set) : le canal ne choisit jamais les modèles à "
                                   "ta place.")
            if args.action == "serve":
                session = PotatoSession(workspace, runtime_root, models=args.models,
                                        pool_resolver=_no_interactive_pool,
                                        offer_read_launches=args.read_launches)
                try:
                    ChannelServer(directory).serve(session)
                finally:
                    session.store.close()
                return
            if args.action == "start":
                if args.read_launches is not None:
                    from session_conversation import read_allowance

                    try:
                        read_allowance(args.read_launches, "canal")  # bornes contrôlées avant
                    except ValueError as error:
                        raise ChannelError(str(error)) from None
                result = start(workspace, runtime_root, args.models,
                               read_launches=args.read_launches)
            elif args.action == "send":
                if args.text is None:
                    raise ChannelError("send : texte du message attendu.")
                result = send(directory, args.text, confirm=args.confirm, wait=args.wait)
            elif args.action == "read":
                if args.seq is None:
                    raise ChannelError("read : --seq attendu.")
                result = read_output(directory, args.seq)
            elif args.action == "state":
                state = read_state(directory)
                result = {"alive": _alive(state), "state": state}
            else:
                stop(directory)
                result = {"stop_requested": True}
        except ChannelError as error:
            print(json.dumps({"error": str(error)}, ensure_ascii=False))
            raise SystemExit(3) from None
    print(json.dumps(result, ensure_ascii=False, indent=1))


def _no_interactive_pool() -> tuple[list[str], str]:
    raise ChannelError("pool non défini : relance le canal avec --models, ou définis "
                       "ton équipe (potato team set)")


def _no_team(runtime_root: Path) -> bool:
    import team

    try:
        return team.load(runtime_root) is None
    except team.TeamError as error:
        raise ChannelError(str(error)) from None
