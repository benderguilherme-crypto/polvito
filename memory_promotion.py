"""Promotion en mémoire : ce qui est déjà prouvé, et rien d'autre.

Aucune mission ne déclenche un agent de résumé. La promotion lit des faits
déjà structurés — constatations appuyées par une preuve, hypothèses écartées
avec preuve, vérifications réellement passées — et refuse tout le reste :
opinion, suggestion, hypothèse ouverte, review non autoritative, artefact
périmé, run bloqué avant sa preuve, panne de fournisseur.

Tout est pur et déterministe : aucune décision ici ne peut consommer une
invocation.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from memory import (
    KNOWN_REGRESSION, PATH_MODIFIED_SINCE, REFUTED_HYPOTHESIS,
    SUCCESSFUL_DIAGNOSTIC, USEFUL_EXPERIMENT, VERIFICATION_PATTERN,
    VERIFIED_FINDING, MemoryEntry, MemoryScope,
)

SUCCEEDED = "succeeded"
PENDING_APPROVAL = "pending_approval"
# Une étape qui attend une décision humaine a déjà passé ses vérifications :
# ce qu'elle a prouvé reste prouvé.
AUTHORITATIVE_VERDICTS = frozenset({SUCCEEDED, PENDING_APPROVAL})

PATH_PATTERN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]*\.[A-Za-z0-9]{1,6}")

# Motifs de refus. Ils sortent dans `inspect` : un refus de promotion
# s'explique, il ne se devine pas.
NO_EVIDENCE = "no evidence supports this statement"
OPEN_QUESTION = "an open question is not established knowledge"
UNRESOLVED = "a contradiction that nobody resolved is not established knowledge"
STAGE_NOT_PROVEN = "the stage never reached a verified terminal state"
STALE_LINEAGE = "the authoritative artifact of this stage is stale"
PROVIDER_FAILURE = "a provider failure says nothing about the engineering subject"
NOT_VERIFIED = "the stage contract required a verification that did not pass"
CONCLUSION_NOT_VERIFIED = (
    "the final conclusion was not accepted by an independent verification"
)
CONCLUSION_CONTESTED = (
    "a blocking contradiction on the final conclusion is still unresolved"
)
CONCLUSION_NO_EVIDENCE = "the final conclusion cites no authoritative evidence"
LOCAL_ONLY_REFUTATION = (
    "a specialist ruled this out within its own scope; no authoritative "
    "synthesis refuted it globally, so it is not established knowledge"
)
NO_GLOBAL_CAUSE = (
    "local findings say what was observed, not what caused the symptom; no "
    "authoritative synthesis established a cause for this mission"
)
CAUSE_NOT_ESTABLISHED = (
    "the authoritative synthesis established no cause: no global hypothesis is "
    "supported by evidence, so this conclusion is not a successful diagnostic"
)
COMPETING_SUPPORTED_CAUSES = (
    "more than one cause is declared supported and the synthesis did not "
    "reconcile them, so no single diagnosis is established"
)
COMPETING_PLAUSIBLE_CAUSES = (
    "two or more causes are still plausible and none is established, so this "
    "conclusion is not a successful diagnostic"
)

# Statut causal d'une conclusion, lu dans le contrat structuré. Trois valeurs
# seulement, et `unknown` dit honnêtement qu'il n'y a pas de signal à lire —
# c'est le cas d'une synthèse écrite avant que le contrat ne le demande.
CAUSE_ESTABLISHED = "established"
CAUSE_UNRESOLVED = "unresolved"
CAUSE_UNKNOWN = "unknown"
# Statuts d'hypothèse globale, tels que la synthèse les écrit. Préfixés : le
# module utilise déjà `UNRESOLVED` pour un motif de refus, et deux constantes de
# même nom auraient fait disparaître ce motif sans bruit.
STATUS_SUPPORTED = "supported"
STATUS_UNRESOLVED = "unresolved"


def causal_status(synthesis: Mapping[str, Any]) -> tuple[str, str | None]:
    """Une cause a-t-elle été établie ? Lu dans les statuts, jamais dans la prose.

    Le signal est `global_hypotheses`, que la synthèse produit depuis le contrat
    épistémique : une hypothèse `supported` appuyée par des preuves est une cause
    établie. Chercher « cause non établie » dans une phrase serait fragile et
    dépendrait de la langue ; le statut structuré, lui, est déjà là.

    Une synthèse qui ne porte aucun `global_hypotheses` ne permet pas de
    trancher : elle rend `unknown`, et l'appelant garde alors le comportement
    qu'il avait avant ce signal. Une absence de donnée n'est pas une réponse.
    """
    raw = (synthesis or {}).get("global_hypotheses")
    if not isinstance(raw, (list, tuple)) or not raw:
        return CAUSE_UNKNOWN, None
    supported = 0
    unresolved = 0
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        status = str(item.get("status", "")).strip().lower()
        if status == STATUS_SUPPORTED:
            # Soutenir sans la moindre référence n'établit rien : la règle est
            # la même que pour toute autre mémoire vérifiée.
            if item.get("evidence_for"):
                supported += 1
        elif status == STATUS_UNRESOLVED:
            unresolved += 1
    if supported == 1:
        return CAUSE_ESTABLISHED, None
    if supported > 1:
        # Deux mécanismes déclarés chacun comme la cause, sans que la synthèse
        # les réconcilie : ce n'est pas un diagnostic, c'est une ambiguïté.
        return CAUSE_UNRESOLVED, COMPETING_SUPPORTED_CAUSES
    return CAUSE_UNRESOLVED, (
        COMPETING_PLAUSIBLE_CAUSES if unresolved > 1 else CAUSE_NOT_ESTABLISHED
    )


def extract_paths(texts: Sequence[str],
                  known_paths: Sequence[str] = ()) -> tuple[str, ...]:
    """Chemins réellement nommés par une preuve, confrontés au dépôt si possible."""
    known = {str(item) for item in known_paths}
    found: set[str] = set()
    for text in texts:
        for candidate in PATH_PATTERN.findall(str(text)):
            cleaned = candidate.rstrip(".,;:")
            if known and cleaned not in known:
                # Un chemin qui n'existe pas dans le dépôt n'est pas une preuve.
                match = next((item for item in known if item.endswith("/" + cleaned)
                              or item == cleaned), None)
                if match is None:
                    continue
                cleaned = match
            found.add(cleaned)
    return tuple(sorted(found))


@dataclass(frozen=True)
class StageEvidence:
    """Ce qu'une étape a laissé derrière elle, lu depuis le persisté."""

    stage_id: str
    verdict: str
    run_id: str | None = None
    cause: str | None = None
    methodology: str = ""
    mandatory_verification: bool = False
    conclusion: Mapping[str, Any] = field(default_factory=dict)
    findings: Mapping[str, Any] = field(default_factory=dict)
    artifacts: tuple[Mapping[str, Any], ...] = ()
    verifications: tuple[Mapping[str, Any], ...] = ()
    errors: tuple[str, ...] = ()
    # Conclusion finale de l'étape, telle que la synthèse l'a gelée et que la
    # vérification indépendante l'a acceptée.
    synthesis: Mapping[str, Any] = field(default_factory=dict)

    @property
    def proven(self) -> tuple[bool, str | None]:
        """Une étape fait autorité ou elle ne fait rien ; la raison est nommée."""
        if self.verdict not in AUTHORITATIVE_VERDICTS:
            return False, STAGE_NOT_PROVEN
        if self.conclusion.get("execution") != "finished":
            return False, STAGE_NOT_PROVEN
        if any(item.get("stale") and item.get("authoritative")
               for item in self.artifacts):
            return False, STALE_LINEAGE
        if self.errors:
            return False, PROVIDER_FAILURE
        if self.mandatory_verification and (
            (self.conclusion.get("result") or {}).get("status") != "verified"
        ):
            return False, NOT_VERIFIED
        return True, None


@dataclass(frozen=True)
class MissionEvidence:
    """Tout ce qu'une mission a persisté, rassemblé pour la seule promotion."""

    mission_id: str
    objective: str
    task_type: str
    scope: MemoryScope
    base_commit: str
    state: str
    stages: tuple[StageEvidence, ...] = ()
    known_paths: tuple[str, ...] = ()
    experiments: tuple[Mapping[str, Any], ...] = ()


@dataclass(frozen=True)
class PromotionOutcome:
    """Ce qui est promu, ce qui ne l'est pas, et pourquoi. Zéro fournisseur."""

    entries: tuple[MemoryEntry, ...] = ()
    rejected: tuple[Mapping[str, Any], ...] = ()
    provider_calls: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "promoted": [item.as_dict() for item in self.entries],
            "rejected": [dict(item) for item in self.rejected],
            "provider_calls": self.provider_calls,
        }


def _entry(evidence: MissionEvidence, stage: StageEvidence, *, kind: str,
           statement: str, refs: Sequence[str], components: Sequence[str],
           paths: Sequence[str], extra_tags: Mapping[str, Any] | None = None,
           artifacts: Sequence[str] = ()) -> MemoryEntry:
    tags = {
        "components": sorted({str(item) for item in components if item}),
        "paths": list(paths),
        "symbols": [],
        "task_category": evidence.task_type,
        "methodology": stage.methodology,
        "stage_id": stage.stage_id,
        **dict(extra_tags or {}),
    }
    conditions = tuple(
        {"type": PATH_MODIFIED_SINCE, "path": path} for path in paths
    )
    return MemoryEntry(
        kind=kind, statement=statement.strip(), scope=evidence.scope,
        evidence_refs=tuple(dict.fromkeys(str(item) for item in refs if item)),
        source_run_id=stage.run_id, source_mission_id=evidence.mission_id,
        source_artifact_ids=tuple(artifacts), source_commit=evidence.base_commit,
        invalidation_conditions=conditions, tags=tags,
    )


def globally_refuted(stage: StageEvidence) -> frozenset[str]:
    """Hypothèses que la synthèse a réfutées, et seulement si elle fait autorité.

    Une piste écartée par un spécialiste l'est dans sa propre matière. Dire
    qu'elle n'explique pas le symptôme est une décision globale : elle ne
    devient mémoire que portée par une synthèse vérifiée.
    """
    synthesis = stage.synthesis or {}
    if synthesis.get("verified") is not True:
        return frozenset()
    return frozenset(
        _normalize_statement(item.get("hypothesis"))
        for item in synthesis.get("global_hypotheses", ()) or ()
        if isinstance(item, Mapping)
        and str(item.get("status", "")).strip().lower() == "refuted"
        and _normalize_statement(item.get("hypothesis"))
    )


def _normalize_statement(value: Any) -> str:
    return " ".join(str(value or "").lower().split())


def _findings_entries(evidence: MissionEvidence, stage: StageEvidence,
                      rejected: list[dict[str, Any]]) -> list[MemoryEntry]:
    entries: list[MemoryEntry] = []
    findings = stage.findings or {}
    refuted_globally = globally_refuted(stage)
    for item in findings.get("established", ()) or ():
        refs = [str(ref) for ref in item.get("evidence", ()) or ()]
        if not refs:
            rejected.append({"statement": item.get("finding"), "why": NO_EVIDENCE})
            continue
        entries.append(_entry(
            evidence, stage, kind=VERIFIED_FINDING,
            statement=str(item.get("finding", "")),
            refs=[*refs, *( [stage.run_id] if stage.run_id else [] )],
            components=item.get("specialists", ()) or (),
            paths=extract_paths(refs, evidence.known_paths),
        ))
    for item in findings.get("unsupported", ()) or ():
        rejected.append({"statement": item.get("finding"), "why": NO_EVIDENCE})
    for item in findings.get("ruled_out", ()) or ():
        refs = [str(ref) for ref in item.get("evidence", ()) or ()]
        if not refs:
            rejected.append({"statement": item.get("hypothesis"), "why": NO_EVIDENCE})
            continue
        if _normalize_statement(item.get("hypothesis")) not in refuted_globally:
            # Réfutation locale seulement : elle reste lisible dans le rapport
            # du run, elle ne devient pas une connaissance sur ce dépôt.
            rejected.append({"statement": item.get("hypothesis"),
                             "why": LOCAL_ONLY_REFUTATION})
            continue
        entries.append(_entry(
            evidence, stage, kind=REFUTED_HYPOTHESIS,
            statement=str(item.get("hypothesis", "")),
            refs=[*refs, *( [stage.run_id] if stage.run_id else [] )],
            components=[item.get("specialist_id")],
            paths=extract_paths(refs, evidence.known_paths),
        ))
    for item in findings.get("gaps", ()) or ():
        rejected.append({"statement": item.get("gap"), "why": OPEN_QUESTION})
    for item in findings.get("contradictions", ()) or ():
        rejected.append({"statement": item.get("contradiction"), "why": UNRESOLVED})
    return entries


def _verification_entries(evidence: MissionEvidence,
                          stage: StageEvidence) -> list[MemoryEntry]:
    entries: list[MemoryEntry] = []
    for item in stage.verifications:
        if item.get("kind") != "command" or item.get("verdict") != "passed":
            continue
        if item.get("applicable") is not True:
            continue
        check = str(item.get("check") or item.get("recipe_id") or "")
        if not check:
            continue
        identifier = str(item.get("id") or check)
        if "reproduce" in {item.get("phase"), check}:
            entries.append(_entry(
                evidence, stage, kind=KNOWN_REGRESSION,
                statement=(
                    f"the failure investigated by this mission is reproducible "
                    f"with the protected check {check}"
                ),
                refs=[identifier], components=(), paths=(),
                extra_tags={"check": check},
            ))
            continue
        if not item.get("required"):
            continue
        entries.append(_entry(
            evidence, stage, kind=VERIFICATION_PATTERN,
            statement=(
                f"the check {check} runs on this repository and passes on a "
                f"change verified by {stage.methodology or 'this methodology'}"
            ),
            refs=[identifier], components=(), paths=(),
            extra_tags={"check": check},
        ))
    return entries


def _conclusion_entries(evidence: MissionEvidence, stage: StageEvidence,
                        rejected: list[dict[str, Any]]) -> list[MemoryEntry]:
    """Promeut la cause finale, et seulement si elle fait autorité.

    Une synthèse n'est pas promue parce qu'elle est dernière : elle doit avoir
    été acceptée par la vérification indépendante, citer des preuves, et ne
    laisser aucune contradiction bloquante ouverte — les mêmes exigences que
    toute mémoire vérifiée.

    Et elle doit avoir établi quelque chose. Une conclusion autoritative qui dit
    honnêtement « la cause n'est pas établie » remplissait toutes les conditions
    de forme et devenait un `successful_diagnostic` : le mot « successful »
    portait alors sur le fait d'avoir conclu, pas sur le fait d'avoir trouvé.
    Les faits que cette conclusion établit, eux, restent promus : ne pas trouver
    la cause n'efface pas ce qu'on a vérifié en route.
    """
    synthesis = stage.synthesis or {}
    statement = str(synthesis.get("conclusion", "")).strip()
    if not statement:
        return []
    if synthesis.get("verified") is not True:
        rejected.append({"statement": statement, "why": CONCLUSION_NOT_VERIFIED})
        return []
    if synthesis.get("contested"):
        rejected.append({"statement": statement, "why": CONCLUSION_CONTESTED})
        return []
    refs = [str(item) for item in synthesis.get("evidence_refs", ()) or ()]
    if not refs:
        rejected.append({"statement": statement, "why": CONCLUSION_NO_EVIDENCE})
        return []
    artifacts = tuple(str(item)
                      for item in synthesis.get("artifact_ids", ()) or ())
    components = sorted({
        str(item) for item in synthesis.get("components", ()) or ()
    })
    paths = extract_paths([statement, *refs], evidence.known_paths)
    status, why = causal_status(synthesis)
    entries: list[MemoryEntry] = []
    if status == CAUSE_UNRESOLVED:
        rejected.append({"statement": statement, "why": why})
    else:
        entries.append(_entry(
            evidence, stage, kind=SUCCESSFUL_DIAGNOSTIC, statement=statement,
            refs=[*refs, *([stage.run_id] if stage.run_id else [])],
            components=components, paths=paths, artifacts=artifacts,
            extra_tags={"mechanism": str(synthesis.get("mechanism", "")).strip()
                        or statement, "source": "final_conclusion",
                        "causal_status": status},
        ))
    for fact in synthesis.get("established_facts", ()) or ():
        text = str(fact).strip()
        if not text:
            continue
        entries.append(_entry(
            evidence, stage, kind=VERIFIED_FINDING, statement=text,
            refs=[*refs, *([stage.run_id] if stage.run_id else [])],
            components=components,
            paths=extract_paths([text, *refs], evidence.known_paths),
            artifacts=artifacts, extra_tags={"source": "final_conclusion"},
        ))
    return entries


def _experiment_entries(evidence: MissionEvidence) -> list[MemoryEntry]:
    entries: list[MemoryEntry] = []
    for item in evidence.experiments:
        refs = [str(ref) for ref in item.get("evidence_refs", ()) or ()]
        if not refs or not item.get("outcome"):
            continue
        stage = StageEvidence(
            stage_id=str(item.get("stage_id", "adapt")), verdict=SUCCEEDED,
            run_id=item.get("run_id"), methodology=str(item.get("methodology", "")),
        )
        entries.append(_entry(
            evidence, stage, kind=USEFUL_EXPERIMENT,
            statement=(
                f"{item.get('question')} → {item.get('outcome')}"
            ),
            refs=refs, components=item.get("components", ()) or (),
            paths=extract_paths(refs, evidence.known_paths),
        ))
    return entries


def eligible_entries(evidence: MissionEvidence) -> PromotionOutcome:
    """Traduit le persisté en mémoires promouvables. Aucune invocation possible."""
    entries: list[MemoryEntry] = []
    rejected: list[dict[str, Any]] = []
    proven_stages: list[StageEvidence] = []
    # Une conclusion déjà examinée a son propre motif de refus, plus précis que
    # le motif général de la mission : le répéter n'apprendrait rien.
    conclusion_examined = False
    for stage in evidence.stages:
        proven, why = stage.proven
        if not proven:
            rejected.append({"stage_id": stage.stage_id, "why": why})
            continue
        proven_stages.append(stage)
        conclusion_examined = conclusion_examined or bool(
            str((stage.synthesis or {}).get("conclusion", "")).strip()
        )
        entries.extend(_findings_entries(evidence, stage, rejected))
        entries.extend(_verification_entries(evidence, stage))
        entries.extend(_conclusion_entries(evidence, stage, rejected))
    entries.extend(_experiment_entries(evidence))

    established = [item for item in entries if item.kind == VERIFIED_FINDING]
    # Un diagnostic tiré de la conclusion finale dit ce qui a été trouvé ;
    # la formule générique ne dirait que « quelque chose a été trouvé ».
    if any(item.kind == SUCCESSFUL_DIAGNOSTIC for item in entries):
        return PromotionOutcome(tuple(entries), tuple(rejected))
    # Une mission terminée avec des constatations locales prouvées n'a pas pour
    # autant établi une cause. Le diagnostic générique le prétendait — « la
    # cause a été établie sur ces axes » — sans qu'aucune décision globale ne
    # l'ait dit. Il n'est plus écrit : ce qui a été observé reste promu comme
    # observation, et le refus nomme ce qui manquait.
    if (
        evidence.state == "done" and established and proven_stages
        and not conclusion_examined
    ):
        rejected.append({
            "statement": (
                f"{evidence.task_type} led by "
                f"{proven_stages[-1].methodology or 'this methodology'}"
            ),
            "why": NO_GLOBAL_CAUSE,
        })
    return PromotionOutcome(tuple(entries), tuple(rejected))
