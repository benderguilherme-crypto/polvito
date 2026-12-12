"""Autorisations des plans d'outils : qui a répondu, à quoi exactement, encore valable ?

Provenance d'une réponse « oui » (jamais déduite du texte de la réponse) :

- ``humain_verifie`` : avec le code de confirmation de CETTE question, remis à l'utilisateur
  par une fenêtre du système hors de portée de l'agent (canal : session_channel ; terminal :
  le code est retapé) — seul niveau qui autorise une action sensible ;
- ``terminal_interactif`` : session tapée dans un terminal — humain présumé, mais un faux
  terminal se fabrique : n'autorise que le plan local confiné ;
- ``agent`` : par le canal sans code vérifié ; ``script`` : entrée non interactive (un
  programme fournit les réponses) ; ``simulation`` : test ou démonstration déclarée.

Une autorisation est liée à l'opération exacte (outil, version, commande, dépendances,
fichiers, destination, données, conséquences, projet, commit, session, demande) : la
moindre différence la rend invalide, avec le champ qui a changé. Elle expire, se révoque,
sert une fois, et sa consommation est atomique (verrou du fichier : deux processus ne
peuvent pas l'utiliser tous les deux). Une autorisation de plan local ne couvre jamais une
action sensible.

Intégrité (action sensible) : l'autorisation est signée par une ``Authority`` dont la clé
ne vit qu'en mémoire du processus qui a vérifié le code : une entrée écrite ou modifiée
dans le fichier ne vérifie pas. LIMITE, démontrée et non contournable ici : un programme
du même compte peut modifier le code de Potato ou lire la mémoire de ses processus (selon
les réglages macOS) ; la signature protège le FICHIER, pas un compte compromis. C'est pour
cela que l'exécuteur d'installation reste désactivé hors environnement jetable
(tool_install). Aucun code de confirmation n'est jamais écrit ici.
"""

from __future__ import annotations

import builtins
import contextlib
import fcntl
import hashlib
import hmac
import json
import os
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

SOURCES = {"humain_verifie": "toi — code de confirmation vérifié (remis hors de portée de "
                             "l'agent)",
           "terminal_interactif": "toi — terminal interactif (non authentifié par un code)",
           "agent": "agent — canal sans code de confirmation vérifié (pas toi)",
           "script": "script — entrée non interactive (pas toi)",
           "simulation": "simulation — test ou démonstration (pas toi)"}
HUMAN = {"humain_verifie", "terminal_interactif"}
AUTHENTICATED = {"humain_verifie"}           # seul niveau valable pour une action sensible
PLAN, SENSITIVE = "plan_local_confine", "action_sensible"
TTL_SECONDS = {PLAN: 900.0, SENSITIVE: 900.0}
ACTION_FIELDS = ("kind", "tool", "command", "destination", "data", "consequences",
                 "operation")


class Authority:
    """Clé de signature tirée au hasard, en mémoire seulement : jamais écrite, jamais
    affichée. Une autorisation qu'elle n'a pas signée — ou signée par un autre processus —
    ne vérifie pas."""

    def __init__(self) -> None:
        self._key = os.urandom(32)
        self.id = hashlib.sha256(self._key).hexdigest()[:12]
        self.spent: set[str] = set()   # consommées ou révoquées : le fichier ne les ranime pas

    def __repr__(self) -> str:
        return f"Authority({self.id})"

    def sign(self, payload: Mapping[str, Any]) -> str:
        body = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
        return hmac.new(self._key, body, hashlib.sha256).hexdigest()

    def verify(self, payload: Mapping[str, Any], signature: Any) -> bool:
        return isinstance(signature, str) and hmac.compare_digest(self.sign(payload), signature)


def answer_source(session: Any, pending: Mapping[str, Any]) -> str:
    """D'où vient la réponse en cours : de l'état de la session, jamais du message."""

    if getattr(session, "consent_simulation", False):
        return "simulation"
    from session_channel import pending_token

    token = pending_token(dict(pending))
    if getattr(session, "tool_code_confirmed", None) == token:
        return "humain_verifie"  # code retapé dans le terminal (session_tools)
    if getattr(session, "driven_by_channel", False):
        confirmed = getattr(session, "channel_confirmed", None)
        return "humain_verifie" if confirmed and confirmed == token else "agent"
    if getattr(session, "read", None) is builtins.input and sys.stdin.isatty():
        return "terminal_interactif"
    return "script"


def cli_source() -> str:
    return "terminal_interactif" if sys.stdin.isatty() else "script"


def bound_plan(plan: Mapping[str, Any]) -> dict[str, Any]:
    return {"plan_id": plan["plan_id"], "workspace": plan["workspace"], "head": plan["head"],
            "request": plan["request"], "commands": [step["command"] for step in plan["steps"]],
            "tools": [step["path"] for step in plan["steps"]],
            "versions": [item.get("version") for item in plan.get("availability") or []],
            "files": list(plan.get("inputs") or [])}


def bound_action(action: Mapping[str, Any], plan: Mapping[str, Any],
                 session_id: str | None = None) -> dict[str, Any]:
    return {**{key: action.get(key) for key in ACTION_FIELDS},
            "workspace": plan["workspace"], "head": plan["head"], "request": plan["request"],
            "files": list(plan.get("inputs") or []), "session": session_id}


def _fingerprint(bound: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps(bound, sort_keys=True, ensure_ascii=False)
                          .encode()).hexdigest()


def _path(runtime_root: str | Path) -> Path:
    return Path(runtime_root) / "tool-runs" / "consents.json"


@contextlib.contextmanager
def _locked(runtime_root: str | Path) -> Iterator[None]:
    """Verrou exclusif entre processus : lecture, décision et écriture ne se croisent pas."""

    path = _path(runtime_root).with_suffix(".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _load(runtime_root: str | Path) -> list[dict[str, Any]]:
    path = _path(runtime_root)
    try:
        items = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []
    except (OSError, ValueError):
        return []
    return [item for item in items if isinstance(item, dict) and isinstance(item.get("id"), str)
            and item.get("scope") in {PLAN, SENSITIVE} and isinstance(item.get("bound"), dict)
            and isinstance(item.get("fingerprint"), str)]  # entrée malformée : ignorée


def _save(runtime_root: str | Path, items: list[dict[str, Any]]) -> None:
    path = _path(runtime_root)
    temporary = path.with_suffix(f".{uuid.uuid4().hex[:8]}.tmp")
    temporary.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
    temporary.replace(path)


def _signed(entry: Mapping[str, Any]) -> dict[str, Any]:
    return {key: entry.get(key) for key in ("id", "scope", "fingerprint", "source",
                                            "expires", "authority")}


def _iso(moment: float) -> str:
    return datetime.fromtimestamp(moment, tz=timezone.utc).isoformat(timespec="seconds")


def record(runtime_root: str | Path, scope: str, bound: Mapping[str, Any], source: str, *,
           authority: Authority | None = None, now: Callable[[], float] = time.time
           ) -> dict[str, Any]:
    """Garde la réponse telle qu'elle est : une réponse non authentifiée n'autorise aucune
    action sensible, et seule l'autorité du processus qui a vérifié le code la signe."""

    if source not in SOURCES or scope not in {PLAN, SENSITIVE}:
        raise ValueError("provenance ou portée inconnue")
    moment = now()
    authorizes = scope == PLAN or (source in AUTHENTICATED and authority is not None)
    entry = {"id": uuid.uuid4().hex[:16], "at": _iso(moment),
             "scope": scope, "bound": dict(bound), "fingerprint": _fingerprint(bound),
             "source": source, "source_label": SOURCES[source], "human": source in HUMAN,
             "authenticated": source in AUTHENTICATED, "authorizes": authorizes,
             "expires": moment + TTL_SECONDS[scope], "expires_at": _iso(moment + TTL_SECONDS[scope]),
             "authority": authority.id if authority and authorizes else None,
             "signature": None, "consumed": None, "revoked": None, "executed": False}
    if scope == SENSITIVE and authorizes:
        entry["signature"] = authority.sign(_signed(entry))
    with _locked(runtime_root):
        items = _load(runtime_root)
        items.append(entry)
        _save(runtime_root, items)
    return entry


def _key(scope: str, bound: Mapping[str, Any]) -> tuple:
    if scope == PLAN:
        return scope, bound.get("workspace"), bound.get("request")
    return scope, bound.get("workspace"), bound.get("kind"), bound.get("tool")


def _verdict(items: list[dict[str, Any]], scope: str, bound: Mapping[str, Any],
             consent_id: str | None, authority: Authority | None,
             moment: float) -> tuple[dict[str, Any] | None, str]:
    if consent_id is not None:
        found = [item for item in items if item["id"] == consent_id]
        if not found:
            return None, "autorisation introuvable"
        if found[0]["scope"] != scope:
            return None, ("cette autorisation porte sur un plan local confiné ; elle ne couvre "
                          "pas une action sensible" if scope == SENSITIVE else
                          "cette autorisation ne porte pas sur ce plan")
    else:
        found = [item for item in items if _key(item["scope"], item["bound"]) == _key(scope, bound)]
        if not found:
            return None, "aucune autorisation pour cette opération exacte"
    entry = found[-1]
    if entry["fingerprint"] != _fingerprint(bound) or entry["fingerprint"] != _fingerprint(
            entry["bound"]):
        changed = sorted(key for key in set(entry["bound"]) | set(bound)
                         if entry["bound"].get(key) != bound.get(key))
        return None, ("l'opération a changé depuis l'autorisation (" + ", ".join(changed)
                      + ") : nouvelle confirmation obligatoire")
    if not entry["authorizes"]:
        return None, f"réponse de {entry['source_label']} : ce n'est pas une autorisation humaine"
    if scope == SENSITIVE and (entry.get("source") not in AUTHENTICATED or authority is None
                               or not authority.verify(_signed(entry), entry.get("signature"))):
        return None, ("signature invalide : autorisation absente de l'autorité de ce processus "
                      "(fichier modifié, entrée fabriquée, ou session redémarrée)")
    if scope == SENSITIVE and entry["id"] in authority.spent:
        return None, "autorisation déjà utilisée ou révoquée (mémoire de l'autorité)"
    if entry.get("revoked"):
        return None, f"autorisation révoquée le {entry['revoked']}"
    if not isinstance(entry.get("expires"), (int, float)) or moment > entry["expires"]:
        return None, f"autorisation expirée ({entry.get('expires_at')})"
    if entry["consumed"]:
        return None, f"autorisation déjà utilisée le {entry['consumed']} : elle sert une fois"
    return entry, ""


def check(runtime_root: str | Path, scope: str, bound: Mapping[str, Any],
          consent_id: str | None = None, *, authority: Authority | None = None,
          now: Callable[[], float] = time.time) -> tuple[dict[str, Any] | None, str]:
    """(autorisation valable, "") ou (None, motif), sans la consommer."""

    with _locked(runtime_root):
        return _verdict(_load(runtime_root), scope, bound, consent_id, authority, now())


def claim(runtime_root: str | Path, scope: str, bound: Mapping[str, Any],
          consent_id: str | None, *, authority: Authority | None = None,
          now: Callable[[], float] = time.time) -> tuple[dict[str, Any] | None, str]:
    """Vérifie ET consomme sous le même verrou : un seul processus gagne."""

    with _locked(runtime_root):
        items = _load(runtime_root)
        entry, reason = _verdict(items, scope, bound, consent_id, authority, now())
        if entry is None:
            return None, reason
        entry["consumed"] = _iso(now())
        if authority is not None:
            authority.spent.add(entry["id"])
        _save(runtime_root, items)
        return entry, ""


def revoke(runtime_root: str | Path, consent_id: str, now: Callable[[], float] = time.time,
           authority: Authority | None = None) -> bool:
    if authority is not None:
        authority.spent.add(consent_id)
    with _locked(runtime_root):
        items = _load(runtime_root)
        hits = [item for item in items if item["id"] == consent_id and not item.get("revoked")]
        for item in hits:
            item["revoked"] = _iso(now())
        _save(runtime_root, items)
    return bool(hits)


def mark_executed(runtime_root: str | Path, consent_id: str, outcome: str) -> None:
    with _locked(runtime_root):
        items = _load(runtime_root)
        for item in items:
            if item["id"] == consent_id:
                item["executed"] = outcome
        _save(runtime_root, items)
