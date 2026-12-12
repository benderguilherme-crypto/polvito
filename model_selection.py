"""Choix explicite des modèles d'un parcours multi-modèles, vérifiés avant tout run.

Tout parcours Potato qui fait travailler plusieurs modèles (arena, architect,
interrogate/review, how, why) passe par trois étapes avant son premier appel :

1. l'opérateur autorise un ou plusieurs profils parmi ceux réellement
   configurés (argument explicite, menu en terminal interactif, jamais
   d'attente muette) : c'est un POOL AUTORISÉ, pas une liste d'appels ;
2. pour chaque rôle, le moteur de sélection (`selection.select_profile_for_role`)
   classe les profils du pool : capacités validées, mesures, fiabilité,
   politique, conflits de rôle. Le plan n'utilise que les profils utiles ; le
   budget compte les seuls appels planifiés, sans aucun appel de modèle ;
3. chaque profil réellement planifié répond à un appel réel et léger, construit
   par le même code que le run (même commande, mêmes variables d'environnement).
   Un profil autorisé mais non planifié n'est ni vérifié ni appelé.

Aucun profil planifié n'est retiré ni remplacé en silence : un échec arrête tout.
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import runner
# Vérification réelle des connexions : module séparé, réexporté ici.
from model_probe import (  # noqa: E402,F401
    PROBE_PROMPT, PROBE_TIMEOUT_SECONDS, READ_PERMISSIONS, WRITE_CAPABILITIES,
    WRITE_PERMISSIONS, ProbeResult, _comparable, probe_profile, probe_profiles,
    reconnect_command, render_probe_results, served_matches,
)


MIN_SELECTION = 1
# Les parcours comparatifs conservent leurs producteurs et leur contrôle distinct.
MIN_ROLE_PROFILES = 2
# Aucune limite structurelle au pool autorisé : une limite de sécurité peut être
# déclarée hors du code (`selection.max_allowed_profiles` dans router.json) et
# transmise par l'appelant ; le moteur de répartition ne la connaît pas.
MAX_SELECTION = None

BASE_CAPABILITIES = ("read_workspace", "structured_output")

# Forme de chaque parcours : qui produit en parallèle, s'il y a un juge,
# combien de producteurs au plus, et les capacités exigées par rôle.
WRITER_METHODS = frozenset({"bug-fix", "feature", "refactoring"})

METHOD_SHAPES: dict[str, dict[str, Any]] = {
    "arena": {"judge": True, "max_producers": 3, "producer": (), "synthesizer": (),
              "verifier": True},
    "architect": {"judge": False, "max_producers": 3, "producer": (), "synthesizer": (),
                  "verifier": True},
    "how": {"judge": False, "max_producers": 4, "producer": (), "synthesizer": (),
            "verifier": True},
    "why": {"judge": False, "max_producers": 4, "producer": (), "synthesizer": (),
            "verifier": True},
    "interrogate": {"judge": False, "max_producers": 4,
                    "producer": ("review",), "synthesizer": ("review",), "verifier": True},
    # Écriture : des candidats proposent une approche, un juge tranche, un
    # rédacteur écrit ; la vérification est faite par les commandes officielles
    # du projet, pas par un modèle.
    **{method: {"judge": True, "max_producers": 3, "producer": (),
                "synthesizer": WRITE_CAPABILITIES, "verifier": False}
       for method in WRITER_METHODS},
    # Spécialistes en parallèle puis synthèse (étape d'exploration des
    # missions) : pas de juge, pas de vérificateur modèle.
    "figure-it-out": {"judge": False, "max_producers": 4, "producer": (),
                      "synthesizer": (), "verifier": False},
}
PRODUCER_LABELS = {
    "arena": "Propositions", "architect": "Alternatives", "how": "Exploration",
    "why": "Enquête", "interrogate": "Relectures", "figure-it-out": "Spécialistes",
    **{method: "Approches proposées" for method in WRITER_METHODS},
}
SYNTHESIS_LABELS = {"interrogate": "Réconciliation",
                    **{method: "Rédaction du code" for method in WRITER_METHODS}}


class SelectionError(ValueError):
    """Choix de modèles invalide ou impossible : le run ne démarre pas."""


# Méthodes dont deux tâches complémentaires peuvent partager un producteur, leur
# contrôle restant attribué à un autre modèle (deux modèles suffisent).
SHARED_PRODUCER_METHODS = frozenset({"how", "why", "interrogate", "figure-it-out"})


def served_identity_confirmed(profile: Mapping[str, Any]) -> bool:
    """Le modèle servi sur ce chemin est-il confirmé ? Faux seulement sur déclaration.

    Profil auto-qualifié : la preuve de sa campagne (`served_identity`). Profil du
    catalogue : `options.served_identity = "unconfirmed"` quand la source de son
    adaptateur n'est qu'un écho du client (`runner.SERVED_IDENTITY_SOURCES`, Codex)."""
    options = profile.get("options") or {}
    auto = options.get("auto_qualification") or {}
    if options.get("auto_qualified") or auto:
        return auto.get("served_identity") == "provider_confirmed"
    return options.get("served_identity") != "unconfirmed"


def model_identity(profile: Mapping[str, Any]) -> tuple[str, str]:
    """Deux profils du même modèle ne constituent pas deux avis indépendants.

    Contrat produit (2 nov.) : deux modèles demandés au même fournisseur sans que ce
    fournisseur confirme le modèle servi ne sont pas deux avis indépendants DÉMONTRÉS
    (GPT-5.6 Sol et GPT-6.1 Sol via Codex : « model: » n'est qu'un écho du client). Ils
    comptent pour une seule identité, celle du fournisseur non confirmé."""
    if profile.get("model") and not served_identity_confirmed(profile):
        family = profile.get("family") or profile.get("adapter")
        return ("unconfirmed", str(family).strip().casefold())
    return ("model", str(profile.get("model")).strip().casefold())


def _same_declared_model(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    """Même modèle déclaré (mesures et notes reprises) : jamais une simple identité
    de fournisseur non confirmé."""
    return str(left.get("model")).strip().casefold() == \
        str(right.get("model")).strip().casefold()


# Capacité exigée par tout rôle de tout parcours (production, juge, synthèse,
# vérification, tâche de programme). Un profil présent dans le catalogue sans
# elle validée est « non qualifié » : visible, mais il ne peut tenir aucun rôle.
MINIMUM_CAPABILITIES = ("read_workspace",)


def _not_validated(profile: Mapping[str, Any], names: Sequence[str]) -> list[str]:
    capabilities = profile.get("capabilities") or {}
    return [f"{name} ({capabilities.get(name, 'absente')})" for name in names
            if capabilities.get(name) != "validated"]


def unqualified_capabilities(profile: Mapping[str, Any]) -> list[str]:
    """Capacités de base non validées, avec leur état ; vide = profil qualifié."""

    if _not_validated(profile, MINIMUM_CAPABILITIES):
        return _not_validated(profile, BASE_CAPABILITIES)
    return []


def configured_profiles(profiles: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Profils déclarés et disponibles, tels que le run les utilisera.

    Les profils qualifiés d'abord, puis ceux qui ne le sont pas encore : un
    profil ajouté sans qualification ne décale pas les numéros du menu.
    """

    listed = [
        {
            "id": profile_id,
            "adapter": profile["adapter"],
            "model": profile["model"],
            "family": profile.get("family"),
            "qualified": not unqualified_capabilities(profile),
            "unvalidated_capabilities": unqualified_capabilities(profile),
        }
        for profile_id, profile in sorted(profiles.items())
        if (profile.get("options") or {}).get("available", True)
    ]
    return sorted(listed, key=lambda item: not item["qualified"])


def _unqualified_reason(profile_id: str, profile: Mapping[str, Any]) -> str:
    return (
        f"{profile_id} n'est pas encore qualifié : {', '.join(unqualified_capabilities(profile))} "
        "non validée(s) ; il ne peut tenir aucun rôle tant que ces capacités ne sont pas "
        "qualifiées"
    )


def parse_selection(raw: str, profiles: Mapping[str, Mapping[str, Any]], *,
                    maximum: int | None = MAX_SELECTION) -> list[str]:
    """Valide le pool « a,b,c » : un ou plusieurs profils distincts et configurés."""

    chosen = [item.strip() for item in str(raw).split(",") if item.strip()]
    known = {item["id"] for item in configured_profiles(profiles)}
    # Un profil déclaré mais rendu indisponible est nommé avec son motif.
    disabled = [f"{item} ({(profiles[item].get('options') or {}).get('unavailable_reason')})"
                if (profiles[item].get('options') or {}).get('unavailable_reason') else item
                for item in chosen if item not in known and item in profiles]
    if disabled:
        raise SelectionError(
            f"profil(s) indisponible(s) : {'; '.join(disabled)} ; "
            f"profils configurés : {', '.join(sorted(known))}"
        )
    unknown = [item for item in chosen if item not in known]
    if unknown:
        raise SelectionError(
            f"profil(s) inconnu(s) : {', '.join(unknown)} ; "
            f"profils configurés : {', '.join(sorted(known))}"
        )
    # Autoriser un profil ne lui accorde aucune capacité : chaque rôle filtre
    # ensuite ses candidats, sans bloquer les autres profils autorisés.
    if len(set(chosen)) != len(chosen):
        raise SelectionError("un même profil est choisi plusieurs fois")
    if len(chosen) < MIN_SELECTION:
        raise SelectionError(
            f"autorise au moins {MIN_SELECTION} profils (reçu : {len(chosen)})"
        )
    if maximum is not None and len(chosen) > maximum:
        raise SelectionError(
            f"autorise au plus {maximum} profils (limite de sécurité déclarée, "
            f"reçu : {len(chosen)})"
        )
    return chosen


def interactive_selection(
    profiles: Mapping[str, Mapping[str, Any]],
    *,
    read: Callable[[str], str] = input,
    write: Callable[[str], None] = print,
    attempts: int = 3,
    maximum: int | None = MAX_SELECTION,
) -> list[str]:
    """Menu numéroté pour un terminal interactif. Fin de saisie = refus net."""

    listed = configured_profiles(profiles)
    write("Quels profils autorises-tu Polvito à utiliser pour ce run ?")
    write("Polvito choisira pour chaque rôle parmi eux ; un profil autorisé "
          "peut ne recevoir aucun rôle.")
    write("PROFILS CONFIGURÉS")
    for number, item in enumerate(listed, 1):
        status = "" if item["qualified"] else (
            "  — non qualifié : " + ", ".join(item["unvalidated_capabilities"]))
        write(f"  {number}. {item['id']}  ({item['adapter']}, modèle {item['model']}){status}")
    upper = len(listed) if maximum is None else min(maximum, len(listed))
    for _ in range(attempts):
        try:
            answer = read(f"Numéros des profils autorisés ({MIN_SELECTION} à {upper}, ex. 1,3) : ")
        except EOFError as error:
            raise SelectionError("aucune sélection saisie") from error
        try:
            numbers = [int(item) for item in answer.replace(" ", "").split(",") if item]
            chosen = [listed[number - 1]["id"] for number in numbers if number >= 1]
            if len(chosen) != len(numbers):
                raise IndexError
            return parse_selection(",".join(chosen), profiles, maximum=maximum)
        except (ValueError, IndexError) as error:
            write(f"Sélection refusée : {str(error) or 'numéro hors liste'}")
    raise SelectionError("trop de sélections invalides")


def resolve_selection(
    models_argument: str | None,
    profiles: Mapping[str, Mapping[str, Any]],
    *,
    interactive: bool,
    read: Callable[[str], str] = input,
    write: Callable[[str], None] = print,
    maximum: int | None = MAX_SELECTION,
) -> list[str]:
    """Argument explicite d'abord ; sinon menu si un humain peut répondre ; sinon refus.

    Dans les deux cas, la liste obtenue est le pool autorisé du run. Le menu
    interactif et `--models` permettent de choisir chaque profil individuellement.
    """

    if models_argument:
        return parse_selection(models_argument, profiles, maximum=maximum)
    from provider_selection import providers

    if interactive:
        return interactive_selection(profiles, read=read, write=write, maximum=maximum)
    ids = ",".join(item["id"] for item in configured_profiles(profiles) if item["qualified"])
    names = ",".join(group["key"] for group in providers(profiles))
    raise SelectionError(
        "mode non interactif : le pool de profils autorisés doit être explicite, "
        f"par exemple --models {ids} (au moins {MIN_SELECTION} profils parmi : {ids}) "
        f"ou --providers {names}"
    )


@dataclass(frozen=True)
class RolePlan:
    methodology: str
    producers: tuple[str, ...]
    judge: str | None
    synthesizer: str
    verifier: str | None
    independent: bool
    cross_review: bool
    explanation: tuple[str, ...] = field(default=())
    # Pool autorisé dont le plan est tiré ; il n'est jamais persisté dans la
    # répartition (seuls les rôles le sont) et ne réserve aucun appel.
    allowed: tuple[str, ...] = field(default=())
    # Décisions du moteur de sélection derrière chaque rôle classé (preuve d'un
    # essai) ; jamais persistées dans la répartition.
    decisions: tuple[Mapping[str, Any], ...] = field(default=(), compare=False)
    # Pourquoi chaque rôle revient à ce profil : classement, retenu, et motif de
    # chaque profil mieux classé écarté (indépendance, auto-vérification, nombre).
    trace: Mapping[str, Any] | None = field(default=None, compare=False)
    # Profils auto-qualifiés placés sur la place d'exploration (candidats seulement).
    explorers: tuple[str, ...] = field(default=(), compare=False)

    @property
    def candidates(self) -> tuple[str, ...]:
        return self.producers

    @property
    def proportionate_writer(self) -> bool:
        """Écriture à une seule approche : le compilateur ne garde que le rédacteur et la
        relecture indépendante par le juge (`playbooks.compile`, « writer-and-reviewer ») ;
        la proposition et le juge sans comparaison ne sont jamais lancés."""
        return (self.methodology in WRITER_METHODS and len(self.producers) == 1
                and self.judge is not None)

    @property
    def used(self) -> tuple[str, ...]:
        """Profils qui tiennent au moins un rôle réellement lancé, dans l'ordre du pool.

        Réel (1er nov.) : le proposant d'une écriture à une seule approche (supprimé à
        la compilation) recevait quand même un contrôle de connexion facturé."""
        producers = () if self.proportionate_writer else self.producers
        roles = {*producers, self.synthesizer} | ({self.judge, self.verifier} - {None})
        ordered = [item for item in self.allowed if item in roles]
        return tuple(ordered + sorted(roles - set(ordered)))

    def as_assignment(self) -> dict[str, Any]:
        return {
            "methodology": self.methodology,
            "producers": list(self.producers),
            "candidates": list(self.producers),
            "judge": self.judge,
            "synthesizer": self.synthesizer, "verifier": self.verifier,
            "writer": self.synthesizer if self.methodology in WRITER_METHODS else None,
            "independent": self.independent, "cross_review": self.cross_review,
        }

    def model_invocations(self, parallel_tasks: int | None = None) -> int:
        """Appels de modèle minimaux du parcours (hors réparation facultative).

        Des spécialistes figés sont autant de tâches que d'unités, même
        quand plusieurs partagent un producteur.
        """

        analyst = 1 if self.methodology == "architect" else 0
        verifier = 1 if self.verifier else 0
        producing = max(len(self.producers), parallel_tasks or 0)
        return producing + (1 if self.judge else 0) + 1 + verifier + analyst


def _pool_of(profile: Mapping[str, Any]) -> str:
    """Interface (compte) qui facture l'appel : celle du pool Governor du profil."""
    return str(profile.get("adapter") or profile.get("id"))


def _pool_cap(profile: Mapping[str, Any]) -> int | None:
    quota = (profile.get("options") or {}).get("quota") or {}
    value = quota.get("max_invocations") if isinstance(quota, Mapping) else None
    return value if type(value) is int and value >= 1 else None


def planned_calls(plan: RolePlan) -> dict[str, int]:
    """Appels qu'un plan peut facturer à chaque profil, au pire : contrôle de connexion,
    production, synthèse (ou rédaction) et sa réparation unique, garant et sa seconde
    relecture. Une borne, pas une prévision : les rondes conditionnelles y sont."""

    calls: dict[str, int] = {}

    def add(profile: str | None, count: int) -> None:
        if profile:
            calls[profile] = calls.get(profile, 0) + count

    for profile in plan.used:
        add(profile, 1)
    if not plan.proportionate_writer:
        for profile in plan.producers:
            add(profile, 1)
    add(plan.synthesizer, 2)
    add(plan.judge, 2 if plan.proportionate_writer else 1)
    add(plan.verifier, 2)
    return calls


def pool_excess(plan: RolePlan, profiles: Mapping[str, Mapping[str, Any]]) -> str | None:
    """Le premier pool dont le plafond d'appels par lancement (`quota.max_invocations`)
    serait dépassé par ce plan, dit en clair ; None si tous tiennent."""

    used: dict[str, int] = {}
    caps: dict[str, int] = {}
    for profile, count in planned_calls(plan).items():
        pool = _pool_of(profiles[profile])
        used[pool] = used.get(pool, 0) + count
        cap = _pool_cap(profiles[profile])
        if cap is not None:
            caps[pool] = min(caps.get(pool, cap), cap)
    for pool, cap in sorted(caps.items()):
        if used[pool] > cap:
            return (f"{pool} : jusqu'à {used[pool]} appels pour un plafond de {cap} par "
                    "lancement")
    return None


def _has(profile: Mapping[str, Any], extra: Sequence[str]) -> bool:
    capabilities = profile.get("capabilities") or {}
    return all(capabilities.get(name) == "validated" for name in (*BASE_CAPABILITIES, *extra))


def _quality(profile: Mapping[str, Any], key: str) -> float:
    qualifications = (profile.get("options") or {}).get("qualifications") or {}
    return float(qualifications.get(key, 0.0))


def declared_from_same_model(pool: Sequence[str],
                             profiles: Mapping[str, Mapping[str, Any]]) -> dict[str, str]:
    """Profils du pool sans aucune note déclarée → profil du même modèle qui en a.

    Réel (29 oct.) : `claude-writer` (Opus 5.5) n'avait aucune note, lue comme 0 : il
    passait toujours derrière Codex, n'était jamais choisi, donc jamais mesuré. Le même
    modèle sous un autre profil a des notes déclarées : elles valent pour lui aussi.
    Choix déterministe (premier identifiant) ; aucune note n'est inventée."""

    def eligible(profile: Mapping[str, Any]) -> bool:
        # Modèle déclaré, et pas un profil auto-qualifié (identité servie à prouver).
        return bool(profile.get("model")) and not (profile.get("options") or {}).get(
            "auto_qualified")

    found: dict[str, str] = {}
    for item in pool:
        if (profiles[item].get("options") or {}).get("qualifications") \
                or not eligible(profiles[item]):
            continue
        for other in sorted(profiles):
            if other != item and eligible(profiles[other]) \
                    and _same_declared_model(profiles[other], profiles[item]) \
                    and (profiles[other].get("options") or {}).get("qualifications"):
                found[item] = other
                break
    return found


def same_model_siblings(pool: Sequence[str], profiles: Mapping[str, Mapping[str, Any]]
                        ) -> dict[str, tuple[list[str], list[str]]]:
    """Profil du pool → (autres profils du même modèle, ceux d'entre eux du même client).

    Mêmes exclusions que pour les notes : modèle déclaré, jamais un profil
    auto-qualifié (son identité servie reste à prouver)."""

    def eligible(profile: Mapping[str, Any]) -> bool:
        return bool(profile.get("model")) and not (profile.get("options") or {}).get(
            "auto_qualified")

    found: dict[str, tuple[list[str], list[str]]] = {}
    for item in pool:
        if not eligible(profiles[item]):
            continue
        same = [other for other in sorted(profiles) if other != item
                and eligible(profiles[other])
                and _same_declared_model(profiles[other], profiles[item])]
        if same:
            adapter = profiles[item].get("adapter")
            found[item] = (same, [other for other in same
                                  if profiles[other].get("adapter") == adapter])
    return found


def _role_rankings(
    pool: Sequence[str], profiles: Mapping[str, Mapping[str, Any]], *,
    snapshot: Any = None, policy: Any = None, constraints: Mapping[str, Any] | None = None,
    base: Sequence[str] = BASE_CAPABILITIES, task_type: str | None = None,
) -> Callable[..., list[str]]:
    """Classement d'un rôle par le moteur de sélection, borné au pool autorisé.

    Aucun second barème : autorité (capacités validées, contraintes, santé)
    puis mérite (mesures, fiabilité, politique, coût, latence, déclaratif)
    viennent tous de `selection.select_profile_for_role`.
    """

    from execution_roles import evidence_keys
    from selection import SelectionConstraints, select_profile_for_role

    inventory = {item: {**profiles[item], "id": item} for item in pool}
    inherited = declared_from_same_model(pool, profiles)
    for item, origin in inherited.items():
        # Une note déclarée absente n'est pas une note nulle : celle du même modèle
        # (autre profil) s'applique, dite comme telle ; ce n'est jamais une mesure.
        inventory[item]["options"] = {
            **(inventory[item].get("options") or {}),
            "qualifications": dict((profiles[origin].get("options") or {})["qualifications"]),
            "declared_from": origin}
    for item, (measured, launch) in same_model_siblings(pool, profiles).items():
        # Mesures de banc (modèle) et fiabilité de lancement (modèle + client) d'un
        # autre profil du même modèle, quand ce profil n'a rien de mesuré lui-même.
        inventory[item]["options"] = {**(inventory[item].get("options") or {}),
                                      "measured_from": measured, "launch_siblings": launch}
    raw = dict(constraints or {})
    allowed = set(pool)
    if raw.get("allowed_profiles") is not None:
        allowed &= set(raw["allowed_profiles"])
    limits = SelectionConstraints.build({**raw, "allowed_profiles": sorted(allowed)})
    cache: dict[tuple[Any, ...], list[str]] = {}
    decisions: list[Mapping[str, Any]] = []

    def ranked(key: str, capabilities: Sequence[str], *, diversity: bool = False,
               role: str | None = None) -> list[str]:
        # Le task_type du parcours fait lire d'abord les outcomes de chaque
        # rôle sur ce type, puis le rôle en général, puis les replis existants.
        signature = (key, tuple(capabilities), diversity, role)
        if signature not in cache:
            decision = select_profile_for_role(
                inventory, role=key,
                required_capabilities=(*base, *capabilities),
                evidence_keys=evidence_keys(key, task_type=task_type, role=role),
                declared_key=key, snapshot=snapshot, policy=policy,
                constraints=limits, count=len(inventory), diversity=diversity,
            )
            cache[signature] = list(decision.ranked)
            decisions.append({"role_key": key, "evidence_role": role, **decision.as_dict()})
        return cache[signature]

    ranked.decisions = decisions
    ranked.inherited = inherited
    return ranked


def plan_roles(
    selected: Sequence[str],
    profiles: Mapping[str, Mapping[str, Any]],
    *,
    task_type: str,
    methodology: str = "arena",
    max_producers: int | None = None,
    snapshot: Any = None,
    policy: Any = None,
    constraints: Mapping[str, Any] | None = None,
    invocation_limit: int | None = None,
    explore: bool = False,
    drop_roleless: bool = True,
) -> RolePlan:
    """Répartit les rôles d'un parcours multi-modèles dans un pool autorisé.

    Aucun appel de modèle. Chaque rôle est classé par le moteur de sélection
    parmi les seuls profils autorisés ; un profil autorisé peut ne recevoir
    aucun rôle. Garanties conservées : le garant (juge, sinon vérificateur,
    sinon synthèse) reste obligatoirement hors de la production ;
    personne ne vérifie sa propre synthèse ; le rédacteur a les capacités
    d'écriture validées. Le nombre de producteurs est le plus grand utile
    (plafond du parcours, spécialistes) qui tienne dans l'enveloppe d'appels :
    les producteurs facultatifs sont retirés d'abord, jamais un rôle obligatoire.

    Un profil auto-qualifié (`exploration.is_explorer`) ne tient qu'un rôle de
    candidat. ``explore`` (politique d'exploration active) lui réserve la
    dernière place d'un plan d'au moins trois producteurs tant qu'il n'est pas
    mesuré pour ce rôle : aucun appel de plus, deux producteurs établis restent.

    Un profil incapable de tenir les rôles du parcours reste autorisé mais non
    utilisé, avec son motif. Aucune capacité n'est accordée. ``drop_roleless``
    reste accepté pour les anciens appelants ; tous les choix suivent cette règle.
    """

    if methodology not in METHOD_SHAPES:
        raise SelectionError(f"parcours sans rôles multi-modèles : {methodology}")
    shape = METHOD_SHAPES[methodology]
    writer = methodology in WRITER_METHODS
    # Les propositions et contrôles rendent un résultat structuré ; le
    # rédacteur livre un artefact de code. Leurs contrats sont distincts.
    producer_caps = (*BASE_CAPABILITIES, *shape["producer"])
    synthesis_caps = (("read_workspace", *shape["synthesizer"]) if writer
                      else (*BASE_CAPABILITIES, *shape["synthesizer"]))
    role_caps = [producer_caps, synthesis_caps]
    if shape["judge"]:
        role_caps.append((*BASE_CAPABILITIES, "judge"))
    if shape["verifier"]:
        role_caps.append((*BASE_CAPABILITIES, "review"))
    pool = list(selected)
    if len(pool) < MIN_ROLE_PROFILES:
        raise SelectionError(
            f"ce parcours exige au moins {MIN_ROLE_PROFILES} profils compatibles pour "
            "ses rôles distincts ; un seul modèle peut être sélectionné pour un "
            "parcours sans comparaison ni vérification indépendante")
    if len(set(pool)) != len(pool):
        raise SelectionError("un même profil est autorisé plusieurs fois")
    roleless = [item for item in pool if all(
        _not_validated(profiles[item], needed) for needed in role_caps)]
    dropped: list[str] = []
    if roleless:
        dropped = [
            f"{item} ({', '.join(_not_validated(profiles[item], sorted(set().union(*role_caps))))} "
            "non validée(s))" for item in roleless]
        pool = [item for item in pool if item not in roleless]
        if len(pool) < MIN_ROLE_PROFILES:
            raise SelectionError(
                f"aucune répartition valide des rôles : après exclusion de "
                f"{', '.join(dropped)}, il reste {len(pool)} profil(s) capable(s) de ce "
                f"parcours ; il en faut au moins {MIN_ROLE_PROFILES} pour ses rôles distincts")
    ceiling = min(shape["max_producers"], max_producers or shape["max_producers"])
    if ceiling < 2 and not writer:
        raise SelectionError(
            f"ce parcours n'offre que {ceiling} tâche(s) parallèle(s) ici ; il en faut 2"
        )
    ranked = _role_rankings(pool, profiles, snapshot=snapshot, policy=policy,
                            constraints=constraints, task_type=task_type, base=())
    # Lecture calibrée (shadow) : chaque rôle lit les preuves du rôle qu'il
    # tient réellement. Les candidats d'un parcours d'écriture sont des
    # `architect_candidate` (approches comparées), pas des rédacteurs ; le
    # rédacteur lit ses outcomes sur le type de tâche du parcours.
    from execution_roles import ARCHITECT_CANDIDATE, WRITER
    from selection import resolve_policy

    calibrated = resolve_policy(policy).calibrated
    producer_role = ARCHITECT_CANDIDATE if writer and calibrated else None
    producers_ranked = ranked(task_type, producer_caps, diversity=True, role=producer_role)
    from exploration import MAX_EXPLORERS_PER_PLAN, is_explorer

    newcomers = {item for item in pool if is_explorer(profiles[item])}
    natural_order = list(producers_ranked)
    producers_ranked, exploration = _exploration_slot(
        producers_ranked, newcomers, ranked.decisions[-1] if ranked.decisions else {},
        explore=explore, slots=MAX_EXPLORERS_PER_PLAN)
    if newcomers:
        # Sans identité servie confirmée par le fournisseur, un résultat reste gardé
        # mais n'entre dans aucun classement (outcomes.unverified_identity) : dit ici.
        exploration["cannot_learn"] = sorted(
            item for item in newcomers if not identity_can_learn(profiles[item]))

    def established(items: list[str]) -> list[str]:
        # Garant, vérificateur et synthèse : jamais un profil auto-qualifié.
        return [item for item in items if item not in newcomers]

    judges = established(ranked("judge", (*BASE_CAPABILITIES, "judge"))) if shape["judge"] else []
    # Dans un parcours d'écriture, la synthèse EST le rédacteur : ses
    # outcomes de rédacteur sont la preuve pertinente.
    synthesizers = established(
        ranked(task_type if calibrated else "feature", synthesis_caps, role=WRITER)
        if writer else ranked("synthesis", synthesis_caps))
    verifiers = established(ranked("review", (*BASE_CAPABILITIES, "review"))) if shape["verifier"] else []
    guardians = judges if shape["judge"] else (verifiers if shape["verifier"] else synthesizers)

    def same_model(left, right):
        return model_identity(profiles[left]) == model_identity(profiles[right])

    def complete(producers: list[str], guardian: str, independent: bool) -> RolePlan | None:
        judge = guardian if shape["judge"] else None
        verifier = guardian if not shape["judge"] and shape["verifier"] else None
        if not shape["judge"] and not shape["verifier"]:
            synthesis_options = [guardian]
        else:
            synthesis_options = [item for item in synthesizers
                                 if verifier is None or not same_model(item, verifier)]
        if writer and len(producers) == 1:
            # Un rédacteur et un contrôleur : celui qui juge l'approche n'écrit pas,
            # et le candidat écrit lui-même son approche s'il en a les capacités.
            synthesis_options = sorted(
                (item for item in synthesis_options if not same_model(item, guardian)),
                key=lambda item: item != producers[0])
        for synthesizer in synthesis_options:
            if shape["judge"] and shape["verifier"]:
                # Un vérificateur hors production d'abord, puis le mieux classé ;
                # jamais celui qui a écrit la synthèse.
                able = [item for item in verifiers if not same_model(item, synthesizer)
                        and not any(same_model(item, author) for author in producers)]
                if not able:
                    continue
                verifier = able[0]
            elif verifier is not None and same_model(verifier, synthesizer):
                continue
            candidate = RolePlan(
                methodology, tuple(producers), judge, synthesizer, verifier, independent,
                not independent, allowed=tuple(selected),
            )
            excess = pool_excess(candidate, profiles)
            if excess is not None:
                # Crédits limités d'une interface (Codex) : la répartition suivante, jamais
                # un dépassement (réel, 2 nov. : 4 appels Codex pour une relecture).
                over_pool.append(excess)
                continue
            return candidate
        return None

    reserved = exploration.get("reserved")
    over_pool: list[str] = []

    def pick(candidates: list[str], count: int) -> list[str]:
        # La place d'exploration n'existe qu'à partir de trois producteurs : deux
        # producteurs établis restent toujours en production.
        chosen = candidates[:count]
        if reserved in chosen and count < 3:
            chosen = [item for item in candidates if item != reserved][:count]
        return chosen

    def build(count: int) -> RolePlan | None:
        # Le garant ne produit pas. Chaque garant possible est évalué avec les
        # meilleurs producteurs restants, et l'affectation est jugée globalement :
        # la somme des rangs de chacun dans le classement de SON rôle, sans
        # préférence fixe pour un rôle ni pour un modèle. Le meilleur juge n'est
        # donc plus sacrifié à un producteur à peine mieux classé. À égalité,
        # l'ordre d'avant (producteurs d'abord) départage.
        options = []
        for position, guardian in enumerate(guardians):
            candidates = [item for item in producers_ranked if not same_model(item, guardian)]
            if methodology not in SHARED_PRODUCER_METHODS:
                # Comparer des approches exige des modèles dont l'indépendance est
                # démontrée : une seule proposition par identité (réel, run f8d8e621 :
                # deux alternatives d'un même modèle ont convergé ; 2 nov. : GPT-5.6 Sol
                # et GPT-6.1 Sol via Codex, modèle servi non confirmé, comptent pour un).
                candidates = [item for index, item in enumerate(candidates)
                              if not any(same_model(item, earlier)
                                         for earlier in candidates[:index])]
            producers = pick(candidates, count)
            if count == 2 and len(producers) == 1 and methodology in SHARED_PRODUCER_METHODS:
                # Deux tâches complémentaires peuvent partager un producteur ;
                # leur contrôle reste attribué à un autre modèle.
                producers = producers * 2
            if len(producers) == count:
                order = tuple(sorted(producers_ranked.index(item) for item in producers))
                options.append((sum(order) + position, order, position, guardian, producers))
        for *_, guardian, producers in sorted(options, key=lambda item: item[:3]):
            plan = complete(producers, guardian, True)
            if plan is not None:
                return plan
        return None

    def search() -> tuple[RolePlan | None, RolePlan | None]:
        over = None
        for count in range(min(ceiling, max(2, len(producers_ranked))), 1, -1):
            found = build(count)
            if found is None:
                continue
            if invocation_limit is not None and \
                    found.model_invocations(max_producers) > invocation_limit:
                over = over or found
                continue
            return found, over
        if writer and over is None:
            # Écriture avec deux modèles seulement (aucune arène indépendante à deux
            # candidats) : un rédacteur, jugé par l'autre modèle, puis les commandes
            # officielles. Jamais un repli pour tenir un budget.
            found = build(1)
            if found is not None and invocation_limit is not None and \
                    found.model_invocations(max_producers) > invocation_limit:
                return None, found
            if found is not None:
                return found, over
        return None, over

    # Avec une place d'exploration : le plan n'est retenu que s'il place vraiment le
    # candidat sans perdre l'indépendance du plan obtenu sans elle ; sinon, le plan
    # sans exploration (ordre du moteur inchangé) s'applique.
    attempts = [(producers_ranked, reserved)]
    if reserved:
        attempts.append((natural_order, None))
    outcomes = []
    for producers_ranked, reserved in attempts:
        outcomes.append((producers_ranked, reserved, *search()))
    chosen = outcomes[-1]
    first = outcomes[0]
    if first[1] and first[2] is not None and first[1] in first[2].producers and (
            chosen[2] is None or first[2].independent or not chosen[2].independent):
        chosen = first
    producers_ranked, reserved, plan, over_budget = chosen
    if plan is not None:
        explorers = (reserved,) if reserved else ()
        if exploration.get("reserved") and not explorers:
            exploration = {**exploration, "reason": (
                "no plan of at least three producers keeps the guardian outside "
                "production with the slot: no exploration slot")}
        exploration = {**exploration, "placed": bool(explorers)}
        trace = assignment_trace(
            plan, shape, producers_ranked=producers_ranked,
            synthesizers=synthesizers, guardians=guardians,
            count_limit=ceiling, invocation_limit=invocation_limit,
            parallel_tasks=max_producers)
        if newcomers:
            trace["exploration"] = exploration
        if dropped:
            trace["excluded_from_method"] = dropped
        return RolePlan(**{
            **asdict(plan), "explorers": explorers,
            "explanation": _explain(
                methodology, profiles, selected, plan.producers, plan.judge,
                plan.synthesizer, plan.verifier, plan.independent, task_type,
                policy_name=getattr(policy, "name", policy) or "quality_first",
            ) + tuple(
                f"Exploration : {item} (auto-qualifié, non mesuré pour ce rôle) occupe "
                "une place de candidat, sans appel de plus ; jamais juge, vérificateur "
                "ni rédacteur." for item in explorers) + tuple(
                f"Apprentissage impossible pour {item} : identité servie non confirmée "
                "par le fournisseur sur ce chemin ; ses résultats sont gardés mais "
                "exclus des classements." for item in explorers
                if item in exploration.get("cannot_learn", ())) + tuple(
                f"Exclu de ce parcours : {item} — ne peut y tenir aucun rôle ; ni vérifié "
                "ni appelé." for item in dropped) + _evidence_basis(
                ranked.decisions, methodology, plan.judge, profiles=profiles,
                inherited=ranked.inherited),
            "decisions": tuple(ranked.decisions),
            "trace": trace,
        })
    if over_budget is not None:
        error = SelectionError(
            "budget insuffisant : même réduit à "
            f"{'1 producteur' if len(over_budget.producers) == 1 else '2 producteurs'}, "
            "ce parcours demande au "
            f"moins {over_budget.model_invocations(max_producers)} appels de modèle, "
            f"l'enveloppe en autorise {invocation_limit}. Aucun rôle obligatoire n'est "
            "retiré : relève la limite « run.invocations » dans governor.json."
        )
        error.needed = over_budget.model_invocations(max_producers)  # plafond utilisateur
        raise error
    if over_pool:
        # Aucune répartition ne tient le plafond d'appels d'une interface : refus avant
        # tout appel, jamais un dépassement silencieux ni un contrôle retiré.
        raise SelectionError(
            "plafond d'appels par lancement : aucune répartition des rôles ne le respecte ("
            + "; ".join(dict.fromkeys(over_pool)) + "). Aucun rôle obligatoire n'est "
            "retiré : relève « quota.max_invocations » du profil, ou ajoute un modèle "
            "d'une autre interface.")
    distinct = len({model_identity(profiles[item]) for item in pool})
    # Réel (1er nov., run f8d8e621) : deux alternatives d'un même modèle ont convergé et le
    # vérificateur indépendant a refusé la synthèse (exploration par exécutants distincts
    # exigée) — 9 appels pour rien. Comparer des solutions de modèles différents ET les
    # faire vérifier par un modèle qui n'en a produit aucune demande trois modèles.
    three = (f" Ce parcours compare des solutions de modèles différents puis les fait "
             f"vérifier par un modèle qui n'en a produit aucune : il faut trois modèles "
             f"distincts, ton pool en a {distinct}. Options : ajouter un modèle qualifié à "
             "l'équipe, ou la réponse d'un modèle vérifiée par l'autre (/how ou /why sur le code, "
             "/review pour relire une proposition)"
             if methodology in {"arena", "architect"} and distinct < 3 else "")
    merged = sorted(item for item in pool if model_identity(profiles[item])[0] == "unconfirmed"
                    and sum(model_identity(profiles[other]) == model_identity(profiles[item])
                            for other in pool if profiles[other].get("model")
                            != profiles[item].get("model")))
    if three and merged:
        # Le dire : sinon « 2 modèles » contredit un pool qui en nomme trois.
        three += (f". {', '.join(merged)} : modèles demandés au même fournisseur sans "
                  "confirmation du modèle servi — leur indépendance n'est pas démontrée, "
                  "ils comptent pour un")
    raise SelectionError(_infeasible_reason(pool, profiles, shape, 2) +
                         " ; vérification indépendante obligatoire : aucun modèle ne peut "
                         "certifier sa propre production. Sélectionnez un modèle compatible "
                         "supplémentaire ou un parcours adapté." + three)


def drop_explorers(plan: RolePlan, unavailable: Sequence[str]) -> RolePlan:
    """Retire du plan les candidats d'exploration indisponibles (retour sûr).

    Seule la place réservée est concernée : elle ne laisse jamais moins de deux
    producteurs établis, et aucun autre rôle n'est déplacé.
    """
    from dataclasses import replace

    gone = set(unavailable) & set(plan.explorers)
    if not gone:
        return plan
    trace = dict(plan.trace or {})
    if "exploration" in trace:
        trace["exploration"] = {**trace["exploration"], "placed": False,
                                "dropped": sorted(gone),
                                "reason": "unavailable at the connection check"}
    producers = tuple(item for item in plan.producers if item not in gone)
    note = (f"Exploration : {', '.join(sorted(gone))} indisponible au contrôle de connexion, "
            f"retiré ; candidats : {', '.join(producers)}.")
    return replace(plan, producers=producers,
                   explorers=tuple(item for item in plan.explorers if item not in gone),
                   trace=trace, explanation=(*plan.explanation, note))


def identity_can_learn(profile: Mapping[str, Any]) -> bool:
    """Un profil auto-qualifié peut-il produire des mesures comptées ?

    Seulement si sa qualification a obtenu la déclaration du fournisseur (en-tête de la
    réponse d'inférence). Une autorisation de l'opérateur n'en tient jamais lieu. Les
    profils configurés (non auto-qualifiés) gardent la règle de chaque appel.
    """
    options = profile.get("options") or {}
    if not options.get("auto_qualified"):
        return True
    return (options.get("auto_qualification") or {}).get("served_identity") \
        == "provider_confirmed"


def _exploration_slot(producers_ranked: list[str], newcomers: set[str],
                      decision: Mapping[str, Any], *, explore: bool,
                      slots: int) -> tuple[list[str], dict[str, Any]]:
    """Place réservée d'un profil auto-qualifié non mesuré : la troisième.

    Un profil auto-qualifié MESURÉ pour ce rôle garde son rang : ses mesures le
    classent. Exploration inactive, l'ordre du moteur reste tel quel.
    """
    if not newcomers:
        return producers_ranked, {}
    sufficiency = {str(merit.get("profile_id")): merit.get("data_sufficiency")
                   for merit in decision.get("merits") or ()}
    unmeasured = [item for item in producers_ranked
                  if item in newcomers and sufficiency.get(item) != "measured"]
    info: dict[str, Any] = {
        "enabled": explore, "candidates": sorted(newcomers),
        "measured": sorted(newcomers - set(unmeasured)), "reserved": None,
        "rule": "one unmeasured auto-qualified profile takes the third producer slot; "
                "never judge, verifier, synthesis or writer",
    }
    if not explore:
        info["reason"] = "exploration policy inactive: no reserved slot"
        return producers_ranked, info
    chosen = unmeasured[:slots]
    if not chosen:
        info["reason"] = "no unmeasured auto-qualified profile to explore"
        return producers_ranked, info
    info["reserved"] = chosen[0]
    kept = [item for item in producers_ranked if item not in chosen]
    position = min(2, len(kept))
    return kept[:position] + chosen + kept[position:], info


ASSIGNMENT_RULES = (
    "guardian (judge, else verifier, else synthesis) must stay outside production",
    "the assignment with the lowest total rank (each profile ranked within its own role) "
    "is kept; producers-first order breaks ties",
    "nobody verifies its own synthesis",
    "a writer needs validated write capabilities",
    "optional producers are removed first to fit the invocation envelope; never a mandatory role",
)


def assignment_trace(plan: RolePlan, shape: Mapping[str, Any], *,
                     producers_ranked: Sequence[str], synthesizers: Sequence[str],
                     guardians: Sequence[str], count_limit: int,
                     invocation_limit: int | None, parallel_tasks: int | None) -> dict[str, Any]:
    """Trace d'une répartition : ordre du sélecteur, retenu, motif de chaque écart.

    Rien n'est recalculé : les motifs découlent des contraintes de `plan_roles`
    appliquées au plan retenu.
    """
    guardian_slot = "judge" if shape["judge"] else ("verifier" if shape["verifier"]
                                                    else "synthesizer")

    def skipped(ranking: Sequence[str], chosen: Sequence[str], reason) -> list[dict[str, str]]:
        # Seuls les profils mieux classés que le dernier retenu sont expliqués.
        last = max((ranking.index(item) for item in chosen if item in ranking), default=-1)
        return [{"profile_id": item, "reason": reason(item)}
                for item in ranking[:last + 1] if item not in chosen]

    def producer_reason(item: str) -> str:
        if item == getattr(plan, guardian_slot):
            return f"holds the {guardian_slot} role: guardian stays outside production"
        return (f"beyond the producer count {len(plan.producers)} "
                f"(ceiling {count_limit}, envelope {invocation_limit})")

    def guardian_reason(item: str) -> str:
        reasons = []
        if item == plan.synthesizer and guardian_slot != "synthesizer":
            reasons.append("wrote the synthesis: nobody verifies its own synthesis")
        if item in plan.producers:
            reasons.append("producer in this plan: the assignment with the lowest total "
                           "rank across roles keeps it producing")
        return "; ".join(reasons) or "an equally valid guardian ranked higher was kept"

    def synthesis_reason(item: str) -> str:
        if item in (plan.verifier, plan.judge):
            return "holds the guardian role: nobody verifies its own synthesis"
        return "not retained by the assignment constraints"

    roles: dict[str, Any] = {
        "producers": {"ranked": list(producers_ranked), "selected": list(plan.producers),
                      "skipped": skipped(producers_ranked, plan.producers, producer_reason)},
    }
    if shape["judge"]:
        roles["judge"] = {"ranked": list(guardians), "selected": plan.judge,
                          "skipped": skipped(guardians, [plan.judge], guardian_reason)}
    if plan.verifier is not None:
        ranking = list(guardians) if guardian_slot == "verifier" else []
        roles["verifier"] = {"ranked": ranking, "selected": plan.verifier,
                             "skipped": skipped(ranking, [plan.verifier], guardian_reason)}
    roles["synthesizer"] = {"ranked": list(synthesizers), "selected": plan.synthesizer,
                            "skipped": skipped(synthesizers, [plan.synthesizer],
                                               synthesis_reason)}
    cost = sum(producers_ranked.index(item) for item in plan.producers
               if item in producers_ranked)
    guardian = getattr(plan, guardian_slot)
    if guardian in guardians:
        cost += list(guardians).index(guardian)
    return {
        "kind": "role_assignment", "methodology": plan.methodology,
        "assignment_rank_total": cost,
        "allowed": list(plan.allowed), "independent": plan.independent,
        "guardian_role": guardian_slot, "rules": list(ASSIGNMENT_RULES),
        "invocations": plan.model_invocations(parallel_tasks),
        "invocation_limit": invocation_limit, "roles": roles,
    }


# Clé de classement des unités Swarm : le routeur les classe par identifiant
# d'unité (routing._ranked), qui ne porte aucune mesure de rôle.
SWARM_UNIT_KEY = "swarm-unit"
SHADOW_ROLES = ("producers", "judge", "synthesizer", "verifier", "writer")


def _shadow_decisions(decisions: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Preuves réellement lues par chaque classement, et leur incertitude."""
    summary = []
    for decision in decisions:
        evidence = []
        for merit in decision.get("merits", ()):
            found = merit.get("evidence") or {}
            evidence.append({
                "profile_id": merit.get("profile_id"),
                "sufficiency": merit.get("data_sufficiency"),
                "dimension": found.get("dimension"), "key": found.get("key"),
                "successes": found.get("successes"),
                "attempts": None if not found else
                (found.get("successes") or 0) + (found.get("task_failures") or 0),
                "quality_interval": merit.get("quality_interval"),
            })
        summary.append({
            "role_key": decision.get("role_key"), "ranked": list(decision.get("ranked", ())),
            "confidence": decision.get("confidence"),
            "leader_separated": decision.get("leader_separated"),
            **({"order_basis": decision["order_basis"]} if decision.get("order_basis") else {}),
            "excluded": [dict(item) for item in decision.get("excluded", ())],
            "evidence": evidence,
        })
    return summary


def _swarm_workers(
    selected: Sequence[str], profiles: Mapping[str, Mapping[str, Any]], *,
    task_type: str, snapshot: Any, policy: Any, constraints: Mapping[str, Any] | None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Unités Swarm : rédacteurs (capacités d'écriture validées) et lecteurs."""
    ranked = _role_rankings(list(selected), profiles, snapshot=snapshot, policy=policy,
                            constraints=constraints, task_type=task_type)
    plan = {"methodology": "swarm",
            "writers": ranked(SWARM_UNIT_KEY, WRITE_CAPABILITIES),
            "readers": ranked(SWARM_UNIT_KEY, ())}
    return plan, _shadow_decisions(ranked.decisions)


def shadow_role_plan(
    selected: Sequence[str], profiles: Mapping[str, Mapping[str, Any]], *,
    task_type: str, methodology: str = "arena", snapshot: Any = None,
    policy: Any = None, constraints: Mapping[str, Any] | None = None,
    max_producers: int | None = None,
) -> dict[str, Any]:
    """Plan actif et plan en lecture calibrée, côte à côte ; rien n'est appliqué.

    Le plan actif reste la décision opérationnelle. Le plan shadow dit ce que
    la lecture calibrée choisirait ; un écart est une hypothèse à valider,
    pas une amélioration démontrée. Chaque lecture rend aussi les preuves
    qu'elle a lues (``decisions``).
    """
    from selection import calibrated_policy

    if methodology == "swarm":
        common_swarm = dict(task_type=task_type, snapshot=snapshot, constraints=constraints)
        active, active_decisions = _swarm_workers(selected, profiles, policy=policy,
                                                  **common_swarm)
        shadow, shadow_decisions = _swarm_workers(
            selected, profiles, policy=calibrated_policy(policy), **common_swarm)
        roles = ("writers", "readers")
        return {"methodology": methodology, "task_type": task_type, "applied": False,
                "roles": list(roles), "active": active, "shadow": shadow,
                "shadow_error": None,
                "changed_roles": [name for name in roles if active[name] != shadow[name]],
                "decisions": {"active": active_decisions, "shadow": shadow_decisions},
                "note": "Swarm classe ses unités par identifiant d'unité : aucune mesure "
                        "de rôle n'y est lue, seules capacités, fiabilité et déclaratif."}
    common = dict(task_type=task_type, methodology=methodology, snapshot=snapshot,
                  constraints=constraints, max_producers=max_producers)
    active_plan = plan_roles(selected, profiles, policy=policy, **common)
    active = active_plan.as_assignment()
    shadow_decisions: list[dict[str, Any]] = []
    try:
        shadow_plan = plan_roles(selected, profiles, policy=calibrated_policy(policy), **common)
        shadow: dict[str, Any] | None = shadow_plan.as_assignment()
        shadow_decisions = _shadow_decisions(shadow_plan.decisions)
        error = None
    except SelectionError as problem:
        shadow, error = None, str(problem)
    changed = [] if shadow is None else [
        name for name in SHADOW_ROLES if active[name] != shadow[name]
    ]
    return {"methodology": methodology, "task_type": task_type, "applied": False,
            "roles": list(SHADOW_ROLES),
            "active": active, "shadow": shadow, "shadow_error": error,
            "changed_roles": changed,
            "decisions": {"active": _shadow_decisions(active_plan.decisions),
                          "shadow": shadow_decisions}}


def _infeasible_reason(selected, profiles, shape, producer_count) -> str:
    needs = [(f"{producer_count} productions parallèles",
              (*BASE_CAPABILITIES, *shape["producer"]))]
    if shape["verifier"]:
        needs.append(("la vérification", (*BASE_CAPABILITIES, "review")))
    if shape["judge"]:
        needs.append(("le jugement", (*BASE_CAPABILITIES, "judge")))
    writer = "write_code" in shape["synthesizer"]
    needs.append(("l'écriture du code" if writer else "la synthèse",
                  (*(("read_workspace",) if writer else BASE_CAPABILITIES),
                   *shape["synthesizer"])))
    details = []
    for label, caps in needs:
        able_selected = [item for item in selected if not _not_validated(profiles[item], caps)]
        wanted = producer_count if "parallèles" in label else 1
        if len(able_selected) >= wanted:
            continue
        able = sorted(item for item in profiles if not _not_validated(profiles[item], caps))
        details.append(
            f"{label} exige la capacité « {', '.join(caps)} » validée sur "
            f"{wanted} profil(s) autorisé(s), {len(able_selected)} l'ont"
            + (f" — profils qui l'ont : {', '.join(able)}" if able else
               " — aucun profil configuré ne l'a")
        )
    return "aucune répartition valide des rôles" + "".join(f" ; {item}" for item in details)


def _evidence_basis(decisions: Any, methodology: str, judge: str | None, *,
                    profiles: Mapping[str, Mapping[str, Any]] | None = None,
                    inherited: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """Ce qui fonde réellement le classement : mesures, ou notes déclarées (router.json).

    Une note déclarée n'est jamais présentée comme une mesure ; sans mesure suffisante,
    la prudence est dite (relecture indépendante du changement livré)."""

    def field_of(item: Any, name: str) -> Any:
        return item.get(name) if isinstance(item, Mapping) else getattr(item, name, None)

    unmeasured = sorted({str(field_of(item, "role")) for item in decisions or ()
                         if field_of(item, "confidence") == "insufficient_data"})
    measured = sorted({str(field_of(item, "role")) for item in decisions or ()
                       if field_of(item, "confidence") not in (None, "insufficient_data")})
    lines = []
    if unmeasured:
        lines.append(
            f"Fondement : mesures de qualité insuffisantes pour {', '.join(unmeasured)} — "
            "classement sur la fiabilité mesurée des fournisseurs, puis sur des notes "
            "déclarées à la main (router.json), qui ne sont PAS des mesures.")
    if measured:
        lines.append(f"Mesuré : {', '.join(measured)} (preuves de performance enregistrées).")
    for item in decisions or ():
        # Un seul modèle mesuré face à d'autres jamais mesurés : pas une comparaison.
        leader = field_of(item, "selected")
        others = [other for other in field_of(item, "unmeasured_competitors") or ()
                  if profiles is None or leader not in profiles or other not in profiles
                  or not _same_declared_model(profiles[other], profiles[leader])]
        if leader and others:
            lines.append(
                f"Non comparatif ({field_of(item, 'role')}) : {leader} a des mesures, "
                f"{', '.join(others)} aucune — l'ordre traduit une absence de preuve, pas "
                "une supériorité démontrée.")
        scarce = sorted({str(field_of(merit, "profile_id")) for merit in field_of(item, "merits") or ()
                         if field_of(merit, "scarce") or field_of(merit, "scarce_credits")})
        if scarce and len(field_of(item, "merits") or ()) > len(scarce):
            line = (f"Crédits limités : {', '.join(scarce)} — à qualité non départagée par "
                    "une mesure, ils passent après les autres (ressource à épargner, "
                    "déclarée ; ni une note ni une mesure).")
            if line not in lines:
                lines.append(line)
        for merit in field_of(item, "merits") or ():
            origin = field_of(merit, "measured_from")
            if origin:
                lines.append(f"Mesure de banc de {origin} reprise pour "
                             f"{field_of(merit, 'profile_id')} (même modèle, aucune mesure "
                             "propre) : mesurée sur ce modèle, pas sur ce profil.")
        order = field_of(item, "order_basis") or {}
        if order.get("rule") == "tie_break" and len(order.get("tier") or ()) >= 2:
            lines.append(f"Égalité ({field_of(item, 'evidence_role') or field_of(item, 'role')}) : "
                         "aucun écart significatif entre "
                         f"{', '.join(order['tier'])} ; départagés par "
                         f"{order.get('decided_by')}, pas par une supériorité démontrée.")
    for item, origin in sorted((inherited or {}).items()):
        lines.append(f"Notes déclarées de {origin} reprises pour {item} (même modèle, aucune "
                     "note propre) : déclarées, pas mesurées.")
    if unmeasured and methodology in WRITER_METHODS and judge:
        lines.append(f"Prudence : {judge} relit le changement livré contre ta demande "
                     "(exigences remplies, non remplies, incertaines) avant toute approbation.")
    return tuple(dict.fromkeys(lines))


def _explain(methodology, profiles, selected, producers, judge, synthesizer,
             verifier, independent, task_type, *, policy_name="quality_first") -> tuple[str, ...]:
    families = ", ".join(sorted({str(profiles[item].get("family")) for item in producers}))
    # Une seule approche d'écriture : ni proposition ni juge de comparaison ne seront
    # lancés (RolePlan.proportionate_writer) ; le plan affiché dit ce qui s'exécutera.
    direct = methodology in WRITER_METHODS and len(producers) == 1 and judge is not None
    roles = ({synthesizer} if direct else {*producers, synthesizer}) \
        | ({judge, verifier} - {None})
    unused = [item for item in selected if item not in roles]
    lines = [
        f"Pool autorisé : {', '.join(selected)} — chaque rôle classé par le moteur de "
        f"sélection (politique {policy_name})."
        + (f" Sans rôle : {', '.join(unused)} (ni vérifié ni appelé)." if unused else ""),
        ("Méthode proportionnée : une seule approche — ni proposition ni juge de "
         "comparaison ; un rédacteur, puis une relecture indépendante par un autre modèle."
         if direct else
         f"{PRODUCER_LABELS[methodology]} : {', '.join(producers)} — familles {families} "
         f"(tâche « {task_type} »)."),
    ]
    if judge is not None and not direct:
        lines.append(
            f"Juge : {judge} — "
            + ("tenu hors des propositions pour juger en toute indépendance." if independent
               else "ATTENTION : a aussi produit une proposition ; jugement non entièrement "
                    "indépendant (propositions anonymisées).")
        )
    lines.append(f"{SYNTHESIS_LABELS.get(methodology, 'Synthèse')} : {synthesizer}"
                 + (" — capacités d'écriture validées." if methodology in WRITER_METHODS
                    else "."))
    if verifier is None and methodology not in WRITER_METHODS:
        lines.append("Vérification : aucune vérification modèle dans ce parcours.")
    elif verifier is None and judge is not None:
        lines.append("Vérification : commandes officielles du projet (tests), puis relecture "
                     f"de conformité du changement livré contre ta demande par {judge}.")
    elif verifier is None:
        lines.append("Vérification : commandes officielles du projet (tests), pas un modèle.")
    else:
        only = sum(_has(profiles[item], ("review",)) for item in selected) == 1
        lines.append(
            f"Vérification : {verifier} — capacité « review » validée"
            + (" (seul profil autorisé à l'avoir)" if only else "")
            + " ; ne vérifie pas sa propre synthèse"
            + ("." if judge is not None or independent
               else " ; ATTENTION : a aussi produit une partie du travail vérifié.")
        )
    if judge is not None and judge == verifier:
        lines.append(
            "Note : le même profil juge puis vérifie la synthèse bâtie sur son jugement."
        )
    if not independent:
        lines.append(
            "Revue croisée : aucun profil ne reste hors de la production ; "
            + ("le code est jugé par un modèle puis vérifié par les commandes du projet."
               if verifier is None else
               "synthèse et vérification sont confiées à deux modèles différents.")
        )
    return tuple(lines)


def run_invocation_limit(runtime_root: str | Path) -> int:
    """Enveloppe d'appels d'un run, lue sans créer de base (governor.json ou défaut)."""

    from governor import DEFAULT_LIMITS

    path = Path(runtime_root) / "governor.json"
    config = json.loads(path.read_text()) if path.exists() else DEFAULT_LIMITS
    return int(config["run"]["invocations"])


def budget_problem(plan: RolePlan, limit: int, *, parallel_tasks: int | None = None) -> str | None:
    """Refus expliqué si l'enveloppe ne couvre pas tous les rôles choisis."""

    needed = plan.model_invocations(parallel_tasks)
    if needed <= limit:
        return None
    return (
        f"budget insuffisant : ce parcours demande au moins {needed} appels de modèle "
        f"pour les rôles planifiés, l'enveloppe d'un run en autorise {limit}. "
        "Aucun rôle obligatoire n'est retiré : relève la limite « run.invocations » "
        "dans governor.json."
    )


def render_role_plan(plan: RolePlan) -> list[str]:
    return [f"PLAN DES RÔLES ({plan.methodology})", *(f"  {line}" for line in plan.explanation)]
