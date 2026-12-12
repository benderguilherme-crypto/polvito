"""Preuves de probe et de qualification d'une entrée d'inventaire (format v3).

Ces deux preuves restent séparées de l'annonce : une annonce ne prouve ni
qu'un modèle répond, ni qu'il sait tenir un rôle. Elles ne sont produites que
par une campagne de qualification réellement exécutée ; la migration v2 → v3
ne les fabrique jamais.

Un résultat négatif est conservé : une capacité testée puis échouée reste
``failed`` (avec sa date, sa campagne et sa preuve), distincte d'une capacité
jamais testée (``untested``). Une campagne qui n'a pas testé une capacité ne
remet jamais son ancien résultat à ``untested``.
"""

from __future__ import annotations

from typing import Any, Callable, Mapping

# État de l'entrée après sa dernière tentative de qualification.
QUALIFICATION_STATES = frozenset({
    "never_attempted", "admissible", "rejected", "inconclusive", "interrupted",
})
# Résultat d'une capacité : jamais testée, prouvée, testée et échouée, ou doute.
CAPABILITY_RESULTS = frozenset({"untested", "passed", "failed", "inconclusive"})
# Capacités qualifiables en 2a : lecture seule, aucune capacité d'écriture.
QUALIFIABLE = ("read_workspace", "structured_output", "review", "judge")
BASE = ("read_workspace", "structured_output")
# Source du modèle servi : fournisseur (preuve), écho du client (informatif), rien.
SERVED_MODEL_SOURCES = frozenset({"provider", "client_header", "none"})
MAX_ATTEMPTS_KEPT = 20
_SHA256 = frozenset("0123456789abcdef")


class EvidenceShapeError(ValueError):
    pass


def _sha(value: Any, context: str, *, nullable: bool = False) -> None:
    if value is None and nullable:
        return
    if not isinstance(value, str) or len(value) != 64 or set(value) - _SHA256:
        raise EvidenceShapeError(f"{context}: sha256 expected")


def _keys(value: Any, keys: set[str], context: str) -> None:
    if not isinstance(value, dict) or set(value) != keys:
        raise EvidenceShapeError(f"{context}: keys must be {sorted(keys)}")


def _count(value: Any, context: str) -> None:
    if type(value) is not int or value < 0:
        raise EvidenceShapeError(f"{context}: non-negative integer expected")


def validate_probe(probe: Any, context: str, check: Mapping[str, Callable]) -> None:
    """``check`` : validateurs d'horodatage, de texte et d'identifiant de l'inventaire."""
    if probe is None:
        return
    _keys(probe, {"checked_at", "campaign_id", "requested_model", "client_header_models",
                  "provider_confirmed_models", "served_model_source", "ok",
                  "evidence_path", "evidence_sha256"}, context)
    check["instant"](probe["checked_at"], f"{context} checked_at")
    check["component"](probe["campaign_id"], f"{context} campaign_id")
    check["component"](probe["requested_model"], f"{context} requested_model")
    for key in ("client_header_models", "provider_confirmed_models"):
        values = probe[key]
        if not isinstance(values, list) or len(values) > 8:
            raise EvidenceShapeError(f"{context}: {key} must be a short list")
        for item in values:
            check["text"](item, f"{context} {key}")
    if probe["served_model_source"] not in SERVED_MODEL_SOURCES:
        raise EvidenceShapeError(f"{context}: unknown served_model_source")
    if type(probe["ok"]) is not bool:
        raise EvidenceShapeError(f"{context}: ok must be a boolean")
    # La déclaration du fournisseur est facultative (décision de l'opérateur),
    # mais un état « confirmé » ne se fabrique pas : la source « provider »
    # exige les modèles déclarés, et des modèles déclarés exigent cette source.
    if (probe["served_model_source"] == "provider") != bool(probe["provider_confirmed_models"]):
        raise EvidenceShapeError(f"{context}: provider source and provider-confirmed models "
                                 "must go together")
    check["text"](probe["evidence_path"], f"{context} evidence_path", nullable=True)
    _sha(probe["evidence_sha256"], f"{context} evidence_sha256", nullable=True)


def _validate_capability(name: str, value: Any, context: str,
                         check: Mapping[str, Callable]) -> None:
    _keys(value, {"result", "checked_at", "campaign_id", "evidence_path",
                  "evidence_sha256", "reason"}, context)
    if value["result"] not in CAPABILITY_RESULTS:
        raise EvidenceShapeError(f"{context}: unknown result")
    untested = value["result"] == "untested"
    for key in ("checked_at", "campaign_id"):
        if (value[key] is None) != untested:
            raise EvidenceShapeError(f"{context}: {key} is set exactly when tested")
    check["instant"](value["checked_at"], f"{context} checked_at", nullable=True)
    check["component"](value["campaign_id"], f"{context} campaign_id", nullable=True)
    check["text"](value["evidence_path"], f"{context} evidence_path", nullable=True)
    _sha(value["evidence_sha256"], f"{context} evidence_sha256", nullable=True)
    check["text"](value["reason"], f"{context} reason", nullable=True)
    if value["result"] == "passed" and value["evidence_sha256"] is None:
        raise EvidenceShapeError(f"{context}: a passed capability requires its evidence")


def validate_qualification(qualification: Any, context: str,
                           check: Mapping[str, Callable]) -> None:
    if qualification is None:
        return
    _keys(qualification, {"campaign_id", "completed_at", "state", "client_version",
                          "cases_version", "config_sha256", "policy_sha256",
                          "capabilities", "attempts"}, context)
    check["component"](qualification["campaign_id"], f"{context} campaign_id")
    check["instant"](qualification["completed_at"], f"{context} completed_at")
    if qualification["state"] not in QUALIFICATION_STATES - {"never_attempted"}:
        raise EvidenceShapeError(f"{context}: unknown state")
    check["component"](qualification["client_version"], f"{context} client_version",
                       nullable=True)
    check["component"](qualification["cases_version"], f"{context} cases_version")
    _sha(qualification["config_sha256"], f"{context} config_sha256", nullable=True)
    _sha(qualification["policy_sha256"], f"{context} policy_sha256")
    capabilities = qualification["capabilities"]
    _keys(capabilities, set(QUALIFIABLE), f"{context} capabilities")
    for name, value in capabilities.items():
        _validate_capability(name, value, f"{context} {name}", check)
    if qualification["state"] == "admissible":
        for name in BASE:
            item = capabilities[name]
            if item["result"] != "passed" or item["campaign_id"] != qualification["campaign_id"]:
                raise EvidenceShapeError(
                    f"{context}: admissible requires the base proven by the same campaign")
    attempts = qualification["attempts"]
    if not isinstance(attempts, list) or not 0 < len(attempts) <= MAX_ATTEMPTS_KEPT:
        raise EvidenceShapeError(f"{context}: attempts must be a bounded non-empty list")
    for index, attempt in enumerate(attempts):
        where = f"{context} attempt {index}"
        _keys(attempt, {"campaign_id", "started_at", "ended_at", "outcome",
                        "calls_charged", "reason"}, where)
        check["component"](attempt["campaign_id"], f"{where} campaign_id")
        check["instant"](attempt["started_at"], f"{where} started_at")
        check["instant"](attempt["ended_at"], f"{where} ended_at")
        if attempt["outcome"] not in QUALIFICATION_STATES - {"never_attempted"}:
            raise EvidenceShapeError(f"{where}: unknown outcome")
        _count(attempt["calls_charged"], f"{where} calls_charged")
        check["text"](attempt["reason"], f"{where} reason", nullable=True)


def untested_capabilities() -> dict[str, dict[str, Any]]:
    return {name: {"result": "untested", "checked_at": None, "campaign_id": None,
                   "evidence_path": None, "evidence_sha256": None, "reason": None}
            for name in QUALIFIABLE}
