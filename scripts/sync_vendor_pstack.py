#!/usr/bin/env python3
"""Resynchronise vendor/pstack sur une révision épinglée de pstack.

Procédure reproductible (P2-21 de PSTACK-CLOSING.md) :

1. la révision cible est écrite ici (`PINNED_SHA`) et dans
   `vendor/pstack-sync.json` ; on ne suit jamais une branche ;
2. le script clone `PINNED_REPO` (ou lit `--source <checkout>`), extrait
   l'arbre exact de `PINNED_SHA` avec `git archive` et refuse un SHA qui ne se
   résout pas exactement ;
3. il remplace vendor/pstack par cet arbre, sauf les fichiers exclus
   (`EXCLUDED`, maintenance du miroir) et les adaptations locales déclarées
   dans `vendor/pstack-sync.json` (`local_adaptations` : chemin -> sha256 du
   contenu local gardé). Une adaptation absente ou modifiée sans mise à jour de
   son empreinte arrête tout avant écriture ;
4. il réécrit `vendor/pstack-sync.json` (révision, empreinte de chaque fichier)
   puis reverrouille les sources de prompts du catalogue (`potato catalog lock`).

`--check` ne modifie rien : il compare vendor/pstack au manifeste et à la
révision épinglée (sortie 1 si un fichier diffère).

État au 13 oct. 2026 : l'ancien vendor (commit aa86551) était l'arbre exact
de la branche `upstream` du miroir en 838a0da (cursor/plugins/pstack 5bf2b15,
v0.15.2), sans adaptation locale. Cible : 3a604672c46c (v0.15.15).

Usage : scripts/sync_vendor_pstack.py [--source <checkout git>] [--check]
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VENDOR = ROOT / "vendor" / "pstack"
MANIFEST = ROOT / "vendor" / "pstack-sync.json"
PINNED_REPO = "https://github.com/backnotprop/pstack.git"
PINNED_SHA = "3a604672c46cd8187d2b19980eae0a34f9f91138"
# Notes de maintenance du miroir, sans contenu méthodologique.
EXCLUDED = frozenset({"MIRROR.md"})
# Fichiers exécutables de l'arbre épinglé (bit gardé à l'écriture).
EXECUTABLES: set[str] = set()


class SyncError(RuntimeError):
    pass


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _git(source: Path, *arguments: str) -> bytes:
    completed = subprocess.run(["git", "-C", str(source), *arguments],
                               capture_output=True, check=False)
    if completed.returncode != 0:
        raise SyncError(f"git {' '.join(arguments)} : {completed.stderr.decode().strip()}")
    return completed.stdout


def pinned_tree(source: Path, sha: str = PINNED_SHA) -> dict[str, bytes]:
    """Fichiers de la révision exacte, hors exclusions."""

    resolved = _git(source, "rev-parse", "--verify", f"{sha}^{{commit}}").decode().strip()
    if resolved != sha:
        raise SyncError(f"révision {sha} résolue en {resolved}")
    archive = tarfile.open(fileobj=io.BytesIO(_git(source, "archive", "--format=tar", sha)))
    files: dict[str, bytes] = {}
    for member in archive.getmembers():
        if member.issym() or member.islnk():
            raise SyncError(f"lien refusé dans l'arbre : {member.name}")
        if member.isfile() and member.name not in EXCLUDED:
            files[member.name] = archive.extractfile(member).read()
            if member.mode & 0o111:
                EXECUTABLES.add(member.name)
    return files


def _load_manifest() -> dict:
    if not MANIFEST.exists():
        return {"local_adaptations": {}}
    return json.loads(MANIFEST.read_text(encoding="utf-8"))


def _current_files() -> dict[str, bytes]:
    return {str(path.relative_to(VENDOR)): path.read_bytes()
            for path in sorted(VENDOR.rglob("*")) if path.is_file()}


def plan(upstream: dict[str, bytes], adaptations: dict[str, str]) -> dict[str, bytes]:
    """Contenu final : l'arbre épinglé, plus les adaptations locales gardées."""

    current = _current_files()
    result = dict(upstream)
    for relative, digest in sorted(adaptations.items()):
        local = current.get(relative)
        if local is None:
            raise SyncError(f"adaptation locale absente : {relative}")
        if _sha256(local) != digest:
            raise SyncError(f"adaptation locale modifiée sans nouvelle empreinte : {relative}")
        result[relative] = local
    return result


def manifest_for(files: dict[str, bytes], adaptations: dict[str, str]) -> dict:
    return {
        "repository": PINNED_REPO, "revision": PINNED_SHA,
        "excluded": sorted(EXCLUDED), "local_adaptations": dict(sorted(adaptations.items())),
        "files": {relative: _sha256(data) for relative, data in sorted(files.items())},
    }


def write(files: dict[str, bytes]) -> None:
    staging = Path(tempfile.mkdtemp(prefix=".pstack-sync-", dir=VENDOR.parent))
    try:
        for relative, data in files.items():
            target = staging / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            if relative in EXECUTABLES:
                target.chmod(0o755)
        shutil.rmtree(VENDOR)
        staging.rename(VENDOR)
    finally:
        if staging.exists():
            shutil.rmtree(staging)


def _relock() -> int:
    sys.path.insert(0, str(ROOT))
    from catalog import Catalog
    return len(Catalog(ROOT).lock_prompt_sources())


def main(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="sync_vendor_pstack")
    parser.add_argument("--source", help="checkout git local de pstack (sinon clone)")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(arguments)
    adaptations = _load_manifest().get("local_adaptations", {})
    with tempfile.TemporaryDirectory(prefix="pstack-source-") as scratch:
        source = Path(args.source) if args.source else Path(scratch) / "pstack"
        if not args.source:
            subprocess.run(["git", "clone", "-q", PINNED_REPO, str(source)], check=True)
        files = plan(pinned_tree(source), adaptations)
    if args.check:
        current = _current_files()
        differing = sorted(set(current) ^ set(files)
                           | {path for path in set(current) & set(files)
                              if current[path] != files[path]})
        for path in differing:
            print(f"différent : {path}")
        print(f"vendor/pstack {'conforme' if not differing else 'non conforme'} à {PINNED_SHA}")
        return 1 if differing else 0
    write(files)
    MANIFEST.write_text(json.dumps(manifest_for(files, adaptations), indent=2,
                                   ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"vendor/pstack = {PINNED_SHA} ({len(files)} fichiers, "
          f"{len(adaptations)} adaptation(s) locale(s)) ; "
          f"{_relock()} source(s) de prompt reverrouillée(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
