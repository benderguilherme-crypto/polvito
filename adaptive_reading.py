"""Lecture de l'état d'une mission pour l'adaptation, et rien de plus.

Hypothèses, questions ouvertes et matière non couverte se déduisent des
sorties déjà gelées par le rapport mécanique du swarm. Aucune de ces lectures
n'appelle un fournisseur, n'invente une piste ni n'élargit une autorité.

Deux règles portent tout le reste. Une constatation vraie dans un domaine ne
dit rien de la causalité : seul un verdict causal déclaré décide du statut
d'une hypothèse. Et une question ouverte peut viser un concept — un
comportement, une frontière, un flux, une étape — sans connaître le fichier
qui l'implémente.
"""

from __future__ import annotations

import re
from typing import Any, Mapping, Sequence

from adaptive import (
    OPEN, REFUTED, SUPPORTED, UNRESOLVED, HypothesisState, OpenQuestion,
)


def _slug(text: str, *, limit: int = 32) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9]+", "-", str(text).strip().lower()).strip("-")
    return (cleaned[:limit] or "question").strip("-") or "question"


def implicated_paths(text: str, index: Sequence[str]) -> tuple[str, ...]:
    """Matière réellement nommée par une phrase, confrontée au dépôt.

    Un mot qui ne correspond à aucun fichier du dépôt ne désigne rien : sans
    cela, n'importe quelle phrase justifierait une inspection supplémentaire.
    """
    lowered = str(text).lower()
    found: set[str] = set()
    for relative in index:
        candidate = relative.lower()
        if candidate in lowered:
            found.add(relative)
            continue
        stem = candidate.rsplit("/", 1)[-1]
        if len(stem) >= 6 and stem in lowered:
            found.add(relative)
            continue
        bare = stem.rsplit(".", 1)[0]
        if len(bare) >= 6 and re.search(rf"\b{re.escape(bare)}\b", lowered):
            found.add(relative)
    return tuple(sorted(found))


CAUSAL_STATUS = {"supported": SUPPORTED, "refuted": REFUTED,
                 "unresolved": UNRESOLVED}


def hypotheses_from(findings: Mapping[str, Any],
                    planned: Sequence[Mapping[str, Any]]) -> tuple[HypothesisState, ...]:
    """Une hypothèse causale par piste du plan, et ce que les preuves en ont fait.

    Trouver des faits vrais dans un domaine et expliquer le symptôme sont deux
    questions différentes : un domaine peut être parfaitement documenté et
    n'expliquer rien. Le statut causal vient donc du verdict déclaré, jamais du
    nombre de constatations produites.
    """
    established = findings.get("established", ()) or ()
    refuted = findings.get("ruled_out", ()) or ()
    coverage = findings.get("coverage", {}) or {}
    failed = {str(item) for item in coverage.get("failed", ()) or ()}
    assessments = {
        str(item.get("specialist_id")): item
        for item in findings.get("causal_assessments", ()) or ()
    }
    domain: dict[str, list[str]] = {}
    for item in established:
        for name in item.get("specialists", ()) or ():
            domain.setdefault(str(name), []).append(str(item.get("finding", "")))
    against: dict[str, list[str]] = {}
    statements: dict[str, list[str]] = {}
    for item in refuted:
        owner = str(item.get("specialist_id"))
        against.setdefault(owner, []).extend(
            str(ref) for ref in item.get("evidence", ()) or ()
        )
        statements.setdefault(owner, []).append(str(item.get("hypothesis", "")))
    states: list[HypothesisState] = []
    for unit in planned:
        identifier = str(unit.get("id") or unit.get("specialist_id") or "")
        if not identifier:
            continue
        assessment = assessments.get(identifier)
        evidence_for: tuple[str, ...] = ()
        evidence_against = tuple(sorted(set(against.get(identifier, ()))))
        rationale = ""
        missing: tuple[str, ...] = ()
        if identifier in failed:
            status = UNRESOLVED
        elif assessment is not None:
            status = CAUSAL_STATUS[str(assessment["verdict"])]
            evidence_for = tuple(str(item) for item in assessment["evidence_for"])
            evidence_against = tuple(sorted(
                set(evidence_against) | {
                    str(item) for item in assessment["evidence_against"]
                }
            ))
            rationale = str(assessment.get("causal_rationale", ""))
            missing = tuple(str(item)
                            for item in assessment.get("missing_evidence", ()))
        elif against.get(identifier):
            # Une piste explicitement écartée avec preuve reste réfutée, même
            # sans verdict structuré.
            status = REFUTED
        else:
            # Des constatations sans verdict causal ne soutiennent rien.
            status = OPEN
        statement = (
            str(assessment.get("hypothesis")) if assessment is not None
            else "; ".join(statements.get(identifier, ()))
        ) or str(unit.get("focus") or unit.get("question") or identifier)
        states.append(HypothesisState(
            hypothesis_id=identifier, statement=statement, status=status,
            evidence_for=evidence_for, evidence_against=evidence_against,
            source="causal_assessment" if assessment is not None
            else "specialist_report",
            causal_rationale=rationale, missing_evidence=missing,
            domain_findings=tuple(domain.get(identifier, ())),
        ))
    return tuple(states)


def open_questions_from(findings: Mapping[str, Any], index: Sequence[str],
                        covered: Sequence[str]) -> tuple[OpenQuestion, ...]:
    """Questions ouvertes, et celles qui bloquent réellement une conclusion.

    Une question est obligatoire soit parce que le spécialiste l'a déclarée
    telle, soit parce qu'elle désigne de la matière qu'aucun spécialiste du
    plan figé n'avait en portée. Exiger qu'elle nomme un fichier reviendrait à
    n'adapter que lorsque la réponse est déjà trouvée.
    """
    known = set(covered)
    questions: list[OpenQuestion] = []
    seen: set[str] = set()

    for item in findings.get("open_questions", ()) or ():
        statement = str(item.get("question", "")).strip()
        if not statement:
            continue
        owner = str(item.get("specialist_id", "")) or "mission"
        concept = str(item.get("target_concept", "")).strip()
        paths = implicated_paths(f"{statement} {concept}", index)
        identifier = f"{owner}:{_slug(concept or statement)}"
        if identifier in seen:
            continue
        seen.add(identifier)
        needed = tuple(str(entry) for entry in item.get("evidence_needed", ()) or ())
        questions.append(OpenQuestion(
            question_id=identifier, statement=statement,
            required_for_conclusion=bool(item.get("required_for_conclusion"))
            or bool([path for path in paths if path not in known]),
            evidence_needed=needed or ("evidence that settles this question",),
            implicated_paths=paths, source=owner, target_concept=concept,
            scope_exhausted=bool(item.get("current_scope_exhausted")),
            why_axis_insufficient=str(
                item.get("why_current_axis_insufficient", "")
            ).strip(),
        ))

    raw: list[tuple[str, str, bool]] = []
    for item in findings.get("gaps", ()) or ():
        raw.append((str(item.get("specialist_id", "")), str(item.get("gap", "")),
                    bool(item.get("required"))))
    for item in findings.get("contradictions", ()) or ():
        raw.append((str(item.get("specialist_id", "")),
                    str(item.get("contradiction", "")), False))
    for owner, statement, required in raw:
        if not statement.strip():
            continue
        paths = implicated_paths(statement, index)
        uncovered = tuple(path for path in paths if path not in known)
        identifier = f"{owner or 'mission'}:{_slug(statement)}"
        if identifier in seen:
            continue
        seen.add(identifier)
        questions.append(OpenQuestion(
            question_id=identifier, statement=statement,
            required_for_conclusion=required or bool(uncovered),
            evidence_needed=("file and line references for this material",),
            implicated_paths=paths, source=owner or "mission",
        ))
    return tuple(questions)


# Un spécialiste adaptatif lit une matière bornée : lire tout le dépôt n'est
# pas une stratégie, c'est un aveu.
MAX_ADAPTIVE_SCOPE = 10


def concept_terms(text: str) -> tuple[str, ...]:
    return tuple(sorted({
        token for token in re.split(r"[^a-z0-9]+", str(text).lower())
        if len(token) >= 4
    }))


def rank_material(concept: str, material: Sequence[str]) -> tuple[str, ...]:
    """Ordonne la matière non lue par proximité au sujet visé, puis par nom.

    Le classement est lexical et explicable : un chemin dont le nom porte un
    terme du concept passe devant. Quand rien ne correspond, la matière reste
    ordonnée — on lit ce que personne n'a lu, et on le dit.
    """
    terms = set(concept_terms(concept))

    def score(path: str) -> int:
        tokens = set(concept_terms(path))
        return -len(terms & tokens)

    return tuple(sorted(material, key=lambda path: (score(path), path)))


def compose_adaptive_brief(observation: Any, *, parent_objective: str,
                           covered: Sequence[str]) -> dict[str, Any] | None:
    """Compose le brief d'un spécialiste adaptatif à partir de l'observé.

    Le sujet n'est jamais inventé : c'est la question ouverte, mot pour mot, et
    son concept cible. La portée est de la matière réelle que personne n'a lue
    — celle que la question nomme si elle la nomme, sinon celle qui reste
    accessible. Le brief reste en lecture seule et exclut ce qui est déjà
    couvert.
    """
    from swarm import SPECIALIST_OUTPUT_CONTRACT, SpecialistBrief

    known = set(covered)
    reachable = [item for item in observation.uncovered_material
                 if item not in known]
    questions = sorted(
        observation.mandatory_questions,
        key=lambda item: (
            -len([path for path in item.implicated_paths if path not in known]),
            not item.conceptually_uncovered,
            item.question_id,
        ),
    )
    for question in questions:
        named = tuple(sorted(
            path for path in question.implicated_paths if path not in known
        ))
        if named:
            scope = named[:MAX_ADAPTIVE_SCOPE]
            why_scope = "the open obligation names this material"
        elif question.conceptually_uncovered and reachable:
            scope = rank_material(
                question.target_concept, reachable
            )[:MAX_ADAPTIVE_SCOPE]
            why_scope = (
                f"no file was named, but the obligation targets "
                f"'{question.target_concept}' and this material is the only one "
                "no specialist of the frozen plan could read"
            )
        else:
            continue
        refuted = ", ".join(item.hypothesis_id for item in observation.refuted)
        brief = SpecialistBrief(
            specialist_id=("adaptive-" + _slug(
                question.target_concept or question.statement, limit=24)),
            focus=(
                f"{question.statement}"
                + (f" — target concept: {question.target_concept}"
                   if question.target_concept else "")
            ),
            why_separate=(
                why_scope
                + (f"; {refuted} were already refuted as causes" if refuted else "")
            ),
            scope=tuple(scope),
            evidence_needed=tuple(question.evidence_needed) or (
                "file and line references that support each finding",
            ),
            exclusions=(
                "do not change any file",
                "do not re-investigate what is already covered: "
                + (", ".join(sorted(known)) or "nothing"),
                "do not restate the parent objective as a finding",
            ),
            required_for_conclusion=False,
            stop_condition=(
                "stop once this material is either shown to explain the parent "
                "objective with evidence, or shown to be irrelevant to it"
            ),
        )
        return {
            "brief": brief, "question": question.as_dict(), "scope": list(scope),
            "output_contract": dict(SPECIALIST_OUTPUT_CONTRACT),
            "parent_objective": parent_objective,
            "why_scope": why_scope,
        }
    return None
