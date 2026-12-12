"""Travail sur un projet depuis ORCA : l'interface affiche et pilote, Potato garde l'état.

Une seule `PotatoSession` réelle par service, sur le projet choisi, dans le runtime
Potato habituel (équipe durable, Governor, qualifications, budgets et historique
de conversation inchangés). Elle tourne dans un fil à part :

- ce que la session affiche devient les messages de Potato ;
- la sortie des runs (texte non fiable) alimente le suivi du travail ;
- chaque question (oui/non) devient une décision explicite de l'interface, liée à
  l'empreinte exacte de la question en attente ; un « oui » tapé ne passe jamais ;
- une écriture vérifiée attend un « oui » d'application distinct (`hold_delivery`),
  après examen des fichiers, du diff, des tests et de la relecture indépendante.

Rouvrir le même projet reprend sa dernière session (historique, dernier run, fil).
"""

from __future__ import annotations

import queue
import subprocess
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from redaction import redact_sensitive

PROGRESS_LIMIT = 800
MESSAGE_LIMIT = 400
_EOF = object()
# Décisions qui engagent la lecture des sources et des appels réels : les deux accords
# de l'interface sont exigés, comme pour une analyse.
LAUNCH_KINDS = {"confirm_action", "confirm_explain", "confirm_read_allowance",
                "confirm_swarm_run", "confirm_orchestrate_run", "confirm_autonomous_run"}
BUTTONS = {"confirm_apply": ("Appliquer au projet", "Ne pas appliquer"),
           "confirm_commit": ("Commiter ces fichiers", "Ne pas commiter")}


class WorkError(ValueError):
    pass


def validate_project(value: Any, *, forbidden: tuple[Path, ...] = ()) -> Path:
    """Un dépôt Git existant, dans le dossier personnel, hors des journaux du service."""

    if not isinstance(value, str) or not value.strip() or "\0" in value or len(value) > 1024:
        raise WorkError("Indiquez le dossier du projet.")
    path = Path(value.strip()).expanduser()
    if not path.is_absolute():
        raise WorkError("Indiquez le chemin complet du projet (par exemple ~/projets/mon-site).")
    path = path.resolve()
    if not path.is_dir():
        raise WorkError("Ce dossier n’existe pas.")
    home = Path.home().resolve()
    if path == home or not path.is_relative_to(home):
        raise WorkError("Le projet doit se trouver dans votre dossier personnel.")
    for other in forbidden:
        other = Path(other).resolve()
        if path == other or path.is_relative_to(other) or other.is_relative_to(path):
            raise WorkError("Ce dossier contient les journaux privés du service.")
    try:
        top = subprocess.run(["git", "-C", str(path), "rev-parse", "--show-toplevel"],
                             capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise WorkError("Git est indisponible : le projet ne peut pas être ouvert.") from error
    if top.returncode or Path(top.stdout.strip()).resolve() != path:
        raise WorkError("Choisissez la racine d’un dépôt Git : Polvito écrit seulement "
                        "depuis un commit propre.")
    return path


def recent_projects(runtime_root: Path, limit: int = 8) -> list[str]:
    """Projets déjà ouverts dans une session Potato (les plus récents d'abord)."""

    import sqlite3

    database = Path(runtime_root) / "runtime.db"
    if not database.is_file():
        return []
    try:
        with sqlite3.connect(f"file:{database}?mode=ro", uri=True, timeout=2) as connection:
            rows = connection.execute(
                "SELECT workspace, MAX(updated_at) FROM potato_sessions "
                "GROUP BY workspace ORDER BY MAX(updated_at) DESC LIMIT ?", (limit * 3,)
            ).fetchall()
    except sqlite3.Error:
        return []
    return [row[0] for row in rows if Path(row[0]).is_dir()][:limit]


def _default_session(workspace: Path, runtime_root: Path, **hooks: Any) -> Any:
    from session import PotatoSession

    return PotatoSession(workspace, runtime_root, **hooks)


class ProjectWork:
    def __init__(self, runtime_root: Path | str, *,
                 session_factory: Callable[..., Any] = _default_session,
                 reviewer: Callable[[Path, str], Any] | None = None,
                 forbidden: tuple[Path, ...] = (), log: Callable[[str, Any], None] | None = None):
        self.runtime_root = Path(runtime_root).resolve()
        self.session_factory = session_factory
        self.reviewer = reviewer
        self.forbidden = forbidden
        self.log = log or (lambda kind, data: None)
        self.lock = threading.RLock()
        self.inbox: queue.Queue = queue.Queue()
        self.thread: threading.Thread | None = None
        self.session: Any = None
        self.current: str | None = None  # message de Potato en cours d'écriture
        self.state: dict[str, Any] = self._blank(None)

    @staticmethod
    def _blank(workspace: Path | None) -> dict[str, Any]:
        return {"workspace": str(workspace) if workspace else None,
                "project": workspace.name if workspace else None,
                "session_id": None, "messages": [], "progress": [], "busy": False,
                "pending": None, "review": None, "closed": workspace is None,
                "revision": 0, "started_at": None}

    # --- vue ------------------------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        import copy

        with self.lock:
            view = copy.deepcopy(self.state)
        view["recent"] = recent_projects(self.runtime_root)
        return view

    def _changed(self) -> None:
        self.state["revision"] += 1

    def _say(self, line: str, *, data: bool = False) -> None:
        with self.lock:
            messages = self.state["messages"]
            if self.current is None or not messages or messages[-1]["id"] != self.current:
                self.current = uuid4().hex
                messages.append({"id": self.current, "role": "assistant", "text": "",
                                 "data": ""})
                del messages[:-MESSAGE_LIMIT]
            key = "data" if data else "text"
            target = messages[-1]
            target[key] = (target[key] + "\n" if target[key] else "") + str(line)
            self._changed()

    def _progress(self, line: str) -> None:
        with self.lock:
            progress = self.state["progress"]
            progress.extend(str(line).split("\n"))
            del progress[:-PROGRESS_LIMIT]
            self._changed()

    # --- fil de la session --------------------------------------------------------------

    def _read(self, _prompt: str = "") -> str:
        """La session attend : l'état (question, examen) est publié, puis on bloque."""

        from session_channel import pending_token

        session = self.session
        pending = session.store.get(session.session.id).pending if session else None
        review = None
        if pending and pending.get("kind") == "confirm_apply" and self.reviewer:
            try:
                review = self.reviewer(session.database, pending["run_id"])
            except Exception:  # noqa: BLE001 — l'examen manque : la question reste posée
                self.log("review_error", traceback.format_exc())
        with self.lock:
            self.current = None
            self.state.update(busy=False, review=review, pending=None if not pending else {
                "kind": pending.get("kind"), "token": pending_token(pending),
                "question": getattr(session, "_asked", "") or "",
                "launch": pending.get("kind") in LAUNCH_KINDS,
                "buttons": list(BUTTONS.get(pending.get("kind"), ("Oui", "Non")))})
            self._changed()
        item = self.inbox.get()
        if item is _EOF:
            raise EOFError
        with self.lock:
            self.state.update(busy=True, pending=None, review=None)
            self._changed()
        return item

    def _run(self, workspace: Path) -> None:
        import potato
        import session_bridge

        try:
            with potato._command_runtime(str(self.runtime_root)):
                session = self.session_factory(
                    workspace, self.runtime_root, out=self._say, read=self._read,
                    pool_resolver=self._no_pool)
                session.hold_delivery = True
                session.data_out = lambda line: self._say(line, data=True)
                self.session = session
                with self.lock:
                    self.state["session_id"] = session.session.id
                    self._changed()
                session_bridge.set_relay(self._progress)
                try:
                    session.loop()
                finally:
                    session_bridge.set_relay(None)
                    session.store.close()
        except Exception:  # noqa: BLE001 — la conversation dit l'arrêt, le journal le détail
            self.log("work_error", traceback.format_exc())
            self._say("La session Polvito s’est arrêtée sur une erreur. Le détail est dans le "
                      "journal technique ; rouvrez le projet pour reprendre la conversation.")
        finally:
            with self.lock:
                self.state.update(busy=False, pending=None, review=None, closed=True)
                self._changed()

    @staticmethod
    def _no_pool() -> tuple[list[str], str]:
        raise RuntimeError("aucune équipe durable : définissez-la une fois dans un terminal "
                           "(potato team set …), puis rouvrez le projet")

    # --- actions de l'interface ---------------------------------------------------------

    def alive(self) -> bool:
        return bool(self.thread and self.thread.is_alive())

    def open(self, value: Any) -> dict[str, Any]:
        workspace = validate_project(value, forbidden=self.forbidden)
        with self.lock:
            if self.alive() and self.state["busy"]:
                raise WorkError("Polvito travaille encore : attendez la fin avant de changer "
                                "de projet.")
        self.close()
        with self.lock:
            self.inbox = queue.Queue()
            self.session, self.current = None, None
            self.state = self._blank(workspace)
            self.state.update(closed=False, busy=True, started_at=time.time())
            self.thread = threading.Thread(target=self._run, args=(workspace,), daemon=True)
            self.thread.start()
        self.log("work_opened", {"workspace": str(workspace)})
        return self.snapshot()

    def close(self, timeout: float = 15.0) -> None:
        thread = self.thread
        if thread and thread.is_alive():
            self.inbox.put(_EOF)
            thread.join(timeout)

    def _require_waiting(self) -> None:
        if not self.alive():
            raise WorkError("Choisissez d’abord un projet.")
        if self.state["busy"]:
            raise WorkError("Polvito travaille : attendez sa réponse.")

    def message(self, text: Any) -> dict[str, Any]:
        from session_intent import is_yes

        if not isinstance(text, str) or not text.strip() or len(text) > 8000:
            raise WorkError("Écrivez une demande de moins de 8 000 caractères.")
        with self.lock:
            self._require_waiting()
            pending = self.state["pending"]
            if pending and is_yes(text):
                # Un « oui » tapé n'approuve rien : la décision passe par ses boutons.
                raise WorkError("Pour approuver, utilisez les boutons de la question en "
                                "attente : un « oui » écrit n’est pas transmis.")
            self.state["messages"].append({"id": uuid4().hex, "role": "user",
                                           "text": text.strip(), "data": ""})
            self.state.update(busy=True, pending=None, review=None)
            self.current = None
            self._changed()
        self.log("work_message", redact_sensitive(text.strip()))
        self.inbox.put(text.strip())
        return self.snapshot()

    def answer(self, token: Any, approve: Any, consent: Any = False,
               paid: Any = False) -> dict[str, Any]:
        with self.lock:
            self._require_waiting()
            pending = self.state["pending"]
            if not pending or not isinstance(token, str) or token != pending["token"]:
                raise WorkError("Cette question n’est plus actuelle : relisez la dernière "
                                "réponse de Polvito.")
            if approve is True and pending["launch"] and (consent is not True or paid is not True):
                raise WorkError("Cochez les deux accords (lecture des sources et appels "
                                "réels) avant d’autoriser ce lancement.")
            if approve is not True and approve is not False:
                raise WorkError("Décision invalide.")
            word = "oui" if approve else "non"
            label = pending["buttons"][0 if approve else 1]
            self.state["messages"].append({"id": uuid4().hex, "role": "user",
                                           "text": f"{label} ({word})", "data": ""})
            self.state.update(busy=True, pending=None, review=None)
            self.current = None
            self._changed()
        self.log("work_decision", {"kind": pending["kind"], "approve": approve,
                                   "token": token})
        self.inbox.put(word)
        return self.snapshot()
