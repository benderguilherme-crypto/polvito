"""État réel du dépôt de l'opérateur autour d'un commit de livraison.

Potato n'exécute aucun hook de commit (`session_commit_guard` refuse un dépôt à
hooks actifs). Ce module photographie les fichiers modifiés ou non suivis et
l'index, pour vérifier que rien n'a bougé entre la confirmation et le commit,
et que les autres modifications de l'opérateur sont restées en place.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Mapping

from session_commit import git


# --- État réel de l'opérateur ---------------------------------------------------------

def snapshot(workspace: Path) -> dict[str, str]:
    """Fichiers modifiés ou non suivis (contenu) et entrées d'index (drapeau compris)."""

    state: dict[str, str] = {}
    raw = git(workspace, "--no-optional-locks", "status", "--porcelain=v1", "-z",
              "--untracked-files=all", "--ignore-submodules=none").stdout.split(b"\0")
    index = 0
    while index < len(raw):
        item = raw[index]
        index += 1
        if not item:
            continue
        name = item[3:].decode("utf-8", "surrogateescape")
        if item[:1] in (b"R", b"C"):  # renommage : l'ancien chemin suit
            index += 1
        target = workspace / name
        digest = hashlib.sha256(item[:2])
        if target.is_symlink():
            digest.update(os.readlink(target).encode("utf-8", "surrogateescape"))
        elif target.is_file():
            digest.update(target.read_bytes())
        state[f"fichier {name}"] = digest.hexdigest()
    for line in git(workspace, "ls-files", "-s", "-v", "-z").stdout.split(b"\0"):
        if line:
            meta, name = line.split(b"\t", 1)
            state[f"index {name.decode('utf-8', 'surrogateescape')}"] = meta.decode()
    return state


def differences(before: Mapping[str, str], after: Mapping[str, str],
                ignore: Mapping[str, object] | None = None) -> list[str]:
    """Entrées qui ont changé (fichier ou index), hors chemins ``ignore``."""

    skipped = set(ignore or ())
    return sorted(key for key in set(before) | set(after)
                  if before.get(key) != after.get(key)
                  and key.split(" ", 1)[1] not in skipped)
