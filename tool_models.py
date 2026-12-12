"""Modèles IA d'une recommandation : le moteur de sélection EXISTANT, interrogé sans appel.

Aucun second routeur : chaque étape de la mission qui demande un modèle est confiée à
`IntelligenceRouter._select` (autorité du registre, capacités qualifiées, mesures,
contraintes, politique de données), exactement comme pour un run. Rien n'est lancé :
c'est un classement des profils configurés, pas une exécution.

Ce qui est affiché :
- les étapes qui n'ont besoin d'AUCUN modèle (outil, service ou réglage suffit) ;
- pour les autres, le profil retenu par le moteur, les suivants, et la base du classement
  telle que le moteur la donne (« mesuré » ou « données insuffisantes ») : aucune
  supériorité n'est affirmée au-delà ;
- une revue par un second modèle d'une autre famille seulement quand la mission la
  justifie (sécurité demandée) ET que deux familles qualifiées sont accessibles.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from tool_needs import BASE_WEIGHTS, Needs

_BASIS = {"measured": "classement mesuré (qualifications)",
          "insufficient_data": "données insuffisantes : ordre déclaré, aucune supériorité prouvée"}


@dataclass(frozen=True)
class ModelStep:
    step: str
    needs_model: bool
    reason: str
    profile: str | None = None
    model: str | None = None
    basis: str = ""
    others: tuple[str, ...] = ()


@dataclass
class ModelAdvice:
    steps: list[ModelStep] = field(default_factory=list)
    accessible: list[str] = field(default_factory=list)   # « profil (modèle) », qualifiés
    notes: list[str] = field(default_factory=list)


# Étapes : (libellé, rôle du moteur, capacités exigées). Rôles et capacités du registre.
_BUILD = ("développement et intégrations (code)", "feature", {"write_code", "execute_commands"})
_DESIGN = ("architecture et choix techniques", "architecture", {"read_workspace",
                                                               "structured_output"})
_REVIEW = ("revue du code et de la sécurité", "review", {"review"})


def _label(profiles: Mapping[str, Mapping[str, Any]], profile_id: str) -> str:
    return f"{profile_id} ({profiles.get(profile_id, {}).get('model', '?')})"


def _no_model(result: Any) -> list[ModelStep]:
    needs, decision = result.needs, result.decision
    choice = decision.choice if decision is not None else (result.routes or [None])[0]
    steps = []
    if choice is not None and choice.primary.candidate.delivery == "saas" and not choice.built:
        steps.append(ModelStep(f"mise en place de {choice.primary.candidate.name}", False,
                               "réglages dans son administration : aucun modèle nécessaire"))
    for capability, text, reason in (
            ("payment", "paiement", "activation du service de paiement retenu"),
            ("hosting", "hébergement", "déploiement par l'outil retenu")):
        if capability in needs.capabilities:
            steps.append(ModelStep(text, False, reason))
    if needs.main in {"ocr", "document_parsing"}:
        steps.append(ModelStep("lecture du texte (OCR)", False,
                               "faite par l'outil OCR ou le service documentaire retenu, pas "
                               "par un modèle de langage"))
        steps.append(ModelStep("extraction des champs (numéro, montant, date)", False,
                               "règles ou service documentaire d'abord ; un modèle n'est utile "
                               "que si les mises en page varient beaucoup, à mesurer sur tes "
                               "documents avant de l'adopter"))
    return steps


def advise(result: Any, router: Any) -> ModelAdvice:
    """Étapes et profils pour la combinaison recommandée ; zéro appel de modèle."""

    from model_selection import configured_profiles

    advice = ModelAdvice(steps=_no_model(result))
    if router is None:
        advice.notes.append("inventaire des modèles indisponible : aucun modèle proposé")
        return advice
    profiles = router.profiles
    accessible = [item for item in configured_profiles(profiles) if item["qualified"]]
    advice.accessible = [_label(profiles, item["id"]) for item in accessible]
    needs: Needs = result.needs
    decision = result.decision
    choice = decision.choice if decision is not None else (result.routes or [None])[0]
    code = choice is None or choice.built or choice.primary.candidate.kind in {
        "framework", "library"} or needs.main in {"ocr", "document_parsing", "automation"}
    wanted = ([_DESIGN] if choice is not None and choice.built else []) + [_BUILD, _REVIEW]
    if not code:
        wanted = [("personnalisation et intégrations (thème, scripts, API)", "feature",
                   {"write_code", "execute_commands"})]
    for label, role, capabilities in wanted:
        selected = router._select(set(capabilities), role)
        if selected.selected is None:
            advice.steps.append(ModelStep(label, True, "aucun profil qualifié pour cette étape"))
            continue
        advice.steps.append(ModelStep(
            label, True, f"capacités exigées : {', '.join(sorted(capabilities))}",
            selected.selected, profiles[selected.selected].get("model"),
            _BASIS.get(selected.confidence, selected.confidence),
            tuple(_label(profiles, item) for item in selected.ranked[1:3])))
    if needs.weights.get("security", 0) > BASE_WEIGHTS["security"]:
        # Le dernier modèle qui a écrit ou relu ; le second relecteur est d'une autre famille.
        last = next((step.profile for step in reversed(advice.steps) if step.profile), None)
        family = profiles.get(last or "", {}).get("family")
        ranking = router._select(set(_REVIEW[2]), "review", count=max(1, len(profiles)))
        other = next((item for item in ranking.ranked
                      if item != last and profiles[item].get("family") != family), None)
        if last and other:
            advice.steps.append(ModelStep(
                "seconde revue croisée (sécurité)", True,
                f"sécurité demandée : relecture par une autre famille que {last} ; utile "
                "seulement si le budget du Governor le permet",
                other, profiles[other].get("model"),
                _BASIS.get(ranking.confidence, ranking.confidence)))
    if needs.local_only:
        advice.notes.append("données locales exigées : aucun document ni donnée client n'est "
                            "envoyé à un modèle externe ; les modèles ne touchent que le code")
    advice.notes.append("aucun modèle n'a été appelé pour cette recommandation")
    return advice


def real_router(workspace: Any, runtime_root: Any) -> Any:
    """Le routeur de Potato tel qu'un run le construit (sans planificateur)."""

    import potato

    return potato._natural_router(workspace, runtime_root, planner=False)


def advise_safely(result: Any, factory: Callable[[], Any] | None) -> ModelAdvice | None:
    if factory is None:
        return None
    try:
        return advise(result, factory())
    except Exception as error:  # noqa: BLE001 — la recommandation d'outils reste utile
        advice = ModelAdvice()
        advice.notes.append(f"sélection des modèles indisponible ({type(error).__name__})")
        return advice
