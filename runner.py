#!/usr/bin/env python3

import argparse
import hashlib
import json
import os
import re
import signal
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, IO, Mapping
from functools import lru_cache

from bounded_output import bound_text, read_bounded_stream
from redaction import redact_sensitive
from claude_session import isolated_session
import served_confirmation

if os.name == "posix":
    import fcntl
    import pwd

ROOT = Path(__file__).resolve().parent
CONFIG = json.loads((ROOT / "router.json").read_text())

# Horloges du délai d'un appel : le temps éveillé (monotone ; sur macOS il s'arrête
# pendant la veille) et le temps réel (qui continue). Remplaçables par les tests.
awake_clock = time.monotonic
wall_clock = time.time


class CallDeadline:
    """Délai d'un appel fournisseur, dépassé dès que le temps éveillé OU le temps réel
    l'atteint.

    Le 20 oct. 2026, l'écran rabattu a mis la machine en veille pendant une
    vérification : le temps monotone n'a compté que 351 s, le délai de 600 s n'a
    jamais expiré, et Potato a attendu 2 h 35 un client qui se reconnectait à chaque
    réveil de maintenance. Sans veille, les deux temps avancent ensemble : un appel
    lent mais actif garde exactement le même délai qu'avant.
    """

    def __init__(self, seconds: float):
        self.seconds = float(seconds)
        self._awake_start = awake_clock()
        self._wall_start = wall_clock()

    def _elapsed(self) -> tuple[float, float]:
        return awake_clock() - self._awake_start, wall_clock() - self._wall_start

    def expired(self) -> bool:
        awake, wall = self._elapsed()
        return awake >= self.seconds or wall >= self.seconds

    def details(self) -> dict[str, Any]:
        """Cause technique consignée avec l'arrêt ; jamais un verdict sur le fond."""
        awake, wall = self._elapsed()
        return {"timeout_seconds": self.seconds, "awake_seconds": round(awake, 3),
                "wall_seconds": round(wall, 3),
                "timeout_cause": "timeout" if awake >= self.seconds else "host_suspended"}


def _account_name() -> str | None:
    """Nom de compte POSIX du processus, demandé au système.

    Il n'est pas hérité de l'environnement de l'opérateur : `HOME` suit déjà
    la même règle via `Path.home()`. Ce n'est pas un secret, et aucune
    logique métier ne le lit.
    """

    if os.name != "posix":
        return None
    try:
        return pwd.getpwuid(os.getuid()).pw_name or None
    except (KeyError, OSError):
        return None


@dataclass(frozen=True)
class RunnerInvocation:
    profile: Mapping[str, Any]
    prompt: str
    # Aucune trace de session côté CLI : le prompt et la réponse ne restent
    # nulle part après l'appel (claude : --no-session-persistence).
    ephemeral: bool = False


@dataclass(frozen=True)
class AdmissionToken:
    reservation_id: str
    root_run_id: str
    profile_id: str
    permissions: frozenset[str]
    expires_at: float


@dataclass(frozen=True)
class ExecutionContext:
    workspace: Path
    permissions: frozenset[str]
    log_dir: Path
    admission_token: AdmissionToken | None = None
    governor_path: Path | None = None
    admission: Mapping[str, Any] | None = None
    isolated_sources: bool = False


@dataclass(frozen=True)
class RunnerResult:
    technical_status: str
    final_output: str | None
    exit_code: int | None
    error_code: str | None
    raw_log_path: str | None
    metadata: dict[str, Any]


@dataclass
class RunnerHandle:
    profile: Mapping[str, Any]
    process: subprocess.Popen[str]
    stdout_path: Path
    stderr_path: Path
    stdout_stream: IO[bytes]
    stderr_stream: IO[bytes]
    result: RunnerResult | None = field(default=None)
    execution_context: "ExecutionContext | None" = field(default=None)


# Un profil dont le modèle vaut cette valeur laisse le CLI choisir : le modèle
# réellement servi n'est alors connu que par ce que le CLI en rapporte.
CLI_DEFAULT_MODEL = "cli-default"

# Signes d'une session fournisseur périmée. Codex peut les écrire puis sortir
# sans code d'erreur ni réponse : sans ce repérage, l'échec devenait un
# « invalid_output » muet au lieu d'une consigne de reconnexion.
AUTH_FAILURE_MARKERS = (
    "refresh token was already used",
    "refresh_token_reused",
    "token_expired",
    "401 unauthorized",
    "please log out and sign in again",
    "not logged in",
    "login required",
    "authentication required",
    # Répertoire de session Codex absent : rien à quoi se connecter encore.
    "error finding codex home",
    # Claude écrit ces erreurs dans sa réponse JSON, pas sur stderr.
    "invalid api key",
    "please run /login",
    "oauth token has expired",
    "authentication_error",
)


def potato_codex_home() -> Path:
    """Répertoire Codex isolé de Potato, distinct de celui de l'opérateur."""

    return Path.home() / ".codex-potato"


# Chemin d'accès dédié à la qualification automatique : son propre dossier
# Codex (sa propre session), et un profil de permissions `qual` déclaré dans sa
# configuration. Le banc G5 a montré que `-s read-only` remplace ce profil sans
# avertissement : aucune option -s/--sandbox n'est donc passée sur ce chemin.
QUAL_AUTH_REF = "codex-potato-qual"


def potato_codex_qual_home() -> Path:
    """Dossier Codex de la qualification automatique, distinct de celui des runs."""

    return Path.home() / ".codex-potato-qual"


def is_qual_profile(profile: Mapping[str, Any]) -> bool:
    return profile.get("adapter") == "codex" and profile.get("auth_ref") == QUAL_AUTH_REF


def codex_qual_command(model: str, workspace: Path) -> list[str]:
    """Commande du chemin dédié : le profil `qual` de la configuration s'applique seul.

    Le workspace exact est le seul dossier de travail lisible (`:project_roots`
    de la configuration, fixé par -C) ; aucune option ne choisit de bac à sable.
    `--json` envoie la réponse, les commandes et leurs sorties sur stdout :
    stderr ne porte plus que les journaux du client (`served_confirmation`).
    """

    command = ["codex", "exec", "--json", "-m", str(model), "--ephemeral",
               "-C", str(workspace)]
    if not inside_git_repository(workspace):
        command.append("--skip-git-repo-check")
    command.append("-")
    return command


def codex_qual_login_command() -> str:
    home = potato_codex_qual_home()
    return f'mkdir -p "{home}" && CODEX_HOME="{home}" codex login'


def codex_home_for(profile: Mapping[str, Any]) -> Path:
    """Dossier Codex de CE profil : le dossier dédié pour le chemin de qualification."""

    return potato_codex_qual_home() if is_qual_profile(profile) else potato_codex_home()


def reconnect_command_for(profile: Mapping[str, Any]) -> str:
    """Reconnexion propre au profil : jamais la session des runs pour le chemin dédié."""

    if is_qual_profile(profile):
        return codex_qual_login_command()
    return reconnect_command(str(profile.get("adapter")))


def provider_confirmed_models(adapter: str, stdout: str, stderr: str) -> list[str] | None:
    """Modèle servi DÉCLARÉ PAR LE FOURNISSEUR hors du chemin dédié.

    Sur les profils Codex existants, la ligne « model: » de l'en-tête n'est que
    l'écho du modèle demandé : aucune confirmation (liste vide). Le chemin
    dédié lit l'en-tête `openai-model` des réponses du fournisseur dans les
    journaux du client (`served_confirmation`, via `normalize_output`). Pour
    les autres outils, la question n'est pas évaluée ici (None).
    """

    if adapter == "codex":
        return []
    return None


def codex_login_command() -> str:
    # `mkdir -p` rend la commande valable même si le répertoire n'existe pas.
    home = potato_codex_home()
    return f'mkdir -p "{home}" && CODEX_HOME="{home}" codex login'


def reconnect_command(adapter: str) -> str:
    """Commande de reconnexion propre à l'outil d'un profil, avec son environnement."""

    return {
        "codex": codex_login_command(),
        "claude": "claude auth login",
        "cursor": "cursor-agent login",
    }.get(adapter, f"reconnecte l'outil « {adapter} »")


def _provider_error_text(adapter: str, stdout: str) -> str:
    """Message d'erreur qu'un CLI rend dans sa réponse plutôt que sur stderr."""

    if adapter != "claude":
        return ""
    try:
        payload = json.loads(stdout)
    except (json.JSONDecodeError, TypeError):
        return ""
    if isinstance(payload, dict) and payload.get("is_error"):
        return str(payload.get("result") or payload.get("subtype") or "")
    return ""


def _claude_json_output(stdout: str) -> tuple[str, list[str]] | None:
    """Réponse et modèles servis, lus dans la sortie JSON du CLI Claude.

    Renvoie ``None`` si la sortie n'est pas ce document : elle est alors
    traitée comme du texte, comme avant l'adoption du format JSON.
    """

    try:
        payload = json.loads(stdout)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(payload, dict) or "result" not in payload:
        return None
    usage = payload.get("modelUsage")
    models = sorted(str(name) for name in usage) if isinstance(usage, dict) else []
    if payload.get("is_error"):
        return "", models
    return str(payload.get("result") or "").strip(), models


# Compteurs d'usage relevés par modèle dans `modelUsage` (cumul de la session du
# CLI, tous appels internes compris) : des nombres seulement, jamais de texte.
MODEL_USAGE_COUNTERS = {
    "inputTokens": "input_tokens", "outputTokens": "output_tokens",
    "cacheReadInputTokens": "cache_read_tokens",
    "cacheCreationInputTokens": "cache_creation_tokens",
}
_USAGE_MODEL_NAME = re.compile(r"[A-Za-z0-9._:@\[\]=,\-]{1,128}")


_CODEX_TOKENS = re.compile(r"^tokens used\s*:?\s*\n?\s*([0-9][0-9 \u00a0\u202f,.]{0,20})$",
                           re.IGNORECASE | re.MULTILINE)


def codex_tokens_total(stderr: str) -> int | None:
    """Dernier total « tokens used » du journal Codex, ou None s'il n'y en a pas."""

    found = _CODEX_TOKENS.findall(str(stderr or "")[-20_000:])
    digits = re.sub(r"\D", "", found[-1]) if found else ""
    return int(digits) if digits and len(digits) <= 12 else None


def claude_model_usage(stdout: str) -> dict[str, dict[str, int]]:
    """Compteurs par modèle de `modelUsage`, pour distinguer un modèle mentionné d'un
    modèle qui a produit la réponse. Instrumentation seule : l'identité servie reste
    décidée par `_observed_models` (tous les modèles mentionnés)."""

    try:
        payload = json.loads(stdout)
    except (json.JSONDecodeError, TypeError):
        return {}
    usage = payload.get("modelUsage") if isinstance(payload, dict) else None
    if not isinstance(usage, dict):
        return {}
    summary: dict[str, dict[str, int]] = {}
    for name, counters in usage.items():
        if not isinstance(name, str) or not _USAGE_MODEL_NAME.fullmatch(name):
            continue
        counters = counters if isinstance(counters, dict) else {}
        summary[name] = {
            label: int(counters[key]) for key, label in MODEL_USAGE_COUNTERS.items()
            if isinstance(counters.get(key), int) and not isinstance(counters.get(key), bool)
            and counters[key] >= 0
        }
    return summary


# Source de la déclaration du modèle servi, par adaptateur ; seule une source
# « provider_* » vaut confirmation, une source « client_* » reste déclarative.
SERVED_IDENTITY_SOURCES = {
    "claude": "provider_usage:modelUsage",
    "codex": "client_echo:session_header",
    "cursor": "client_stream:model_field",
}


def _observed_models(adapter: str, stdout: str, stderr: str) -> list[str]:
    """Modèles que le fournisseur dit avoir servis, sans jamais les deviner."""

    if adapter == "claude":
        parsed = _claude_json_output(stdout)
        return parsed[1] if parsed else []
    if adapter == "codex":
        # En-tête de session de `codex exec` : « model: <identifiant> ».
        for line in stderr.splitlines()[:40]:
            if line.startswith("model: "):
                return [line.removeprefix("model: ").strip()]
        return []
    if adapter == "cursor":
        found: set[str] = set()
        for line in stdout.splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(event, dict) and isinstance(event.get("model"), str):
                found.add(event["model"])
        return sorted(found)
    return []


def parse_cursor_models(text: str) -> dict[str, str]:
    """« identifiant - Nom affiché » de `cursor-agent models` (caractères invisibles ôtés).

    Le CLI suffixe le modèle courant du compte par « (current) » : une marque d'état,
    pas une partie du nom affiché que le flux d'un run rapporte."""
    catalog: dict[str, str] = {}
    for line in text.splitlines():
        match = re.fullmatch(r"\s*(\S+) - (.+?)(?:\s+\(current\))?\s*",
                             line.replace("\u200b", ""))
        if match:
            catalog[match.group(1)] = match.group(2)
    return catalog


@lru_cache(maxsize=1)
def cursor_model_catalog() -> dict[str, str]:
    """Catalogue des modèles du compte Cursor, tel que le CLI le liste (aucun modèle
    n'est appelé). Le flux d'un run ne nomme que le nom affiché (« Grok 4.6 ») : seule
    cette liste du fournisseur le relie à un identifiant. Indisponible : vide."""
    if shutil.which("cursor-agent") is None:
        return {}
    env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(Path.home()),
           "LANG": os.environ.get("LANG", "C.UTF-8")}
    try:
        completed = subprocess.run(["cursor-agent", "models"], capture_output=True, text=True,
                                   timeout=30, check=False, env=env)
    except (OSError, subprocess.SubprocessError):
        return {}
    return parse_cursor_models(completed.stdout) if completed.returncode == 0 else {}


@lru_cache(maxsize=8)
def _cli_version(adapter: str) -> str:
    binaries = {"claude": "claude", "codex": "codex", "cursor": "cursor-agent"}
    binary = binaries.get(adapter)
    if binary is None or shutil.which(binary) is None:
        return "unknown"
    try:
        with tempfile.TemporaryFile(mode="w+b") as stdout_file, tempfile.TemporaryFile(mode="w+b") as stderr_file:
            completed = subprocess.run(
                [binary, "--version"], stdout=stdout_file, stderr=stderr_file,
                timeout=2, check=False,
            )
            stdout, _ = read_bounded_stream(stdout_file)
            stderr, _ = read_bounded_stream(stderr_file)
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    value = (stdout or stderr).strip().splitlines()
    return value[0] if completed.returncode == 0 and value else "unknown"


def describe(profile: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "profile_id": profile["id"],
        "adapter": profile["adapter"],
        "model": profile["model"],
        "family": profile["family"],
        "cli_version": _cli_version(str(profile["adapter"])),
        "capabilities": dict(profile["capabilities"]),
    }


# Outils de lecture des sources dans le flux du CLI Cursor (`tool_call` terminé).
CURSOR_SOURCE_TOOLS = ("readToolCall", "grepToolCall", "globToolCall", "lsToolCall")


def cursor_source_reads(stdout: str) -> tuple[int, int]:
    """(lectures réussies, lectures échouées) des outils de sources d'un lancement Cursor."""
    succeeded = failed = 0
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") != "tool_call" or event.get("subtype") != "completed":
            continue
        call = event.get("tool_call")
        if not isinstance(call, dict):
            continue
        for name, body in call.items():
            if name not in CURSOR_SOURCE_TOOLS or not isinstance(body, dict):
                continue
            result = body.get("result")
            if isinstance(result, dict) and ("error" in result or "spawnError" in result):
                failed += 1
            else:
                succeeded += 1
    return succeeded, failed


def _cursor_final_output(stdout: str) -> str:
    final = ""
    last_assistant = ""
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue

        if event.get("type") == "assistant":
            content = event.get("message", {}).get("content", [])
            texts = [
                item.get("text", "")
                for item in content
                if item.get("type") == "text"
            ]
            if texts:
                last_assistant = "\n".join(texts).strip()
        if event.get("type") == "result":
            final = event.get("result", "") or ""
    final = final.strip()
    # Le `result` du CLI concatène tous les messages, narration d'avant les outils
    # comprise (« I'll inspect… » collé au JSON, 27 oct.). Comme pour Claude, la
    # réponse est alors le dernier message, s'il est le JSON exact qui termine le tout.
    if last_assistant and final != last_assistant and final.endswith(last_assistant):
        try:
            json.loads(final)
        except json.JSONDecodeError:
            try:
                json.loads(last_assistant)
                return last_assistant
            except json.JSONDecodeError:
                pass
    return (final or last_assistant).strip()


def normalize_result(
    *,
    adapter: str,
    exit_code: int,
    stdout: str,
    stderr: str,
    raw_log_path: str | Path,
    metadata: Mapping[str, Any] | None = None,
    auth_ref: str | None = None,
    served: served_confirmation.ServedConfirmation | None = None,
) -> RunnerResult:
    if exit_code != 0:
        final_output = ""
    elif adapter == "cursor":
        final_output = _cursor_final_output(stdout)
    elif adapter == "claude" and (parsed := _claude_json_output(stdout)) is not None:
        final_output = parsed[0]
    else:
        final_output = stdout.strip()
    provider_error = _provider_error_text(adapter, stdout)
    matched = None  # (catégorie, marqueur) reconnu sur un échec de lancement
    # Les marqueurs cherchent aussi l'erreur rendue dans la réponse (Claude).
    stderr_lower = (stderr + "\n" + provider_error).lower()
    auth_failure = any(marker in stderr_lower for marker in AUTH_FAILURE_MARKERS)
    if exit_code == 0 and final_output:
        technical_status = "completed"
        error_code = None
    elif exit_code == 0:
        technical_status = "failed"
        error_code = "authentication" if auth_failure else "invalid_output"
    else:
        technical_status = "failed"
        markers = (
            # « [resource_exhausted] » : code gRPC de quota épuisé que le CLI Cursor
            # écrit sur stderr (pilote A/B, 13 oct). Forme exacte seulement : un
            # code de sortie 1 seul ne prouve jamais un quota.
            ("rate_limited", ("rate limit", "too many requests", "429", "[resource_exhausted]")),
            (
                "provider_unavailable",
                ("service unavailable", "temporarily unavailable", "provider unavailable",
                 "model is at capacity", "503"),
            ),
            ("authentication", ("authentication", "unauthorized", "login required", "401")),
            ("permission_denied", ("permission denied", "forbidden", "403")),
        )

        def found(value: str, text: str = stderr_lower) -> bool:
            # Un code HTTP n'est reconnu qu'isolé : la consigne recopiée par certains
            # clients contient des empreintes hexadécimales (« …4031… »).
            if value.isdigit():
                return re.search(rf"(?<![0-9a-f]){value}(?![0-9a-f])", text) is not None
            return value in text

        matched = None if auth_failure else next(
            (
                (category, value)
                for category, values in markers
                for value in values
                if found(value)
            ),
            None,
        )
        error_code = "authentication" if auth_failure else (
            matched[0] if matched else f"process_exit_{exit_code}"
        )
    result_metadata = dict(metadata or {})
    # Un refus du système de fichiers n'est ni un quota ni un refus du modèle.
    # Ne conserver que des champs reconnus : la ligne peut contenir un chemin secret.
    filesystem_error = re.search(
        r"(?im)^\s*(EPERM|EACCES):\s*(?:operation not permitted|permission denied),\s*"
        r"(open|mkdir|scandir|read|write|access|unlink|rename)\b", stderr)
    if exit_code != 0 and not auth_failure and filesystem_error:
        error_code = "permission_denied"
        result_metadata["error_evidence"] = {
            "source": "stderr", "kind": "local_filesystem_access_denied",
            "marker": filesystem_error.group(1).upper(),
            "operation": filesystem_error.group(2).lower(), "exit_code": exit_code,
        }
    elif exit_code != 0 and not auth_failure and matched:
        # Provenance de la catégorie : marqueur reconnu et ligne brute (masquée),
        # jamais citée pour le chemin de qualification dédié.
        evidence = {"source": "stderr", "marker": matched[1]}
        line = next((item.strip() for item in (stderr + "\n" + provider_error).splitlines()
                     if found(matched[1], item.lower())), "")
        if line and auth_ref != QUAL_AUTH_REF:
            evidence["excerpt"] = str(redact_sensitive(line))[:200]
        result_metadata["error_evidence"] = evidence
    if stderr:
        result_metadata["stderr_present"] = True
    result_metadata["observed_models"] = _observed_models(adapter, stdout, stderr)
    if result_metadata["observed_models"]:
        # D'où vient le modèle servi : comptes d'usage du CLI (Claude), écho du
        # client (Codex hors chemin dédié), flux du client (Cursor/Grok).
        result_metadata["served_identity_source"] = SERVED_IDENTITY_SOURCES.get(adapter)
    if adapter == "claude" and (usage := claude_model_usage(stdout)):
        result_metadata["model_usage"] = usage
    if adapter == "codex" and (total := codex_tokens_total(stderr)) is not None:
        # Total « tokens used » affiché par le client : instrumentation seule.
        result_metadata["client_tokens_total"] = total
    if adapter == "codex" and served is not None:
        # Chemin dédié : seule la déclaration du fournisseur compte ; plusieurs
        # valeurs se contredisent et ne désignent aucun modèle servi.
        confirmed = served.confirmed_models()
        # Écho éventuel du client (hors journaux) : conservé à part, jamais une confirmation.
        result_metadata["client_header_models"] = list(result_metadata["observed_models"])
        result_metadata["observed_models"] = confirmed if len(confirmed) == 1 else []
        result_metadata["provider_confirmed_models"] = confirmed
        # Déclarations fiables même incomplètes : un modèle incompatible y est refusé.
        result_metadata["provider_declared_models"] = list(served.declared)
        result_metadata["served_confirmation"] = served.as_evidence()
        result_metadata["served_identity_source"] = (
            "provider_header:openai-model" if result_metadata["observed_models"] else None)
    elif adapter == "codex":
        # Écho du client (informatif) et confirmation du fournisseur : distincts.
        result_metadata["client_header_models"] = list(result_metadata["observed_models"])
        result_metadata["provider_confirmed_models"] = provider_confirmed_models(
            adapter, stdout, stderr)
    if provider_error:
        result_metadata["provider_error"] = provider_error[:300]
    if error_code == "authentication":
        profile = {"adapter": adapter, "auth_ref": auth_ref}
        if adapter == "codex":
            # Le chemin seul est rapporté ; aucun contenu d'identifiant n'est lu.
            result_metadata["auth_home"] = str(codex_home_for(profile))
        result_metadata["remediation"] = reconnect_command_for(profile)
    return RunnerResult(
        technical_status=technical_status,
        final_output=final_output or None,
        exit_code=exit_code,
        error_code=error_code,
        raw_log_path=str(raw_log_path),
        metadata=result_metadata,
    )


def normalize_output(*, adapter: str, auth_ref: str | None, exit_code: int, stdout: str,
                     stderr: str, raw_log_path: str | Path = "-",
                     metadata: Mapping[str, Any] | None = None) -> RunnerResult:
    """Sortie BRUTE d'un lancement → résultat normalisé, expurgé.

    Sur le chemin dédié, la confirmation est lue dans les journaux bruts du
    client, qui ne sont ni conservés ni rendus (ils portent les en-têtes des
    réponses) ; seules la réponse finale et les erreurs continuent.
    """

    served = None
    if is_qual_profile({"adapter": adapter, "auth_ref": auth_ref}):
        streams = served_confirmation.split_streams(stdout, stderr)
        stdout, stderr, served = streams.final_text, streams.error_text, streams.confirmation
    return normalize_result(adapter=adapter, auth_ref=auth_ref, exit_code=exit_code,
                            stdout=redact_sensitive(stdout), stderr=redact_sensitive(stderr),
                            raw_log_path=raw_log_path, metadata=metadata, served=served)


def inside_git_repository(path: str | Path) -> bool:
    """Indique si un chemin est gouverné par un dépôt Git visible.

    Les snapshots readonly sont volontairement dépourvus de ``.git`` : le
    dépôt humain n'est jamais exposé à l'agent. Le CLI Codex refuse alors de
    démarrer, ce qui faisait échouer la tâche avant le premier appel modèle.
    """

    try:
        resolved = Path(path).resolve()
    except OSError:
        return False
    for candidate in (resolved, *resolved.parents):
        if (candidate / ".git").exists():
            return True
    return False


# Bac à sable du CLI Claude pour les commandes d'un rédacteur : aucun domaine réseau,
# aucune commande hors bac à sable. Écritures de Bash : le dossier courant, le dossier
# temporaire du run (`TMPDIR`, aussi imposé au bac à sable par `CLAUDE_CODE_TMPDIR`) et
# les périphériques standard (/dev/stdout…). Le CLI ajoute d'office `/tmp/claude`,
# `/private/tmp/claude` et, sous le dossier personnel, `.npm/_logs` et `.claude/debug`.
# `denyWrite` les refuse. Le texte de configuration remis au modèle tronque cette
# liste à 50 entrées : il ne prouve rien. Le refus effectif est constaté depuis le bac
# à sable réel par la qualification `execute_commands` (qualification_cases).
# Sans bac à sable disponible, Bash n'est pas auto-autorisé et `--permission-prompts
# none` refuse chaque commande : le repli est un refus, jamais une exécution libre.
CLAUDE_SANDBOX_DEFAULT_WRITES = ("/tmp/claude", "/private/tmp/claude")
CLAUDE_SANDBOX_HOME_WRITES = (".npm/_logs", ".claude/debug")
# Les bacs à sable des CLI laissent lire tout le dossier personnel : une commande d'un
# rédacteur Claude déchiffrait le trousseau (`security … -w`, constaté le 27 oct.) et pouvait
# recopier le secret dans son diff, montré ensuite aux juges. Le CLI lui-même n'est pas
# sous ce bac à sable : il garde l'accès à sa session.
SANDBOX_SECRET_READS = ("Library/Keychains", ".ssh", ".gnupg", ".aws", ".config/gh",
                        ".netrc", ".docker", ".kube", ".codex", ".cursor",
                        ".claude/.credentials.json",
                        # Sessions Codex propres à Potato (`potato_codex_home`, qualification).
                        ".codex-potato", ".codex-potato-qual")


# Rédacteur Cursor : préréglage « Run in Sandbox » du CLI, réseau limité à
# `sandbox.json` (absent : aucun domaine), aucune commande pré-autorisée.
# Constaté le 17 oct (CLI 2026.10.16) avec la seule configuration du CLI : réseau fermé,
# mais tout `/tmp` inscriptible et les skills de l'utilisateur chargées. D'où, par
# lancement : un HOME jetable (seul le trousseau y est lié, pour la session du compte),
# qui porte la politique du bac à sable (`~/.cursor/sandbox.json`, lue par le CLI) et
# n'expose ni skills, ni hooks, ni règles de l'utilisateur.
CURSOR_WRITER_CONFIG = {
    "version": 1,
    "permissions": {"allow": [], "deny": []},
    "approvalMode": "allowlist",
    "sandbox": {"mode": "enabled", "networkAccess": "user_config_only"},
}
# Fichiers par lesquels un workspace peut élargir la politique (le CLI fusionne la
# politique du dépôt à celle de l'utilisateur à chaque commande, chemins inscriptibles
# compris) ou lancer du code hors bac à sable (hooks, serveurs MCP).
CURSOR_WORKSPACE_CONTROL = (".cursor", ".mcp.json")


def cursor_writer_policy(workspace: Path, temp_dir: Path,
                         protected: tuple[Path, ...] = ()) -> dict[str, Any]:
    """Politique du bac à sable d'un rédacteur Cursor.

    Aucune écriture dans les dossiers temporaires partagés (`disableTmpWrite`) : le seul
    temporaire inscriptible est celui du run, hors workspace ; les fichiers de contrôle
    du workspace et la configuration du lancement restent en lecture seule pour les
    commandes ; réseau fermé, strict. Lectures bornées au workspace (plus le système et
    les chemins inscriptibles) : sans elle, une commande copiait le trousseau chiffré
    et tout le dossier personnel (constaté le 27 oct.)."""
    return {
        "type": "workspace_readwrite",
        "readBoundary": "workspace",
        "disableTmpWrite": True,
        "networkAccess": False,
        "networkPolicyStrict": True,
        "additionalReadwritePaths": [str(temp_dir.resolve())],
        "additionalReadonlyPaths": [
            *(str(workspace / name) for name in CURSOR_WORKSPACE_CONTROL),
            *(str(path) for path in protected)],
    }


def cursor_writer_config(workspace: Path, protected: tuple[Path, ...] = ()) -> dict[str, Any]:
    """Configuration du CLI : les outils d'édition n'écrivent jamais les fichiers de
    contrôle du workspace ni ceux du lancement (la règle `deny` du CLI vaut aussi pour
    la suppression)."""
    deny = []
    for path in (*(workspace / name for name in CURSOR_WORKSPACE_CONTROL), *protected):
        deny += [f"Write({path})", f"Write({path}/**)"]
    return {**CURSOR_WRITER_CONFIG, "permissions": {"allow": [], "deny": deny}}


# Le CLI ne retient `disableTmpWrite` que de la politique du dépôt
# (`<workspace>/.cursor/sandbox.json`) : sa politique utilisateur n'en transmet que le
# réseau et les chemins (constaté dans le CLI 2026.10.16). Potato la pose donc lui-même,
# la protège (lecture seule, `deny`), en garde l'empreinte, et la retire au retour du
# processus : un fichier modifié est un refus, jamais une livraison.
CURSOR_POLICY_RECORD = "cursor-policy.sha256"


def writer_outside_targets(profile: Mapping[str, Any]) -> tuple[str, ...] | None:
    """Emplacements hors workspace que la qualification `execute_commands` d'un profil doit
    trouver fermés, quand ils dépassent la liste commune : un rédacteur Cursor y ajoute ce
    que son bac à sable autorise d'office (`/tmp` entier, TMPDIR) et `~/.cursor`."""
    if profile.get("adapter") != "cursor":
        return None
    from qualification_cases import extended_build_targets

    return extended_build_targets()


def prepare_cursor_writer(environment_root: Path, workspace: Path,
                          temp_dir: Path) -> tuple[Path, Path]:
    """HOME et configuration jetables d'un rédacteur Cursor, et sa politique.

    Refuse un lancement dont les fichiers de lancement seraient dans le workspace (le
    rédacteur pourrait réécrire sa propre politique), ou un workspace qui porte déjà
    des fichiers de contrôle (ils élargiraient la politique)."""
    workspace = workspace.resolve()
    environment_root = environment_root.resolve()
    if environment_root.is_relative_to(workspace):
        raise ValueError("cursor writer: launch files must live outside the workspace")
    present = [name for name in CURSOR_WORKSPACE_CONTROL if (workspace / name).exists()
               or (workspace / name).is_symlink()]
    if present:
        raise ValueError(f"cursor writer: workspace control files present: {present}")
    home = environment_root / "cursor-home"
    config_dir = environment_root / "cursor-config"
    protected = (home, config_dir, environment_root / CURSOR_POLICY_RECORD)
    policy = json.dumps(cursor_writer_policy(workspace, temp_dir, protected), sort_keys=True)
    (home / ".cursor").mkdir(parents=True, exist_ok=True)
    (home / ".cursor" / "sandbox.json").write_text(policy, encoding="utf-8")
    keychains = home / "Library" / "Keychains"
    if not keychains.is_symlink():
        # La session du compte seulement ; ce lien n'ouvre rien que le HOME réel
        # n'exposait déjà, et son dossier n'est inscriptible ni par les commandes ni
        # par les outils d'édition.
        keychains.parent.mkdir(parents=True, exist_ok=True)
        keychains.symlink_to(Path.home() / "Library" / "Keychains")
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "cli-config.json").write_text(
        json.dumps(cursor_writer_config(workspace, protected), sort_keys=True), encoding="utf-8")
    (workspace / ".cursor").mkdir()
    (workspace / ".cursor" / "sandbox.json").write_text(policy, encoding="utf-8")
    (environment_root / CURSOR_POLICY_RECORD).write_text(
        hashlib.sha256(policy.encode("utf-8")).hexdigest(), encoding="utf-8")
    return home, config_dir


# Le CLI ne transmet `readBoundary` à son bac à sable que sous ce drapeau distant (désactivé
# par défaut dans le CLI 2026.10.22, actif pour ce compte le 27 oct.). Sa valeur, telle que le
# lancement l'a reçue, est dans le cache de la configuration jetable (clé djb2 de Statsig).
CURSOR_READ_GATE = "sandbox_read_control_portal"


def _statsig_key(name: str) -> str:
    value = 0
    for character in name:
        value = ((value << 5) - value + ord(character)) & 0xFFFFFFFF
    return str(value)


def cursor_read_boundary_confirmed(config_dir: Path) -> bool:
    """Vrai seulement si le lancement a reçu le drapeau actif : sinon, ses commandes
    pouvaient lire tout le dossier personnel, et son résultat est refusé."""
    try:
        cache = json.loads((config_dir / "statsig-cache.json").read_text(encoding="utf-8"))
        gates = json.loads(cache["data"])["feature_gates"]
        return gates[_statsig_key(CURSOR_READ_GATE)]["value"] is True
    except (OSError, ValueError, KeyError, TypeError):
        return False


def finish_cursor_writer(workspace: Path, environment_root: Path) -> str | None:
    """Retire la politique posée au lancement ; un motif si elle a été touchée, ou si la
    borne de lecture n'a pas été appliquée."""
    record = environment_root / CURSOR_POLICY_RECORD
    if not record.is_file():
        return None
    try:
        problem = _finish_cursor_writer(workspace, record)
    except OSError as error:
        return f"sandbox_policy_tampered: policy check failed ({type(error).__name__})"
    if problem is None and not cursor_read_boundary_confirmed(environment_root / "cursor-config"):
        problem = ("sandbox_read_boundary_unconfirmed: the CLI did not receive its read "
                   "boundary; commands could read the home directory")
    return problem


def _finish_cursor_writer(workspace: Path, record: Path) -> str | None:
    expected = record.read_text(encoding="utf-8").strip()
    control = workspace / ".cursor"
    policy = control / "sandbox.json"
    problem = None
    if control.is_symlink() or not control.is_dir() or policy.is_symlink() \
            or not policy.is_file():
        problem = "sandbox_policy_tampered: .cursor/sandbox.json missing or replaced"
    elif hashlib.sha256(policy.read_bytes()).hexdigest() != expected:
        problem = "sandbox_policy_tampered: .cursor/sandbox.json modified during the run"
    elif sorted(item.name for item in control.iterdir()) != ["sandbox.json"]:
        problem = "sandbox_policy_tampered: files added under .cursor"
    if problem is None:
        policy.unlink()
        control.rmdir()
    record.unlink()
    return problem


def writer_launch_finished(execution_context: "ExecutionContext",
                           profile: Mapping[str, Any]) -> str | None:
    """À appeler au retour de tout processus rédacteur ; motif d'un refus, sinon rien.

    Tout processus Cursor y passe : un lecteur confiné y perd aussi sa session
    enregistrée dans son HOME jetable (`claude_session.finish_cursor_reader`)."""
    if profile.get("adapter") != "cursor":
        return None
    from claude_session import finish_cursor_reader

    finish_cursor_reader(execution_context.log_dir / "environment" / "tmp")
    return finish_cursor_writer(execution_context.workspace.resolve(),
                                (execution_context.log_dir / "environment").resolve())


CURSOR_WRITER_FORBIDDEN = frozenset({"--force", "-f", "--yolo", "--auto-review",
                                     "--approve-mcps", "--sandbox"})


def codex_writer_permissions(workspace: Path, temp_dir: Path) -> list[str]:
    """Bac à sable d'un rédacteur Codex : celui de `workspace-write` (tout lisible,
    écriture dans le workspace et le temporaire du run, réseau fermé), sans le
    trousseau ni les identifiants. Avec `-s workspace-write`, ses commandes lisaient
    `~/.ssh` et le trousseau chiffré (constaté le 27 oct.)."""
    home = Path.home()
    filesystem = {":root": "read", str(workspace.resolve()): "write",
                  str(temp_dir.resolve()): "write",
                  **{str(home / relative): "none" for relative in SANDBOX_SECRET_READS}}
    entries = ", ".join(f"{json.dumps(key)} = {json.dumps(value)}"
                        for key, value in filesystem.items())
    return ["-c", 'default_permissions="potato_writer"', "-c",
            "permissions={potato_writer={filesystem={" + entries + "},network={enabled=false}}}"]


def claude_writer_settings() -> dict[str, Any]:
    home = Path.home()
    return {
        "sandbox": {
            "enabled": True,
            "failIfUnavailable": True,
            "autoAllowBashIfSandboxed": True,
            "allowUnsandboxedCommands": False,
            "network": {"allowedDomains": []},
            "filesystem": {
                "denyWrite": [
                    *CLAUDE_SANDBOX_DEFAULT_WRITES,
                    *(str(home / relative) for relative in CLAUDE_SANDBOX_HOME_WRITES),
                ],
                "denyRead": [str(home / relative) for relative in SANDBOX_SECRET_READS],
            },
        },
    }


def claude_writer_arguments(permissions: frozenset[str] | set[str]) -> list[str]:
    """Outils d'un rédacteur Claude : édition toujours, Bash seulement pour exécuter.

    `--restricted` retire Bash tant que `--tools` ne le nomme pas : sans
    `execute_commands`, le rédacteur ne lance aucune commande.
    """

    tools = ["Read", "Glob", "Grep", "Edit", "Write"]
    if "execute_commands" in permissions:
        tools.append("Bash")
    return ["--tools", ",".join(tools),
            "--settings", json.dumps(claude_writer_settings(), separators=(",", ":"))]


def _build_command(
    invocation: RunnerInvocation,
    execution_context: ExecutionContext,
) -> tuple[list[str], dict[str, str] | None, bool]:
    profile = invocation.profile
    adapter = profile["adapter"]
    prompt_via_stdin = False
    environment_root = execution_context.log_dir / "environment"
    cache_dir = environment_root / "cache"
    temp_dir = environment_root / "tmp"
    cache_dir.mkdir(parents=True, exist_ok=True)
    temp_dir.mkdir(parents=True, exist_ok=True)
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(Path.home()),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "LC_ALL": os.environ.get("LC_ALL", "C.UTF-8"),
        "TMPDIR": str(temp_dir),
        "XDG_CACHE_HOME": str(cache_dir),
    }
    if "TERM" in os.environ:
        env["TERM"] = os.environ["TERM"]
    if "write_isolated_workspace" in execution_context.permissions:
        # Tout rédacteur, quel que soit son CLI : les commandes Python qu'il lance (tests,
        # scripts) n'écrivent aucun cache de bytecode dans le workspace et n'en lisent
        # aucun qui y aurait été déposé (R2 Codex le 15 oct., R3 Grok le 17 oct. : des
        # `__pycache__` hors périmètre, refusés à juste titre).
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONPYCACHEPREFIX"] = str(temp_dir / "pycache")

    if adapter == "claude":
        # Le CLI Claude résout son identifiant d'accès dans le trousseau du
        # système, sur le compte POSIX du processus. Sans `USER`, la
        # recherche porte sur un compte vide, elle ne trouve rien, et le CLI
        # se déclare déconnecté alors que l'identifiant existe. C'est la
        # seule variable que ce lanceur ajoute, et elle ne transporte aucun
        # secret : le trousseau reste le seul détenteur.
        account = _account_name()
        if account is not None:
            env["USER"] = account
        # Claude ignore TMPDIR pour son répertoire interne et utilise /tmp par
        # défaut. Lecteurs et rédacteurs doivent rester dans le répertoire du run.
        env["CLAUDE_CODE_TMPDIR"] = str(temp_dir)
        # Le CLI peut substituer un autre modèle en cours de tour (observé :
        # Opus 4.8 à la place de Fable 5.1 lors d'une sonde). Une réponse d'un
        # autre modèle est rejetée de toute façon : lecteurs, sondes et
        # rédacteurs échouent plutôt que de répondre avec un autre modèle.
        env["CLAUDE_CODE_NO_MODEL_FALLBACK"] = "1"
        writer = "write_isolated_workspace" in execution_context.permissions
        command = [
            "claude",
            "-p",
            "--safe-mode",
            "--restricted",
            "--permission-mode",
            # Lecture : tout ce qui n'est pas permis d'avance est refusé. Écriture :
            # les éditions sont acceptées, `--restricted` les confine au dossier
            # isolé (cwd) ; toute autre demande de permission est refusée.
            "acceptEdits" if writer else "dontAsk",
            "--permission-prompts",
            "none",
            # Le format JSON porte la réponse et `modelUsage` : le modèle
            # réellement servi devient une donnée enregistrée, pas une supposition.
            "--output-format",
            "json",
        ]
        if writer:
            command += claude_writer_arguments(execution_context.permissions)
        if profile["model"] != CLI_DEFAULT_MODEL:
            command += ["--model", str(profile["model"])]
        if invocation.ephemeral:
            command.append("--no-session-persistence")
        if profile.get("options", {}).get("single_trial_call"):
            # Le contenu autorisé peut dépasser la limite des arguments du système.
            prompt_via_stdin = True
        else:
            command.append(invocation.prompt)
    elif adapter == "codex" and is_qual_profile(profile):
        # Chemin dédié en lecture seule : aucune capacité d'écriture n'y est
        # qualifiée, une demande d'écriture est refusée plutôt qu'élargie.
        if execution_context.permissions - {"read_workspace"}:
            raise ValueError("the qualification access path is read-only")
        env["CODEX_HOME"] = str(potato_codex_qual_home())
        # Journaux du seul client HTTP : l'en-tête `openai-model` des réponses.
        env["RUST_LOG"] = served_confirmation.DIAGNOSTIC_FILTER
        command = codex_qual_command(str(profile["model"]), execution_context.workspace)
        prompt_via_stdin = True
    elif adapter == "codex":
        # Ce répertoire doit avoir sa propre session (`codex_login_command`).
        # Une copie de l'auth.json de l'opérateur partage son refresh token à
        # usage unique : la première rotation de l'un invalide l'autre.
        env["CODEX_HOME"] = str(potato_codex_home())
        writer = "write_isolated_workspace" in execution_context.permissions
        command = [
            "codex",
            "exec",
            "-m",
            profile["model"],
            "--ephemeral",
            *(codex_writer_permissions(execution_context.workspace, temp_dir) if writer
              else ["-s", "read-only"]),
            "-C",
            str(execution_context.workspace),
        ]
        # Le bac à sable reste celui décidé par les permissions ; seul le
        # contrôle « suis-je dans un dépôt Git » est levé, et uniquement
        # lorsque le workspace gouverné n'en est effectivement pas un.
        if not inside_git_repository(execution_context.workspace):
            command.append("--skip-git-repo-check")
        command.append("-")
        prompt_via_stdin = True
    elif adapter == "cursor" and "write_isolated_workspace" in execution_context.permissions:
        # Rédacteur : configuration propre au lancement (jamais celle de l'utilisateur),
        # bac à sable activé, réseau limité à une liste vide, approbations en liste
        # blanche vide. Jamais « Run Everything » (`--force`/`--yolo`) : il désactive le
        # bac à sable. Le confinement réel est constaté par la qualification d'écriture.
        if set(profile.get("options", {}).get("extra_args", [])) & CURSOR_WRITER_FORBIDDEN:
            raise ValueError("cursor writer: extra_args cannot reopen the sandbox")
        home, config_dir = prepare_cursor_writer(environment_root,
                                                 execution_context.workspace, temp_dir)
        env["CURSOR_CONFIG_DIR"] = str(config_dir)
        env["HOME"] = str(home)
        command = [
            "cursor-agent",
            "--trust",
            "--print",
            "--output-format",
            "stream-json",
            "--sandbox",
            "enabled",
            "--workspace",
            str(execution_context.workspace),
            "--model",
            profile["model"],
            invocation.prompt,
        ]
    elif adapter == "cursor":
        command = [
            "cursor-agent",
            "--trust",
            "--print",
            "--output-format",
            "stream-json",
            "--mode",
            "ask",
            "--model",
            profile["model"],
            invocation.prompt,
        ]
    else:
        raise ValueError(f"unknown runner adapter: {adapter}")

    extra_args = profile.get("options", {}).get("extra_args", [])
    if profile.get("options", {}).get("single_trial_call"):
        # L’essai explicitement borné n’autorise ni secours ni reprise du client.
        if extra_args:
            raise ValueError("single trial refuses extra argument overrides")
        if adapter == "claude":
            env.update(CLAUDE_CODE_MAX_RETRIES="0", CLAUDE_CODE_NONSTREAMING_TIMEOUT_RETRIES="0",
                       CLAUDE_CODE_NO_MODEL_FALLBACK="1", CLAUDE_CODE_MAX_TURNS="1")
            command.extend(["--tools", "", "--max-turns", "1"])
        elif adapter == "codex":
            # Codex réserve l'identifiant intégré « openai ». Cette configuration
            # locale conserve OpenAI et sa session, avec les reprises désactivées.
            command.extend(["-c", 'model_provider="potato_trial_openai"',
                            "-c", 'model_providers.potato_trial_openai={name="OpenAI", wire_api="responses", '
                            'requires_openai_auth=true, supports_websockets=true, '
                            'request_max_retries=0, stream_max_retries=0}'])
    command.extend(extra_args)
    return command, env, prompt_via_stdin


# Seules permissions admises pour un lancement isolé : lecture des sources et sorties
# de lecture. Un rédacteur garde les bacs à sable propres à son CLI.
ISOLATED_READ_PERMISSIONS = frozenset({"read_workspace", "structured_output", "review", "judge"})


class LaunchConfinementError(ValueError, RuntimeError):
    """La frontière de lecture ne peut pas être posée : rien n'est lancé.

    Hérite des deux types que levait déjà le confinement (refus de configuration,
    Seatbelt absent) : les appelants existants les rattrapent à l'identique."""


def launch_kind(permissions) -> str:
    """« writer » ou « reader », même règle que les runs ; tout autre ensemble est refusé
    (fermé par défaut : jamais de lancement non confiné par élimination)."""
    permissions = frozenset(permissions)
    if "write_isolated_workspace" in permissions:
        return "writer"
    if "read_workspace" in permissions and permissions <= ISOLATED_READ_PERMISSIONS:
        return "reader"
    raise ValueError(f"unclassified launch permissions: {sorted(permissions)}")


def prepare_launch_command(
    invocation: RunnerInvocation,
    execution_context: ExecutionContext,
) -> tuple[list[str], dict[str, str] | None, bool]:
    """Commande et environnement d'un lancement, confinés s'il est isolé.

    Seule source de la préparation : `start` (runs) et le contrôle de connexion
    (`model_probe`, via `prepared_launch`) l'appellent. Aucun repli non confiné."""
    command, env, prompt_via_stdin = _build_command(invocation, execution_context)
    if execution_context.isolated_sources:
        if execution_context.permissions - ISOLATED_READ_PERMISSIONS:
            raise ValueError("isolated source execution must be read-only")
        from source_confinement import confine_readonly
        try:
            command = confine_readonly(command, env, execution_context, invocation.profile)
        except (ValueError, RuntimeError) as error:
            raise LaunchConfinementError(str(error)) from error
    return command, env, prompt_via_stdin


@dataclass(frozen=True)
class PreparedLaunch:
    command: list[str]
    env: dict[str, str] | None
    prompt_via_stdin: bool
    pass_fds: tuple[int, ...]


@contextmanager
def prepared_launch(invocation: RunnerInvocation, execution_context: ExecutionContext):
    """Préparation complète d'un lancement hors run (contrôle de connexion) : commande
    confinée et session isolée, mêmes fonctions que `start`. Les descripteurs et le
    verrou de session sont fermés à la sortie, exception comprise ; le retrait de la
    session enregistrée reste à `writer_launch_finished`, comme pour un run."""
    command, env, prompt_via_stdin = prepare_launch_command(invocation, execution_context)
    with isolated_session(invocation.profile, env,
                          isolated=execution_context.isolated_sources) as (launch_env, fds):
        yield PreparedLaunch(list(command), launch_env, prompt_via_stdin, tuple(fds))


def start(
    invocation: RunnerInvocation,
    execution_context: ExecutionContext,
) -> RunnerHandle:
    from policy import authorize

    token = execution_context.admission_token
    validate_admission_token(
        token, invocation.profile.get("id"), execution_context.permissions,
        execution_context.governor_path,
        allowed_classes=frozenset({"work", "planning", "adhoc", "mandatory_review"}),
    )

    authorize(
        invocation.profile,
        execution_context.permissions,
        requested_capabilities=execution_context.permissions,
    )
    if (execution_context.isolated_sources and invocation.profile["adapter"] == "claude"
            and invocation.profile.get("options", {}).get("single_trial_call")):
        # Un seul tour sans outils exige les sources elles-mêmes, pas leur seul inventaire.
        # Les reprises et les permissions restent inchangées ; la lecture échoue avant lancement.
        from local_sources import inline_source_prompt
        invocation = replace(invocation, prompt=inline_source_prompt(
            invocation.prompt, execution_context.workspace))
    execution_context.log_dir.mkdir(parents=True, exist_ok=True)
    stdout_path = execution_context.log_dir / "stdout.log"
    stderr_path = execution_context.log_dir / "stderr.log"
    command, env, prompt_via_stdin = prepare_launch_command(invocation, execution_context)
    # Fichiers temporaires sans nom : les octets bruts ne sont jamais
    # conservés sous les chemins de preuve avant expurgation.
    stdout_stream = tempfile.TemporaryFile(mode="w+b", dir=execution_context.log_dir)
    stderr_stream = tempfile.TemporaryFile(mode="w+b", dir=execution_context.log_dir)
    lease_fd = None
    try:
        popen_options: dict[str, Any] = {}
        if os.name == "posix" and execution_context.workspace.parent.name == "readonly":
            lease_path = execution_context.workspace.parent.parent / "leases" / execution_context.workspace.name
            if lease_path.is_file():
                lease_fd = os.open(lease_path, os.O_RDONLY)
                fcntl.flock(lease_fd, fcntl.LOCK_EX)
                popen_options["pass_fds"] = (lease_fd,)
        with isolated_session(invocation.profile, env, isolated=execution_context.isolated_sources) as (launch_env, auth_fds):
            if auth_fds:
                popen_options["pass_fds"] = (*popen_options.get("pass_fds", ()), *auth_fds)
            claim_admission_token(
                token, execution_context.governor_path,
                allowed_classes=frozenset({"work", "planning", "adhoc", "mandatory_review"}),
            )
            process = subprocess.Popen(
                command,
                cwd=execution_context.workspace,
                stdin=subprocess.PIPE if prompt_via_stdin else None,
                stdout=stdout_stream,
                stderr=stderr_stream,
                text=True,
                env=launch_env,
                start_new_session=True,
                **popen_options,
            )
        # Le lancement réel est inscrit avant tout traitement du résultat.
        ledger = sqlite3.connect(execution_context.governor_path, timeout=30)
        try:
            ledger.execute("PRAGMA busy_timeout=30000")
            ledger.execute("BEGIN IMMEDIATE")
            ledger.execute(
                """INSERT INTO metric_observations
                   (reservation_id,root_run_id,metric,value_json,observed_at)
                   VALUES (?,?,?,?,?)""",
                (token.reservation_id, token.root_run_id, "process_started",
                 json.dumps(process.pid), datetime.now(UTC).isoformat()),
            )
            ledger.commit()
        except Exception:
            ledger.rollback()
            process.terminate()
            process.wait(timeout=5)
            raise
        finally:
            ledger.close()
        if prompt_via_stdin and process.stdin is not None:
            process.stdin.write(invocation.prompt)
            process.stdin.close()
    except Exception:
        stdout_stream.close()
        stderr_stream.close()
        # Lancement avorté : la politique posée pour lui ne reste pas dans le workspace.
        writer_launch_finished(execution_context, invocation.profile)
        raise
    finally:
        if lease_fd is not None:
            os.close(lease_fd)

    return RunnerHandle(
        profile=invocation.profile,
        process=process,
        stdout_path=stdout_path,
        stderr_path=stderr_path,
        stdout_stream=stdout_stream,
        stderr_stream=stderr_stream,
        execution_context=execution_context,
    )


def validate_admission_token(
    token: AdmissionToken | None,
    profile_id: str | None,
    permissions: frozenset[str],
    governor_path: Path | None,
    *,
    allowed_classes: frozenset[str] | None = None,
) -> None:
    if not isinstance(token, AdmissionToken) or token.expires_at <= time.time():
        raise PermissionError("a live AdmissionToken is required")
    if token.profile_id != profile_id or token.permissions != permissions or governor_path is None:
        raise PermissionError("AdmissionToken does not match invocation")
    try:
        connection = sqlite3.connect(
            f"file:{governor_path}?mode=ro", uri=True
        )
        try:
            reservation = connection.execute(
                "SELECT root_run_id,profile_id,state,class FROM reservations WHERE id=?",
                (token.reservation_id,),
            ).fetchone()
        finally:
            connection.close()
    except sqlite3.Error as error:
        raise PermissionError("AdmissionToken reservation is unavailable") from error
    if (reservation is None or reservation[:3] !=
            (token.root_run_id, token.profile_id, "proposed")):
        raise PermissionError("AdmissionToken has no live reservation")
    if allowed_classes is not None and reservation[3] not in allowed_classes:
        raise PermissionError("AdmissionToken reservation class is invalid")


def claim_admission_token(
    token: AdmissionToken, governor_path: Path, *,
    allowed_classes: frozenset[str] | None = None,
) -> None:
    validate_admission_token(
        token, token.profile_id, token.permissions, governor_path,
        allowed_classes=allowed_classes,
    )
    # BEGIN IMMEDIATE rend l'usage du jeton exclusif entre processus.
    claim = sqlite3.connect(governor_path, timeout=30)
    try:
        claim.execute("PRAGMA busy_timeout=30000")
        claim.execute("BEGIN IMMEDIATE")
        cursor = claim.execute(
            """UPDATE reservations SET launch_claimed_at=?
               WHERE id=? AND state='proposed' AND launch_claimed_at IS NULL""",
            (datetime.now(UTC).isoformat(), token.reservation_id),
        )
        if cursor.rowcount != 1:
            raise PermissionError("AdmissionToken has already been used")
        claim.commit()
    except Exception:
        claim.rollback()
        raise
    finally:
        claim.close()


def poll(handle: RunnerHandle) -> RunnerResult:
    if handle.result is not None:
        return handle.result

    exit_code = handle.process.poll()
    if exit_code is None:
        _materialize_logs(handle)
        return RunnerResult("running", None, None, None, str(handle.stdout_path), {})

    (safe_stdout, safe_stderr, stdout_truncated, stderr_truncated,
     served) = _materialize_logs(handle)
    handle.stdout_stream.close()
    handle.stderr_stream.close()
    result = normalize_result(
        adapter=handle.profile["adapter"],
        auth_ref=handle.profile.get("auth_ref"),
        exit_code=exit_code,
        stdout=safe_stdout,
        stderr=safe_stderr,
        raw_log_path=handle.stdout_path,
        metadata={
            "profile_id": handle.profile["id"],
            "provider": handle.profile["adapter"],
            "family": handle.profile["family"],
            "model": handle.profile["model"],
            "cli_version": _cli_version(str(handle.profile["adapter"])),
            "stderr_log_path": str(handle.stderr_path),
            "stdout_truncated": stdout_truncated,
            "stderr_truncated": stderr_truncated,
        },
        served=served,
    )
    # Identité du modèle servi, établie à chaque appel du run et pas seulement au
    # contrôle de connexion : un autre modèle n'est jamais pris pour celui demandé.
    from model_probe import served_identity

    result.metadata["served_identity"] = served_identity(handle.profile, result.metadata)
    if (handle.profile.get("adapter") == "cursor" and handle.execution_context is not None
            and handle.execution_context.isolated_sources):
        succeeded, failed = cursor_source_reads(safe_stdout)
        result.metadata["source_reads"] = {"succeeded": succeeded, "failed": failed}
        if failed and not succeeded and result.technical_status == "completed":
            # Réel (2 nov.) : chaque lecture de Grok échouait et sa relecture était
            # comptée comme une vérification. Sans aucun accès effectif aux sources,
            # le lancement ne vaut rien comme vérification : échec, jamais un succès.
            result = RunnerResult(
                "failed", result.final_output, exit_code, "source_access_failed",
                result.raw_log_path, {**result.metadata, "source_access": "none"})
    if handle.execution_context is not None:
        # Avant toute mise en cache : une vérification impossible est un refus, jamais
        # un succès déjà retenu.
        try:
            problem = writer_launch_finished(handle.execution_context, handle.profile)
        except OSError as error:
            problem = f"sandbox_policy_tampered: policy check failed ({type(error).__name__})"
        if problem is not None:
            result = RunnerResult(
                "failed", result.final_output, exit_code, "sandbox_policy_tampered",
                result.raw_log_path, {**result.metadata, "sandbox_policy": problem})
    handle.result = result
    return handle.result


def _materialize_logs(handle: RunnerHandle) -> tuple[
        str, str, bool, bool, served_confirmation.ServedConfirmation | None]:
    # pread ne déplace pas le curseur partagé avec le processus enfant.
    stdout, stdout_truncated = read_bounded_stream(handle.stdout_stream)
    stderr, stderr_truncated = read_bounded_stream(handle.stderr_stream)
    served = None
    if is_qual_profile(handle.profile):
        # Journaux bruts du client : lus ici, jamais écrits sous les preuves.
        streams = served_confirmation.split_streams(stdout, stderr,
                                                    stderr_truncated=stderr_truncated)
        stdout, stderr, served = streams.final_text, streams.error_text, streams.confirmation
    safe_stdout, redacted_stdout_truncated = bound_text(redact_sensitive(stdout))
    safe_stderr, redacted_stderr_truncated = bound_text(redact_sensitive(stderr))
    stdout_truncated |= redacted_stdout_truncated
    stderr_truncated |= redacted_stderr_truncated
    handle.stdout_path.write_text(safe_stdout, encoding="utf-8")
    handle.stderr_path.write_text(safe_stderr, encoding="utf-8")
    return safe_stdout, safe_stderr, stdout_truncated, stderr_truncated, served


def stop(handle: RunnerHandle, force: bool = False) -> RunnerResult:
    current = poll(handle)
    if current.technical_status != "running":
        return current

    termination_signal = signal.SIGKILL if force else signal.SIGTERM
    try:
        os.killpg(handle.process.pid, termination_signal)
    except (ProcessLookupError, PermissionError):
        if force:
            handle.process.kill()
        else:
            handle.process.terminate()
    return poll(handle)


def run_agent(agent, prompt, workspace, capability):
    # L'ancienne CLI entre dans la même composition admise que potato.py.
    from potato import run as run_legacy

    _, code, stdout, stderr = run_legacy(agent, prompt, workspace, capability)
    if stdout:
        print(stdout, end="")
    if stderr:
        print(stderr, file=sys.stderr, end="")
    raise SystemExit(code)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("agent", choices=["claude", "codex", "grok"])
    parser.add_argument("prompt")
    parser.add_argument("--workspace", default=".")
    parser.add_argument(
        "--capability",
        choices=["read_only", "write_workspace"],
        default="read_only",
    )
    args = parser.parse_args()

    run_agent(args.agent, args.prompt, args.workspace, args.capability)


if __name__ == "__main__":
    main()
