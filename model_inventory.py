"""Inventaire des modèles découverts, rangé dans le dossier runtime.

Ce fichier n'est jamais lu par la sélection : il décrit ce que les
fournisseurs annoncent, pas ce que Potato a le droit d'utiliser. Les profils
sélectionnables restent ceux de router.json (ou de `--profiles`).

Trois preuves restent séparées pour chaque entrée :
- ``announced``     : le modèle figure dans une liste fournisseur (cache) ;
- ``probe``         : un appel réel a répondu avec ce modèle servi ;
- ``qualification`` : les capacités ont été validées par des cas contrôlés.
Une annonce ne prouve ni la seconde ni la troisième. Depuis le format v3, la
probe et la qualification ne sont renseignées que par une campagne de
qualification réellement exécutée (`auto_qualification`) ; leur forme est
validée par `inventory_qualification`.

Migration : un inventaire v2 est lu et converti en mémoire (annonces, sources,
indications et dates conservées ; aucune preuve fabriquée, état
« never_attempted »). La première écriture v3 garde d'abord une copie du v2.
Un inventaire v1 reste refusé.

Chaque source garde séparément sa dernière tentative de lecture et sa
dernière liste valide : une lecture en échec n'efface jamais ce qui a été vu.

Identité d'une entrée : fournisseur + chemin d'accès + modèle. Une entrée
porte toujours le fournisseur et le chemin d'accès de la source qui l'a
annoncée : deux origines de cache ne se confondent jamais.
"""

from __future__ import annotations

import errno
import json
import os
import re
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator, Mapping

import inventory_qualification as qualification_shape
from durability import sync_canonical_file

if os.name == "posix":
    import fcntl

SCHEMA = "potato.model_inventory.v3"
SCHEMA_V2 = "potato.model_inventory.v2"
BACKUP_PREFIX = "model_inventory.v2-backup-"
FILE_NAME = "model_inventory.json"
LOCK_SUFFIX = ".lock"
LOCK_TIMEOUT_SECONDS = 5.0

# « configured » : un profil existant couvre déjà ce modèle (rien ne change
# pour lui). « quarantined » : candidat découvert, jamais sélectionnable.
STATUSES = frozenset({"quarantined", "configured"})
# « fresh » est le seul état qui modifie les entrées ; tous les autres
# laissent l'inventaire tel quel (état inconnu, aucun retrait déduit).
SOURCE_STATES = frozenset({"fresh", "stale", "missing", "unreadable", "undated",
                           "empty", "superseded"})
VISIBILITIES = frozenset({"list", "hide", "unknown"})

# Composants d'identité : aucun séparateur « / », aucun espace, longueur bornée.
_COMPONENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@\[\]\-]{0,127}")
# Identifiant de profil : même alphabet, souligné en plus.
_PROFILE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@\[\]\-_]{0,127}")
# Identifiant de source : « codex_models_cache » ou « codex_models_cache:alt-<hex> ».
_SOURCE_ID = re.compile(r"[a-z][a-z0-9_]{0,63}(?::[a-z0-9][a-z0-9-]{0,63})?")
# Tout ce que `final_report_render.terminal_safe` retire, plus les fins de
# ligne et tabulations : un texte enregistré ne peut ni piloter le terminal ni
# simuler une ligne de plus.
_UNSAFE_TEXT = re.compile("[\x00-\x1f\x7f-\x9f؜​-‏"
                          " -‮⁠-⁩﻿]")


class InventoryError(ValueError):
    """L'inventaire ne respecte pas son format ; il n'est jamais réécrit à l'aveugle."""


class InventoryBusy(InventoryError):
    """Une autre écriture tient le verrou au-delà du délai accordé."""


def inventory_path(runtime_root: str | Path) -> Path:
    return Path(runtime_root) / FILE_NAME


def empty_inventory() -> dict[str, Any]:
    return {"schema": SCHEMA, "sources": {}, "entries": []}


def is_component(value: Any) -> bool:
    return isinstance(value, str) and _COMPONENT.fullmatch(value) is not None


def is_profile_id(value: Any) -> bool:
    return isinstance(value, str) and _PROFILE_ID.fullmatch(value) is not None


def is_source_id(value: Any) -> bool:
    return isinstance(value, str) and _SOURCE_ID.fullmatch(value) is not None


def is_safe_text(value: Any, maximum: int = 512) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= maximum
            and _UNSAFE_TEXT.search(value) is None)


def candidate_id(provider: str, access_path: str, model: str) -> str:
    for name, value in (("provider", provider), ("access_path", access_path), ("model", model)):
        if not is_component(value):
            raise InventoryError(f"invalid {name}: {value!r}")
    return f"{provider}/{access_path}/{model}"


def identity_key(provider: str, access_path: str, model: str) -> tuple[str, str, str]:
    """Clé de déduplication : la casse ne crée pas un second candidat."""
    return (provider.casefold(), access_path.casefold(), model.casefold())


# ── Validation ─────────────────────────────────────────────────────────────


def _instant(value: Any, context: str, *, nullable: bool = False) -> None:
    if value is None and nullable:
        return
    if not isinstance(value, str) or len(value) > 64:
        raise InventoryError(f"{context}: timestamp expected")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise InventoryError(f"{context}: invalid timestamp") from error
    if parsed.tzinfo is None:
        raise InventoryError(f"{context}: timestamp without timezone")


def _text(value: Any, context: str, *, nullable: bool = False) -> None:
    if value is None and nullable:
        return
    if not is_safe_text(value):
        raise InventoryError(f"{context}: safe text expected")


def _component(value: Any, context: str, *, nullable: bool = False) -> None:
    if value is None and nullable:
        return
    if not is_component(value):
        raise InventoryError(f"{context}: identifier expected")


def _exact_keys(value: Any, keys: set[str], context: str) -> None:
    if not isinstance(value, dict):
        raise InventoryError(f"{context}: object expected")
    if set(value) != keys:
        raise InventoryError(f"{context}: keys must be {sorted(keys)}")


def _count(value: Any, context: str) -> None:
    if type(value) is not int or value < 0:
        raise InventoryError(f"{context} must be a non-negative integer")


def _validate_source(source_id: Any, source: Any) -> None:
    if not is_source_id(source_id):
        raise InventoryError(f"invalid source id: {source_id!r}")
    context = f"source {source_id}"
    _exact_keys(source, {"provider", "access_path", "location", "last_attempt",
                         "last_valid"}, context)
    _component(source["provider"], f"{context} provider")
    _component(source["access_path"], f"{context} access_path")
    _text(source["location"], f"{context} location")
    attempt = source["last_attempt"]
    _exact_keys(attempt, {"state", "observed_at", "fetched_at", "detail"},
                f"{context} last_attempt")
    if attempt["state"] not in SOURCE_STATES:
        raise InventoryError(f"{context}: unknown state")
    _instant(attempt["observed_at"], f"{context} last_attempt observed_at")
    _instant(attempt["fetched_at"], f"{context} last_attempt fetched_at", nullable=True)
    _text(attempt["detail"], f"{context} last_attempt detail", nullable=True)
    valid = source["last_valid"]
    if valid is None:
        return
    _exact_keys(valid, {"fetched_at", "observed_at", "client_version", "model_count",
                        "ignored_count", "duplicate_count"}, f"{context} last_valid")
    _instant(valid["fetched_at"], f"{context} last_valid fetched_at")
    _instant(valid["observed_at"], f"{context} last_valid observed_at")
    _component(valid["client_version"], f"{context} client_version", nullable=True)
    for key in ("model_count", "ignored_count", "duplicate_count"):
        _count(valid[key], f"{context} {key}")


def _validate_hint(hint: Any, context: str, sources: Mapping[str, Any]) -> None:
    _exact_keys(hint, {"kind", "replacement_model", "retirement_at", "source",
                       "source_fetched_at", "observed_at"}, context)
    if hint["kind"] not in {"replacement", "retirement"}:
        raise InventoryError(f"{context}: unknown kind")
    _component(hint["replacement_model"], f"{context} replacement_model", nullable=True)
    _instant(hint["retirement_at"], f"{context} retirement_at", nullable=True)
    if hint["replacement_model"] is None and hint["retirement_at"] is None:
        raise InventoryError(f"{context}: empty hint")
    if hint["source"] not in sources:
        raise InventoryError(f"{context}: unknown source")
    _instant(hint["source_fetched_at"], f"{context} source_fetched_at", nullable=True)
    _instant(hint["observed_at"], f"{context} observed_at")


_ENTRY_KEYS_V2 = {"candidate_id", "provider", "access_path", "model", "status",
                  "profile_ids", "first_seen_at", "last_seen_at", "evidence", "hints"}
_CHECKS = {"instant": _instant, "text": _text, "component": _component}


def _validate_entry(entry: Any, index: int, sources: Mapping[str, Any], *,
                    version: str = SCHEMA) -> tuple[str, str, str]:
    context = f"entry {index}"
    keys = _ENTRY_KEYS_V2 if version == SCHEMA_V2 else _ENTRY_KEYS_V2 | {"qualification_state"}
    _exact_keys(entry, keys, context)
    expected = candidate_id(entry["provider"], entry["access_path"], entry["model"])
    if entry["candidate_id"] != expected:
        raise InventoryError(f"{context}: candidate_id does not match its identity")
    if entry["status"] not in STATUSES:
        raise InventoryError(f"{context}: unknown status")
    profiles = entry["profile_ids"]
    if not isinstance(profiles, list) or not all(is_profile_id(item) for item in profiles) \
            or profiles != sorted(set(profiles)):
        raise InventoryError(f"{context}: profile_ids must be sorted unique ids")
    if (entry["status"] == "configured") != bool(profiles):
        raise InventoryError(f"{context}: configured status requires profile_ids, and only it")
    _instant(entry["first_seen_at"], f"{context} first_seen_at")
    _instant(entry["last_seen_at"], f"{context} last_seen_at")
    evidence = entry["evidence"]
    _exact_keys(evidence, {"announced", "probe", "qualification"}, f"{context} evidence")
    if version == SCHEMA_V2:
        # Le format v2 ne portait aucune preuve d'appel ni de qualification.
        if evidence["probe"] is not None or evidence["qualification"] is not None:
            raise InventoryError(f"{context}: probe and qualification are not produced in v2")
    else:
        state = entry["qualification_state"]
        if state not in qualification_shape.QUALIFICATION_STATES:
            raise InventoryError(f"{context}: unknown qualification_state")
        try:
            qualification_shape.validate_probe(evidence["probe"], f"{context} probe", _CHECKS)
            qualification_shape.validate_qualification(
                evidence["qualification"], f"{context} qualification", _CHECKS)
        except qualification_shape.EvidenceShapeError as error:
            raise InventoryError(str(error)) from error
        recorded = evidence["qualification"]
        if (state == "never_attempted") != (recorded is None):
            raise InventoryError(f"{context}: qualification_state and evidence disagree")
        if recorded is not None and recorded["state"] != state:
            raise InventoryError(f"{context}: qualification_state differs from its evidence")
        probe = evidence["probe"]
        if state == "admissible" and (probe is None or not probe["ok"]
                                      or probe["campaign_id"] != recorded["campaign_id"]):
            # Admissible exige un probe réussi dans la campagne qui admet ; la
            # déclaration du fournisseur y reste facultative (identité alors
            # « non confirmée »), jamais déduite du modèle demandé.
            raise InventoryError(f"{context}: admissible requires a passed probe "
                                 "from the admitting campaign")
    announced = evidence["announced"]
    _exact_keys(announced, {"source", "source_fetched_at", "observed_at",
                            "listed_in_latest", "visibility", "supported_in_api"},
                f"{context} announced")
    source = sources.get(announced["source"]) if isinstance(announced["source"], str) else None
    if source is None:
        raise InventoryError(f"{context}: announced by an unknown source")
    # L'entrée appartient à l'origine qui l'a annoncée, jamais à une autre.
    if (source["provider"], source["access_path"]) != (entry["provider"], entry["access_path"]):
        raise InventoryError(f"{context}: provider or access path differs from its source")
    _instant(announced["source_fetched_at"], f"{context} source_fetched_at", nullable=True)
    _instant(announced["observed_at"], f"{context} announced observed_at")
    if type(announced["listed_in_latest"]) is not bool:
        raise InventoryError(f"{context}: listed_in_latest must be a boolean")
    if announced["visibility"] not in VISIBILITIES:
        raise InventoryError(f"{context}: unknown visibility")
    if announced["supported_in_api"] not in (True, False, None):
        raise InventoryError(f"{context}: supported_in_api must be a boolean or null")
    if not isinstance(entry["hints"], list):
        raise InventoryError(f"{context}: hints must be a list")
    for position, hint in enumerate(entry["hints"]):
        _validate_hint(hint, f"{context} hint {position}", sources)
    return identity_key(entry["provider"], entry["access_path"], entry["model"])


def validate_inventory(payload: Any, *, version: str = SCHEMA) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise InventoryError("inventory must be an object")
    if payload.get("schema") != version:
        raise InventoryError(f"unsupported inventory schema: {payload.get('schema')!r}")
    _exact_keys(payload, {"schema", "sources", "entries"}, "inventory")
    sources = payload["sources"]
    if not isinstance(sources, dict):
        raise InventoryError("sources must be an object")
    for source_id, source in sources.items():
        _validate_source(source_id, source)
    entries = payload["entries"]
    if not isinstance(entries, list):
        raise InventoryError("entries must be a list")
    seen: set[tuple[str, str, str]] = set()
    for index, entry in enumerate(entries):
        key = _validate_entry(entry, index, sources, version=version)
        if key in seen:
            raise InventoryError(f"duplicate candidate: {entry['candidate_id']}")
        seen.add(key)
    if [entry["candidate_id"] for entry in entries] != sorted(
        entry["candidate_id"] for entry in entries
    ):
        raise InventoryError("entries must be sorted by candidate_id")
    return payload


def migrate_v2(payload: Any) -> dict[str, Any]:
    """v2 validé → v3 en mémoire : tout est conservé, aucune preuve n'est inventée."""
    validate_inventory(payload, version=SCHEMA_V2)
    migrated = json.loads(json.dumps(payload))
    migrated["schema"] = SCHEMA
    for entry in migrated["entries"]:
        entry["qualification_state"] = "never_attempted"
    return validate_inventory(migrated)


# ── Lecture, écriture ──────────────────────────────────────────────────────


def encode(payload: Mapping[str, Any]) -> bytes:
    return (json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2,
                       allow_nan=False) + "\n").encode("utf-8")


def load_inventory(runtime_root: str | Path) -> dict[str, Any]:
    """Inventaire validé ; absent, un inventaire vide. Illisible : erreur, pas de remise à zéro."""
    path = inventory_path(runtime_root)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return empty_inventory()
    except OSError as error:
        raise InventoryError(f"inventory unreadable: {path}: {type(error).__name__}") from error
    try:
        payload = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as error:
        raise InventoryError(f"invalid inventory JSON: {path}") from error
    if isinstance(payload, dict) and payload.get("schema") == SCHEMA_V2:
        return migrate_v2(payload)
    return validate_inventory(payload)


def _on_disk_schema(path: Path) -> str | None:
    try:
        payload = json.loads(path.read_bytes())
    except (OSError, ValueError, RecursionError):
        return None
    return payload.get("schema") if isinstance(payload, dict) else None


def _backup_v2(path: Path) -> Path:
    """Copie durable du v2 avant sa première réécriture en v3 (jamais écrasée)."""
    stamp = datetime.now().astimezone().strftime("%Y%m%dT%H%M%S%z")
    backup = path.with_name(f"{BACKUP_PREFIX}{stamp}.json")
    counter = 1
    while backup.exists():
        backup = path.with_name(f"{BACKUP_PREFIX}{stamp}-{counter}.json")
        counter += 1
    raw = path.read_bytes()
    descriptor = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    sync_canonical_file(backup)
    return backup


def _write_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    encoded = encode(validate_inventory(dict(payload)))
    temporary: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=path.parent, prefix=f".{path.name}.", delete=False,
        ) as stream:
            temporary = stream.name
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None and os.path.exists(temporary):
            os.unlink(temporary)
    # Le remplacement lui-même devient durable (fichier et répertoire).
    sync_canonical_file(path)


@contextmanager
def _exclusive(path: Path, timeout: float) -> Iterator[None]:
    """Verrou d'écriture inter-processus ; au-delà du délai, InventoryBusy."""
    lock_path = path.with_name(path.name + LOCK_SUFFIX)
    with open(lock_path, "a+b") as handle:
        if os.name == "posix":
            deadline = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError as error:
                    if error.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                        raise
                    if time.monotonic() >= deadline:
                        raise InventoryBusy(f"inventory locked by another writer: {path}")
                    time.sleep(0.02)
        try:
            yield
        finally:
            if os.name == "posix":
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def update_inventory(runtime_root: str | Path, change, *,
                     timeout: float = LOCK_TIMEOUT_SECONDS) -> dict[str, Any]:
    """Relit sous verrou, applique ``change(inventaire) -> inventaire``, écrit atomiquement.

    La relecture sous verrou garantit qu'aucune écriture concurrente n'est
    perdue : chaque mise à jour part de la dernière version écrite.
    """
    root = Path(runtime_root)
    root.mkdir(parents=True, exist_ok=True)
    path = inventory_path(root)
    with _exclusive(path, timeout):
        current = load_inventory(root)
        updated = change(current)
        if _on_disk_schema(path) == SCHEMA_V2:
            _backup_v2(path)
        _write_atomic(path, updated)
        return updated
