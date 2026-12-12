"""Hooks de commit : Potato n'en exécute jamais sur une livraison.

Un hook de commit tourne sur le contenu à commiter (et `post-index-change`,
`reference-transaction` sur les commandes internes du commit). Même inchangé, il peut
exécuter un fichier livré, donc du code produit par un modèle, sur le poste de
l'opérateur : script appelé par le hook, configuration lue par un outil (husky,
pre-commit, lint-staged, Makefile, package.json), tests lancés par le hook.
Aucune analyse ne peut exclure ces chemins indirects. Un dépôt où un hook
applicable est actif (fichier exécutable), ou dont `core.fsmonitor` lance une
commande, est donc refusé avant toute exécution : l'opérateur commite lui-même,
avec ses hooks, après vérification.

Le module résout aussi le dossier de hooks réellement utilisé (`core.hooksPath`,
chemins relatifs, `~`, liens symboliques maillon par maillon, casse sur un
disque insensible à la casse) et le script final de chaque hook, et refuse :
- une livraison qui crée, modifie ou supprime un fichier de ce dossier, un
  script final de hook, ou un maillon de lien qui détermine le script exécuté ;
- un dossier ou un script suivi par Git dont le contenu actuel diffère de la
  base du run (modifications non indexées et fichiers nouveaux compris) ;
- toute résolution impossible ou ambiguë (boucle, lien cassé, hook qui n'est
  pas un fichier).

Son empreinte (dossier effectif, maillons, scripts et leur contenu) fait partie
de la confirmation : un hook apparu ou changé entre la proposition et le « oui »
la rend périmée.
"""

from __future__ import annotations

import hashlib
import os
import unicodedata
from pathlib import Path
from typing import Any, Iterable, Mapping

from session_commit import HOOKS, CommitRefused, git, git_path, out

MAX_LINKS = 40
# Hooks que Git exécuterait pendant le commit de session : les hooks du commit, et ceux
# que déclenchent ses commandes internes (écriture d'index, mise à jour de référence).
RUN_HOOKS = (*HOOKS, "post-index-change", "reference-transaction")


def _refuse(reason: str) -> CommitRefused:
    return CommitRefused([f"Hooks de commit : {reason} Polvito n'exécute aucun hook dans ce "
                          "cas ; commite la livraison toi-même après vérification."])


def _chain(path: Path) -> list[Path]:
    """Chaque emplacement traversé pour atteindre ``path`` (liens compris), dans l'ordre."""

    visited: list[Path] = []
    current = Path(os.path.abspath(path))
    for _ in range(MAX_LINKS):
        # Les dossiers parents eux-mêmes peuvent être des liens : on les résout un à un.
        parent = Path(os.path.realpath(current.parent))
        if parent != current.parent:
            visited.append(current.parent)
        current = parent / current.name
        visited.append(current)
        if not current.is_symlink():
            return visited
        target = Path(os.readlink(current))
        current = Path(os.path.abspath(current.parent / target))
    raise _refuse(f"résolution de {path} impossible (boucle ou chaîne de liens trop longue).")


def hooks_location(workspace: Path) -> tuple[Path, list[Path]]:
    """Dossier de hooks effectif et emplacements qui le déterminent."""

    configured = git(workspace, "config", "--type=path", "--get", "core.hooksPath",
                     check=False).stdout.decode("utf-8", "surrogateescape").strip()
    if configured:
        raw = Path(configured)
        if not raw.is_absolute():
            raw = Path(out(workspace, "rev-parse", "--show-toplevel")) / raw
    else:
        raw = git_path(workspace, "hooks")
    chain = _chain(raw)
    return Path(os.path.realpath(chain[-1])), chain


def _ignores_case(workspace: Path) -> bool:
    """Git a détecté un disque insensible à la casse (macOS par défaut)."""

    return out(workspace, "config", "--bool", "--default", "false",
               "core.ignorecase") == "true"


def _key(path: Path, fold: bool) -> str:
    # APFS confond aussi les formes Unicode composées et décomposées d'un nom.
    return unicodedata.normalize("NFC", str(path)).casefold() if fold else str(path)


def _inside(path: Path, area: Path, fold: bool = False) -> bool:
    return any(_key(place, fold) == _key(area, fold) for place in (path, *path.parents))


def _active(scripts: Mapping[str, Path]) -> list[str]:
    return [name for name, script in scripts.items() if os.access(script, os.X_OK)]


def inspect(workspace: Path, base: str, expected: Iterable[str]) -> str:
    """Refus si un hook dépend de la livraison ou diffère de la base ; sinon l'empreinte."""

    workspace = Path(os.path.realpath(workspace))
    fold = _ignores_case(workspace)
    monitor = git(workspace, "config", "--get", "core.fsmonitor",
                  check=False).stdout.decode("utf-8", "surrogateescape").strip()
    if monitor and monitor.lower() not in {"false", "true", "no", "yes", "off", "on", "0", "1"}:
        raise _refuse(f"core.fsmonitor lance une commande ({monitor}) à chaque lecture de "
                      "l'état du dépôt.")
    effective, locations = hooks_location(workspace)
    scripts: dict[str, Path] = {}
    for name in RUN_HOOKS:
        candidate = effective / name
        if not os.path.lexists(candidate):
            continue
        chain = _chain(candidate)
        locations += chain
        final = Path(os.path.realpath(chain[-1]))
        if not final.is_file():
            raise _refuse(f"le hook {name} ne mène pas à un fichier ({final}).")
        scripts[name] = final
        locations.append(final)
    for path in sorted(expected):
        target = Path(os.path.abspath(workspace / path))
        resolved = Path(os.path.realpath(target.parent)) / target.name
        for place in {target, resolved}:
            if (_inside(place, effective, fold)
                    or any(_inside(location, place, fold) for location in locations)):
                raise _refuse(f"la livraison touche {path}, qui fait partie des hooks exécutés "
                              f"au commit (dossier {effective}).")
    git_dir = Path(os.path.realpath(git_path(workspace, ".")))
    for area in sorted({effective, *scripts.values()}):
        if not _inside(area, workspace, fold) or _inside(area, git_dir, fold):
            continue  # hors du dépôt suivi : couvert par l'empreinte seulement
        relative = str(area)[len(str(workspace)):].lstrip(os.sep) or "."
        spec = f":(icase){relative}" if fold else relative
        # --no-optional-locks : aucune écriture d'index, donc aucun hook déclenché ici.
        changed = out(workspace, "--no-optional-locks", "diff", "--name-only", base, "--", spec)
        added = out(workspace, "ls-files", "--others", "--", spec)  # ignorés compris
        if changed or added:
            listed = ", ".join((changed + "\n" + added).split())
            raise _refuse(f"les hooks suivis par Git diffèrent de la base du run ({listed}).")
    active = _active(scripts)
    if active:
        raise _refuse(f"ce dépôt a des hooks actifs ({', '.join(sorted(active))}). Ils "
                      "tourneraient sur la livraison, du code écrit par un modèle, et peuvent "
                      "en exécuter n'importe quel fichier (script appelé, configuration, "
                      "tests) : Polvito ne peut pas l'exclure.")
    return _fingerprint(effective, locations, scripts)


def _fingerprint(effective: Path, locations: list[Path], scripts: Mapping[str, Path]) -> str:
    digest = hashlib.sha256(str(effective).encode("utf-8", "surrogateescape"))
    for location in locations:
        link = os.readlink(location) if location.is_symlink() else ""
        digest.update(f"\0{location}\0{link}".encode("utf-8", "surrogateescape"))
    for name, script in sorted(scripts.items()):
        mode = script.stat().st_mode
        digest.update(f"\0{name}\0{script}\0{mode:o}\0".encode("utf-8", "surrogateescape"))
        digest.update(hashlib.sha256(script.read_bytes()).digest())
    return digest.hexdigest()


def current(workspace: Path, plan: Any) -> None:
    """Juste avant d'exécuter un hook : même dossier, mêmes scripts que confirmés."""

    if inspect(Path(plan.workspace), plan.base, plan.expected) != plan.hooks:
        raise _refuse("le dossier de hooks ou un script a changé depuis la confirmation.")
