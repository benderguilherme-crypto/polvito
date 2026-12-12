#!/usr/bin/env python3
"""Rejoue le cas réel précédent avec le nouveau code. Zéro fournisseur.

Les sorties gelées de la validation du 21/09 (mission `a14a2164`) sont relues
telles quelles depuis `tests/fixtures/adaptive_closure_frozen.json`. Rien n'y
est ajouté : ce préflight ne connaît pas la réponse terrain, il vérifie
seulement que le nouveau code lit correctement ce qui avait déjà été produit.

Trois démonstrations :

A. un domaine documenté qui n'explique rien n'est plus tenu pour soutenu ;
B. une question ouverte peut viser un concept sans nommer un fichier, et cela
   suffit à déclencher une adaptation vers de la matière non lue ;
C. la cause finale, vérifiée par la review indépendante, devient une mémoire.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import adaptive  # noqa: E402
from adaptive_reading import hypotheses_from, open_questions_from  # noqa: E402
from adaptive_runtime import AdaptiveController, workspace_index  # noqa: E402
from memory import MemoryQuery, MemoryScope, WorkspaceProbe  # noqa: E402
from memory_store import MemoryStore  # noqa: E402
from mission import ADAPT, EXPLORE, AdaptiveEnvelope, MissionBudget  # noqa: E402
from mission import StageResult, compile_mission  # noqa: E402
from store import SQLiteStore  # noqa: E402

FROZEN = ROOT / "tests" / "fixtures" / "adaptive_closure_frozen.json"
GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "preflight", "GIT_AUTHOR_EMAIL": "preflight@example.invalid",
    "GIT_COMMITTER_NAME": "preflight",
    "GIT_COMMITTER_EMAIL": "preflight@example.invalid",
}

# Le dépôt de la validation précédente, reconstruit à l'identique quant aux
# noms de fichiers : la portée d'un spécialiste se vérifie contre de la matière
# réelle. Le contenu n'a aucune importance ici — rien ne le lit.
FILES = ("README.md", "ingest_api_client.py", "ingest_store.py",
         "ingest_window.py", "ingest_worker.py", "run_import.py")
AXES = {
    "persistence": "ingest_store.py",
    "concurrency": "ingest_worker.py",
    "external_api": "ingest_api_client.py",
}

# Ce qu'un spécialiste pouvait dire depuis sa seule matière, sans connaître le
# fichier qui l'implémente. Les trois axes le disaient déjà en prose dans le
# run réel ; le nouveau contrat leur donne une forme lisible par le runtime.
CONCEPT = "the step that decides which rows are requested for a nightly batch"
WHY_INSUFFICIENT = (
    "this module receives the set of rows already decided elsewhere, so nothing "
    "inside its scope can explain a set that is incomplete on arrival"
)


def brief(specialist_id: str, scope: tuple[str, ...]) -> str:
    return json.dumps({"specialist_id": specialist_id, "focus": specialist_id,
                       "scope": list(scope)}, sort_keys=True)


def units():
    return [
        {"id": name, "objective": brief(name, (path,)),
         "required_capabilities": ["read_workspace", "structured_output"],
         "preferred_profile": None, "write": False, "wave": 1, "required": False}
        for name, path in sorted(AXES.items())
    ]


def workspace(root: Path) -> Path:
    target = root / "replay"
    target.mkdir(parents=True)
    for name in FILES:
        (target / name).write_text(f"# {name}\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=target, check=True)
    subprocess.run(["git", "add", "-A"], cwd=target, check=True)
    subprocess.run(["git", "commit", "-qm", "replay"], cwd=target, check=True,
                   env=GIT_ENV)
    return target


def head_of(path: Path) -> str:
    return subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"],
                          check=True, capture_output=True, text=True).stdout.strip()


def legacy_status(findings, planned):
    """Le statut causal tel que l'ancien code le calculait, pour comparaison."""
    supporting = {
        str(name)
        for item in findings.get("established", ()) or ()
        for name in item.get("specialists", ()) or ()
    }
    against = {str(item.get("specialist_id"))
               for item in findings.get("ruled_out", ()) or ()}
    status = {}
    for unit in planned:
        identifier = str(unit["id"])
        if identifier in against and identifier not in supporting:
            status[identifier] = adaptive.REFUTED
        elif identifier in supporting:
            status[identifier] = adaptive.SUPPORTED
        else:
            status[identifier] = adaptive.OPEN
    return status


def with_structured_contract(findings):
    """Ajoute la forme que le nouveau contrat réclame, sans ajouter de fait.

    Les verdicts causaux reprennent exactement les pistes que chaque
    spécialiste avait lui-même écartées, avec ses propres preuves. La question
    ouverte ne nomme aucun fichier et ne dit rien de la cause.
    """
    enriched = {key: list(value) if isinstance(value, list) else value
                for key, value in findings.items()}
    assessments = []
    for axis in sorted(AXES):
        against = sorted({
            reference
            for item in findings.get("ruled_out", ()) or ()
            if item.get("specialist_id") == axis
            for reference in item.get("evidence", ()) or ()
        })
        if not against:
            continue
        assessments.append({
            "specialist_id": axis,
            "hypothesis": f"the {axis} axis explains the missing rows",
            "verdict": "refuted",
            "causal_rationale": (
                "every loss mechanism this axis could produce was checked and "
                "none of them happens here"
            ),
            "evidence_for": [], "evidence_against": against,
            "missing_evidence": [],
        })
    enriched["causal_assessments"] = assessments
    enriched["open_questions"] = [{
        "specialist_id": axis, "question": "which step decides the set of rows?",
        "required_for_conclusion": True, "target_concept": CONCEPT,
        "evidence_needed": ["the code that computes the requested set"],
        "current_scope_exhausted": True,
        "why_current_axis_insufficient": WHY_INSUFFICIENT,
    } for axis in sorted(AXES)]
    return enriched


def plan_for(path: Path):
    return compile_mission(
        mission_id=str(uuid4()),
        objective="pourquoi l'import nocturne perd-il des lignes ?",
        workspace=str(path), base_commit=head_of(path), task_type="investigation",
        methodology="why", write_intent=False, permissions=["read_workspace"],
        budget=MissionBudget(10, 2), specialist_units=units(),
        adaptive=AdaptiveEnvelope(enabled=True),
    )


def main() -> int:  # noqa: C901 - un préflight est une séquence
    failures: list[str] = []
    lines: list[str] = []
    frozen = json.loads(FROZEN.read_text(encoding="utf-8"))
    findings = frozen["specialist_report"]
    synthesis = frozen["synthesis"]
    planned = units()

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        repo = workspace(root)
        index = workspace_index(repo)

        # ── A. constatation ≠ causalité ─────────────────────────────────────
        lines.append("=== A. un domaine documenté qui n'explique rien ===")
        before = legacy_status(findings, planned)
        after = {item.hypothesis_id: item.status
                 for item in hypotheses_from(with_structured_contract(findings),
                                             planned)}
        raw = {item.hypothesis_id: item
               for item in hypotheses_from(findings, planned)}
        for axis in sorted(AXES):
            lines.append(
                f"  {axis:14s} ancien={before[axis]:<10s} "
                f"nouveau={after[axis]:<10s} "
                f"constatations={len(raw[axis].domain_findings)}"
            )
            if after[axis] != adaptive.REFUTED:
                failures.append(f"{axis}: attendu REFUTED, obtenu {after[axis]}")
        if adaptive.SUPPORTED not in before.values():
            failures.append(
                "le cas gelé ne reproduit pas l'ancien défaut (aucun SUPPORTED)")
        lines.append(f"  ancien code : {sum(1 for v in before.values() if v == adaptive.SUPPORTED)} "
                     f"axes tenus pour soutenus sans preuve causale")
        lines.append("")

        # ── B. une question conceptuelle suffit ─────────────────────────────
        lines.append("=== B. question hors périmètre, sans nom de fichier ===")
        covered = tuple(sorted(AXES.values()))
        enriched = with_structured_contract(findings)
        legacy_questions = open_questions_from(findings, index, covered)
        questions = open_questions_from(enriched, index, covered)
        mandatory = [item for item in questions if item.required_for_conclusion]
        conceptual = [item for item in mandatory if item.conceptually_uncovered]
        lines.append(f"  anciennes questions obligatoires : "
                     f"{sum(1 for i in legacy_questions if i.required_for_conclusion)}")
        lines.append(f"  nouvelles questions obligatoires : {len(mandatory)}")
        lines.append(f"  dont visant un concept           : {len(conceptual)}")
        if conceptual:
            lines.append(f"  concept visé : {conceptual[0].target_concept}")
            lines.append(f"  fichiers nommés par la question : "
                         f"{list(conceptual[0].implicated_paths) or 'aucun'}")
            if conceptual[0].implicated_paths:
                failures.append(
                    "la question nomme un fichier : la démonstration ne prouve "
                    "rien sur le cas sans nom de fichier"
                )
        else:
            failures.append("aucune question conceptuelle obligatoire reconnue")
        lines.append("")

        # ── B bis. l'adaptation choisit une action différente ────────────────
        lines.append("=== B bis. décision adaptative ===")
        plan = plan_for(repo)
        with SQLiteStore(root / "runtime.db") as store:
            store.create_mission(plan.id, plan.objective, plan.as_dict(),
                                 plan.digest, [s.id for s in plan.stages])
            controller = AdaptiveController(plan=plan, index=index,
                                            known_paths=index)
            item = StageResult(EXPLORE, "run-frozen", "succeeded", None,
                               {"execution": "finished",
                                "result": {"status": "not_verified", "why": []}},
                               5, (), enriched)
            decision = controller.after_stage(store, plan.stage(EXPLORE), item,
                                              [item], 5)
            bound = controller.adaptive_units(store)
        if decision is None:
            failures.append("aucune décision adaptative n'a été prise")
        else:
            lines.append(f"  déclencheur      : {decision.trigger}")
            lines.append(f"  baseline         : {decision.baseline_next_action}")
            lines.append(f"  action choisie   : {decision.selected_action}")
            lines.append(f"  stratégie changée: {decision.strategy_changed}")
            lines.append(f"  raison           : {decision.change_reason[:120]}")
            lines.append(f"  gain attendu     : "
                         f"{decision.expected_information_gain[:120]}")
            lines.append(f"  portée ouverte   : "
                         f"{decision.action_payload.get('scope')}")
            lines.append(f"  appels fournisseur: {decision.provider_calls}")
            if decision.trigger not in {adaptive.REQUIRED_RISK_UNCOVERED,
                                        adaptive.EVIDENCE_MISSING}:
                failures.append(f"déclencheur inattendu : {decision.trigger}")
            if decision.selected_action not in {adaptive.LAUNCH_SPECIALIST,
                                                adaptive.ACQUIRE_CONTEXT}:
                failures.append(f"action inattendue : {decision.selected_action}")
            if not decision.strategy_changed:
                failures.append("strategy_changed=false : rien n'a changé")
            if decision.selected_action == decision.baseline_next_action:
                failures.append("l'action choisie est celle du parcours figé")
            if decision.provider_calls:
                failures.append("une décision a consommé un fournisseur")
            scope = decision.action_payload.get("scope") or []
            if set(scope) & set(AXES.values()):
                failures.append("la portée adaptative recouvre un axe déjà lu")
            if not bound:
                failures.append("le créneau réservé n'a reçu aucune unité")
        lines.append("")

        # ── C. la cause finale devient une mémoire ──────────────────────────
        lines.append("=== C. promotion de la conclusion finale ===")
        probe = WorkspaceProbe(repo)
        scope_ = MemoryScope(probe.repo_id(), str(repo))
        memory = MemoryStore(root / "memory.db")
        try:
            controller = AdaptiveController(
                plan=plan, memory=memory, probe=probe, scope=scope_, index=index,
                known_paths=index,
                report_loader=lambda run_id: {"artifacts": [], "verifications": []},
                synthesis_loader=lambda run_id: dict(synthesis),
            )
            verified = StageResult(
                EXPLORE, "run-frozen", "succeeded", None,
                {"execution": "finished",
                 "result": {"status": "verified",
                            "why": ["all_required_business_verifications_passed"]}},
                5, (), enriched,
            )

            class _Outcome:
                status = "done"

            promotion = controller.promote(_Outcome(), (verified,))
            kinds = sorted({item["kind"] for item in promotion["promoted"]})
            lines.append(f"  promues          : {len(promotion['promoted'])} "
                         f"{kinds}")
            lines.append(f"  appels fournisseur: {promotion['provider_calls']}")
            diagnostic = [item for item in promotion["promoted"]
                          if item["kind"] == "successful_diagnostic"]
            if not diagnostic:
                failures.append("la conclusion finale n'a pas été promue")
            else:
                lines.append(f"  cause en mémoire : "
                             f"{diagnostic[0]['statement'][:130]}")
                if diagnostic[0]["statement"] != synthesis["conclusion"]:
                    failures.append("la mémoire ne porte pas la conclusion gelée")
            found = memory.search(
                MemoryQuery(scope=scope_, task_category="investigation",
                            keywords=("batch_bounds", "fenetre", "minute")),
                probe=probe,
            )
            lines.append(f"  retrouvée plus tard : {len(found.used)} mémoire(s) "
                         "active(s)")
            if not found.used:
                failures.append("une mission future ne retrouve pas la cause")
            if memory.provider_calls or promotion["provider_calls"]:
                failures.append("la mémoire a consommé un fournisseur")
        finally:
            memory.close()
        lines.append("")

    print("\n".join(lines))
    if failures:
        print("PREFLIGHT FAILED")
        for item in failures:
            print(f"  - {item}")
        return 1
    print("PREFLIGHT OK — aucune invocation fournisseur")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
