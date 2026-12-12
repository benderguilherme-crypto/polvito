"""Équipe durable : les fournisseurs que l'utilisateur autorise, une fois pour toutes.

L'utilisateur choisit à la configuration initiale les fournisseurs d'IA que Potato peut
utiliser, sa priorité (qualité, équilibre, économie) et, s'il le veut, un plafond
d'appels par lancement. Ce choix est rangé dans le runtime (`team.json`) et sert de
pool par défaut à chaque commande et à chaque conversation : plus besoin de redonner
`--models` à chaque demande.

Ce que l'équipe n'est pas :
- une autorisation d'écrire, de commiter ou de publier : chaque « oui » reste demandé ;
- un pouvoir de Potato : il n'y ajoute jamais un fournisseur (aucun changement
  automatique, même pour un modèle nouvellement découvert) ;
- une contrainte sur un choix explicite : `--models`/`--providers` d'une commande
  priment pour ce lancement, sans modifier l'équipe.

Les fournisseurs sont développés au moment de l'usage vers leurs profils QUALIFIÉS,
par le mécanisme existant (`provider_selection.expand_providers`) : un fournisseur qui
n'a plus de profil qualifié rend l'équipe inutilisable, dit pourquoi, et rien n'est
remplacé en silence. Chaque version remplacée reste dans l'historique du fichier.

Un fournisseur autorisé n'est pas un seul modèle (contrat produit, docs/CONTRAT-PRODUIT.md) :
ses profils auto-qualifiés encore admis ET dont le modèle servi est confirmé par le
fournisseur entrent dans le pool, dans les seuls rôles que leur qualification a prouvés.
Sans cette confirmation, le modèle reste hors de l'équipe et c'est dit (`describe`).
Leur admission expire d'elle-même ; la renouveler, ou adopter un modèle non pleinement
validé, reste la décision de l'utilisateur.
"""

from __future__ import annotations

import json
import os
import secrets
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from team_approval import (APPROVAL_TTL_SECONDS, PENDING_FILE, _new_code, approve, change_text,
                           pending, propose)

TEAM_FILE = "team.json"
FORMAT = 1
SOURCE = "team_config"
# Priorité de l'utilisateur → politique du moteur de sélection existant (selection.py).
PRIORITIES = {"quality": "quality_first", "balanced": "balanced", "cost": "cost_first"}
PRIORITY_LABELS = {"quality_first": "qualité d'abord", "balanced": "équilibre qualité/coût",
                   "cost_first": "économie (une arène seulement si tu la demandes)"}
MAX_HISTORY = 20


class TeamError(ValueError):
    """Fichier d'équipe illisible ou équipe inutilisable : jamais ignoré en silence."""


class TeamArgument(str):
    """Pool issu de l'équipe durable, déjà développé en profils : son origine reste lisible."""

    source = SOURCE


@dataclass(frozen=True)
class Team:
    providers: tuple[str, ...]
    policy: str
    call_cap: int | None
    set_at: str
    set_via: str
    # Profils `adoption_required` que l'utilisateur a adoptés (confirmés par son code).
    adopted: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {"providers": list(self.providers), "policy": self.policy,
                "call_cap": self.call_cap, "set_at": self.set_at, "set_via": self.set_via,
                **({"adopted": list(self.adopted)} if self.adopted else {})}


def path(runtime_root: str | Path) -> Path:
    return Path(runtime_root) / TEAM_FILE


def _read(runtime_root: str | Path) -> dict[str, Any] | None:
    target = path(runtime_root)
    try:
        raw = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as error:
        raise TeamError(f"équipe illisible ({target}) : {error}") from error
    try:
        data = json.loads(raw)
    except ValueError as error:
        raise TeamError(f"équipe illisible ({target}) : JSON invalide") from error
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise TeamError(f"équipe illisible ({target}) : format inconnu")
    return data


def _validated(current: Any) -> Team:
    if not isinstance(current, Mapping):
        raise TeamError("équipe illisible : entrée courante invalide")
    providers = current.get("providers")
    if (not isinstance(providers, list) or not providers
            or not all(isinstance(item, str) and item for item in providers)):
        raise TeamError("équipe illisible : liste de fournisseurs invalide")
    policy = current.get("policy")
    if policy not in PRIORITY_LABELS:
        raise TeamError(f"équipe illisible : priorité inconnue ({policy!r})")
    cap = current.get("call_cap")
    if cap is not None and (isinstance(cap, bool) or not isinstance(cap, int) or cap < 1):
        raise TeamError("équipe illisible : plafond d'appels invalide")
    adopted = current.get("adopted") or []
    if not isinstance(adopted, list) or not all(isinstance(item, str) and item
                                                for item in adopted):
        raise TeamError("équipe illisible : liste de modèles adoptés invalide")
    return Team(tuple(providers), policy, cap, str(current.get("set_at") or ""),
                str(current.get("set_via") or ""), tuple(adopted))


def load(runtime_root: str | Path) -> Team | None:
    """L'équipe courante, None si aucune n'a été définie (ou si elle a été retirée)."""

    data = _read(runtime_root)
    if data is None or data.get("current") is None:
        return None
    return _validated(data["current"])


def load_quietly(runtime_root: str | Path) -> Team | None:
    """Pour une lecture de préférence (politique, plafond) : une équipe illisible ne
    décide rien ici ; le pool, lui, la refuse avec son motif (voir `pool_argument`)."""

    try:
        return load(runtime_root)
    except TeamError:
        return None


def _write(runtime_root: str | Path, data: dict[str, Any]) -> None:
    target = path(runtime_root)
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=".team-", dir=str(target.parent))
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=1)
        os.chmod(temporary, 0o600)
        os.replace(temporary, target)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _replace(runtime_root: str | Path, current: dict[str, Any] | None, *,
             via: str = "") -> None:
    try:
        data = _read(runtime_root) or {}
    except TeamError:
        data = {}  # un fichier illisible est remplacé par un choix explicite ; rien n'est relu
    history = list(data.get("history") or [])
    if data.get("current") is not None:
        history.append({**data["current"], "replaced_at": _now(), "replaced_via": via})
    _write(runtime_root, {"format": FORMAT, "current": current,
                          "history": history[-MAX_HISTORY:]})
    # Une décision appliquée remplace toute proposition encore en attente : approuver
    # plus tard l'ancienne défairait silencieusement la dernière décision.
    (Path(runtime_root) / PENDING_FILE).unlink(missing_ok=True)


def expand(team: Team, profiles: Mapping[str, Mapping[str, Any]], *,
           maximum: int | None = None) -> list[str]:
    """Fournisseurs de l'équipe → profils qualifiés (mécanisme de --providers)."""

    from model_selection import SelectionError
    from provider_selection import expand_providers

    try:
        # Autoriser un fournisseur n'est pas choisir un seul de ses modèles : ses modèles
        # qualifiés et encore admis entrent aussi, dans leurs seuls rôles prouvés.
        return expand_providers(list(team.providers), profiles, maximum=maximum,
                                admitted=True, adopted=team.adopted)
    except SelectionError as error:
        raise TeamError(
            f"équipe durable inutilisable : {error}. Corrige-la avec `potato team set "
            "--providers …`, ou donne --models pour ce seul lancement.") from error


def pool_argument(runtime_root: str | Path, profiles: Mapping[str, Mapping[str, Any]], *,
                  maximum: int | None = None) -> TeamArgument | None:
    """Le pool par défaut d'une commande : celui de l'équipe, ou None sans équipe."""

    team = load(runtime_root)
    if team is None:
        return None
    return TeamArgument(",".join(expand(team, profiles, maximum=maximum)))


def save(runtime_root: str | Path, providers: list[str], *, policy: str,
         call_cap: int | None, set_via: str,
         profiles: Mapping[str, Mapping[str, Any]],
         adopted: list[str] | tuple[str, ...] = ()) -> tuple[Team, list[str]]:
    """Enregistre une équipe validée ; rend l'équipe et son pool de profils."""

    team = Team(tuple(dict.fromkeys(item.strip() for item in providers if item.strip())),
                policy, call_cap, _now(), set_via,
                tuple(dict.fromkeys(item.strip() for item in adopted if item.strip())))
    _validated(team.as_dict())
    problem = adoption_problem(team, profiles)
    if problem:
        raise TeamError(problem)
    pool = expand(team, profiles)
    _replace(runtime_root, team.as_dict(), via=set_via)
    return team, pool


def adoption_problem(team: Team, profiles: Mapping[str, Mapping[str, Any]]) -> str | None:
    """Seul un profil qualifié, marqué `adoption_required`, d'un fournisseur de l'équipe
    peut être adopté : jamais un modèle non qualifié ni un autre fournisseur."""

    from provider_selection import awaiting_adoption

    eligible = set(awaiting_adoption(profiles, team.providers))
    wrong = [item for item in team.adopted if item not in eligible]
    if wrong:
        return (f"adoption refusée : {', '.join(wrong)} — seul un modèle qualifié en attente "
                "d'adoption, d'un fournisseur de l'équipe, peut être adopté "
                f"(en attente : {', '.join(sorted(eligible)) or 'aucun'})")
    return None


def clear(runtime_root: str | Path, *, via: str = "") -> bool:
    """Retire l'équipe courante (gardée dans l'historique). Faux s'il n'y en avait pas."""

    if load_quietly(runtime_root) is None and _read_safely(runtime_root) is None:
        return False
    _replace(runtime_root, None, via=via)
    return True


def history(runtime_root: str | Path) -> list[dict[str, Any]]:
    """Versions remplacées, de la plus ancienne à la plus récente."""

    try:
        data = _read(runtime_root) or {}
    except TeamError:
        return []
    return [dict(item) for item in data.get("history") or [] if isinstance(item, Mapping)]


def _read_safely(runtime_root: str | Path) -> dict[str, Any] | None:
    try:
        data = _read(runtime_root)
    except TeamError:
        return {}
    return data if data and data.get("current") is not None else None


def independence_note(pool: list[str], profiles: Mapping[str, Mapping[str, Any]]) -> str | None:
    """Une seule identité de modèle : aucune vérification indépendante possible."""

    from model_selection import model_identity

    identities = {model_identity(profiles[item]) for item in pool if item in profiles}
    if len(identities) >= 2:
        return None
    return ("Attention : un seul modèle distinct dans l'équipe — aucune vérification "
            "indépendante n'est possible ; les parcours qui l'exigent seront refusés "
            "avant tout appel.")


def announced_not_adopted(runtime_root: str | Path | None, team: Team) -> list[str]:
    """Modèles annoncés par les fournisseurs de l'équipe (inventaire hors ligne), sans profil.

    Une annonce n'est ni une réponse prouvée ni une qualification : c'est une
    proposition. Rien n'est adopté ici ; l'inventaire n'est jamais modifié."""

    if runtime_root is None:
        return []
    try:
        from model_inventory import load_inventory

        entries = load_inventory(runtime_root).get("entries") or []
    except Exception:  # noqa: BLE001 — un inventaire illisible ne propose rien
        return []
    wanted = set(team.providers)
    # Un même modèle a une entrée par chemin d'accès : configuré par l'un, il est adopté.
    adopted = {str(entry.get("model")) for entry in entries
               if entry.get("status") == "configured" or entry.get("profile_ids")}
    models = sorted({str(entry.get("model")) for entry in entries
                     if str(entry.get("model")) not in adopted
                     if entry.get("provider") in wanted and entry.get("status") == "quarantined"
                     and not entry.get("profile_ids")
                     and (entry.get("evidence") or {}).get("announced", {}).get(
                         "listed_in_latest")})
    return models


def describe(team: Team | None, profiles: Mapping[str, Mapping[str, Any]], *,
             runtime_root: str | Path | None = None) -> list[str]:
    """Ce que l'utilisateur a autorisé, ce que cela donne, et ce que cela n'autorise pas."""

    if team is None:
        return ["Aucune équipe durable : chaque commande multi-modèles demande son pool "
                "(--models ou --providers).",
                "Pour la définir une fois : potato team set --providers <fournisseurs> "
                "(voir potato profiles --providers)."]
    lines = [f"Équipe durable (définie le {team.set_at or '?'}, {team.set_via or 'origine ?'}) :",
             f"- fournisseurs autorisés : {', '.join(team.providers)}",
             f"- priorité : {PRIORITY_LABELS[team.policy]}",
             "- plafond d'appels par lancement : "
             + (str(team.call_cap) if team.call_cap else "aucun (limite configurée du governor)")]
    try:
        from provider_selection import render_pool

        pool = expand(team, profiles)
        lines += [f"  {line}" for line in render_pool(pool, profiles)]
        note = independence_note(pool, profiles)
        if note:
            lines.append(note)
    except TeamError as error:
        lines.append(str(error))
    from provider_selection import admitted_not_validated, awaiting_adoption, model_label

    for item in awaiting_adoption(profiles, team.providers, team.adopted):
        proven = sorted(name for name, state in (profiles[item].get("capabilities") or {}).items()
                        if state == "validated")
        lines.append(f"En attente de ton adoption : {model_label(profiles[item])} ({item}) — "
                     f"qualifié ({', '.join(proven)}), modèle servi confirmé par le "
                     "fournisseur ; pas encore dans l'équipe. Pour l'ajouter : potato team set "
                     f"--providers {','.join(team.providers)} --priority "
                     f"{next(key for key, value in PRIORITIES.items() if value == team.policy)}"
                     + (f" --call-cap {team.call_cap}" if team.call_cap else "")
                     + f" --adopt {','.join((*team.adopted, item))} (ton code ou ton « oui » "
                     "le confirme).")

    for item in admitted_not_validated(profiles, team.providers):
        expires = str(((profiles[item].get("options") or {}).get("auto_qualification") or {})
                      .get("expires_at") or "?")[:10]
        lines.append(f"Hors équipe : {model_label(profiles[item])} — qualifié par Polvito en "
                     f"lecture et relecture jusqu'au {expires}, mais le modèle réellement "
                     "servi n'est pas confirmé par le fournisseur : pas pleinement validé, "
                     "jamais ajouté en silence ; l'adopter reste ta décision.")
    announced = announced_not_adopted(runtime_root, team)
    try:
        # Un modèle déjà dans le pool (qualifié et admis) n'est plus une simple annonce.
        in_pool = {str(profiles[item].get("model")) for item in expand(team, profiles)}
    except TeamError:
        in_pool = set()
    held = {str(profiles[item].get("model"))
            for item in admitted_not_validated(profiles, team.providers)}
    announced = [model for model in announced if model not in in_pool | held]
    if announced:
        lines.append(f"Modèles annoncés chez ces fournisseurs, non adoptés ({len(announced)}) : "
                     f"{', '.join(announced[:8])}{' …' if len(announced) > 8 else ''} — une "
                     "annonce n'est pas une preuve ; les évaluer demande ton accord et un "
                     "budget (potato models policy), et leur adoption reste ton choix.")
    lines.append("Polvito choisit lui-même le modèle de chaque rôle dans cette équipe. "
                 "Elle n'autorise ni écriture, ni commit, ni publication : chaque « oui » "
                 "reste demandé. --models d'une commande prime pour ce seul lancement.")
    return lines


def run_team_command(arguments: list[str], *, profiles_loader: Callable[[], Mapping[str, Any]],
                     runtime_root_of: Callable[[str | None], Path],
                     interactive: Callable[[], bool],
                     read: Callable[[str], str] = input,
                     write: Callable[[str], None] = print,
                     notifier: Callable[[str, str], bool] | None = None) -> int:
    """`potato team show|set|clear|approve` : aucun appel de modèle.

    Tout changement durable (définir ou retirer) se confirme avec un code remis à
    l'utilisateur dans une fenêtre d'alerte du système, hors de portée d'un agent : dans
    un terminal, il le tape aussitôt ; hors terminal (agent hôte), le changement reste en
    attente jusqu'à `potato team approve <code>`. Sans surface de remise : « oui » dans un
    terminal, refus hors terminal."""

    import argparse

    parser = argparse.ArgumentParser(prog="polvito team",
                                     description="Équipe durable de fournisseurs autorisés.")
    commands = parser.add_subparsers(dest="action", required=True)
    show = commands.add_parser("show", help="équipe courante et pool qui en découle")
    show.add_argument("--json", action="store_true", dest="as_json")
    show.add_argument("--history", action="store_true", help="versions précédentes")
    setter = commands.add_parser("set", help="définir l'équipe (remplace la précédente)")
    setter.add_argument("--providers",
                        help="fournisseurs autorisés, séparés par des virgules "
                             "(voir potato profiles --providers) ; sans cette option, menu "
                             "dans un terminal interactif")
    setter.add_argument("--priority", choices=sorted(PRIORITIES), default="quality",
                        help="quality (défaut), balanced ou cost")
    setter.add_argument("--adopt",
                        help="profils qualifiés en attente d'adoption à faire entrer dans "
                             "l'équipe, séparés par des virgules (voir potato team show)")
    setter.add_argument("--call-cap", type=int,
                        help="plafond d'appels par lancement (ne peut que réduire la limite "
                             "configurée du governor)")
    commands.add_parser("clear", help="retirer l'équipe (gardée dans l'historique)")
    approver = commands.add_parser("approve", help="appliquer le changement en attente avec "
                                                   "le code montré à l'utilisateur")
    approver.add_argument("code")
    for sub in (show, setter, commands.choices["clear"], approver):
        sub.add_argument("--runtime-root")
    args = parser.parse_args(arguments)
    root = runtime_root_of(args.runtime_root)
    profiles = profiles_loader()

    if args.action == "show":
        try:
            team = load(root)
        except TeamError as error:
            write(str(error))
            return 3
        waiting = pending(root)
        if args.as_json:
            payload: dict[str, Any] = {"team": None if team is None else team.as_dict()}
            if team is not None:
                try:
                    payload["pool"] = expand(team, profiles)
                except TeamError as error:
                    payload["error"] = str(error)
            payload["pending_change"] = None if waiting is None else waiting["change"]
            if args.history:
                payload["history"] = history(root)
            write(json.dumps(payload, ensure_ascii=False))
            return 0
        for line in describe(team, profiles, runtime_root=root):
            write(line)
        if waiting is not None:
            write("Changement en attente du code de l'utilisateur : "
                  + change_text(waiting["change"]).replace("\n", " ; "))
        if args.history:
            for item in history(root):
                write(f"- {item.get('set_at', '?')} → {item.get('replaced_at', '?')} : "
                      f"{', '.join(item.get('providers') or [])} ({item.get('policy')}) ; "
                      f"défini par {item.get('set_via') or '?'} ; remplacé par "
                      f"{item.get('replaced_via') or '?'}")
        return 0

    if args.action == "approve":
        applied, message = approve(root, args.code, profiles=profiles)
        write(message)
        if applied:
            for line in describe(load(root), profiles, runtime_root=root):
                write(line)
        return 0 if applied else 3

    human = interactive()
    if notifier is None:
        from channel_confirmation import notify_user as notifier

    def authorized(change: dict[str, Any]) -> str | None:
        """Comment l'utilisateur a confirmé dans ce terminal ; None : rien n'est appliqué."""

        if not human:
            if propose(root, change, notifier=notifier):
                write("Équipe NON modifiée : changement en attente. Un code vient d'être montré "
                      "à l'utilisateur dans une fenêtre d'alerte, avec le changement en entier. "
                      "Demande-lui ce code, puis lance `potato team approve <code>` "
                      f"(valable {int(APPROVAL_TTL_SECONDS // 60)} min).")
            else:
                write("Équipe NON modifiée : aucune surface pour remettre un code à "
                      "l'utilisateur. Il doit faire ce changement lui-même dans un terminal "
                      "(potato team set|clear).")
            return None
        code = _new_code()
        if notifier(code, change_text(change)):
            try:
                answer = read("Code affiché dans la fenêtre d'alerte (vide pour annuler) : ")
            except EOFError:
                answer = ""
            if secrets.compare_digest(answer.strip().lower(), code):
                return "code confirmé dans un terminal"
            write("Code absent ou faux : équipe non modifiée.")
            return None
        try:
            answer = read("Confirmer ce changement durable ? (oui/non) ")
        except EOFError:
            answer = ""
        if answer.strip().lower() in {"oui", "o", "yes", "y"}:
            return "oui dans un terminal (aucune fenêtre de code disponible)"
        write("Équipe non modifiée.")
        return None

    if args.action == "clear":
        if _read_safely(root) is None:
            write("Aucune équipe durable à retirer.")
            return 0
        via = authorized({"action": "clear"})
        if via is None:
            return 3
        clear(root, via=via)
        write("Équipe durable retirée (gardée dans l'historique).")
        return 0

    if args.call_cap is not None and args.call_cap < 1:
        parser.error("--call-cap attend un entier ≥ 1")
    if args.providers:
        chosen = [item for item in args.providers.split(",") if item.strip()]
    elif human:
        from model_selection import SelectionError
        from provider_selection import interactive_provider_selection, provider_key

        try:
            pool = interactive_provider_selection(profiles, read=read, write=write)
        except SelectionError as error:
            write(f"Équipe non modifiée : {error}")
            return 3
        chosen = list(dict.fromkeys(provider_key(profiles[item]) for item in pool))
    else:
        parser.error("--providers est obligatoire hors terminal interactif : l'équipe est "
                     "le choix de l'utilisateur, jamais deviné")
    policy = PRIORITIES[args.priority]
    adopted = [item.strip() for item in (args.adopt or "").split(",") if item.strip()]
    preview = Team(tuple(chosen), policy, args.call_cap, "", "", tuple(adopted))
    problem = adoption_problem(preview, profiles)
    if problem:
        write(f"Équipe non modifiée : {problem}")
        return 3
    try:
        pool = expand(preview, profiles)
    except TeamError as error:
        write(str(error))
        return 3
    from provider_selection import render_pool

    write(f"Fournisseurs : {', '.join(chosen)} ; priorité : {PRIORITY_LABELS[policy]} ; "
          f"plafond par lancement : {args.call_cap or 'aucun'}")
    for line in render_pool(pool, profiles):
        write(line)
    via = authorized({"action": "set", "providers": list(dict.fromkeys(
        item.strip() for item in chosen if item.strip())), "policy": policy,
        "call_cap": args.call_cap, **({"adopted": adopted} if adopted else {})})
    if via is None:
        return 3
    team, pool = save(root, chosen, policy=policy, call_cap=args.call_cap, set_via=via,
                      profiles=profiles, adopted=adopted)
    write("Équipe durable enregistrée.")
    for line in describe(team, profiles, runtime_root=root):
        write(line)
    return 0
