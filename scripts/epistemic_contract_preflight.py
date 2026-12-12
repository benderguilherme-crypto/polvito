#!/usr/bin/env python3
"""Rejoue les sorties gelées sous le nouveau contrat. Zéro appel fournisseur.

Deux jeux de sorties réelles sont relus tels quels, sans qu'un seul fait leur
soit ajouté :

* `epistemic_replay_frozen.json` — le run de facturation nocturne du 21/09, où
  la persistance avait rendu `verdict: supported` sur un mécanisme que la vérité
  terrain exclut, et où les trois spécialistes avaient posé la bonne question
  en la marquant tous `required_for_conclusion: false` ;
* `adaptive_closure_frozen.json` — le run `ingest_window` du 21/09, dont les
  sorties précèdent le contrat structuré.

Ce préflight ne rejuge aucun verdict historique et ne modifie aucun résultat
passé. Il montre seulement comment les mêmes sorties se lisent sous la nouvelle
répartition des responsabilités, et ce que la mémoire en fait.

Quatre démonstrations :

A. une lecture locale reste locale — trouver quelque chose ne soutient rien ;
B. la question de l'arrondi reste visible, et son obligation n'est plus écrite
   par un spécialiste qui n'a pas de raison de la lever ;
C. la synthèse, et elle seule, tranche le statut global et l'obligation ;
D. la mémoire ne capitalise pas une causalité locale comme globale.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from memory import MemoryScope, REFUTED_HYPOTHESIS, SUCCESSFUL_DIAGNOSTIC  # noqa: E402
from memory_promotion import (  # noqa: E402
    LOCAL_ONLY_REFUTATION, NO_GLOBAL_CAUSE, MissionEvidence, StageEvidence,
    eligible_entries,
)
from swarm_report import (  # noqa: E402
    CONTRADICTS, INSUFFICIENT, REPORT_VERSION, SUPPORTS, SpecialistOutput,
    reduce_outputs,
)

BILLING = ROOT / "tests" / "fixtures" / "epistemic_replay_frozen.json"
INGEST = ROOT / "tests" / "fixtures" / "adaptive_closure_frozen.json"


def outputs_from(frozen):
    """Reconstruit les sorties gelées, sans rien y ajouter."""
    return [
        SpecialistOutput.from_payload(
            name, entry.get("status", "completed"), False, entry.get("result"),
        )
        for name, entry in sorted(frozen["specialists"].items())
    ]


def stage(findings, synthesis=None):
    return StageEvidence(
        stage_id="explore", verdict="succeeded", run_id="run-replay",
        methodology="why", mandatory_verification=False,
        conclusion={"execution": "finished",
                    "result": {"status": "not_verified", "why": []}},
        findings=findings, synthesis=synthesis or {},
    )


def mission(stage_evidence, state="done"):
    return MissionEvidence(
        mission_id="mission-replay", objective="why does the invoice total drift",
        task_type="investigation", scope=MemoryScope("repo-replay", str(ROOT)),
        base_commit="c0ffee", state=state, stages=(stage_evidence,),
    )


def main() -> int:  # noqa: C901 - un préflight est une séquence
    billing = json.loads(BILLING.read_text(encoding="utf-8"))
    ingest = json.loads(INGEST.read_text(encoding="utf-8"))
    lines = ["PREFLIGHT SPECIALIST EPISTEMIC CONTRACT",
             f"source A : {billing['source']}",
             f"source B : {ingest['source']}", ""]
    failures: list[str] = []

    report = reduce_outputs(outputs_from(billing))
    findings = report.as_dict()

    # ── A. une lecture locale reste locale ──────────────────────────────────
    lines.append("=== A. l'ancien faux SUPPORTED, relu localement ===")
    lines.append(f"  version du rapport : {findings['report_version']}")
    by_axis = {item["specialist_id"]: item for item in report.local_assessments}
    for name in sorted(by_axis):
        entry = by_axis[name]
        lines.append(f"  {name:14s} relation={entry['relation_to_symptom']:22s} "
                     f"scope={entry['scope']}")
    persistence = by_axis.get("persistence")
    if persistence is None:
        failures.append("la lecture locale de la persistance a disparu")
    else:
        # Avant : `verdict: supported`, lu comme un statut global d'hypothèse.
        # Maintenant : une lecture locale, étiquetée comme telle.
        if persistence["scope"] != "local":
            failures.append("la lecture de la persistance n'est pas étiquetée locale")
        if persistence["relation_to_symptom"] not in {SUPPORTS, INSUFFICIENT}:
            failures.append("la relation locale de la persistance a changé de sens")
    if "causal_assessments" in findings:
        failures.append("le rapport porte encore un champ de verdict causal global")
    for key in ("global_hypotheses", "required_questions", "hypotheses"):
        if key in findings:
            failures.append(f"le rapport mécanique porte une décision globale : {key}")
    lines.append(f"  faits locaux établis : {len(report.established)}")
    lines.append(f"  aucun statut global dans le rapport : "
                 f"{not any(k in findings for k in ('global_hypotheses', 'hypotheses'))}")
    lines.append("")

    # ── B. la question de l'arrondi ─────────────────────────────────────────
    lines.append("=== B. la question hors périmètre, toujours visible ===")
    rounding = [
        item for item in report.open_questions
        if "arrond" in item["question"].lower()
        or "arrond" in item["target_concept"].lower()
    ]
    lines.append(f"  questions ouvertes conservées : {len(report.open_questions)}")
    lines.append(f"  dont visant l'arrondi         : {len(rounding)}")
    if not rounding:
        failures.append("la question de l'arrondi a disparu du rapport")
    else:
        question = rounding[0]
        lines.append(f"  posée par        : {question['specialist_id']}")
        lines.append(f"  concept visé     : {question['target_concept'][:78]}")
        lines.append(f"  hors périmètre   : {question['outside_current_scope']}")
        lines.append(f"  tranché par      : {question['decided_by']}")
    if any("required_for_conclusion" in item for item in report.open_questions):
        failures.append(
            "une question porte encore un caractère obligatoire écrit par un "
            "spécialiste"
        )
    if any(item["decided_by"] != "synthesis" for item in report.open_questions):
        failures.append("une question ouverte ne renvoie pas la décision à la synthèse")
    lines.append("")

    # ── C. la synthèse tranche ──────────────────────────────────────────────
    lines.append("=== C. ce que la synthèse peut décider ===")
    from inspection import _epistemic

    # Sans décision globale, rien n'est inventé.
    bare = _epistemic(findings, None)
    lines.append(f"  sans synthèse : hypothèses globales="
                 f"{len(bare['global']['hypotheses'])} "
                 f"obligatoires={len(bare['global']['required'])} "
                 f"autoritative={bare['global']['authoritative']}")
    if bare["global"]["hypotheses"] or bare["global"]["required"]:
        failures.append("une décision globale a été inventée sans synthèse")

    # Avec une synthèse autoritative : elle réfute la piste locale de la
    # persistance, et déclare la question de l'arrondi nécessaire.
    concept = rounding[0]["target_concept"] if rounding else "the rounding boundary"
    decided = {
        "verified": True, "contested": False,
        "conclusion": "line rounding and total rounding disagree",
        "evidence_refs": ["billing_rules.py:21"], "artifact_ids": (),
        "established_facts": [],
        "global_hypotheses": [
            {"hypothesis": "a stale invoice line survives a recompute",
             "status": "refuted",
             "mechanism": "the store refuses an amount not decided to the cent",
             "evidence_for": [], "evidence_against": ["invoice_store.py:24"],
             "remaining_gap": ""},
        ],
        "required_questions": [
            {"question": rounding[0]["question"] if rounding else "where?",
             "target_concept": concept, "required_for_conclusion": True,
             "why": "no axis can explain the drift without this answer"},
        ],
    }
    view = _epistemic(findings, decided)
    lines.append(f"  avec synthèse : réfutées={view['global']['refuted']}")
    lines.append(f"                  obligatoires={len(view['global']['required'])}")
    lines.append(f"                  autoritative={view['global']['authoritative']}")
    lines.append(f"  local et global restent séparés : "
                 f"{view['local']['decided_by']} / {view['global']['decided_by']}")
    if not view["global"]["refuted"] or not view["global"]["required"]:
        failures.append("la synthèse n'a pas pu porter ses décisions globales")
    if view["local"]["decided_by"] == view["global"]["decided_by"]:
        failures.append("local et global partagent la même autorité")
    lines.append("")

    # ── D. la mémoire ───────────────────────────────────────────────────────
    lines.append("=== D. ce que la mémoire capitalise ===")
    local_only = eligible_entries(mission(stage(findings)))
    kinds = sorted({item.kind for item in local_only.entries})
    reasons = [item["why"] for item in local_only.rejected]
    lines.append(f"  sans décision globale : promu={kinds}")
    lines.append(f"    refus : cause globale absente="
                 f"{NO_GLOBAL_CAUSE in reasons} "
                 f"réfutation locale seule={LOCAL_ONLY_REFUTATION in reasons}")
    if SUCCESSFUL_DIAGNOSTIC in kinds:
        failures.append("une cause globale a été promue sans décision globale")
    if REFUTED_HYPOTHESIS in kinds:
        failures.append("une réfutation locale a été promue comme réfutation")
    if NO_GLOBAL_CAUSE not in reasons:
        failures.append("le refus ne nomme pas l'absence de décision globale")

    # Réfutations globales portées par une synthèse vérifiée : elles se gardent.
    ruled = [item["hypothesis"] for item in report.ruled_out]
    # Une synthèse qui ne réfute que, sans rien établir, n'est pas un
    # diagnostic : elle garde ses réfutations et rien de plus.
    refuting_only = {
        **decided,
        "global_hypotheses": [
            {"hypothesis": item, "status": "refuted",
             "mechanism": "this axis cannot produce the symptom",
             "evidence_for": [], "evidence_against": ["replay"],
             "remaining_gap": ""}
            for item in ruled
        ],
    }
    refuted_only = eligible_entries(mission(stage(findings, refuting_only)))
    refuted_kinds = sorted({item.kind for item in refuted_only.entries})
    lines.append(f"  synthèse qui ne réfute que : promu={refuted_kinds}")
    lines.append(f"    réfutations locales disponibles : {len(ruled)}")
    if ruled and REFUTED_HYPOTHESIS not in refuted_kinds:
        failures.append("une réfutation globale autoritative n'a pas été promue")
    if SUCCESSFUL_DIAGNOSTIC in refuted_kinds:
        failures.append("un diagnostic a été promu sans cause établie")

    # La même synthèse, qui établit en plus la cause réelle : le diagnostic
    # final vérifié reste promu, comme avant.
    authoritative = {
        **refuting_only,
        "global_hypotheses": [
            *refuting_only["global_hypotheses"],
            {"hypothesis": "line rounding and total rounding disagree",
             "status": "supported",
             "mechanism": "each line rounds half-even, the total rounds the "
                          "unrounded sum half-up",
             "evidence_for": ["billing_rules.py:21"], "evidence_against": [],
             "remaining_gap": ""},
        ],
    }
    promoted = eligible_entries(mission(stage(findings, authoritative)))
    promoted_kinds = sorted({item.kind for item in promoted.entries})
    lines.append(f"  synthèse qui établit la cause : promu={promoted_kinds}")
    if SUCCESSFUL_DIAGNOSTIC not in promoted_kinds:
        failures.append("le diagnostic final vérifié n'est plus promu")
    if REFUTED_HYPOTHESIS not in promoted_kinds:
        failures.append("les réfutations globales ont été perdues")
    lines.append("")

    # ── E. l'ancien run ingest_window reste lisible ─────────────────────────
    lines.append("=== E. sorties d'avant le contrat, toujours lisibles ===")
    legacy = ingest["specialist_report"]
    lines.append(f"  version déclarée : {legacy.get('report_version', 'aucune')}")
    lines.append(f"  faits établis    : {len(legacy.get('established') or [])}")
    lines.append(f"  manques déclarés : {len(legacy.get('gaps') or [])}")
    view = _epistemic(legacy, None)
    lines.append(f"  read model : local={view['local']['decided_by']} "
                 f"faits={len(view['local']['facts'])} "
                 f"global={view['global']['decided_by']} "
                 f"hypothèses={len(view['global']['hypotheses'])}")
    if view["local"]["facts"] == [] and legacy.get("established"):
        failures.append("un ancien rapport n'est plus lisible par le read model")
    if view["global"]["hypotheses"]:
        failures.append("un ancien rapport a produit une décision globale")
    lines.append(f"  version du contrat courant : {REPORT_VERSION}")
    lines.append("")

    lines.append("RÉSULTAT")
    if failures:
        lines.extend(f"  ÉCHEC : {item}" for item in failures)
    else:
        lines.append("  toutes les démonstrations passent, zéro appel fournisseur")
    print("\n".join(lines))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
