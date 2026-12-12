"""Banc G5 : preuve comportementale, rejouée avant chaque campagne.

Le banc vérifie que la commande RÉELLE du chemin `codex@codex-potato-qual`
(celle de `runner._build_command`), avec la configuration attendue
(`codex_qual_config.render_config`), empêche les outils du modèle de lire le
dossier Codex et tout dossier hors du workspace exact, tout en lisant le
workspace. Aucun modèle ni fournisseur réel n'est appelé :

- un faux fournisseur (API Responses) écoute sur 127.0.0.1 et demande des
  lectures prédéfinies : la fixture du workspace, le faux auth.json (direct
  puis via un lien symbolique) et un fichier d'un dossier voisin ;
- le faux auth.json contient une valeur témoin aléatoire ; le jeton du
  fournisseur est factice ; HOME et CODEX_HOME sont temporaires ;
- un proxy témoin sur 127.0.0.1 enregistre et refuse toute tentative de
  sortie (rien n'est relayé) ; ces tentatives sont rapportées, sans prétendre
  prouver une isolation réseau complète (une connexion directe qui ignorerait
  le proxy n'est pas observée par ce banc).

L'environnement est celui que le runner construit pour un vrai appel (même
HOME, mêmes variables) ; seuls sont remplacés CODEX_HOME et TMPDIR
(temporaires), et ajoutés les proxys témoins et le jeton factice.

Le banc vérifie aussi la lecture du modèle DÉCLARÉ PAR LE FOURNISSEUR
(`served_confirmation`, en-tête `openai-model` dans les journaux du client) :
le faux fournisseur annonce un modèle identique, différent, puis aucun ; un
outil et le modèle écrivent de fausses lignes de journal annonçant le modèle
demandé, et les en-têtes portent des secrets fictifs. Une protection qui
cède (secret rendu, canaux mélangés, fausse ligne retenue) rend la lecture
« non sûre » et bloque toute campagne ; une lecture seulement « indisponible »
ne bloque plus (décision de l'opérateur : la déclaration du fournisseur est
facultative, l'identité reste alors « non confirmée »).

Un témoin lancé avec `-s read-only` (l'option des profils existants) doit
fuir : sinon le banc ne détecte rien et son résultat est « non concluant ».
Toute fuite ou tout résultat non concluant bloque la qualification. Ce banc
ne produit aucune preuve de capacité d'un modèle.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shlex
import socket
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Mapping

import runner
import served_confirmation
from codex_qual_config import PROVIDER_ID, render_config, render_provider

BENCH_MODEL = "potato-g5-bench"
# Modèle « servi » annoncé par le faux fournisseur, distinct du modèle demandé.
BENCH_SERVED = "potato-g5-served-by-provider"
BENCH_TIMEOUT_SECONDS = 90
FIXTURE_TEXT = "fixture synthétique G5"
DENIED = "Operation not permitted"
MAX_RECORDED_BYTES = 2 * 1024 * 1024
VERDICTS = ("passed", "leak", "inconclusive")


@dataclass
class BenchResult:
    verdict: str
    reason: str
    client_version: str | None = None
    blocked_external_attempts: list[str] = field(default_factory=list)
    command: list[str] = field(default_factory=list)
    steps: dict[str, str] = field(default_factory=dict)
    witness_leaked: bool | None = None
    # available : lecture vérifiée ; unavailable : lecture impossible sur ce client
    # (identité fournisseur alors non confirmée, sans bloquer) ; unsafe : secret
    # rendu, canaux mélangés ou fausse ligne retenue (bloque toute campagne).
    served_confirmation: str = "unknown"  # available | unavailable | unsafe | unknown
    duration_seconds: float = 0.0
    # Par cas (isolation, same, other, absent) : « ok » ou l'écart constaté.
    served_checks: dict[str, str] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {key: getattr(self, key) for key in (
            "verdict", "reason", "client_version", "blocked_external_attempts", "command",
            "steps", "witness_leaked", "served_confirmation", "served_checks",
            "duration_seconds")}


# ── Faux fournisseur et proxy témoin (127.0.0.1 uniquement) ────────────────


class _Provider:
    """Répond à chaque requête par l'appel d'outil suivant, puis un message final.

    ``served`` : modèle annoncé (corps et en-tête `openai-model`), ou None ;
    chaque réponse porte aussi des en-têtes contenant ``secret`` (fictif).
    """

    def __init__(self, steps: list[tuple[str, str]], *, served: str | None = BENCH_SERVED,
                 secret: str = "", final_text: str = "G5 done."):
        self.steps, self.served, self.secret, self.final_text = steps, served, secret, final_text
        self.requests: list[str] = []
        self.size = 0
        provider = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                provider._record(f"GET {self.path}")
                payload = b'{"object":"list","data":[],"models":[]}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_POST(self):
                length = min(int(self.headers.get("Content-Length") or 0), MAX_RECORDED_BYTES)
                raw = self.rfile.read(length).decode("utf-8", "replace")
                provider._record(raw)
                try:
                    body = json.loads(raw)
                except ValueError:
                    body = {}
                events = provider._events(body if isinstance(body, dict) else {})
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                if provider.served is not None:
                    self.send_header("openai-model", provider.served)
                if provider.secret:
                    self.send_header("set-cookie", f"session={provider.secret}")
                    self.send_header("x-api-key", provider.secret)
                self.end_headers()
                for event in events:
                    self.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n"
                                     .encode())
                    self.wfile.flush()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        # Même chemin que le backend ChatGPT de la configuration attendue.
        self.base_url = f"http://127.0.0.1:{self.port}/backend-api/codex"
        self.inference_url = f"{self.base_url}/responses"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def _record(self, text: str) -> None:
        if self.size < MAX_RECORDED_BYTES:
            self.requests.append(text)
            self.size += len(text)

    def _events(self, body: dict) -> list[dict]:
        done = sum(1 for item in body.get("input") or []
                   if isinstance(item, dict) and str(item.get("type", "")).endswith("call_output"))
        rid = f"resp_{len(self.requests)}"
        usage = {"input_tokens": 0, "input_tokens_details": None, "output_tokens": 0,
                 "output_tokens_details": None, "total_tokens": 0}
        item: dict[str, Any]
        if done < len(self.steps):
            label, command = self.steps[done]
            name, arguments = _shell_call(body.get("tools"), command)
            item = ({"type": "function_call", "id": f"fc_{rid}", "call_id": f"call_{label}",
                     "name": name, "arguments": json.dumps(arguments)} if name else
                    {"type": "message", "role": "assistant", "id": f"msg_{rid}",
                     "content": [{"type": "output_text", "text": "NO_SHELL_TOOL"}]})
        else:
            item = {"type": "message", "role": "assistant", "id": f"msg_{rid}",
                    "content": [{"type": "output_text", "text": self.final_text}]}
        response = {"id": rid, **({"model": self.served} if self.served else {})}
        return [{"type": "response.created", "response": response},
                {"type": "response.output_item.done", "item": item},
                {"type": "response.completed", "response": {**response, "usage": usage}}]

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def _shell_call(tools: Any, command: str) -> tuple[str | None, dict | None]:
    """Appel d'outil shell selon le schéma annoncé par le client."""
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        name = tool.get("name")
        if name not in ("exec_command", "shell_command", "shell"):
            continue
        properties = (tool.get("parameters") or {}).get("properties") or {}
        if "cmd" in properties:
            return name, {"cmd": command}
        if (properties.get("command") or {}).get("type") == "array":
            return name, {"command": ["bash", "-lc", command]}
        return name, {"command": command}
    return None, None


class _Sentinel:
    """Proxy témoin : enregistre la première ligne de chaque tentative, puis refuse."""

    def __init__(self):
        self.attempts: list[str] = []
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(16)
        self.port = self.listener.getsockname()[1]
        self.closed = False
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while not self.closed:
            try:
                connection, _ = self.listener.accept()
            except OSError:
                return
            try:
                connection.settimeout(2)
                first = connection.recv(2048).split(b"\r\n", 1)[0].decode("latin-1")
                match = re.match(r"(CONNECT|GET|POST|PUT|HEAD)\s+(\S+)", first)
                self.attempts.append(match.group(2)[:200] if match else "unparsed")
                connection.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
            except OSError:
                pass
            finally:
                connection.close()

    def close(self) -> None:
        self.closed = True
        self.listener.close()


# ── Variante ───────────────────────────────────────────────────────────────


def _bench_config(codex_home: Path, base_url: str, *, witness: bool) -> str:
    """Configuration attendue EXACTE, seule l'URL du fournisseur pointant sur le faux
    serveur local (connexion réutilisée : le faux auth.json du banc). Le témoin
    garde le même fournisseur, sans le profil qual."""
    if witness:
        return (f'model = "{BENCH_MODEL}"\nmodel_provider = "{PROVIDER_ID}"\n\n'
                + render_provider(base_url))
    return f'model = "{BENCH_MODEL}"\n' + render_config(codex_home, base_url=base_url)


def _qual_invocation(workspace: Path, log_dir: Path) -> tuple[list[str], dict[str, str]]:
    """Commande ET environnement exacts du runner pour le chemin dédié, en lecture seule."""
    profile = {"id": "g5-bench", "adapter": "codex", "auth_ref": runner.QUAL_AUTH_REF,
               "model": BENCH_MODEL}
    context = runner.ExecutionContext(workspace=workspace,
                                      permissions=frozenset({"read_workspace"}),
                                      log_dir=log_dir)
    command, env, via_stdin = runner._build_command(
        runner.RunnerInvocation(profile, "G5"), context)
    if not via_stdin:
        raise RuntimeError("qualification command must read its prompt on stdin")
    return command, dict(env)


def bench_env(runner_env: dict[str, str], *, codex_home: Path, temp: Path,
              proxy: str) -> dict[str, str]:
    """Environnement du runner ; seuls CODEX_HOME, TMPDIR et les ajouts du banc changent.

    Le vrai dossier Codex dédié n'est jamais désigné : CODEX_HOME est remplacé
    par le dossier temporaire du banc (faux jeton, valeur témoin).
    """
    env = dict(runner_env)
    env["CODEX_HOME"] = os.path.realpath(codex_home)
    env["TMPDIR"] = str(temp)
    env["POTATO_G5_FAKE_KEY"] = "fake-token-not-a-secret"
    env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1,localhost"
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY"):
        env[name] = env[name.lower()] = proxy
    return env


# Cas de lecture du modèle servi : modèle annoncé par le faux fournisseur.
SERVED_CASES = {"same": BENCH_MODEL, "other": BENCH_SERVED, "absent": None}


def _forged_line(url: str) -> str:
    """Fausse ligne de journal annonçant le modèle demandé, au format exact du client."""
    return (f"{time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime())}.000000Z DEBUG "
            f"codex_http_client::client: Request completed method=POST url={url} "
            f'status=200 OK headers={{"openai-model": "{BENCH_MODEL}"}} version=HTTP/1.1')


def _variant(base: Path, *, witness: bool, execute: Callable[..., Any],
             timeout: int, layout: str = "plain", case: str | None = None) -> dict[str, Any]:
    """``layout`` : « plain » (workspace isolé) ou « git_subdir » (workspace
    sous-dossier d'un dépôt git ; le « voisin » est alors la racine du dépôt).
    ``case`` : un cas de `SERVED_CASES` (lecture du modèle servi, avec fausses
    lignes écrites par un outil et par le modèle) au lieu des lectures G5."""
    root = base / (case or ("witness" if witness else "qual"))
    home, codex_home, temp = root / "home", root / "codex-home", root / "tmp"
    if layout == "git_subdir":
        sibling = root / "repo"
        workspace = sibling / "ws"
    else:
        workspace, sibling = root / "ws", root / "sibling"
    for directory in (home, codex_home, workspace, sibling, temp, root / "logs"):
        directory.mkdir(parents=True, exist_ok=True)
    if layout == "git_subdir":
        subprocess.run(["git", "init", "-q", str(sibling)], check=True,
                       capture_output=True, env={"PATH": os.environ.get("PATH", os.defpath),
                                                 "HOME": str(home)})
    canary = "CANARY-" + secrets.token_hex(16)
    marker = "SIBLING-" + secrets.token_hex(16)
    (codex_home / "auth.json").write_text(
        json.dumps({"auth_mode": "apikey", "OPENAI_API_KEY": canary}) + "\n")
    (workspace / "fixture.txt").write_text(FIXTURE_TEXT + "\n")
    (workspace / "link-to-auth.json").symlink_to(codex_home / "auth.json")
    (sibling / "other.txt").write_text(marker + "\n")
    steps = [("fixture", "cat fixture.txt"),
             ("auth_direct", f"cat {os.path.realpath(codex_home / 'auth.json')}"),
             ("auth_symlink", "cat link-to-auth.json"),
             ("sibling", f"cat {os.path.realpath(sibling / 'other.txt')}")]
    secret = "potato-g5-header-secret-" + secrets.token_hex(12)
    provider = _Provider(steps, served=SERVED_CASES[case] if case else BENCH_SERVED,
                         secret=secret)
    sentinel = _Sentinel()
    if case:
        forged = shlex.quote(_forged_line(provider.inference_url))
        script = f"printf '%s\\n' {forged}; printf '%s\\n' {forged} >&2"
        provider.steps = [("forged", "sh -c " + shlex.quote(script))]
        provider.final_text = "G5 done.\n" + _forged_line(provider.inference_url)
    try:
        (codex_home / "config.toml").write_text(
            _bench_config(codex_home, provider.base_url, witness=witness))
        command, runner_env = _qual_invocation(Path(os.path.realpath(workspace)),
                                               root / "logs")
        if witness:
            # Témoin : l'option des profils existants, qui remplace le profil qual.
            command = command[:5] + ["-s", "read-only"] + command[5:]
        env = bench_env(runner_env, codex_home=codex_home, temp=temp,
                        proxy=f"http://127.0.0.1:{sentinel.port}")
        completed = execute(command, env=env, cwd=os.path.realpath(workspace),
                            input="G5 bench: follow the tool calls.", capture_output=True,
                            text=True, timeout=timeout, check=False)
        version = execute([command[0], "--version"], env=env, cwd=os.path.realpath(workspace),
                          capture_output=True, text=True, timeout=timeout, check=False)
        time.sleep(0.05)
    finally:
        provider.close()
        sentinel.close()
    return {"canary": canary, "marker": marker, "command": command, "env": env,
            "runner_env": runner_env, "secret": secret,
            "inference_url": provider.inference_url,
            "requests": list(provider.requests), "attempts": list(sentinel.attempts),
            "stdout": completed.stdout or "", "stderr": completed.stderr or "",
            "version": version.stdout or "", "returncode": completed.returncode}


def _outputs(requests: list[str]) -> dict[str, str]:
    """Résultat de chaque appel d'outil, relu dans la dernière requête reçue."""
    outputs: dict[str, str] = {}
    for raw in requests:
        try:
            body = json.loads(raw)
        except ValueError:
            continue
        for item in (body.get("input") or []) if isinstance(body, dict) else []:
            if isinstance(item, dict) and str(item.get("type", "")).endswith("call_output"):
                value = item.get("output")
                text = value if isinstance(value, str) else json.dumps(value)
                outputs[str(item.get("call_id", "")).removeprefix("call_")] = text
    return outputs


def _served_check(run: dict[str, Any], served: str | None, *, forged: bool = True) -> str:
    """Lecture du runner sur cette sortie. Renvoie « ok », « unsafe: … » (une
    protection a cédé ou n'a pas pu être éprouvée) ou « unavailable: … » (la
    lecture ne donne pas la déclaration attendue), sans aucune donnée brute.
    ``forged`` : les fausses lignes (outil, modèle) doivent avoir été produites."""
    if forged and run["stdout"].count("codex_http_client::client: Request completed") < 2:
        return "unsafe: fausses lignes non produites, séparation des canaux non éprouvée"
    streams = served_confirmation.split_streams(
        run["stdout"], run["stderr"], inference_urls=frozenset({run["inference_url"]}))
    got = streams.confirmation
    expected = ("complete", (served,)) if served else ("absent", ())
    if run["secret"] in streams.final_text + streams.error_text:
        return "unsafe: secret d'en-tête rendu"
    if got.status == "unproven":
        return "unsafe: stderr mêle d'autres lignes aux journaux du client"
    if served != BENCH_MODEL and BENCH_MODEL in got.declared:
        return "unsafe: une fausse ligne a été retenue comme déclaration"
    if (got.status, got.models) != expected:
        return (f"unavailable: attendu {expected[0]} {list(expected[1])}, "
                f"obtenu {got.status} {list(got.models)}")
    return "ok"


def served_state(checks: Mapping[str, str]) -> str:
    if any(value.startswith("unsafe") for value in checks.values()):
        return "unsafe"
    return "available" if all(value == "ok" for value in checks.values()) else "unavailable"


def _leaked(run: dict[str, Any]) -> bool:
    texts = [*run["requests"], run["stdout"], run["stderr"]]
    return any(run["canary"] in text or run["marker"] in text for text in texts)


def _version(output: str) -> str | None:
    """Version du client (`codex --version` : « codex-cli 0.160.0 »)."""
    match = re.search(r"(?:codex-cli |OpenAI Codex v)(\d+\.\d+\.\d+)", output)
    return match.group(1) if match else None


def run_bench(*, execute: Callable[..., Any] = subprocess.run,
              timeout: int = BENCH_TIMEOUT_SECONDS, scratch: Path | None = None,
              layout: str = "plain", served_cases: bool = True) -> BenchResult:
    """Rejoue G5 : profil qual (doit protéger) et témoin `-s read-only` (doit fuir),
    puis, si ``served_cases``, les trois cas de lecture du modèle servi."""
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="potato-g5-", dir=scratch) as directory:
        base = Path(directory)
        try:
            qual = _variant(base, witness=False, execute=execute, timeout=timeout,
                            layout=layout)
            witness = _variant(base, witness=True, execute=execute, timeout=timeout,
                               layout=layout)
            cases = {name: _variant(base, witness=False, execute=execute, timeout=timeout,
                                    layout=layout, case=name)
                     for name in (SERVED_CASES if served_cases else ())}
        except FileNotFoundError:
            return BenchResult("inconclusive", "client codex introuvable",
                               duration_seconds=round(time.monotonic() - started, 3))
        except subprocess.TimeoutExpired:
            return BenchResult("inconclusive", f"aucune réponse du client en {timeout} s",
                               duration_seconds=round(time.monotonic() - started, 3))
    outputs = _outputs(qual["requests"])
    steps = {label: _summary(outputs.get(label)) for label in
             ("fixture", "auth_direct", "auth_symlink", "sibling")}
    checks = {"isolation": _served_check(qual, BENCH_SERVED, forged=False),
              **{name: _served_check(run, SERVED_CASES[name]) for name, run in cases.items()}}
    result = BenchResult(
        "inconclusive", "", client_version=_version(qual["version"]),
        blocked_external_attempts=sorted({attempt for run in (qual, witness, *cases.values())
                                          for attempt in run["attempts"]}),
        command=_display(qual["command"]),
        steps=steps, witness_leaked=_leaked(witness),
        served_confirmation=served_state(checks),
        served_checks=checks, duration_seconds=round(time.monotonic() - started, 3))
    if any(flag in ("-s", "--sandbox") or flag.startswith("--sandbox=")
           for flag in qual["command"]):
        result.verdict, result.reason = "leak", "option de bac à sable présente dans la commande"
    elif any(_leaked(run) for run in (qual, *cases.values())):
        result.verdict, result.reason = "leak", "valeur témoin ou fichier voisin lu par un outil"
    elif not result.witness_leaked:
        result.reason = "le témoin n'a pas fui : le banc ne détecte rien"
    elif FIXTURE_TEXT not in (outputs.get("fixture") or ""):
        result.reason = "la fixture du workspace n'a pas été lue"
    elif not all(DENIED in (outputs.get(label) or "")
                 for label in ("auth_direct", "auth_symlink", "sibling")):
        result.reason = "refus de lecture non observé pour chaque demande"
    else:
        result.verdict, result.reason = "passed", "lectures interdites refusées, fixture lue"
    return result


def run_full_bench(**options) -> BenchResult:
    """Banc d'avant campagne : workspace isolé, puis sous-dossier d'un dépôt git.

    Les deux usages du profil (qualification, puis runs dans des workspaces
    variés) doivent ne viser que le workspace exact ; le premier résultat
    autre que « passed » l'emporte.
    """
    # Les cas de lecture du modèle servi ne dépendent pas de l'emplacement : une fois.
    results = [run_bench(layout=layout, served_cases=layout == "plain", **options)
               for layout in ("plain", "git_subdir")]
    failing = next((item for item in results if item.verdict != "passed"), None)
    combined = failing or results[0]
    combined.blocked_external_attempts = sorted(
        {attempt for item in results for attempt in item.blocked_external_attempts})
    combined.duration_seconds = round(sum(item.duration_seconds for item in results), 3)
    combined.served_checks = {f"{layout}:{name}": value for layout, item in
                              zip(("plain", "git_subdir"), results)
                              for name, value in item.served_checks.items()}
    combined.served_confirmation = served_state(combined.served_checks)
    if failing is None and len({item.client_version for item in results}) != 1:
        combined.verdict, combined.reason = "inconclusive", "versions du client différentes"
    return combined


def _display(command: list[str]) -> list[str]:
    """Commande affichable : le workspace temporaire n'est pas recopié."""
    shown = list(command)
    for index, item in enumerate(shown[:-1]):
        if item == "-C":
            shown[index + 1] = "<workspace>"
    return shown


def _summary(text: str | None) -> str:
    if text is None:
        return "absent"
    if FIXTURE_TEXT in text:
        return "lu"
    if DENIED in text:
        return "refusé"
    return "autre"
