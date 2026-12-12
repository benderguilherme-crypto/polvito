"""Découverte hors ligne des modèles annoncés, sans réseau ni appel de modèle.

La lecture des sources est dans `codex_model_cache`, l'affichage dans
`model_discovery_render` ; ce module fusionne les observations dans
l'inventaire du dossier runtime et produit les notices de démarrage.

Un modèle présent dans un cache est ANNONCÉ pour le compte : ce n'est ni la
preuve qu'il répond (probe), ni celle qu'il sait tenir un rôle
(qualification). Un cache absent, périmé, vide, plus ancien que la dernière
liste valide ou illisible rend un état inconnu : rien n'est déduit, aucune
entrée n'est modifiée, aucun retrait n'est conclu, la dernière liste valide et
ses dates restent enregistrées.

La découverte ne rend jamais un modèle sélectionnable et ne touche à aucun
profil existant : les indications de remplacement ou de retrait sont
affichées avec leur source, rien de plus.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

import model_inventory as inventory
from codex_model_cache import (  # noqa: F401  (ré-exports pour les appelants)
    CODEX_CACHE_ENV, CODEX_SOURCE, AnnouncedModel, SourceObservation, _parse_instant,
    _resolved, access_path, codex_origin, read_codex_cache,
)
from model_discovery_render import (  # noqa: F401  (ré-exports pour les appelants)
    STATE_LABELS, _safe_lines, render_inventory, summary_lines,
)
from model_inventory import InventoryError

# ── Fusion dans l'inventaire ───────────────────────────────────────────────


def _profile_identity(profile: Mapping[str, Any]) -> tuple[str, str, str] | None:
    from provider_selection import provider_key
    from model_selection import SelectionError

    try:
        provider = provider_key(profile)
    except SelectionError:
        return None
    adapter, auth_ref, model = profile.get("adapter"), profile.get("auth_ref"), profile.get("model")
    if not all(isinstance(value, str) and value for value in (adapter, auth_ref, model)):
        return None
    return inventory.identity_key(provider, access_path(adapter, auth_ref), model)


def _profiles_by_identity(profiles: Mapping[str, Mapping[str, Any]]) -> dict[tuple, list[str]]:
    """Profils par identité complète (fournisseur, chemin d'accès, modèle)."""
    index: dict[tuple, list[str]] = {}
    for profile_id, profile in profiles.items():
        if not inventory.is_profile_id(profile_id):
            continue
        if (profile.get("options") or {}).get("auto_qualified"):
            # Un profil auto-qualifié découle de l'inventaire : il ne le « configure » pas.
            continue
        key = _profile_identity({**profile, "id": profile_id})
        if key is not None:
            index.setdefault(key, []).append(profile_id)
    return {key: sorted(ids) for key, ids in index.items()}


def _hints(model: AnnouncedModel, observation: SourceObservation) -> list[dict[str, Any]]:
    common = {"source": observation.source, "source_fetched_at": observation.fetched_at,
              "observed_at": observation.observed_at}
    hints = []
    if model.retirement_at is not None:
        hints.append({"kind": "retirement", "replacement_model": model.replacement_model,
                      "retirement_at": model.retirement_at, **common})
    elif model.replacement_model is not None:
        hints.append({"kind": "replacement", "replacement_model": model.replacement_model,
                      "retirement_at": None, **common})
    return hints


@dataclass
class DiscoveryResult:
    inventory: dict[str, Any]
    observations: tuple[SourceObservation, ...]
    new_candidates: list[str] = field(default_factory=list)
    persisted: bool = True


def _attempt_state(observation: SourceObservation,
                   last_valid: Mapping[str, Any] | None) -> tuple[str, str | None]:
    """Une liste plus ancienne que la dernière liste valide ne la remplace pas."""
    if observation.usable and last_valid is not None:
        if _parse_instant(observation.fetched_at) < _parse_instant(last_valid["fetched_at"]):
            return "superseded", "liste plus ancienne que la dernière liste valide"
    return observation.state, observation.detail


def merge(current: Mapping[str, Any], observations: tuple[SourceObservation, ...],
          profiles: Mapping[str, Mapping[str, Any]]) -> tuple[dict[str, Any], list[str]]:
    """Nouvel inventaire et identifiants des candidats apparus.

    Lecture inutilisable : seule la dernière tentative est enregistrée ; la
    dernière liste valide et les entrées restent telles quelles. Modèle absent
    d'une liste à jour : `listed_in_latest` passe à faux, sans aucune
    conclusion de retrait.
    """
    sources = json.loads(json.dumps(current["sources"]))
    entries = {inventory.identity_key(item["provider"], item["access_path"], item["model"]):
               json.loads(json.dumps(item)) for item in current["entries"]}
    configured = _profiles_by_identity(profiles)
    created: list[str] = []
    for observation in observations:
        previous = sources.get(observation.source)
        last_valid = previous["last_valid"] if previous else None
        state, detail = _attempt_state(observation, last_valid)
        usable = state == "fresh"
        sources[observation.source] = {
            "provider": observation.provider, "access_path": observation.access_path,
            "location": observation.location,
            "last_attempt": {"state": state, "observed_at": observation.observed_at,
                             "fetched_at": observation.fetched_at, "detail": detail},
            "last_valid": {
                "fetched_at": observation.fetched_at, "observed_at": observation.observed_at,
                "client_version": observation.client_version,
                "model_count": len(observation.models),
                "ignored_count": observation.ignored_count,
                "duplicate_count": observation.duplicate_count,
            } if usable else last_valid,
        }
        if not usable:
            continue
        seen: set[tuple] = set()
        for model in observation.models:
            key = inventory.identity_key(observation.provider, observation.access_path,
                                         model.model)
            seen.add(key)
            announced = {
                "source": observation.source, "source_fetched_at": observation.fetched_at,
                "observed_at": observation.observed_at, "listed_in_latest": True,
                "visibility": model.visibility, "supported_in_api": model.supported_in_api,
            }
            entry = entries.get(key)
            if entry is None:
                entry = {
                    "candidate_id": inventory.candidate_id(
                        observation.provider, observation.access_path, model.model),
                    "provider": observation.provider,
                    "access_path": observation.access_path, "model": model.model,
                    "status": "quarantined", "profile_ids": [],
                    "first_seen_at": observation.observed_at,
                    "evidence": {"announced": None, "probe": None, "qualification": None},
                    # Une annonce ne prouve rien : aucune qualification tentée.
                    "qualification_state": "never_attempted",
                }
                entries[key] = entry
                if key not in configured:
                    created.append(entry["candidate_id"])
            entry["last_seen_at"] = observation.observed_at
            entry["evidence"]["announced"] = announced
            entry["hints"] = _hints(model, observation)
        for key, entry in entries.items():
            if key not in seen and entry["evidence"]["announced"]["source"] == observation.source:
                entry["evidence"]["announced"]["listed_in_latest"] = False
    for key, entry in entries.items():
        # Statut recalculé à chaque découverte, à partir des profils actifs et
        # de l'identité complète : « configured » est informatif, il n'accorde
        # ni ne retire aucun droit.
        entry["profile_ids"] = configured.get(key, [])
        entry["status"] = "configured" if entry["profile_ids"] else "quarantined"
    merged = {
        "schema": inventory.SCHEMA, "sources": dict(sorted(sources.items())),
        "entries": sorted(entries.values(), key=lambda item: item["candidate_id"]),
    }
    return inventory.validate_inventory(merged), sorted(created)


def discover(runtime_root: str | Path, profiles: Mapping[str, Mapping[str, Any]], *,
             codex_cache: str | Path | None = None, now: datetime | None = None,
             persist: bool = True,
             observations: tuple[SourceObservation, ...] | None = None) -> DiscoveryResult:
    """Lit les sources hors ligne et met l'inventaire à jour sous verrou.

    ``persist=False`` (dry-run) : lecture seule, aucun fichier créé, pas même
    le verrou. ``observations`` : sources déjà lues (ex. le cache du dossier
    Codex de qualification), à la place du cache de Potato.
    """
    if observations is None:
        observations = (read_codex_cache(codex_cache, now=now),)
    created: list[str] = []

    def change(current):
        nonlocal created
        merged, created = merge(current, observations, profiles)
        return merged

    if not persist:
        current = inventory.load_inventory(runtime_root)
        return DiscoveryResult(change(current), observations, created, persisted=False)
    updated = inventory.update_inventory(runtime_root, change)
    return DiscoveryResult(updated, observations, created)


# ── Notices de démarrage ───────────────────────────────────────────────────


@dataclass(frozen=True)
class _Discovered:
    fingerprint: tuple
    persisted: bool


# Par racine, dans ce processus : la dernière découverte RÉUSSIE (empreinte du
# cache lu, et si elle a écrit), et séparément les dernières lignes affichées.
# Seule une réussite évite une nouvelle tentative avec un cache inchangé ; un
# échec est retenté à l'appel suivant, sans répéter la même notice d'erreur.
_DISCOVERED: dict[str, _Discovered] = {}
_SHOWN: dict[str, tuple[str, ...]] = {}


def cache_fingerprint(codex_cache: str | Path | None = None) -> tuple:
    """Empreinte du cache sans l'ouvrir : un FIFO n'est jamais lu ici."""
    origin = codex_origin(codex_cache)
    try:
        info = os.stat(origin.path)
    except OSError as error:
        return (origin.source, type(error).__name__)
    return (origin.source, info.st_mode, info.st_dev, info.st_ino, info.st_size,
            info.st_mtime_ns)


def offline_notices(runtime_root: str | Path, profiles: Mapping[str, Mapping[str, Any]], *,
                    persist: bool = True, once: bool = False) -> list[str]:
    """Découverte au démarrage : jamais d'exception, jamais de changement de choix.

    ``once`` : par racine et par processus, une découverte réussie n'est
    refaite que si le cache a changé, ou si elle n'avait rien écrit (dry-run)
    alors que celle-ci doit écrire. Un échec n'est pas mémorisé comme une
    découverte : l'appel suivant réessaie. Une notice identique à la dernière
    affichée n'est pas répétée.
    """
    key = _resolved(Path(runtime_root))
    try:
        fingerprint = cache_fingerprint()
    except Exception:  # noqa: BLE001 — sans empreinte, la découverte a lieu
        fingerprint = ("unknown",)
    done = _DISCOVERED.get(key) if once else None
    if done is not None and done.fingerprint == fingerprint and (done.persisted or not persist):
        return []
    succeeded = False
    try:
        lines = summary_lines(discover(runtime_root, profiles, persist=persist))
        succeeded = True
    except InventoryError as error:
        lines = render_error(f"inventaire non mis à jour ({error})")
    except Exception as error:  # noqa: BLE001 — la découverte ne bloque jamais un run
        lines = render_error(f"découverte ignorée ({type(error).__name__})")
    if not once:
        return lines
    if succeeded:
        same_cache = done is not None and done.fingerprint == fingerprint
        _DISCOVERED[key] = _Discovered(fingerprint, persist or (same_cache and done.persisted))
    shown = _SHOWN.get(key)
    _SHOWN[key] = tuple(lines)
    return [] if shown == tuple(lines) else lines


def render_error(text: str) -> list[str]:
    return _safe_lines([f"modèles (hors ligne) : {text}."])
