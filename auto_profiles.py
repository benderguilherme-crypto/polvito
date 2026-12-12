"""Profils admissibles construits en mémoire depuis l'inventaire qualifié.

Rien n'est écrit : router.json reste inchangé, et ces profils sont ignorés
quand l'opérateur fournit son propre inventaire (`--profiles`). Ils rejoignent
les pools par fournisseur seulement quand la politique d'exploration est active
(`exploration`), et ne tiennent alors qu'un rôle de candidat. Un profil
utilise exactement le chemin testé (`codex@codex-potato-qual` : son dossier
Codex, sa session, sa configuration `qual`), jamais celui de production.

Identifiant : `auto-codex-qual-<modèle>-<empreinte>` ; l'empreinte couvre la
preuve qui l'admet. Une nouvelle qualification produit donc un nouvel
identifiant : un pool explicite, un pool de session ou un run déjà lancé qui
nomme l'ancien n'est jamais réorienté en silence ; il est refusé à la reprise
si son profil n'est plus admissible.

Capacités : `validated` seulement pour une capacité prouvée par la campagne
qui admet le profil ; `rejected` si elle a été testée et a échoué ; sinon
`untested`. Aucune capacité d'écriture. Aucun score déclaré ni hérité
(`qualifications` vide) : le classement repart des seules mesures réelles.
La configuration est indépendante du workspace (`:project_roots`) : utiliser
le profil dans un autre workspace ne l'invalide pas.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Mapping

import auto_qualification_plan as planning
import runner
from auto_qualification_policy import QUAL_ACCESS_PATH, PolicyError, load_policy
from codex_qual_config import config_digest
from inventory_qualification import QUALIFIABLE
from model_inventory import InventoryError, load_inventory
from policy import TECHNICAL_CAPABILITIES, validate_profile

PREFIX = "auto-codex-qual-"
_SLUG = re.compile(r"[^a-z0-9.]+")


def _evidence_digest(entry: Mapping[str, Any]) -> str:
    qualification = entry["evidence"]["qualification"]
    material = {"candidate_id": entry["candidate_id"], "campaign_id": qualification["campaign_id"],
                "capabilities": qualification["capabilities"],
                "config_sha256": qualification["config_sha256"],
                "client_version": qualification["client_version"],
                "cases_version": qualification["cases_version"]}
    encoded = json.dumps(material, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def served_identity(entry: Mapping[str, Any]) -> str:
    probe = entry["evidence"].get("probe") or {}
    return ("provider_confirmed" if probe.get("served_model_source") == "provider"
            and probe.get("provider_confirmed_models") else "unconfirmed")


def identity_line(profile: Mapping[str, Any]) -> str | None:
    """Texte sobre pour un profil auto-qualifié ; None pour les autres profils."""
    auto = (profile.get("options") or {}).get("auto_qualification")
    if not auto:
        return None
    confirmed = auto.get("served_identity") == "provider_confirmed"
    return (f"modèle demandé : {profile['model']} ; identité fournisseur "
            + ("confirmée" if confirmed else "non confirmée"))


def profile_id(entry: Mapping[str, Any]) -> str:
    slug = _SLUG.sub("-", entry["model"].casefold()).strip("-")[:60] or "model"
    return f"{PREFIX}{slug}-{_evidence_digest(entry)[:10]}"


def _states(entry: Mapping[str, Any]) -> dict[str, str]:
    qualification = entry["evidence"]["qualification"]
    states = {name: "untested" for name in TECHNICAL_CAPABILITIES | {"review", "judge"}}
    for name in QUALIFIABLE:
        item = qualification["capabilities"][name]
        if item["result"] == "passed" and item["campaign_id"] == qualification["campaign_id"]:
            states[name] = "validated"
        elif item["result"] == "failed":
            states[name] = "rejected"
    return states


def build_profile(entry: Mapping[str, Any], *, expires_at: str,
                  join_provider_pools: bool) -> dict[str, Any]:
    qualification = entry["evidence"]["qualification"]
    profile = {
        "id": profile_id(entry), "adapter": "codex", "model": entry["model"],
        "family": "openai", "auth_ref": runner.QUAL_AUTH_REF,
        "options": {
            "available": True, "provider_label": "OpenAI (auto-qualifié)",
            "model_label": entry["model"], "auto_qualified": True,
            "join_provider_pools": join_provider_pools,
            # Même client Codex, mêmes crédits limités que le profil de production.
            "scarce_credits": True,
            "quota": {"max_concurrency": 1, "account_max_concurrency": 4,
                      "max_retries": 1, "backoff_seconds": 1},
            "qualifications": {},
            "auto_qualification": {
                "candidate_id": entry["candidate_id"],
                "campaign_id": qualification["campaign_id"],
                "completed_at": qualification["completed_at"], "expires_at": expires_at,
                "config_sha256": qualification["config_sha256"],
                "client_version": qualification["client_version"],
                "cases_version": qualification["cases_version"],
                # Hors de l'empreinte de l'identifiant : « provider_confirmed »
                # seulement si le probe admis porte la déclaration du fournisseur.
                "served_identity": served_identity(entry),
            },
        },
        "capabilities": _states(entry),
    }
    validate_profile(profile)
    return profile


def admissible_profiles(runtime_root: str | Path, *, now: datetime | None = None,
                        qual_home: Path | None = None) -> dict[str, dict[str, Any]]:
    """Profils admissibles à cet instant ; toute erreur de lecture n'en donne aucun."""
    moment = now or datetime.now(UTC)
    try:
        current = load_inventory(runtime_root)
        policy = load_policy(runtime_root)
    except (InventoryError, PolicyError, OSError):
        return {}
    candidates = [entry for entry in current["entries"]
                  if entry["access_path"] == QUAL_ACCESS_PATH
                  and entry["qualification_state"] == "admissible"]
    if not candidates:
        return {}
    digest = config_digest(qual_home or runner.potato_codex_qual_home())
    requalify = timedelta(days=policy["requalify_after_days"])
    # Politique d'exploration active : les profils admis rejoignent les pools par
    # fournisseur, comme candidats seulement (`exploration`). Sinon : nommés seulement.
    from exploration import active as exploration_active

    joins = exploration_active(runtime_root, moment)
    profiles: dict[str, dict[str, Any]] = {}
    for entry in candidates:
        if planning.expiry_reason(entry, current, moment, config_sha256=digest,
                                  requalify_after=requalify) is not None:
            continue
        completed = datetime.fromisoformat(
            entry["evidence"]["qualification"]["completed_at"].replace("Z", "+00:00"))
        profile = build_profile(entry, expires_at=(completed + requalify).isoformat(),
                                join_provider_pools=joins)
        profiles[profile["id"]] = profile
    return profiles


def expiry_report(runtime_root: str | Path, *, now: datetime | None = None,
                  qual_home: Path | None = None) -> list[tuple[str, str | None]]:
    """(candidat, motif d'expiration ou None) pour chaque candidat admis : affichage."""
    moment = now or datetime.now(UTC)
    try:
        current = load_inventory(runtime_root)
        policy = load_policy(runtime_root)
    except (InventoryError, PolicyError, OSError):
        return []
    digest = config_digest(qual_home or runner.potato_codex_qual_home())
    requalify = timedelta(days=policy["requalify_after_days"])
    return [(entry["candidate_id"],
             planning.expiry_reason(entry, current, moment, config_sha256=digest,
                                    requalify_after=requalify))
            for entry in current["entries"]
            if entry["access_path"] == QUAL_ACCESS_PATH
            and entry["qualification_state"] == "admissible"]


def extend_registry(registry: Any, profiles: Mapping[str, Mapping[str, Any]]) -> Any:
    """Ajoute les profils auto au registre actif, sans toucher aux autres entrées."""
    if not profiles:
        return registry
    from registry import lift_router_json

    lifted = lift_router_json({"profiles": {key: dict(value) for key, value in profiles.items()}})
    for name in ("providers", "models", "pools"):
        target = getattr(registry, name)
        for key, value in getattr(lifted, name).items():
            target.setdefault(key, value)
    registry.bindings.update(lifted.bindings)
    registry.profiles.update(lifted.profiles)
    registry.legacy_profiles.update(lifted.legacy_profiles)
    return registry
