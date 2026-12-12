"""Changement durable de l'équipe demandé hors terminal : proposition, puis code.

Un agent hôte peut relayer « définis mon équipe », jamais la décider : sa demande reste
en attente, et seul le code remis à l'utilisateur dans une fenêtre d'alerte du système
(hors de portée de l'agent, avec le changement en entier) l'applique. Même surface, même
durée et même tolérance que les « oui » du canal de session. Le code n'est jamais écrit
ni affiché par Potato : seule son empreinte est gardée.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any, Callable, Mapping

PENDING_FILE = "team.pending.json"
APPROVAL_TTL_SECONDS = 900.0
MAX_WRONG_CODES = 3


def _label(policy: str) -> str:
    from team import PRIORITY_LABELS

    return PRIORITY_LABELS.get(policy, policy)


def change_text(change: Mapping[str, Any]) -> str:
    """Le changement en entier, tel que l'utilisateur le confirme avec son code."""

    if change["action"] == "clear":
        return "Potato : retirer ton équipe durable de fournisseurs autorisés."
    return ("Potato : enregistrer ton équipe durable.\n"
            f"Fournisseurs autorisés : {', '.join(change['providers'])}\n"
            f"Priorité : {_label(change['policy'])}\n"
            f"Plafond d'appels par lancement : {change.get('call_cap') or 'aucun'}\n"
            + (f"Modèles adoptés : {', '.join(change['adopted'])}\n"
               if change.get("adopted") else "")
            + "Ne donne ce code que si c'est bien ta demande.")


# Le fichier en attente est lisible par un agent du même utilisateur : l'empreinte doit
# résister à une recherche hors ligne. 8 caractères sans ambiguïté (~40 bits) et scrypt
# salé (~50 ms par essai) : des années de calcul, pour un code valable 15 minutes.
CODE_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"
CODE_LENGTH = 8


def _new_code() -> str:
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))


def _digest(code: str, salt: bytes, change: Mapping[str, Any]) -> str:
    # Lié au changement exact : modifier la proposition après coup invalide le code.
    bound = salt + json.dumps(dict(change), sort_keys=True, ensure_ascii=False).encode()
    return hashlib.scrypt(code.strip().lower().encode(), salt=bound, n=2 ** 14, r=8, p=1,
                          maxmem=64 * 2 ** 20).hex()


def propose(runtime_root: str | Path, change: Mapping[str, Any], *,
            notifier: Callable[[str, str], bool],
            clock: Callable[[], float] = time.time) -> bool:
    """Met un changement en attente et remet son code à l'utilisateur, hors de l'agent.

    Le code n'est jamais écrit ni affiché par Potato : seule son empreinte est gardée.
    Faux (et rien n'est en attente) si la surface de remise est indisponible."""

    code = _new_code()
    salt = secrets.token_bytes(16)
    target = Path(runtime_root) / PENDING_FILE
    target.unlink(missing_ok=True)  # une nouvelle proposition annule la précédente
    if not notifier(code, change_text(change)):
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{secrets.token_hex(4)}.tmp")
    temporary.write_text(json.dumps({"change": dict(change), "salt": salt.hex(),
                                     "digest": _digest(code, salt, change),
                                     "issued": clock(), "wrong": 0}), encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, target)
    return True


def pending(runtime_root: str | Path, *, clock: Callable[[], float] | None = None,
            include_expired: bool = False) -> dict[str, Any] | None:
    """Changement en attente encore confirmable (un code expiré n'attend plus rien)."""

    try:
        data = json.loads((Path(runtime_root) / PENDING_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("change"), dict):
        return None
    expired = (clock or time.time)() - float(data.get("issued") or 0) > APPROVAL_TTL_SECONDS
    return data if include_expired or not expired else None


def approve(runtime_root: str | Path, code: str, *,
            profiles: Mapping[str, Mapping[str, Any]],
            clock: Callable[[], float] = time.time) -> tuple[bool, str]:
    """Applique le changement en attente si le code est le bon ; (appliqué, message)."""

    target = Path(runtime_root) / PENDING_FILE
    entry = pending(runtime_root, include_expired=True)
    if entry is None:
        return False, "Aucun changement d'équipe en attente."
    if clock() - float(entry.get("issued") or 0) > APPROVAL_TTL_SECONDS:
        target.unlink(missing_ok=True)
        return False, "Code expiré : la proposition est annulée, équipe non modifiée."
    try:
        expected = _digest(code, bytes.fromhex(str(entry.get("salt"))), entry["change"])
    except ValueError:
        expected = ""
    if not expected or not secrets.compare_digest(expected, str(entry.get("digest"))):
        entry["wrong"] = int(entry.get("wrong") or 0) + 1
        if entry["wrong"] >= MAX_WRONG_CODES:
            target.unlink(missing_ok=True)
            return False, "Code faux trop de fois : la proposition est annulée."
        target.write_text(json.dumps(entry), encoding="utf-8")
        return False, "Code faux : équipe non modifiée."
    change = entry["change"]
    target.unlink(missing_ok=True)
    from team import clear, save

    via = "code de l'utilisateur (fenêtre d'alerte), demande hors terminal"
    if change.get("action") == "clear":
        clear(runtime_root, via=via)
        return True, "Équipe durable retirée (gardée dans l'historique)."
    save(runtime_root, list(change["providers"]), policy=change["policy"],
         call_cap=change.get("call_cap"), set_via=via, profiles=profiles,
         adopted=list(change.get("adopted") or ()))
    return True, "Équipe durable enregistrée."
