"""Autorisation par fournisseur, sélection interne par profil.

L'utilisateur autorise des fournisseurs ; Potato développe ce choix vers les
profils QUALIFIÉS de ces fournisseurs, puis le moteur actuel choisit le profil
précis de chaque rôle. Les profils restent l'unité de qualification, de mesure
et de scoring : cette couche ne définit que le pool autorisé.

Le fournisseur d'un profil se lit dans sa configuration, jamais dans son nom :
`provider` s'il est déclaré, sinon `family`, sinon `adapter`. Un fournisseur
ajouté par configuration apparaît donc sans changer ce module. Les libellés
affichés (`options.provider_label`, `options.model_label`) sont facultatifs.
"""

from __future__ import annotations

from typing import Any, Callable, Mapping, Sequence

from model_selection import (
    MAX_SELECTION, MIN_SELECTION, SelectionError, configured_profiles, parse_selection,
)


class ProvidersArgument(str):
    """Pool issu de --providers, déjà développé en profils : son origine reste lisible."""

    source = "providers_explicit"


def fully_validated(profile: Mapping[str, Any]) -> bool:
    """Admis ET modèle servi confirmé par le fournisseur (voir model_selection)."""
    from model_selection import served_identity_confirmed

    return served_identity_confirmed(profile)


def admitted_not_validated(profiles: Mapping[str, Mapping[str, Any]],
                           chosen: Sequence[str]) -> list[str]:
    """Profils auto-qualifiés admis des fournisseurs choisis, gardés hors de l'équipe."""
    wanted = {item.casefold() for item in chosen}
    return sorted(item for item, profile in profiles.items()
                  if (profile.get("options") or {}).get("auto_qualified")
                  and (profile.get("options") or {}).get("available", True)
                  and provider_key(profile).casefold() in wanted
                  and not fully_validated(profile))


def awaiting_adoption(profiles: Mapping[str, Mapping[str, Any]], chosen: Sequence[str],
                      adopted: Sequence[str] = ()) -> list[str]:
    """Profils qualifiés des fournisseurs choisis qui attendent l'adoption de l'utilisateur."""
    wanted = {item.casefold() for item in chosen}
    return [item["id"] for item in configured_profiles(profiles)
            if item["qualified"] and item["id"] not in set(adopted)
            and (profiles[item["id"]].get("options") or {}).get("adoption_required")
            and provider_key(profiles[item["id"]]).casefold() in wanted]


def provider_key(profile: Mapping[str, Any]) -> str:
    for field in ("provider", "family", "adapter"):
        value = profile.get(field)
        if isinstance(value, str) and value:
            return value
    raise SelectionError(f"profil sans fournisseur identifiable : {profile.get('id')}")


def _option(profile: Mapping[str, Any], name: str) -> str | None:
    value = (profile.get("options") or {}).get(name)
    return value if isinstance(value, str) and value else None


def model_label(profile: Mapping[str, Any]) -> str:
    return _option(profile, "model_label") or str(profile.get("model"))


def providers(profiles: Mapping[str, Mapping[str, Any]], *,
              admitted: bool = False,
              adopted: Sequence[str] | None = None) -> list[dict[str, Any]]:
    """Fournisseurs ayant au moins un profil qualifié, avec ces seuls profils.

    Un profil non qualifié ou indisponible n'entre jamais dans un pool, même si
    son fournisseur est autorisé. Plusieurs profils d'un même fournisseur
    restent distincts : aucune déduplication par famille ni par modèle.

    `admitted` : l'équipe durable (fournisseurs autorisés une fois pour toutes) prend
    aussi les profils auto-qualifiés encore admis de ces fournisseurs. Ils n'y tiennent
    que les rôles que leur qualification a prouvés, et sortent seuls à son expiration.

    `adopted` : un profil du catalogue marqué `adoption_required` (modèle nouvellement
    qualifié) n'entre dans un pool par fournisseur que si l'utilisateur l'a adopté dans
    son équipe (`potato team set --adopt`, confirmé par son code) ; sinon, nommé seulement.
    """
    grouped: dict[str, dict[str, Any]] = {}
    for item in configured_profiles(profiles):
        if not item["qualified"]:
            continue
        profile = profiles[item["id"]]
        options = profile.get("options") or {}
        auto = bool(options.get("auto_qualified"))
        if auto and not admitted and options.get("join_provider_pools") is not True:
            # Un profil auto-qualifié ne rejoint pas un pool --providers d'une commande :
            # il n'est utilisable que nommé explicitement (--models) ou par l'équipe.
            continue
        if options.get("adoption_required") and item["id"] not in set(adopted or ()):
            # Contrat produit : préparer l'ajout, jamais l'activer sans l'utilisateur.
            continue
        if auto and admitted and not fully_validated(profile):
            # Contrat produit (2 nov.) : un modèle dont l'identité servie n'est pas
            # confirmée n'est jamais présenté comme validé ni ajouté en silence.
            continue
        key = provider_key(profile)
        group = grouped.setdefault(key, {"key": key, "label": None, "profiles": []})
        group["profiles"].append(item["id"])
        # Libellé déterministe : celui du premier profil (par id) qui en déclare un ;
        # un profil auto-qualifié ne renomme pas le fournisseur.
        group["label"] = group["label"] or (None if auto else _option(profile, "provider_label"))
    for group in grouped.values():
        group["label"] = group["label"] or group["key"]
        group["models"] = [model_label(profiles[item]) for item in group["profiles"]]
    return sorted(grouped.values(), key=lambda group: (group["label"].casefold(), group["key"]))


def expand_providers(chosen: Sequence[str], profiles: Mapping[str, Mapping[str, Any]], *,
                     maximum: int | None = MAX_SELECTION, admitted: bool = False,
                     adopted: Sequence[str] | None = None) -> list[str]:
    """Fournisseurs choisis → pool de profils, validé exactement comme `--models`.

    Le pool est dans l'ordre canonique des profils configurés : le même que
    si l'utilisateur avait passé ces profils un à un.
    """
    available = providers(profiles, admitted=admitted, adopted=adopted)
    index = {}
    for group in available:
        index[group["key"].casefold()] = group
        index[group["label"].casefold()] = group
    wanted = [item.strip() for item in chosen if item.strip()]
    unknown = [item for item in wanted if item.casefold() not in index]
    if unknown:
        raise SelectionError(
            f"fournisseur(s) inconnu(s) ou sans profil qualifié : {', '.join(unknown)} ; "
            f"fournisseurs disponibles : {', '.join(group['label'] for group in available)}"
        )
    groups = list({id(index[item.casefold()]): index[item.casefold()] for item in wanted}.values())
    allowed = {profile_id for group in groups for profile_id in group["profiles"]}
    pool = [item["id"] for item in configured_profiles(profiles) if item["id"] in allowed]
    if len(pool) < MIN_SELECTION:
        names = ", ".join(group["label"] for group in groups)
        raise SelectionError(
            f"pool insuffisant : {names} ne donne(nt) que {len(pool)} profil(s) qualifié(s) "
            f"({', '.join(pool) or 'aucun'}) ; autorise au moins {MIN_SELECTION} profil. "
            "La compatibilité des rôles sera vérifiée avant le lancement."
        )
    return parse_selection(",".join(pool), profiles, maximum=maximum)


def parse_providers(raw: str, profiles: Mapping[str, Mapping[str, Any]], *,
                    maximum: int | None = MAX_SELECTION) -> list[str]:
    return expand_providers(str(raw).split(","), profiles, maximum=maximum)


def render_pool(pool: Sequence[str], profiles: Mapping[str, Mapping[str, Any]]) -> list[str]:
    lines = ["Pool autorisé :"]
    for group in providers(profiles, admitted=True, adopted=pool):
        chosen = [item for item in group["profiles"] if item in pool]
        if chosen:
            lines.append(f"- {group['label']}: "
                         + ", ".join(_pool_label(profiles[item]) for item in chosen))
    return lines


def _pool_label(profile: Mapping[str, Any]) -> str:
    """Un profil auto-qualifié dit ses limites : rôles prouvés et date d'expiration."""
    options = profile.get("options") or {}
    if not options.get("auto_qualified"):
        return model_label(profile)
    roles = ("écriture" if (profile.get("capabilities") or {}).get("write_code") == "validated"
             else "lecture et vérification seulement")
    expires = str((options.get("auto_qualification") or {}).get("expires_at") or "?")[:10]
    return f"{model_label(profile)} (qualifié par Polvito : {roles}, jusqu'au {expires})"


def interactive_provider_selection(
    profiles: Mapping[str, Mapping[str, Any]],
    *,
    read: Callable[[str], str] = input,
    write: Callable[[str], None] = print,
    attempts: int = 3,
    maximum: int | None = MAX_SELECTION,
) -> list[str]:
    """Menu numéroté des fournisseurs. Fin de saisie = refus net."""
    listed = providers(profiles)
    write("Quels fournisseurs Polvito peut-il utiliser pour ce run ?")
    write("Polvito choisira lui-même le modèle de chaque rôle parmi leurs profils qualifiés.")
    for number, group in enumerate(listed, 1):
        write(f"[{number}] {group['label']}")
        write(f"    {', '.join(group['models'])}")
    for _ in range(attempts):
        try:
            answer = read("Sélection (ex. 1,2,3) : ")
        except EOFError as error:
            raise SelectionError("aucune sélection saisie") from error
        try:
            numbers = [int(item) for item in answer.replace(" ", "").split(",") if item]
            if not numbers or any(number < 1 or number > len(listed) for number in numbers):
                raise IndexError
            if len(set(numbers)) != len(numbers):
                raise ValueError("un même fournisseur est choisi plusieurs fois")
            pool = expand_providers([listed[number - 1]["key"] for number in numbers],
                                    profiles, maximum=maximum)
        except (ValueError, IndexError) as error:
            write(f"Sélection refusée : {str(error) or 'numéro hors liste'}")
            continue
        for line in render_pool(pool, profiles):
            write(line)
        return pool
    raise SelectionError("trop de sélections invalides")
