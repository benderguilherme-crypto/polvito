#!/usr/bin/env python3
"""Qualifie le nouveau promoteur sur trois cas réels. Zéro appel fournisseur.

Rien d'historique n'est modifié : les résultats déjà stockés restent ce qu'ils
sont. Ce préflight rejoue des sorties gelées à travers le promoteur corrigé, et
montre ce qu'il en fait maintenant.

Trois cas :

1. celui qui a révélé le défaut — une conclusion autoritative disant « la cause
   n'est pas établie », promue jusqu'ici comme `successful_diagnostic` ;
2. un diagnostic historique réellement établi, écrit avant que le signal causal
   n'existe — son comportement ne doit pas bouger ;
3. une mission BLOCKED qui contient malgré tout des faits vérifiés.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from memory import (  # noqa: E402
    MemoryScope, REFUTED_HYPOTHESIS, SUCCESSFUL_DIAGNOSTIC, VERIFIED_FINDING,
)
from memory_promotion import (  # noqa: E402
    CAUSE_ESTABLISHED, CAUSE_UNKNOWN, CAUSE_UNRESOLVED, MissionEvidence,
    StageEvidence, causal_status, eligible_entries,
)
from swarm_report import SpecialistOutput, reduce_outputs  # noqa: E402

BILLING = ROOT / "tests" / "fixtures" / "epistemic_replay_frozen.json"
INGEST = ROOT / "tests" / "fixtures" / "adaptive_closure_frozen.json"


def stage(findings=None, synthesis=None, *, verdict="succeeded",
          execution="finished", result="verified"):
    return StageEvidence(
        stage_id="explore", verdict=verdict, run_id="run-replay",
        methodology="why", mandatory_verification=False,
        conclusion={"execution": execution,
                    "result": {"status": result, "why": []}},
        findings=findings or {}, synthesis=synthesis or {},
    )


def mission(stage_evidence, state="done"):
    return MissionEvidence(
        mission_id="mission-replay", objective="replay", task_type="investigation",
        scope=MemoryScope("repo-replay", str(ROOT)), base_commit="c0ffee",
        state=state, stages=(stage_evidence,),
    )


def kinds(outcome):
    return sorted({item.kind for item in outcome.entries})


def main() -> int:
    lines = ["PREFLIGHT VERIFIED MEMORY DIAGNOSTIC SEMANTICS", ""]
    failures: list[str] = []

    # ── 1. le cas qui a révélé le défaut ────────────────────────────────────
    # Forme exacte observée dans le préflight mémoire : trois pistes réfutées,
    # aucune soutenue, et une conclusion honnête qui le dit.
    lines.append("=== 1. conclusion autoritative : « cause non établie » ===")
    refuted = ["the database drops the inserted row",
               "two workers interleave on the same batch",
               "the remote service returns fewer rows"]
    unresolved_synthesis = {
        "conclusion": "the cause is not established",
        "verified": True, "contested": False,
        "evidence_refs": ["orders_window.py:6"], "artifact_ids": (),
        "established_facts": [], "required_questions": [],
        "global_hypotheses": [
            {"hypothesis": item, "status": "refuted", "mechanism": "no link",
             "evidence_for": [], "evidence_against": ["orders_store.py:5"],
             "remaining_gap": ""}
            for item in refuted
        ],
    }
    status, why = causal_status(unresolved_synthesis)
    outcome = eligible_entries(mission(stage(
        findings={"ruled_out": [
            {"specialist_id": name, "hypothesis": item,
             "evidence": ["orders_store.py:5"]}
            for name, item in zip(("persistence", "concurrency", "external_api"),
                                  refuted)
        ]},
        synthesis=unresolved_synthesis,
    )))
    lines.append(f"  statut causal lu : {status}")
    lines.append(f"  motif de refus   : {(why or '')[:86]}")
    lines.append(f"  promu            : {kinds(outcome)}")
    lines.append(f"  successful_diagnostic : "
                 f"{SUCCESSFUL_DIAGNOSTIC in kinds(outcome)}")
    if status != CAUSE_UNRESOLVED:
        failures.append("le statut causal du cas observé n'est pas unresolved")
    if SUCCESSFUL_DIAGNOSTIC in kinds(outcome):
        failures.append("le faux successful_diagnostic est toujours promu")
    if REFUTED_HYPOTHESIS not in kinds(outcome):
        failures.append("les réfutations globales ont été perdues")
    lines.append("")

    # ── 2. un diagnostic historique réellement établi ───────────────────────
    lines.append("=== 2. diagnostic historique légitime, sans signal causal ===")
    ingest = json.loads(INGEST.read_text(encoding="utf-8"))
    historical = {
        **{key: value for key, value in ingest["synthesis"].items()
           if key in {"conclusion", "established_facts", "evidence_refs",
                      "artifact_ids"}},
        "verified": True, "contested": False,
    }
    lines.append(f"  conclusion       : {historical['conclusion'][:84]}")
    lines.append(f"  global_hypotheses présentes : "
                 f"{'global_hypotheses' in historical}")
    legacy_status, _ = causal_status(historical)
    legacy = eligible_entries(mission(stage(synthesis=historical)))
    lines.append(f"  statut causal lu : {legacy_status}")
    lines.append(f"  promu            : {kinds(legacy)}")
    if legacy_status != CAUSE_UNKNOWN:
        failures.append("une synthèse sans signal causal a été interprétée quand même")
    if SUCCESSFUL_DIAGNOSTIC not in kinds(legacy):
        failures.append("un diagnostic historique légitime n'est plus promu")

    # Et le même diagnostic, cette fois avec un signal causal établi.
    established = {**historical, "global_hypotheses": [{
        "hypothesis": historical["conclusion"], "status": "supported",
        "mechanism": "the window excludes the last minute",
        "evidence_for": historical.get("evidence_refs") or ["x"],
        "evidence_against": [], "remaining_gap": ""}]}
    with_signal = eligible_entries(mission(stage(synthesis=established)))
    lines.append(f"  avec signal établi : statut={causal_status(established)[0]} "
                 f"promu={kinds(with_signal)}")
    if causal_status(established)[0] != CAUSE_ESTABLISHED:
        failures.append("une cause établie n'est pas lue comme établie")
    if SUCCESSFUL_DIAGNOSTIC not in kinds(with_signal):
        failures.append("une cause établie n'est plus promue")
    lines.append("")

    # ── 3. mission BLOCKED contenant des faits vérifiés ─────────────────────
    lines.append("=== 3. mission BLOCKED avec des faits vérifiés ===")
    billing = json.loads(BILLING.read_text(encoding="utf-8"))
    report = reduce_outputs([
        SpecialistOutput.from_payload(name, entry.get("status", "completed"),
                                      False, entry.get("result"))
        for name, entry in sorted(billing["specialists"].items())
    ]).as_dict()
    blocked = eligible_entries(
        mission(stage(findings=report, verdict="failed"), state="blocked")
    )
    lines.append(f"  faits locaux disponibles : {len(report['established'])}")
    lines.append(f"  promu (étape non prouvée) : {kinds(blocked)}")
    lines.append(f"  refus : {[item.get('why') for item in blocked.rejected][:1]}")
    if blocked.entries:
        failures.append("une étape non prouvée a produit de la mémoire")

    # La même étape, terminale et admissible, sans conclusion causale : les
    # faits vérifiés restent promus.
    partial = eligible_entries(mission(stage(findings=report)))
    lines.append(f"  même étape admissible, sans conclusion : promu={kinds(partial)}")
    if VERIFIED_FINDING not in kinds(partial):
        failures.append("les faits vérifiés d'une mission sans cause ont été perdus")
    if SUCCESSFUL_DIAGNOSTIC in kinds(partial):
        failures.append("une cause a été promue sans conclusion autoritative")
    lines.append("")

    lines.append(f"provider calls : {outcome.provider_calls + legacy.provider_calls}")
    lines.append("")
    lines.append("RÉSULTAT")
    if failures:
        lines.extend(f"  ÉCHEC : {item}" for item in failures)
    else:
        lines.append("  les trois replays passent, zéro appel fournisseur")
    print("\n".join(lines))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
