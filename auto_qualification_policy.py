"""Politique d'auto-qualification, rangée dans le dossier runtime.

Désactivée par défaut : sans fichier, ou avec un fichier invalide, rien n'est
qualifié. L'activation est explicite (`potato models policy enable`), datée
et limitée dans le temps.

Les plafonds se règlent vers le bas, jamais au-delà des maximums de ce lot :
13 appels par candidat (12 prévus + 1 relance comptée), 26 par campagne,
36 sur une fenêtre glissante de 24 h, une seule relance d'infrastructure par
candidat, concurrence 1. Aucune capacité d'écriture n'est qualifiable, et les
profils admis n'entrent pas dans les pools par fournisseur
(`join_provider_pools` reste faux).

Le déclenchement automatique (`auto_trigger`) est un interrupteur distinct,
faux par défaut : activer la politique n'autorise que les campagnes lancées
par l'opérateur. Une politique écrite avant ce champ se lit sans
déclenchement automatique (le fichier n'est pas réécrit pour autant).
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from durability import sync_canonical_file
from inventory_qualification import QUALIFIABLE

SCHEMA = "potato.auto_qualification_policy.v1"
FILE_NAME = "auto_qualification.json"
QUAL_ACCESS_PATH = "codex@codex-potato-qual"
MAX_ACTIVATION_DAYS = 30
CEILINGS = {"max_calls_per_candidate": 13, "max_calls_per_campaign": 26,
            "max_calls_per_window": 36, "window_hours": 24,
            "max_candidates_per_campaign": 2}
FLOORS = {"window_hours": 24}
DURATION_CEILINGS = {"candidate_minutes": 45, "campaign_minutes": 90,
                     "call_timeout_seconds": 180}


class PolicyError(ValueError):
    pass


def default_policy() -> dict[str, Any]:
    return {
        "schema": SCHEMA, "enabled": False, "activated_at": None, "expires_at": None,
        "allowed": {"access_paths": [QUAL_ACCESS_PATH], "model_include": ["*"],
                    "model_exclude": [], "require_listed_visibility": True,
                    "reject_unsupported_in_api": True},
        "capabilities": list(QUALIFIABLE), "writer_capabilities": False,
        "budget": dict(CEILINGS),
        "durations": dict(DURATION_CEILINGS),
        "concurrency": 1,
        "retry": {"infra_retries": 1, "backoff_seconds": 60},
        "stop": {"after_candidate_failures": 2, "after_infra_failures": 3},
        "cooldown_days": 7, "max_attempts_per_candidate_30d": 2,
        "requalify_after_days": 30, "join_provider_pools": False,
        "auto_trigger": False,
    }


def policy_path(runtime_root: str | Path) -> Path:
    return Path(runtime_root) / FILE_NAME


def _instant(value: Any, name: str) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 64:
        raise PolicyError(f"{name}: timestamp expected")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise PolicyError(f"{name}: invalid timestamp") from error
    if parsed.tzinfo is None:
        raise PolicyError(f"{name}: timezone required")
    return parsed


def _integer(value: Any, name: str, low: int, high: int) -> None:
    if type(value) is not int or not low <= value <= high:
        raise PolicyError(f"{name} must be an integer between {low} and {high}")


def _keys(value: Any, expected: set[str], name: str) -> None:
    if not isinstance(value, dict) or set(value) != expected:
        raise PolicyError(f"{name}: keys must be {sorted(expected)}")


def validate_policy(payload: Any) -> dict[str, Any]:
    reference = default_policy()
    _keys(payload, set(reference), "policy")
    if payload["schema"] != SCHEMA:
        raise PolicyError("unsupported policy schema")
    if type(payload["enabled"]) is not bool:
        raise PolicyError("enabled must be a boolean")
    activated = _instant(payload["activated_at"], "activated_at")
    expires = _instant(payload["expires_at"], "expires_at")
    if payload["enabled"]:
        if activated is None or expires is None or expires <= activated:
            raise PolicyError("an enabled policy needs activated_at < expires_at")
        if expires - activated > timedelta(days=MAX_ACTIVATION_DAYS):
            raise PolicyError(f"activation longer than {MAX_ACTIVATION_DAYS} days")
    allowed = payload["allowed"]
    _keys(allowed, set(reference["allowed"]), "allowed")
    paths = allowed["access_paths"]
    if not isinstance(paths, list) or not paths or set(paths) - {QUAL_ACCESS_PATH}:
        raise PolicyError(f"only {QUAL_ACCESS_PATH} can be auto-qualified")
    for key in ("model_include", "model_exclude"):
        patterns = allowed[key]
        if not isinstance(patterns, list) or len(patterns) > 32 or not all(
                isinstance(item, str) and 0 < len(item) <= 128 for item in patterns):
            raise PolicyError(f"allowed.{key} must be a short list of patterns")
    for key in ("require_listed_visibility", "reject_unsupported_in_api"):
        if allowed[key] is not True:
            raise PolicyError(f"allowed.{key} cannot be relaxed")
    capabilities = payload["capabilities"]
    if not isinstance(capabilities, list) or not set(capabilities) <= set(QUALIFIABLE) \
            or not {"read_workspace", "structured_output"} <= set(capabilities):
        raise PolicyError("capabilities must include the base and stay read-only")
    if payload["writer_capabilities"] is not False:
        raise PolicyError("writer capabilities are not qualifiable in this lot")
    _keys(payload["budget"], set(CEILINGS), "budget")
    for key, ceiling in CEILINGS.items():
        _integer(payload["budget"][key], f"budget.{key}", FLOORS.get(key, 1), ceiling)
    _keys(payload["durations"], set(DURATION_CEILINGS), "durations")
    for key, ceiling in DURATION_CEILINGS.items():
        _integer(payload["durations"][key], f"durations.{key}", 1, ceiling)
    if payload["concurrency"] != 1:
        raise PolicyError("concurrency is fixed to 1")
    _keys(payload["retry"], {"infra_retries", "backoff_seconds"}, "retry")
    _integer(payload["retry"]["infra_retries"], "retry.infra_retries", 0, 1)
    _integer(payload["retry"]["backoff_seconds"], "retry.backoff_seconds", 0, 600)
    _keys(payload["stop"], {"after_candidate_failures", "after_infra_failures"}, "stop")
    _integer(payload["stop"]["after_candidate_failures"], "stop.after_candidate_failures", 1, 2)
    _integer(payload["stop"]["after_infra_failures"], "stop.after_infra_failures", 1, 3)
    _integer(payload["cooldown_days"], "cooldown_days", 1, 365)
    _integer(payload["max_attempts_per_candidate_30d"], "max_attempts_per_candidate_30d", 1, 2)
    _integer(payload["requalify_after_days"], "requalify_after_days", 1, 30)
    if payload["join_provider_pools"] is not False:
        raise PolicyError("join_provider_pools stays false in this lot")
    if type(payload["auto_trigger"]) is not bool:
        raise PolicyError("auto_trigger must be a boolean")
    return payload


def digest(policy: dict[str, Any]) -> str:
    encoded = json.dumps(policy, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def load_policy(runtime_root: str | Path) -> dict[str, Any]:
    """Politique validée ; absente : politique par défaut (désactivée)."""
    path = policy_path(runtime_root)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return default_policy()
    try:
        payload = json.loads(raw)
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise PolicyError("invalid policy JSON") from error
    if isinstance(payload, dict) and "auto_trigger" not in payload:
        # Politique antérieure au déclenchement automatique : il reste éteint.
        payload = {**payload, "auto_trigger": False}
    return validate_policy(payload)


def inactive_reason(policy: dict[str, Any], now: datetime) -> str | None:
    if not policy["enabled"]:
        return "policy_disabled"
    expires = _instant(policy["expires_at"], "expires_at")
    if expires is None or expires <= now:
        return "policy_expired"
    return None


def model_allowed(policy: dict[str, Any], model: str) -> bool:
    allowed = policy["allowed"]
    if not any(fnmatch.fnmatchcase(model, item) for item in allowed["model_include"]):
        return False
    return not any(fnmatch.fnmatchcase(model, item) for item in allowed["model_exclude"])


def write_policy(runtime_root: str | Path, policy: dict[str, Any]) -> Path:
    path = policy_path(runtime_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = (json.dumps(validate_policy(policy), indent=2, sort_keys=True,
                          ensure_ascii=False) + "\n").encode("utf-8")
    with tempfile.NamedTemporaryFile("wb", dir=path.parent, prefix=f".{path.name}.",
                                     delete=False) as stream:
        stream.write(encoded)
        stream.flush()
        os.fsync(stream.fileno())
        temporary = stream.name
    os.replace(temporary, path)
    sync_canonical_file(path)
    return path


def enable(runtime_root: str | Path, *, days: int, now: datetime | None = None) -> dict[str, Any]:
    _integer(days, "days", 1, MAX_ACTIVATION_DAYS)
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    try:
        policy = load_policy(runtime_root)
    except PolicyError:
        policy = default_policy()
    policy.update(enabled=True, activated_at=moment.isoformat(),
                  expires_at=(moment + timedelta(days=days)).isoformat())
    write_policy(runtime_root, policy)
    return policy


def set_auto_trigger(runtime_root: str | Path, value: bool) -> dict[str, Any]:
    """Allume ou éteint le seul déclenchement automatique ; l'activation, son
    échéance et les restrictions restent telles quelles. Une politique invalide
    n'est jamais remplacée en silence."""
    policy = load_policy(runtime_root)
    policy.update(auto_trigger=bool(value))
    write_policy(runtime_root, policy)
    return policy


def disable(runtime_root: str | Path) -> dict[str, Any]:
    try:
        policy = load_policy(runtime_root)
    except PolicyError:
        policy = default_policy()
    policy.update(enabled=False)
    write_policy(runtime_root, policy)
    return policy
