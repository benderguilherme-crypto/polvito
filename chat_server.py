"""Service conversationnel privé, exclusivement sur 127.0.0.1."""
from __future__ import annotations

import argparse
import hmac
import json
import os
import secrets
import subprocess
import sys
import tempfile
import threading
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from chat_engine import ChatError, Conversation
from chat_project import ProjectWork, WorkError
from chat_launch import launch_status, open_in_orca, wait_for_launch

ROOT = Path(__file__).resolve().parent
ASSETS = ROOT / "chat_ui"
MAX_BODY = 32768


class ChatServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, conversation, port=0, host="127.0.0.1", work=None):
        if host != "127.0.0.1":
            raise ValueError("Seule l’adresse 127.0.0.1 est autorisée.")
        self.conversation = conversation
        # Travail sur un projet (session Potato réelle) ; absent : mode non proposé.
        self.work = work
        self.access_token = secrets.token_urlsafe(32)
        self.cookie_token = secrets.token_urlsafe(32)
        self.cookie_name = "potato_" + secrets.token_hex(8)
        super().__init__((host, port), Handler)
        self.origin = f"http://127.0.0.1:{self.server_port}"

    @property
    def url(self):
        # Le fragment n’est jamais transmis dans une URL HTTP ni dans un Referer.
        return self.origin + "/#" + self.access_token


class Handler(BaseHTTPRequestHandler):
    server_version = "Potato"

    def setup(self):
        super().setup()
        self.connection.settimeout(5)

    def log_message(self, *args):
        pass

    def reply(self, code, data, kind="application/json; charset=utf-8", *, cookie=False):
        body = data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
        if cookie:
            self.send_header("Set-Cookie", f"{self.server.cookie_name}={self.server.cookie_token}; HttpOnly; SameSite=Strict; Path=/")
        if kind.startswith("application/x-ndjson"):
            self.send_header("Content-Disposition", 'attachment; filename="potato-journal.jsonl"')
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def authorized(self):
        try:
            cookies = SimpleCookie(self.headers.get("Cookie", ""))
            value = cookies.get(self.server.cookie_name)
            return value is not None and hmac.compare_digest(value.value, self.server.cookie_token)
        except Exception:
            return False

    def do_GET(self):
        self.handle_request("GET")

    def do_POST(self):
        self.handle_request("POST")

    def handle_request(self, method):
        if self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}":
            return self.reply(421, {"error": "Adresse non autorisée."})
        target = urlsplit(self.path)
        if target.scheme or target.netloc or target.query:
            return self.reply(400, {"error": "Adresse invalide."})
        route = target.path
        if method == "GET" and route in {"/", "/app.js", "/style.css"}:
            name, kind = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
                          "/style.css": ("style.css", "text/css")}[route]
            return self.reply(200, (ASSETS / name).read_bytes(), kind + "; charset=utf-8")
        data = {}
        if method == "POST":
            if self.headers.get("Origin") != self.server.origin:
                return self.reply(403, {"error": "Origine non autorisée."})
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                return self.reply(415, {"error": "Format de requête invalide."})
            try:
                size = int(self.headers.get("Content-Length", "-1"))
                if not 0 < size <= MAX_BODY or self.headers.get("Transfer-Encoding"):
                    return self.reply(413, {"error": "Message trop volumineux."})
                data = json.loads(self.rfile.read(size))
                if not isinstance(data, dict):
                    raise ValueError()
            except (ValueError, TimeoutError):
                return self.reply(400, {"error": "Message invalide."})
        if route == "/api/access" and method == "POST":
            token = data.get("token")
            if not isinstance(token, str) or not hmac.compare_digest(token, self.server.access_token):
                return self.reply(401, {"error": "Lien d’accès invalide. Rouvrez Polvito avec son lanceur."})
            return self.reply(200, {"ok": True}, cookie=True)
        if not self.authorized():
            return self.reply(401, {"error": "Accès privé. Ouvrez Polvito avec son lanceur local."})
        chat = self.server.conversation
        work = self.server.work

        def view(_ignored=None):
            # Toujours l'état complet : l'interface ne reçoit jamais une vue partielle.
            current = chat.snapshot()
            if work is not None:
                current["modes"] = [*current["modes"], "work"]
                current["work"] = work.snapshot()
            return current

        try:
            if method == "GET" and route == "/api/state":
                return self.reply(200, view())
            if work is not None and method == "POST" and route.startswith("/api/work/"):
                action = route.removeprefix("/api/work/")
                with chat.lock:
                    if chat.worker and chat.worker.is_alive():
                        raise ChatError("Une analyse est en cours : attendez sa fin.")
                if action == "open":
                    return self.reply(200, view(work.open(data.get("path"))))
                if action == "message":
                    return self.reply(200, view(work.message(data.get("text"))))
                if action == "answer":
                    return self.reply(200, view(work.answer(
                        data.get("token"), data.get("approve"), data.get("consent"),
                        data.get("paid"))))
                return self.reply(404, {"error": "Page introuvable."})
            if method == "GET" and route == "/api/log":
                log = chat.runtime / "chat-events.jsonl"
                return self.reply(200, log.read_bytes() if log.exists() else b"", "application/x-ndjson")
            if method == "POST" and route == "/api/message":
                return self.reply(200, chat.message(data.get("text"), data.get("models"), data.get("paths")))
            if method == "POST" and route == "/api/mode":
                return self.reply(200, chat.configure(data.get("mode")))
            if method == "POST" and route == "/api/connections":
                return self.reply(200, chat.refresh_connections())
            if method == "POST" and route == "/api/confirm":
                return self.reply(200, chat.confirm(data.get("plan_id"), data.get("consent"), data.get("paid")))
            if method == "POST" and route == "/api/stop":
                with chat.lock:
                    if chat.worker and chat.worker.is_alive():
                        raise ChatError("Attendez la fin de l’exécution avant d’arrêter le service.")
                    if work is not None and work.alive() and work.state["busy"]:
                        raise ChatError("Polvito travaille sur le projet : attendez sa réponse avant d’arrêter le service.")
                    if work is not None:
                        work.close()
                    self.reply(200, {"ok": True})
                    threading.Thread(target=self.server.shutdown, daemon=True).start()
                    return
            return self.reply(404, {"error": "Page introuvable."})
        except (ChatError, WorkError) as error:
            return self.reply(409, {"error": str(error)})
        except Exception:
            import traceback
            with chat.lock:
                chat.log("http_error", traceback.format_exc())
            return self.reply(500, {"error": "La demande n’a pas abouti. Consultez le journal séparé."})


def _review(database, run_id):
    from session_apply import review_package

    return review_package(database, run_id)


def main(arguments=None):
    parser = argparse.ArgumentParser(description="Conversation Polvito privée dans ORCA")
    parser.add_argument("--workspace", type=Path, default=ROOT)
    parser.add_argument("--runtime-root", type=Path)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--live", action="store_true", help="Activer les modèles réels ; confirmation supplémentaire dans l’interface")
    parser.add_argument("--open-orca", action="store_true")
    parser.add_argument("--background", action="store_true")
    parser.add_argument("--trial-policy", type=Path, help="Autorisation ponctuelle avec modèles, fichier et plafond figés")
    parser.add_argument("--validate-interruption", action="store_true", help="Validation locale uniquement : deux réponses simulées puis interruption")
    parser.add_argument("--recover-runtime", type=Path, help="Archives locales à restituer en lecture seule")
    parser.add_argument("--recover-run-id", help="Run archivé dont les rapports seront vérifiés")
    args = parser.parse_args(arguments)
    if args.validate_interruption and (args.live or args.trial_policy):
        parser.error("La validation d’interruption interdit les modèles réels et les essais payants.")
    if bool(args.recover_runtime) != bool(args.recover_run_id) or (args.recover_runtime and not args.validate_interruption):
        parser.error("La restitution exige un dossier, un identifiant de run et le mode de validation locale.")
    # Une nouvelle session privée par lancement ; aucune donnée dans le projet.
    os.umask(0o077)
    root = args.runtime_root or Path(tempfile.mkdtemp(prefix="potato-conversation-"))
    root = root.resolve()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if args.background:
        launch_status(root, "starting")
        command = [sys.executable, str(Path(__file__).resolve()), "--workspace", str(args.workspace),
                   "--runtime-root", str(root), "--port", str(args.port)]
        if args.live:
            command.append("--live")
        if args.validate_interruption:
            command.append("--validate-interruption")
        if args.recover_runtime:
            command.extend(["--recover-runtime", str(args.recover_runtime.resolve()), "--recover-run-id", args.recover_run_id])
        if args.trial_policy:
            command.extend(["--trial-policy", str(args.trial_policy.resolve())])
        if args.open_orca:
            command.append("--open-orca")
        with (root / "service.log").open("a") as log:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                       start_new_session=True, cwd=ROOT)
        print("Ouverture de Polvito dans ORCA…", flush=True)
        try:
            wait_for_launch(process, root)
        except (RuntimeError, OSError, ValueError) as error:
            print(f"Lancement incomplet : {error}\nJournal local : {root / 'service.log'}", file=sys.stderr)
            return 1
        print("Polvito est ouvert dans ORCA." if args.open_orca else "Le service Polvito est prêt.")
        return 0
    from chat_demo import create_project
    trial = None
    if args.trial_policy:
        if not args.live:
            parser.error("--trial-policy exige --live")
        from chat_trial import TrialPolicy
        trial = TrialPolicy(json.loads(args.trial_policy.read_text()), root / "runtime")
    workspace = args.workspace.resolve() if args.live else create_project(root)
    if args.validate_interruption:
        from chat_validation import validation_conversation
        conversation = validation_conversation(workspace, root / "runtime", args.recover_runtime, args.recover_run_id)
    else:
        conversation = Conversation(workspace, root / "runtime", demo=not args.live,
                                    live_workspace=args.workspace.resolve(), trial=trial)
    if args.live:
        conversation.refresh_connections()
    work = None
    if not args.validate_interruption and not args.trial_policy:
        # Runtime Potato habituel : équipe, Governor, budgets et sessions partagés.
        import potato

        work = ProjectWork(potato._runtime_root(None), forbidden=(root,),
                           log=lambda kind, data: conversation.log(kind, data),
                           reviewer=_review)
    server = ChatServer(conversation, args.port, work=work)
    (root / "ouvrir.txt").write_text(server.url + "\n", encoding="utf-8")
    (root / "service.pid").write_text(str(os.getpid()), encoding="ascii")
    print(f"Polvito est prêt sur {server.origin}. Lien privé : {root / 'ouvrir.txt'}", flush=True)
    if args.open_orca:
        def open_tab():
            # Le serveur écoute pendant qu’ORCA charge la page ; aucune attente circulaire.
            try:
                open_in_orca(server.url, args.workspace, root)
                launch_status(root, "ready")
                print("Polvito chargé ; espace et onglet activés dans ORCA.", flush=True)
            except Exception as error:
                detail = f"L’ouverture dans ORCA a échoué ({type(error).__name__}) : {error}"
                detail = detail.replace(server.url, server.origin + "/[accès privé]")
                launch_status(root, "error", detail)
                print(detail, flush=True)
        threading.Thread(target=open_tab, daemon=True).start()
    else:
        launch_status(root, "ready")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    sys.exit(main())
