"""Fixtures communes des tests Model Discovery : caches et runtimes temporaires.

Le cache de Potato est simulé par un fichier temporaire ; le vrai cache Codex
n'est jamais lu et aucun runtime réel n'est écrit.
"""

import json
import os
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

import codex_model_cache
import model_discovery as discovery
import potato

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 10, 8, 15, 0, tzinfo=UTC)
SECRET_MARKERS = ("operator@example.test", "acct-9f8e7d", "etag-secret-value")
POTATO_PATH = "codex@codex-potato-home"
ESC = "\x1b]0;PWNED\x07\x1b[2J"


def stamp(moment):
    return moment.isoformat().replace("+00:00", "Z")


def cache_payload(models, *, fetched_at=None, **extra):
    payload = {
        "fetched_at": fetched_at or stamp(NOW - timedelta(hours=1)),
        "etag": "etag-secret-value",
        "client_version": "0.160.0",
        "identity": {"email": "operator@example.test", "account_id": "acct-9f8e7d"},
        "models": models,
    }
    payload.update(extra)
    return payload


def model(slug, visibility="list", upgrade=None, **extra):
    return {"slug": slug, "visibility": visibility, "supported_in_api": True,
            "upgrade": upgrade, "description": "texte libre", **extra}


DEFAULT_MODELS = [
    model("gpt-5.6-sol"),
    model("gpt-6.1-sol"),
    model("gpt-reserve", visibility="hide"),
    model("gpt-5.5", visibility="hide", upgrade={
        "model": "gpt-6.1-sol", "retirement_at": "2026-10-14T19:00:00Z",
        "migration_markdown": "GPT-5.5 retires soon.",
    }),
]


class Workspace(unittest.TestCase):
    """Le cache de Potato est un fichier temporaire ; le vrai n'est jamais lu."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="potato-discovery-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.runtime = self.base / "runtime"
        self.cache = self.base / "potato-codex-home" / "models_cache.json"
        self.cache.parent.mkdir()
        self.profiles = dict(potato.CONFIG["profiles"])
        # Scénario du 8 oct. : codex-default servait alors gpt-5.6-sol et gpt-6.1-sol était
        # nouveau. Figé ici : la découverte se teste sur ce cas, pas sur la configuration
        # du jour (codex-default = gpt-6.1-sol depuis le 7 nov.).
        self.profiles["codex-default"] = {**self.profiles["codex-default"],
                                          "model": "gpt-5.6-sol"}
        environment = mock.patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop(discovery.CODEX_CACHE_ENV, None)
        # Runtime maîtrisé : les profils admis du vrai runtime n'entrent jamais ici.
        os.environ["POTATO_RUNTIME_ROOT"] = str(self.runtime)
        default = mock.patch.object(codex_model_cache, "default_codex_cache",
                                    return_value=self.cache)
        default.start()
        self.addCleanup(default.stop)
        # Horloge maîtrisée : un chemin sans `now` explicite (crochet de sélection,
        # session) lit NOW, comme les caches écrits par le test. Seuils inchangés.
        clock = mock.patch.object(codex_model_cache, "now_utc", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)
        for state in (discovery._DISCOVERED, discovery._SHOWN):
            state.clear()
            self.addCleanup(state.clear)

    def write_cache(self, payload, path=None):
        target = path or self.cache
        if isinstance(payload, (bytes, str)):
            target.write_bytes(payload.encode() if isinstance(payload, str) else payload)
        else:
            target.write_text(json.dumps(payload))
        return target

    def discover(self, **kwargs):
        return discovery.discover(self.runtime, self.profiles, now=kwargs.pop("now", NOW),
                                  **kwargs)

    def entries(self, result):
        return {entry["model"]: entry for entry in result.inventory["entries"]}

    def source(self, result, source_id=discovery.CODEX_SOURCE):
        return result.inventory["sources"][source_id]
