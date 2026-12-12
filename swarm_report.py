"""Ce que les spécialistes ont réellement apporté, calculé et non raconté.

Qui a trouvé quoi seul, qui a relu la même chose qu'un autre, qui se contredit
et ce qui manque encore : ce sont des faits sur les sorties gelées. Les faire
établir par un modèle reviendrait à lui demander d'arbitrer sa propre équipe.

Une règle porte tout le reste : une constatation appuyée par une preuve pèse
plus qu'une constatation répétée par plusieurs spécialistes sans preuve.

Ce module reste strictement local. Il rend trois blocs distincts — faits
locaux, évaluations locales, questions ouvertes — et n'en dérive jamais un
quatrième. Un spécialiste qui a trouvé quelque chose n'a pas pour autant
expliqué le symptôme, et une question qu'il n'a pas pu fermer n'est pas
facultative pour autant : ces deux décisions-là sont globales, elles
appartiennent à la synthèse, qui voit tous les axes.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence


# Deux spécialistes se recouvrent quand leurs preuves visent majoritairement la
# même matière. Le seuil est déclaré, pas deviné au cas par cas.
OVERLAP_THRESHOLD = 0.6

ESTABLISHED = "established"
UNSUPPORTED = "unsupported"

# Lectures locales reconnues. La liste est fermée : une lecture qu'on ne sait
# pas interpréter n'en est pas une, et ne décide donc de rien.
SUPPORTS = "supports"
CONTRADICTS = "contradicts"
INSUFFICIENT = "insufficient_evidence"
RELATIONS = frozenset({SUPPORTS, CONTRADICTS, INSUFFICIENT})

OBSERVED_TRUE = "true"
OBSERVED_FALSE = "false"
OBSERVED_UNKNOWN = "unknown"
OBSERVATIONS = frozenset({OBSERVED_TRUE, OBSERVED_FALSE, OBSERVED_UNKNOWN})

# Sorties gelées écrites avant ce contrat : leur verdict causal se relit comme
# la lecture locale qu'il était en réalité, jamais comme un statut global.
LEGACY_RELATIONS = {
    "supported": SUPPORTS, "refuted": CONTRADICTS, "unresolved": INSUFFICIENT,
}

# Version du rapport mécanique. Elle sort dans les read models : un rapport
# ancien reste lisible, et se distingue d'un rapport écrit sous ce contrat.
REPORT_VERSION = "potato.swarm_report.v2"


def _normalize(text: str) -> str:
    stripped = unicodedata.normalize("NFKD", str(text).lower().strip())
    return " ".join(
        "".join(character for character in stripped if not unicodedata.combining(character))
    .split())


@dataclass(frozen=True)
class SpecialistOutput:
    """Sortie gelée d'un spécialiste, telle qu'elle a été persistée."""

    specialist_id: str
    status: str
    required: bool
    profile_id: str | None = None
    findings: tuple[str, ...] = ()
    evidence: tuple[str, ...] = ()
    contradictions: tuple[str, ...] = ()
    unknowns: tuple[str, ...] = ()
    ruled_out: tuple[str, ...] = ()
    remaining_gap: str | None = None
    error_code: str | None = None
    # Deux sorties distinctes : ce que le spécialiste a appris dans sa matière,
    # et ce que ses preuves font au lien entre SON mécanisme et le symptôme.
    # Aucune des deux ne dit qui est la cause de l'investigation.
    local_assessment: Mapping[str, Any] | None = None
    scope_exhausted: bool | None = None
    open_questions: tuple[Mapping[str, Any], ...] = ()

    @property
    def completed(self) -> bool:
        return self.status == "completed"

    @classmethod
    def from_payload(cls, specialist_id: str, status: str, required: bool,
                     payload: Mapping[str, Any] | None, *,
                     profile_id: str | None = None,
                     error_code: str | None = None) -> "SpecialistOutput":
        data = payload if isinstance(payload, Mapping) else {}

        def texts(*keys):
            # Une méthodologie nomme ses constatations `findings`, une autre
            # `facts` : le réducteur lit les deux plutôt que d'en imposer une.
            for key in keys:
                value = data.get(key)
                if isinstance(value, (list, tuple)) and value:
                    return tuple(str(item) for item in value)
            return ()

        gap = data.get("remaining_gap")
        raw_questions = data.get("open_questions")
        questions = tuple(
            dict(item) for item in raw_questions
            if isinstance(item, Mapping) and str(item.get("question", "")).strip()
        ) if isinstance(raw_questions, (list, tuple)) else ()
        # Une sortie gelée écrite avant ce contrat porte `causal_assessment` :
        # elle est relue comme ce qu'elle était réellement, une lecture locale.
        assessment = data.get("local_assessment")
        if not isinstance(assessment, Mapping):
            assessment = data.get("causal_assessment")
        exhausted = data.get("scope_exhausted")
        return cls(
            specialist_id=specialist_id, status=status, required=required,
            profile_id=profile_id, findings=texts("findings", "facts"),
            evidence=texts("evidence"), contradictions=texts("contradictions"),
            unknowns=texts("unknowns"), ruled_out=texts("ruled_out"),
            remaining_gap=str(gap) if isinstance(gap, str) and gap.strip() else None,
            error_code=error_code,
            local_assessment=dict(assessment) if isinstance(assessment, Mapping)
            else None,
            scope_exhausted=bool(exhausted) if isinstance(exhausted, bool) else None,
            open_questions=questions,
        )


@dataclass(frozen=True)
class SwarmReport:
    """Lecture mécanique des apports, avant toute synthèse par un modèle."""

    established: tuple[Mapping[str, Any], ...] = ()
    unsupported: tuple[Mapping[str, Any], ...] = ()
    unique_contributions: tuple[Mapping[str, Any], ...] = ()
    overlap: tuple[Mapping[str, Any], ...] = ()
    contradictions: tuple[Mapping[str, Any], ...] = ()
    gaps: tuple[Mapping[str, Any], ...] = ()
    evidence_lineage: tuple[Mapping[str, Any], ...] = ()
    coverage: Mapping[str, Any] = field(default_factory=dict)
    # Lectures locales déclarées, et questions ouvertes visant un concept.
    # Ni l'une ni l'autre ne porte de décision globale : aucun champ de ce
    # rapport ne dit qu'une hypothèse est soutenue ou qu'une question est
    # obligatoire pour la conclusion.
    local_assessments: tuple[Mapping[str, Any], ...] = ()
    open_questions: tuple[Mapping[str, Any], ...] = ()
    # Une piste explicitement écartée avec preuve est un résultat, pas un vide :
    # elle rétrécit l'espace des hypothèses et doit rester lisible comme telle.
    ruled_out: tuple[Mapping[str, Any], ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "report_version": REPORT_VERSION,
            "established": [dict(item) for item in self.established],
            "unsupported": [dict(item) for item in self.unsupported],
            "unique_contributions": [dict(item) for item in self.unique_contributions],
            "overlap": [dict(item) for item in self.overlap],
            "contradictions": [dict(item) for item in self.contradictions],
            "gaps": [dict(item) for item in self.gaps],
            "evidence_lineage": [dict(item) for item in self.evidence_lineage],
            "coverage": dict(self.coverage),
            "ruled_out": [dict(item) for item in self.ruled_out],
            "local_assessments": [dict(item) for item in self.local_assessments],
            "open_questions": [dict(item) for item in self.open_questions],
        }


def reduce_outputs(outputs: Sequence[SpecialistOutput]) -> SwarmReport:
    """Réduit les sorties gelées en faits vérifiables sur l'exploration."""
    completed = [item for item in outputs if item.completed]

    by_finding: dict[str, dict[str, Any]] = {}
    for output in completed:
        for finding in output.findings:
            key = _normalize(finding)
            if not key:
                continue
            entry = by_finding.setdefault(
                key, {"finding": finding, "specialists": [], "evidence": []}
            )
            entry["specialists"].append(output.specialist_id)
            entry["evidence"].extend(output.evidence)

    established: list[dict[str, Any]] = []
    unsupported: list[dict[str, Any]] = []
    for entry in sorted(by_finding.values(), key=lambda item: item["finding"]):
        record = {
            "finding": entry["finding"],
            "specialists": sorted(set(entry["specialists"])),
            "evidence": sorted(set(entry["evidence"])),
        }
        # Le nombre de spécialistes n'établit rien : c'est la preuve qui établit.
        if record["evidence"]:
            record["status"] = ESTABLISHED
            established.append(record)
        else:
            record["status"] = UNSUPPORTED
            unsupported.append(record)

    unique: list[dict[str, Any]] = []
    for output in completed:
        own = [
            entry for entry in (*established, *unsupported)
            if entry["specialists"] == [output.specialist_id]
        ]
        if own:
            unique.append({
                "specialist_id": output.specialist_id,
                "findings": [entry["finding"] for entry in own],
                "supported": sum(entry["status"] == ESTABLISHED for entry in own),
            })

    overlap: list[dict[str, Any]] = []
    for index, first in enumerate(completed):
        for second in completed[index + 1:]:
            left, right = set(first.evidence), set(second.evidence)
            if not left or not right:
                continue
            shared = left & right
            ratio = len(shared) / min(len(left), len(right))
            if ratio >= OVERLAP_THRESHOLD:
                overlap.append({
                    "specialists": [first.specialist_id, second.specialist_id],
                    "shared_evidence": sorted(shared),
                    "ratio": round(ratio, 4),
                    "note": "these two specialists largely read the same material",
                })

    refuted: list[dict[str, Any]] = []
    for output in completed:
        evidence = sorted(set(output.evidence))
        for item in output.ruled_out:
            # Sans preuve, écarter une piste reste une opinion : la mention est
            # conservée, mais elle ne réfute rien.
            refuted.append({"specialist_id": output.specialist_id,
                            "hypothesis": item, "evidence": evidence})

    contradictions: list[dict[str, Any]] = []
    for output in completed:
        for item in output.contradictions:
            contradictions.append({
                "specialist_id": output.specialist_id, "contradiction": item,
                "evidence": sorted(set(output.evidence)),
            })
    # Une piste écartée par l'un et retenue par l'autre reste visible telle quelle.
    ruled = {
        _normalize(item): output.specialist_id
        for output in completed for item in output.ruled_out
    }
    for entry in established:
        owner = ruled.get(_normalize(entry["finding"]))
        if owner is not None and owner not in entry["specialists"]:
            contradictions.append({
                "specialist_id": owner,
                "contradiction": (
                    f"ruled out what {', '.join(entry['specialists'])} reports "
                    f"as a finding: {entry['finding']}"
                ),
                "evidence": entry["evidence"],
            })

    gaps: list[dict[str, Any]] = []
    for output in outputs:
        if not output.completed:
            gaps.append({
                "specialist_id": output.specialist_id,
                "gap": "the specialist produced no usable output",
                "required": output.required, "error_code": output.error_code,
            })
            continue
        if output.remaining_gap:
            gaps.append({"specialist_id": output.specialist_id,
                         "gap": output.remaining_gap, "required": output.required})
        for unknown in output.unknowns:
            gaps.append({"specialist_id": output.specialist_id, "gap": unknown,
                         "required": output.required})

    assessments: list[dict[str, Any]] = []
    for output in completed:
        entry = local_verdict(output)
        if entry is not None:
            assessments.append(entry)

    questions: list[dict[str, Any]] = []
    for output in completed:
        for item in output.open_questions:
            questions.append(open_question(output.specialist_id, item))

    lineage = [
        {"specialist_id": output.specialist_id, "profile_id": output.profile_id,
         "evidence": sorted(set(output.evidence)),
         "findings": len(output.findings)}
        for output in completed
    ]
    coverage = {
        "specialists": len(outputs),
        "completed": len(completed),
        "failed": [item.specialist_id for item in outputs if not item.completed],
        "failed_required": [
            item.specialist_id for item in outputs
            if not item.completed and item.required
        ],
    }
    return SwarmReport(
        tuple(established), tuple(unsupported), tuple(unique), tuple(overlap),
        tuple(contradictions), tuple(gaps), tuple(lineage), coverage,
        ruled_out=tuple(refuted), local_assessments=tuple(assessments),
        open_questions=tuple(questions),
    )


def local_verdict(output: SpecialistOutput) -> dict[str, Any] | None:
    """Lit la relation LOCALE déclarée, sans jamais la deviner ni l'élargir.

    Deux garde-fous, et pas un de plus :

    * une relation qu'on ne sait pas interpréter n'en est pas une ;
    * dire que ses preuves soutiennent le lien sans produire une seule preuve
      n'est pas un soutien, c'est une question restée ouverte ;
    * et, seulement si le spécialiste l'a lui-même déclaré, soutenir le lien
      avec un mécanisme qu'il dit ne pas avoir observé dans sa propre matière
      n'est pas un soutien non plus.

    Ce qui protège vraiment n'est pas une rétrogradation, c'est la portée :
    une lecture locale sort étiquetée `scope: local`. Rien ici ne produit de
    statut global. Une sortie d'avant ce contrat n'est donc pas punie pour un
    champ qui n'existait pas — elle est simplement lue pour ce qu'elle est.
    """
    data = output.local_assessment
    if not isinstance(data, Mapping):
        return None
    declared = str(data.get("relation_to_symptom", "")).strip().lower()
    if not declared:
        # Sortie gelée d'avant ce contrat : son verdict causal était déjà, en
        # fait, une lecture locale. Il est relu comme telle et rien de plus.
        declared = LEGACY_RELATIONS.get(
            str(data.get("verdict", "")).strip().lower(), ""
        )
    if declared not in RELATIONS:
        return None
    declared_observation = str(data.get("mechanism_observed", "")).strip().lower()
    observed = (
        declared_observation if declared_observation in OBSERVATIONS
        else OBSERVED_UNKNOWN
    )

    def refs(key):
        value = data.get(key)
        if not isinstance(value, (list, tuple)):
            return ()
        return tuple(str(item) for item in value if str(item).strip())

    evidence_for = refs("evidence_for")
    evidence_against = refs("evidence_against")
    downgraded = None
    if declared == SUPPORTS and not evidence_for:
        declared, downgraded = INSUFFICIENT, "supports_without_any_evidence_for"
    elif declared == SUPPORTS and declared_observation in {
        OBSERVED_FALSE, OBSERVED_UNKNOWN
    }:
        declared, downgraded = (
            INSUFFICIENT, "supports_a_mechanism_the_specialist_did_not_observe"
        )
    entry = {
        "specialist_id": output.specialist_id,
        "mechanism_observed": observed,
        "relation_to_symptom": declared,
        "rationale": str(
            data.get("rationale", data.get("causal_rationale", ""))
        ).strip(),
        "evidence_for": list(evidence_for),
        "evidence_against": list(evidence_against),
        "missing_evidence": list(refs("missing_evidence")),
        # Portée locale, dite explicitement : ce champ interdit de lire cette
        # entrée comme un statut d'hypothèse globale.
        "scope": "local",
    }
    if downgraded is not None:
        entry["downgraded_from_supports"] = downgraded
    return entry


def open_question(specialist_id: str, raw: Mapping[str, Any]) -> dict[str, Any]:
    """Normalise une question ouverte structurée, concept compris.

    Aucun caractère obligatoire n'est lu ici, et aucun n'est déduit. Un
    spécialiste ne peut pas savoir si sa question est nécessaire à une
    conclusion qu'il ne voit pas ; le champ est donc absent de ce bloc, et
    c'est la synthèse qui le décide.
    """
    needed = raw.get("evidence_needed")
    # Ancien contrat : `current_scope_exhausted` et
    # `why_current_axis_insufficient` disaient déjà ces deux choses.
    outside = raw.get("outside_current_scope")
    if not isinstance(outside, bool):
        outside = bool(raw.get("current_scope_exhausted"))
    why = str(
        raw.get("why_unresolved", raw.get("why_current_axis_insufficient", ""))
    ).strip()
    return {
        "specialist_id": specialist_id,
        "question": str(raw.get("question", "")).strip(),
        "target_concept": str(raw.get("target_concept", "")).strip(),
        "evidence_needed": [
            str(item) for item in needed
            if isinstance(needed, (list, tuple)) and str(item).strip()
        ] if isinstance(needed, (list, tuple)) else [],
        "outside_current_scope": bool(outside),
        "why_unresolved": why,
        # Qui décide si cette question est obligatoire. Écrit dans la donnée
        # pour qu'aucun lecteur n'ait à le supposer.
        "decided_by": "synthesis",
    }
