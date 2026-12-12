"""Application au workspace cible de l'artefact exact qu'un run a vérifié.

Un run APPROVED a vérifié un paquet figé (`candidate.zip`) dans un clone
jetable. Ce module écrit ce même paquet dans le dépôt de l'opérateur, et rien
d'autre :

- jamais avant APPROVED, jamais pour une méthodologie qui ne produit rien ;
- l'artefact appliqué est celui que la dernière vérification décisive a lié,
  identifié par son SHA256 enregistré dans chacune de ses preuves ;
- aucune régénération : le contenu vient du diff figé, rejoué sur la base, et
  chaque fichier doit retomber sur l'empreinte Git inscrite dans ce diff ;
- le workspace doit être exactement sur la base du run, sans changement suivi
  et sans fichier sur un chemin créé ; sinon rien n'est écrit (human_required) ;
- écriture en deux temps (fichiers temporaires, puis liens/renommages qui
  refusent d'écraser un état inattendu), retour arrière si une étape échoue ;
- après écriture : SHA256 et empreintes Git relus, HEAD inchangé, `git status`
  égal à l'état d'avant plus les seuls chemins appliqués.

L'index Git de l'opérateur n'est jamais touché : rien n'est indexé ni commité.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import secrets
import subprocess
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any, Iterator, Mapping

from models import ArtifactKind, TaskState, VerificationKind
from workspace import (
    WorkspaceError,
    _path_is_allowed,
    create_writer_clone,
    destroy_writer_clone,
    inspect_changes,
    is_secret_name,
    protected_matches,
    validate_source_repo,
)

APPLIED = "applied"
ALREADY_APPLIED = "already_applied"
APPLY_FAILED = "apply_failed"
APPLY_INTERRUPTED = "apply_interrupted"
HUMAN_REQUIRED = "human_required"
NOT_APPLICABLE = "not_applicable"
READY = "ready"  # contrôle seul : tout est prêt, rien n'a été écrit
DELIVERED = {APPLIED, ALREADY_APPLIED}
# Issues après lesquelles le workspace a pu être écrit en partie. Toute autre
# issue non livrée (refus avant écriture, échec annulé) n'a rien écrit.
PARTIAL_WRITE_REASONS = frozenset({
    "no_outcome_recorded_after_start", "rollback_incomplete",
    "post_apply_check_failed", "post_write_error",
})


def may_have_written_partially(delivery: Mapping[str, Any] | None) -> bool:
    return bool(delivery) and delivery.get("status") in {APPLY_INTERRUPTED, HUMAN_REQUIRED} \
        and str(delivery.get("reason")) in PARTIAL_WRITE_REASONS

EVENT_PREFIX = "delivery."
STARTED = "delivery.apply_started"
_TEMP_PREFIX = ".potato-apply-"
# Un nom de fichier est un nom, jamais un motif : `*.py` ne désigne qu'un fichier.
_GIT_ENV = {**os.environ, "GIT_LITERAL_PATHSPECS": "1"}


class DeliveryRefused(Exception):
    """Précondition non remplie : rien n'a été écrit."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


class WriteAborted(Exception):
    """L'écriture s'est arrêtée ; `unrestored` liste ce que le retour n'a pu remettre."""

    def __init__(self, reason: str, detail: str, unrestored: list[str]) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail
        self.unrestored = unrestored


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                            text=True, check=False, env=_GIT_ENV)
    if result.returncode != 0:
        raise DeliveryRefused("target_git_error", f"git {args[0]}: {result.stderr.strip()}")
    return result.stdout


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _git_oid(repo: Path, path: str, file: Path) -> str:
    """Empreinte Git du fichier, avec les filtres que Git appliquerait à `path`."""

    return _git(repo, "hash-object", f"--path={path}", "--", str(file)).strip()


def last_delivery(events: list[Any]) -> dict[str, Any] | None:
    """Dernier état de livraison d'un run, ou None s'il n'y en a aucun.

    Un démarrage sans issue enregistrée est une interruption : des fichiers
    ont pu être écrits, ce n'est jamais un « pas appliqué » rassurant.
    """

    delivery = [event for event in events if event.event_type.startswith(EVENT_PREFIX)]
    if not delivery:
        return None
    last = delivery[-1]
    status = (APPLY_INTERRUPTED if last.event_type == STARTED
              else last.event_type.removeprefix(EVENT_PREFIX))
    payload = dict(last.payload)
    if status == APPLY_INTERRUPTED:
        payload.update(reason="no_outcome_recorded_after_start",
                       detail="files may be partially written; inspect the workspace")
    return {"status": status, **payload}


# --- Quel artefact a été vérifié ? -------------------------------------------

def deciding_attempts(store: Any, run: Any) -> list[tuple[Any, Any]]:
    """(tâche, dernière tentative) des vérifications qui décident du run."""

    from program import _logical_id
    from verification_repair import superseded_verifications

    tasks = store.list_tasks(run.id)
    superseded = superseded_verifications(tasks, _logical_id)
    deciding = [
        task for task in tasks
        if task.kind == "verify" and _logical_id(task) not in superseded
        and task.state is not TaskState.SKIPPED
    ]
    if not deciding or any(task.state is not TaskState.COMPLETED for task in deciding):
        raise DeliveryRefused("verified_artifact_unidentified",
                              "no completed deciding verification")
    return [(task, store.get_latest_attempt(task.id)) for task in deciding]


def verified_artifact(store: Any, run: Any):
    """L'artefact lié à la vérification décisive, et son SHA vérifié."""

    from program import _logical_id

    found: set[tuple[str, str]] = set()
    for task, attempt in deciding_attempts(store, run):
        proofs = [
            item for item in store.list_verifications(run.id)
            if attempt is not None and item.attempt_id == attempt.id
            and item.kind is VerificationKind.COMMAND
        ]
        if not proofs:
            raise DeliveryRefused("verified_artifact_unidentified",
                                  f"{_logical_id(task)} has no command proof")
        for proof in proofs:
            if proof.details.get("required", True) and proof.verdict.value != "passed":
                raise DeliveryRefused("verification_not_passed", _logical_id(task))
            found.add((str(proof.details.get("artifact_id")),
                       str(proof.details.get("artifact_sha256"))))
    if len(found) != 1:
        raise DeliveryRefused("verified_artifact_ambiguous",
                              f"{len(found)} distinct artifacts verified")
    artifact_id, verified_sha = found.pop()
    artifact = store.get_artifact(artifact_id)
    if (artifact.run_id != run.id or artifact.kind is not ArtifactKind.SOURCE_SNAPSHOT
            or artifact.metadata.get("sha256") != verified_sha):
        raise DeliveryRefused("verified_artifact_mismatch", artifact_id)
    return artifact, verified_sha


# --- Contenu attendu, reconstruit depuis le diff figé ------------------------

def _check_paths(manifest: Mapping[str, Any], spec: Mapping[str, Any]) -> list[str]:
    paths = [*manifest["created"], *manifest["modified"], *manifest["deleted"]]
    for path in paths:
        parts = PurePosixPath(path).parts
        if (not path or PurePosixPath(path).is_absolute() or ".." in parts
                or any(part.lower() == ".git" for part in parts)):
            raise DeliveryRefused("unsafe_path", path)
        if any(is_secret_name(part) for part in parts):
            raise DeliveryRefused("secret_path", path)
    scope = list(spec.get("change_scope") or ())
    outside = [path for path in paths if not _path_is_allowed(path, scope)]
    if outside:
        raise DeliveryRefused("outside_change_scope", ", ".join(outside))
    # La vérification a restauré ces chemins avant de juger : leur contenu
    # candidat n'a jamais été vérifié, donc il n'est jamais appliqué.
    protected = protected_matches(paths, list(spec.get("protected_paths") or ()))
    if protected:
        raise DeliveryRefused("protected_path_not_verified", ", ".join(protected))
    return paths


def _post_image_oids(diff: bytes, paths: list[str]) -> dict[str, str]:
    """Empreinte Git de chaque fichier après le diff, lue dans le diff lui-même."""

    oids: dict[str, str] = {}
    current = None
    for line in diff.decode("utf-8", "surrogateescape").splitlines():
        if line.startswith("diff --git "):
            current = next((p for p in paths if line == f"diff --git a/{p} b/{p}"), None)
        elif current and line.startswith("index ") and ".." in line:
            oids[current] = line.split()[1].split("..")[1]
            current = None
    missing = [path for path in paths if path not in oids]
    if missing:
        raise DeliveryRefused("artifact_diff_unreadable", ", ".join(missing))
    return oids


def expected_files(target: Path, base_commit: str, diff: bytes,
                   manifest: Mapping[str, Any], runtime_root: Path,
                   run_id: str) -> dict[str, dict[str, Any] | None]:
    """Rejoue le diff figé sur la base, comme la vérification l'a fait.

    Chaque fichier obtenu doit avoir l'empreinte Git que le diff vérifié
    annonce. Retourne son contenu, son SHA256, son mode et cette empreinte ;
    un chemin supprimé vaut None.
    """

    oids = _post_image_oids(diff, [*manifest["created"], *manifest["modified"]])
    clone = create_writer_clone(target, base_commit, runtime_root, run_id=run_id,
                                attempt_id=f"apply-{secrets.token_hex(6)}")
    try:
        applied = subprocess.run(
            ["git", "-C", str(clone.path), "apply", "--binary", "--index", "-"],
            input=diff, capture_output=True, check=False,
        )
        if applied.returncode != 0:
            raise DeliveryRefused("artifact_does_not_apply_on_base",
                                  applied.stderr.decode(errors="replace").strip())
        changes = inspect_changes(clone)
        if ((sorted(changes.created), sorted(changes.modified), sorted(changes.deleted))
                != (sorted(manifest["created"]), sorted(manifest["modified"]),
                    sorted(manifest["deleted"]))):
            raise DeliveryRefused("artifact_diff_disagrees_with_manifest")
        files: dict[str, dict[str, Any] | None] = {}
        for path, oid in oids.items():
            entry = _git(clone.path, "ls-files", "-s", "--", path).split()
            mode = entry[0] if entry else ""
            if mode not in {"100644", "100755"}:
                raise DeliveryRefused("unsupported_file_mode", f"{path} ({mode or '?'})")
            if entry[1] != oid:
                raise DeliveryRefused("artifact_content_disagrees_with_diff", path)
            data = (clone.path / path).read_bytes()
            files[path] = {"data": data, "sha256": _sha256(data), "mode": mode, "oid": oid}
        for path in manifest["deleted"]:
            files[path] = None
        return files
    finally:
        destroy_writer_clone(clone)


# --- État du workspace cible --------------------------------------------------

def _status(target: Path) -> set[tuple[str, str]]:
    raw = _git(target, "status", "--porcelain=v1", "-z", "--untracked-files=all",
               "--ignore-submodules=none")
    return {(item[:2], item[3:]) for item in raw.split("\0") if item}


def _check_target(target: Path, base_commit: str, paths: list[str]) -> dict[str, str | None]:
    """Le workspace est-il exactement là où le run l'a laissé ?

    Retourne l'empreinte de base de chaque chemin (None pour un chemin créé).
    """

    if not target.is_dir():
        raise DeliveryRefused("target_missing", str(target))
    top = Path(_git(target, "rev-parse", "--show-toplevel").strip()).resolve()
    if top != target:
        raise DeliveryRefused("target_not_repository_root", str(top))
    head = _git(target, "rev-parse", "HEAD").strip()
    if head != base_commit:
        raise DeliveryRefused("target_base_changed", f"HEAD {head} != base {base_commit}")
    tracked = _git(target, "status", "--porcelain=v1", "--untracked-files=no",
                   "--ignore-submodules=none")
    if tracked.strip():
        # Un changement suivi ailleurs donnerait un tout jamais vérifié.
        raise DeliveryRefused("target_has_tracked_changes", tracked.strip().replace("\n", "; "))
    try:
        # Même garde que le clone d'écriture : merge, rebase… en cours.
        validate_source_repo(target, base_commit)
    except WorkspaceError as error:
        raise DeliveryRefused("target_operation_in_progress", str(error)) from None
    bases: dict[str, str | None] = {}
    for path in paths:
        current = target
        for part in PurePosixPath(path).parts[:-1]:
            current = current / part
            if current.is_symlink() or (current.exists() and not current.is_dir()):
                raise DeliveryRefused("target_parent_not_directory", path)
        destination = target / path
        listed = _git(target, "ls-tree", base_commit, "--", path).split()
        if not listed:
            # Chemin créé : rien ne doit l'occuper, même non suivi ou ignoré.
            if os.path.lexists(destination):
                raise DeliveryRefused("target_path_occupied", path)
            bases[path] = None
            continue
        if destination.is_symlink() or not destination.is_file():
            raise DeliveryRefused("target_path_not_regular_file", path)
        if _git_oid(target, path, destination) != listed[2]:
            raise DeliveryRefused("target_file_differs_from_base", path)
        bases[path] = listed[2]
    return bases


@contextmanager
def _target_lock(target: Path) -> Iterator[None]:
    """Une seule livraison à la fois par dépôt cible, quel que soit le run."""

    lock = Path(_git(target, "rev-parse", "--path-format=absolute", "--git-common-dir")
                .strip()) / "potato-apply.lock"
    with lock.open("a+b") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise DeliveryRefused("apply_already_in_progress") from None
        yield


# --- Écriture -------------------------------------------------------------------

def _write_temp(directory: Path, name: str, data: bytes, permissions: int) -> Path:
    temp = directory / f"{_TEMP_PREFIX}{secrets.token_hex(6)}-{name}"
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        view = memoryview(data)
        written = 0
        # os.write peut écrire partiellement : on boucle jusqu'au dernier octet.
        while written < len(view):
            written += os.write(fd, view[written:])
        os.fchmod(fd, permissions)
        os.fsync(fd)
    finally:
        os.close(fd)
    return temp


def _permissions(destination: Path, mode: str) -> int:
    """Droits du fichier écrit : ceux d'origine, seul le bit exécutable suit Git."""

    umask = os.umask(0)
    os.umask(umask)
    current = (destination.stat().st_mode & 0o777 if destination.exists()
               else 0o666 & ~umask)
    readable = (current & 0o444) >> 2
    return current | readable if mode == "100755" else current & ~0o111


def _write(target: Path, files: Mapping[str, Any], bases: Mapping[str, str | None]) -> None:
    """Prépare tout, puis écrit ; tout échec remet chaque chemin à la base.

    Un chemin créé est posé par lien (refusé s'il est apparu entre-temps) ; un
    fichier remplacé ou supprimé est d'abord sauvegardé, et cette sauvegarde
    doit encore avoir l'empreinte de base, sinon on s'arrête sans écraser.
    """

    created_dirs: list[Path] = []
    temps: list[Path] = []
    backups: dict[Path, Path] = {}
    done: list[tuple[str, Path]] = []

    def backup_of(path: str, destination: Path) -> Path:
        backup = destination.parent / f"{_TEMP_PREFIX}{secrets.token_hex(6)}-old"
        os.link(destination, backup)
        backups[destination] = backup
        if _git_oid(target, path, backup) != bases[path]:
            raise DeliveryRefused("target_changed_during_write", path)
        return backup

    try:
        staged: list[tuple[str, Path, Path]] = []
        for path, content in sorted(files.items()):
            if content is None:
                continue
            destination = target / path
            missing = []
            parent = destination.parent
            while not parent.exists():
                missing.append(parent)
                parent = parent.parent
            for directory in reversed(missing):
                directory.mkdir()
                created_dirs.append(directory)
            temp = _write_temp(destination.parent, destination.name, content["data"],
                               _permissions(destination, content["mode"]))
            temps.append(temp)
            staged.append((path, temp, destination))
        for path, temp, destination in staged:
            if bases[path] is None:
                os.link(temp, destination)  # FileExistsError si le chemin est pris
                done.append(("create", destination))
            else:
                backup_of(path, destination)
                os.replace(temp, destination)
                done.append(("restore", destination))
        for path, content in sorted(files.items()):
            if content is None:
                destination = target / path
                backup_of(path, destination)
                os.unlink(destination)
                done.append(("restore", destination))
    except BaseException as error:
        unrestored: list[str] = []
        for action, destination in reversed(done):
            try:
                if action == "create":
                    destination.unlink()
                else:
                    os.replace(backups.pop(destination), destination)
            except OSError:
                unrestored.append(destination.relative_to(target).as_posix())
        for leftover in [*temps, *backups.values()]:
            try:
                leftover.unlink(missing_ok=True)
            except OSError:
                unrestored.append(leftover.relative_to(target).as_posix())
        for directory in reversed(created_dirs):
            try:
                directory.rmdir()
            except OSError:
                pass
        reason = (error.reason if isinstance(error, DeliveryRefused)
                  else "target_changed_during_write" if isinstance(error, FileExistsError)
                  else "write_failed")
        raise WriteAborted(reason, str(error), unrestored) from error
    for leftover in [*temps, *backups.values()]:
        try:
            leftover.unlink(missing_ok=True)
        except OSError:
            pass  # le contrôle final verra le résidu dans `git status`


def _current_sha(path: Path) -> str | None:
    """SHA256 du fichier sur disque ; None s'il n'existe pas (supprimé)."""

    if not os.path.lexists(path):
        return None
    if path.is_symlink() or not path.is_file():
        return "not_a_regular_file"
    return _sha256(path.read_bytes())


def _post_check(target: Path, base_commit: str, files: Mapping[str, Any],
                bases: Mapping[str, str | None], before: set[tuple[str, str]]) -> list[str]:
    problems: list[str] = []
    for path, content in files.items():
        destination = target / path
        if content is None:
            if os.path.lexists(destination):
                problems.append(f"still_present:{path}")
            continue
        if _current_sha(destination) != content["sha256"]:
            problems.append(f"sha256_mismatch:{path}")
        elif _git_oid(target, path, destination) != content["oid"]:
            problems.append(f"git_oid_mismatch:{path}")
        elif bool(destination.stat().st_mode & 0o100) != (content["mode"] == "100755"):
            problems.append(f"mode_mismatch:{path}")
    if _git(target, "rev-parse", "HEAD").strip() != base_commit:
        problems.append("head_moved")
    expected = set(before)
    for path, content in files.items():
        if content is None:
            expected.add((" D", path))
        elif bases[path] is not None:
            expected.add((" M", path))
        else:
            # check-ignore prend des chemins, pas des motifs : pas de LITERAL ici.
            ignored = subprocess.run(
                ["git", "-C", str(target), "check-ignore", "-q", "--no-index", "--", path],
                check=False, capture_output=True,
            ).returncode
            if ignored not in {0, 1}:
                problems.append(f"check_ignore_failed:{path}")
            elif ignored == 1:
                expected.add(("??", path))
    after = _status(target)
    if after != expected:
        unexpected = sorted(f"{xy.strip()} {p}" for xy, p in after ^ expected)
        problems.append("git_status_mismatch:" + ", ".join(unexpected[:10]))
    return problems


# --- Point d'entrée -------------------------------------------------------------

def apply_verified_run(store: Any, run_id: str, outcome: Mapping[str, Any], *,
                       runtime_root: str | Path, check_only: bool = False,
                       target: str | Path | None = None) -> dict[str, Any]:
    """Applique l'artefact vérifié d'un run APPROVED ; enregistre l'issue.

    `target` ne sert qu'aux essais : par défaut, le dépôt déclaré par le run.
    Un contrôle seul (`check_only`) n'écrit rien et n'enregistre rien.
    """

    from verify import ArtifactIntegrityError, verify_candidate_artifact

    run = store.get_run(run_id)
    spec = run.spec
    root = Path(runtime_root).resolve()
    binding = spec.get("methodology_binding") or {}
    contract = spec.get("phase4_contract") or {}
    if outcome.get("result") != "approved":
        return {"status": NOT_APPLICABLE, "reason": "run_not_approved"}
    if binding.get("execution_role") != "writer":
        return {"status": NOT_APPLICABLE, "reason": "methodology_produces_no_change"}
    if isinstance(contract, Mapping) and contract.get("automatically_deliverable") is False:
        return {"status": NOT_APPLICABLE, "reason": "contract_declares_no_automatic_delivery"}

    destination = Path(target or spec.get("repository_path") or "").resolve()
    base_commit = str(spec.get("base_commit") or "")
    record: dict[str, Any] = {"target": str(destination), "base_commit": base_commit}
    started = False

    def finish(status: str, **payload: Any) -> dict[str, Any]:
        result = {**record, **payload}
        if not check_only:
            store.append_event(run_id, f"{EVENT_PREFIX}{status}", result)
        return {"status": status, **result}

    try:
        if not destination.is_dir():
            raise DeliveryRefused("target_missing", str(destination))
        with _target_lock(destination):
            previous = last_delivery(store.list_events(run_id))
            if previous and previous["status"] in DELIVERED:
                # Jamais réappliqué : on constate seulement, sur les SHA
                # enregistrés, que ce qui a été écrit est toujours là.
                record.update({key: previous.get(key) for key in
                               ("artifact_id", "artifact_sha256", "files")})
                drift = sorted(path for path, digest in (previous.get("files") or {}).items()
                               if _current_sha(destination / path) != digest)
                if drift:
                    return finish(HUMAN_REQUIRED, reason="applied_files_changed_since",
                                  detail=", ".join(drift))
                return {"status": ALREADY_APPLIED, **record}
            artifact, verified_sha = verified_artifact(store, run)
            record.update(artifact_id=artifact.id, artifact_sha256=verified_sha)
            manifest, diff = verify_candidate_artifact(artifact, base_commit)
            paths = _check_paths(manifest, spec)
            _check_target(destination, base_commit, paths)
            files = expected_files(destination, base_commit, diff, manifest, root, run_id)
            record["files"] = {path: (content["sha256"] if content else None)
                               for path, content in sorted(files.items())}
            if check_only:
                return {"status": READY, **record}
            before = _status(destination)
            store.append_event(run_id, STARTED, dict(record))
            started = True
            # Dernier contrôle juste avant d'écrire : réduit la fenêtre de course.
            bases = _check_target(destination, base_commit, paths)
            try:
                _write(destination, files, bases)
            except WriteAborted as aborted:
                if aborted.unrestored:
                    return finish(HUMAN_REQUIRED, reason="rollback_incomplete",
                                  detail=f"{aborted.reason}: {aborted.detail}; not restored: "
                                         + ", ".join(aborted.unrestored))
                return finish(APPLY_FAILED, reason=f"{aborted.reason}_rolled_back",
                              detail=aborted.detail)
            problems = _post_check(destination, base_commit, files, bases, before)
            if problems:
                # Pas de retour arrière automatique : un autre processus a pu
                # écrire entre-temps, et l'écraser serait pire.
                return finish(HUMAN_REQUIRED, reason="post_apply_check_failed",
                              detail="; ".join(problems))
            return finish(APPLIED, git_status_checked=True, sha256_checked=True)
    except DeliveryRefused as refusal:
        if refusal.reason == "apply_already_in_progress":
            # Une autre livraison tient le dépôt : elle enregistrera son issue.
            return {"status": HUMAN_REQUIRED, "reason": refusal.reason, **record}
        if started:
            return finish(HUMAN_REQUIRED, reason="post_write_error",
                          detail=f"{refusal.reason}: {refusal.detail}")
        return finish(HUMAN_REQUIRED, reason=refusal.reason, detail=refusal.detail)
    except ArtifactIntegrityError as error:
        return finish(HUMAN_REQUIRED, reason="artifact_integrity_failed", detail=str(error))
    except Exception as error:  # noqa: BLE001 — toute issue doit être enregistrée
        return finish(HUMAN_REQUIRED,
                      reason="post_write_error" if started else "delivery_error",
                      detail=f"{type(error).__name__}: {error}")
