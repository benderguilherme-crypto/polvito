"""Rendus texte des read models. Même objet en entrée que le rendu JSON.

Un rendu ne lit jamais le store : il consomme le dictionnaire produit par la
vue. C'est ce qui garantit que `--json` et la sortie humaine ne peuvent pas
diverger — elles décrivent le même read model, dans deux formats.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

UNKNOWN = "unknown"


def _rate(value: Any) -> str:
    """Un taux se lit sur deux décimales ; absent, il reste `unknown`."""
    return UNKNOWN if value is None else f"{float(value):.2f}"


def _value(value: Any) -> str:
    if value is None:
        return UNKNOWN
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        return f"{value:.4g}"
    return str(value)


def _bullets(lines: Sequence[str], prefix: str = "  ") -> list[str]:
    return [f"{prefix}{line}" for line in lines] or [f"{prefix}-"]


# ── potato run : journal compact ────────────────────────────────────────────


def mission_header(header: Mapping[str, Any]) -> str:
    budget = header["budget"]
    return "\n".join([
        "MISSION",
        f"  objective    : {header['objective']}",
        f"  methodology  : {header['methodology']}",
        f"  orchestration: {header['orchestration']}",
        f"  permissions  : {', '.join(header['permissions'])}",
        f"  budget       : {budget['total_invocations']} invocations "
        f"(verification reserve {budget['verification_reserve']})",
        f"  workspace    : {header['workspace']} @ {header['base_commit'][:12]}",
        f"  verification : "
        f"{'required' if header['verification_required'] else 'not required'}",
        f"  run_id       : {header['mission_id']}",
        "",
    ])


def stage_started(label: str) -> str:
    return f"▶ {label}"


def stage_finished(label: str, verdict: str, cause: str | None) -> str:
    if verdict == "succeeded":
        return f"✓ {label}"
    if verdict == "pending_approval":
        return f"! {label} — approval required"
    return f"✗ {label} — {cause or 'failed'}"


def swarm_line(count: int) -> str:
    return f"✓ Swarm: {count} specialist{'s' if count != 1 else ''}"


# ── potato status ───────────────────────────────────────────────────────────


def _pause_lines(pause: Mapping[str, Any] | None) -> list[str]:
    if not pause:
        return []
    if pause["state"] != "paused":
        return ["  pause demandée — l'étape en cours s'arrête à sa prochaine frontière sûre"]
    from run_pause import note_lines

    note = pause.get("note") or {}
    lines = ["  en pause — reprenable, rien n'a été livré ni annulé"]
    lines += [f"    {line}" for line in note_lines(note)]
    if note.get("current_run"):
        lines.append(f"    étape en pause : {note.get('current_stage')} "
                     f"(run {str(note['current_run'])[:8]})")
    return lines


def render_mission(view: Mapping[str, Any]) -> str:
    progress = view["progress"]
    budget = view["budget"]
    lines = [
        f"MISSION {view['objective']}",
        "",
        "STATE",
        f"  {view['state']}",
        *_pause_lines(view.get("pause")),
        "",
        "PROGRESS",
        f"  {progress['completed']} / {progress['total']} stages complete",
        f"  Current: {progress['current_label'] or '-'}",
    ]
    for stage in progress["stages"]:
        lines.append(f"    {stage['label']:<18} {stage['state']}")
    lines.extend([
        "",
        "BUDGET",
        f"  {budget['spent']} / {budget['total_invocations']} invocations "
        f"(verification reserve {budget['verification_reserve']})",
        f"  cost: {_value(budget['cost'])}    latency: {_value(budget['latency_seconds'])}",
        "",
        "MODELS USED",
    ])
    for model in view["models_used"]:
        lines.append(
            f"  {model['role']:<18} → {model['profile_id']} "
            f"({model['provider']}/{model['model']})"
        )
    if not view["models_used"]:
        lines.append("  - none recorded yet")
    adaptation = view.get("adaptation") or {}
    memory = view.get("memory") or {}
    if adaptation.get("decisions") or memory.get("promoted"):
        # Une ligne compacte : le détail vit dans `potato inspect`.
        lines.extend(["", "ADAPTATION & MEMORY"])
        if adaptation.get("decisions"):
            last_decision = adaptation.get("last") or {}
            lines.append(
                f"  {adaptation['decisions']} adaptation(s), "
                f"{adaptation.get('strategy_changes', 0)} changed the strategy; "
                f"last: {last_decision.get('trigger')} → "
                f"{last_decision.get('action')}"
            )
        if memory.get("promoted"):
            lines.append(
                f"  {memory['promoted']} verified memory/memories kept for the "
                "next mission"
            )
    last = view["last_result"]
    lines.extend(["", "LAST RESULT", f"  {last['summary']}"])
    if view.get("delivery"):
        lines.extend(["", "DELIVERY", f"  {view['delivery']['note']}"])
    if view.get("approval"):
        lines.extend(["", *_approval_block(view["approval"])])
    if view.get("blocked"):
        lines.extend(["", *_blocked_block(view["state"], view["blocked"])])
    nxt = view["next"]
    lines.extend(["", "NEXT", f"  {nxt['action']}"])
    if nxt.get("command"):
        lines.append(f"  → {nxt['command']}")
    if nxt.get("note"):
        lines.append(f"  ({nxt['note']})")
    return "\n".join(lines)


def _approval_block(approval: Mapping[str, Any]) -> list[str]:
    return [
        "READY",
        f"  {approval['ready']}",
        "",
        "APPROVAL REQUIRED",
        f"  {approval['approval_required']}",
        "",
        "WHY",
        f"  {approval['why']}",
        "",
        "EFFECT",
        f"  {approval['effect']}",
        "",
        "RESUME",
        f"  {approval['resume']}",
    ]


def _blocked_block(state: str, blocked: Mapping[str, Any]) -> list[str]:
    resume = blocked["can_resume"]
    lines = [
        state,
        f"  Reason: {blocked['reason']}",
        "",
        "DETAIL",
        f"  {blocked['detail']}",
        "",
        "WHAT SUCCEEDED",
        *_bullets([f"- {item}" for item in blocked["what_succeeded"]]),
        "",
        "WHAT FAILED",
        f"  stage {blocked['what_failed']['stage_id']}",
        *_bullets([f"- {item}" for item in blocked["what_failed"]["criterion"]]),
        "",
        "EVIDENCE",
        *_bullets([f"- run {item}" for item in blocked["evidence"]]),
        "",
        "CAN RESUME?",
        f"  {'yes' if resume['possible'] else 'no'} — {resume['condition']}",
    ]
    return lines


def render_mission_list(view: Mapping[str, Any]) -> str:
    if not view["missions"]:
        return "No mission recorded in this runtime root."
    lines = [f"MISSIONS ({view['total']} recorded)", ""]
    for item in view["missions"]:
        lines.append(
            f"  {item['state']:<15} {item['mission_id']}  {item['objective'][:60]}"
        )
    return "\n".join(lines)


# ── potato inspect ──────────────────────────────────────────────────────────


def render_inspection(view: Mapping[str, Any]) -> str:
    mission = view["mission"]
    lines = [
        "1. MISSION",
        f"  objective    : {mission['objective']}",
        f"  workspace    : {mission['workspace']} @ {mission['base_commit']}",
        f"  task type    : {mission['task_type']}",
        f"  permissions  : {', '.join(mission['permissions'])}",
        f"  plan         : {mission['plan_version']} {mission['plan_digest']}",
        "  stop conditions:",
        *_bullets([f"- {item}" for item in mission["stop_conditions"]], "    "),
        "",
        "2. EXECUTION",
        f"  state        : {view['execution']['state']}",
        f"  current stage: {view['execution']['current_stage'] or '-'}",
    ]
    for stage in view["execution"]["stages"]:
        lines.append(
            f"  - {stage['label']:<18} {stage['state']:<10} "
            f"run={stage['run_id'] or '-'} run_state={stage['run_state']} "
            f"invocations={stage['invocations']}"
        )
        lines.append(
            f"      methodology={stage['methodology']} "
            f"write={_value(stage['write_intent'])} "
            f"verification={_value(stage['mandatory_verification'])} "
            f"resumable={_value(stage['recovery']['resumable'])}"
        )
    lines.extend(["", "3. MODEL INTELLIGENCE"])
    for entry in view["model_intelligence"]:
        lines.append(f"  [{entry['stage_id']}]")
        if not entry["invocations"]:
            lines.append("    - no invocation recorded")
        for item in entry.get("ledger", []):
            lines.append(
                f"    ledger {item['role']:<16} → {item['profile_id']} "
                f"phase={item['phase']} state={item['state']}"
            )
        for item in entry["invocations"]:
            selected = item["selected"]
            lines.append(
                f"    - {item['execution_role']:<16} → {selected['profile_id']} "
                f"({selected['provider']}/{selected['family']}/{selected['model']}) "
                f"status={item['status']}"
            )
            selection = item["selection"]
            if not selection["recorded"]:
                lines.append(f"        selection: {selection['why']}")
                continue
            lines.append(
                f"        policy={selection['policy']} "
                f"confidence={selection['confidence']} "
                f"snapshot={selection['snapshot_id']}"
            )
            lines.append(
                f"        candidates: {', '.join(selection['candidates']) or '-'}"
            )
            for excluded in selection["excluded"]:
                lines.append(
                    f"        excluded {excluded['profile_id']}: {excluded['reason']}"
                )
            for reason in selection["rationale"]:
                lines.append(f"        why: {reason}")
            for merit in selection["performance"]:
                lines.append(
                    f"        perf {merit['profile_id']}: {merit['data_sufficiency']} "
                    f"quality={_value(merit['quality'])} "
                    f"reliability={_value(merit['provider_reliability'])} "
                    f"declared={_value(merit['declared_qualification'])}"
                )
    orchestration = view["orchestration"]
    lines.extend([
        "",
        "4. ORCHESTRATION",
        f"  swarm decision : {orchestration['swarm_decision']}",
        f"  repairs        : {orchestration['repairs_executed']} executed, "
        f"maximum {orchestration['maximum_repairs']}",
    ])
    for lens in orchestration["exploration_lenses"]:
        lines.append(f"  lens {lens.get('axis_id', '-')}: {lens.get('question', '-')}")
    for stage in orchestration["stages"]:
        lines.append(
            f"  [{stage['stage_id']}] topology={stage['topology']} "
            f"planned={len(stage['specialists_planned'])} "
            f"started={len(stage['specialists_started'])} "
            f"observed={len(stage['specialists_observed'])} "
            f"finished={len(stage['specialists_finished'])} "
            f"synthesis={len(stage['synthesis'])}"
        )
        for unit in stage["specialists_planned"]:
            lines.append(
                f"      planned {unit.get('id')}: "
                f"executed={_value(unit.get('executed'))} "
                f"required={_value(unit.get('required'))}"
            )
    budget = view["budget"]
    lines.extend([
        "",
        "5. BUDGET",
        f"  ceiling   : {budget['ceiling_invocations']} invocations",
        f"  consumed  : {budget['consumed_invocations']}",
        f"  remaining : {budget['remaining_invocations']}",
        f"  mandatory verification reserve: "
        f"{budget['mandatory_verification_reserve']}",
    ])
    for item in budget["per_stage"]:
        lines.append(
            f"  - {item['stage_id']:<12} envelope={item['envelope']} "
            f"consumed={item['consumed']}"
        )
    for item in budget["provider_usage"]:
        lines.append(
            f"  provider {item.get('provider')}/{item.get('profile')}: "
            f"executions={item.get('executions')} retries={item.get('retries')} "
            f"usage={_value(item.get('usage'))}"
        )
    lines.extend(["", "6. EVIDENCE"])
    for entry in view["evidence"]:
        lines.append(f"  [{entry['stage_id']}]")
        for artifact in entry["artifacts"]:
            lines.append(
                f"    - {artifact['kind']} {artifact['id']} hash={artifact['hash']} "
                f"applicable={_value(artifact['applicable'])} "
                f"authoritative={_value(artifact['authoritative'])}"
            )
        for source in entry["sources"]:
            lines.append(
                f"    source {source['requirement_id']} ({source['method']}): "
                f"{source['status']}"
            )
        if entry["findings"]:
            lines.append(f"    findings: {entry['findings']}")
        for unknown in entry["unknowns"]:
            lines.append(f"    unknown: {unknown}")
        for contradiction in entry["contradictions"]:
            lines.append(f"    contradiction: {contradiction}")
    lines.extend(_epistemic_block(view.get("epistemic") or []))
    lines.extend(["", "7. VERIFICATION"])
    for entry in view["verification"]:
        lines.append(f"  [{entry['stage_id']}]")
        for check in entry["required_checks"]:
            lines.append(
                f"    required {check['check']} ({check['kind']}): {check['verdict']} "
                f"applicable={_value(check['applicable'])} by {check['verifier']}"
            )
        for check in entry["independent_review"]:
            lines.append(
                f"    independent review {check['check']}: {check['verdict']}"
            )
        for item in entry["declared_but_unsatisfied"]:
            lines.append(
                f"    declared not satisfied: {item['requirement_id']} "
                f"({item['method']}) {item['status']} hold={item['hold_state']}"
            )
        for check in entry["executed_but_not_applicable"]:
            lines.append(f"    executed but not applicable: {check}")
    conclusion = view["conclusion"]
    lines.extend(["", "8. CONCLUSION"])
    for stage in conclusion["stages"]:
        lines.append(
            f"  [{stage['stage_id']}] execution={stage['execution']} "
            f"result={stage['result'].get('status')} "
            f"delivery={_value(stage['delivery'].get('applicable'))}"
            f"/{stage['delivery'].get('status')}"
        )
        for why in stage["result"].get("why", []):
            lines.append(f"      result why: {why}")
    lines.extend([
        "",
        f"  MISSION OUTCOME: {conclusion['mission_outcome']}",
        f"  cause: {_value(conclusion['cause'])}",
    ])
    for key in sorted(conclusion["why"]):
        if key == "memory":
            continue
        lines.append(f"    {key}: {conclusion['why'][key]}")
    lines.extend(_adaptation_block(view.get("adaptation") or {}))
    lines.extend(_memory_block(view.get("memory") or {}))
    return "\n".join(lines)


def _epistemic_block(stages: Sequence[Mapping[str, Any]]) -> list[str]:
    """Qui a décidé quoi. Local et global ne se mélangent pas dans cette vue."""
    rows = [item for item in stages if item.get("local") or item.get("global")]
    if not rows:
        return []
    lines = ["", "6b. WHO DECIDED WHAT"]
    for entry in rows:
        local = entry.get("local") or {}
        decided = entry.get("global") or {}
        lines.extend([
            f"  [{entry.get('stage_id')}] report={entry.get('report_version')}",
            f"    local (decided by specialist): "
            f"facts={len(local.get('facts', []))} "
            f"assessments={len(local.get('assessments', []))} "
            f"ruled_out_locally={len(local.get('ruled_out_locally', []))} "
            f"open_questions={len(local.get('open_questions', []))}",
        ])
        for item in local.get("assessments", []):
            lines.append(
                f"      {item.get('specialist_id')}: "
                f"{item.get('relation_to_symptom')} "
                f"(observed={item.get('mechanism_observed')}, "
                f"scope={item.get('scope')})"
            )
        lines.append(
            f"    global (decided by synthesis, authoritative="
            f"{_value(decided.get('authoritative'))}): "
            f"cause={decided.get('causal_status')} "
            f"hypotheses={len(decided.get('hypotheses', []))} "
            f"supported={len(decided.get('supported', []))} "
            f"refuted={len(decided.get('refuted', []))} "
            f"required_questions={len(decided.get('required', []))}"
        )
        if decided.get("causal_status_why"):
            lines.append(f"      no diagnostic: {decided['causal_status_why']}")
        for item in decided.get("hypotheses", []):
            lines.append(
                f"      {item.get('status')}: {str(item.get('hypothesis'))[:70]}"
            )
        for item in decided.get("required_questions", []):
            if item.get("required_for_conclusion"):
                lines.append(
                    f"      required: {str(item.get('question'))[:70]}"
                )
    return lines


def _adaptation_block(adaptation: Mapping[str, Any]) -> list[str]:
    """Ce que l'adaptation a changé, et ce qu'elle a refusé de faire."""
    authority = adaptation.get("authority", {})
    lines = [
        "",
        "9. ADAPTATION",
        f"  enabled       : {_value(adaptation.get('enabled'))}",
        f"  provider calls: {adaptation.get('provider_calls', 0)} "
        "(a decision never invokes a model)",
        f"  strategy changes: {adaptation.get('strategy_changes', 0)}",
        f"  authority     : actions={', '.join(authority.get('allowed_actions', []))}"
        f" specialists<={authority.get('max_adaptive_specialists', '-')}",
    ]
    decisions = adaptation.get("decisions", [])
    if not decisions:
        lines.append("  - no observation triggered an adaptation")
        return lines
    for item in decisions:
        lines.append(
            f"  [{item['sequence']}] trigger={item['trigger']} "
            f"→ {item['selected_action']} budget_before={item['budget_before']}"
        )
        lines.append(
            f"      baseline={item.get('baseline_next_action')} "
            f"strategy_changed={_value(item.get('strategy_changed'))}"
        )
        lines.append(f"      change: {item.get('change_reason')}")
        lines.append(f"      expects: {item.get('expected_information_gain')}")
        lines.append(f"      why: {item['rationale']}")
        if item.get("scope"):
            lines.append(f"      new scope: {', '.join(item['scope'])}")
        for excluded in item.get("excluded", []):
            lines.append(
                f"      excluded {excluded.get('action')}: {excluded.get('why')}"
            )
    return lines


def _memory_block(memory: Mapping[str, Any]) -> list[str]:
    """Mémoires consultées, utilisées, écartées et promues à la fin."""
    lines = [
        "",
        "10. VERIFIED ENGINEERING MEMORY",
        f"  queries       : {memory.get('queries', 0)}",
        f"  provider calls: {memory.get('provider_calls', 0)} "
        "(promotion and retrieval are local)",
    ]
    for item in memory.get("used", []):
        lines.append(
            f"  used {item.get('label')}: {item.get('statement')} "
            f"[{item.get('memory_id', '')[:8]}]"
        )
    for item in memory.get("rejected", []):
        lines.append(
            f"  not used {str(item.get('memory_id', ''))[:8]}: {item.get('reason')}"
        )
    for item in memory.get("promoted", []):
        lines.append(
            f"  promoted {item.get('kind')}: {item.get('statement')} "
            f"[{str(item.get('memory_id', ''))[:8]}]"
        )
    for item in memory.get("not_promoted", []):
        lines.append(
            f"  not promoted: {item.get('statement') or item.get('stage_id')} "
            f"— {item.get('why')}"
        )
    if len(lines) == 4:
        lines.append("  - this mission neither used nor produced a memory")
    return lines


def render_memory_search(view: Mapping[str, Any]) -> str:
    """`potato memory search` : ce que le dépôt a déjà prouvé, et son état."""
    query = view["query"]
    lines = [
        "MEMORY SEARCH",
        f"  repository : {query['scope']['repo_id']}",
        f"  keywords   : {', '.join(query.get('keywords', [])) or '-'}",
        f"  provider calls: {view.get('provider_calls', 0)}",
        "",
    ]
    if not view["considered"]:
        lines.append("  no memory of this repository matches that query")
    for item in view["considered"]:
        lines.append(
            f"  [{item['validity'].upper():<11}] {item['kind']:<22} "
            f"{item['memory_id'][:8]}  {item['statement']}"
        )
        lines.append(
            f"      {item['label']} · commit={_value(item['source_commit'])[:12]} "
            f"· run={_value(item['source_run_id'])}"
        )
        for reason in item.get("why", []):
            lines.append(f"      rank: {reason}")
    return "\n".join(lines)


def render_memory_entry(view: Mapping[str, Any]) -> str:
    """`potato memory show` : une connaissance, sa preuve, ses limites."""
    lines = [
        f"MEMORY {view['memory_id']}",
        f"  kind        : {view['kind']}",
        f"  statement   : {view['statement']}",
        f"  validity    : {view['validity']} — {view['validity_detail']}",
        f"  authoritative: {_value(view['authoritative'])}",
        f"  repository  : {view['scope']['repo_id']}",
        f"  proven at   : {_value(view['source_commit'])}",
        f"  source run  : {_value(view['source_run_id'])}",
        f"  mission     : {_value(view['source_mission_id'])}",
        "  evidence    :",
        *_bullets([f"- {item}" for item in view["evidence_refs"]], "    "),
    ]
    if view.get("invalidation_conditions"):
        lines.append("  invalidated when:")
        lines.extend(_bullets(
            [f"- {item.get('type')} {item.get('path', '')}"
             for item in view["invalidation_conditions"]], "    "))
    if view.get("superseded_by"):
        lines.append(f"  superseded by: {view['superseded_by']}")
    tags = view.get("tags", {})
    lines.append(
        f"  tags        : components={', '.join(tags.get('components', [])) or '-'}"
        f" paths={', '.join(tags.get('paths', [])) or '-'}"
    )
    return "\n".join(lines)


# ── potato models / potato capabilities ─────────────────────────────────────


def render_models(view: Mapping[str, Any]) -> str:
    lines = [
        "MODELS",
        f"  vocabulary: {' | '.join(view['vocabulary'])}",
        f"  measured status needs at least {view['min_samples']} observations",
        "",
    ]
    for profile in view["profiles"]:
        health = profile["health"]
        launch = health["measured_launch"]
        lines.extend([
            profile["profile_id"],
            f"  provider/model : {profile['provider']} / {profile['family']} / "
            f"{profile['model']}",
            f"  availability   : {profile['availability']}",
            f"  health         : declared={health['declared']}",
        ])
        if launch is not None:
            lines.append(
                f"                   measured launch {launch['status']}: "
                f"success {_value(launch['success_rate'])} over "
                f"{launch['sample_count']} observations"
            )
        else:
            lines.append("                   measured launch: no observation")
        lines.append(f"  measured data  : {profile['measured_data_status']}")
        lines.append("  qualifications :")
        for role in profile["roles"]:
            measured = (
                f"{role['status']} ({role['sample_count']} samples, "
                f"success {_rate(role['success_rate'])})"
                if role["sample_count"] is not None
                else role["status"]
            )
            lines.append(
                f"    {role['role']:<16} declared={_value(role['declared']):<8} "
                f"{measured}"
            )
        lines.append("  capabilities   : " + ", ".join(
            f"{key}={value}" for key, value in sorted(profile["capabilities"].items())
        ))
        lines.append("")
    return "\n".join(lines).rstrip()


def render_capabilities(view: Mapping[str, Any]) -> str:
    lines = ["CAPABILITIES", ""]
    for group in view["groups"]:
        lines.append(group["group"])
        for item in group["capabilities"]:
            lines.append(
                f"  {item['status']:<12} {item['capability']:<22} {item['description']}"
            )
            lines.append(f"               ↳ {item['why']}")
        lines.append("")
    return "\n".join(lines).rstrip()
