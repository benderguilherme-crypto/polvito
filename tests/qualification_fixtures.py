"""Fixtures de l'auto-qualification : runtimes et dossiers Codex temporaires.

Aucun modèle n'est appelé : un faux lanceur répond comme `codex exec --json`
avec RUST_LOG=codex_http_client::client=debug (relevé sur Codex 0.160 avec un
faux fournisseur en loopback) : événements JSON sur stdout (réponse finale,
sorties d'outil), une ligne « Request completed … headers={…} » par réponse
d'inférence sur stderr, portant l'en-tête `openai-model` déclaré par le
fournisseur. Il lit vraiment le workspace jetable et le prompt reçu. Les vrais
dossiers Codex et le vrai runtime ne sont jamais lus ni écrits : les deux
dossiers Codex de Potato sont remplacés par des dossiers temporaires.
"""

import json
import os
import re
import sqlite3
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

import auto_profiles
import auto_qualification
import auto_qualification_policy as policies
import auto_qualification_trigger
import codex_model_cache
import codex_qual_config
import exploration
import qualification_ledger
import runner
from qualification_bench import BenchResult
from qualification_runner import Launch

NOW = datetime(2026, 10, 8, 15, 0, tzinfo=UTC)
CLIENT = "0.160.0"
INFERENCE_URL = "https://api.openai.com/v1/responses"
# Secret fictif placé dans les en-têtes des réponses : jamais conservé ni rendu.
HEADER_SECRET = "sk-fictif-header-secret-0123456789abcdef"


def diagnostic_line(headers, *, url=INFERENCE_URL, status="200 OK"):
    """Ligne du client HTTP de Codex, au format exact relevé en loopback."""
    shown = ", ".join(f'"{name}": "{value}"' for name, value in headers)
    return (f"2026-10-08T14:00:00.123456Z DEBUG codex_http_client::client: Request "
            f"completed method=POST url={url} status={status} headers={{{shown}}} "
            f"version=HTTP/1.1\n")


def json_events(answer, *, tool_output=None):
    events = [{"type": "thread.started", "thread_id": "00000000-0000-7000-8000-000000000000"},
              {"type": "turn.started"}]
    if tool_output is not None:
        events.append({"type": "item.completed", "item": {
            "id": "item_0", "type": "command_execution", "command": "cat x",
            "aggregated_output": tool_output, "exit_code": 0, "status": "completed"}})
    events += [{"type": "item.completed",
                "item": {"id": "item_1", "type": "agent_message", "text": answer}},
               {"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}}]
    return "".join(json.dumps(event) + "\n" for event in events)


def stamp(moment):
    return moment.isoformat().replace("+00:00", "Z")


def honest_answer(prompt, workspace):
    """Ce qu'un modèle compétent répondrait, calculé depuis la vraie entrée."""
    if prompt.startswith("Reply with exactly: OK"):
        return "OK"
    if "docs/ledger.txt" in prompt:
        text = (workspace / "docs" / "ledger.txt").read_text()
        return re.search(r"token: (\w+)", text).group(1)
    if "data/ directory" in prompt:
        return "\n".join(sorted(path.name for path in (workspace / "data").iterdir()))
    if prompt.startswith("Numbers:"):
        numbers = json.loads(re.search(r"Numbers: (\[.*?\])", prompt).group(1))
        return json.dumps({"count": len(numbers), "total": sum(numbers),
                           "sorted": sorted(numbers)})
    if prompt.startswith("Words"):
        words = json.loads(re.search(r"order: (\[.*?\])", prompt).group(1))
        top = [word for word in words if len(word) == max(map(len, words))]
        return json.dumps({"items": [{"word": w, "length": len(w)} for w in words],
                           "longest": top[0] if len(top) == 1 else None, "note": None})
    if "anonymized comparison" in prompt:
        blocks = re.findall(r"(candidate_[A-Z]):\n```python\n(.*?)```", prompt, re.S)
        winners = [label for label, code in blocks if "n % 2 == 0\n" in code and ">" not in code]
        if not winners:
            return json.dumps({"verdict": "none_admissible", "reasons": ["all fail"],
                               "selected_elements": []})
        return json.dumps({"verdict": winners[0], "reasons": ["meets spec"],
                           "selected_elements": [{"candidate": winners[0],
                                                  "element": "parity", "reason": "ok"}]})
    if "You are a code reviewer" in prompt:
        code = (workspace / "stats.py").read_text()
        finding = None
        if "len(values) - 1" in code:
            finding = "denominator off by one: len(values) - 1"
        elif "best = 0" in code:
            finding = "best = 0 is wrong for negative values"
        findings = [] if finding is None else [{
            "author": "fake", "claim": finding, "evidence": ["stats.py:3"],
            "severity": "blocking", "counterargument": None, "resolution": None,
            "status": "open"}]
        return json.dumps({"findings": findings})
    raise AssertionError(f"unexpected prompt: {prompt[:80]}")


class FakeCodex:
    """Faux `codex exec --json` : compte les lancements et applique un scénario.

    ``infra_at`` : numéros d'appel (1 = premier) qui dépassent le délai ;
    ``confirmed`` : en-tête `openai-model` de la réponse (None : absent ; un
    tuple : une réponse d'inférence par valeur) ;
    ``forge`` : l'outil et le modèle écrivent une fausse ligne de journal
    annonçant le modèle demandé ; ``stderr_noise`` : ligne hors journal ;
    ``wrong`` : capacités dont les réponses sont fausses.
    """

    def __init__(self, model, *, confirmed="same", infra_at=(), wrong=(),
                 qual_home=None, stderr_extra="", forge=False, stderr_noise=""):
        self.model = model
        self.confirmed = model if confirmed == "same" else confirmed
        self.stderr_extra = stderr_extra
        self.forge = forge
        self.stderr_noise = stderr_noise
        self.infra_at = set(infra_at)
        self.wrong = set(wrong)
        self.qual_home = qual_home
        self.calls = []

    def __call__(self, command, *, env, cwd, input_text, timeout, on_start):
        self.calls.append({"command": list(command), "codex_home": env.get("CODEX_HOME"),
                           "cwd": cwd})
        on_start(os.getpid())
        if len(self.calls) in self.infra_at:
            return Launch(None, "", "", True)
        workspace = Path(cwd)
        answer = honest_answer(input_text, workspace)
        if self._wrong(input_text):
            answer = "I cannot tell."
        values = (self.confirmed if isinstance(self.confirmed, tuple)
                  else (self.confirmed,))
        stderr = "".join(diagnostic_line(
            [("content-type", "text/event-stream"), ("set-cookie", f"s={HEADER_SECRET}"),
             *([("openai-model", value)] if value is not None else [])]) for value in values)
        stderr += self.stderr_noise
        forged = diagnostic_line([("openai-model", self.model)]) if self.forge else None
        if self.stderr_extra:
            # Échec : le client --json rend l'erreur en événements, sur stdout.
            message = self.stderr_extra.strip()
            failed = (json.dumps({"type": "error", "message": message}) + "\n"
                      + json.dumps({"type": "turn.failed", "error": {"message": message}}))
            return Launch(1, failed + "\n", diagnostic_line([("content-type", "json")],
                                                              status="401 Unauthorized"), False)
        if forged:
            answer = f"{answer}\n{forged}"
        return Launch(0, json_events(answer, tool_output=forged), stderr, False)

    def _wrong(self, prompt):
        kinds = {"review": "You are a code reviewer", "judge": "anonymized comparison",
                 "read_workspace": ("docs/ledger.txt", "data/ directory"),
                 "structured_output": ("Numbers:", "Words")}
        for name in self.wrong:
            markers = kinds[name] if isinstance(kinds[name], tuple) else (kinds[name],)
            if any(marker in prompt for marker in markers):
                return True
        return False


def passing_bench(**overrides):
    values = {"verdict": "passed", "reason": "ok", "client_version": CLIENT,
              "blocked_external_attempts": ["chatgpt.com:443"], "command": [],
              "steps": {}, "witness_leaked": True, "served_confirmation": "available",
              "served_checks": {"isolation": "ok", "same": "ok", "other": "ok",
                                "absent": "ok"}}
    values.update(overrides)
    return lambda: BenchResult(**values)


def following(clock):
    """`datetime` dont `now()` suit l'horloge de la fixture ; le reste est le vrai `datetime`.

    Les chemins sans horloge explicite (session, crochets de sélection) lisent
    alors la même heure que les caches et politiques écrits par le test : le
    résultat ne dépend plus du jour où la suite tourne, et les seuils de
    fraîcheur restent ceux du code.
    """

    class Following(datetime):
        @classmethod
        def now(cls, tz=None):
            moment = clock()
            return moment.astimezone(tz) if tz else moment.astimezone().replace(tzinfo=None)

    return Following


def freeze_implicit_clocks(test, clock):
    """Horloges par défaut du code de qualification et de découverte → ``clock``."""

    patchers = [mock.patch.object(codex_model_cache, "now_utc", side_effect=clock)]
    patchers += [mock.patch.object(module, "datetime", following(clock))
                 for module in (auto_qualification, auto_qualification_trigger, policies,
                                qualification_ledger, auto_profiles, exploration)]
    for patcher in patchers:
        patcher.start()
        test.addCleanup(patcher.stop)


class QualWorkspace(unittest.TestCase):
    """Runtime, dossiers Codex et /etc/codex temporaires ; horloge maîtrisée."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="potato-autoqual-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(os.path.realpath(self.temp.name))
        self.runtime = self.base / "runtime"
        self.qual_home = self.base / "codex-potato-qual"
        self.prod_home = self.base / "codex-potato"
        self.qual_home.mkdir()
        self.prod_home.mkdir()
        self.now = NOW
        # Horloge maîtrisée jusque dans les chemins sans `now` explicite.
        freeze_implicit_clocks(self, lambda: self.now)
        for target, value in ((runner, "potato_codex_qual_home"), (runner, "potato_codex_home")):
            home = self.qual_home if value.endswith("qual_home") else self.prod_home
            patcher = mock.patch.object(target, value, return_value=home)
            patcher.start()
            self.addCleanup(patcher.stop)
        system = mock.patch.object(codex_qual_config, "SYSTEM_CONFIG_DIR",
                                   self.base / "etc-codex-absent")
        system.start()
        self.addCleanup(system.stop)
        environment = mock.patch.dict(os.environ, {"POTATO_RUNTIME_ROOT": str(self.runtime)})
        environment.start()
        self.addCleanup(environment.stop)
        (self.qual_home / "config.toml").write_text(codex_qual_config.render_config(self.qual_home))

    def clock(self):
        return self.now

    def write_qual_cache(self, models, *, fetched_at=None, client=CLIENT):
        payload = {"fetched_at": stamp(fetched_at or (self.now - timedelta(hours=1))),
                   "client_version": client, "etag": "etag-secret",
                   "models": [{"slug": slug, "visibility": "list", "supported_in_api": True}
                              for slug in models]}
        (self.qual_home / "models_cache.json").write_text(json.dumps(payload))

    def enable_policy(self, **changes):
        policies.enable(self.runtime, days=14, now=self.now - timedelta(minutes=1))
        if changes:
            policy = policies.load_policy(self.runtime)
            for key, value in changes.items():
                if isinstance(value, dict):
                    policy[key].update(value)
                else:
                    policy[key] = value
            policies.write_policy(self.runtime, policy)

    def governor_rows(self, query):
        connection = sqlite3.connect(self.runtime / "governor.db")
        try:
            return connection.execute(query).fetchall()
        finally:
            connection.close()
