"""Cockpit : runs et sessions du runtime commun, quelle que soit l'interface d'origine.

Mêmes règles que le reste du Control Center : lecture seule, aucune donnée
inventée. Un run se lit par `run_overview` (le bilan de `potato report`) et par
son rapport (`potato._load_run_report`) ; une session par `potato_sessions`.
L'interface d'origine vient du registre de lancement des intégrations ou de la
lignée de session ; absente, elle est dite absente. Le coût d'un abonnement CLI
n'est pas mesuré : il est affiché « unknown », jamais estimé.

Les actions affichées sont les prochaines actions que le bilan déduit de l'état
(`run_overview_view.next_actions`) : des commandes réelles, pas des boutons.
"""

from __future__ import annotations

import sqlite3
from html import escape
from pathlib import Path
from typing import Any, Mapping

from control import UNKNOWN, ControlError, elapsed_seconds
from control_html import _duration, _moment, _state, _text, shell

COST = "unknown — subscription CLI usage is not measured"
RUNS_LIMIT = 50


def _connect(runtime_root: Path) -> sqlite3.Connection | None:
    database = Path(runtime_root) / "runtime.db"
    if not database.is_file():
        return None
    connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True, timeout=30)
    connection.row_factory = sqlite3.Row
    return connection


def _origins(runtime_root: Path) -> dict[str, dict[str, Any]]:
    """run_id → interface et session, depuis les seules traces persistées."""
    import integrations

    origins: dict[str, dict[str, Any]] = {}
    connection = _connect(runtime_root)
    if connection is not None:
        try:
            for row in connection.execute(
                    "SELECT run_id, session_id, user_message FROM potato_session_runs "
                    "WHERE run_id IS NOT NULL"):
                message = row["user_message"] or ""
                interface = message[1:message.index("]")] if message.startswith("[") \
                    and "]" in message else "potato session"
                origins[row["run_id"]] = {"interface": interface, "session_id": row["session_id"]}
        except sqlite3.Error:
            pass
        finally:
            connection.close()
    for record in integrations.records(runtime_root):
        origins.setdefault(record["run_id"], {}).update(
            interface=record["interface"], session_id=record["session_id"],
            host=record.get("host"), launch_state=record.get("state"),
            launch_outcome=record.get("outcome"),
            probes_observed=record.get("probes_observed"))
    return origins


def build_runs(runtime_root: Path) -> dict[str, Any]:
    import integrations
    import run_overview

    connection = _connect(runtime_root)
    rows: list[sqlite3.Row] = []
    if connection is not None:
        try:
            rows = connection.execute(
                "SELECT id, state, created_at, updated_at FROM runs WHERE parent_run_id IS NULL "
                "ORDER BY created_at DESC LIMIT ?", (RUNS_LIMIT,)).fetchall()
        except sqlite3.Error:
            rows = []
        finally:
            connection.close()
    origins = _origins(runtime_root)
    runs = []
    for row in rows:
        try:
            overview = run_overview.build(runtime_root, row["id"])
        except Exception:  # noqa: BLE001 — un run illisible reste listé comme tel
            overview = {"evidence": "unreadable"}
        running = row["state"] in {"pending", "running"}
        origin = origins.get(row["id"], {})
        runs.append({
            "run_id": row["id"], "state": row["state"],
            "methodology": overview.get("methodology", UNKNOWN),
            "request": overview.get("request"), "result": overview.get("result", UNKNOWN),
            "verification": overview.get("verification", UNKNOWN),
            "calls": overview.get("calls") or {},
            "interface": origin.get("interface", "not recorded"),
            "host": origin.get("host"),
            "session_id": origin.get("session_id"),
            "created_at": row["created_at"], "updated_at": row["updated_at"],
            "duration_seconds": elapsed_seconds(row["created_at"],
                                                None if running else row["updated_at"]),
        })
    launching = [record for record in integrations.records(runtime_root)
                 if record["run_id"] not in {item["run_id"] for item in runs}]
    return {"runtime_root": str(runtime_root), "runs": runs, "cost": COST,
            "pending_launches": [{key: record.get(key) for key in (
                "run_id", "interface", "methodology", "request", "state", "outcome",
                "launched_at")} for record in launching]}


def build_run(runtime_root: Path, run_id: str) -> dict[str, Any]:
    import potato
    import run_overview
    from run_overview_view import next_actions

    connection = _connect(runtime_root)
    try:
        found = connection is not None and connection.execute(
            "SELECT 1 FROM runs WHERE id = ?", (run_id,)).fetchone() is not None
    finally:
        if connection is not None:
            connection.close()
    if not found:
        raise ControlError(f"no run {run_id}", status=404)
    overview = run_overview.build(runtime_root, run_id)
    report = potato._load_run_report(Path(runtime_root), run_id) or {}
    run = report.get("run") or {}
    timeline = [{
        "task": item.get("task"), "role": item.get("execution_role"),
        "profile": item.get("profile"), "provider": item.get("provider"),
        "model": item.get("model"), "status": item.get("status"),
        "launched": item.get("launched"), "started": item.get("started"),
        "duration_seconds": item.get("duration_seconds"), "usage": item.get("usage"),
    } for item in report.get("execution", [])]
    verifications = [{key: item.get(key) for key in (
        "kind", "check", "verdict", "verifier", "required", "reason")}
        for item in report.get("verifications", [])]
    evidence = [{key: item.get(key) for key in (
        "id", "kind", "role", "hash", "authoritative", "stale")}
        for item in report.get("artifacts", [])]
    return {
        "run_id": run_id, "overview": overview, "origin": _origins(runtime_root).get(run_id, {}),
        "started": run.get("started"), "ended": run.get("ended"),
        "duration_seconds": run.get("duration_seconds"), "final_state": run.get("final_state"),
        "conclusion": report.get("conclusion") or {}, "budget": report.get("budget") or {},
        "timeline": timeline, "verifications": verifications, "evidence": evidence,
        "next_actions": next_actions(overview), "cost": COST,
    }


def build_sessions(runtime_root: Path) -> dict[str, Any]:
    import integrations

    return {"runtime_root": str(runtime_root),
            "sessions": integrations.sessions(runtime_root, limit=50)}


# ── Rendu ──────────────────────────────────────────────────────────────────


def _calls(calls: Mapping[str, Any]) -> str:
    if not calls:
        return "—"
    # Hors Governor, les contrôles de connexion ne sont pas enregistrés : jamais « 0 ».
    probes = (f'{calls.get("probes", 0)} probe' if calls.get("probes_governed")
              else "probes not recorded (ungoverned)")
    return (f'{calls.get("models", 0)} model · {probes} · '
            f'{calls.get("commands", 0)} cmd / {calls.get("limit", 0)}')


def runs_page(view: Mapping[str, Any]) -> str:
    rows = "".join(
        f'<tr><td>{_state(row["state"])}<br><span class="muted">{_text(row["result"])} · '
        f'verif {_text(row["verification"])}</span></td>'
        f'<td><a href="/runs/{escape(row["run_id"])}">{_text((row["request"] or "")[:140])}'
        f'</a><br><span class="muted mono">{escape(row["run_id"][:8])}</span></td>'
        f'<td class="mono">{_text(row["methodology"])}</td>'
        f'<td>{_text(row["interface"])}'
        f'{" · via ORCA" if str(row.get("host") or "").startswith("orca ") else ""}</td>'
        f'<td class="mono">{_calls(row["calls"])}</td>'
        f'<td>{_duration(row["duration_seconds"])}</td>'
        f'<td class="muted mono">{_moment(row["updated_at"])}</td></tr>'
        for row in view["runs"])
    table = ("<table><tr><th>State / result</th><th>Request</th><th>Method</th>"
             "<th>Interface</th><th>Invocations (governor)</th><th>Duration</th>"
             f"<th>Updated</th></tr>{rows}</table>" if rows
             else '<p class="empty">No run in this runtime root.</p>')
    pending = "".join(
        f'<li><span class="mono">{escape(item["run_id"][:8])}</span> · '
        f'{_text(item["interface"])} · /{_text(item["methodology"])} · '
        f'{_text(item["state"])} {_text(item.get("outcome"))}</li>'
        for item in view["pending_launches"])
    body = (f'<h1>Runs</h1><p class="sub">Every root run of '
            f'<span class="mono">{escape(view["runtime_root"])}</span>, whatever the '
            f'interface that launched it. Cost: {escape(view["cost"])}.</p>'
            f'<div class="card">{table}</div>'
            + (f'<h2>Launches without a run yet</h2><div class="card"><ul class="plain">'
               f'{pending}</ul></div>' if pending else ""))
    return shell("Runs", "/runs", body,
                 live=any(row["state"] in {"pending", "running"} for row in view["runs"])
                 or bool(view["pending_launches"]))


def run_page(view: Mapping[str, Any]) -> str:
    overview, budget, origin = view["overview"], view["budget"], view["origin"]
    facts = "".join(f"<li>{escape(label)} — <strong>{value}</strong></li>" for label, value in (
        ("State", _text(overview.get("state"))), ("Result", _text(overview.get("result"))),
        ("Verification", _text(overview.get("verification"))),
        ("Final state", _text(view["final_state"])),
        ("Method", _text(overview.get("methodology"))),
        ("Interface", _text(origin.get("interface", "not recorded"))),
        ("Launched from", _text(origin.get("host") or "not declared")),
        ("Session", _text((origin.get("session_id") or "")[:8] or None)),
        ("Duration", _duration(view["duration_seconds"])),
        ("Governor", f'{_text(budget.get("consumed"))} / {_text(budget.get("invocations_limit"))}'
                     f' units ({_text(budget.get("status"))})'),
        ("Invocations", _calls(overview.get("calls") or {})),
        ("Probes seen in run output", _text(origin.get("probes_observed"))),
        ("Cost", escape(view["cost"]))))
    timeline = "".join(
        f'<tr><td class="mono">{_text(item["task"])}</td><td>{_text(item["role"])}</td>'
        f'<td class="mono">{_text(item["profile"])}<br><span class="muted">'
        f'{_text(item["provider"])} · {_text(item["model"])}</span></td>'
        f'<td>{_text(item["status"])}</td><td class="muted mono">{_moment(item["started"])}</td>'
        f'<td>{_duration(item["duration_seconds"])}</td></tr>' for item in view["timeline"])
    checks = "".join(
        f'<li>{_text(item["kind"])} · {_text(item["check"])} — <strong>'
        f'{_text(item["verdict"])}</strong> <span class="muted">({_text(item["verifier"])})'
        f'</span></li>' for item in view["verifications"])
    evidence = "".join(
        f'<li class="mono">{_text(item["kind"])} · {_text(item["role"])} · '
        f'{_text((item["hash"] or "")[:16])}</li>' for item in view["evidence"])
    actions = "".join(f'<li class="mono">{escape(line)}</li>' for line in view["next_actions"])
    body = (f'<h1>Run <span class="mono">{escape(view["run_id"][:8])}</span></h1>'
            f'<p class="sub">{_text(overview.get("request"))}</p>'
            f'<div class="cols"><div class="card"><h3>Facts</h3><ul class="plain">{facts}'
            f'</ul></div><div class="card"><h3>Next actions</h3><ul class="plain">'
            f'{actions or "<li class=empty>none</li>"}</ul></div></div>'
            '<h2>Steps</h2><div class="card"><table><tr><th>Task</th><th>Role</th>'
            '<th>Profile / served model</th><th>Status</th><th>Started</th><th>Duration</th>'
            f'</tr>{timeline}</table></div>'
            f'<div class="cols"><div class="card"><h3>Verifications</h3><ul class="plain">'
            f'{checks or "<li class=empty>none</li>"}</ul></div><div class="card"><h3>'
            f'Evidence</h3><ul class="plain">{evidence or "<li class=empty>none</li>"}</ul>'
            '</div></div>')
    return shell("Run", "/runs", body, live=overview.get("state") in {"pending", "running"})


def sessions_page(view: Mapping[str, Any]) -> str:
    cards = "".join(
        f'<div class="card"><h3 class="mono">{escape(item["id"][:8])} · '
        f'{_text(item["workspace"])}</h3><p class="muted">initial pool '
        f'{_text(", ".join(item["pool"]))} · updated {_moment(item["updated_at"])}'
        f'{" · waiting for a yes/no answer" if item["pending"] else ""}</p><ul class="plain">'
        + "".join(
            f'<li><span class="muted mono">{_moment(launch["launched_at"])}</span> '
            f'{_text(launch["user_message"])}'
            + (f' <span class="muted mono">[{_text(", ".join(launch["models"]))}]</span>'
               if launch.get("models") else "")
            + ' → '
            + (f'<a class="mono" href="/runs/{escape(launch["run_id"])}">'
               f'{escape(launch["run_id"][:8])}</a>' if launch["run_id"] else "no run")
            + f' <span class="muted">{_text(launch["outcome"])}</span></li>'
            for launch in item["launches"])
        + "</ul></div>" for item in view["sessions"])
    body = ('<h1>Sessions</h1><p class="sub">Polvito sessions of this runtime root: one '
            'conversation per project, shared by the terminal session and every '
            'integration.</p>' + (cards or '<p class="empty">No session yet.</p>'))
    return shell("Sessions", "/sessions", body)
