"""Configuration attendue du dossier Codex de qualification, et son contrôle.

Le chemin `codex@codex-potato-qual` n'est sûr que si sa configuration déclare
le profil de permissions `qual`, et rien qui puisse l'élargir :

- `default_permissions = "qual"` ;
- `[permissions.qual.filesystem]` exactement égal à ``expected_filesystem`` :
  racines système minimales en lecture, `/private/tmp` fermé, le workspace
  exact du run (`:project_roots`, fixé par -C) en lecture, le dossier Codex
  lui-même fermé (authentification, sessions, journaux) ;
- un seul fournisseur, `openai_http`, exactement ``expected_provider`` :
  backend ChatGPT fixe, API Responses en HTTP, connexion ChatGPT réutilisée
  (`requires_openai_auth`) et websocket désactivé. Le fournisseur intégré
  `openai` passe toujours par websocket, où le modèle servi n'est pas lisible ;
  en HTTP, l'en-tête `openai-model` l'est (`served_confirmation`) ;
- aucune autre clé que celles de ``ALLOWED_KEYS`` (pas de MCP, de profils
  supplémentaires, d'autre fournisseur ni de mode de bac à sable) ;
- authentification par fichier ; aucun AGENTS.md, aucun fichier de
  configuration gérée dans le dossier ; aucun `/etc/codex`.

La configuration ne dépend d'aucun workspace : son empreinte reste stable
d'un run à l'autre. Seul `config.toml` est lu ; aucun fichier
d'authentification n'est jamais ouvert (seule l'absence de fichiers gérés est
vérifiée par `stat`).
"""

from __future__ import annotations

import hashlib
import os
import stat
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PROFILE_NAME = "qual"
CONFIG_NAME = "config.toml"
MAX_CONFIG_BYTES = 64 * 1024
ALLOWED_KEYS = frozenset({
    "default_permissions", "permissions", "cli_auth_credentials_store",
    "check_for_update_on_startup", "model_provider", "model_providers",
})
PROVIDER_ID = "openai_http"
CHATGPT_BACKEND_URL = "https://chatgpt.com/backend-api/codex"
# Fichiers qui changeraient le comportement du client sans passer par config.toml.
FORBIDDEN_FILES = ("AGENTS.md", "AGENTS.override.md", "managed_config.toml",
                   "requirements.toml")
SYSTEM_CONFIG_DIR = Path("/etc/codex")


def expected_filesystem(codex_home: Path) -> dict[str, str]:
    # Chemin résolu : Codex compare des chemins réels (/tmp → /private/tmp).
    home = os.path.realpath(codex_home)
    return {
        ":minimal": "read",
        "/private/tmp": "none",
        ":project_roots": "read",
        home: "none",
    }


def expected_provider(base_url: str = CHATGPT_BACKEND_URL) -> dict[str, Any]:
    """Seul fournisseur admis ; ``base_url`` ne varie que pour le faux serveur du banc."""
    return {"name": PROVIDER_ID, "base_url": base_url, "wire_api": "responses",
            "requires_openai_auth": True, "supports_websockets": False}


def render_provider(base_url: str = CHATGPT_BACKEND_URL) -> str:
    """Table TOML du fournisseur (à placer après les clés de premier niveau)."""
    lines = [f"[model_providers.{PROVIDER_ID}]"]
    for key, value in expected_provider(base_url).items():
        shown = str(value).lower() if isinstance(value, bool) else f'"{value}"'
        lines.append(f"{key} = {shown}")
    return "\n".join(lines) + "\n"


def render_config(codex_home: Path, *, base_url: str = CHATGPT_BACKEND_URL) -> str:
    """Texte exact de la configuration attendue (à écrire par l'opérateur).

    ``base_url`` n'est remplacé que par le banc (faux serveur local) : le
    contrôle strict n'admet que le backend ChatGPT fixe.
    """
    lines = [
        f'default_permissions = "{PROFILE_NAME}"',
        'cli_auth_credentials_store = "file"',
        "check_for_update_on_startup = false",
        f'model_provider = "{PROVIDER_ID}"',
        "",
        f"[permissions.{PROFILE_NAME}.filesystem]",
    ]
    for path, access in expected_filesystem(codex_home).items():
        lines.append(f'"{path}" = "{access}"')
    return "\n".join(lines) + "\n\n" + render_provider(base_url)


def _same_values(actual: Any, expected: dict[str, Any]) -> bool:
    """Égalité stricte, types compris (en Python, 1 == True)."""
    return (isinstance(actual, dict) and set(actual) == set(expected)
            and all(type(actual[key]) is type(value) and actual[key] == value
                    for key, value in expected.items()))


@dataclass(frozen=True)
class ConfigCheck:
    ok: bool
    reason: str | None
    config_sha256: str | None

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "reason": self.reason, "config_sha256": self.config_sha256}


def _refused(reason: str, digest: str | None = None) -> ConfigCheck:
    return ConfigCheck(False, reason, digest)


def _read_config(path: Path) -> bytes:
    """Fichier ordinaire, borné, ouvert sans suivre de lien ni bloquer."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("not a regular file")
        if info.st_size > MAX_CONFIG_BYTES:
            raise OSError("configuration too large")
        chunks, total = [], 0
        while chunk := os.read(descriptor, 65536):
            total += len(chunk)
            if total > MAX_CONFIG_BYTES:
                raise OSError("configuration too large")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(descriptor)


def check_config(codex_home: Path, *, system_dir: Path | None = None) -> ConfigCheck:
    """Contrôle strict : tout écart refuse, jamais de correction automatique."""
    home = Path(codex_home)
    if (system_dir or SYSTEM_CONFIG_DIR).exists():
        return _refused("configuration système Codex présente (/etc/codex)")
    try:
        info = os.lstat(home)
    except FileNotFoundError:
        return _refused("dossier Codex de qualification absent")
    if not stat.S_ISDIR(info.st_mode):
        return _refused("dossier Codex de qualification invalide")
    for name in FORBIDDEN_FILES:
        if os.path.lexists(home / name):
            return _refused(f"fichier interdit dans le dossier Codex : {name}")
    try:
        raw = _read_config(home / CONFIG_NAME)
    except FileNotFoundError:
        return _refused("config.toml absent")
    except OSError as error:
        return _refused(f"config.toml illisible ({error})")
    digest = hashlib.sha256(raw).hexdigest()
    try:
        payload = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return _refused("config.toml invalide", digest)
    extra = set(payload) - ALLOWED_KEYS
    if extra:
        return _refused(f"clés non autorisées : {', '.join(sorted(extra))}", digest)
    if payload.get("default_permissions") != PROFILE_NAME:
        return _refused("default_permissions doit valoir « qual »", digest)
    if payload.get("cli_auth_credentials_store") != "file":
        return _refused("cli_auth_credentials_store doit valoir « file »", digest)
    if payload.get("check_for_update_on_startup", False) is not False:
        return _refused("check_for_update_on_startup doit valoir false", digest)
    permissions = payload.get("permissions")
    if not isinstance(permissions, dict) or set(permissions) != {PROFILE_NAME}:
        return _refused("seul le profil de permissions « qual » est admis", digest)
    profile = permissions[PROFILE_NAME]
    if not isinstance(profile, dict) or set(profile) != {"filesystem"}:
        return _refused("le profil « qual » ne doit déclarer que filesystem", digest)
    if profile["filesystem"] != expected_filesystem(home):
        return _refused("règles filesystem du profil « qual » différentes", digest)
    if payload.get("model_provider") != PROVIDER_ID:
        return _refused(f"model_provider doit valoir « {PROVIDER_ID} »", digest)
    providers = payload.get("model_providers")
    if not isinstance(providers, dict) or set(providers) != {PROVIDER_ID}:
        return _refused(f"seul le fournisseur « {PROVIDER_ID} » est admis", digest)
    if not _same_values(providers[PROVIDER_ID], expected_provider()):
        return _refused(f"fournisseur « {PROVIDER_ID} » différent de la valeur attendue",
                        digest)
    return ConfigCheck(True, None, digest)


def config_digest(codex_home: Path) -> str | None:
    """Empreinte actuelle d'une configuration conforme ; None sinon."""
    result = check_config(codex_home)
    return result.config_sha256 if result.ok else None
