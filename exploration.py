"""Exploration gouvernée des profils auto-qualifiés, rangée dans le dossier runtime.

Un profil admis par l'auto-qualification n'a aucune note déclarée et aucune mesure :
classé derrière les profils établis, il ne recevait jamais de rôle, donc jamais de
preuve. L'exploration lui réserve UNE place de candidat (producteur), sans appel
supplémentaire : elle remplace la dernière place d'un plan qui en compte au moins
trois, si bien que deux producteurs établis restent toujours en production. Le
plan avec cette place n'est retenu que s'il garde l'indépendance du juge obtenue sans
elle ; sinon le plan du moteur sans exploration s'applique tel quel.

Garanties :
- désactivée par défaut ; activation explicite (`potato models exploration enable`),
  datée et limitée à 30 jours ; un fichier absent, invalide ou expiré l'éteint ;
- seuls les profils admis et non expirés de l'auto-qualification participent ; ils
  rejoignent alors les pools par fournisseur (sinon : seulement nommés) ;
- un profil auto-qualifié ne tient jamais un rôle de garant (juge, vérificateur,
  relecture), ni la synthèse, ni l'écriture, exploration active ou non : ses
  capacités d'écriture ne sont pas qualifiables et la nouveauté n'est pas une preuve ;
- un candidat n'est jugé que par le juge établi et vérifié par les recettes
  officielles : ses résultats sont mesurés comme ceux de tout candidat ;
- une fois mesuré, le profil ne bénéficie plus de la place réservée : il est classé
  par ses mesures comme les autres ;
- indisponible au contrôle de connexion, il est retiré du plan et le run continue
  avec les profils établis.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Mapping

from durability import sync_canonical_file

SCHEMA = "potato.exploration_policy.v1"
FILE_NAME = "exploration.json"
MAX_ACTIVATION_DAYS = 30
# Une seule place d'exploration par plan : fixe dans ce lot.
MAX_EXPLORERS_PER_PLAN = 1


class ExplorationPolicyError(ValueError):
    pass


def default_policy() -> dict[str, Any]:
    return {"schema": SCHEMA, "enabled": False, "activated_at": None, "expires_at": None,
            "max_explorers_per_plan": MAX_EXPLORERS_PER_PLAN}


def policy_path(runtime_root: str | Path) -> Path:
    return Path(runtime_root) / FILE_NAME


def _instant(value: Any, name: str) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 64:
        raise ExplorationPolicyError(f"{name}: timestamp expected")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise ExplorationPolicyError(f"{name}: invalid timestamp") from error
    if parsed.tzinfo is None:
        raise ExplorationPolicyError(f"{name}: timezone required")
    return parsed


def validate_policy(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict) or set(payload) != set(default_policy()):
        raise ExplorationPolicyError(f"policy: keys must be {sorted(default_policy())}")
    if payload["schema"] != SCHEMA:
        raise ExplorationPolicyError("unsupported exploration policy schema")
    if type(payload["enabled"]) is not bool:
        raise ExplorationPolicyError("enabled must be a boolean")
    if payload["max_explorers_per_plan"] != MAX_EXPLORERS_PER_PLAN:
        raise ExplorationPolicyError("max_explorers_per_plan is fixed to 1")
    activated = _instant(payload["activated_at"], "activated_at")
    expires = _instant(payload["expires_at"], "expires_at")
    if payload["enabled"]:
        if activated is None or expires is None or expires <= activated:
            raise ExplorationPolicyError("an enabled policy needs activated_at < expires_at")
        if expires - activated > timedelta(days=MAX_ACTIVATION_DAYS):
            raise ExplorationPolicyError(f"activation longer than {MAX_ACTIVATION_DAYS} days")
    return payload


def load_policy(runtime_root: str | Path) -> dict[str, Any]:
    """Politique validée ; absente : politique par défaut (désactivée)."""
    try:
        raw = policy_path(runtime_root).read_bytes()
    except FileNotFoundError:
        return default_policy()
    try:
        payload = json.loads(raw)
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise ExplorationPolicyError("invalid exploration policy JSON") from error
    return validate_policy(payload)


def inactive_reason(policy: Mapping[str, Any], now: datetime) -> str | None:
    if not policy["enabled"]:
        return "exploration_disabled"
    expires = _instant(policy["expires_at"], "expires_at")
    if expires is None or expires <= now:
        return "exploration_expired"
    return None


def active(runtime_root: str | Path, now: datetime | None = None) -> bool:
    """Exploration autorisée à cet instant ; toute erreur de lecture l'éteint."""
    try:
        policy = load_policy(runtime_root)
    except (ExplorationPolicyError, OSError):
        return False
    return inactive_reason(policy, now or datetime.now(UTC)) is None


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
    if type(days) is not int or not 1 <= days <= MAX_ACTIVATION_DAYS:
        raise ExplorationPolicyError(f"days must be an integer between 1 and {MAX_ACTIVATION_DAYS}")
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    policy = {**default_policy(), "enabled": True, "activated_at": moment.isoformat(),
              "expires_at": (moment + timedelta(days=days)).isoformat()}
    write_policy(runtime_root, policy)
    return policy


def disable(runtime_root: str | Path) -> dict[str, Any]:
    policy = default_policy()
    write_policy(runtime_root, policy)
    return policy


def is_explorer(profile: Mapping[str, Any]) -> bool:
    """Profil auto-qualifié : candidat seulement, jamais garant, synthèse ni rédacteur."""
    return bool((profile.get("options") or {}).get("auto_qualified"))
