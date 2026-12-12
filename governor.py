"""Durable, process-safe execution budgets and mandatory evidence holds."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence
from uuid import uuid4
from policy import AdmissionRefused


DEFAULT_LIMITS = {
    "run": {"invocations": 8, "concurrency": 4, "retries": 2},
    "adhoc": {"invocations": 1},
    "planning": {"invocations": 2},
}
METHOD_INVOCATIONS = {"policy": 0, "command": 1, "independent_review": 1}
ANCHOR_KINDS = frozenset({"attempt", "planning", "adhoc", "benchmark"})
CHARGED_STATES = ("proposed", "committed", "settled_unknown")
# Racine des contrôles de connexion d'un lancement : `<run>:connections`.
CONNECTIONS_SUFFIX = ":connections"
EXECUTION_CLASSES = frozenset({
    "work", "command", "planning", "adhoc", "mandatory_command",
    "mandatory_review",
})


class GovernorError(Exception):
    pass


def _restore_refusal(cls: type, args: tuple, state: dict) -> BaseException:
    refusal = cls.__new__(cls)
    refusal.args = args
    refusal.__dict__.update(state)
    return refusal


class BudgetRefused(AdmissionRefused, GovernorError):
    """Les sous-classes formatent leur message dans ``__init__`` à partir de champs
    structurés (``pool_id``, ``code``…). La copie et la sérialisation rendent donc
    l'état tel quel, sans rappeler ``__init__`` avec le message à la place des champs."""

    def __reduce__(self):
        return _restore_refusal, (type(self), self.args, dict(self.__dict__))


class ConcurrencyLimitReached(BudgetRefused):
    """Pool momentanément plein : ce n'est pas un budget d'appels épuisé."""

    code = "pool_concurrency_exhausted"

    def __init__(self, pool_id: str):
        self.pool_id = pool_id
        super().__init__(f"limite de concurrence atteinte (pool {pool_id})")


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class Reservation:
    id: str
    root_run_id: str
    run_id: str
    profile_id: str
    state: str
    launch_sequence: int


SCHEMA = """
CREATE TABLE IF NOT EXISTS budgets (
    root_run_id TEXT PRIMARY KEY,
    scope TEXT NOT NULL CHECK (scope IN ('run','adhoc','planning')),
    invocations_limit INTEGER NOT NULL CHECK (invocations_limit >= 0),
    concurrency_limit INTEGER,
    retries_limit INTEGER,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reservations (
    id TEXT PRIMARY KEY,
    root_run_id TEXT NOT NULL REFERENCES budgets(root_run_id),
    run_id TEXT NOT NULL,
    store_path TEXT NOT NULL,
    anchor_kind TEXT NOT NULL CHECK (anchor_kind IN ('attempt','planning','adhoc','benchmark')),
    anchor_id TEXT NOT NULL,
    attempt_id TEXT,
    task_id TEXT,
    launch_sequence INTEGER NOT NULL CHECK (launch_sequence > 0),
    parent_reservation_id TEXT REFERENCES reservations(id),
    phase TEXT NOT NULL,
    role TEXT NOT NULL,
    class TEXT NOT NULL,
    profile_id TEXT NOT NULL,
    access_binding_id TEXT NOT NULL,
    requirement_id TEXT,
    envelope_json TEXT NOT NULL,
    expected_contribution TEXT,
    affects_decision INTEGER NOT NULL CHECK (affects_decision IN (0,1)),
    state TEXT NOT NULL CHECK (state IN ('proposed','committed','voided','settled_unknown')),
    owner_pid INTEGER NOT NULL,
    owner_boot_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    settled_at TEXT,
    launch_claimed_at TEXT
);
CREATE INDEX IF NOT EXISTS reservations_root_state
ON reservations(root_run_id,state);
CREATE TABLE IF NOT EXISTS reservation_pools (
    reservation_id TEXT NOT NULL REFERENCES reservations(id),
    pool_id TEXT NOT NULL,
    PRIMARY KEY (reservation_id,pool_id)
);
CREATE INDEX IF NOT EXISTS reservation_pools_pool ON reservation_pools(pool_id);
CREATE UNIQUE INDEX IF NOT EXISTS reservations_attempt_launch
ON reservations(attempt_id,launch_sequence) WHERE attempt_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS budget_holds (
    root_run_id TEXT NOT NULL REFERENCES budgets(root_run_id),
    requirement_id TEXT NOT NULL,
    method TEXT NOT NULL CHECK (method IN ('policy','command','independent_review')),
    invocations INTEGER NOT NULL CHECK (invocations >= 0),
    state TEXT NOT NULL CHECK (state IN ('held','discharged','released')),
    discharged_by_reservation_id TEXT REFERENCES reservations(id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (root_run_id,requirement_id)
);
CREATE TABLE IF NOT EXISTS metric_observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    reservation_id TEXT REFERENCES reservations(id),
    root_run_id TEXT NOT NULL,
    metric TEXT NOT NULL,
    value_json TEXT,
    observed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS provider_observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider_id TEXT NOT NULL,
    access_binding_id TEXT,
    observation_json TEXT NOT NULL,
    observed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS external_reservations (
    id TEXT PRIMARY KEY,
    pool_id TEXT NOT NULL,
    profile_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('proposed','committed','voided','settled_unknown')),
    owner_pid INTEGER NOT NULL,
    owner_boot_id TEXT NOT NULL,
    process_pid INTEGER,
    created_at TEXT NOT NULL,
    settled_at TEXT
);
CREATE TABLE IF NOT EXISTS outcome_observations (
    outcome_id TEXT PRIMARY KEY,
    dedup_key TEXT NOT NULL UNIQUE,
    schema TEXT NOT NULL CHECK (schema = 'potato.outcome.v1'),
    observed_at TEXT NOT NULL,
    runtime_db TEXT NOT NULL,
    run_id TEXT NOT NULL,
    root_run_id TEXT NOT NULL,
    task_id TEXT,
    attempt_id TEXT,
    artifact_id TEXT NOT NULL,
    artifact_sha256 TEXT,
    verification_ids_json TEXT NOT NULL,
    decision_id TEXT,
    profile_id TEXT,
    model_requested TEXT,
    model_served_json TEXT,
    role TEXT NOT NULL,
    methodology TEXT,
    task_type TEXT,
    signal TEXT NOT NULL,
    result TEXT NOT NULL CHECK (result IN ('success','failure','neutral')),
    neutral_reason TEXT,
    context_json TEXT NOT NULL,
    backfill INTEGER NOT NULL DEFAULT 0 CHECK (backfill IN (0,1)),
    CHECK ((result = 'neutral') = (neutral_reason IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS outcome_observations_profile
ON outcome_observations(profile_id,role,signal);
-- Une preuve déjà enregistrée est ignorée avant toute contrainte : même un
-- INSERT OR REPLACE ne peut pas effacer l'observation existante.
CREATE TRIGGER IF NOT EXISTS outcome_observations_no_duplicate
BEFORE INSERT ON outcome_observations
WHEN EXISTS (
    SELECT 1 FROM outcome_observations
    WHERE dedup_key = NEW.dedup_key OR outcome_id = NEW.outcome_id
)
BEGIN
    SELECT RAISE(IGNORE);
END;
CREATE TRIGGER IF NOT EXISTS outcome_observations_no_update
BEFORE UPDATE ON outcome_observations
BEGIN
    SELECT RAISE(ABORT, 'outcome observations are append-only');
END;
CREATE TRIGGER IF NOT EXISTS outcome_observations_no_delete
BEFORE DELETE ON outcome_observations
BEGIN
    SELECT RAISE(ABORT, 'outcome observations are append-only');
END;
"""


class ResourceGovernor:
    def __init__(self, runtime_root: str | Path, config: Mapping[str, Any] | None = None):
        self.runtime_root = Path(runtime_root)
        self.runtime_root.mkdir(parents=True, exist_ok=True)
        self.database_path = self.runtime_root / "governor.db"
        config_path = self.runtime_root / "governor.json"
        self._default_applied = config is None and not config_path.exists()
        if config is None:
            config = json.loads(config_path.read_text()) if config_path.exists() else DEFAULT_LIMITS
        self.config = config
        with self._connection() as connection:
            connection.executescript(SCHEMA)
            columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(reservations)")
            }
            if "launch_claimed_at" not in columns:
                connection.execute("ALTER TABLE reservations ADD COLUMN launch_claimed_at TEXT")
            external_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(external_reservations)")
            }
            if "owner_boot_id" not in external_columns:
                connection.execute("ALTER TABLE external_reservations ADD COLUMN owner_boot_id TEXT")
        self.reconcile_all()

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        # Une connexion par opération évite le partage SQLite entre threads.
        connection = sqlite3.connect(self.database_path, timeout=30, isolation_level=None)
        connection.row_factory = sqlite3.Row
        journal_mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
        if str(journal_mode).casefold() != "wal":
            connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=30000")
        try:
            yield connection
        finally:
            connection.close()

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
            except Exception:
                connection.rollback()
                raise
            else:
                connection.commit()

    @staticmethod
    def required_invocations(contracts: Sequence[Mapping[str, Any]]) -> int:
        total = 0
        seen: set[str] = set()
        for contract in contracts:
            if not contract.get("required", False):
                continue
            requirement_id = contract["requirement_id"]
            if requirement_id in seen:
                raise GovernorError(f"duplicate requirement: {requirement_id}")
            seen.add(requirement_id)
            method = contract["method"]
            if method not in METHOD_INVOCATIONS:
                raise GovernorError(f"unsupported mandatory method: {method}")
            if contract.get("required_kind") in {"claimed_sourced", "claimed_real_surface"}:
                raise GovernorError("claim-only or unimplemented evidence cannot be mandatory")
            total += METHOD_INVOCATIONS[method]
        return total

    def admit_run(
        self, root_run_id: str, contracts: Sequence[Mapping[str, Any]] = (), *,
        scope: str = "run", invocation_limit: int | None = None,
    ) -> None:
        """``invocation_limit`` : plafond explicite de l'opérateur pour ce run ; il ne
        peut que réduire la limite configurée, jamais l'augmenter."""
        if scope not in DEFAULT_LIMITS:
            raise GovernorError(f"unsupported scope: {scope}")
        required = self.required_invocations(contracts)
        limits = self.config.get(scope, DEFAULT_LIMITS[scope])
        configured = int(limits["invocations"])
        if invocation_limit is not None and int(invocation_limit) < 1:
            raise GovernorError("explicit invocation limit must be positive")
        invocation_limit = (configured if invocation_limit is None
                            else min(configured, int(invocation_limit)))
        if required > invocation_limit:
            raise BudgetRefused("mandatory evidence exceeds invocation budget")
        now = _now()
        with self._write() as connection:
            row = connection.execute(
                "SELECT * FROM budgets WHERE root_run_id=?", (root_run_id,)
            ).fetchone()
            if row is not None:
                if row["scope"] != scope:
                    raise GovernorError("root scope changed")
                stored = {
                    item[0] for item in connection.execute(
                        "SELECT requirement_id FROM budget_holds WHERE root_run_id=?",
                        (root_run_id,),
                    )
                }
                requested = {
                    item["requirement_id"] for item in contracts
                    if item.get("required", False) and METHOD_INVOCATIONS[item["method"]] > 0
                }
                if stored != requested:
                    raise GovernorError("mandatory contract set changed after admission")
                return
            connection.execute(
                "INSERT INTO budgets VALUES (?,?,?,?,?,?)",
                (root_run_id, scope, invocation_limit, limits.get("concurrency"),
                 limits.get("retries"), now),
            )
            for contract in contracts:
                if contract.get("required", False) and METHOD_INVOCATIONS[contract["method"]] > 0:
                    connection.execute(
                        "INSERT INTO budget_holds VALUES (?,?,?,?,?,?,?,?)",
                        (root_run_id, contract["requirement_id"], contract["method"],
                         METHOD_INVOCATIONS[contract["method"]], "held", None, now, now),
                    )
            if self._default_applied:
                connection.execute(
                    "INSERT INTO metric_observations (root_run_id,metric,value_json,observed_at)"
                    " VALUES (?,?,?,?)",
                    (root_run_id, "budget.default_applied", json.dumps(limits), now),
                )

    @staticmethod
    def _funding_status(
        connection: sqlite3.Connection, candidate: Mapping[str, Any],
        root_run_id: str, requirement_id: str | None,
        parent_reservation_id: str | None,
    ) -> tuple[bool, str]:
        budget = connection.execute(
            "SELECT * FROM budgets WHERE root_run_id=?", (root_run_id,)
        ).fetchone()
        if budget is None:
            return False, "budget_missing"
        consumed = connection.execute(
            "SELECT COUNT(*) FROM reservations WHERE root_run_id=? AND state IN (?,?,?)",
            (root_run_id, *CHARGED_STATES),
        ).fetchone()[0]
        hold = None
        if requirement_id is not None:
            hold = connection.execute(
                "SELECT * FROM budget_holds WHERE root_run_id=? AND requirement_id=?",
                (root_run_id, requirement_id),
            ).fetchone()
            if hold is None or hold["state"] == "released":
                return False, "mandatory_requirement_unavailable"
        remaining = connection.execute(
            "SELECT COALESCE(SUM(invocations),0) FROM budget_holds"
            " WHERE root_run_id=? AND state='held'",
            (root_run_id,),
        ).fetchone()[0]
        if hold is not None and hold["state"] == "held":
            remaining -= hold["invocations"]
        if consumed + remaining + 1 > budget["invocations_limit"]:
            return False, "invocations_exhausted"
        if parent_reservation_id is not None and budget["retries_limit"] is not None:
            retries = connection.execute(
                "SELECT COUNT(*) FROM reservations WHERE root_run_id=?"
                " AND parent_reservation_id IS NOT NULL AND state!='voided'",
                (root_run_id,),
            ).fetchone()[0]
            if retries >= budget["retries_limit"]:
                return False, "retries_exhausted"
        if budget["concurrency_limit"] is not None:
            active = connection.execute(
                "SELECT COUNT(*) FROM reservations WHERE root_run_id=? AND state='proposed'",
                (root_run_id,),
            ).fetchone()[0]
            if active >= budget["concurrency_limit"]:
                return False, "concurrency_exhausted"
        refusal = ResourceGovernor._pool_refusal(connection, candidate, root_run_id)
        if refusal is not None:
            return False, refusal[0]
        return True, "funded"

    @staticmethod
    def _pool_refusal(connection: sqlite3.Connection, candidate: Mapping[str, Any],
                      root_run_id: str | None = None) -> tuple[str, str] | None:
        """(motif, pool) du premier pool qui refuse le candidat, ou None.

        ``max_invocations`` : appels facturés à ce pool dans un même run (crédits limités
        d'un fournisseur ou d'une interface, Codex : 2 nov., 4 appels Codex pour une
        relecture). Garantie de dernier recours : le plan des rôles le respecte déjà."""
        pool_limits = candidate.get("pool_limits", {})
        for pool_id in candidate.get("pool_ids", ()):
            limits = pool_limits.get(pool_id, {})
            budget = limits.get("max_invocations")
            if budget is not None and root_run_id is not None:
                if type(budget) is not int or budget < 1:
                    return "pool_limit_invalid", pool_id
                # Un lancement = son run et ses contrôles de connexion (`<run>:connections`,
                # avant le lancement ou à une reprise) : comptés ensemble (2 nov., nuit).
                base = root_run_id.removesuffix(CONNECTIONS_SUFFIX)
                charged = connection.execute(
                    """SELECT COUNT(*) FROM reservation_pools AS pool
                       JOIN reservations AS reservation ON reservation.id=pool.reservation_id
                       WHERE pool.pool_id=? AND reservation.root_run_id IN (?,?)
                       AND reservation.state IN (?,?,?)""",
                    (pool_id, base, base + CONNECTIONS_SUFFIX, *CHARGED_STATES),
                ).fetchone()[0]
                if charged >= budget:
                    return "pool_invocations_exhausted", pool_id
            maximum = limits.get("max_concurrency")
            if maximum is None:
                continue
            if type(maximum) is not int or maximum < 1:
                return "pool_limit_invalid", pool_id
            active = connection.execute(
                """SELECT COUNT(*) FROM reservation_pools AS pool
                   JOIN reservations AS reservation ON reservation.id=pool.reservation_id
                   WHERE pool.pool_id=? AND reservation.state='proposed'""",
                (pool_id,),
            ).fetchone()[0]
            active += connection.execute(
                "SELECT COUNT(*) FROM external_reservations"
                " WHERE pool_id=? AND state='proposed'", (pool_id,),
            ).fetchone()[0]
            if active >= maximum:
                return "pool_concurrency_exhausted", pool_id
        return None

    @staticmethod
    def _refused(connection: sqlite3.Connection, candidate: Mapping[str, Any],
                 reason: str) -> BudgetRefused:
        if reason == ConcurrencyLimitReached.code:
            refusal = ResourceGovernor._pool_refusal(connection, candidate)
            if refusal is not None:
                return ConcurrencyLimitReached(refusal[1])
        return BudgetRefused(reason)

    def concurrency_refusal(
        self, candidate: Mapping[str, Any], *, root_run_id: str,
        requirement_id: str | None = None, parent_reservation_id: str | None = None,
    ) -> ConcurrencyLimitReached | None:
        """Refus à afficher quand un pool est plein, sinon None."""
        with self._connection() as connection:
            funded, reason = self._funding_status(
                connection, candidate, root_run_id, requirement_id, parent_reservation_id)
            refused = None if funded else self._refused(connection, candidate, reason)
        return refused if isinstance(refused, ConcurrencyLimitReached) else None

    def remaining_invocations(self, root_run_id: str) -> int | None:
        """Invocations encore finançables, réserves obligatoires déduites.

        Lecture seule : aucune réservation n'est créée. `None` si le run n'a
        pas de budget enregistré.
        """
        self.reconcile_all()
        with self._connection() as connection:
            budget = connection.execute(
                "SELECT invocations_limit FROM budgets WHERE root_run_id=?",
                (root_run_id,),
            ).fetchone()
            if budget is None:
                return None
            consumed = connection.execute(
                "SELECT COUNT(*) FROM reservations WHERE root_run_id=? AND state IN (?,?,?)",
                (root_run_id, *CHARGED_STATES),
            ).fetchone()[0]
            held = connection.execute(
                "SELECT COALESCE(SUM(invocations),0) FROM budget_holds"
                " WHERE root_run_id=? AND state='held'",
                (root_run_id,),
            ).fetchone()[0]
        return max(0, int(budget["invocations_limit"]) - int(consumed) - int(held))

    def charged_invocations(self, root_run_id: str) -> int:
        """Invocations déjà facturées sur cette racine (lancées ou en cours, jamais
        rendues) ; 0 si elle n'a jamais été admise. Lecture seule."""
        self.reconcile_all()
        with self._connection() as connection:
            return int(connection.execute(
                "SELECT COUNT(*) FROM reservations WHERE root_run_id=? AND state IN (?,?,?)",
                (root_run_id, *CHARGED_STATES),
            ).fetchone()[0])

    def invocation_limit(self, root_run_id: str) -> int | None:
        """Plafond enregistré à l'admission ; `None` si le run n'est pas admis."""
        with self._connection() as connection:
            row = connection.execute(
                "SELECT invocations_limit FROM budgets WHERE root_run_id=?", (root_run_id,),
            ).fetchone()
        return None if row is None else int(row["invocations_limit"])

    def claim_launch(self, reservation_id: str) -> None:
        """Revendique le lancement avant le processus : dès lors l'appel est facturé,
        même si le processus échoue ou si le propriétaire meurt (settled_unknown)."""
        with self._write() as connection:
            cursor = connection.execute(
                "UPDATE reservations SET launch_claimed_at=?"
                " WHERE id=? AND state='proposed' AND launch_claimed_at IS NULL",
                (_now(), reservation_id),
            )
            if cursor.rowcount != 1:
                raise GovernorError("reservation is not launchable (missing, settled or claimed)")

    def can_fund(
        self, candidate: Mapping[str, Any], *, root_run_id: str,
        requirement_id: str | None = None, parent_reservation_id: str | None = None,
    ) -> bool:
        # Le profil est reçu seul; le gouverneur ne trie jamais les candidats.
        if not candidate.get("profile_id") or not candidate.get("access_binding_id"):
            raise GovernorError("candidate lacks profile or access binding")
        self.reconcile_all()
        with self._connection() as connection:
            return self._funding_status(
                connection, candidate, root_run_id, requirement_id, parent_reservation_id
            )[0]

    def reserve(
        self, candidate: Mapping[str, Any], *, root_run_id: str, run_id: str,
        store_path: str, anchor_kind: str, anchor_id: str,
        attempt_id: str | None = None, task_id: str | None = None,
        launch_sequence: int = 1, parent_reservation_id: str | None = None,
        phase: str = "execute", role: str = "agent", execution_class: str = "work",
        requirement_id: str | None = None, envelope: Mapping[str, Any] | None = None,
        expected_contribution: str | None = None, affects_decision: bool = True,
        owner_boot_id: str | None = None,
    ) -> Reservation:
        if anchor_kind not in ANCHOR_KINDS:
            raise GovernorError("unsupported reservation anchor")
        if anchor_kind == "attempt" and (not attempt_id or not task_id or anchor_id != attempt_id):
            raise GovernorError("attempt reservation must name its real attempt")
        if execution_class not in EXECUTION_CLASSES:
            raise GovernorError("unknown execution class")
        if requirement_id is None and execution_class.startswith("mandatory_"):
            raise GovernorError("mandatory class requires requirement_id")
        if requirement_id is not None and not execution_class.startswith("mandatory_"):
            raise GovernorError("requirement_id requires mandatory class")
        if not candidate.get("profile_id") or not candidate.get("access_binding_id"):
            raise GovernorError("candidate lacks profile or access binding")
        reservation_id = str(uuid4())
        now = _now()
        with self._write() as connection:
            self._sweep_stale_locked(connection)
            if launch_sequence <= 0:
                previous = connection.execute(
                    "SELECT id,attempt_id,launch_sequence FROM reservations"
                    " WHERE root_run_id=? AND task_id=? ORDER BY launch_sequence DESC LIMIT 1",
                    (root_run_id, task_id),
                ).fetchone() if task_id is not None else None
                launch_sequence = 1 if previous is None else previous["launch_sequence"] + 1
                if (parent_reservation_id is None and previous is not None
                        and previous["attempt_id"] != attempt_id):
                    parent_reservation_id = previous["id"]
            funded, reason = self._funding_status(
                connection, candidate, root_run_id, requirement_id, parent_reservation_id
            )
            if not funded:
                raise self._refused(connection, candidate, reason)
            if requirement_id is not None:
                method = connection.execute(
                    "SELECT method FROM budget_holds WHERE root_run_id=? AND requirement_id=?",
                    (root_run_id, requirement_id),
                ).fetchone()[0]
                if method == "policy":
                    raise GovernorError("policy evidence does not launch a process")
                expected_class = (
                    "mandatory_command" if method == "command" else "mandatory_review"
                )
                if execution_class != expected_class:
                    raise GovernorError("requirement_id and execution class disagree")
                if ((method == "command" and role != "verifier") or
                        (method == "independent_review" and role != "reviewer")):
                    raise GovernorError("mandatory reservation has the wrong role")
            self._insert_reservation_locked(
                connection,
                (reservation_id, root_run_id, run_id, store_path, anchor_kind,
                 anchor_id, attempt_id, task_id, launch_sequence,
                 parent_reservation_id, phase, role, execution_class,
                 candidate["profile_id"], candidate["access_binding_id"],
                 requirement_id, json.dumps(envelope or {}, sort_keys=True),
                 expected_contribution, int(affects_decision), "proposed", os.getpid(),
                 owner_boot_id or self._boot_id(), now, None, None),
                candidate.get("pool_ids", ()),
            )
            if requirement_id is not None:
                connection.execute(
                    """UPDATE budget_holds SET state='discharged',
                       discharged_by_reservation_id=?,updated_at=?
                       WHERE root_run_id=? AND requirement_id=? AND state='held'""",
                    (reservation_id, now, root_run_id, requirement_id),
                )
        return Reservation(
            reservation_id, root_run_id, run_id, candidate["profile_id"],
            "proposed", launch_sequence,
        )

    @staticmethod
    def _insert_reservation_locked(connection: sqlite3.Connection, values: tuple,
                                   pool_ids: Sequence[str] = ()) -> None:
        """Seule écriture d'une réservation, partagée avec le ledger de qualification."""
        connection.execute(
            """INSERT INTO reservations VALUES
            (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            values,
        )
        for pool_id in pool_ids:
            connection.execute(
                "INSERT INTO reservation_pools (reservation_id,pool_id) VALUES (?,?)",
                (values[0], pool_id),
            )

    @staticmethod
    def _boot_id() -> str:
        path = Path("/proc/sys/kernel/random/boot_id")
        return path.read_text().strip() if path.exists() else "unknown-boot"

    def process_started(self, reservation_id: str, pid: int) -> None:
        with self._write() as connection:
            row = connection.execute(
                "SELECT root_run_id FROM reservations WHERE id=?", (reservation_id,)
            ).fetchone()
            if row is None:
                raise GovernorError("reservation missing")
            existing = connection.execute(
                "SELECT 1 FROM metric_observations WHERE reservation_id=?"
                " AND metric='process_started' LIMIT 1", (reservation_id,),
            ).fetchone()
            if existing is None:
                connection.execute(
                    "INSERT INTO metric_observations"
                    " (reservation_id,root_run_id,metric,value_json,observed_at)"
                    " VALUES (?,?,?,?,?)",
                    (reservation_id, row["root_run_id"], "process_started", json.dumps(pid), _now()),
                )

    def observe_metric(self, reservation_id: str, metric: str, value: Any) -> None:
        with self._write() as connection:
            row = connection.execute(
                "SELECT root_run_id FROM reservations WHERE id=?", (reservation_id,)
            ).fetchone()
            if row is None:
                raise GovernorError("reservation missing")
            connection.execute(
                "INSERT INTO metric_observations (reservation_id,root_run_id,metric,value_json,observed_at)"
                " VALUES (?,?,?,?,?)",
                (reservation_id, row["root_run_id"], metric, json.dumps(value), _now()),
            )

    def settle(self, reservation_id: str, *, outcome_known: bool = True,
               usage: Mapping[str, Any] | None = None) -> str:
        with self._write() as connection:
            row = connection.execute(
                "SELECT * FROM reservations WHERE id=?", (reservation_id,)
            ).fetchone()
            if row is None:
                raise GovernorError("reservation missing")
            return self._settle_locked(connection, row, outcome_known=outcome_known,
                                       usage=usage)

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        if type(pid) is not int or pid <= 0:
            return False
        stat = Path(f"/proc/{pid}/stat")
        if stat.exists():
            try:
                if stat.read_text().split(") ", 1)[1].startswith("Z "):
                    return False
            except (OSError, IndexError):
                pass
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    @staticmethod
    def _store_started(row: sqlite3.Row) -> tuple[bool, int | None]:
        # Les mêmes événements append-only servent au runtime et au programme.
        if not row["store_path"] or not row["attempt_id"]:
            return False, None
        try:
            with closing(sqlite3.connect(
                f"file:{Path(row['store_path'])}?mode=ro", uri=True
            )) as store:
                events = store.execute(
                    "SELECT payload_json FROM events WHERE run_id=? AND attempt_id=?"
                    " AND event_type LIKE '%process_started' ORDER BY id DESC",
                    (row["run_id"], row["attempt_id"]),
                ).fetchall()
        except sqlite3.Error:
            return False, None
        for event in events:
            try:
                pid = json.loads(event[0]).get("pid")
            except (TypeError, ValueError, AttributeError):
                pid = None
            if type(pid) is int and pid > 0:
                return True, pid
        return bool(events), None

    @staticmethod
    def _metric_started(connection: sqlite3.Connection, reservation_id: str) -> tuple[bool, int | None]:
        metric = connection.execute(
            "SELECT value_json FROM metric_observations WHERE reservation_id=?"
            " AND metric='process_started' ORDER BY id DESC LIMIT 1",
            (reservation_id,),
        ).fetchone()
        if metric is None:
            return False, None
        try:
            pid = json.loads(metric[0])
        except (TypeError, ValueError):
            pid = None
        return True, pid if type(pid) is int and pid > 0 else None

    def _settle_locked(self, connection: sqlite3.Connection, row: sqlite3.Row,
                       *, outcome_known: bool, usage: Mapping[str, Any] | None = None) -> str:
        if row["state"] != "proposed":
            return row["state"]
        store_started, _ = self._store_started(row)
        metric_started, _ = self._metric_started(connection, row["id"])
        # Une revendication suivie d'un crash peut avoir franchi Popen : on facture.
        started_or_uncertain = store_started or metric_started or bool(row["launch_claimed_at"])
        state = ("voided" if not started_or_uncertain else
                 "committed" if outcome_known else "settled_unknown")
        connection.execute(
            "UPDATE reservations SET state=?,settled_at=? WHERE id=?",
            (state, _now(), row["id"]),
        )
        if state == "voided":
            connection.execute(
                """UPDATE budget_holds SET state='held',
                   discharged_by_reservation_id=NULL,updated_at=?
                   WHERE discharged_by_reservation_id=? AND state='discharged'""",
                (_now(), row["id"]),
            )
        else:
            connection.execute(
                "INSERT INTO metric_observations (reservation_id,root_run_id,metric,value_json,observed_at)"
                " VALUES (?,?,?,?,?)",
                (row["id"], row["root_run_id"], "usage",
                 None if usage is None else json.dumps(usage), _now()),
            )
        return state

    def _sweep_stale_locked(self, connection: sqlite3.Connection, *,
                            root_run_id: str | None = None, is_alive: Any = None
                            ) -> list[tuple[str, str]]:
        alive = is_alive or self._pid_alive
        query = "SELECT * FROM reservations WHERE state='proposed'"
        arguments: tuple[str, ...] = ()
        if root_run_id is not None:
            query += " AND root_run_id=?"
            arguments = (root_run_id,)
        settled = []
        for row in connection.execute(query, arguments).fetchall():
            if row["owner_boot_id"] == self._boot_id() and alive(row["owner_pid"]):
                continue
            store_started, store_pid = self._store_started(row)
            metric_started, metric_pid = self._metric_started(connection, row["id"])
            child_pid = store_pid or metric_pid
            if (store_started or metric_started) and child_pid and (
                row["owner_boot_id"] == self._boot_id() and alive(child_pid)
            ):
                continue
            settled.append((row["id"], self._settle_locked(
                connection, row, outcome_known=False
            )))
        if root_run_id is None:
            for row in connection.execute(
                "SELECT * FROM external_reservations WHERE state='proposed'"
            ).fetchall():
                same_boot = row["owner_boot_id"] in {None, self._boot_id()}
                if same_boot and alive(row["owner_pid"]):
                    continue
                if same_boot and row["process_pid"] and alive(row["process_pid"]):
                    continue
                state = "committed" if row["process_pid"] else "voided"
                connection.execute(
                    "UPDATE external_reservations SET state=?,settled_at=? WHERE id=?",
                    (state, _now(), row["id"]),
                )
                settled.append((row["id"], state))
        return settled

    def reconcile_all(self) -> list[tuple[str, str]]:
        with self._write() as connection:
            return self._sweep_stale_locked(connection)

    def launch_evidence(self, store_path: str | Path, attempt_id: str
                        ) -> tuple[bool, tuple[int, ...], bool]:
        """Share launch evidence with run/program resume without changing their imports."""
        started = claimed = False
        pids: set[int] = set()
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT * FROM reservations WHERE store_path=? AND attempt_id=?",
                (str(store_path), attempt_id),
            ).fetchall()
            for row in rows:
                store_seen, store_pid = self._store_started(row)
                metric_seen, metric_pid = self._metric_started(connection, row["id"])
                started |= store_seen or metric_seen
                claimed |= bool(row["launch_claimed_at"])
                for pid in (store_pid, metric_pid):
                    if pid is not None:
                        pids.add(pid)
        return started, tuple(sorted(pids)), claimed

    def reconcile(self, root_run_id: str, is_alive: Any) -> list[tuple[str, str]]:
        with self._write() as connection:
            return self._sweep_stale_locked(
                connection, root_run_id=root_run_id, is_alive=is_alive
            )

    def release_holds(self, root_run_id: str, *, store_path: str | Path) -> None:
        # L'état terminal est lu dans le journal durable, pas affirmé par l'appelant.
        try:
            with closing(sqlite3.connect(f"file:{Path(store_path)}?mode=ro", uri=True)) as store:
                row = store.execute(
                    "SELECT state FROM runs WHERE id=?", (root_run_id,)
                ).fetchone()
        except sqlite3.Error as error:
            raise GovernorError("run state is unavailable") from error
        if row is None or row[0] not in {"finished", "cancelled"}:
            raise GovernorError("holds may be released only at terminal state")
        with self._write() as connection:
            connection.execute(
                "UPDATE budget_holds SET state='released',updated_at=?"
                " WHERE root_run_id=? AND state='held'", (_now(), root_run_id),
            )

    def discharge_policy(self, root_run_id: str, requirement_id: str) -> None:
        with self._write() as connection:
            row = connection.execute(
                "SELECT method,state FROM budget_holds WHERE root_run_id=? AND requirement_id=?",
                (root_run_id, requirement_id),
            ).fetchone()
            if row is None or row["method"] != "policy" or row["state"] != "held":
                raise GovernorError("policy hold is not dischargeable")
            connection.execute(
                "UPDATE budget_holds SET state='discharged',updated_at=?"
                " WHERE root_run_id=? AND requirement_id=?",
                (_now(), root_run_id, requirement_id),
            )

    def observe_provider(self, provider_id: str, access_binding_id: str | None,
                         observation: Mapping[str, Any]) -> None:
        # Phase 1 écrit ces données, sans aucun chemin de lecture en production.
        with self._write() as connection:
            connection.execute(
                "INSERT INTO provider_observations"
                " (provider_id,access_binding_id,observation_json,observed_at)"
                " VALUES (?,?,?,?)",
                (provider_id, access_binding_id, json.dumps(observation), _now()),
            )

    def record_outcomes(self, events: Sequence[Any]) -> int:
        """Append outcome events once each; return how many were new.

        Aucune lecture en production pour l'instant : le scoring n'en dépend pas.
        """
        rows = []
        for event in events:
            row = event.as_row() if hasattr(event, "as_row") else dict(event)
            if row.get("backfill"):
                raise GovernorError("outcome backfill is not supported")
            rows.append((row, _now()))
        return self._append_outcomes(rows, backfill=False)

    def record_backfill_outcomes(self, events: Sequence[tuple[Any, str]]) -> int:
        """Append historical outcomes once each, at their real historical time.

        Même table, mêmes clés de déduplication, toujours append-only : un
        outcome déjà présent (capturé en direct ou déjà rattrapé) est ignoré,
        jamais remplacé. `observed_at` est l'heure de la preuve d'origine.
        """
        rows = []
        for event, observed_at in events:
            row = event.as_row() if hasattr(event, "as_row") else dict(event)
            if not row.get("backfill"):
                raise GovernorError("backfilled outcome must be marked backfill")
            try:
                moment = datetime.fromisoformat(str(observed_at).replace("Z", "+00:00"))
            except ValueError as error:
                raise GovernorError(f"invalid historical observed_at: {observed_at!r}") from error
            if moment.tzinfo is None:
                raise GovernorError(f"historical observed_at has no time zone: {observed_at!r}")
            rows.append((row, observed_at))
        return self._append_outcomes(rows, backfill=True)

    def _append_outcomes(self, rows: Sequence[tuple[Mapping[str, Any], str]], *,
                         backfill: bool) -> int:
        inserted = 0
        with self._write() as connection:
            for row, observed_at in rows:
                before = connection.total_changes
                connection.execute(
                    "INSERT INTO outcome_observations (outcome_id,dedup_key,schema,"
                    "observed_at,runtime_db,run_id,root_run_id,task_id,attempt_id,"
                    "artifact_id,artifact_sha256,verification_ids_json,decision_id,"
                    "profile_id,model_requested,model_served_json,role,methodology,"
                    "task_type,signal,result,neutral_reason,context_json,backfill)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        str(uuid4()), row["dedup_key"], row.get("schema", "potato.outcome.v1"),
                        observed_at, row["runtime_db"], row["run_id"], row["root_run_id"],
                        row.get("task_id"), row.get("attempt_id"), row["artifact_id"],
                        row.get("artifact_sha256"),
                        json.dumps(list(row.get("verification_ids") or [])),
                        row.get("decision_id"), row.get("profile_id"),
                        row.get("model_requested"),
                        (json.dumps(list(row["model_served"]))
                         if row.get("model_served") else None),
                        row["role"], row.get("methodology"), row.get("task_type"),
                        row["signal"], row["result"], row.get("neutral_reason"),
                        json.dumps(dict(row.get("context") or {}), sort_keys=True),
                        1 if backfill else 0,
                    ),
                )
                inserted += connection.total_changes - before
        return inserted

    def list_outcomes(self, *, run_id: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM outcome_observations"
        parameters: tuple[Any, ...] = ()
        if run_id is not None:
            query += " WHERE run_id=?"
            parameters = (run_id,)
        with self._connection() as connection:
            rows = connection.execute(query + " ORDER BY observed_at,outcome_id", parameters)
            result = []
            for item in rows:
                row = dict(item)
                row["verification_ids"] = json.loads(row.pop("verification_ids_json"))
                served = row.pop("model_served_json")
                row["model_served"] = json.loads(served) if served else None
                row["context"] = json.loads(row.pop("context_json"))
                row["backfill"] = bool(row["backfill"])
                result.append(row)
        return result

    def external_reservation(self, *, pool_id: str, profile_id: str) -> ExternalReservation:
        """Record one benchmark launch without consulting any run budget."""
        reservation_id = str(uuid4())
        with self._write() as connection:
            connection.execute(
                "INSERT INTO external_reservations"
                " (id,pool_id,profile_id,state,owner_pid,owner_boot_id,process_pid,created_at,settled_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (reservation_id, pool_id, profile_id, "proposed", os.getpid(),
                 self._boot_id(), None, _now(), None),
            )
        return ExternalReservation(self, reservation_id)


class ExternalReservation:
    def __init__(self, governor: ResourceGovernor, reservation_id: str):
        self.governor = governor
        self.id = reservation_id

    def __enter__(self) -> ExternalReservation:
        return self

    def started(self, pid: int) -> None:
        with self.governor._write() as connection:
            connection.execute(
                "UPDATE external_reservations SET process_pid=? WHERE id=?",
                (pid, self.id),
            )

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        with self.governor._write() as connection:
            row = connection.execute(
                "SELECT process_pid FROM external_reservations WHERE id=?", (self.id,)
            ).fetchone()
            state = "committed" if row["process_pid"] is not None else "voided"
            connection.execute(
                "UPDATE external_reservations SET state=?,settled_at=? WHERE id=?",
                (state, _now(), self.id),
            )
