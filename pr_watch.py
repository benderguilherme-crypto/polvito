"""Surveillance continue d'une PR (« babysit ») : durable, bornée, liée à un commit exact.

Une surveillance est un contrat confirmé par « oui » : la PR, son commit de tête
épinglé, la durée maximale, l'intervalle de lecture et les actions autorisées.
Par défaut elle **observe** seulement. Corriger exige un budget `/fix-ci` écrit
dans le contrat, et passe alors par le parcours /fix-ci existant (ses limites
restent les siennes). Publier ou fusionner n'est jamais autorisé ici : /publish et
/merge gardent leur propre confirmation.

Arrêts : vérifications réussies, en échec ou annulées, PR fusionnée ou fermée,
nouveau commit (la preuve épinglée est périmée), annulation, échéance, GitHub
illisible trop longtemps. L'état vit dans `runtime.db` : une fermeture ou un crash
ne perd rien. Un bail (propriétaire + échéance) garantit qu'un seul exécutant lit
une surveillance à la fois ; un bail expiré (exécutant mort) est repris. Une même
PR sur un même commit n'a jamais deux surveillances actives.
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from github_forge import CANCELLED, CI_LABELS, FAILURE, SUCCESS, UNAVAILABLE, ForgeError

SCHEMA = """
CREATE TABLE IF NOT EXISTS potato_pr_watches (
    id TEXT PRIMARY KEY,
    workspace TEXT NOT NULL,
    repo TEXT NOT NULL,
    number INTEGER NOT NULL,
    head_ref TEXT NOT NULL,
    head_sha TEXT NOT NULL,
    contract_json TEXT NOT NULL,
    state TEXT NOT NULL,
    stop_reason TEXT,
    stop_detail TEXT,
    created_at TEXT NOT NULL,
    deadline TEXT NOT NULL,
    polls INTEGER NOT NULL DEFAULT 0,
    errors INTEGER NOT NULL DEFAULT 0,
    last_signature TEXT,
    lease_owner TEXT,
    lease_until TEXT,
    seen INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS potato_pr_watches_active
    ON potato_pr_watches (repo, number, head_sha) WHERE state = 'active';
CREATE TABLE IF NOT EXISTS potato_pr_watch_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    watch_id TEXT NOT NULL,
    at TEXT NOT NULL,
    kind TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}'
);
"""
ACTIVE, STOPPED = "active", "stopped"
OBSERVE, FIX = "observer", "corriger"
MAX_DURATION = timedelta(hours=24)
DEFAULT_DURATION = timedelta(hours=2)
MIN_INTERVAL, DEFAULT_INTERVAL = 15, 60
MAX_ERRORS = 5
# Raison d'arrêt -> texte affiché. Toutes sont terminales : rien ne relance seul.
REASONS = {
    "green": "vérifications réussies sur le commit surveillé",
    "red": "vérifications en échec sur le commit surveillé",
    "ci_cancelled": "vérifications annulées sur le commit surveillé",
    "merged": "PR fusionnée",
    "closed": "PR fermée sans merge",
    "new_commit": "nouveau commit sur la PR : la preuve épinglée est périmée",
    "cancelled": "surveillance annulée",
    "deadline": "échéance atteinte",
    "unavailable": "GitHub illisible à plusieurs lectures de suite",
}
Clock = Callable[[], datetime]


class WatchRefused(Exception):
    def __init__(self, lines: list[str]):
        self.lines = list(lines)
        super().__init__(self.lines[0])


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat()


def _connect(database: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(str(database), timeout=30, isolation_level=None)
    connection.execute("PRAGMA busy_timeout = 30000")
    connection.row_factory = sqlite3.Row
    connection.executescript(SCHEMA)
    return connection


def _row(item: sqlite3.Row | None) -> dict[str, Any] | None:
    if item is None:
        return None
    data = dict(item)
    data["contract"] = json.loads(data.pop("contract_json"))
    return data


def parse_duration(text: str) -> timedelta:
    """« 90m », « 2h », « 45s » ; refus au-delà de MAX_DURATION."""

    value = text.strip().lower()
    units = {"s": 1, "m": 60, "h": 3600}
    if len(value) < 2 or value[-1] not in units or not value[:-1].isdigit():
        raise WatchRefused([f"Durée illisible « {text} » : écris par exemple 90m ou 2h."])
    duration = timedelta(seconds=int(value[:-1]) * units[value[-1]])
    if not timedelta(0) < duration <= MAX_DURATION:
        raise WatchRefused([f"Durée hors bornes : entre 1s et {MAX_DURATION}."])
    return duration


def read_pull(forge: Any, repo: str, number: int) -> dict[str, Any]:
    """PR relue + tête réelle de sa branche (l'objet PR de GitHub peut être en retard)."""

    pull = dict(forge.fetch({"number": number}))
    branch_head = getattr(forge, "branch_head", None)
    if branch_head is not None and pull.get("state") == "open" and not pull.get("merged"):
        pull["branch_sha"] = branch_head(pull.get("head_repo") or repo, pull["head_ref"])
    else:
        pull["branch_sha"] = pull.get("head_sha")
    return pull


def plan_watch(forge: Any, *, workspace: Path, repo: str, number: int,
               duration: timedelta = DEFAULT_DURATION, interval: int = DEFAULT_INTERVAL,
               fix_budget: int | None = None, published_number: int | None = None
               ) -> dict[str, Any]:
    """Contrat affiché puis confirmé : tout ce qui est autorisé y est écrit."""

    if interval < MIN_INTERVAL:
        raise WatchRefused([f"Intervalle trop court : {MIN_INTERVAL} s au minimum."])
    if fix_budget is not None and published_number != number:
        raise WatchRefused([f"Correction refusée dans le contrat : la PR #{number} n'est pas "
                            "la PR publiée par cette session (/fix-ci ne corrige qu'elle). "
                            "Surveille-la sans --fix-ci."])
    try:
        pull = read_pull(forge, repo, number)
    except ForgeError as error:
        raise WatchRefused([f"PR #{number} de {repo} illisible : {error}"]) from None
    if pull.get("merged") or pull.get("state") != "open":
        raise WatchRefused([f"PR #{number} déjà {'fusionnée' if pull.get('merged') else 'fermée'}"
                            " : rien à surveiller."])
    if not pull.get("head_sha") or pull.get("branch_sha") != pull.get("head_sha"):
        raise WatchRefused([f"PR #{number} en mouvement (objet PR {str(pull.get('head_sha'))[:12]}"
                            f", branche {str(pull.get('branch_sha'))[:12]}) : réessaie dans "
                            "un instant."])
    actions = [OBSERVE] + ([FIX] if fix_budget is not None else [])
    return {"workspace": str(workspace), "repo": repo, "number": number,
            "url": pull.get("url"), "head_ref": pull["head_ref"], "head_sha": pull["head_sha"],
            "base_ref": pull.get("base_ref"), "duration_seconds": int(duration.total_seconds()),
            "interval": int(interval), "actions": actions, "fix_budget": fix_budget}


def describe(contract: Mapping[str, Any]) -> list[str]:
    hours = contract["duration_seconds"] / 3600
    lines = [f"Surveillance de la PR #{contract['number']} — {contract['repo']} "
             f"({contract.get('url') or ''})",
             f"  commit épinglé : {contract['head_sha'][:12]} sur {contract['head_ref']} → "
             f"{contract.get('base_ref')}",
             f"  durée maximale : {hours:g} h ; lecture toutes les {contract['interval']} s",
             "  arrêts : " + ", ".join(REASONS[key] for key in
                                      ("green", "red", "merged", "closed", "new_commit",
                                       "deadline")) + ", /watch stop",
             "  actions autorisées : observer"]
    if contract.get("fix_budget") is not None:
        lines.append(f"    + corriger UN échec CI par /fix-ci (budget {contract['fix_budget']} "
                     "appels, limites de /fix-ci inchangées)")
    lines += ["  jamais : publier, fusionner, rebaser, re-cibler (/publish et /merge gardent "
              "leur propre « oui »)",
              "Je lance cette surveillance ? (oui/non)"]
    return lines


def create(database: Path, contract: Mapping[str, Any], *, clock: Clock = utc_now
           ) -> tuple[dict[str, Any], bool]:
    """(surveillance, créée) ; une surveillance active sur ce commit est réutilisée."""

    now = clock()
    with closing(_connect(database)) as connection:
        existing = connection.execute(
            "SELECT * FROM potato_pr_watches WHERE repo = ? AND number = ? AND head_sha = ? "
            "AND state = 'active'", (contract["repo"], contract["number"],
                                     contract["head_sha"])).fetchone()
        if existing is not None:
            current = _row(existing)
            if json.loads(existing["contract_json"]) != json.loads(
                    json.dumps(dict(contract), ensure_ascii=False)):
                # Un « oui » vaut pour le contrat montré, jamais pour celui d'une autre
                # surveillance (autre durée, autre droit de corriger, autre dossier).
                raise WatchRefused([
                    f"Une surveillance active de cette PR sur ce commit (id "
                    f"{current['id'][:8]}) a un autre contrat : rien n'est lancé. Arrête-la "
                    f"(/watch stop {current['id'][:8]}) puis redemande /watch."])
            return current, False
        watch_id = uuid.uuid4().hex
        try:
            connection.execute(
                "INSERT INTO potato_pr_watches (id, workspace, repo, number, head_ref, head_sha,"
                " contract_json, state, created_at, deadline) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (watch_id, contract["workspace"], contract["repo"], contract["number"],
                 contract["head_ref"], contract["head_sha"],
                 json.dumps(dict(contract), ensure_ascii=False), ACTIVE, _iso(now),
                 _iso(now + timedelta(seconds=contract["duration_seconds"]))))
        except sqlite3.IntegrityError:  # créée en même temps ailleurs : on la reprend
            return create(database, contract, clock=clock)
        _event(connection, watch_id, now, "created", {"contract": dict(contract)})
        return _row(connection.execute("SELECT * FROM potato_pr_watches WHERE id = ?",
                                        (watch_id,)).fetchone()), True


def _event(connection: sqlite3.Connection, watch_id: str, now: datetime, kind: str,
           detail: Mapping[str, Any] | None = None) -> None:
    connection.execute("INSERT INTO potato_pr_watch_events (watch_id, at, kind, detail_json) "
                       "VALUES (?,?,?,?)", (watch_id, _iso(now), kind,
                                            json.dumps(dict(detail or {}), ensure_ascii=False)))


def get(database: Path, watch_id: str) -> dict[str, Any] | None:
    with closing(_connect(database)) as connection:
        found = connection.execute("SELECT * FROM potato_pr_watches WHERE id = ? OR id LIKE ?",
                                   (watch_id, f"{watch_id}%")).fetchall()
    return _row(found[0]) if len(found) == 1 else None


def listing(database: Path, workspace: Path | None = None) -> list[dict[str, Any]]:
    query, arguments = "SELECT * FROM potato_pr_watches", []
    if workspace is not None:
        query, arguments = query + " WHERE workspace = ?", [str(workspace)]
    with closing(_connect(database)) as connection:
        return [_row(item) for item in connection.execute(query + " ORDER BY created_at",
                                                           arguments)]


def events(database: Path, watch_id: str) -> list[dict[str, Any]]:
    with closing(_connect(database)) as connection:
        rows = connection.execute("SELECT * FROM potato_pr_watch_events WHERE watch_id = ? "
                                  "ORDER BY id", (watch_id,)).fetchall()
    return [{**dict(row), "detail": json.loads(row["detail_json"])} for row in rows]


def stop(database: Path, watch_id: str, reason: str, detail: str = "", *,
         clock: Clock = utc_now) -> bool:
    """Arrêt terminal, une seule fois (False si déjà arrêtée)."""

    with closing(_connect(database)) as connection:
        changed = connection.execute(
            "UPDATE potato_pr_watches SET state = 'stopped', stop_reason = ?, stop_detail = ?, "
            "lease_owner = NULL, lease_until = NULL WHERE id = ? AND state = 'active'",
            (reason, detail, watch_id)).rowcount
        if changed:
            _event(connection, watch_id, clock(), "stopped", {"reason": reason,
                                                              "detail": detail})
    return bool(changed)


def acquire(database: Path, watch_id: str, owner: str, *, clock: Clock = utc_now,
            seconds: float) -> bool:
    """Bail exclusif ; repris seulement s'il est libre, expiré ou déjà le nôtre."""

    now = clock()
    with closing(_connect(database)) as connection:
        return bool(connection.execute(
            "UPDATE potato_pr_watches SET lease_owner = ?, lease_until = ? WHERE id = ? AND "
            "state = 'active' AND (lease_owner IS NULL OR lease_owner = ? OR lease_until < ?)",
            (owner, _iso(now + timedelta(seconds=seconds)), watch_id, owner,
             _iso(now))).rowcount)


def release(database: Path, watch_id: str, owner: str) -> None:
    with closing(_connect(database)) as connection:
        connection.execute("UPDATE potato_pr_watches SET lease_owner = NULL, lease_until = NULL "
                           "WHERE id = ? AND lease_owner = ?", (watch_id, owner))


def assess(watch: Mapping[str, Any], pull: Mapping[str, Any], ci: Mapping[str, Any]
           ) -> tuple[str | None, str]:
    """(raison d'arrêt ou None, résumé) à partir d'une lecture complète."""

    pinned = watch["head_sha"]
    if pull.get("merged"):
        return "merged", f"commit de merge {str(pull.get('merge_commit_sha'))[:12]}"
    if pull.get("state") != "open":
        return "closed", ""
    for seen in (pull.get("head_sha"), pull.get("branch_sha")):
        if seen and seen != pinned:
            return "new_commit", f"{pinned[:12]} → {seen[:12]}"
    state = ci.get("state")
    summary = f"vérifications {CI_LABELS.get(state, state)}"
    if ci.get("sha") != pinned:
        return None, "vérifications d'un autre commit ignorées"
    if state == SUCCESS:
        return "green", summary
    if state == FAILURE:
        return "red", summary
    if state == CANCELLED:
        return "ci_cancelled", summary
    return None, summary


def tick(database: Path, watch_id: str, forge: Any, *, clock: Clock = utc_now
         ) -> tuple[str | None, str]:
    """Une lecture : renvoie (raison d'arrêt, résumé) ; l'arrêt est déjà enregistré."""

    watch = get(database, watch_id)
    if watch is None or watch["state"] != ACTIVE:
        return (watch or {}).get("stop_reason") or "cancelled", "déjà arrêtée"
    now = clock()
    if now >= datetime.fromisoformat(watch["deadline"]):
        stop(database, watch_id, "deadline", watch["deadline"], clock=clock)
        return "deadline", watch["deadline"]
    try:
        pull = read_pull(forge, watch["repo"], watch["number"])
        ci = dict(forge.comments_checks({"head_sha": watch["head_sha"]}))
        if ci.get("state") == UNAVAILABLE:
            raise ForgeError(ci.get("error") or "vérifications indisponibles")
    except ForgeError as error:
        with closing(_connect(database)) as connection:
            connection.execute("UPDATE potato_pr_watches SET polls = polls + 1, errors = "
                               "errors + 1 WHERE id = ?", (watch_id,))
            errors = connection.execute("SELECT errors FROM potato_pr_watches WHERE id = ?",
                                        (watch_id,)).fetchone()[0]
        if errors >= MAX_ERRORS:
            stop(database, watch_id, "unavailable", str(error)[:200], clock=clock)
            return "unavailable", str(error)
        return None, f"lecture GitHub indisponible ({error})"
    reason, summary = assess(watch, pull, ci)
    signature = json.dumps([pull.get("state"), pull.get("head_sha"), ci.get("state")])
    with closing(_connect(database)) as connection:
        connection.execute("UPDATE potato_pr_watches SET polls = polls + 1, errors = 0, "
                           "last_signature = ? WHERE id = ?", (signature, watch_id))
        if signature != watch.get("last_signature"):  # une reprise ne double aucun événement
            _event(connection, watch_id, now, "observed",
                   {"pr_state": pull.get("state"), "head_sha": pull.get("head_sha"),
                    "ci": ci.get("state"), "items": [
                        [item.get("name"), item.get("state")] for item in ci.get("items") or ()]})
    if reason is not None:
        stop(database, watch_id, reason, summary, clock=clock)
    return reason, summary


def run(database: Path, watch_id: str, forge: Any, *, owner: str | None = None,
        clock: Clock = utc_now, sleep: Callable[[float], None] = time.sleep,
        max_polls: int | None = None, on_tick: Callable[[str | None, str], None] | None = None
        ) -> str | None:
    """Boucle jusqu'à un arrêt ; None si le bail est tenu ailleurs ou max_polls atteint."""

    owner = owner or f"watch-{uuid.uuid4().hex[:8]}"
    watch = get(database, watch_id)
    if watch is None:
        raise WatchRefused([f"Surveillance {watch_id} introuvable."])
    lease = watch["contract"]["interval"] * 3 + 60
    polls = 0
    try:
        while True:
            if not acquire(database, watch["id"], owner, clock=clock, seconds=lease):
                current = get(database, watch["id"]) or {}
                if current.get("state") != ACTIVE:
                    return current.get("stop_reason")
                return None  # un autre exécutant vivant la tient : pas de doublon
            reason, summary = tick(database, watch["id"], forge, clock=clock)
            polls += 1
            if on_tick is not None:
                on_tick(reason, summary)
            if reason is not None:
                return reason
            if max_polls is not None and polls >= max_polls:
                return None
            sleep(watch["contract"]["interval"])
    finally:
        release(database, watch["id"], owner)


def status_lines(watch: Mapping[str, Any], *, clock: Clock = utc_now) -> list[str]:
    head = (f"#{watch['number']} ({watch['repo']}) commit {watch['head_sha'][:12]} — "
            f"id {watch['id'][:8]}")
    if watch["state"] == ACTIVE:
        leased = watch.get("lease_until") and datetime.fromisoformat(
            watch["lease_until"]) > clock()
        return [f"Surveillance active {head}",
                f"  {watch['polls']} lecture(s), échéance {watch['deadline'][:16]}, "
                + ("exécutant en cours" if leased else
                   ("exécutant pas encore démarré, ou absent" if not watch["polls"]
                    else "aucun exécutant vivant")
                   + " (/watch reprendre " + watch['id'][:8] + ")"),
                "  actions autorisées : " + ", ".join(watch["contract"]["actions"])]
    lines = [f"Surveillance arrêtée {head}",
             f"  raison : {REASONS.get(watch['stop_reason'], watch['stop_reason'])}"
             + (f" ({watch['stop_detail']})" if watch.get("stop_detail") else "")]
    if watch["stop_reason"] == "red":
        lines.append("  correction : " + (
            f"autorisée par le contrat (/watch corriger {watch['id'][:8]})"
            if FIX in watch["contract"]["actions"] else "non autorisée par ce contrat "
            "(/fix-ci <budget> la propose avec sa propre confirmation)"))
    if watch["stop_reason"] == "green":
        lines.append("  le merge reste à demander : /merge (confirmation à part)")
    return lines


def unseen_notices(database: Path, workspace: Path) -> list[str]:
    """À la réouverture : surveillances actives et arrêts pas encore montrés."""

    lines: list[str] = []
    with closing(_connect(database)) as connection:
        rows = connection.execute(
            "SELECT * FROM potato_pr_watches WHERE workspace = ? AND (state = 'active' OR "
            "seen = 0) ORDER BY created_at", (str(workspace),)).fetchall()
        connection.execute("UPDATE potato_pr_watches SET seen = 1 WHERE workspace = ? AND "
                           "state = 'stopped'", (str(workspace),))
    for row in rows:
        lines += status_lines(_row(row))
    return lines
