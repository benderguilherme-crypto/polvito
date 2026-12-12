"""Cache de modèles écrit par Codex : origine et lecture défensive, hors ligne.

Seuls quelques champs publics par modèle sont lus ; l'en-tête d'identité du
compte, l'etag et tout fichier d'authentification ne sont jamais lus ni
recopiés.

Origine d'un cache : celui du répertoire Codex de Potato
(`runner.potato_codex_home()`) appartient au chemin d'accès des profils Codex
de Potato. Tout autre cache (option ou variable d'environnement) reçoit sa
propre source et son propre chemin d'accès, dérivés de son emplacement : ses
modèles ne sont jamais rattachés à un profil existant sur la seule foi de leur
nom.

Un fichier spécial (FIFO, périphérique, dossier) est refusé sans bloquer ; une
liste absente, périmée, vide, non datée ou illisible rend un état inconnu.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import model_inventory as inventory

CODEX_SOURCE = "codex_models_cache"
CODEX_PROVIDER = "openai"
CODEX_ADAPTER = "codex"
CODEX_AUTH_REF = "codex-potato-home"
CODEX_CACHE_NAME = "models_cache.json"
# Chemin dédié à la qualification automatique : sa propre source, son propre
# chemin d'accès ; ses modèles ne sont jamais confondus avec ceux des runs.
QUAL_SOURCE = f"{CODEX_SOURCE}:qual"
QUAL_AUTH_REF = "codex-potato-qual"
# Variable facultative : un autre cache que celui du répertoire Codex de Potato.
CODEX_CACHE_ENV = "POTATO_CODEX_MODELS_CACHE"

STALE_AFTER = timedelta(days=3)
FUTURE_TOLERANCE = timedelta(minutes=10)
MAX_CACHE_BYTES = 4 * 1024 * 1024
MAX_MODELS = 1000


def now_utc() -> datetime:
    return datetime.now(UTC)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _parse_instant(value: Any) -> datetime | None:
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def access_path(adapter: str, auth_ref: str) -> str:
    """Chemin d'accès : l'outil et la session qu'il utilise (jamais un secret)."""
    return f"{adapter}@{auth_ref}"


# ── Origine du cache ───────────────────────────────────────────────────────


@dataclass(frozen=True)
class CacheOrigin:
    path: Path
    source: str
    provider: str
    access_path: str
    alternative: bool


def default_codex_cache() -> Path:
    import runner

    return runner.potato_codex_home() / CODEX_CACHE_NAME


def qual_origin() -> CacheOrigin:
    """Cache du dossier Codex de qualification (`runner.potato_codex_qual_home()`)."""
    import runner

    return CacheOrigin(runner.potato_codex_qual_home() / CODEX_CACHE_NAME, QUAL_SOURCE,
                       CODEX_PROVIDER, access_path(CODEX_ADAPTER, QUAL_AUTH_REF), False)


def _resolved(path: Path) -> str:
    try:
        return str(path.expanduser().resolve())
    except (OSError, RuntimeError):
        return os.path.abspath(path.expanduser())


def codex_origin(path: str | Path | None = None) -> CacheOrigin:
    """Origine du cache lu : celui de Potato, ou une origine alternative distincte.

    L'origine alternative est identifiée par un condensé de son emplacement,
    jamais par un contenu du cache ni par un identifiant de compte.
    """
    default = default_codex_cache()
    configured = path if path is not None else os.environ.get(CODEX_CACHE_ENV) or None
    chosen = Path(configured).expanduser() if configured is not None else default
    if _resolved(chosen) == _resolved(default):
        return CacheOrigin(chosen, CODEX_SOURCE, CODEX_PROVIDER,
                           access_path(CODEX_ADAPTER, CODEX_AUTH_REF), False)
    qual = qual_origin()
    if _resolved(chosen) == _resolved(qual.path):
        return qual
    tag = "alt-" + hashlib.sha256(_resolved(chosen).encode("utf-8")).hexdigest()[:12]
    return CacheOrigin(chosen, f"{CODEX_SOURCE}:{tag}", CODEX_PROVIDER,
                       access_path(CODEX_ADAPTER, tag), True)


# ── Lecture ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class AnnouncedModel:
    model: str
    visibility: str
    supported_in_api: bool | None
    replacement_model: str | None
    retirement_at: str | None


@dataclass(frozen=True)
class SourceObservation:
    source: str
    provider: str
    access_path: str
    state: str
    location: str
    observed_at: str
    alternative: bool = False
    fetched_at: str | None = None
    client_version: str | None = None
    models: tuple[AnnouncedModel, ...] = ()
    ignored_count: int = 0
    duplicate_count: int = 0
    detail: str | None = None

    @property
    def usable(self) -> bool:
        return self.state == "fresh"


def _display_location(path: Path) -> str:
    resolved = Path(_resolved(path))
    try:
        text = "~/" + str(resolved.relative_to(Path.home().resolve()))
    except ValueError:
        text = str(resolved)
    # Un emplacement qui n'est pas un texte sûr n'est jamais recopié tel quel.
    return text if inventory.is_safe_text(text) else "(emplacement non affichable)"


def _read_regular_file(path: Path) -> bytes | str:
    """Contenu borné d'un fichier ordinaire, ou la raison du refus.

    L'ouverture est non bloquante : un FIFO ou un périphérique est ouvert sans
    attendre d'écrivain, puis refusé au vu de son type. Rien n'est lu avant
    cette vérification.
    """
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0)
    descriptor = os.open(path, flags)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            return "fichier spécial refusé"
        if info.st_size > MAX_CACHE_BYTES:
            return "cache trop volumineux"
        chunks, total = [], 0
        while total <= MAX_CACHE_BYTES:
            chunk = os.read(descriptor, 65536)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > MAX_CACHE_BYTES:
            return "cache trop volumineux"
        return b"".join(chunks)
    finally:
        os.close(descriptor)


def _model_entry(raw: Any) -> AnnouncedModel | None:
    """Champs publics d'un modèle ; toute valeur inattendue écarte l'entrée."""
    if not isinstance(raw, dict):
        return None
    slug = raw.get("slug")
    if not inventory.is_component(slug):
        return None
    visibility = raw.get("visibility")
    visibility = visibility if visibility in ("list", "hide") else "unknown"
    supported = raw.get("supported_in_api")
    supported = supported if isinstance(supported, bool) else None
    replacement = retirement = None
    upgrade = raw.get("upgrade")
    if isinstance(upgrade, dict):
        target = upgrade.get("model")
        if inventory.is_component(target) and target != slug:
            replacement = target
        moment = _parse_instant(upgrade.get("retirement_at"))
        retirement = _iso(moment) if moment else None
    return AnnouncedModel(slug, visibility, supported, replacement, retirement)


def read_codex_cache(path: str | Path | None = None, *,
                     now: datetime | None = None,
                     origin: CacheOrigin | None = None) -> SourceObservation:
    """Lecture défensive du cache Codex : jamais d'exception, jamais de secret."""
    origin = origin or codex_origin(path)
    moment = now or now_utc()
    base = dict(source=origin.source, provider=origin.provider,
                access_path=origin.access_path, alternative=origin.alternative,
                location=_display_location(origin.path), observed_at=_iso(moment))
    try:
        content = _read_regular_file(origin.path)
    except FileNotFoundError:
        return SourceObservation(**base, state="missing", detail="cache absent")
    except OSError as error:
        return SourceObservation(**base, state="unreadable",
                                 detail=f"cache inaccessible ({type(error).__name__})")
    if isinstance(content, str):
        return SourceObservation(**base, state="unreadable", detail=content)
    try:
        payload = json.loads(content)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        return SourceObservation(**base, state="unreadable", detail="JSON illisible")
    if not isinstance(payload, dict) or not isinstance(payload.get("models"), list):
        return SourceObservation(**base, state="unreadable", detail="format inattendu")
    raw_models = payload["models"]
    if len(raw_models) > MAX_MODELS:
        return SourceObservation(**base, state="unreadable", detail="trop de modèles")
    version = payload.get("client_version")
    version = version if inventory.is_component(version) and len(version) <= 64 else None
    fetched = _parse_instant(payload.get("fetched_at"))
    if fetched is None:
        return SourceObservation(**base, state="undated", client_version=version,
                                 detail="date de liste absente ou invalide")
    fetched_at = _iso(fetched)
    dated = dict(fetched_at=fetched_at, client_version=version)
    if fetched > moment + FUTURE_TOLERANCE:
        return SourceObservation(**base, **dated, state="undated",
                                 detail="date de liste dans le futur")
    if moment - fetched > STALE_AFTER:
        return SourceObservation(**base, **dated, state="stale",
                                 detail=f"liste plus ancienne que {STALE_AFTER.days} jours")
    models: dict[str, AnnouncedModel] = {}
    ignored = duplicates = 0
    for raw in raw_models:
        entry = _model_entry(raw)
        if entry is None:
            ignored += 1
            continue
        key = entry.model.casefold()
        if key in models:
            duplicates += 1
            continue
        models[key] = entry
    counts = dict(ignored_count=ignored, duplicate_count=duplicates)
    if not models:
        # Une liste sans aucun modèle exploitable n'est pas une preuve d'absence.
        return SourceObservation(**base, **dated, **counts, state="empty",
                                 detail="liste sans modèle exploitable")
    return SourceObservation(
        **base, **dated, **counts, state="fresh",
        models=tuple(sorted(models.values(), key=lambda item: item.model)),
    )
