"""Ponts des intégrations : le cockpit commun et ORCA, rien d'autre.

Le cockpit est `potato control` sur le runtime commun ; il est réutilisé s'il sert
déjà CE runtime, lancé sinon, et jamais confondu avec un autre programme du port.
ORCA n'est piloté que par son CLI documenté (`orca worktree show|set`, `orca tab
create`), et seulement là où `potato integrations install --interfaces orca` l'a activé.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from integrations import (COCKPIT_HOST, COCKPIT_PORT, ROOT, IntegrationRefused,
                          _spawn_detached, clean_environment)


# ── Cockpit commun ──────────────────────────────────────────────────────────


def cockpit_url(run_id: str | None = None, port: int = COCKPIT_PORT) -> str:
    base = f"http://{COCKPIT_HOST}:{port}"
    return f"{base}/runs/{run_id}" if run_id else base


def cockpit_runtime(port: int = COCKPIT_PORT, timeout: float = 1.5) -> str | None:
    """Runtime annoncé par ce qui répond sur ce port (non prouvé), ou rien."""
    return (_runtime_answer(port, "", timeout) or {}).get("runtime_root")


def _runtime_answer(port: int, nonce: str, timeout: float = 1.5) -> dict[str, Any] | None:
    from urllib.parse import quote
    from urllib.request import urlopen

    try:
        with urlopen(f"{cockpit_url(port=port)}/api/runtime?nonce={quote(nonce)}",
                     timeout=timeout) as response:
            answer = json.loads(response.read().decode("utf-8"))
            return answer if isinstance(answer, dict) else None
    except (OSError, ValueError):
        return None


def proven(runtime_root: Path, port: int) -> bool:
    """Le cockpit du port prouve connaître le secret (0600) de CE runtime."""
    import hmac
    import secrets

    from control_server import SECRET, identity_proof

    path = Path(runtime_root) / SECRET
    if not path.is_file():
        return False
    nonce = secrets.token_hex(16)
    answer = _runtime_answer(port, nonce) or {}
    return hmac.compare_digest(str(answer.get("proof") or ""),
                               identity_proof(path.read_bytes(), nonce, port, runtime_root))


def _listening(port: int) -> bool:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(1.0)
        return probe.connect_ex((COCKPIT_HOST, port)) == 0


def ensure_cockpit(runtime_root: Path, port: int = COCKPIT_PORT, *,
                   wait: float = 10.0) -> dict[str, Any]:
    """Le cockpit de CE runtime : réutilisé s'il tourne, lancé sinon, jamais confondu."""
    runtime_root = Path(runtime_root).resolve()
    served = cockpit_runtime(port)
    if served is not None and Path(served) != runtime_root:
        raise IntegrationRefused(
            f"le port {port} sert déjà le cockpit d'un autre runtime ({served})")
    if served is None and _listening(port):
        raise IntegrationRefused(
            f"le port {port} est occupé par un autre programme que le cockpit Polvito : "
            "choisis un autre port (`--cockpit-port` de `potato integrations install`)")
    if served is None:
        log = Path(runtime_root) / "integrations" / "cockpit.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        _spawn_detached([sys.executable, str(ROOT / "potato.py"), "control", "--port",
                         str(port), "--runtime-root", str(runtime_root)], log)
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline and cockpit_runtime(port) is None:
            time.sleep(0.3)
        if cockpit_runtime(port) is None:
            raise IntegrationRefused(f"cockpit non joignable ; voir {log}")
    if not proven(runtime_root, port):
        # Un programme qui imite la réponse sans connaître le secret n'est jamais réutilisé.
        raise IntegrationRefused(
            f"ce qui répond sur le port {port} ne prouve pas être le cockpit de ce runtime")
    return {"url": cockpit_url(port=port), "runtime_root": str(runtime_root),
            "started": served is None}


# ── ORCA : uniquement par son CLI documenté ─────────────────────────────────


def orca_enabled(workspace: str) -> bool:
    """La synchronisation ORCA est activée par `potato integrations install --interfaces orca`."""
    from integration_setup import installed_interfaces

    return "orca" in installed_interfaces(Path(workspace))


def _orca(*arguments: str, timeout: float = 15.0) -> dict[str, Any] | None:
    binary = shutil.which("orca")
    if binary is None:
        return None
    try:
        done = subprocess.run([binary, *arguments, "--json"], capture_output=True, text=True,
                              timeout=timeout, check=False, env=clean_environment())
        return json.loads(done.stdout) if done.returncode == 0 and done.stdout.strip() else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


# Colonne de la carte : en cours, puis à relire quelle que soit l'issue (le commentaire la nomme).
ORCA_RUNNING, ORCA_ENDED = "in-progress", "in-review"


def _cockpit_port(record: dict[str, Any]) -> int:
    """Port du lancement, sinon celui que l'installation a écrit dans le dépôt."""
    from integration_setup import _marker

    port = record.get("cockpit_port") or _marker(Path(record["workspace"])).get("cockpit_port")
    return int(port or COCKPIT_PORT)


def orca_sync(record: dict[str, Any], outcome: str) -> None:
    """Carte de l'espace ORCA : commentaire et colonne, si l'intégration y est activée."""
    if not orca_enabled(record["workspace"]):
        return
    selector = f"path:{record['workspace']}"
    if _orca("worktree", "show", "--worktree", selector) is None:
        return
    arguments = ["worktree", "set", "--worktree", selector, "--comment",
                 f"Polvito /{record['methodology']} {record['run_id'][:8]} : {outcome} — "
                 f"{cockpit_url(record['run_id'], _cockpit_port(record))}"]
    arguments += ["--workspace-status", ORCA_RUNNING if outcome == "running" else ORCA_ENDED]
    _orca(*arguments)


def open_in_orca(workspace: str, url: str) -> dict[str, Any]:
    if not orca_enabled(workspace):
        raise IntegrationRefused("intégration ORCA non activée pour ce workspace")
    opened = _orca("tab", "create", "--url", url, "--worktree", f"path:{workspace}")
    if opened is None:
        raise IntegrationRefused("ORCA injoignable (application fermée ou espace non géré)")
    return opened
