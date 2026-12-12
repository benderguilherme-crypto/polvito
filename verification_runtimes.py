"""Runtimes locaux approuvés par l'opérateur pour la vérification officielle.

Le confinement de vérification refuse tout `/Users`. Un projet peut pourtant
avoir besoin de son environnement normal (`.venv`) et de l'interpréteur réel
vers lequel il pointe (uv, pyenv…), tous deux sous `/Users`. L'opérateur les
approuve une fois ; le fichier d'approbation vit dans la racine runtime de
Potato, hors de tout dépôt : ni un dépôt, ni une branche, ni un candidat ne
peut l'écrire ou l'étendre.

Une approbation accorde la LECTURE (donc l'exécution) d'arbres canoniques
précis, et les seules métadonnées (`stat`, jamais la liste ni le contenu) des
dossiers parents et des liens à traverser. Rien d'autre sous `/Users` ne
devient lisible ; aucune écriture n'est accordée. Toute incohérence du fichier
refuse la vérification (fail closed). Seul le runner de vérification lit ce
fichier : les workspaces des modèles et des writers n'en héritent jamais.

Chaque approbation a une portée explicite (S2) : un projet, identifié par son
dossier physique (système de fichiers, inode, date de création), ou « partagée »
par une décision de l'opérateur. Une approbation de projet n'est lue que pour la
vérification de ce projet ; une ancienne approbation sans portée n'accorde rien.
"""

from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

APPROVAL_FILE = "verification-runtimes.json"
APPROVAL_VERSION = "potato-verification-runtimes-2"
# Format sans portée : encore lu pour être signalé, jamais pour accorder.
LEGACY_APPROVAL_VERSION = "potato-verification-runtimes-1"
_LEGACY_KEYS = frozenset({"executable", "roots", "links"})
_ENTRY_KEYS = _LEGACY_KEYS | {"scope"}
_SHARED = {"kind": "shared"}
_PROJECT_ID = re.compile(r"fs:\d+:ino:\d+:birth:-?\d+")
_MAX_LINK_HOPS = 40


class RuntimeApprovalError(ValueError):
    """Approbation de runtime invalide, ambiguë ou trop large : refusée."""


@dataclass(frozen=True)
class ApprovedRuntimes:
    roots: tuple[str, ...]
    links: tuple[str, ...]
    # Exécutables approuvés devenus introuvables (projet supprimé ou déplacé) :
    # ignorés, ils n'accordent rien ; signalés par `verification-runtime list`.
    orphans: tuple[str, ...] = ()
    # Anciennes approbations sans portée : ignorées, à réapprouver explicitement.
    legacy: tuple[str, ...] = ()


def operator_root() -> Path:
    """Racine opérateur unique : ``POTATO_RUNTIME_ROOT``, sinon ``~/.potato-runtime``.

    C'est la seule source d'approbation. Les sous-racines de travail d'un run
    (intégration, workspaces…) n'en portent jamais : la vérification lit
    toujours ici, quel que soit l'emplacement de ses artefacts temporaires.
    """

    configured = os.environ.get("POTATO_RUNTIME_ROOT")
    return Path(configured).resolve() if configured else Path.home() / ".potato-runtime"


from project_history import project_identity  # noqa: E402 — identité unique (S2)


def approval_path(runtime_root: str | Path) -> Path:
    return Path(runtime_root) / APPROVAL_FILE


def _canonical(path: str | Path) -> Path:
    return Path(os.path.realpath(path))


def _resolve_chain(path: Path) -> tuple[Path, list[Path]]:
    """Cible réelle de ``path`` et chaque lien traversé, composant par composant."""

    hops: list[Path] = []
    pending = Path(os.path.abspath(path))
    for _ in range(_MAX_LINK_HOPS):
        current = Path(pending.anchor)
        parts = pending.parts[1:]
        for index, part in enumerate(parts):
            current = current / part
            if current.is_symlink():
                hops.append(current)
                target = Path(os.path.normpath(current.parent / os.readlink(current)))
                pending = Path(target, *parts[index + 1:])
                break
        else:
            return current, hops
    raise RuntimeApprovalError(f"too many symbolic links behind {path}")


def _overlaps(root: Path, protected: Path) -> bool:
    return root == protected or root.is_relative_to(protected) or protected.is_relative_to(root)


def _validate_root(root: Path, runtime_root: Path, protected=()) -> None:
    """Refuse toute racine qui exposerait plus qu'un runtime."""

    if root == Path(root.anchor):
        raise RuntimeApprovalError("the filesystem root cannot be approved")
    home = _canonical(Path.home())
    if home == root or home.is_relative_to(root):
        raise RuntimeApprovalError(f"{root} would expose the whole home directory")
    # Racine opérateur, racine effective du run et ses sous-racines : jamais
    # lisibles par le code candidat, même au travers d'une approbation.
    for internal in (runtime_root, *protected):
        if _overlaps(root, _canonical(internal)):
            raise RuntimeApprovalError(f"{root} overlaps Polvito run data ({internal})")
    from workspace import is_secret_name

    if any(is_secret_name(part) for part in root.parts):
        raise RuntimeApprovalError(f"{root} is a secret location")
    if (root / ".git").exists():
        raise RuntimeApprovalError(f"{root} is a repository checkout, not a runtime")
    if not root.is_dir():
        raise RuntimeApprovalError(f"{root} is not a directory")


# python, python3, python3.12 : seule la forme X.Y porte la version.
_PYTHON_NAME = re.compile(r"python(?:(?P<version>\d+\.\d+)|\d+)?")
_VENV_VERSION = re.compile(r"^\s*(?:version|version_info)\s*=\s*(?P<version>\d+\.\d+)")
_VENV_HOME = re.compile(r"^\s*home\s*=\s*(?P<home>.+?)\s*$")


def _pyvenv(environment: Path) -> tuple[str | None, Path | None]:
    """(X.Y, dossier bin du Python de base) déclarés par ``pyvenv.cfg``."""

    version = home = None
    for line in (environment / "pyvenv.cfg").read_text(encoding="utf-8").splitlines():
        if (match := _VENV_VERSION.match(line)) and version is None:
            version = match["version"]
        if (match := _VENV_HOME.match(line)) and home is None:
            home = Path(match["home"])
    return version, home


def _python_installation(prefix: Path, version: str) -> bool:
    """Une installation Python reconnue : sa bibliothèque standard est là."""

    return (prefix / "lib" / f"python{version}" / "os.py").is_file()


def _entry_for(executable: Path, runtime_root: Path) -> dict:
    """Racines exactes d'un runtime Python reconnu ; tout le reste est refusé.

    Aucune racine n'est déduite de la seule position d'un fichier dans un
    `bin/` : un environnement virtuel (`<venv>/bin/` + `pyvenv.cfg`) donne
    exactement `<venv>`, et l'interpréteur réel donne exactement le préfixe
    de son installation, reconnu par sa bibliothèque standard
    (`<préfixe>/bin/pythonX.Y` + `<préfixe>/lib/pythonX.Y/os.py`).
    """

    if not executable.is_absolute():
        raise RuntimeApprovalError("the runtime executable must be an absolute path")
    requested = Path(os.path.abspath(executable))
    real, hops = _resolve_chain(requested)
    if not real.is_file() or not os.access(real, os.X_OK):
        raise RuntimeApprovalError(f"{executable} is not an executable file")
    real_name = _PYTHON_NAME.fullmatch(real.name)
    if not _PYTHON_NAME.fullmatch(requested.name) or real_name is None:
        raise RuntimeApprovalError(f"{executable} is not a Python interpreter")
    if real.parent.name != "bin":
        raise RuntimeApprovalError(f"{real} is not inside a Python installation bin/")
    roots: set[Path] = set()
    version = real_name["version"]
    base_bins = [real.parent]
    environment = requested.parent.parent
    if requested.parent.name == "bin" and (environment / "pyvenv.cfg").is_file():
        venv = _canonical(environment)
        # Le bin/ demandé doit être celui du venv, sans détour par un lien.
        if _canonical(requested.parent) != venv / "bin":
            raise RuntimeApprovalError(f"{executable} is not directly inside {venv}/bin")
        declared_version, home = _pyvenv(environment)
        version = version or declared_version
        if home is not None:
            base_bins.append(_canonical(home))
        roots.add(venv)
    if version is None:
        raise RuntimeApprovalError(f"cannot determine the Python version of {executable}")
    installation = next((
        directory.parent for directory in base_bins
        if directory.name == "bin" and directory.parent not in roots
        and _python_installation(directory.parent, version)
    ), None)
    if installation is None:
        raise RuntimeApprovalError(
            f"{executable} does not resolve to a recognized Python {version} installation"
        )
    roots.add(installation)
    if not any(real.is_relative_to(root) for root in roots):
        raise RuntimeApprovalError(f"{real} lies outside its derived runtime roots")
    for root in roots:
        _validate_root(root, runtime_root)
    return {
        "executable": str(requested),
        "roots": sorted(str(root) for root in roots),
        "links": sorted(str(hop) for hop in hops),
    }


def _requested_scope(runtime_root: Path, project, shared: bool) -> dict | None:
    """Portée demandée par l'opérateur : exactement une, et certaine."""

    if shared and project is not None:
        raise RuntimeApprovalError("choose one scope: a project or shared, not both")
    if shared:
        return dict(_SHARED)
    if project is None:
        return None
    identity = _trusted_identity(project, runtime_root, ())
    if identity is None:
        raise RuntimeApprovalError(f"{project} has no certain project identity")
    return {"kind": "project", "project_id": identity, "path": str(_canonical(project))}


def _same_scope(entry: dict, scope: dict) -> bool:
    current = entry.get("scope")
    return isinstance(current, dict) and current.get("kind") == scope["kind"] and (
        scope["kind"] == "shared" or current.get("project_id") == scope["project_id"])


def approve_runtime(executable: str | Path, runtime_root: str | Path, *,
                    project: str | Path | None = None, shared: bool = False) -> dict:
    """Approuve un exécutable pour un projet (``project``) ou pour tous (``shared``).

    L'acte d'opérateur, fait une fois ; aucune portée n'est implicite. Une
    ancienne approbation sans portée du même exécutable est remplacée.
    """

    runtime_root = Path(runtime_root)
    scope = _requested_scope(runtime_root, project, shared)
    if scope is None:
        raise RuntimeApprovalError("an explicit scope is required: a project or shared")
    entry = {**_entry_for(Path(executable), runtime_root), "scope": scope}
    current = _read_entries(runtime_root) if approval_path(runtime_root).exists() else []
    entries = [item for item in current if item["executable"] != entry["executable"]
               or ("scope" in item and not _same_scope(item, scope))]
    entries.append(entry)
    _write_entries(runtime_root, entries)
    # Relire comme le runner le fera : une approbation illisible n'est pas écrite.
    load_approved_runtimes(runtime_root, project=project)
    return entry


def revoke_runtime(executable: str | Path, runtime_root: str | Path, *,
                   project: str | Path | None = None, shared: bool = False) -> bool:
    """Retire les approbations d'un exécutable : d'une portée, ou toutes."""

    runtime_root = Path(runtime_root)
    if not approval_path(runtime_root).exists():
        return False
    scope = _requested_scope(runtime_root, project, shared)
    key = str(Path(os.path.abspath(executable)))
    current = _read_entries(runtime_root)
    kept = [item for item in current if item["executable"] != key
            or (scope is not None and not _same_scope(item, scope))]
    _write_entries(runtime_root, kept)
    return len(kept) != len(current)


def _write_entries(runtime_root: Path, entries: list[dict]) -> None:
    runtime_root.mkdir(parents=True, exist_ok=True)
    target = approval_path(runtime_root)
    temporary = target.with_name(f".{APPROVAL_FILE}.{os.getpid()}.tmp")
    payload = json.dumps(
        {"version": APPROVAL_VERSION, "runtimes": entries}, indent=2, sort_keys=True,
    ) + "\n"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        stream.write(payload)
    os.replace(temporary, target)


def _read_entries(runtime_root: Path) -> list[dict]:
    path = approval_path(runtime_root)
    try:
        info = os.lstat(path)
    except OSError as error:
        raise RuntimeApprovalError(f"cannot read {path}: {error}") from error
    # Le fichier d'approbation appartient à l'opérateur et à lui seul.
    if not stat.S_ISREG(info.st_mode):
        raise RuntimeApprovalError(f"{path} must be a regular file, not a link")
    if info.st_uid != os.getuid():
        raise RuntimeApprovalError(f"{path} is not owned by the operator")
    if info.st_mode & 0o022:
        raise RuntimeApprovalError(f"{path} is writable by other users")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise RuntimeApprovalError(f"{path} is not valid JSON: {error}") from error
    if not isinstance(raw, dict) or set(raw) != {"version", "runtimes"}:
        raise RuntimeApprovalError(f"{path} must declare exactly version and runtimes")
    if raw["version"] not in (APPROVAL_VERSION, LEGACY_APPROVAL_VERSION):
        raise RuntimeApprovalError(f"{path} version must be {APPROVAL_VERSION!r}")
    # Un fichier ancien n'a aucune portée ; un fichier actuel peut garder des
    # entrées anciennes (sans portée) jusqu'à leur révocation.
    allowed = ({_LEGACY_KEYS} if raw["version"] == LEGACY_APPROVAL_VERSION
               else {_LEGACY_KEYS, _ENTRY_KEYS})
    entries = raw["runtimes"]
    if not isinstance(entries, list) or not all(
        isinstance(item, dict) and frozenset(item) in allowed for item in entries
    ):
        raise RuntimeApprovalError(f"{path} runtimes entries are malformed")
    return entries


def _entry_scope(entry: dict, path: Path) -> dict | None:
    """Portée validée d'une entrée ; ``None`` pour une entrée ancienne, sans portée."""

    if "scope" not in entry:
        return None
    scope = entry["scope"]
    if scope == _SHARED:
        return scope
    if (isinstance(scope, dict) and set(scope) == {"kind", "project_id", "path"}
            and scope["kind"] == "project" and isinstance(scope["project_id"], str)
            and _PROJECT_ID.fullmatch(scope["project_id"])
            and isinstance(scope["path"], str) and Path(scope["path"]).is_absolute()):
        return scope
    raise RuntimeApprovalError(f"{path} entry scope is invalid")


def _trusted_identity(project, runtime_root: Path, protected) -> str | None:
    """Identité du projet vérifié, ou ``None`` : seules les entrées partagées valent.

    ``project`` est le dépôt source du run, fixé par Potato (jamais un clone ni
    une valeur d'agent) ; un dossier dans les données de Potato ou du run
    (clones, instantanés, preuves) n'a pas d'identité de projet.
    """

    if project is None:
        return None
    candidate = _canonical(project)
    for internal in (runtime_root, *protected):
        if candidate.is_relative_to(_canonical(internal)):
            return None
    return project_identity(candidate)


def _is_orphan(entry: dict) -> bool:
    """Exécutable absent du disque, ainsi que la racine enregistrée qui le contient.

    Absent veut dire sans aucune entrée de répertoire (pas même un lien cassé) :
    seul un dossier supprimé ou déplacé produit cet état. Un exécutable dont la
    racine existe encore n'est jamais orphelin : il reste soumis au refus.
    """

    executable = Path(entry["executable"])
    if os.path.lexists(executable):
        return False
    return any(
        executable.is_relative_to(Path(root)) and not os.path.lexists(root)
        for root in entry["roots"]
    )


def load_approved_runtimes(
    runtime_root: str | Path,
    *,
    protected=(),
    project: str | Path | None = None,
) -> ApprovedRuntimes | None:
    """Approbations valides, ``None`` sans fichier ; toute anomalie est refusée.

    Seule exception : une entrée dont l'exécutable et sa racine ont disparu est
    orpheline, ignorée sans rien accorder (``ApprovedRuntimes.orphans``).

    Portée : les entrées partagées, et celles du ``project`` vérifié (son dépôt
    source) seulement. Les entrées d'un autre projet sont contrôlées dans leur
    forme mais n'accordent rien ici et n'y bloquent rien ; les anciennes, sans
    portée, n'accordent rien (``ApprovedRuntimes.legacy``). Les contrôles du
    fichier lui-même (propriétaire, droits, format, types) valent pour tous.

    ``protected`` nomme les racines du run qui utilise l'approbation (racine
    effective, sous-racines d'artefacts et de preuves) : le chevauchement est
    contrôlé à l'usage, car `--runtime-root` peut changer d'un run à l'autre.
    """

    runtime_root = Path(runtime_root)
    path = approval_path(runtime_root)
    if not os.path.lexists(path):
        return None
    roots: set[str] = set()
    links: set[str] = set()
    orphans: set[str] = set()
    legacy: set[str] = set()
    identity = _trusted_identity(project, runtime_root, protected)
    entries = _read_entries(runtime_root)
    in_scope = []
    for entry in entries:
        # Types vérifiés AVANT tout parcours : une entrée mal formée est un
        # refus nommé, jamais une exception brute.
        if not isinstance(entry["executable"], str) or not isinstance(
            entry["roots"], list
        ) or not entry["roots"] or not isinstance(entry["links"], list):
            raise RuntimeApprovalError(f"{path} entry types are invalid")
        values = [entry["executable"], *entry["roots"], *entry["links"]]
        if not all(isinstance(item, str) and Path(item).is_absolute() for item in values):
            raise RuntimeApprovalError(f"{path} entry paths must be absolute strings")
        scope = _entry_scope(entry, path)
        if scope is None:
            legacy.add(entry["executable"])
        elif scope["kind"] == "shared" or scope["project_id"] == identity:
            in_scope.append(entry)
    # Toutes les entrées ont passé les contrôles de forme : seules celles de la
    # portée sont maintenant contrôlées en entier, et seules elles accordent.
    for entry in in_scope:
        if _is_orphan(entry):
            # Orpheline : l'exécutable ET la racine approuvée qui le contient ont
            # disparu (projet supprimé ou déplacé). Ignorée, elle n'accorde rien
            # et ne bloque plus les autres projets. Un lien cassé ou redirigé,
            # une racine encore présente restent refusés par les contrôles
            # complets ; les racines encore présentes d'une orpheline sont
            # contrôlées aussi. Si le chemin réapparaît, tout s'applique à nouveau.
            for item in entry["roots"]:
                root = Path(item)
                if os.path.lexists(root):
                    if _canonical(root) != root:
                        raise RuntimeApprovalError(f"{root} is no longer a canonical directory")
                    _validate_root(root, runtime_root, protected)
            orphans.add(entry["executable"])
            continue
        entry_roots = []
        for item in entry["roots"]:
            root = Path(item)
            # Une racine doit rester canonique : un lien posé après coup ne
            # peut pas rediriger l'approbation ailleurs.
            if _canonical(root) != root:
                raise RuntimeApprovalError(f"{root} is no longer a canonical directory")
            _validate_root(root, runtime_root, protected)
            entry_roots.append(root)
        # Les racines enregistrées doivent être exactement celles que la
        # dérivation produit aujourd'hui : un fichier ne porte jamais plus.
        derived = _entry_for(Path(entry["executable"]), runtime_root)
        if sorted(derived["roots"]) != sorted(entry["roots"]):
            raise RuntimeApprovalError(
                f"{entry['executable']} roots differ from its derived runtime roots"
            )
        # La chaîne de liens est re-résolue : le moindre lien redirigé depuis
        # l'approbation (ou un nouveau saut) la rend différente, donc refusée.
        real, hops = _resolve_chain(Path(entry["executable"]))
        if sorted(str(hop) for hop in hops) != sorted(entry["links"]):
            raise RuntimeApprovalError(
                f"{entry['executable']} no longer resolves through its approved links"
            )
        if not any(real.is_relative_to(root) for root in entry_roots):
            raise RuntimeApprovalError(f"{entry['executable']} left its approved runtime")
        roots.update(str(root) for root in entry_roots)
        links.update(entry["links"])
    return ApprovedRuntimes(tuple(sorted(roots)), tuple(sorted(links)),
                            tuple(sorted(orphans)), tuple(sorted(legacy)))


def describe_approvals(runtime_root: str | Path) -> list[dict]:
    """Toutes les entrées, pour `verification-runtime list` : portée et état.

    Le fichier est d'abord relu comme par le runner (contrôles globaux et
    entrées partagées) ; rien de ce qui est rendu ici n'accorde d'accès.
    """

    runtime_root = Path(runtime_root)
    if load_approved_runtimes(runtime_root) is None:
        return []
    described = []
    for entry in _read_entries(runtime_root):
        scope = _entry_scope(entry, approval_path(runtime_root))
        state = "legacy" if scope is None else scope["kind"]
        present = scope is not None and (
            scope["kind"] == "shared"
            or project_identity(scope["path"]) == scope["project_id"])
        described.append({"executable": entry["executable"], "roots": list(entry["roots"]),
                          "kind": state, "project": (scope or {}).get("path"),
                          "project_present": present, "orphan": _is_orphan(entry)})
    return described


def sandbox_rules(approved: ApprovedRuntimes, quoted) -> str:
    """Règles Seatbelt : lecture des racines, métadonnées seules pour y parvenir."""

    metadata: set[Path] = set()
    for item in (*approved.roots, *approved.links):
        path = Path(item)
        metadata.update(parent for parent in path.parents if parent != Path(path.anchor))
    metadata.update(Path(link) for link in approved.links)
    lines = [f"(allow file-read* (subpath {quoted(Path(root))}))" for root in approved.roots]
    lines += [
        f"(allow file-read-metadata (literal {quoted(path)}))" for path in sorted(metadata)
    ]
    return "\n".join(lines)
