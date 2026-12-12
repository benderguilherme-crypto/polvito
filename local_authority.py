"""Autorisation d'une action locale : ce que Potato peut exécuter ici, pour ce run.

Une qualification dit ce qu'un *modèle* sait faire ; elle ne donne jamais le droit
d'agir sur la machine. Instrumenter un processus ou rendre une page dans un
navigateur sont des actions de Potato lui-même, sans modèle : elles ne passent
donc pas par une capacité de profil, mais par une autorisation locale.

Une autorisation locale est :
- explicite : donnée par l'opérateur au lancement (`--authorize-local ACTION=CHEMIN`) ;
- limitée à une action, à un chemin relatif du dépôt et au run qui la reçoit
  (elle vit dans la spécification de ce run, nulle part ailleurs) ;
- non persistante : aucun fichier de configuration n'est écrit, un autre run
  n'en hérite pas ;
- vérifiée avant chaque effet, puis tracée (`local_authority.used`) ;
- révoquée à la fin du run (`local_authority.revoked`) : plus aucun effet après.
Le Governor admet chaque effet comme une commande locale (phase4.py).
"""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Mapping, Sequence

# Capacité attendue par le parcours Phase 4 -> action locale qui la remplit.
LOCAL_CAPABILITIES = {
    "system_instrumentation": "runtime_instrumentation",
    "visual_driver": "visual_render",
}
ACTIONS = frozenset(LOCAL_CAPABILITIES.values())
SPEC_KEY = "local_authorizations"
USED = "local_authority.used"
REVOKED = "local_authority.revoked"


class LocalAuthorityRefused(ValueError):
    """Aucune autorisation locale valide pour cet effet : rien n'est exécuté."""


def _relative(raw: str) -> str:
    path = PurePosixPath(raw)
    if not raw or path.is_absolute() or any(part in {"..", ""} for part in path.parts):
        raise LocalAuthorityRefused(f"chemin autorisé invalide : {raw!r} (relatif au dépôt, sans ..)")
    return path.as_posix()


def parse(values: Sequence[str], repository: str | Path) -> list[dict[str, str]]:
    """``ACTION=CHEMIN`` -> autorisations ; le chemin doit exister dans le dépôt."""

    root = Path(repository).resolve()
    grants: list[dict[str, str]] = []
    for value in values:
        action, separator, raw = value.partition("=")
        if not separator or action not in ACTIONS:
            raise LocalAuthorityRefused(
                f"autorisation locale invalide : {value!r} (actions : {', '.join(sorted(ACTIONS))})")
        relative = _relative(raw)
        target = (root / relative).resolve()
        if not target.is_relative_to(root) or not target.exists():
            raise LocalAuthorityRefused(f"chemin autorisé absent du dépôt : {relative}")
        grants.append({"action": action, "path": relative})
    return grants


def _covers(granted: str, target: str) -> bool:
    return target == granted or target.startswith(granted.rstrip("/") + "/")


def require(spec: Mapping[str, Any], events: Iterable[Any], capability: str,
            target: str) -> dict[str, str]:
    """Autorisation couvrant ``target`` pour la capacité, ou refus avant tout effet."""

    action = LOCAL_CAPABILITIES.get(capability)
    if action is None:
        raise LocalAuthorityRefused(f"{capability} n'est pas une action locale")
    if any(getattr(event, "event_type", None) == REVOKED for event in events):
        raise LocalAuthorityRefused("autorisation locale révoquée : run terminé")
    relative = _relative(str(target))
    for grant in spec.get(SPEC_KEY) or ():
        if grant.get("action") == action and _covers(str(grant.get("path")), relative):
            return {"action": action, "path": str(grant["path"]), "target": relative}
    raise LocalAuthorityRefused(f"aucune autorisation locale {action} pour {relative}")


def revoke(store: Any, run_id: str) -> bool:
    """Ferme les autorisations du run ; idempotent. True si une révocation est écrite."""

    run = store.get_run(run_id)
    grants = list(run.spec.get(SPEC_KEY) or ())
    if not grants or any(event.event_type == REVOKED for event in store.list_events(run_id)):
        return False
    store.append_event(run_id, REVOKED, {"grants": grants})
    return True
