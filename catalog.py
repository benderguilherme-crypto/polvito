"""Immutable, content-addressed methodology catalogue."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Mapping, Sequence

from durability import sync_canonical_file


class CatalogError(ValueError):
    pass


class CatalogObjectMissing(CatalogError):
    code = "catalog_object_missing"


class CatalogObjectTampered(CatalogError):
    code = "catalog_object_tampered"


class Catalog:
    def __init__(self, repo_root: str | Path):
        self.repo_root = Path(repo_root).resolve(strict=True)
        self.catalog_root = self.repo_root / "catalog"
        self.objects_root = self.catalog_root / ".objects"
        self.lock_path = self.catalog_root / "catalog.lock.json"
        self._check_directory(self.catalog_root)
        self._check_directory(self.objects_root)

    def _check_directory(self, path: Path) -> None:
        if path.is_symlink():
            raise CatalogError("catalog directory is a symlink")
        if path.exists() and not path.is_dir():
            raise CatalogError("catalog path is not a directory")
        if not path.resolve().is_relative_to(self.repo_root):
            raise CatalogError("catalog object is outside repository root")

    def _relative(self, value: str | Path) -> Path:
        path = Path(value)
        if path.is_absolute() or ".." in path.parts or not path.parts:
            raise CatalogError("catalog path traversal")
        target = self.repo_root / path
        current = self.repo_root
        for part in path.parts:
            current = current / part
            if current.is_symlink():
                raise CatalogError("catalog symlink is forbidden")
        if not target.resolve().is_relative_to(self.repo_root):
            raise CatalogError("catalog object is outside repository root")
        return target

    def _object_path(self, digest: str) -> Path:
        if len(digest) != 64 or any(character not in "0123456789abcdef" for character in digest):
            raise CatalogError("invalid object digest")
        self._check_directory(self.objects_root)
        return self.objects_root / digest

    def _load_lock(self) -> dict[str, Any]:
        if not self.lock_path.exists():
            return {"version": 1, "entries": {}}
        if self.lock_path.is_symlink():
            raise CatalogError("catalog lock symlink is forbidden")
        data = json.loads(self.lock_path.read_text())
        if data.get("version") != 1 or not isinstance(data.get("entries"), dict):
            raise CatalogError("invalid catalog lock")
        return data

    def _write_lock(self, value: Mapping[str, Any]) -> None:
        self.catalog_root.mkdir(parents=True, exist_ok=True)
        self._check_directory(self.catalog_root)
        content = (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()
        descriptor, temporary = tempfile.mkstemp(prefix=".catalog-lock-", dir=self.catalog_root)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.lock_path)
            sync_canonical_file(self.lock_path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def add(self, entry_id: str, kind: str, content: bytes,
            *, source: str | Path | None = None,
            version: str = "1") -> str:
        if not entry_id or "/" in entry_id or ".." in entry_id:
            raise CatalogError("invalid catalog entry id")
        if kind not in {"principle", "skill", "playbook"}:
            raise CatalogError("invalid catalog entry kind")
        if source is not None:
            source_path = self._relative(source)
            if not source_path.is_file():
                raise CatalogObjectMissing(str(source))
            if source_path.read_bytes() != content:
                raise CatalogObjectTampered("source content differs")
        digest = hashlib.sha256(content).hexdigest()
        object_path = self._object_path(digest)
        self.objects_root.mkdir(parents=True, exist_ok=True)
        self._check_directory(self.objects_root)
        if object_path.is_symlink():
            raise CatalogObjectTampered(digest)
        if object_path.exists():
            if object_path.read_bytes() != content:
                raise CatalogObjectTampered(digest)
        else:
            descriptor, temporary = tempfile.mkstemp(prefix=".object-", dir=self.objects_root)
            try:
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(content)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, object_path)
                sync_canonical_file(object_path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
        lock = self._load_lock()
        lock["entries"][entry_id] = {
            "kind": kind, "version": version, "sha256": digest,
            "source": str(source) if source is not None else None,
        }
        self._write_lock(lock)
        return digest

    def resolve(self, digest: str) -> bytes:
        path = self._object_path(digest)
        if path.is_symlink():
            raise CatalogObjectTampered(digest)
        if not path.exists():
            raise CatalogObjectMissing(digest)
        if not path.is_file():
            raise CatalogObjectTampered(digest)
        content = path.read_bytes()
        if hashlib.sha256(content).hexdigest() != digest:
            raise CatalogObjectTampered(digest)
        return content

    def binding(self, entry_ids: Sequence[str]) -> dict[str, dict[str, str]]:
        lock = self._load_lock()
        result = {}
        for entry_id in entry_ids:
            entry = lock["entries"].get(entry_id)
            if entry is None:
                raise CatalogObjectMissing(entry_id)
            digest = entry["sha256"]
            self.resolve(digest)
            result[entry_id] = {
                "kind": entry["kind"], "version": entry["version"],
                "sha256": digest,
            }
        return result

    def read_binding(self, binding: Mapping[str, Mapping[str, str]], entry_id: str) -> bytes:
        if entry_id not in binding:
            raise CatalogObjectMissing(entry_id)
        return self.resolve(binding[entry_id]["sha256"])

    def lock_prompt_sources(self) -> dict[str, dict[str, str]]:
        # Le verrou capture les sources déjà autorisées par le constructeur de prompts.
        from prompt_builder import PROMPT_SOURCE_PATHS, prompt_entry_id

        identifiers = []
        for relative in sorted(PROMPT_SOURCE_PATHS):
            source = f"vendor/pstack/{relative}"
            target = self._relative(source)
            entry_id = prompt_entry_id(relative)
            self.add(entry_id, "skill", target.read_bytes(), source=source)
            identifiers.append(entry_id)
        return self.binding(identifiers)
