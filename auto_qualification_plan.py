"""Éligibilité, fraîcheur et expiration : fonctions pures sur l'inventaire.

La fraîcheur se recalcule à partir de l'inventaire et de l'heure courante, à
chaque admission et à chaque construction des profils : un cache inchangé ne
reste pas frais indéfiniment, et une preuve expire même si rien n'a bougé.
Une source dont la dernière lecture n'est pas fraîche rend l'état inconnu :
rien n'est qualifié, mais aucun retrait n'est déduit pour un profil admis.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Mapping

from auto_qualification_policy import QUAL_ACCESS_PATH, model_allowed
from codex_model_cache import QUAL_SOURCE, STALE_AFTER, _parse_instant
from qualification_cases import CASES_VERSION

RETRYABLE_AFTER_INTERRUPTION = "interrupted"


def qual_source(inventory: Mapping[str, Any]) -> Mapping[str, Any] | None:
    return inventory["sources"].get(QUAL_SOURCE)


def source_reason(inventory: Mapping[str, Any], now: datetime) -> str | None:
    """Motif de refus lié à la source de qualification, ou None si elle est fraîche."""
    source = qual_source(inventory)
    if source is None:
        return "source_missing"
    if source["last_attempt"]["state"] != "fresh":
        return ("source_not_fresh" if source["last_attempt"]["state"] == "stale"
                else "source_state_unknown")
    valid = source["last_valid"]
    fetched = _parse_instant(valid["fetched_at"]) if valid else None
    if fetched is None or now - fetched > STALE_AFTER:
        return "source_not_fresh"
    return None


def _retired(entry: Mapping[str, Any], now: datetime) -> bool:
    for hint in entry["hints"]:
        moment = _parse_instant(hint["retirement_at"]) if hint["retirement_at"] else None
        if moment is not None and moment <= now:
            return True
    return False


def announcement_reason(entry: Mapping[str, Any], now: datetime) -> str | None:
    """Motif lié à l'annonce elle-même (liste, visibilité, API, retrait)."""
    announced = entry["evidence"]["announced"]
    if not announced["listed_in_latest"]:
        return "not_listed"
    if announced["visibility"] != "list":
        return "not_listed_visibility"
    if announced["supported_in_api"] is False:
        return "unsupported_in_api"
    if _retired(entry, now):
        return "retired"
    return None


def find_entry(inventory: Mapping[str, Any], candidate_id: str) -> Mapping[str, Any] | None:
    return next((entry for entry in inventory["entries"]
                 if entry["candidate_id"] == candidate_id), None)


def freshness_reason(inventory: Mapping[str, Any], candidate_id: str,
                     now: datetime) -> str | None:
    """Revérifié dans la transaction d'admission de chaque étape."""
    reason = source_reason(inventory, now)
    if reason is not None:
        return reason
    entry = find_entry(inventory, candidate_id)
    if entry is None:
        return "candidate_missing"
    return announcement_reason(entry, now)


def expiry_reason(entry: Mapping[str, Any], inventory: Mapping[str, Any], now: datetime, *,
                  config_sha256: str | None, requalify_after: timedelta) -> str | None:
    """Une qualification admise reste valable tant que rien de testé n'a changé."""
    qualification = entry["evidence"]["qualification"]
    if qualification is None or qualification["state"] != "admissible":
        return "not_admissible"
    completed = _parse_instant(qualification["completed_at"])
    if completed is None or now - completed > requalify_after:
        return "evidence_expired"
    if qualification["cases_version"] != CASES_VERSION:
        return "cases_changed"
    if config_sha256 is None or qualification["config_sha256"] != config_sha256:
        return "config_drift"
    source = qual_source(inventory)
    valid = source["last_valid"] if source else None
    if valid is None or valid["client_version"] != qualification["client_version"]:
        return "client_changed"
    # Une liste à jour qui ne contient plus le modèle, ou un retrait passé, retire
    # le profil ; une source périmée ne retire rien (état inconnu).
    if source["last_attempt"]["state"] == "fresh" and announcement_reason(entry, now) in (
            "not_listed", "unsupported_in_api"):
        return "not_listed"
    if _retired(entry, now):
        return "retired"
    return None


def _recent_attempts(entry: Mapping[str, Any], now: datetime, days: int) -> list[Mapping]:
    qualification = entry["evidence"]["qualification"]
    if qualification is None:
        return []
    cutoff = now - timedelta(days=days)
    return [attempt for attempt in qualification["attempts"]
            if (_parse_instant(attempt["started_at"]) or now) >= cutoff]


def candidate_reason(entry: Mapping[str, Any], inventory: Mapping[str, Any],
                     policy: Mapping[str, Any], now: datetime, *,
                     config_sha256: str | None) -> str | None:
    """Pourquoi ce candidat n'entre pas dans la campagne ; None s'il est éligible."""
    if entry["access_path"] not in policy["allowed"]["access_paths"] \
            or entry["access_path"] != QUAL_ACCESS_PATH:
        return "not_allowed"
    if entry["status"] == "configured":
        return "configured"
    if not model_allowed(policy, entry["model"]):
        return "not_allowed"
    reason = freshness_reason(inventory, entry["candidate_id"], now)
    if reason is not None:
        return reason
    if entry["qualification_state"] == "admissible" and expiry_reason(
            entry, inventory, now, config_sha256=config_sha256,
            requalify_after=timedelta(days=policy["requalify_after_days"])) is None:
        return "already_admissible"
    recent = _recent_attempts(entry, now, 30)
    if len(recent) >= policy["max_attempts_per_candidate_30d"]:
        return "max_attempts"
    cooldown = now - timedelta(days=policy["cooldown_days"])
    for attempt in recent:
        ended = _parse_instant(attempt["ended_at"]) or now
        if attempt["outcome"] in ("rejected", "inconclusive") and ended >= cooldown:
            return "cooldown"
    return None


def plan(inventory: Mapping[str, Any], policy: Mapping[str, Any], now: datetime, *,
         config_sha256: str | None) -> tuple[list[str], list[tuple[str, str]]]:
    """Candidats éligibles (ordre stable) et candidats écartés avec leur motif."""
    eligible: list[str] = []
    skipped: list[tuple[str, str]] = []
    for entry in inventory["entries"]:
        if entry["access_path"] != QUAL_ACCESS_PATH:
            continue
        reason = candidate_reason(entry, inventory, policy, now, config_sha256=config_sha256)
        if reason is None:
            eligible.append(entry["candidate_id"])
        else:
            skipped.append((entry["candidate_id"], reason))
    return eligible, skipped


def never_attempted(inventory: Mapping[str, Any], eligible: list[str]) -> list[str]:
    """Éligibles qu'aucune campagne n'a encore tentés : seuls candidats du
    déclenchement automatique. Une tentative enregistrée (admise, refusée,
    non concluante ou interrompue) n'est jamais relancée automatiquement."""
    kept = []
    for candidate_id in eligible:
        entry = find_entry(inventory, candidate_id)
        if entry is not None and entry["qualification_state"] == "never_attempted" \
                and entry["evidence"]["qualification"] is None:
            kept.append(candidate_id)
    return kept
