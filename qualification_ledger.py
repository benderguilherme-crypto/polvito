"""Budget atomique de la qualification automatique, dans governor.db.

Chaque appel de qualification est une réservation ordinaire du governor
(ancre `benchmark`, sans influence sur les décisions). Ce module ajoute les
plafonds propres à la qualification et les rend atomiques avec la
réservation : une seule transaction `BEGIN IMMEDIATE` contrôle la campagne,
le bail du candidat, les échéances, la fraîcheur fournie par l'appelant et les
trois plafonds (candidat, campagne, fenêtre glissante), puis insère toutes les
réservations de l'étape. SQLite n'admet qu'un écrivain à la fois : deux
processus ne peuvent jamais obtenir le même budget disponible.

Deux temps, deux transactions :
- l'admission d'une étape pose des PROVISIONS (`qualification_holds`) : elles
  comptent dans les plafonds candidat, campagne et fenêtre, mais ne sont pas
  « en vol » ;
- juste avant chaque lancement, `claim` transforme une provision en
  réservation du governor, revendiquée dans la même transaction, après les
  contrôles de financement du governor lui-même (`_funding_status` : budget
  de campagne, concurrence de campagne = 1 appel en vol, limites des pools
  de compte communs à la production et à la qualification). Les pools sont
  enregistrés avec la réservation : un appel de qualification en vol occupe
  `codex:account` comme un appel de run, et réciproquement.

Comptabilité : une provision non utilisée est rendue ; une réservation
revendiquée reste comptée, même si l'issue est inconnue (panne, crash, délai
dépassé). La revendication est toujours validée avant le lancement.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from typing import Any, Callable, Mapping, Sequence
from uuid import uuid4

from governor import CHARGED_STATES, BudgetRefused, ResourceGovernor
from process_identity import _persisted_process_status, process_identity

ACCESS_BINDING = "codex-potato-qual:access"
LEDGER_SCHEMA = """
CREATE TABLE IF NOT EXISTS qualification_campaigns (
    id TEXT PRIMARY KEY REFERENCES budgets(root_run_id),
    policy_sha256 TEXT NOT NULL,
    opened_at TEXT NOT NULL,
    deadline_at TEXT NOT NULL,
    calls_cap INTEGER NOT NULL CHECK (calls_cap > 0),
    state TEXT NOT NULL CHECK (state IN ('open','closed','abandoned')),
    owner_json TEXT NOT NULL,
    closed_at TEXT,
    reason TEXT
);
CREATE TABLE IF NOT EXISTS qualification_leases (
    campaign_id TEXT NOT NULL REFERENCES qualification_campaigns(id),
    candidate_id TEXT NOT NULL,
    started_at TEXT NOT NULL,
    deadline_at TEXT NOT NULL,
    calls_cap INTEGER NOT NULL CHECK (calls_cap > 0),
    retries_used INTEGER NOT NULL DEFAULT 0 CHECK (retries_used IN (0,1)),
    state TEXT NOT NULL CHECK (state IN ('active','closed','abandoned')),
    owner_json TEXT NOT NULL,
    outcome TEXT,
    closed_at TEXT,
    PRIMARY KEY (campaign_id, candidate_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS qualification_leases_active
ON qualification_leases(candidate_id) WHERE state='active';
CREATE TABLE IF NOT EXISTS qualification_calls (
    reservation_id TEXT PRIMARY KEY REFERENCES reservations(id),
    campaign_id TEXT NOT NULL REFERENCES qualification_campaigns(id),
    candidate_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    capability TEXT NOT NULL,
    case_name TEXT NOT NULL,
    retry INTEGER NOT NULL CHECK (retry IN (0,1)),
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS qualification_calls_created ON qualification_calls(created_at);
CREATE TABLE IF NOT EXISTS qualification_holds (
    id TEXT PRIMARY KEY,
    campaign_id TEXT NOT NULL REFERENCES qualification_campaigns(id),
    candidate_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    capability TEXT NOT NULL,
    case_name TEXT NOT NULL,
    retry INTEGER NOT NULL CHECK (retry IN (0,1)),
    created_at TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('held','claimed','released')),
    reservation_id TEXT REFERENCES reservations(id),
    owner_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS qualification_holds_state ON qualification_holds(state, created_at);
CREATE INDEX IF NOT EXISTS qualification_calls_candidate
ON qualification_calls(campaign_id, candidate_id);
"""


class QualificationRefused(BudgetRefused):
    """Refus motivé ; ``code`` est affiché tel quel à l'opérateur."""

    def __init__(self, code: str, detail: str | None = None):
        super().__init__(code if detail is None else f"{code}: {detail}")
        self.code = code


def stamp(moment: datetime) -> str:
    """Même forme que les horodatages du governor : comparables en texte."""
    return moment.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def owner_identity() -> dict[str, Any]:
    identity = process_identity(os.getpid())
    return identity or {"pid": os.getpid(), "boot_id": None, "process_start_id": None}


def _owner_alive(owner_json: str) -> bool:
    """Seule une identité de processus identique compte comme vivante."""
    try:
        owner = json.loads(owner_json)
    except ValueError:
        return False
    return isinstance(owner, dict) and _persisted_process_status(owner) == "process_identity_match"


class QualificationLedger:
    def __init__(self, governor: ResourceGovernor, *,
                 now: Callable[[], datetime] = lambda: datetime.now(UTC),
                 owner: Mapping[str, Any] | None = None,
                 owner_alive: Callable[[str], bool] = _owner_alive):
        self.governor = governor
        self.now = now
        self.owner_json = json.dumps(dict(owner or owner_identity()), sort_keys=True)
        self.owner_alive = owner_alive
        with governor._connection() as connection:
            connection.executescript(LEDGER_SCHEMA)

    # ── Nettoyage après crash ─────────────────────────────────────────────

    def _sweep_locked(self, connection, moment: datetime) -> None:
        """Réservations orphelines (governor), puis baux et campagnes abandonnés."""
        self.governor._sweep_stale_locked(connection)
        now = stamp(moment)
        for row in connection.execute(
            "SELECT campaign_id,candidate_id,owner_json,deadline_at FROM qualification_leases"
            " WHERE state='active'"
        ).fetchall():
            if row["owner_json"] != self.owner_json and (
                    not self.owner_alive(row["owner_json"]) or row["deadline_at"] < now):
                connection.execute(
                    "UPDATE qualification_leases SET state='abandoned',outcome='interrupted',"
                    "closed_at=? WHERE campaign_id=? AND candidate_id=?",
                    (now, row["campaign_id"], row["candidate_id"]))
        for row in connection.execute(
            "SELECT h.id, h.owner_json, l.state AS lease_state FROM qualification_holds h"
            " LEFT JOIN qualification_leases l ON l.campaign_id=h.campaign_id"
            " AND l.candidate_id=h.candidate_id WHERE h.state='held'"
        ).fetchall():
            # Une provision jamais revendiquée n'a lancé aucun processus : rendue.
            if row["lease_state"] != "active" or (
                    row["owner_json"] != self.owner_json
                    and not self.owner_alive(row["owner_json"])):
                connection.execute(
                    "UPDATE qualification_holds SET state='released' WHERE id=?", (row["id"],))
        for row in connection.execute(
            "SELECT id,owner_json,deadline_at FROM qualification_campaigns WHERE state='open'"
        ).fetchall():
            if row["owner_json"] != self.owner_json and (
                    not self.owner_alive(row["owner_json"]) or row["deadline_at"] < now):
                connection.execute(
                    "UPDATE qualification_campaigns SET state='abandoned',closed_at=?,"
                    "reason='interrupted' WHERE id=?", (now, row["id"]))

    def reconcile(self) -> None:
        with self.governor._write() as connection:
            self._sweep_locked(connection, self.now())

    # ── Campagne et bail ──────────────────────────────────────────────────

    def open_campaign(self, *, policy_sha256: str, duration: timedelta,
                      calls_cap: int) -> str:
        campaign_id = "qual-" + uuid4().hex[:16]
        moment = self.now()
        with self.governor._write() as connection:
            self._sweep_locked(connection, moment)
            running = connection.execute(
                "SELECT id FROM qualification_campaigns WHERE state='open'").fetchone()
            if running is not None:
                raise QualificationRefused("campaign_running", running["id"])
            connection.execute(
                "INSERT INTO budgets VALUES (?,?,?,?,?,?)",
                (campaign_id, "adhoc", calls_cap, 1, 1, stamp(moment)))
            connection.execute(
                "INSERT INTO qualification_campaigns VALUES (?,?,?,?,?,?,?,?,?)",
                (campaign_id, policy_sha256, stamp(moment), stamp(moment + duration),
                 calls_cap, "open", self.owner_json, None, None))
        return campaign_id

    def acquire_lease(self, campaign_id: str, candidate_id: str, *,
                      duration: timedelta, calls_cap: int) -> None:
        moment = self.now()
        with self.governor._write() as connection:
            self._sweep_locked(connection, moment)
            campaign = self._open_campaign_locked(connection, campaign_id, moment)
            deadline = min(moment + duration, _parse(campaign["deadline_at"]))
            busy = connection.execute(
                "SELECT campaign_id FROM qualification_leases WHERE candidate_id=?"
                " AND state='active'", (candidate_id,)).fetchone()
            if busy is not None:
                raise QualificationRefused("lease_held", busy["campaign_id"])
            connection.execute(
                "INSERT INTO qualification_leases VALUES (?,?,?,?,?,?,?,?,?,?)",
                (campaign_id, candidate_id, stamp(moment), stamp(deadline), calls_cap, 0,
                 "active", self.owner_json, None, None))

    def close_lease(self, campaign_id: str, candidate_id: str, outcome: str) -> None:
        with self.governor._write() as connection:
            connection.execute(
                "UPDATE qualification_leases SET state='closed',outcome=?,closed_at=?"
                " WHERE campaign_id=? AND candidate_id=? AND state='active'",
                (outcome, stamp(self.now()), campaign_id, candidate_id))

    def close_campaign(self, campaign_id: str, reason: str) -> None:
        with self.governor._write() as connection:
            connection.execute(
                "UPDATE qualification_campaigns SET state='closed',closed_at=?,reason=?"
                " WHERE id=? AND state='open'", (stamp(self.now()), reason, campaign_id))

    def _open_campaign_locked(self, connection, campaign_id: str, moment: datetime):
        campaign = connection.execute(
            "SELECT * FROM qualification_campaigns WHERE id=?", (campaign_id,)).fetchone()
        if campaign is None or campaign["state"] != "open":
            raise QualificationRefused("campaign_closed")
        if campaign["owner_json"] != self.owner_json:
            raise QualificationRefused("campaign_not_owned")
        if _parse(campaign["deadline_at"]) <= moment:
            raise QualificationRefused("deadline_insufficient", "campagne")
        return campaign

    # ── Admission atomique ────────────────────────────────────────────────

    def admit_stage(self, *, campaign_id: str, candidate_id: str, profile_id: str,
                    stage: str, cases: Sequence[tuple[str, str]], policy_sha256: str,
                    candidate_cap: int, window_cap: int, window: timedelta,
                    call_timeout: timedelta, retry: bool = False,
                    precheck: Callable[[], str | None] = lambda: None) -> list[str]:
        """Réserve ``cases`` (capacité, cas) en une transaction, ou refuse tout.

        ``retry`` : une seule relance d'infrastructure par candidat, comptée
        comme tout autre appel.
        """
        count = len(cases)
        if count < 1 or (retry and count != 1):
            raise ValueError("a stage reserves at least one call, a retry exactly one")
        moment = self.now()
        with self.governor._write() as connection:
            self._sweep_locked(connection, moment)
            campaign = self._open_campaign_locked(connection, campaign_id, moment)
            if campaign["policy_sha256"] != policy_sha256:
                raise QualificationRefused("policy_changed")
            lease = connection.execute(
                "SELECT * FROM qualification_leases WHERE campaign_id=? AND candidate_id=?",
                (campaign_id, candidate_id)).fetchone()
            if lease is None or lease["state"] != "active":
                raise QualificationRefused("lease_missing")
            if lease["owner_json"] != self.owner_json:
                raise QualificationRefused("lease_not_owned")
            needed = moment + call_timeout * count
            if needed > _parse(lease["deadline_at"]) or needed > _parse(campaign["deadline_at"]):
                raise QualificationRefused("deadline_insufficient")
            if retry and lease["retries_used"]:
                raise QualificationRefused("retry_exhausted")
            reason = precheck()
            if reason is not None:
                raise QualificationRefused(reason)
            charged = _charged(connection, "q.campaign_id=? AND q.candidate_id=?",
                               (campaign_id, candidate_id))
            if charged + count > min(candidate_cap, lease["calls_cap"]):
                raise QualificationRefused("candidate_cap", f"{charged} consommés")
            charged = _charged(connection, "q.campaign_id=?", (campaign_id,))
            if charged + count > campaign["calls_cap"]:
                raise QualificationRefused("campaign_cap", f"{charged} consommés")
            charged = _charged(connection, "q.created_at>=?", (stamp(moment - window),))
            if charged + count > window_cap:
                raise QualificationRefused("window_cap", f"{charged} consommés")
            identifiers = []
            for capability, case_name in cases:
                hold_id = str(uuid4())
                connection.execute(
                    "INSERT INTO qualification_holds VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (hold_id, campaign_id, candidate_id, stage, capability, case_name,
                     int(retry), stamp(moment), "held", None, self.owner_json))
                identifiers.append(hold_id)
            if retry:
                connection.execute(
                    "UPDATE qualification_leases SET retries_used=1"
                    " WHERE campaign_id=? AND candidate_id=?", (campaign_id, candidate_id))
        return identifiers

    def claim(self, hold_id: str, *, profile_id: str, call_timeout: timedelta,
              pool_ids: Sequence[str] = (),
              pool_limits: Mapping[str, Mapping[str, Any]] | None = None) -> str:
        """Provision → réservation revendiquée, AVANT le lancement, en une transaction.

        Les contrôles de financement du governor s'appliquent tels quels :
        budget de la campagne, un seul appel en vol par campagne, limites des
        pools (communes aux runs). Refus : la provision est rendue.
        """
        moment = self.now()
        with self.governor._write() as connection:
            self._sweep_locked(connection, moment)
            hold = connection.execute(
                "SELECT * FROM qualification_holds WHERE id=?", (hold_id,)).fetchone()
            if hold is None or hold["state"] != "held" or hold["owner_json"] != self.owner_json:
                raise QualificationRefused("reservation_unavailable")
            refusal = self._claim_refusal(connection, hold, moment, profile_id=profile_id,
                                          call_timeout=call_timeout, pool_ids=pool_ids,
                                          pool_limits=pool_limits)
            if refusal is not None:
                # Refus : la provision est rendue dans cette même transaction.
                connection.execute(
                    "UPDATE qualification_holds SET state='released' WHERE id=?", (hold_id,))
            else:
                reservation_id = self._activate_locked(connection, hold, moment,
                                                       profile_id=profile_id, pool_ids=pool_ids)
        if refusal is not None:
            raise refusal
        return reservation_id

    def _claim_refusal(self, connection, hold, moment, *, profile_id, call_timeout, pool_ids,
                       pool_limits) -> QualificationRefused | None:
        campaign_id, candidate_id = hold["campaign_id"], hold["candidate_id"]
        try:
            campaign = self._open_campaign_locked(connection, campaign_id, moment)
        except QualificationRefused as refused:
            return refused
        lease = connection.execute(
            "SELECT * FROM qualification_leases WHERE campaign_id=? AND candidate_id=?",
            (campaign_id, candidate_id)).fetchone()
        if lease is None or lease["state"] != "active":
            return QualificationRefused("lease_missing")
        needed = moment + call_timeout
        if needed > _parse(lease["deadline_at"]) or needed > _parse(campaign["deadline_at"]):
            return QualificationRefused("deadline_insufficient")
        candidate = {"profile_id": profile_id, "access_binding_id": ACCESS_BINDING,
                     "pool_ids": list(pool_ids), "pool_limits": dict(pool_limits or {})}
        funded, reason = self.governor._funding_status(connection, candidate, campaign_id,
                                                       None, None)
        return None if funded else QualificationRefused(reason)

    def _activate_locked(self, connection, hold, moment, *, profile_id, pool_ids) -> str:
        campaign_id, candidate_id = hold["campaign_id"], hold["candidate_id"]
        sequence = connection.execute(
            "SELECT COUNT(*) FROM reservations WHERE root_run_id=?",
            (campaign_id,)).fetchone()[0] + 1
        reservation_id = str(uuid4())
        self.governor._insert_reservation_locked(connection, (
            reservation_id, campaign_id, campaign_id, "", "benchmark",
            f"{candidate_id}#{hold['stage']}", None, None, sequence, None,
            "qualification", "qualification", "work", profile_id, ACCESS_BINDING,
            None, json.dumps({"stage": hold["stage"], "capability": hold["capability"],
                              "case": hold["case_name"]}, sort_keys=True),
            None, 0, "proposed", os.getpid(), self.governor._boot_id(),
            stamp(moment), None, stamp(moment)), pool_ids)
        connection.execute(
            "INSERT INTO qualification_calls VALUES (?,?,?,?,?,?,?,?)",
            (reservation_id, campaign_id, candidate_id, hold["stage"], hold["capability"],
             hold["case_name"], hold["retry"], hold["created_at"]))
        connection.execute(
            "UPDATE qualification_holds SET state='claimed',reservation_id=? WHERE id=?",
            (reservation_id, hold["id"]))
        return reservation_id

    def release_unclaimed(self, hold_ids: Sequence[str]) -> None:
        """Rend les provisions jamais revendiquées (aucun lancement n'a eu lieu)."""
        with self.governor._write() as connection:
            for hold_id in hold_ids:
                connection.execute(
                    "UPDATE qualification_holds SET state='released' WHERE id=?"
                    " AND state='held'", (hold_id,))

    # ── Lecture ───────────────────────────────────────────────────────────

    def usage(self, *, window: timedelta, campaign_id: str | None = None) -> dict[str, Any]:
        moment = self.now()
        with self.governor._connection() as connection:
            window_used = _charged(connection, "q.created_at>=?", (stamp(moment - window),))
            per_candidate = {}
            if campaign_id is not None:
                for row in connection.execute(
                    "SELECT q.candidate_id AS candidate, COUNT(*) AS used"
                    " FROM qualification_calls q JOIN reservations r ON r.id=q.reservation_id"
                    f" WHERE q.campaign_id=? AND r.state IN ({','.join('?' * len(CHARGED_STATES))})"
                    " GROUP BY q.candidate_id", (campaign_id, *CHARGED_STATES)).fetchall():
                    per_candidate[row["candidate"]] = row["used"]
        return {"window_used": window_used, "per_candidate": per_candidate,
                "campaign_used": sum(per_candidate.values())}


def _charged(connection, condition: str, arguments: tuple) -> int:
    """Appels consommés (réservations comptées) + provisions encore posées."""
    marks = ",".join("?" * len(CHARGED_STATES))
    reserved = connection.execute(
        "SELECT COUNT(*) FROM qualification_calls q JOIN reservations r"
        f" ON r.id=q.reservation_id WHERE r.state IN ({marks}) AND {condition}",
        (*CHARGED_STATES, *arguments)).fetchone()[0]
    held = connection.execute(
        f"SELECT COUNT(*) FROM qualification_holds q WHERE q.state='held' AND {condition}",
        arguments).fetchone()[0]
    return reserved + held


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))
