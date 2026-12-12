"""Synchronisation minimale des fichiers canoniques avant référence SQLite."""

from __future__ import annotations

import os
from pathlib import Path


def sync_canonical_file(path: str | Path) -> None:
    """Rend durables le contenu et la création du fichier, ou propage l'erreur."""

    target = Path(path)
    with target.open("rb") as stream:
        os.fsync(stream.fileno())
    if os.name == "posix":
        directory_fd = os.open(target.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
