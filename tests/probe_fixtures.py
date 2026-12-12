"""Doublures du lancement isolé d'un contrôle de connexion : aucun trousseau réel,
aucun modèle, aucun binaire de fournisseur lancé.

Le trousseau est remplacé par des jetons témoins (`CLAUDE_WITNESS`, `CURSOR_WITNESS`) ;
les dossiers Codex sont des dossiers vides jetables ; `shutil.which` répond un chemin
fictif pour que le confinement se construise sans que le client soit installé.
"""

from __future__ import annotations

import contextlib
import json
import subprocess
import tempfile
from pathlib import Path
from unittest import mock

import runner

CLAUDE_WITNESS = "claude-witness-access-token"
CURSOR_WITNESS = "cursor-witness-session-token"


def keychain_lookup(*, claude: bool = True, cursor: bool = True):
    """Réponses factices de `/usr/bin/security`, par service demandé."""

    def lookup(arguments, **_options):
        if "Claude Code-credentials" in arguments:
            if not claude:
                return subprocess.CompletedProcess(arguments, 44, b"", b"")
            payload = {"claudeAiOauth": {"accessToken": CLAUDE_WITNESS,
                                         "refreshToken": "claude-witness-refresh",
                                         "expiresAt": 4102444800000}}
            return subprocess.CompletedProcess(arguments, 0, json.dumps(payload).encode(), b"")
        if "cursor-access-token" in arguments:
            if not cursor:
                return subprocess.CompletedProcess(arguments, 44, "", "")
            return subprocess.CompletedProcess(arguments, 0, CURSOR_WITNESS + "\n", "")
        raise AssertionError(f"appel inattendu au trousseau : {arguments[:2]}")

    return lookup


@contextlib.contextmanager
def fake_isolation(*, claude: bool = True, cursor: bool = True):
    """Lancement isolé réel (confinement, session, nettoyage), trousseau factice."""

    with tempfile.TemporaryDirectory(prefix="probe-codex-") as codex, \
            tempfile.TemporaryDirectory(prefix="probe-codex-qual-") as qual, \
            mock.patch("claude_session.sys.platform", "darwin"), \
            mock.patch("claude_session.subprocess.run",
                       side_effect=keychain_lookup(claude=claude, cursor=cursor)) as keychain, \
            mock.patch("source_confinement.shutil.which",
                       side_effect=lambda name: f"/usr/local/bin/{Path(name).name}"), \
            mock.patch.object(runner, "potato_codex_home", return_value=Path(codex)), \
            mock.patch.object(runner, "potato_codex_qual_home", return_value=Path(qual)):
        yield keychain
