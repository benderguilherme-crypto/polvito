"""Provider inventory and deterministic eligibility filters for Phase 1."""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping


# Le vocabulaire est défini par `policy`, seul module qui valide réellement
# une capacité. Il reste exposé ici sous les mêmes noms pour les appelants.
from policy import (  # noqa: E402  (ré-export volontaire)
    ALL_CAPABILITIES,
    LEGACY_ROLE_CAPABILITIES,
    TECHNICAL_CAPABILITIES,
)


def validate_operator_pin(selection: Mapping[str, Any]) -> str | None:
    pin = selection.get("operator_pin")
    if pin is None:
        return None
    if not isinstance(pin, str) or not pin or pin.strip() != pin or "/" in pin:
        raise ValueError("operator_pin must be one profile id")
    return pin


@dataclass(frozen=True)
class Provider:
    id: str
    operator: str
    adapter: str
    kind: str


@dataclass(frozen=True)
class Model:
    id: str
    family: str
    revision: str


@dataclass(frozen=True)
class AccessBinding:
    id: str
    provider_id: str
    model_id: str
    provider_model_ref: str
    auth_ref: str
    endpoint: str | None
    pool_ids: tuple[str, ...]
    data_policy: str


@dataclass(frozen=True)
class Profile:
    id: str
    access_binding_id: str
    version: str
    technical_capabilities: Mapping[str, str]
    role_qualifications: Mapping[str, float]
    qualification_source: str
    execution_limits: Mapping[str, Any]


@dataclass(frozen=True)
class ResourcePool:
    id: str
    kind: str
    limits: Mapping[str, int]


class Registry:
    def __init__(
        self, providers: Mapping[str, Provider], models: Mapping[str, Model],
        bindings: Mapping[str, AccessBinding], profiles: Mapping[str, Profile],
        pools: Mapping[str, ResourcePool], legacy_profiles: Mapping[str, Mapping[str, Any]],
    ):
        self.providers = dict(providers)
        self.models = dict(models)
        self.bindings = dict(bindings)
        self.profiles = dict(profiles)
        self.pools = dict(pools)
        self.legacy_profiles = copy.deepcopy(dict(legacy_profiles))

    def eligible(
        self, capabilities: set[str] | frozenset[str], *,
        data_policy: str | None = None,
    ) -> list[Profile]:
        """Filter inventory; identifier order carries no merit preference."""
        requested = frozenset(capabilities)
        if requested - ALL_CAPABILITIES:
            raise ValueError(f"unknown capabilities: {sorted(requested - ALL_CAPABILITIES)}")
        result = []
        for profile_id in sorted(self.profiles):
            profile = self.profiles[profile_id]
            binding = self.bindings.get(profile.access_binding_id)
            if binding is None or binding.provider_id not in self.providers:
                continue
            if binding.model_id not in self.models:
                continue
            if data_policy is not None and binding.data_policy != data_policy:
                continue
            legacy = self.legacy_profiles.get(profile_id, {})
            if not legacy.get("options", {}).get("available", True):
                continue
            states = legacy.get("capabilities")
            if states is None:
                states = {
                    **profile.technical_capabilities,
                    **{
                        role: "validated" for role in LEGACY_ROLE_CAPABILITIES
                        if role in profile.role_qualifications
                    },
                }
            if all(states.get(capability) == "validated" for capability in requested):
                result.append(profile)
        return result


def lift_router_json(router: Mapping[str, Any] | str | Path) -> Registry:
    """Lift V1.4 profiles without rewriting their serialized representation."""
    source = json.loads(Path(router).read_text()) if isinstance(router, (str, Path)) else router
    providers: dict[str, Provider] = {}
    models: dict[str, Model] = {}
    bindings: dict[str, AccessBinding] = {}
    profiles: dict[str, Profile] = {}
    pools: dict[str, ResourcePool] = {}
    for profile_id, raw in source["profiles"].items():
        adapter = raw["adapter"]
        provider_id = adapter
        model_id = f"{raw['family']}:{raw['model']}"
        binding_id = f"{profile_id}:access"
        pool_id = f"{provider_id}:account"
        providers.setdefault(provider_id, Provider(provider_id, provider_id, adapter, "cli"))
        models.setdefault(model_id, Model(model_id, raw["family"], raw["model"]))
        limits = raw["options"].get("quota", {})
        pools.setdefault(pool_id, ResourcePool(pool_id, "account", copy.deepcopy(limits)))
        bindings[binding_id] = AccessBinding(
            binding_id, provider_id, model_id, raw["model"], raw["auth_ref"],
            None, (pool_id,), "local",
        )
        technical = {
            key: value for key, value in raw["capabilities"].items()
            if key in TECHNICAL_CAPABILITIES
        }
        if set(raw["capabilities"]) - ALL_CAPABILITIES:
            raise ValueError("legacy role capability set is frozen")
        profiles[profile_id] = Profile(
            profile_id, binding_id, "legacy.v1", technical,
            copy.deepcopy(raw["options"].get("qualifications", {})),
            "router.json", copy.deepcopy(limits),
        )
    return Registry(providers, models, bindings, profiles, pools, source["profiles"])


def with_reference_pools(registry: Registry, reference: Registry) -> Registry:
    """Un pool déjà déclaré garde ses limites de référence.

    Un registre reconstruit depuis une sélection de profils déduit chaque pool
    du premier profil rencontré : sa limite dépendrait alors de l'ordre de la
    sélection (un profil bridé à 1 appel briderait tout le compte). Les
    limites d'un profil restent les siennes (`execution_limits`).
    """
    for pool_id in list(registry.pools):
        if pool_id in reference.pools:
            registry.pools[pool_id] = reference.pools[pool_id]
    return registry


def compile_legacy_profile(registry: Registry, profile_id: str) -> dict[str, Any]:
    if profile_id not in registry.profiles:
        raise KeyError(profile_id)
    if profile_id in registry.legacy_profiles:
        return copy.deepcopy(registry.legacy_profiles[profile_id])
    profile = registry.profiles[profile_id]
    binding = registry.bindings[profile.access_binding_id]
    provider = registry.providers[binding.provider_id]
    model = registry.models[binding.model_id]
    return {
        "id": profile.id,
        "adapter": provider.adapter,
        "model": binding.provider_model_ref,
        "family": model.family,
        "auth_ref": binding.auth_ref,
        "options": {
            "available": True,
            "quota": copy.deepcopy(dict(profile.execution_limits)),
            "qualifications": copy.deepcopy(dict(profile.role_qualifications)),
        },
        "capabilities": {
            **dict(profile.technical_capabilities),
            **{
                role: "validated" for role in LEGACY_ROLE_CAPABILITIES
                if role in profile.role_qualifications
            },
        },
    }


def load_registry(root: str | Path) -> Registry:
    """Keep router.json mandatory while allowing registry.json inventory additions."""
    root = Path(root)
    base = lift_router_json(root / "router.json")
    supplement = root / "registry.json"
    if not supplement.exists():
        return base
    data = json.loads(supplement.read_text())
    for raw in data.get("providers", []):
        provider = Provider(**raw)
        base.providers[provider.id] = provider
    for raw in data.get("models", []):
        model = Model(**raw)
        base.models[model.id] = model
    for raw in data.get("resource_pools", []):
        pool = ResourcePool(**raw)
        base.pools[pool.id] = pool
    for raw in data.get("access_bindings", []):
        binding = AccessBinding(**{**raw, "pool_ids": tuple(raw["pool_ids"])})
        base.bindings[binding.id] = binding
    for raw in data.get("profiles", []):
        profile = Profile(**raw)
        if set(profile.technical_capabilities) - TECHNICAL_CAPABILITIES:
            raise ValueError("unknown technical capability")
        base.profiles[profile.id] = profile
    return base
