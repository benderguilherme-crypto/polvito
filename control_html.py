"""Rendu HTML du Control Center : sobre, dense en sens, pauvre en couleurs.

Aucune règle métier ne vit ici. Chaque page lit un read model déjà construit
et l'affiche ; un champ absent s'affiche comme absent. Le style et le script
sont servis en ligne : la page ne charge rien depuis l'extérieur.
"""

from __future__ import annotations

from html import escape
from typing import Any, Mapping, Sequence

from control import NOT_AVAILABLE, UNKNOWN
from control_style import (  # noqa: F401 — réexporté pour les pages
    LIVE, NAV, STYLE, error, shell)


def _text(value: Any) -> str:
    if value is None or value == "":
        return "—"
    return escape(str(value))


def _duration(seconds: Any) -> str:
    if seconds is None:
        return NOT_AVAILABLE
    seconds = float(seconds)
    if seconds < 1:
        return "<1s"
    if seconds < 60:
        return f"{seconds:.0f}s"
    if seconds < 3600:
        return f"{seconds / 60:.0f}m {seconds % 60:.0f}s"
    return f"{seconds / 3600:.1f}h"


def _moment(value: Any) -> str:
    """Un instant persisté, ramené à la seconde pour rester lisible."""
    if not value:
        return "—"
    text = str(value)
    return escape(text[:19].replace("T", " ") if len(text) >= 19 else text)


def _number(value: Any, suffix: str = "") -> str:
    """Une mesure s'affiche arrondie ; une mesure absente reste absente."""
    if value is None or value == "":
        return "—"
    try:
        return f"{float(value):.2f}{suffix}"
    except (TypeError, ValueError):
        return escape(str(value))


def _state(state: str) -> str:
    return f'<span class="tag {escape(state)}">{escape(state)}</span>'


def _kpi(label: str, value: str, note: str = "") -> str:
    return (f'<div class="card kpi"><div class="label">{escape(label)}</div>'
            f'<div class="value">{value}</div>'
            f'<div class="note">{escape(note)}</div></div>')


def dashboard(view: Mapping[str, Any]) -> str:
    kpis = view["kpis"]
    window = view["window"]
    success = kpis["verified_success"]
    duration = kpis["avg_duration"]
    invocations = kpis["invocations"]
    cards = "".join([
        _kpi("Active missions", str(kpis["active_missions"]), "running right now"),
        _kpi("Verified success",
             f'{success["percent"]}%' if success["percent"] is not None
             else NOT_AVAILABLE,
             f'{success["numerator"]}/{success["denominator"]} — '
             f'{success["definition"]}'),
        _kpi("Needs approval", str(kpis["needs_approval"]),
             "human decisions waiting"),
        _kpi("Blocked", str(kpis["blocked"]), "missions stopped on a cause"),
        _kpi("Avg duration",
             _duration(duration["seconds"]) if duration["seconds"] is not None
             else NOT_AVAILABLE,
             f'over {duration["sample"]} terminal mission(s)'),
        _kpi("Invocations",
             f'{invocations["used"]} / {invocations["budget"]}',
             f'cost and tokens: {kpis["cost"]["note"]}'),
    ])
    active = "".join(
        f'<li><a href="/missions/{escape(row["mission_id"])}">'
        f'<strong>{_text(row["objective"])}</strong></a><br>'
        f'{_state(row["state"])} <span class="muted">stage '
        f'{_text(row["current_stage"])} · {_duration(row["elapsed_seconds"])} · '
        f'{row["invocations"]["used"]}/{row["invocations"]["budget"]} invocations'
        "</span></li>"
        for row in view["active"]
    ) or '<li class="empty">No mission is running.</li>'
    attention = "".join(
        (f'<li><a href="/missions/{escape(row["mission_id"])}">'
         if row["mission_id"] else "<li><span>")
        + f'<strong>{_text(row["objective"])}</strong>'
        + ("</a>" if row["mission_id"] else "</span>")
        + f'<br><span class="muted">{escape(row["kind"])} · {_text(row["detail"])}'
          f'<br>{_text(row["why"])}</span></li>'
        for row in view["attention"]
    ) or '<li class="empty">Nothing is waiting for a decision.</li>'
    models = view["intelligence"]["models"]
    memory = view["intelligence"]["memory"]
    signals = "".join(
        f'<li><strong>{escape(item["signal"])}</strong><br>'
        f'<span class="muted">{escape(item["detail"])}</span></li>'
        for item in view["intelligence"]["signals"]
    )
    body = (
        "<h1>Dashboard</h1>"
        f'<p class="sub">Window: {escape(window["label"])} '
        f'({window["missions"]} missions).</p>'
        f'<div class="kpis">{cards}</div>'
        "<h2>Active &amp; attention</h2>"
        '<div class="cols">'
        f'<div class="card"><h3>Active missions</h3><ul class="plain">{active}</ul></div>'
        f'<div class="card"><h3>Needs attention</h3><ul class="plain">{attention}</ul></div>'
        "</div><h2>Intelligence snapshot</h2>"
        '<div class="cols3">'
        f'<div class="card"><h3>Models</h3><ul class="plain">'
        f'<li>Healthy providers<br><span class="muted">'
        f'{_text(", ".join(models["healthy_providers"]))}</span></li>'
        f'<li>Unavailable<br><span class="muted">'
        f'{_text(", ".join(models["unavailable_providers"]))}</span></li>'
        f'<li>Roles with measured data<br><span class="muted">'
        f'{_text(", ".join(models["roles_measured"]))}</span></li>'
        f'<li>Roles needing calibration<br><span class="muted">'
        f'{_text(", ".join(models["roles_needing_calibration"]))}</span></li>'
        "</ul></div>"
        f'<div class="card"><h3>Memory</h3><ul class="plain">'
        f'<li>Active <strong>{memory["active"]}</strong> · stale '
        f'<strong>{memory["stale"]}</strong> · invalidated '
        f'<strong>{memory["invalidated"]}</strong> · superseded '
        f'<strong>{memory["superseded"]}</strong></li>'
        + ("".join(f'<li>{escape(item["validity"].upper())} · '
                   f'{_text(item["statement"])}</li>' for item in memory["recent"])
           or f'<li class="empty">{_text(memory.get("note") or "no memory yet")}</li>')
        + "</ul></div>"
        f'<div class="card"><h3>Learning signals</h3>'
        f'<ul class="plain">{signals}</ul></div>'
        "</div>"
    )
    return shell("Dashboard", "/", body, live=bool(view["active"]))


def missions(view: Mapping[str, Any]) -> str:
    bar = "".join(
        f'<a href="/missions?state={name}" '
        f'class="{"on" if name == view["filter"] else ""}">'
        f'{escape(name.replace("_", " "))}</a>'
        for name in ("all", "running", "needs_approval", "blocked", "done")
    )
    rows = "".join(
        f'<tr><td>{_state(row["state"])}</td>'
        f'<td><a href="/missions/{escape(row["mission_id"])}">'
        f'{_text(row["objective"])}</a></td>'
        f'<td class="muted">{_text(row["task_type"])}<br>'
        f'<span class="mono">{_text(row["methodology"])}</span></td>'
        f'<td class="muted">{_text(row["current_stage"])}</td>'
        f'<td class="mono">{_text(", ".join(row["models"]))}</td>'
        f'<td>{row["invocations"]["used"]}/{row["invocations"]["budget"]}</td>'
        f'<td>{_duration(row["duration_seconds"])}</td>'
        f'<td class="muted mono">{_moment(row["updated_at"])}</td></tr>'
        for row in view["missions"]
    )
    table = (
        "<table><tr><th>State</th><th>Objective</th><th>Type / methodology</th>"
        "<th>Current stage</th><th>Models</th><th>Invocations</th>"
        f"<th>Duration</th><th>Updated</th></tr>{rows}</table>" if rows
        else '<p class="empty">No mission matches this filter.</p>'
    )
    body = (f"<h1>Missions</h1><p class=\"sub\">Recent missions in this runtime "
            f"root. A terminal mission has no current stage: its last concluded "
            f"one is shown.</p><div class=\"bar\">{bar}</div>"
            f'<div class="card">{table}</div>')
    return shell("Missions", "/missions", body)


def _action_form(mission_id: str, row: Mapping[str, Any]) -> str:
    action = row["action"]
    if not row["available"]:
        return (f'<button disabled title="{escape(row["why"] or "")}">'
                f'{escape(action.title())}</button> ')
    confirm = "" if action == "resume" else (
        f' onsubmit="return confirm(\'{escape(action)} this mission?\')"')
    return (f'<form class="act" method="post" '
            f'action="/api/missions/{escape(mission_id)}/{action}"{confirm}>'
            f"<button>{escape(action.title())}</button></form> ")


def _conclusion_block(status: Mapping[str, Any],
                      timeline: Sequence[Mapping[str, Any]]) -> str:
    last = next((row for row in reversed(timeline)
                 if row["conclusion"]["execution"] != UNKNOWN), None)
    conclusion = (last or {}).get("conclusion", {})
    result = conclusion.get("result", {}) or {}
    delivery = conclusion.get("delivery", {}) or {}
    axes = (
        f'<li>Execution — <strong>{_text(conclusion.get("execution", UNKNOWN))}'
        "</strong></li>"
        f'<li>Result — <strong>{_text(result.get("status", UNKNOWN))}</strong>'
        f'<br><span class="muted">'
        f'{_text(", ".join(str(i) for i in result.get("why", [])))}</span></li>'
        f'<li>Delivery — <strong>{_text(delivery.get("status", UNKNOWN))}</strong>'
        f'<br><span class="muted">applicable: '
        f'{_text(delivery.get("applicable", UNKNOWN))}</span></li>'
    )
    detail = ""
    if status["state"] == "NEEDS_APPROVAL" and status.get("approval"):
        approval = status["approval"]
        detail = (
            "<ul class=\"plain\">"
            f'<li>Ready<br><span class="muted">{_text(approval["ready"])}</span></li>'
            f'<li>Approval required<br><span class="muted">'
            f'{_text(approval["approval_required"])}</span></li>'
            f'<li>Why<br><span class="muted">{_text(approval["why"])}</span></li>'
            f'<li>Effect<br><span class="muted">{_text(approval["effect"])}</span></li>'
            f'<li>Resume<br><span class="muted mono">'
            f'{_text(approval["resume"])}</span></li></ul>'
        )
    elif status.get("blocked"):
        blocked = status["blocked"]
        detail = (
            "<ul class=\"plain\">"
            f'<li>Reason<br><span class="muted">{_text(blocked["reason"])} — '
            f'{_text(blocked["detail"])}</span></li>'
            f'<li>What succeeded<br><span class="muted">'
            f'{_text(", ".join(blocked["what_succeeded"]))}</span></li>'
            f'<li>What failed<br><span class="muted">'
            f'{_text(blocked["what_failed"]["stage_id"])}: '
            f'{_text(", ".join(blocked["what_failed"]["criterion"]))}</span></li>'
            f'<li>Can resume<br><span class="muted">'
            f'{_text(blocked["can_resume"]["condition"])}</span></li></ul>'
        )
    if not detail:
        note = {"DONE": "the mission is complete; nothing waits for a human",
                "CANCELLED": "the mission was cancelled by an operator",
                "RUNNING": "the mission is still running"}.get(
                    status["state"], "no further detail is recorded")
        following = status.get("next") or {}
        detail = (f'<p class="muted">{escape(note)}</p>'
                  f'<p class="muted">Next: {_text(following.get("action"))}</p>')
    return ('<div class="cols"><div class="card"><h3>Conclusion</h3>'
            f'<ul class="plain">{axes}</ul></div>'
            f'<div class="card"><h3>{_state(status["state"])}</h3>{detail}</div></div>')


def mission(view: Mapping[str, Any]) -> str:
    status = view["status"]
    mission_id = view["mission_id"]
    consumption = view["consumption"]
    actions = "".join(_action_form(mission_id, row) for row in view["actions"])
    steps = "".join(
        f'<div class="step"><span class="mark">'
        + ("✓" if row["state"] == "succeeded" else
           "!" if row["state"] in {"awaiting approval", "failed"} else "·")
        + f'</span><span><strong>{_text(row["label"])}</strong> '
          f'<span class="muted">— {_text(row["state"])} · '
          f'{row["invocations"]} invocation(s)</span>'
          f'<details><summary>detail</summary><span class="muted mono">'
          f'methodology {_text(row["methodology"])} · run '
          f'{_text(row["run_id"])} · result '
          f'{_text((row["conclusion"]["result"] or {}).get("status", UNKNOWN))}'
          f'</span></details></span></div>'
        for row in view["timeline"]
    )
    models = "".join(
        f'<tr><td>{_text(row["role"])}</td><td class="mono">'
        f'{_text(row["profile_id"])}</td><td>{_text(row["family"])}</td>'
        f'<td class="muted">{_text(row["reason"])}</td></tr>'
        for row in view["models_used"]
    ) or '<tr><td colspan="4" class="empty">No model invocation is recorded.</td></tr>'
    swarm = ""
    if view["swarm"]:
        rows = "".join(
            f'<tr><td class="mono">{_text(row["unit_id"])}</td>'
            f'<td>{_text(row["scope"])}</td><td class="mono">'
            f'{_text(row["profile_id"])}</td><td>{_text(row["status"])}</td></tr>'
            for row in view["swarm"]
        )
        swarm = ("<h2>Swarm</h2><div class=\"card\"><table>"
                 "<tr><th>Specialist</th><th>Scope</th><th>Model</th>"
                 f"<th>Status</th></tr>{rows}</table></div>")
    planned = "".join(
        f'<li>{_text(row["stage_id"])} — {len(row["units"])} specialist(s) frozen '
        f'in the plan, execution not recorded on this stage '
        f'<span class="muted mono">({_text(", ".join(row["units"]))})</span></li>'
        for row in view.get("swarm_planned", [])
    )
    if planned:
        swarm += ('<div class="card" style="margin-top:14px"><h3>Planned, '
                  f'not proven</h3><ul class="plain">{planned}</ul></div>')
        if not view["swarm"]:
            swarm = "<h2>Swarm</h2>" + swarm
    checks = "".join(
        f'<li><strong>{_text(stage["stage_id"])}</strong><br>'
        + ('<span class="muted">no verification is recorded on this stage</span>'
           if not any(stage[name] for name in
                      ("applicable", "not_executed",
                       "executed_but_not_applicable", "declared_but_unsatisfied",
                       "independent_review"))
           else f'<span class="muted">applicable {len(stage["applicable"])} · '
                f'applicable but not executed {len(stage["not_executed"])} · '
                f'executed yet not applicable '
                f'{len(stage["executed_but_not_applicable"])} · '
                f'declared but unsatisfied '
                f'{len(stage["declared_but_unsatisfied"])} · '
                f'independent review {len(stage["independent_review"])}</span>')
        + "</li>"
        for stage in view["verification"]
    ) or '<li class="empty">No verification is recorded.</li>'
    evidence = "".join(
        f'<li><strong>{_text(stage["stage_id"])}</strong> — causal status '
        f'{_text(stage["causal_status"])}'
        + (f'<br><span class="muted">{escape(str(stage["causal_status_why"]))}'
           "</span>" if stage["causal_status_why"] else "")
        + (f'<details><summary>{len(stage["key_findings"])} key finding(s), '
           f'{len(stage["contradictions"])} contradiction(s), '
           f'{len(stage["unresolved"])} unresolved</summary>'
           f'<span class="muted">'
           + "<br>".join(escape(str(item)) for item in
                         stage["key_findings"] + stage["unresolved"])
           + "</span></details>"
           if stage["key_findings"] or stage["unresolved"] else "")
        + "</li>"
        for stage in view["evidence"]
    ) or '<li class="empty">No evidence is recorded.</li>'
    body = (
        f'<h1>{_text(status["objective"])}</h1>'
        f'<p class="sub">{_state(status["state"])} '
        f'<span class="mono">{escape(mission_id)}</span> · base commit '
        f'<span class="mono">{_text(status["base_commit"])[:12]}</span> · '
        f'{_duration(view["elapsed_seconds"])} · '
        f'{consumption["invocations"]["used"]}/'
        f'{consumption["invocations"]["budget"]} invocations '
        f'(reserve {consumption["verification_reserve"]}) · cost '
        f'{escape(consumption["cost"])}</p>'
        f"<div class=\"bar\">{actions}</div>"
        f'<h2>Timeline</h2><div class="card">{steps}</div>'
        "<h2>Models used</h2><div class=\"card\"><table>"
        "<tr><th>Role</th><th>Profile</th><th>Family</th><th>Reason</th></tr>"
        f"{models}</table></div>"
        f"{swarm}"
        '<h2>Verification &amp; evidence</h2><div class="cols">'
        f'<div class="card"><h3>Verification</h3><ul class="plain">{checks}</ul></div>'
        f'<div class="card"><h3>Evidence</h3><ul class="plain">{evidence}</ul></div>'
        "</div><h2>Outcome</h2>"
        + _conclusion_block(status, view["timeline"])
    )
    return shell(status["objective"][:60], "/missions", body,
                  live=status["state"] == "RUNNING")


def models(view: Mapping[str, Any]) -> str:
    summary = view["summary"]
    cards = "".join([
        _kpi("Healthy providers", str(len(summary["healthy_providers"])),
             ", ".join(summary["healthy_providers"])),
        _kpi("Unavailable", str(len(summary["unavailable_providers"])),
             ", ".join(summary["unavailable_providers"]) or "none"),
        _kpi("Roles with data", str(len(summary["roles_measured"])),
             ", ".join(summary["roles_measured"]) or "no measured role yet"),
        _kpi("Roles needing calibration",
             str(len(summary["roles_needing_calibration"])),
             ", ".join(summary["roles_needing_calibration"][:8])),
    ])
    rows = []
    for profile in view["catalog"]["profiles"]:
        # Le profil n'est écrit qu'une fois par groupe : la colonne répétée
        # noyait la seule donnée qui change d'une ligne à l'autre, le rôle.
        for position, role in enumerate(profile["roles"]):
            head = (
                f'<td class="mono">{_text(profile["profile_id"])}</td>'
                f'<td>{_text(profile["provider"])} / {_text(profile["family"])}</td>'
                f'<td>{_text(profile["health"]["declared"])}</td>'
                f'<td>{_text(profile["availability"])}</td>'
                if position == 0 else '<td colspan="4"></td>'
            )
            rows.append(
                f'<tr>{head}<td>{_text(role["role"])}</td>'
                f'<td>{_text(role["declared"])}</td>'
                f'<td><strong>{_text(role["status"])}</strong></td>'
                f'<td>{_text(role["sample_count"])}</td>'
                f'<td>{_number(role["success_rate"])}</td>'
                f'<td>{_number(role["mean_duration_seconds"], "s")}</td></tr>'
            )
    body = (
        "<h1>Models</h1><p class=\"sub\">Declared qualifications and measured "
        "evidence never merge: <code>insufficient_data</code> stays "
        "<code>insufficient_data</code>.</p>"
        f'<div class="kpis four">{cards}</div>'
        '<h2>By profile and role</h2><div class="card"><table>'
        "<tr><th>Profile</th><th>Provider/family</th><th>Health</th>"
        "<th>Availability</th><th>Role</th><th>Declared</th><th>Measurement</th>"
        "<th>Samples</th><th>Reliability</th><th>Avg latency</th></tr>"
        + ("".join(rows) or
           '<tr><td colspan="10" class="empty">No profile is declared.</td></tr>')
        + "</table></div>"
    )
    return shell("Models", "/models", body)


def memory(view: Mapping[str, Any], detail: Mapping[str, Any] | None = None) -> str:
    kpis = view["kpis"]
    cards = "".join(
        _kpi(name.title(), str(kpis[name]), "")
        for name in ("active", "stale", "invalidated", "superseded")
    )
    options = "".join(
        f'<option value="{escape(kind)}"'
        f'{" selected" if kind == view["kind"] else ""}>'
        f'{escape(kind.replace("_", " "))}</option>'
        for kind in view["kinds"]
    )
    rows = "".join(
        f'<tr><td><span class="tag '
        + ("DONE" if row["validity"] == "active" else
           "NEEDS_APPROVAL" if row["validity"] == "stale" else "BLOCKED")
        + f'">{escape(row["validity"].upper())}</span></td>'
        f'<td>{_text(row["kind"].replace("_", " "))}</td>'
        f'<td><a href="/memory?id={escape(row["memory_id"])}">'
        f'{_text(row["statement"])}</a></td>'
        f'<td class="muted mono">{_text(row["scope"].get("workspace"))}</td>'
        f'<td class="mono">{_text(row["source_run_id"])}</td>'
        f'<td class="mono">{_text((row["source_commit"] or "")[:10])}</td>'
        f'<td class="muted mono">{_moment(row["created_at"])}</td></tr>'
        for row in view["rows"]
    )
    table = ("<table><tr><th>Status</th><th>Kind</th><th>Statement</th>"
             "<th>Scope</th><th>Source run</th><th>Commit</th><th>Updated</th></tr>"
             f"{rows}</table>" if rows
             else f'<p class="empty">{_text(view.get("note") or "No memory matches.")}'
                  "</p>")
    panel = ""
    if detail is not None:
        panel = (
            '<h2>Memory detail</h2><div class="card">'
            f'<h3>{_text(detail["statement"])}</h3><ul class="plain">'
            f'<li>Validity — <strong>{_text(detail["validity"])}</strong><br>'
            f'<span class="muted">{_text(detail["validity_detail"])}</span></li>'
            f'<li>Authoritative today — <strong>'
            f'{"yes" if detail["authoritative"] else "no"}</strong></li>'
            f'<li>Evidence<br><span class="muted mono">'
            f'{_text(", ".join(detail["evidence_refs"]))}</span></li>'
            f'<li>Provenance<br><span class="muted mono">run '
            f'{_text(detail["source_run_id"])} · commit '
            f'{_text(detail["source_commit"])}</span></li>'
            f'<li>Invalidation conditions<br><span class="muted mono">'
            + _text("; ".join(
                f'{item.get("type")}:{item.get("path", "")}'
                for item in detail["invalidation_conditions"]))
            + "</span></li>"
            f'<li>Superseded by<br><span class="muted mono">'
            f'{_text(detail["superseded_by"])}</span></li></ul></div>'
        )
    body = (
        "<h1>Memory</h1>"
        f'<p class="sub">Validity is read against '
        f'<span class="mono">{escape(view["workspace"])}</span>. A stale memory '
        "is a lead, never a current fact.</p>"
        f'<div class="kpis four">{cards}</div>'
        '<h2>Entries</h2><form class="bar" method="get" action="/memory">'
        f'<input type="search" name="q" placeholder="search statements" '
        f'value="{escape(view["query"])}">'
        f'<select name="kind"><option value="">every kind</option>{options}</select>'
        "<button>Search</button></form>"
        f'<div class="card">{table}</div>{panel}'
    )
    return shell("Memory", "/memory", body)
