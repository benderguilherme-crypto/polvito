"""Couche web mince et locale du Control Center. Aucun moteur, aucune décision.

Le serveur n'expose que des lectures et les trois actions déjà existantes. Il
n'ouvre aucune base, ne tient aucun état métier et n'exécute jamais une
commande libre : il traduit une requête HTTP en appel de read model, puis rend
soit du HTML, soit exactement le même JSON.

Par défaut il n'écoute que sur la boucle locale. Une exposition réseau n'est
pas implémentée dans cette V1 : elle est refusée, pas contournée.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import parse_qs, urlparse

import control
import control_html
import control_runs
import control_views

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787

# Le navigateur ne charge rien d'extérieur : tout le style et tout le script
# sont servis depuis cette page.
HEADERS = {
    "Content-Security-Policy":
        "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
        "form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


def is_loopback(host: str) -> bool:
    if host in {"localhost", ""}:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def require_local(host: str) -> None:
    """Un hôte non local est refusé : le mode distant n'existe pas en V1."""
    if not is_loopback(host):
        raise SystemExit(
            f"refus : {host} n'est pas une adresse locale. Le Control Center V1 "
            "n'implémente ni authentification ni exposition réseau ; seule la "
            "boucle locale est servie."
        )


LOCAL_NAMES = ("127.0.0.1", "localhost", "[::1]")
SECRET = Path("integrations") / "cockpit.secret"


def allowed_host(header: str | None, port: int) -> bool:
    """Contre le DNS rebinding : seul un nom local, avec le port servi, est accepté."""
    return (header or "").strip().lower() in {f"{name}:{port}" for name in LOCAL_NAMES}


def cockpit_secret(runtime_root: str | Path) -> bytes:
    """Secret du cockpit de ce runtime (0600), créé au premier service, jamais servi."""
    import os
    import secrets

    path = Path(runtime_root) / SECRET
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return path.read_bytes()
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(secrets.token_bytes(32))
    return path.read_bytes()


def identity_proof(secret: bytes, nonce: str, port: int, runtime_root: str | Path) -> str:
    """Preuve liée au port réellement servi et au runtime : un relais vers un autre
    port ne peut pas la réutiliser."""
    import hashlib
    import hmac

    message = f"{nonce}\n{int(port)}\n{Path(runtime_root).resolve()}".encode("utf-8")
    return hmac.new(secret, message, hashlib.sha256).hexdigest()


def _segments(path: str) -> list[str]:
    return [item for item in path.split("/") if item]


def route(reader: control.ControlReader, method: str, path: str,
          query: Mapping[str, list[str]], port: int = DEFAULT_PORT) -> tuple[int, str, Any]:
    """Une route rend (statut, sorte, charge). Rien n'est décidé ici."""
    parts = _segments(path)
    first = parts[0] if parts else ""

    def single(name: str, default: str = "") -> str:
        return (query.get(name) or [default])[0]

    if method == "POST":
        if len(parts) == 4 and parts[:2] == ["api", "missions"]:
            return 200, "json", control.act(reader, parts[2], parts[3])
        raise control.ControlError(f"no such action: {path}", status=404)

    if first == "api":
        rest = parts[1:]
        if rest == ["runtime"]:
            # La preuve d'identité permet à une intégration de ne jamais réutiliser
            # un autre programme qui tiendrait ce port.
            nonce = single("nonce")[:128]
            return 200, "json", {"runtime_root": str(reader.runtime_root), "proof": (
                identity_proof(cockpit_secret(reader.runtime_root), nonce, port,
                               reader.runtime_root) if nonce else None)}
        if rest == ["runs"]:
            return 200, "json", control_runs.build_runs(reader.runtime_root)
        if len(rest) == 2 and rest[0] == "runs":
            return 200, "json", control_runs.build_run(reader.runtime_root, rest[1])
        if rest == ["sessions"]:
            return 200, "json", control_runs.build_sessions(reader.runtime_root)
        if rest == ["dashboard"]:
            return 200, "json", control_views.build_dashboard(reader)
        if rest == ["missions"]:
            return 200, "json", control_views.build_missions(
                reader, single("state", "all"))
        if len(rest) == 2 and rest[0] == "missions":
            return 200, "json", control_views.build_mission(reader, rest[1])
        if rest == ["models"]:
            return 200, "json", control_views.build_models(reader)
        if rest == ["memory"]:
            return 200, "json", control_views.build_memory(
                reader, single("q"), single("kind"))
        if len(rest) == 2 and rest[0] == "memory":
            return 200, "json", reader.memory_entry(rest[1])
        raise control.ControlError(f"no such read model: {path}", status=404)

    if not parts:
        return 200, "html", control_html.dashboard(
            control_views.build_dashboard(reader))
    if parts == ["runs"]:
        return 200, "html", control_runs.runs_page(
            control_runs.build_runs(reader.runtime_root))
    if len(parts) == 2 and parts[0] == "runs":
        return 200, "html", control_runs.run_page(
            control_runs.build_run(reader.runtime_root, parts[1]))
    if parts == ["sessions"]:
        return 200, "html", control_runs.sessions_page(
            control_runs.build_sessions(reader.runtime_root))
    if parts == ["missions"]:
        return 200, "html", control_html.missions(
            control_views.build_missions(reader, single("state", "all")))
    if len(parts) == 2 and parts[0] == "missions":
        return 200, "html", control_html.mission(
            control_views.build_mission(reader, parts[1]))
    if parts == ["models"]:
        return 200, "html", control_html.models(control_views.build_models(reader))
    if parts == ["memory"]:
        return 200, "html", control_html.memory(
            control_views.build_memory(reader, single("q"), single("kind")),
            detail=(reader.memory_entry(single("id")) if single("id") else None),
        )
    raise control.ControlError(f"no such page: {path}", status=404)


def make_handler(reader: control.ControlReader) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "potato-control/1"
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: Any) -> None:  # pas de journal bavard
            return

        def _respond(self, status: int, kind: str, payload: Any) -> None:
            if kind == "json":
                body = json.dumps(payload, ensure_ascii=False,
                                  sort_keys=True, default=str).encode("utf-8")
                content = "application/json; charset=utf-8"
            else:
                body = str(payload).encode("utf-8")
                content = "text/html; charset=utf-8"
            self.send_response(status)
            self.send_header("Content-Type", content)
            self.send_header("Content-Length", str(len(body)))
            for name, value in HEADERS.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def _handle(self, method: str) -> None:
            parsed = urlparse(self.path)
            wants_json = parsed.path.startswith("/api/") or method == "POST"
            if not allowed_host(self.headers.get("Host"), self.server.server_port):
                self._respond(421, "json", {"error": "host not allowed", "status": 421})
                return
            try:
                status, kind, payload = route(
                    reader, method, parsed.path, parse_qs(parsed.query),
                    self.server.server_port)
            except control.ControlError as error:
                # Le message d'erreur ne cite que la route et la cause : il ne
                # peut donc transporter ni référence de compte ni secret.
                message = {"error": str(error), "status": error.status}
                self._respond(error.status, "json" if wants_json else "html",
                              message if wants_json
                              else control_html.error(error.status, str(error)))
                return
            except KeyError as error:
                self._respond(404, "json" if wants_json else "html",
                              {"error": f"not found: {error}", "status": 404}
                              if wants_json
                              else control_html.error(404, "not found"))
                return
            except Exception as error:
                # Le type de l'erreur suffit à diagnostiquer : une trace
                # d'exécution pourrait citer un chemin ou une valeur sensible.
                message = f"{type(error).__name__} while reading {parsed.path}"
                self._respond(500, "json" if wants_json else "html",
                              {"error": message, "status": 500} if wants_json
                              else control_html.error(500, message))
                return
            if method == "POST":
                self.send_response(303)
                self.send_header("Location", f"/missions/{payload['mission_id']}")
                self.send_header("Content-Length", "0")
                for name, value in HEADERS.items():
                    self.send_header(name, value)
                self.end_headers()
                return
            self._respond(status, kind, payload)

        def do_GET(self) -> None:
            self._handle("GET")

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            self._handle("POST")

    return Handler


def serve(runtime_root: str | Path, workspace: str | Path = ".", *,
          host: str = DEFAULT_HOST, port: int = DEFAULT_PORT,
          announce: Callable[[str], None] = print) -> None:
    require_local(host)
    reader = control.ControlReader(runtime_root, workspace)
    cockpit_secret(reader.runtime_root)
    server = ThreadingHTTPServer((host, port), make_handler(reader))
    announce(f"[potato] control center → http://{host}:{server.server_port}")
    announce(f"[potato] runtime-root={reader.runtime_root}")
    announce(f"[potato] workspace={reader.workspace} (memory validity is read "
             "against this repository)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        announce("\n[potato] control center stopped")
    finally:
        server.server_close()


def run_control_command(arguments: list[str]) -> None:
    """`potato control` : le cockpit local, sans exposition réseau par défaut."""
    import potato

    parser = argparse.ArgumentParser(prog="polvito control")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--runtime-root")
    parser.add_argument("--workspace", default=".")
    args = parser.parse_args(arguments)
    with potato._command_runtime(args.runtime_root):
        serve(potato._runtime_root(args.runtime_root), args.workspace,
              host=args.host, port=args.port)
