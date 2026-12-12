"""Le collaborateur adaptatif de Mission Mode : décider, lier, promouvoir.

Ce module est la seule couture entre le moteur de mission, la mémoire vérifiée
et le contrôleur adaptatif. Il n'exécute rien lui-même : il lit l'état déjà
persisté, fait prendre une décision déterministe, l'écrit sous son rang, et
laisse le plan de contrôle existant exécuter l'action choisie.

Aucune de ses opérations n'atteint un fournisseur. Seule l'action retenue peut
dépenser, et elle passe alors par Model Intelligence comme toute invocation.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import adaptive
from adaptive import AdaptiveDecision, Observation, decision_from_dict
from adaptive_reading import (
    compose_adaptive_brief, hypotheses_from, open_questions_from,
)
from mission import ADAPT, REPAIR, MissionPlan, MissionStage

# Un index de dépôt se lit pour décider, pas pour être archivé.
MAX_INDEXED_FILES = 2000
INDEX_SUFFIXES = frozenset({
    ".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".rb", ".java", ".kt",
    ".sql", ".sh", ".toml", ".yaml", ".yml", ".json", ".md", ".cfg", ".ini",
})
IGNORED_PARTS = frozenset({".git", "__pycache__", "node_modules", ".venv", "venv"})


def workspace_index(workspace: str | Path) -> tuple[str, ...]:
    """Fichiers réels du dépôt, bornés : la matière contre laquelle on vérifie."""
    root = Path(workspace)
    if not root.is_dir():
        return ()
    found: list[str] = []
    for path in sorted(root.rglob("*")):
        if len(found) >= MAX_INDEXED_FILES:
            break
        if not path.is_file() or path.is_symlink():
            continue
        relative = path.relative_to(root)
        if set(relative.parts) & IGNORED_PARTS:
            continue
        if path.suffix.lower() not in INDEX_SUFFIXES:
            continue
        found.append(str(relative))
    return tuple(found)


def brief_of(unit: Mapping[str, Any]) -> dict[str, Any]:
    """Relit le brief figé d'une unité sans jamais le réécrire."""
    raw = unit.get("objective")
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, Mapping):
            return dict(parsed)
    return {"specialist_id": str(unit.get("id", "")), "focus": str(raw or ""),
            "scope": []}


LIST_FIELDS = ("established", "unsupported", "ruled_out", "gaps",
               "contradictions", "evidence_lineage", "causal_assessments",
               "local_assessments", "open_questions")
FINDING_IDENTITY = {
    "established": ("finding",), "unsupported": ("finding",),
    "ruled_out": ("specialist_id", "hypothesis"),
    "gaps": ("specialist_id", "gap"),
    "contradictions": ("specialist_id", "contradiction"),
    "evidence_lineage": ("specialist_id",),
    "causal_assessments": ("specialist_id",),
    "local_assessments": ("specialist_id",),
    "open_questions": ("specialist_id", "question"),
}


def merge_findings(results: Sequence[Any]) -> dict[str, Any]:
    """Ce que toute la mission a établi, pas seulement sa dernière étape.

    Une piste réfutée à l'exploration le reste après l'adaptation : observer
    une seule étape reviendrait à oublier les preuves déjà acquises.
    """
    merged: dict[str, Any] = {field_name: [] for field_name in LIST_FIELDS}
    seen: dict[str, set[tuple[str, ...]]] = {
        field_name: set() for field_name in LIST_FIELDS
    }
    failed: set[str] = set()
    failed_required: set[str] = set()
    specialists = completed = 0
    for item in results:
        findings = item.findings or {}
        for field_name in LIST_FIELDS:
            for entry in findings.get(field_name, ()) or ():
                key = tuple(
                    str(entry.get(name, "")) for name in FINDING_IDENTITY[field_name]
                )
                if key in seen[field_name]:
                    continue
                seen[field_name].add(key)
                merged[field_name].append(dict(entry))
        coverage = findings.get("coverage", {}) or {}
        failed.update(str(name) for name in coverage.get("failed", ()) or ())
        failed_required.update(
            str(name) for name in coverage.get("failed_required", ()) or ()
        )
        specialists += int(coverage.get("specialists", 0) or 0)
        completed += int(coverage.get("completed", 0) or 0)
    merged["coverage"] = {
        "specialists": specialists, "completed": completed,
        "failed": sorted(failed), "failed_required": sorted(failed_required),
    }
    return merged


@dataclass
class AdaptiveController:
    """Décide, lie l'action au créneau réservé, puis promeut ce qui est prouvé."""

    plan: MissionPlan
    memory: Any = None
    probe: Any = None
    scope: Any = None
    index: tuple[str, ...] = ()
    report_loader: Callable[[str], Mapping[str, Any] | None] | None = None
    synthesis_loader: Callable[[str], Mapping[str, Any] | None] | None = None
    known_paths: tuple[str, ...] = ()
    promotion: Mapping[str, Any] = field(default_factory=dict)

    # ── Lecture du plan figé ────────────────────────────────────────────────

    def planned_units(self) -> tuple[Mapping[str, Any], ...]:
        units: list[Mapping[str, Any]] = []
        for stage in self.plan.stages:
            for unit in stage.specialist_units:
                brief = brief_of(unit)
                units.append({
                    "id": str(unit.get("id") or brief.get("specialist_id")),
                    "focus": brief.get("focus", ""),
                    "scope": list(brief.get("scope") or ()),
                    "required": bool(unit.get("required")),
                    "capabilities": tuple(
                        unit.get("required_capabilities") or ()
                    ),
                })
        return tuple(units)

    def covered_paths(self, store: Any) -> tuple[str, ...]:
        """Matière déjà en portée : celle du plan figé plus celle déjà adaptée."""
        covered = {
            path for unit in self.planned_units() for path in unit["scope"]
        }
        for record in store.list_adaptive_decisions(self.plan.id):
            covered.update(record.get("action_payload", {}).get("scope", ()) or ())
        return tuple(sorted(covered))

    # ── Décision ────────────────────────────────────────────────────────────

    def baseline_next_action(self, stage: MissionStage,
                             results: Sequence[Any]) -> str:
        """Ce que le plan figé ferait ensuite si personne n'adaptait rien.

        Le créneau adaptatif n'en fait pas partie : sans décision, il reste
        fermé. C'est exactement ce qui rend la comparaison honnête.
        """
        from mission import facts_from

        facts = facts_from(results)
        seen = {item.stage_id for item in results} | {stage.id}
        for item in self.plan.stages:
            if item.id in seen or item.id == ADAPT:
                continue
            if set(item.entry_facts) - facts:
                continue
            if set(item.blocking_facts) & facts:
                continue
            return item.id
        return "conclude"

    def observe(self, store: Any, stage: MissionStage, result: Any,
                results: Sequence[Any], spent: int) -> Observation:
        prior = store.list_adaptive_decisions(self.plan.id)
        covered = self.covered_paths(store)
        observed = [*results] if result in results else [*results, result]
        findings = merge_findings(observed)
        planned = self.planned_units()
        seen = {item.stage_id for item in results}
        pending = tuple(
            item.id for item in self.plan.stages
            if item.id not in seen and item.id != stage.id
        )
        pending_required = tuple(
            item.id for item in self.plan.stages
            if item.id in pending and item.required
        )
        pending_verification = any(
            item.mandatory_verification for item in self.plan.stages
            if item.id in pending
        )
        established_before = 0
        for record in prior:
            established_before = max(
                established_before,
                int(record.get("observed_state_refs", {}).get(
                    "established_findings", 0)),
            )
        launched = sum(
            1 for record in prior
            if record.get("selected_action") == adaptive.LAUNCH_SPECIALIST
        )
        hypotheses = hypotheses_from(findings, planned)
        questions = open_questions_from(findings, self.index, covered)
        return Observation(
            mission_id=self.plan.id, stage_id=stage.id, run_id=result.run_id,
            verdict=result.verdict, cause=result.cause,
            hypotheses=hypotheses, open_questions=questions, findings=findings,
            covered_paths=covered, pending_stages=pending,
            pending_verification=pending_verification,
            repair_available=(
                REPAIR in pending
                and result.cause in {"verification_failed", "evidence_insufficient"}
            ),
            budget_remaining=self.plan.budget.total_invocations - spent,
            verification_reserve=self.plan.budget.verification_reserve,
            adaptive_specialists_launched=launched,
            attempted_actions=tuple(
                str(record.get("selected_action")) for record in prior
            ),
            established_count=len(findings.get("established", ()) or ()),
            established_before=established_before,
            memory_used=len(self.promotion.get("memory_used", ()) or ()),
            memory_queried=bool(self.promotion.get("memory_queried")),
            permissions=tuple(self.plan.permissions),
            pending_required=bool(pending_required),
            baseline_next_action=self.baseline_next_action(stage, observed),
            uncovered_material=tuple(
                item for item in self.index if item not in set(covered)
            ),
        )

    def observation_point(self, stage: MissionStage) -> int:
        order = [item.id for item in self.plan.stages]
        return order.index(stage.id) if stage.id in order else len(order)

    def after_stage(self, store: Any, stage: MissionStage, result: Any,
                    results: Sequence[Any], spent: int) -> AdaptiveDecision | None:
        """Prend, borne et persiste une décision. Rejouable à l'identique."""
        if not self.plan.adaptive.enabled:
            return None
        # Le rang d'une décision est le point d'observation lui-même, pas un
        # compteur d'exécution : réobserver la même étape après un crash relit
        # la décision déjà prise au lieu d'en ouvrir une seconde.
        sequence = self.observation_point(stage)
        existing = store.get_adaptive_decision(self.plan.id, sequence)
        if existing is not None:
            return decision_from_dict(existing)
        observation = self.observe(store, stage, result, results, spent)
        decision = adaptive.decide(
            observation, self.plan.adaptive, sequence=sequence
        )
        if decision is None:
            return None
        if decision.selected_action == adaptive.LAUNCH_SPECIALIST:
            decision = self._bind_specialist(store, decision, observation)
        elif decision.selected_action == adaptive.QUERY_MEMORY:
            decision = replace(decision, action_payload=self._query_memory(observation))
        elif decision.selected_action == adaptive.ACQUIRE_CONTEXT:
            decision = replace(decision, action_payload=self._acquire(observation))
        stored = store.record_adaptive_decision(
            self.plan.id, sequence, decision.trigger, decision.selected_action,
            decision.as_dict(), run_id=decision.run_id,
        )
        return decision_from_dict(stored)

    def _bind_specialist(self, store: Any, decision: AdaptiveDecision,
                         observation: Observation) -> AdaptiveDecision:
        """Traduit la question ouverte en une unité validée par le runtime."""
        from swarm import (
            READONLY_CAPABILITIES, SwarmError, units_from, validate_briefs,
        )

        composed = compose_adaptive_brief(
            observation, parent_objective=self.plan.objective,
            covered=self.covered_paths(store),
        )
        if composed is None:
            return replace(
                decision, selected_action=adaptive.STOP,
                rationale=(
                    f"{decision.trigger}: no open question names material that a "
                    "pre-authorized readonly specialist could still read"
                ),
                excluded_actions=(*decision.excluded_actions, {
                    "action": adaptive.LAUNCH_SPECIALIST,
                    "why": "no distinct uncovered scope could be composed",
                }),
            )
        brief = composed["brief"]
        # L'autorité du spécialiste adaptatif est bornée par celle que le plan
        # figé avait déjà accordée à ses propres spécialistes : `validate_briefs`
        # la vérifie, et elle ne peut jamais dépasser la lecture seule.
        granted = {
            capability for unit in self.planned_units()
            for capability in unit["capabilities"]
        } or set(READONLY_CAPABILITIES)
        if self.memory is not None and self.plan.adaptive.memory_enabled:
            brief = replace(brief, historical_evidence=tuple(
                dict(item) for item in self.promotion.get("memory_used", ())
            ))
        try:
            validated = validate_briefs(
                [brief],
                parent_permissions=sorted(set(self.plan.permissions) | granted),
                parent_objective=self.plan.objective, workspace=self.plan.workspace,
                min_specialists=1, max_specialists=1,
            )
        except SwarmError as error:
            return replace(
                decision, selected_action=adaptive.STOP,
                rationale=f"{decision.trigger}: {error}",
                excluded_actions=(*decision.excluded_actions, {
                    "action": adaptive.LAUNCH_SPECIALIST, "why": str(error),
                }),
            )
        units = units_from(validated, parent_objective=self.plan.objective)
        return replace(decision, action_payload={
            "units": units, "question": composed["question"],
            "scope": list(composed["scope"]),
            "specialist_id": brief.specialist_id,
        })

    def _query_memory(self, observation: Observation) -> dict[str, Any]:
        """Reconsulte la mémoire avec les termes de l'observation. Zéro invocation."""
        if self.memory is None or self.scope is None:
            return {"memory": {"queries": 0,
                               "why": "no local memory is attached to this mission"}}
        from memory import MemoryQuery, terms_of

        keywords: set[str] = set()
        paths: set[str] = set()
        for question in observation.open_questions:
            keywords.update(terms_of(question.statement))
            paths.update(question.implicated_paths)
        lookup = self.consult(MemoryQuery(
            scope=self.scope, task_category=self.plan.task_type,
            components=tuple(item.hypothesis_id for item in observation.hypotheses),
            paths=tuple(sorted(paths)), keywords=tuple(sorted(keywords)),
        ))
        return {"memory": {
            "queries": 1,
            "used": [item.as_dict() for item in lookup.used],
            "considered": [item.as_dict() for item in lookup.considered],
        }}

    def _acquire(self, observation: Observation) -> dict[str, Any]:
        """Rassemble la matière locale déjà autorisée que la question désigne.

        Aucune permission nouvelle, aucune invocation : c'est une lecture du
        workspace que la mission tient déjà le droit de lire.
        """
        root = Path(self.plan.workspace)
        acquired = []
        for question in observation.open_questions:
            for relative in question.implicated_paths:
                target = root / relative
                if not target.is_file():
                    continue
                acquired.append({
                    "path": relative,
                    "lines": len(target.read_text(encoding="utf-8",
                                                  errors="replace").splitlines()),
                    "for_question": question.question_id,
                })
        return {"acquired_context": acquired}

    def adaptive_units(self, store: Any) -> list[Mapping[str, Any]]:
        """Unités liées au créneau réservé par une décision déjà prise."""
        for record in reversed(store.list_adaptive_decisions(self.plan.id)):
            if record.get("selected_action") != adaptive.LAUNCH_SPECIALIST:
                continue
            units = record.get("action_payload", {}).get("units") or []
            return [dict(item) for item in units]
        return []

    # ── Mémoire ─────────────────────────────────────────────────────────────

    def consult(self, query: Any) -> Any:
        """Consultation locale, zéro invocation, trace persistée."""
        if self.memory is None:
            return None
        lookup = self.memory.search(query, probe=self.probe, mission_id=self.plan.id)
        self.promotion = {
            **self.promotion,
            "memory_queried": True,
            "memory_used": tuple(item.as_dict() for item in lookup.used),
            "memory_considered": tuple(
                item.as_dict() for item in lookup.considered
            ),
            "memory_rejected": tuple(dict(item) for item in lookup.rejected),
        }
        return lookup

    def promote(self, outcome: Any, results: Sequence[Any]) -> dict[str, Any]:
        """Promotion déterministe en fin de mission. Aucune invocation possible."""
        if self.memory is None or self.scope is None:
            return {"promoted": [], "rejected": [], "provider_calls": 0}
        from memory_promotion import MissionEvidence, StageEvidence, eligible_entries

        stages: list[StageEvidence] = []
        for item in results:
            try:
                stage = self.plan.stage(item.stage_id)
            except Exception:
                continue
            report = (
                self.report_loader(item.run_id)
                if self.report_loader and item.run_id else None
            ) or {}
            synthesis = (
                self.synthesis_loader(item.run_id)
                if self.synthesis_loader and item.run_id else None
            ) or {}
            stages.append(StageEvidence(
                stage_id=item.stage_id, verdict=item.verdict, run_id=item.run_id,
                cause=item.cause, methodology=stage.methodology,
                mandatory_verification=stage.mandatory_verification,
                conclusion=dict(item.conclusion or {}),
                findings=dict(item.findings or {}),
                artifacts=tuple(report.get("artifacts", ()) or ()),
                verifications=tuple(report.get("verifications", ()) or ()),
                synthesis=_authoritative_synthesis(synthesis, report, item),
            ))
        evidence = MissionEvidence(
            mission_id=self.plan.id, objective=self.plan.objective,
            task_type=self.plan.task_type, scope=self.scope,
            base_commit=self.plan.base_commit, state=_state_of(outcome),
            stages=tuple(stages), known_paths=self.known_paths or self.index,
        )
        promotion = eligible_entries(evidence)
        self.memory.promote(promotion.entries)
        # Ce que la mission a laissé en mémoire, pas seulement ce qu'elle vient
        # d'écrire : une reprise ne doit pas effacer la trace d'une promotion
        # déjà faite.
        written = self.memory.promoted_for(self.plan.id)
        return {
            "promoted": [item.as_dict() for item in written],
            "eligible": [item.as_dict() for item in promotion.entries],
            "rejected": [dict(item) for item in promotion.rejected],
            "provider_calls": 0,
        }


def _authoritative_synthesis(synthesis: Mapping[str, Any],
                             report: Mapping[str, Any],
                             result: Any) -> dict[str, Any]:
    """Confronte la conclusion finale aux faits déjà persistés du run.

    Le chargeur rapporte ce que la synthèse a écrit ; l'autorité, elle, se lit
    ailleurs : verdict de la vérification indépendante, statut de résultat du
    run, et fraîcheur de l'artefact qui la porte.
    """
    if not synthesis:
        return {}
    conclusion = dict(result.conclusion or {})
    verified = (conclusion.get("result") or {}).get("status") == "verified"
    artifacts = {item.get("id"): item for item in report.get("artifacts", ()) or ()}
    fresh = all(
        not (artifacts.get(identifier, {}).get("stale"))
        for identifier in synthesis.get("artifact_ids", ()) or ()
    )
    return {
        **dict(synthesis),
        "verified": bool(
            verified and fresh and synthesis.get("verifier_verdict") == "passed"
        ),
    }


def _state_of(outcome: Any) -> str:
    status = getattr(outcome, "status", None) or ""
    return {"done": "done", "blocked": "blocked",
            "needs_approval": "needs_approval"}.get(str(status), str(status))
