"""Gestion des clones writer indépendants du Potato Runtime V1."""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import shutil
import subprocess
import tempfile
import threading
import time
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Sequence

from branding import GIT_EMAIL, GIT_NAME
from durability import sync_canonical_file

if os.name == "posix":
    import fcntl

LEGACY_EMPTY_ROOT_AGE_SECONDS = 3600


class WorkspaceError(Exception):
    """Erreur de préparation ou d'inspection d'un workspace."""


class EmptyAuthorizedSourcesError(WorkspaceError):
    """Un audit ne peut pas partir d'une vue autorisée vide."""

    def __init__(self) -> None:
        super().__init__(
            "authorized_sources_empty: aucun fichier autorisé dans le commit et le "
            "périmètre choisis ; audit arrêté avant tout appel de modèle. Vérifiez "
            "le dépôt et le commit sélectionnés. Les fichiers non suivis, ignorés "
            "ou secrets ne sont pas autorisés ; aucun repli vers le dossier original."
        )


class DirtySourceRepositoryError(WorkspaceError):
    """Le checkout humain contient des changements."""


class ChangeScopeError(WorkspaceError):
    """Le writer a modifié un chemin non autorisé."""


class ProtectedPathError(ChangeScopeError):
    """Le writer a modifié le référentiel d'acceptation figé."""


class WithheldPathError(ChangeScopeError):
    """Le writer a touché un chemin secret ou retenu hors de sa vue."""


class SanitizedWorkspaceError(WorkspaceError):
    """La vue assainie de base_commit ne peut pas être reproduite fidèlement."""

    code = "sanitized_workspace_not_reproducible"

    def __init__(self, detail: str) -> None:
        super().__init__(f"{self.code}: {detail}")


@dataclass(frozen=True)
class SourceRepository:
    path: Path
    base_commit: str


@dataclass(frozen=True)
class WriterWorkspace:
    path: Path
    source_path: Path
    base_commit: str
    run_id: str
    attempt_id: str
    # Workspace synthétique : le diff se calcule contre ce commit, qui porte
    # exactement la vue autorisée ; base_commit reste le vrai commit de base.
    diff_base: str | None = None
    withheld: tuple[str, ...] = ()


@dataclass(frozen=True)
class ChangeSet:
    base_commit: str
    created: tuple[str, ...]
    modified: tuple[str, ...]
    deleted: tuple[str, ...]
    diff: bytes

    @property
    def paths(self) -> tuple[str, ...]:
        return tuple(sorted((*self.created, *self.modified, *self.deleted)))


@dataclass(frozen=True)
class FrozenCandidate:
    package_path: Path
    sha256: str
    manifest: dict[str, object]


def _git(
    repo: Path,
    *args: str,
    text: bool = True,
    input: str | None = None,
    env: dict[str, str] | None = None,
) -> str | bytes:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=False,
        capture_output=True,
        text=text,
        input=input,
        env={**os.environ, **env} if env else None,
    )
    if result.returncode != 0:
        stderr = result.stderr if text else result.stderr.decode(errors="replace")
        raise WorkspaceError(f"git {' '.join(args)} failed: {stderr.strip()}")
    return result.stdout


def _safe_identifier(value: str, label: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9._-]+", value):
        raise WorkspaceError(f"invalid {label}: {value!r}")
    return value


_IN_PROGRESS_MARKERS = (
    ("MERGE_HEAD", "merge"),
    ("CHERRY_PICK_HEAD", "cherry-pick"),
    ("REVERT_HEAD", "revert"),
    ("rebase-merge", "rebase"),
    ("rebase-apply", "rebase"),
)


def validate_source_repo(source_repo: str | Path, base_commit: str) -> SourceRepository:
    source = Path(source_repo).resolve()
    if not source.is_dir():
        raise WorkspaceError(f"source repository does not exist: {source}")

    inside = _git(source, "rev-parse", "--is-inside-work-tree").strip()
    if inside != "true":
        raise WorkspaceError(f"source is not a Git worktree: {source}")

    # Seul l'état suivi par Git compte : les fichiers untracked ou ignorés
    # sont tolérés parce qu'aucun rôle modèle ne les lit jamais (le contenu
    # visible est matérialisé depuis le commit de base, voir
    # `materialize_commit`).
    status = _git(
        source, "status", "--porcelain=v1", "--untracked-files=no",
        "--ignore-submodules=none",
    )
    if status.strip():
        raise DirtySourceRepositoryError(
            f"source repository is dirty (uncommitted tracked changes): {source}"
        )
    for marker, operation in _IN_PROGRESS_MARKERS:
        path = Path(_git(
            source, "rev-parse", "--path-format=absolute", "--git-path", marker,
        ).strip())
        if path.exists():
            raise DirtySourceRepositoryError(
                f"source repository is dirty ({operation} in progress): {source}"
            )

    resolved = _git(source, "rev-parse", "--verify", f"{base_commit}^{{commit}}").strip()
    return SourceRepository(path=source, base_commit=resolved)


def create_writer_clone(
    source_repo: str | Path,
    base_commit: str,
    potato_root: str | Path,
    *,
    run_id: str,
    attempt_id: str,
) -> WriterWorkspace:
    source = validate_source_repo(source_repo, base_commit)
    run_id = _safe_identifier(run_id, "run_id")
    attempt_id = _safe_identifier(attempt_id, "attempt_id")
    clone_path = Path(potato_root).resolve() / "workspaces" / run_id / attempt_id
    if clone_path.exists():
        raise WorkspaceError(f"writer clone already exists: {clone_path}")
    clone_path.parent.mkdir(parents=True, exist_ok=True)

    result = subprocess.run(
        [
            "git",
            "clone",
            "--no-local",
            "--no-hardlinks",
            "--no-checkout",
            str(source.path),
            str(clone_path),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise WorkspaceError(f"independent clone failed: {result.stderr.strip()}")

    try:
        _git(clone_path, "checkout", "--detach", source.base_commit)
        remotes = _git(clone_path, "remote").splitlines()
        for remote in remotes:
            _git(clone_path, "remote", "remove", remote)
        _git(clone_path, "config", "--local", "user.name", GIT_NAME)
        _git(clone_path, "config", "--local", "user.email", GIT_EMAIL)
        _git(clone_path, "config", "--local", "commit.gpgSign", "false")
        _git(clone_path, "config", "--local", "tag.gpgSign", "false")
    except Exception:
        shutil.rmtree(clone_path, ignore_errors=True)
        raise

    return WriterWorkspace(
        path=clone_path,
        source_path=source.path,
        base_commit=source.base_commit,
        run_id=run_id,
        attempt_id=attempt_id,
    )


def create_sanitized_writer_workspace(
    source_repo: str | Path,
    base_commit: str,
    potato_root: str | Path,
    *,
    run_id: str,
    attempt_id: str,
) -> WriterWorkspace:
    """Dépôt Git neuf du writer : la vue assainie de base_commit, sans historique.

    Aucun objet du dépôt source n'y entre : ni secret commité, ni ancien
    commit. Un commit synthétique unique porte exactement les fichiers
    autorisés, avec les blobs et modes de base_commit ; le diff du writer se
    calcule contre lui et reste donc identique à celui d'un clone complet.
    Toute vue non reproductible fidèlement est refusée avant le writer.
    """

    source = validate_source_repo(source_repo, base_commit)
    run_id = _safe_identifier(run_id, "run_id")
    attempt_id = _safe_identifier(attempt_id, "attempt_id")
    path = Path(potato_root).resolve() / "workspaces" / run_id / attempt_id
    if path.exists():
        raise WorkspaceError(f"writer clone already exists: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        view = materialize_commit(
            source.path, source.base_commit, path, exclude_secrets=True,
        )
        diff_base = _commit_sanitized_view(path, view)
    except BaseException as error:
        shutil.rmtree(path, ignore_errors=True)
        if isinstance(error, (WorkspaceError, OSError, ValueError)) and not isinstance(
            error, SanitizedWorkspaceError
        ):
            raise SanitizedWorkspaceError(str(error)) from error
        raise
    return WriterWorkspace(
        path=path,
        source_path=source.path,
        base_commit=source.base_commit,
        run_id=run_id,
        attempt_id=attempt_id,
        diff_base=diff_base,
        withheld=tuple(view["withheld"]),
    )


def _commit_sanitized_view(path: Path, view: dict) -> str:
    """Indexe et commite la vue matérialisée, puis prouve son identité."""

    # Sans modèle : aucun hook ni fichier hérité de la configuration locale.
    _git(path, "init", "-q", "--template=")
    for key, value in (
        ("user.name", GIT_NAME), ("user.email", GIT_EMAIL),
        ("commit.gpgSign", "false"), ("tag.gpgSign", "false"),
    ):
        _git(path, "config", "--local", key, value)
    entries = view["entries"]
    regular = [(mode, oid, item) for mode, oid, item in entries if mode != "120000"]
    links = [(mode, oid, item) for mode, oid, item in entries if mode == "120000"]
    # Blobs écrits depuis les octets matérialisés, sans filtre : leur
    # identifiant doit être celui de base_commit.
    hashed = _git(
        path, "hash-object", "-w", "--no-filters", "--stdin-paths",
        input="".join(f"{item}\n" for _, _, item in regular),
    ).split() if regular else []
    for (_, _, item), oid in zip(links, (
        _git(path, "hash-object", "-w", "--stdin",
             input=os.readlink(path / item)).strip()
        for _, _, item in links
    )):
        hashed.append(oid)
    produced = [*regular, *links]
    if len(hashed) != len(produced):
        raise SanitizedWorkspaceError("blob count differs from the authorized view")
    for (mode, oid, item), written in zip(produced, hashed):
        on_disk = path / item
        if on_disk.is_symlink():
            actual_mode = "120000"
        else:
            actual_mode = "100755" if os.access(on_disk, os.X_OK) else "100644"
        if written != oid or actual_mode != mode:
            raise SanitizedWorkspaceError(f"{item} differs from base_commit")
    _git(path, "update-index", "-z", "--add", "--index-info", input="".join(
        f"{mode} {oid}\t{item}\0" for mode, oid, item in produced
    ))
    tree = _git(path, "write-tree").strip()
    date = f"@{view['timestamp']} +0000"
    commit = _git(
        path, "commit-tree", tree, "-m", f"potato: authorized view of {view['commit']}",
        env={"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date},
    ).strip()
    _git(path, "update-ref", "--no-deref", "HEAD", commit)
    indexed = _git(path, "ls-tree", "-r", "-z", "--full-tree", commit).split("\0")
    if sorted(filter(None, indexed)) != sorted(
        f"{mode} blob {oid}\t{item}" for mode, oid, item in produced
    ):
        raise SanitizedWorkspaceError("synthetic commit differs from the authorized view")
    # Même opération que l'inspection du writer : rien ne doit apparaître
    # avant qu'il ait écrit (filtres, fins de ligne, attributs exotiques).
    _git(path, "add", "-A")
    parasites = _git(path, "diff", "--cached", "--name-only", "-z", commit)
    untracked = _git(path, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    if parasites.strip("\0") or untracked.strip("\0"):
        raise SanitizedWorkspaceError("authorized view is not clean once indexed")
    return commit


def git_source(source: str | Path) -> bool:
    """Vrai si ``source`` est dans un worktree Git (sa vue modèle vient d'un commit)."""

    result = subprocess.run(
        ["git", "-C", str(source), "rev-parse", "--is-inside-work-tree"],
        check=False, capture_output=True, text=True,
    )
    return result.returncode == 0 and result.stdout.strip() == "true"


def local_files_outside_commit(source: str | Path) -> dict[str, int]:
    """Nombre de fichiers untracked et d'entrées ignorées : jamais leurs noms ni contenus."""

    entries = _git(
        Path(source), "status", "--porcelain=v1", "-z", "--untracked-files=all",
        "--ignored=traditional",
    ).split("\0")
    return {
        "untracked": sum(entry.startswith("?? ") for entry in entries),
        "ignored": sum(entry.startswith("!! ") for entry in entries),
    }


def _read_blobs(repo: Path, oids: Sequence[str]):
    """Contenu brut des blobs, sans filtre, attribut ni conversion de fin de ligne."""

    process = subprocess.Popen(
        ["git", "-C", str(repo), "cat-file", "--batch"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )

    def feed() -> None:
        try:
            for oid in oids:
                process.stdin.write(f"{oid}\n".encode())
            process.stdin.close()
        except (OSError, ValueError):
            pass  # processus arrêté avant la fin : rien à lire de plus

    writer = threading.Thread(target=feed, daemon=True)
    writer.start()
    try:
        for oid in oids:
            header = process.stdout.readline().split()
            if len(header) != 3 or header[0].decode() != oid or header[1] != b"blob":
                raise WorkspaceError(f"cannot read blob {oid} from base commit")
            size = int(header[2])
            content = process.stdout.read(size)
            if len(content) != size or process.stdout.read(1) != b"\n":
                raise WorkspaceError(f"incomplete blob {oid} from base commit")
            yield content
    finally:
        # Lecture interrompue (erreur d'écriture d'un fichier) : arrêter git
        # avant d'attendre le thread, qui resterait sinon bloqué sur un tube plein.
        if process.poll() is None:
            process.kill()
        writer.join()
        process.stdout.close()
        process.wait()


def materialize_commit(
    source: str | Path,
    commit: str,
    destination: str | Path,
    *,
    exclude_secrets: bool = False,
) -> dict:
    """Écrit dans ``destination`` le contenu exact de ``commit`` pour ``source``.

    Le checkout humain sert seulement à trouver le dépôt et le sous-dossier :
    rien n'y est lu. Les blobs sont lus bruts (ni filtre smudge, ni
    export-ignore, ni réseau) ; les sous-modules et les liens qui sortent de
    l'arbre ne sont pas matérialisés, comme dans la copie readonly. Les dates
    sont celles du commit : deux matérialisations du même commit ont la même
    empreinte.
    """

    repo = Path(source).resolve()
    target = Path(destination)
    resolved = _git(repo, "rev-parse", "--verify", f"{commit}^{{commit}}").strip()
    prefix = _git(repo, "rev-parse", "--show-prefix").strip().rstrip("/")
    timestamp = int(_git(repo, "show", "-s", "--format=%ct", resolved).strip())
    tree = f"{resolved}:{prefix}" if prefix else resolved
    listing = _git(repo, "ls-tree", "-r", "-z", "--full-tree", tree)
    files: list[tuple[str, str, str]] = []
    excluded: list[str] = []
    # Chemins du commit absents de la vue : secrets, sous-modules, chemins
    # invalides et liens qui sortent de l'arbre.
    withheld: list[str] = []
    for entry in filter(None, listing.split("\0")):
        meta, path = entry.split("\t", 1)
        mode, kind, oid = meta.split()
        parts = PurePosixPath(path).parts
        if kind != "blob" or path.startswith("/") or any(
            part in {"", ".", "..", ".git"} for part in parts
        ):
            withheld.append(path)
            continue
        if exclude_secrets:
            secret = next(
                (index for index, part in enumerate(parts) if is_secret_name(part)), None
            )
            if secret is not None:
                excluded.append("/".join(parts[:secret + 1]))
                continue
        files.append((mode, oid, path))
    target.mkdir(parents=True, exist_ok=False)
    nanoseconds = timestamp * 1_000_000_000
    written: list[tuple[str, str, str]] = []
    for (mode, oid, path), content in zip(
        files, _read_blobs(repo, [oid for _, oid, _ in files]), strict=True,
    ):
        output = target / path
        output.parent.mkdir(parents=True, exist_ok=True)
        if mode == "120000":
            link = content.decode("utf-8", "surrogateescape")
            inside = posixpath.normpath(posixpath.join(posixpath.dirname(path), link))
            if posixpath.isabs(link) or inside == ".." or inside.startswith("../"):
                withheld.append(path)
                continue
            os.symlink(link, output)
        else:
            output.write_bytes(content)
            output.chmod(0o755 if mode == "100755" else 0o644)
            os.utime(output, ns=(nanoseconds, nanoseconds))
        written.append((mode, oid, path))
    return {
        "commit": resolved,
        "excluded_secrets": sorted(set(excluded)),
        "withheld": sorted({*withheld, *excluded}),
        # (mode, blob, chemin) de chaque fichier écrit : base du contrôle d'identité.
        "entries": written,
        "timestamp": timestamp,
    }


SOURCE_INVENTORY_MAX_FILES = 200
SOURCE_INVENTORY_MAX_FILE_BYTES = 1_048_576
SOURCE_INVENTORY_PRUNED_DIRECTORIES = frozenset({".git"})


GIT_HISTORY_COMMITS = 20
GIT_HISTORY_MAX_CHARS = 48_000


def _history_line(raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


_CREDENTIAL_ASSIGNMENT = re.compile(
    r"(?i)(\b[\w.-]*(?:key|token|secret|passw(?:or)?d|pwd|credential|private|auth)[\w.-]*)"
    r"([\"']?\s*[:=]\s*)([\"']?)([^\"'\s,;]{6,})\3")
_PEM_BLOCK = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE "
                        r"KEY-----|\Z)", re.S)
_URL_CREDENTIALS = re.compile(r"(\b[a-z][a-z0-9+.-]*://[^\s/:@]+:)[^\s/@]+(@)", re.I)
_CREDENTIAL_TOKEN = re.compile(r"\b(?:sk-[A-Za-z0-9_-]{8,}|ghp_[A-Za-z0-9]{20,}|"
                               r"github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}|"
                               r"xox[baprs]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{30,})")


def _secret_values(git: list[str], commit: str, secrets: Sequence[str]) -> set[str]:
    """Valeurs écrites un jour dans un fichier secret du projet (« KEY=valeur »)."""

    if not secrets:
        return set()
    try:
        raw = subprocess.run([*git, "log", "-p", "--no-color", "--format=", commit, "--",
                              *(f":(top){name}" for name in secrets)],
                             check=False, capture_output=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return set()
    values = set()
    for line in raw.decode("utf-8", errors="replace").splitlines():
        if line[:1] in "+-" and not line.startswith(("+++", "---")):
            _, separator, value = line[1:].partition("=")
            if not separator:
                _, separator, value = line[1:].partition(":")
            value = value.strip().strip("\"'")
            if separator and len(value) >= 6:
                values.add(value)
    return values


def git_history_context(repository: str | Path, commit: str,
                        excluded: Sequence[str] = (), *, paths: Sequence[str] | None = None) -> dict:
    """Historique Git du projet de la mission, jusqu'au commit du run seulement.

    Les rôles readonly lisent une copie sans `.git` : une mission qui exige
    l'historique ne pouvait donc jamais être vérifiée. Ce texte (commits, auteurs,
    dates, diffs) est une preuve en lecture seule, identique pour chaque rôle ;
    les fichiers secrets exclus de la copie le sont aussi des diffs. Aucun autre
    dépôt n'est lu.
    """

    record = {"kind": "git_history", "commit": commit, "available": False,
              "content": "", "truncated": False, "error": None,
              "note": "Git history of the mission project up to the run's base commit "
                      "(git log -p, newest first). The workspace copy has no .git "
                      "directory: this is the authorized history evidence."}
    if not commit:
        record["error"] = "no base commit"
        return record
    # Tout fichier secret de l'historique (même supprimé depuis) est exclu des diffs, avec
    # la règle des copies readonly : jamais une valeur commitée par erreur.
    git = ["git", "-c", "core.quotePath=false", "-C", str(repository)]
    try:
        # -z : un chemin non ASCII (« clés/.env ») reste lisible, jamais entre guillemets.
        touched = subprocess.run(
            [*git, "log", "-z", "--no-renames", "--format=", "--name-only", commit,
             *(["--", *(f":(literal){name}" for name in paths)] if paths is not None else [])],
            check=False, capture_output=True, timeout=20,
        ).stdout.decode("utf-8", errors="replace").split("\0")
    except (OSError, subprocess.SubprocessError):
        touched = []
    # Deux bases de chemins : `excluded` (copie figée) est relatif au workspace, ceux de
    # `git log` le sont à la racine du dépôt (`:(top)`), même pour un sous-dossier.
    secrets: set[str] = set()
    for path in touched:
        if not path.strip():
            continue
        parts = PurePosixPath(path.strip()).parts
        index = next((i for i, part in enumerate(parts) if is_secret_name(part)), None)
        if index is not None:
            secrets.add("/".join(parts[:index + 1]))
    pathspec = [*(f":(literal){name}" for name in paths)] if paths is not None else ["."]
    pathspec += [*(f":(exclude){name}" for name in sorted(set(excluded))),
                *(f":(top,exclude){name}" for name in sorted(secrets))]
    values = _secret_values(git, commit, sorted(secrets))
    secrets |= set(excluded)
    try:
        done = subprocess.run(
            [*git, "log", "--no-color", "--date=iso-strict",
             "--format=commit %H%nAuthor: %an%nDate: %ad%n%n    %s%n", "--stat", "-p",
             "-n", str(GIT_HISTORY_COMMITS), commit, "--", *pathspec],
            check=False, capture_output=True, timeout=20,
        )
    except (OSError, subprocess.SubprocessError) as error:
        record["error"] = f"{type(error).__name__}: {error}"[:500]
        return record
    if done.returncode != 0:
        record["error"] = done.stderr.decode(errors="replace")[-500:]
        return record
    # Ligne par ligne : un diff de document CP1252 reste lisible à côté de code UTF-8.
    from redaction import redact_sensitive

    text = redact_sensitive("".join(_history_line(line)
                                    for line in done.stdout.splitlines(keepends=True)))
    # Une clé déplacée du code vers `.env` reste dans les anciens diffs : les valeurs des
    # fichiers secrets et toute affectation de type clé/mot de passe sont masquées.
    for value in sorted(values, key=len, reverse=True):
        text = text.replace(value, "[REDACTED]")
    text = _CREDENTIAL_ASSIGNMENT.sub(lambda m: m.group(1) + m.group(2) + m.group(3)
                                      + "[REDACTED]" + m.group(3), text)
    text = _CREDENTIAL_TOKEN.sub("[REDACTED]", text)
    text = _PEM_BLOCK.sub("[REDACTED PRIVATE KEY]", text)
    text = _URL_CREDENTIALS.sub(lambda m: m.group(1) + "[REDACTED]" + m.group(2), text)
    record["available"] = bool(text.strip())
    if not record["available"]:
        record["error"] = "no authorized history in the selected commit and scope"
    record["excluded_secrets"] = sorted(secrets)
    record["truncated"] = len(text) > GIT_HISTORY_MAX_CHARS
    record["content"] = text[:GIT_HISTORY_MAX_CHARS]
    return record


def authorized_source_inventory(
    source_workspace: str | Path,
    *,
    base_commit: str = "",
    max_files: int = SOURCE_INVENTORY_MAX_FILES,
    source_commit: str | None = None,
) -> dict:
    """Inventaire des sources autorisées d'un parcours, avec leur provenance.

    Le contexte de source d'un rôle readonly valait ``null`` partout sauf pour
    l'historique Git d'un investigateur. Les agents recevaient donc un
    répertoire de travail contenant bien une copie readonly des sources, sans
    qu'aucun élément du contrat ne dise que ces fichiers étaient l'autorité ni
    comment les citer. Cet inventaire nomme les fichiers, leur empreinte et
    leur origine ; il ne change ni les permissions ni le contenu de la copie.
    """

    source = Path(source_workspace)
    if source_commit is not None and source.is_dir():
        # Checkout vivant : on inventorie le commit, jamais le dossier humain.
        with tempfile.TemporaryDirectory() as scratch:
            view = Path(scratch) / "view"
            materialize_commit(source, source_commit, view, exclude_secrets=True)
            inventory = authorized_source_inventory(
                view, base_commit=base_commit, max_files=max_files,
            )
        inventory["origin"] = str(source.resolve())
        return inventory
    if not source.is_dir():
        return {
            "kind": "workspace_sources",
            "available": False,
            "origin": str(source),
            "base_commit": base_commit,
            "files": [],
            "truncated": False,
        }
    source = source.resolve()
    files: list[dict] = []
    truncated = False
    for directory, names, filenames in os.walk(source):
        names[:] = sorted(
            name for name in names if name not in SOURCE_INVENTORY_PRUNED_DIRECTORIES
            and not is_secret_name(name)
        )
        for filename in sorted(filenames):
            if is_secret_name(filename):
                continue
            candidate = Path(directory) / filename
            if candidate.is_symlink() or not candidate.is_file():
                continue
            # Un worktree porte un fichier `.git` (pointeur gitdir) que la
            # copie readonly exclut : l'inventorier promettait un fichier
            # absent, que les agents cherchaient en vain.
            if filename == ".git":
                continue
            if len(files) >= max_files:
                truncated = True
                break
            size = candidate.stat().st_size
            entry = {
                "path": str(candidate.relative_to(source)),
                "bytes": size,
            }
            if size <= SOURCE_INVENTORY_MAX_FILE_BYTES:
                entry["sha256"] = hashlib.sha256(candidate.read_bytes()).hexdigest()
            else:
                entry["sha256"] = None
                entry["note"] = "not digested: larger than the inventory bound"
            files.append(entry)
        if truncated:
            break
    return {
        "kind": "workspace_sources",
        "available": bool(files),
        "origin": str(source),
        "base_commit": base_commit,
        "note": (
            "These files are the authorized sources of this run. A readonly "
            "copy of them is present in your workspace at the same relative "
            "paths. Read them, and anchor a claim on the path and the place "
            "inside the file that carries it. If a source is absent, report the "
            "missing evidence; never substitute files from an original repository, "
            "live_origin, or any path outside your assigned workspace."
        ),
        "files": files,
        "truncated": truncated,
    }


def create_readonly_snapshot(
    source_workspace: str | Path,
    potato_root: str | Path,
    *,
    execution_id: str,
    source_commit: str | None = None,
    materialized: bool = False,
) -> Path:
    """Copie jetable pour qu'un agent readonly ne touche jamais le checkout humain.

    Un worktree Git n'est jamais copié : la vue est matérialisée depuis
    ``source_commit`` (``HEAD`` par défaut), sans fichier untracked ni ignoré,
    et sans secret commité (même vue assainie que les sources figées).
    ``materialized`` désigne un arbre déjà produit par Potato (sources
    figées), copié tel quel.
    """

    source = Path(source_workspace).resolve()
    root = Path(potato_root).resolve()
    if not source.is_dir():
        raise WorkspaceError(f"readonly source does not exist: {source}")
    if root == source or root.is_relative_to(source):
        raise WorkspaceError("readonly snapshot root must be outside source workspace")
    execution_id = _safe_identifier(execution_id, "execution_id")
    destination = root / "readonly" / execution_id
    if destination.exists():
        raise WorkspaceError(f"readonly snapshot already exists: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    lease_dir = root / "leases"
    lease_dir.mkdir(parents=True, exist_ok=True)
    (lease_dir / execution_id).touch(exist_ok=False)

    try:
        expected = source_fingerprint(source) if materialized else None
        if not materialized and (source_commit is not None or git_source(source)):
            materialize_commit(
                source, source_commit or "HEAD", destination, exclude_secrets=True,
            )
        else:
            shutil.copytree(
                source, destination, symlinks=True,
                ignore=_frozen_ignore(source) if materialized else _readonly_ignore(source),
                copy_function=shutil.copy2 if materialized else _copy_present,
            )
        if expected is not None and (source_fingerprint(source) != expected or
                                     source_fingerprint(destination) != expected):
            raise WorkspaceError("authorized_source_transfer_changed")
    except BaseException:
        shutil.rmtree(destination, ignore_errors=True)
        (lease_dir / execution_id).unlink(missing_ok=True)
        raise
    return destination


def _copy_present(source: str, destination: str) -> str:
    """Copie d'un dossier vivant (sans Git) : un fichier supprimé entre la liste et sa
    copie (journal SQLite refermé, fichier temporaire) est simplement absent de la copie.
    Tout autre échec reste une erreur, y compris si le fichier existe encore."""

    try:
        return shutil.copy2(source, destination)
    except FileNotFoundError:
        if os.path.lexists(source):
            raise
        return destination


def _readonly_ignore(source: Path):
    """Règle de copie readonly : ni `.git`, ni lien qui sort de la source."""

    def ignore(directory: str, names: list[str]) -> set[str]:
        ignored = {".git"} & set(names)
        current = Path(directory)
        for name in names:
            candidate = current / name
            if candidate.is_symlink():
                try:
                    candidate.resolve().relative_to(source)
                except (OSError, ValueError):
                    ignored.add(name)
        return ignored

    return ignore


FROZEN_SOURCES_DIRECTORY = "frozen-sources"

# Fichiers et dossiers de secrets que la copie figée ne duplique jamais. Les
# modèles (.env.example…) restent : ils documentent sans rien révéler.
SECRET_FILE_NAMES = frozenset({
    ".env", ".envrc", ".netrc", ".npmrc", ".pypirc", ".git-credentials",
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
    "credentials.json", "service-account.json",
    "secrets.json", "secrets.yaml", "secrets.yml", "secrets.toml",
})
SECRET_DIRECTORY_NAMES = frozenset({".ssh", ".aws", ".gnupg", ".kube", ".docker"})
SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".tfvars")
ENV_TEMPLATE_SUFFIXES = frozenset({"example", "sample", "template", "dist"})


def is_secret_name(name: str) -> bool:
    """Nom qui désigne, par convention, un fichier ou dossier de secrets."""

    lowered = name.lower()
    if lowered in SECRET_FILE_NAMES or lowered in SECRET_DIRECTORY_NAMES:
        return True
    if lowered.startswith(".env."):
        return lowered.rsplit(".", 1)[-1] not in ENV_TEMPLATE_SUFFIXES
    return lowered.endswith(SECRET_SUFFIXES)


def _frozen_ignore(source: Path, excluded: list[str] | None = None):
    """Règle readonly, plus l'exclusion des secrets ; note les chemins écartés."""

    base = _readonly_ignore(source)

    def ignore(directory: str, names: list[str]) -> set[str]:
        ignored = base(directory, names)
        for name in names:
            if name not in ignored and is_secret_name(name):
                ignored.add(name)
                if excluded is not None:
                    excluded.append(
                        (Path(directory) / name).relative_to(source).as_posix()
                    )
        return ignored

    return ignore


def source_fingerprint(source_workspace: str | Path) -> dict:
    """Empreinte d'un arbre de sources, selon la même règle que la copie figée.

    Chaque fichier compte par son chemin, sa taille, sa date de modification
    et l'empreinte de ses octets ; un lien, par sa cible. L'arbre
    entier est parcouru : un inventaire tronqué ne verrait pas un changement
    au-delà de sa borne.
    """

    source = Path(source_workspace).resolve()
    ignore = _frozen_ignore(source)
    digest = hashlib.sha256()
    count = 0
    for directory, names, filenames in os.walk(source):
        skipped = ignore(directory, [*names, *filenames])
        names[:] = sorted(name for name in names if name not in skipped)
        for filename in sorted(filenames):
            if filename in skipped:
                continue
            path = Path(directory) / filename
            relative = path.relative_to(source).as_posix()
            if path.is_symlink():
                entry = f"L\0{relative}\0{os.readlink(path)}"
            else:
                stat = path.stat()
                with path.open("rb") as stream:
                    content_digest = hashlib.file_digest(stream, "sha256").hexdigest()
                entry = f"F\0{relative}\0{stat.st_size}\0{stat.st_mtime_ns}\0{content_digest}"
            digest.update(entry.encode("utf-8", "surrogateescape") + b"\n")
            count += 1
    return {"digest": digest.hexdigest(), "files": count}


def freeze_sources(
    source_workspace: str | Path,
    runtime_root: str | Path,
    *,
    freeze_id: str,
    source_commit: str | None = None,
    require_files: bool = False,
) -> dict:
    """Fige une fois, au lancement d'un run, les sources que ses rôles readonly liront.

    Chaque tâche readonly copiait le workspace vivant au moment où elle
    démarrait : un fichier créé pendant le run était vu par le juge et la
    synthèse, pas par les candidats. Toutes les tâches copient désormais
    depuis cette unique copie figée.
    """

    source = Path(source_workspace).resolve()
    root = Path(runtime_root).resolve()
    if not source.is_dir():
        raise WorkspaceError(f"frozen source does not exist: {source}")
    if root == source or root.is_relative_to(source):
        raise WorkspaceError("frozen sources must live outside the source workspace")
    freeze_id = _safe_identifier(freeze_id, "freeze_id")
    destination = root / FROZEN_SOURCES_DIRECTORY / freeze_id
    if destination.exists():
        raise WorkspaceError(f"frozen sources already exist: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    excluded: list[str] = []
    record: dict = {}
    try:
        if source_commit is not None or git_source(source):
            # Un dépôt Git est figé depuis son commit : le checkout vivant
            # (untracked, ignorés comme .env) n'atteint aucun rôle.
            materialized = materialize_commit(
                source, source_commit or "HEAD", destination, exclude_secrets=True,
            )
            excluded = materialized["excluded_secrets"]
            record = {
                "base_commit": materialized["commit"],
                "live_head": _git(source, "rev-parse", "HEAD").strip(),
            }
        else:
            shutil.copytree(
                source, destination, symlinks=True,
                ignore=_frozen_ignore(source, excluded), copy_function=_copy_present,
            )
        fingerprint = source_fingerprint(destination)
        if require_files and not authorized_source_inventory(destination)["files"]:
            raise EmptyAuthorizedSourcesError()
    except BaseException:
        # Une copie à moitié faite ne doit pas rester sur le disque.
        shutil.rmtree(destination, ignore_errors=True)
        raise
    return {
        "path": str(destination),
        "origin": str(source),
        "fingerprint": fingerprint["digest"],
        "files": fingerprint["files"],
        # Noms seulement : le contenu d'un secret n'est ni copié ni lu.
        "excluded_secrets": sorted(excluded),
        **({"require_files": True} if require_files else {}),
        **record,
    }


def live_source_changed(live: str | Path, record: dict) -> bool:
    """Le checkout vivant a-t-il bougé depuis le gel ? (aucun rôle ne l'aurait vu)

    Pour un gel depuis un commit, seuls comptent un HEAD déplacé ou des
    changements suivis : un fichier untracked ou ignoré ne change rien.
    """

    if "live_head" not in record:
        return source_fingerprint(live)["digest"] != record.get("fingerprint")
    try:
        head = _git(Path(live), "rev-parse", "HEAD").strip()
        tracked = _git(
            Path(live), "status", "--porcelain=v1", "--untracked-files=no",
            "--ignore-submodules=none",
        )
    except WorkspaceError:
        return True
    return head != record["live_head"] or bool(tracked.strip())


def frozen_sources_problem(record: dict) -> str | None:
    """Raison d'arrêt si la copie figée a disparu ou changé, sinon ``None``."""

    path = Path(str(record.get("path", "")))
    if not path.is_dir():
        return "frozen_sources_missing"
    if record.get("require_files") and not authorized_source_inventory(path)["files"]:
        return "authorized_sources_empty"
    if source_fingerprint(path)["digest"] != record.get("fingerprint"):
        return "frozen_sources_changed"
    return None


def release_frozen_sources(record: dict, runtime_root: str | Path) -> None:
    """Retire la copie figée d'un run terminé ; jamais un chemin hors de sa racine."""

    allowed = (Path(runtime_root).resolve() / FROZEN_SOURCES_DIRECTORY).resolve()
    target = Path(str(record.get("path", ""))).resolve()
    if target == allowed or not target.is_relative_to(allowed):
        return
    shutil.rmtree(target, ignore_errors=True)


def destroy_readonly_snapshot(snapshot: str | Path, potato_root: str | Path) -> None:
    target = Path(snapshot).resolve()
    allowed = (Path(potato_root).resolve() / "readonly").resolve()
    if target == allowed or not target.is_relative_to(allowed):
        raise WorkspaceError("refusing to destroy a path outside readonly snapshots")
    lease = Path(potato_root).resolve() / "leases" / target.name
    if os.name == "posix" and lease.is_file():
        try:
            with lease.open("rb") as stream:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return  # un descendant peut encore utiliser le snapshot
    if target.exists():
        shutil.rmtree(target)
    lease.unlink(missing_ok=True)


def reap_readonly_snapshots(parent: str | Path) -> list[Path]:
    """Retire seulement les racines Potato dont le processus propriétaire a disparu."""

    parent = Path(parent).resolve()
    removed: list[Path] = []
    if not parent.is_dir():
        return removed
    for root in parent.iterdir():
        try:
            eligible = root.is_dir() and not root.is_symlink() and bool(re.fullmatch(r"[0-9a-f]{32}", root.name))
        except (OSError, ValueError):
            continue
        if not eligible:
            continue
        owner = root / "owner.json"
        try:
            legacy = not owner.exists()
        except (OSError, ValueError):
            continue
        if legacy:
            # Anciennes racines sans propriétaire : seules les copies absentes
            # et les répertoires vides, âgés d'une heure, sont clairement sûrs.
            try:
                children = list(root.iterdir())
                if time.time() - root.stat().st_mtime > LEGACY_EMPTY_ROOT_AGE_SECONDS and all(
                    child.name == "readonly" and child.is_dir() and not child.is_symlink()
                    and not any(child.iterdir()) for child in children
                ):
                    shutil.rmtree(root)
                    removed.append(root)
            except (OSError, ValueError):
                continue  # racine ambiguë ou illisible : la conserver
            continue
        try:
            identity = json.loads(owner.read_text(encoding="utf-8"))
            if identity.get("lease_version") != 1:
                continue
            pid = identity["pid"]
            if not isinstance(pid, int) or pid <= 0:
                continue
            os.kill(pid, 0)
        except ProcessLookupError:
            if os.name != "posix":
                continue
            active = False
            for snapshot in (root / "readonly").iterdir() if (root / "readonly").is_dir() else ():
                lease = root / "leases" / snapshot.name
                try:
                    with lease.open("rb") as stream:
                        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    active = True
                    continue
                except OSError:
                    continue  # absence de preuve : ne pas supprimer cette copie
                shutil.rmtree(snapshot)
                lease.unlink(missing_ok=True)
            if not active and not any((root / "readonly").iterdir() if (root / "readonly").is_dir() else ()):
                shutil.rmtree(root)
                removed.append(root)
        except (OSError, ValueError, KeyError, TypeError):
            continue  # propriétaire inconnu : ne jamais supprimer à l'aveugle
    return removed


def inspect_changes(workspace: WriterWorkspace) -> ChangeSet:
    # L'index du clone est jetable et sert à inclure aussi les fichiers non suivis.
    _git(workspace.path, "add", "-A")
    diff_base = workspace.diff_base or workspace.base_commit
    raw_names = _git(
        workspace.path,
        "diff",
        "--cached",
        "--name-status",
        "--no-renames",
        "-z",
        diff_base,
    )
    parts = raw_names.split("\0")
    entries = [part for part in parts if part]
    created: list[str] = []
    modified: list[str] = []
    deleted: list[str] = []
    for index in range(0, len(entries), 2):
        status, path = entries[index : index + 2]
        if status == "A":
            created.append(path)
        elif status == "D":
            deleted.append(path)
        else:
            modified.append(path)

    diff = _git(
        workspace.path,
        "diff",
        "--cached",
        "--binary",
        "--full-index",
        "--no-ext-diff",
        diff_base,
        text=False,
    )
    return ChangeSet(
        base_commit=workspace.base_commit,
        created=tuple(sorted(created)),
        modified=tuple(sorted(modified)),
        deleted=tuple(sorted(deleted)),
        diff=diff,
    )


def _path_is_allowed(path: str, patterns: Sequence[str]) -> bool:
    for pattern in patterns:
        normalized = pattern.strip()
        if not normalized:
            continue
        scope_path = PurePosixPath(normalized)
        if scope_path.is_absolute() or ".." in scope_path.parts:
            continue
        normalized = normalized.removeprefix("./")
        if PurePosixPath(path).match(normalized):
            return True
        if normalized.endswith("/**"):
            prefix = normalized.removesuffix("/**").rstrip("/")
        elif not any(character in normalized for character in "*?["):
            prefix = normalized.rstrip("/")
        else:
            prefix = ""
        if prefix and (path == prefix or path.startswith(f"{prefix}/")):
            return True
    return False


def validate_change_scope(changes: ChangeSet, change_scope: Sequence[str]) -> None:
    refused = [path for path in changes.paths if not _path_is_allowed(path, change_scope)]
    if refused:
        raise ChangeScopeError(f"changes outside allowed scope: {', '.join(refused)}")


def validate_withheld_paths(changes: ChangeSet, withheld: Sequence[str]) -> None:
    """Un writer ne crée ni ne modifie un secret, ni un chemin retenu de sa vue."""

    def refused(path: str) -> bool:
        if any(is_secret_name(part) for part in PurePosixPath(path).parts):
            return True
        return any(path == item or path.startswith(f"{item}/") for item in withheld)

    touched = sorted(path for path in changes.paths if refused(path))
    if touched:
        raise WithheldPathError(
            f"changes to secret or withheld paths: {', '.join(touched)}"
        )


def validate_protected_paths(changes: ChangeSet, protected: Sequence[str]) -> None:
    """Le référentiel qui sert à accepter le candidat ne lui appartient pas.

    Un candidat peut ajouter ses propres tests ; il ne peut pas remplacer ceux
    contre lesquels il est jugé, ni la configuration qui les charge.
    """

    refused = [path for path in changes.paths if _path_is_allowed(path, protected)]
    if refused:
        # Le genre de changement est nommé : un renommage apparaît en suppression
        # (`--no-renames`), une réécriture ou un changement de mode en modification.
        kinds = {**{path: "created" for path in changes.created},
                 **{path: "modified" for path in changes.modified},
                 **{path: "deleted" for path in changes.deleted}}
        raise ProtectedPathError(
            "changes touch the frozen acceptance reference: "
            + ", ".join(f"{path} ({kinds.get(path, 'changed')})" for path in refused)
        )


def protected_matches(paths: Sequence[str], protected: Sequence[str]) -> tuple[str, ...]:
    """Chemins d'une liste qui appartiennent au référentiel protégé."""

    return tuple(path for path in paths if _path_is_allowed(path, protected))


def scope_rejection_details(
    changes: ChangeSet, change_scope: Sequence[str], protected: Sequence[str],
) -> dict[str, list[str]]:
    """Chemins refusés d'un candidat, par cause : déterministe, sans aucun contenu.

    Les chemins retenus de la vue (secrets) ne sont jamais nommés ici.
    """

    return {
        "out_of_scope": sorted(
            path for path in changes.paths if not _path_is_allowed(path, change_scope)
        ),
        "protected": sorted(protected_matches(changes.paths, protected)),
    }


def writable_zone(change_scope: Sequence[str], protected: Sequence[str]) -> list[str]:
    """Motifs du périmètre qui ne sont pas entièrement couverts par le référentiel
    protégé : là seulement un candidat peut créer un fichier (un test compris)."""

    zone = []
    for pattern in change_scope:
        root = pattern.strip().removeprefix("./").removesuffix("/**").rstrip("/")
        if root in {"", "**", "*"} or not _path_is_allowed(root, protected):
            zone.append(pattern)
    return zone


def freeze_candidate(
    workspace: WriterWorkspace,
    changes: ChangeSet,
    artifacts_root: str | Path,
) -> FrozenCandidate:
    # Une seconde inspection empêche de figer un état différent de celui contrôlé.
    current = inspect_changes(workspace)
    if current != changes:
        raise WorkspaceError("workspace changed after inspection")

    manifest: dict[str, object] = {
        "format": "potato-candidate-v1",
        "base_commit": changes.base_commit,
        "created": list(changes.created),
        "modified": list(changes.modified),
        "deleted": list(changes.deleted),
    }
    manifest_bytes = (
        json.dumps(manifest, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        + "\n"
    ).encode()

    package_dir = (
        Path(artifacts_root).resolve() / workspace.run_id / workspace.attempt_id
    )
    package_dir.mkdir(parents=True, exist_ok=True)
    package_path = package_dir / "candidate.zip"

    with zipfile.ZipFile(package_path, "x", compression=zipfile.ZIP_STORED) as package:
        for name, content in (
            ("manifest.json", manifest_bytes),
            ("changes.diff", changes.diff),
        ):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_STORED
            info.external_attr = 0o100644 << 16
            package.writestr(info, content)

    try:
        sync_canonical_file(package_path)
    except OSError:
        try:
            package_path.unlink(missing_ok=True)
        except OSError:
            pass  # l'erreur de durabilité reste la cause autoritative
        raise
    digest = hashlib.sha256(package_path.read_bytes()).hexdigest()
    return FrozenCandidate(package_path=package_path, sha256=digest, manifest=manifest)


def quarantine_clone(
    workspace: WriterWorkspace,
    quarantine_root: str | Path | None = None,
) -> Path:
    root = Path(quarantine_root or workspace.path.parents[2] / "quarantine").resolve()
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    destination = root / workspace.run_id / f"{workspace.attempt_id}-{timestamp}"
    destination.parent.mkdir(parents=True, exist_ok=True)
    return Path(shutil.move(str(workspace.path), str(destination)))


def destroy_writer_clone(workspace: WriterWorkspace) -> None:
    shutil.rmtree(workspace.path)
    try:
        workspace.path.parent.rmdir()  # retire seulement le dossier du Run s'il est vide
    except OSError:
        pass  # un autre clone du même Run peut encore être actif
