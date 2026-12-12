"""Modèle servi DÉCLARÉ PAR LE FOURNISSEUR, sur le chemin dédié `codex-potato-qual`.

Codex 0.160, lancé avec `--json` et ``RUST_LOG=codex_http_client::client=debug``,
écrit sur stderr une ligne par réponse HTTP reçue :

    <horodatage> DEBUG codex_http_client::client: Request completed method=POST
    url=<url> status=200 OK headers={…, "openai-model": "<modèle>"} version=HTTP/1.1

La valeur lue est l'en-tête `openai-model` de la réponse d'inférence du
fournisseur attendu : ni l'en-tête de session du client, ni les métadonnées
OpenTelemetry (qui ne font que répéter le modèle demandé), ni une déclaration
du modèle dans sa réponse.

Provenance : les outils reçoivent l'identifiant de session (CODEX_THREAD_ID),
aucun lien par identifiant ne prouverait donc rien. En mode `--json`, la
réponse du modèle, les commandes et leurs sorties partent sur stdout ; stderr
ne porte que les journaux du client. La preuve tient à ce canal : une seule
ligne de stderr qui n'est pas un journal du client rend la confirmation
« indémontrable » (`unproven`). Le banc vérifie cette séparation avant chaque
campagne, avec de fausses lignes produites par un outil et par le modèle.

Rien de brut ne sort d'ici : seuls les modèles lus, le nombre de réponses et
l'état de la confirmation sont rendus.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

DIAGNOSTIC_FILTER = "codex_http_client::client=debug"
SOURCE = "codex_http_client:response_header:openai-model"
# Requêtes d'inférence du fournisseur attendu (clé d'API, puis compte ChatGPT).
INFERENCE_URLS = frozenset({
    "https://api.openai.com/v1/responses",
    "https://chatgpt.com/backend-api/codex/responses",
})
STATUSES = ("complete", "absent", "unreadable", "unproven")

# Toute ligne de journal (quel que soit le niveau ou la cible) : jamais rendue.
_ANY_DIAGNOSTIC = re.compile(
    r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,9})?Z\s+(?:TRACE|DEBUG|INFO|WARN|ERROR)\s")
_CLIENT_LINE = re.compile(
    r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{1,9}Z DEBUG codex_http_client::client: (?P<message>.*)$")
_COMPLETED = re.compile(
    r"^Request completed method=(?P<method>[A-Z]+) url=(?P<url>\S+) "
    r"status=(?P<status>\d{3})(?: [^{}]*)? headers=(?P<headers>\{.*\}) version=HTTP/[0-9.]+$")
_MODEL_HEADER = re.compile(r'"openai-model": "(?P<value>[^"\\]*)"')
_MODEL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/\[\]-]{0,127}$")


@dataclass(frozen=True)
class ServedConfirmation:
    """``complete`` : chaque réponse d'inférence porte l'en-tête, lisible ;
    ``absent`` : aucune réponse d'inférence, ou une réponse sans en-tête ;
    ``unreadable`` : sortie tronquée ou valeur illisible ;
    ``unproven`` : stderr contient autre chose que les journaux du client.

    ``declared`` : valeurs lisibles déclarées par le fournisseur, même si la
    confirmation est incomplète (pour refuser un modèle incompatible). Vide
    si la provenance est indémontrable ou la sortie tronquée : une telle
    ligne ne devient jamais une déclaration fiable."""

    status: str
    models: tuple[str, ...] = ()
    responses: int = 0
    declared: tuple[str, ...] = ()

    def confirmed_models(self) -> list[str]:
        """Valeurs distinctes déclarées ; vide si la confirmation n'est pas complète."""
        return list(self.models) if self.status == "complete" else []

    def as_evidence(self) -> dict[str, object]:
        return {"source": SOURCE, "status": self.status, "responses": self.responses}


@dataclass(frozen=True)
class QualStreams:
    final_text: str
    error_text: str
    confirmation: ServedConfirmation


def read_confirmation(stderr: str, *, inference_urls=INFERENCE_URLS,
                      truncated: bool = False) -> ServedConfirmation:
    if truncated:
        return ServedConfirmation("unreadable")
    values: list[str] = []
    responses, missing, unreadable = 0, False, False
    for line in stderr.splitlines():
        if not line.strip():
            continue
        client = _CLIENT_LINE.match(line)
        if client is None:
            # Une ligne d'une autre origine : rien sur ce canal n'est prouvé.
            return ServedConfirmation("unproven")
        message = client.group("message")
        completed = _COMPLETED.match(message)
        if completed is None:
            unreadable |= message.startswith("Request completed")
            continue
        if (completed.group("method") != "POST" or completed.group("url") not in inference_urls
                or not completed.group("status").startswith("2")):
            continue
        responses += 1
        headers = completed.group("headers")
        found = [item.group("value") for item in _MODEL_HEADER.finditer(headers)]
        if headers.count('"openai-model":') != len(found) or not all(
                _MODEL_ID.match(value) for value in found):
            unreadable = True
            continue
        missing |= not found
        values.extend(found)
    declared = tuple(dict.fromkeys(values))
    if unreadable:
        return ServedConfirmation("unreadable", responses=responses, declared=declared)
    if responses == 0 or missing:
        return ServedConfirmation("absent", responses=responses, declared=declared)
    return ServedConfirmation("complete", declared, responses, declared)


def split_streams(stdout: str, stderr: str, *, inference_urls=INFERENCE_URLS,
                  stderr_truncated: bool = False) -> QualStreams:
    """Sortie brute de `codex exec --json` → réponse finale, erreurs, confirmation.

    Les journaux du client ne sont jamais recopiés (ils portent les en-têtes
    des réponses) ; seules les lignes d'erreur hors journal et les messages
    d'erreur des événements sont rendus, pour le diagnostic habituel.
    """
    final, errors = "", []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            if line.strip():
                errors.append(line)
            continue
        if not isinstance(event, dict):
            continue
        item = event.get("item")
        if (event.get("type") == "item.completed" and isinstance(item, dict)
                and item.get("type") == "agent_message"):
            final = str(item.get("text") or "")
        elif event.get("type") == "error":
            errors.append(str(event.get("message") or ""))
        elif event.get("type") == "turn.failed" and isinstance(event.get("error"), dict):
            errors.append(str(event["error"].get("message") or ""))
    if not stderr_truncated:
        # Tronqué, stderr peut commencer au milieu d'une ligne de journal (et de
        # ses en-têtes) : aucun fragment n'en est alors rendu.
        errors += [line for line in stderr.splitlines()
                   if line.strip() and not _ANY_DIAGNOSTIC.match(line)
                   and "headers={" not in line]
    return QualStreams(final, "\n".join(errors),
                       read_confirmation(stderr, inference_urls=inference_urls,
                                         truncated=stderr_truncated))
