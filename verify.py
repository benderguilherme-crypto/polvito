"""Exécution isolée des recettes officielles du Potato Runtime V1."""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import runner
import shutil
import tempfile
import threading
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence
from uuid import uuid4

from bounded_output import read_bounded_stream
from models import Artifact, ArtifactKind, Verification, VerificationKind, VerificationVerdict
from policy import execution_slot
from process_identity import process_started_payload
from redaction import redact_sensitive
from store import SQLiteStore
from verification_vm import (
    ISOLATION_VM_LOOPBACK,
    VMBackendError,
    recipe_isolation,
)
from workspace import (
    WriterWorkspace,
    create_writer_clone,
    destroy_writer_clone,
    protected_matches,
)


_PORT_LOCK = threading.Lock()
_NEXT_ISOLATED_PORT = 20000


def _next_isolated_port() -> int:
    global _NEXT_ISOLATED_PORT
    with _PORT_LOCK:
        port = _NEXT_ISOLATED_PORT
        _NEXT_ISOLATED_PORT += 1
        if _NEXT_ISOLATED_PORT > 59999:
            _NEXT_ISOLATED_PORT = 20000
        return port



# Les outils de développement de /usr/bin (git, make…) sont, sur macOS, des enveloppes
# `xcrun` qui écrivent un cache dans le dossier temporaire système : interdit sous
# confinement, d'où « git: error: couldn't create cache file » à côté d'un code 0.
# L'outil réel est résolu ici, hors confinement ; son cache n'est jamais ouvert en
# écriture (il oriente les outils de tout le compte).
XCRUN = Path("/usr/bin/xcrun")
DEVELOPER_ROOTS = ("/Library/Developer/", "/Applications/Xcode")


def _without_xcrun_shim(command: list[str], path: str) -> list[str]:
    resolved = shutil.which(command[0], path=path) if command else None
    if not resolved or os.path.dirname(resolved) != "/usr/bin" or not XCRUN.exists():
        return command
    try:
        found = subprocess.run([str(XCRUN), "--find", os.path.basename(resolved)],
                               capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return command
    real = found.stdout.strip()
    if (found.returncode != 0 or not real.startswith(DEVELOPER_ROOTS)
            or not os.access(real, os.X_OK)):
        return command
    return [real, *command[1:]]

class VerifyError(Exception):
    """Erreur de vérification officielle."""


class VerificationEnvironmentError(VerifyError):
    """L'environnement ou la commande officielle est inutilisable."""

    def __init__(self, message: str, output: str = ""):
        super().__init__(message)
        self.output = output


class ArtifactIntegrityError(VerifyError):
    """L'Artifact candidat ne correspond plus à son hash ou son manifeste."""


class InvalidReviewReportError(VerifyError):
    """Le rapport reviewer n'est pas exploitable."""


@dataclass(frozen=True)
class VerificationOutcome:
    status: str
    verifications: tuple[Verification, ...]
    evidence: tuple[Artifact, ...]
    reason: str | None = None


@dataclass(frozen=True)
class ReviewReport:
    verdict: str
    blocking_issues: tuple[str, ...]
    criteria_checked: tuple[str, ...]
    evidence_refs: tuple[str, ...]


# Vocabulaire fermé d'une attente de recette. `success` exige une sortie
# nulle, `failure` exige une sortie non nulle — les deux sont réellement
# utilisés, la seconde par la phase `reproduce` d'un bug-fix. Une valeur
# hors de ce vocabulaire n'a jamais de polarité : elle n'est pas devinée,
# elle est refusée.
RECIPE_EXPECTATIONS: Mapping[str, bool] = {"success": True, "failure": False}


@dataclass(frozen=True)
class RecipeExpectation:
    """Attente d'une recette, ou la raison pour laquelle il n'y en a pas."""

    expects_zero_exit: bool = True
    reason: str | None = None


def recipe_expectation(recipe: Mapping[str, Any]) -> RecipeExpectation:
    """Traduit `expect` en polarité, sans jamais la déduire par défaut."""

    if "expect" not in recipe:
        return RecipeExpectation(reason="recipe_expect_missing")
    expect = recipe["expect"]
    if not isinstance(expect, str) or expect not in RECIPE_EXPECTATIONS:
        return RecipeExpectation(reason=f"recipe_expect_invalid:{expect!r}")
    return RecipeExpectation(expects_zero_exit=RECIPE_EXPECTATIONS[expect])


def recipe_digest(recipes: Sequence[Mapping[str, Any]]) -> str:
    payload = json.dumps(recipes, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()


def validate_reviewer_report(output: str | None) -> ReviewReport:
    if not output or not output.strip():
        raise InvalidReviewReportError("reviewer output is empty")
    try:
        data = json.loads(output)
    except json.JSONDecodeError as error:
        raise InvalidReviewReportError("reviewer output is not valid JSON") from error
    if not isinstance(data, dict):
        raise InvalidReviewReportError("reviewer report must be an object")

    required = {"verdict", "blocking_issues", "criteria_checked", "evidence_refs"}
    if not required.issubset(data):
        raise InvalidReviewReportError("reviewer report fields are missing")
    if data["verdict"] not in {"passed", "failed", "inconclusive"}:
        raise InvalidReviewReportError("reviewer verdict is invalid")
    for field in ("blocking_issues", "criteria_checked", "evidence_refs"):
        if not isinstance(data[field], list) or not all(
            isinstance(item, str) for item in data[field]
        ):
            raise InvalidReviewReportError(f"reviewer field must be a string list: {field}")
    return ReviewReport(
        verdict=data["verdict"],
        blocking_issues=tuple(data["blocking_issues"]),
        criteria_checked=tuple(data["criteria_checked"]),
        evidence_refs=tuple(data["evidence_refs"]),
    )


SANDBOX_EXEC = Path("/usr/bin/sandbox-exec")


def _seatbelt_string(path: Path) -> str:
    """Chaîne SBPL : UTF-8 tel quel, seuls `\\` et `"` échappés.

    `json.dumps` écrivait `\\u00e3` pour « ã », que Seatbelt ne décode pas :
    une règle sur un chemin accentué ne correspondait à rien. Un caractère de
    contrôle n'a pas de forme sûre : le confinement est refusé (fail closed).
    """

    text = str(path)
    if any(ord(character) < 0x20 or ord(character) == 0x7F for character in text):
        raise VerificationEnvironmentError(
            f"path cannot be expressed safely in the confinement profile: {text!r}"
        )
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _sandbox_profile(
    workspace: Path,
    writable: Sequence[Path],
    runtimes: Any = None,
) -> str:
    """Politique Seatbelt du lancement d'une commande de vérification.

    Approuver une commande n'approuve pas le code candidat qu'elle importe.
    La commande voit le workspace candidat et le système ; elle ne voit aucun
    répertoire personnel — là où vivent le checkout humain, les bases Potato,
    les preuves canoniques et les identifiants fournisseurs — et n'écrit que
    dans les espaces temporaires de cette vérification. Le réseau est refusé.
    Seuls les runtimes approuvés par l'opérateur (`verification_runtimes`)
    deviennent lisibles sous `/Users`, en lecture seule.
    """

    quoted = _seatbelt_string
    allowed_write = "\n  ".join(f"(subpath {quoted(path)})" for path in writable)
    runtime_rules = ""
    if runtimes is not None and runtimes.roots:
        from verification_runtimes import sandbox_rules

        runtime_rules = sandbox_rules(runtimes, quoted) + "\n"
    return f"""(version 1)
(deny default)
(allow process* sysctl* mach* signal ipc-posix*)
(allow file-read*)
(deny file-read* (subpath "/Users") (subpath "/private/var/root"))
(allow file-read* (subpath {quoted(workspace)}))
{runtime_rules}(allow file-write*
  (subpath {quoted(workspace)})
  {allowed_write}
  (literal "/dev/null")
  (literal "/dev/tty"))
(deny network*)
"""


def confined_command(
    command: Sequence[str],
    workspace: Path,
    writable: Sequence[Path],
    profile_path: Path,
    runtimes: Any = None,
) -> list[str]:
    """Préfixe de confinement, ou refus : jamais de lancement non confiné.

    Aucune retombée silencieuse hors confinement. Si le mécanisme n'est pas
    disponible, la commande n'est pas lancée et la vérification reste sans
    résultat positif.
    """

    if sys.platform != "darwin" or not SANDBOX_EXEC.is_file():
        raise VerificationEnvironmentError(
            "verification confinement is unavailable on this platform "
            f"({sys.platform}): a verification command is never run unconfined"
        )
    profile_path.write_text(
        _sandbox_profile(
            workspace.resolve(), [path.resolve() for path in writable], runtimes,
        ),
        encoding="utf-8",
    )
    return [str(SANDBOX_EXEC), "-f", str(profile_path), *command]


class ExitClock:
    """Horloge officielle d'une commande, tenue par Potato hors du processus mesuré.

    Un fil attend la fin du processus (attente bloquante du noyau, sans scrutation) et
    note l'instant aussitôt : la durée enregistrée va du lancement (préfixe de
    confinement compris) à la fin observée, sans la latence de 0 à 50 ms d'une attente
    à délai. Rien de ce que le processus imprime ou modifie chez lui ne la change.
    """

    def __init__(self, process: Any, started: float) -> None:
        self.started = started
        self.exited_at: float | None = None
        self._process = process
        self._thread = threading.Thread(target=self._wait, daemon=True)
        self._thread.start()

    def _wait(self) -> None:
        try:
            self._process.wait()
        finally:
            self.exited_at = time.monotonic()

    def join(self, timeout: float | None) -> bool:
        """True si le processus est terminé dans le délai."""

        self._thread.join(timeout)
        return not self._thread.is_alive()

    def elapsed(self) -> float:
        end = self.exited_at if self.exited_at is not None else time.monotonic()
        return round(end - self.started, 6)


def run_confined_check(command: Sequence[str], workspace: Path, *, protected: Sequence[Path],
                       timeout_seconds: float, on_started: Any = None,
                       project: Path | None = None) -> tuple[int | None, str | None]:
    """Commande hors run (critère du mode autonome sur la base) sous le confinement et
    l'environnement minimal des recettes officielles : (code de sortie, None) ou
    (None, raison d'environnement). Jamais de lancement hors confinement."""

    result = run_confined_measure(command, workspace, protected=protected,
                                  timeout_seconds=timeout_seconds, on_started=on_started,
                                  capture=False, project=project)
    return result["exit_code"], result["problem"]


def _end_group(pgid: int) -> None:
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def run_confined_measure(command: Sequence[str], workspace: Path, *,
                         protected: Sequence[Path], timeout_seconds: float,
                         on_started: Any = None, capture: bool = True,
                         project: Path | None = None) -> dict[str, Any]:
    """Même confinement que run_confined_check, avec la sortie bornée et la durée
    mesurée autour du processus : {exit_code, problem, output, elapsed_seconds}.

    ``project`` : dépôt source de confiance dont les runtimes approuvés valent ici
    (en plus des partagés) ; ``None`` = runtimes partagés seulement."""

    with tempfile.TemporaryDirectory(prefix="potato-check-home-") as temporary_home:
        root = Path(temporary_home)
        (root / "cache").mkdir()
        (root / "tmp").mkdir()
        environment = {
            "PATH": os.environ.get("PATH", os.defpath), "HOME": temporary_home,
            "TMPDIR": str(root / "tmp"), "XDG_CACHE_HOME": str(root / "cache"),
            "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1",
        }
        def refused(problem: str) -> dict[str, Any]:
            return {"exit_code": None, "problem": problem, "output": "",
                    "elapsed_seconds": None}

        if not command or shutil.which(command[0], path=environment["PATH"]) is None:
            return refused("command_unavailable")
        command = _without_xcrun_shim(list(command), environment["PATH"])
        from verification_runtimes import (
            RuntimeApprovalError, load_approved_runtimes, operator_root,
        )

        try:
            # Runtimes partagés, et ceux du projet source (jamais du workspace).
            runtimes = load_approved_runtimes(operator_root(), protected=list(protected),
                                              project=project)
            launched = confined_command(
                command, Path(workspace), (root,), root / "check.sb",
                **({"runtimes": runtimes} if runtimes is not None else {}))
        except (RuntimeApprovalError, VerificationEnvironmentError) as error:
            return refused(str(error))
        with tempfile.TemporaryFile(mode="w+b") as stdout_file, \
                tempfile.TemporaryFile(mode="w+b") as stderr_file:
            started = time.monotonic()
            process = subprocess.Popen(
                launched, cwd=workspace, env=environment,
                stdout=stdout_file if capture else subprocess.DEVNULL,
                stderr=stderr_file if capture else subprocess.DEVNULL,
                stdin=subprocess.DEVNULL, start_new_session=True)
            clock = ExitClock(process, started)
            if on_started is not None:
                on_started(process.pid)
            if not clock.join(timeout_seconds):
                process.kill()
                clock.join(None)
                _end_group(process.pid)
                return refused("timeout")
            code = process.returncode
            elapsed = clock.elapsed()
            # Un enfant laissé en arrière-plan (`cmd &`) ne survit pas à la commande : son
            # groupe (nouvelle session, pgid = pid) ne peut pas être réattribué tant qu'il
            # a un membre vivant, donc ce signal ne vise que ce que Potato a lancé.
            _end_group(process.pid)
            output = ""
            if capture:
                stdout, _ = read_bounded_stream(stdout_file)
                stderr, _ = read_bounded_stream(stderr_file)
                output = "\n".join(part for part in (stdout.strip(), stderr.strip()) if part)
        return {"exit_code": code, "problem": None, "output": output,
                "elapsed_seconds": elapsed}


def verify_candidate_artifact(artifact: Artifact, expected_base_commit: str) -> tuple[dict[str, Any], bytes]:
    package_path = Path(artifact.location)
    if not package_path.is_file():
        raise ArtifactIntegrityError(f"candidate package is missing: {package_path}")
    actual_digest = hashlib.sha256(package_path.read_bytes()).hexdigest()
    if actual_digest != artifact.metadata.get("sha256"):
        raise ArtifactIntegrityError("candidate package hash mismatch")
    try:
        with zipfile.ZipFile(package_path) as package:
            if package.namelist() != ["manifest.json", "changes.diff"]:
                raise ArtifactIntegrityError("candidate package entries are invalid")
            manifest = json.loads(package.read("manifest.json"))
            diff = package.read("changes.diff")
    except (OSError, zipfile.BadZipFile, json.JSONDecodeError) as error:
        raise ArtifactIntegrityError("candidate package cannot be read") from error
    if manifest.get("base_commit") != expected_base_commit:
        raise ArtifactIntegrityError("candidate base commit mismatch")
    if manifest != artifact.metadata.get("manifest"):
        raise ArtifactIntegrityError("candidate manifest mismatch")
    return manifest, diff


def restore_acceptance_reference(
    workspace: WriterWorkspace,
    protected_paths: Sequence[str],
) -> tuple[str, ...]:
    """Remet le référentiel d'acceptation dans son état figé, après le candidat.

    Le code jugé reste exactement celui du candidat. Ce qui juge, non : un
    fichier de test, sa configuration ou son chargement que le candidat aurait
    touché est ramené au commit de base, et ce qu'il aurait ajouté dans ce
    périmètre est retiré.

    Ce qui a bougé est lu dans le dépôt après application du diff, jamais dans
    le manifeste du candidat : un manifeste qui tairait un chemin protégé ne
    doit pas décider de ce qui est restauré.
    """

    if not protected_paths:
        return ()
    listing = subprocess.run(
        ["git", "-C", str(workspace.path), "diff", "--no-renames",
         "--name-status", workspace.base_commit],
        capture_output=True, check=False, text=True,
    )
    if listing.returncode != 0:
        raise ArtifactIntegrityError(
            "candidate changes cannot be listed for the acceptance reference"
        )
    changed: dict[str, str] = {}
    for line in listing.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[0]:
            changed[parts[-1]] = parts[0][0]
    restored: list[str] = []
    for path in protected_matches(tuple(changed), protected_paths):
        target = workspace.path / path
        if changed[path] == "A":
            if target.is_file():
                target.unlink()
            subprocess.run(
                ["git", "-C", str(workspace.path), "rm", "--cached", "--quiet",
                 "--", path],
                capture_output=True, check=False,
            )
        else:
            result = subprocess.run(
                ["git", "-C", str(workspace.path), "checkout",
                 workspace.base_commit, "--", path],
                capture_output=True, check=False,
            )
            if result.returncode != 0:
                raise ArtifactIntegrityError(
                    f"acceptance reference cannot be restored: {path}"
                )
        restored.append(path)
    return tuple(sorted(restored))


def create_candidate_environment(
    *,
    source_repo: str | Path,
    base_commit: str,
    artifact: Artifact | None,
    runtime_root: str | Path,
    run_id: str,
    label: str,
    protected_paths: Sequence[str] = (),
) -> tuple[WriterWorkspace, tuple[str, ...]]:
    workspace = create_writer_clone(
        source_repo,
        base_commit,
        runtime_root,
        run_id=run_id,
        attempt_id=f"{label}-{uuid4()}",
    )
    if artifact is None:
        return workspace, ()

    _, diff = verify_candidate_artifact(artifact, workspace.base_commit)
    result = subprocess.run(
        ["git", "-C", str(workspace.path), "apply", "--binary", "--index", "-"],
        input=diff,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise ArtifactIntegrityError(
            f"candidate diff cannot be applied: {result.stderr.decode(errors='replace').strip()}"
        )
    restored = restore_acceptance_reference(workspace, protected_paths)
    return workspace, restored


class OfficialVerifier:
    def __init__(self, store: SQLiteStore, runtime_root: str | Path,
                 command_admission: Any = None):
        self.store = store
        self.runtime_root = Path(runtime_root).resolve()
        self.command_admission = command_admission
        self.workspace_root = (
            Path(tempfile.gettempdir())
            / "potato-verification-executions"
            / uuid4().hex
        ).resolve()

    def run_reproduction(
        self,
        *,
        run_id: str,
        task_id: str,
        attempt_id: str,
        source_repo: str | Path,
        base_commit: str,
        recipes: Sequence[Mapping[str, Any]],
        base_artifact: Artifact,
    ) -> VerificationOutcome:
        workspace, _ = create_candidate_environment(
            source_repo=source_repo,
            base_commit=base_commit,
            artifact=None,
            runtime_root=self.workspace_root,
            run_id=run_id,
            label="reproduce",
        )
        try:
            return self._run_recipes(
                run_id,
                task_id,
                attempt_id,
                workspace.path,
                "reproduce",
                recipes,
                artifact=base_artifact,
                base_commit=base_commit,
                project=source_repo,
            )
        finally:
            if workspace.path.exists():
                destroy_writer_clone(workspace)

    def run_candidate_checks(
        self,
        *,
        run_id: str,
        task_id: str,
        attempt_id: str,
        source_repo: str | Path,
        base_commit: str,
        artifact: Artifact,
        recipes: Sequence[Mapping[str, Any]],
        protected_paths: Sequence[str] = (),
    ) -> VerificationOutcome:
        workspace, restored = create_candidate_environment(
            source_repo=source_repo,
            base_commit=base_commit,
            artifact=artifact,
            runtime_root=self.workspace_root,
            run_id=run_id,
            label="check",
            protected_paths=protected_paths,
        )
        try:
            return self._run_recipes(
                run_id,
                task_id,
                attempt_id,
                workspace.path,
                "check",
                recipes,
                artifact=artifact,
                base_commit=base_commit,
                acceptance_reference=tuple(protected_paths),
                restored_reference=restored,
                project=source_repo,
            )
        finally:
            if workspace.path.exists():
                destroy_writer_clone(workspace)

    def _run_recipes(
        self,
        run_id: str,
        task_id: str,
        attempt_id: str,
        workspace: Path,
        phase: str,
        recipes: Sequence[Mapping[str, Any]],
        *,
        artifact: Artifact | None = None,
        base_commit: str | None = None,
        acceptance_reference: Sequence[str] = (),
        restored_reference: Sequence[str] = (),
        project: str | Path | None = None,
    ) -> VerificationOutcome:
        # Une recette d'hygiène n'atteste pas le changement. La vérification
        # officielle exige au moins une recette déclarée obligatoire : sans
        # elle, rien n'a été prouvé, et un jeu de recettes facultatives ne
        # doit pas valoir preuve.
        if not any(recipe.get("required", True) for recipe in recipes):
            verification = self.store.record_verification(
                run_id,
                VerificationKind.POLICY,
                VerificationVerdict.FAILED,
                task_id=task_id,
                attempt_id=attempt_id,
                details={"phase": phase, "reason": "official_recipe_absent", "required": True},
                require_authoritative_attempt=True,
            )
            return VerificationOutcome("failed", (verification,), (), "official_recipe_absent")

        verifications: list[Verification] = []
        evidence_items: list[Artifact] = []
        overall = "passed"
        reason = None
        for recipe in recipes:
            try:
                verdict, details, output = self._run_command(
                    run_id,
                    task_id,
                    attempt_id,
                    workspace,
                    phase,
                    recipe,
                    project=project,
                )
            except VerificationEnvironmentError as error:
                verdict = VerificationVerdict.INCONCLUSIVE
                details = {
                    "phase": phase,
                    "recipe_id": recipe.get("id"),
                    "required": True,
                    "recipe_digest": recipe_digest([recipe]),
                    "reason": "environment_error",
                    "error": str(error),
                }
                output = error.output or str(error)
                if recipe.get("required", True):
                    overall = "blocked"
                    reason = "environment_error"
            details["recipe"] = dict(recipe)
            # La preuve nomme ce contre quoi le candidat a réellement été jugé.
            if acceptance_reference:
                details["acceptance_reference"] = list(acceptance_reference)
                details["restored_reference"] = list(restored_reference)
            if artifact is not None:
                details.update(
                    {
                        "artifact_id": artifact.id,
                        "artifact_sha256": artifact.metadata.get("sha256"),
                        "producer_attempt_id": artifact.attempt_id,
                        "base_commit": base_commit,
                        "input_lineage_digest": artifact.metadata.get(
                            "input_lineage_digest"
                        ),
                    }
                )
            verification = self.store.record_verification(
                run_id,
                VerificationKind.COMMAND,
                verdict,
                task_id=task_id,
                attempt_id=attempt_id,
                details=redact_sensitive(details),
                require_authoritative_attempt=True,
            )
            evidence = self._write_evidence(
                run_id, task_id, attempt_id, phase, recipe, verification, output
            )
            verifications.append(verification)
            evidence_items.append(evidence)
            required = recipe.get("required", True)
            if (
                required
                and overall != "blocked"
                and verdict is not VerificationVerdict.PASSED
            ):
                overall = "failed"
                reason = details.get("reason", "official_check_failed")

        return VerificationOutcome(
            overall,
            tuple(verifications),
            tuple(evidence_items),
            reason,
        )

    def _run_command(
        self,
        run_id: str,
        task_id: str,
        attempt_id: str,
        workspace: Path,
        phase: str,
        recipe: Mapping[str, Any],
        *,
        project: str | Path | None = None,
    ) -> tuple[VerificationVerdict, dict[str, Any], str]:
        if self.command_admission is None:
            raise VerificationEnvironmentError("verification command admission is required")
        run = self.store.get_run(run_id)
        lease = self.command_admission.begin(
            root_run_id=run_id, run_id=run_id,
            store_path=self.store.database_path,
            task_id=task_id, attempt_id=attempt_id,
            phase=phase, recipe_id=str(recipe.get("id", "")),
            contracts=run.spec.get("evidence_contracts", []),
            requirement_id=recipe.get("requirement_id"),
        )
        try:
            return self._execute_command(
                run_id, task_id, attempt_id, workspace, phase, recipe, lease,
                project=project,
            )
        finally:
            lease.settle()

    def _execute_command(
        self,
        run_id: str,
        task_id: str,
        attempt_id: str,
        workspace: Path,
        phase: str,
        recipe: Mapping[str, Any],
        lease: Any,
        *,
        project: str | Path | None = None,
    ) -> tuple[VerificationVerdict, dict[str, Any], str]:
        command = recipe.get("command")
        if not isinstance(command, list) or not command or not all(
            isinstance(part, str) and part for part in command
        ):
            raise VerificationEnvironmentError("official command must be a non-empty string list")
        # Un seul contrat de vérification : la recette choisit son confinement,
        # jamais un backend moins isolé par repli. Inconnu = refus.
        try:
            isolation = recipe_isolation(recipe)
        except VMBackendError as error:
            raise VerificationEnvironmentError(str(error)) from error
        if isolation == ISOLATION_VM_LOOPBACK:
            return self._execute_vm_command(
                run_id, task_id, attempt_id, workspace, phase, recipe, lease
            )

        # L'environnement volontairement minimal ne transmet aucun secret CLI ou cloud.
        with tempfile.TemporaryDirectory(prefix="potato-verify-home-") as temporary_home:
            temporary_root = Path(temporary_home)
            cache_dir = temporary_root / "cache"
            temp_dir = temporary_root / "tmp"
            cache_dir.mkdir()
            temp_dir.mkdir()
            isolated_port = _next_isolated_port()
            environment = {
                "PATH": os.environ.get("PATH", os.defpath),
                "HOME": temporary_home,
                "TMPDIR": str(temp_dir),
                "XDG_CACHE_HOME": str(cache_dir),
                "POTATO_PORT": str(isolated_port),
                "LANG": "C.UTF-8",
                "LC_ALL": "C.UTF-8",
                "PYTHONDONTWRITEBYTECODE": "1",
            }
            # Un binaire introuvable reste un défaut d'environnement, pas un
            # échec du contrôle : le confinement préfixe la commande, il ne
            # doit pas transformer ce diagnostic.
            if shutil.which(command[0], path=environment["PATH"]) is None:
                raise VerificationEnvironmentError(
                    f"verification command is not available: {command[0]}"
                )
            command = _without_xcrun_shim(command, environment["PATH"])
            # Runtimes approuvés par l'opérateur, relus à chaque commande dans
            # la racine opérateur unique de Potato — jamais dans la sous-racine
            # de ce vérificateur (intégration…), jamais dans le dépôt candidat.
            # Une approbation incohérente refuse la vérification.
            from verification_runtimes import (
                RuntimeApprovalError, load_approved_runtimes, operator_root,
            )

            # Aucune approbation ne peut ouvrir les données internes de ce run :
            # sa racine, celle de sa base et celle de ses preuves sont protégées.
            protected = [self.runtime_root]
            if self.store is not None:
                protected.append(Path(self.store.database_path).parent)
            try:
                # Portée : runtimes partagés, et ceux du projet source du run
                # (``project``, fixé par Potato) ; jamais déduite du workspace,
                # qui n'est qu'un clone temporaire.
                runtimes = load_approved_runtimes(operator_root(), protected=protected,
                                                  project=project)
            except RuntimeApprovalError as error:
                raise VerificationEnvironmentError(
                    f"approved verification runtimes are refused: {error} "
                    "(see: potato verification-runtime list)"
                ) from error
            # Le confinement est décidé avant tout lancement : un refus ici
            # remonte en erreur d'environnement, sans exécuter la commande.
            # Sans approbation, l'appel reste exactement celui d'avant.
            extra = {"runtimes": runtimes} if runtimes is not None else {}
            launched = confined_command(
                command, Path(workspace), (temporary_root,),
                temporary_root / "verification.sb", **extra,
            )
            with execution_slot(), tempfile.TemporaryFile(mode="w+b") as stdout_file, tempfile.TemporaryFile(mode="w+b") as stderr_file:
                try:
                    runner.claim_admission_token(
                        lease.token, lease.governor.database_path,
                        allowed_classes=frozenset({"command", "mandatory_command"}),
                    )
                    started = time.monotonic()
                    process = subprocess.Popen(
                        launched,
                        cwd=workspace,
                        stdout=stdout_file,
                        stderr=stderr_file,
                        env=environment,
                        start_new_session=True,
                    )
                    process.potato_clock = ExitClock(process, started)
                    lease.started(process.pid)
                except OSError as error:
                    raise VerificationEnvironmentError(str(error)) from error

                self._record_process_started(
                    run_id, task_id, attempt_id, phase, recipe, process
                )
                stdout, stderr = self._wait_for(
                    run_id, process, recipe, stdout_file, stderr_file
                )
                # Durée du processus confiné prise par Potato (ExitClock), enregistrée
                # avec la preuve : une mesure de performance la relit, rien d'autre.
                elapsed = process.potato_clock.elapsed()

        noted: dict[str, Any] = {"elapsed_seconds": elapsed}
        if runtimes is not None and runtimes.legacy:
            # Anciennes approbations sans portée : ignorées, n'ont rien accordé ;
            # `potato verification-runtime list` dit comment les réapprouver.
            noted["ignored_legacy_runtimes"] = len(runtimes.legacy)
        return self._judge(phase, recipe, command, process.returncode, stdout, stderr, noted)

    def _execute_vm_command(
        self,
        run_id: str,
        task_id: str,
        attempt_id: str,
        workspace: Path,
        phase: str,
        recipe: Mapping[str, Any],
        lease: Any,
    ) -> tuple[VerificationVerdict, dict[str, Any], str]:
        """Recette `vm-loopback` : même admission, mêmes preuves, autre confinement.

        Le workspace candidat déjà préparé (diff appliqué, référentiel
        d'acceptation restauré) est copié dans la VM et y est détruit ensuite.
        Tout ce qui empêche de prouver l'isolation est une erreur
        d'environnement : jamais de repli vers Seatbelt ou vers l'hôte.
        """

        import verification_vm as vm
        from verification_runtimes import operator_root

        try:
            vm_spec = vm.vm_recipe(recipe)
            config = vm.load_vm_config(operator_root())
            limactl = vm.ensure_instance_ready(config)
            invocation = vm.build_invocation(
                config, limactl, vm_spec, float(recipe.get("timeout_seconds", 300))
            )
        except VMBackendError as error:
            raise VerificationEnvironmentError(str(error)) from error
        with tempfile.TemporaryDirectory(prefix="potato-vm-verify-") as staging:
            archive = Path(staging) / "workspace.tar"
            try:
                vm.workspace_archive(Path(workspace), archive)
            except OSError as error:
                raise VerificationEnvironmentError(
                    f"workspace cannot be copied to the verification VM: {error}"
                ) from error
            with (
                execution_slot(),
                archive.open("rb") as stdin_file,
                tempfile.TemporaryFile(mode="w+b") as stdout_file,
                tempfile.TemporaryFile(mode="w+b") as stderr_file,
            ):
                try:
                    runner.claim_admission_token(
                        lease.token, lease.governor.database_path,
                        allowed_classes=frozenset({"command", "mandatory_command"}),
                    )
                    process = subprocess.Popen(
                        invocation.argv,
                        stdin=stdin_file,
                        stdout=stdout_file,
                        stderr=stderr_file,
                        env=vm.host_environment(),
                        start_new_session=True,
                    )
                    lease.started(process.pid)
                except OSError as error:
                    raise VerificationEnvironmentError(str(error)) from error
                self._record_process_started(
                    run_id, task_id, attempt_id, phase, recipe, process,
                    isolation=ISOLATION_VM_LOOPBACK,
                )
                # Le délai réel est appliqué dans la VM ; l'hôte garde une marge
                # pour la copie et l'arrêt propre avant de couper lui-même.
                stdout, stderr = self._wait_for(
                    run_id, process, recipe, stdout_file, stderr_file,
                    grace_seconds=60.0,
                )
        try:
            result = vm.interpret(invocation, process.returncode, stdout, stderr)
        except VMBackendError as error:
            raise VerificationEnvironmentError(str(error), stderr) from error
        partial = "\n".join(
            part for part in (result.stdout.strip(), result.stderr.strip()) if part
        )
        if result.timed_out:
            raise VerificationEnvironmentError("official command timed out", partial)
        if result.returncode in {126, 127}:
            # Commande introuvable ou non exécutable dans le runtime de la VM :
            # défaut d'environnement, jamais un verdict (même `expect: failure`).
            raise VerificationEnvironmentError(
                f"vm_command is not executable in the verification VM "
                f"(exit {result.returncode})", partial,
            )
        if result.returncode >= 128:
            # Tuée par un signal (OOM, arrêt externe) : rien n'a été jugé.
            raise VerificationEnvironmentError(
                f"vm_command was killed by a signal (exit {result.returncode})", partial,
            )
        return self._judge(
            phase, recipe, vm_spec.command, result.returncode, result.stdout, result.stderr,
            {
                "isolation": ISOLATION_VM_LOOPBACK,
                "vm_instance": invocation.instance,
                "runtime_profile": invocation.runtime,
                # Tracés à part : ni sortie du candidat, ni matière du jugement.
                **({"vm_setup_notes": list(result.setup_notes)} if result.setup_notes
                   else {}),
            },
        )

    def _record_process_started(
        self, run_id: str, task_id: str, attempt_id: str, phase: str,
        recipe: Mapping[str, Any], process: Any, *, isolation: str | None = None,
    ) -> None:
        self.store.append_event(
            run_id,
            f"{phase}.process_started",
            {
                **process_started_payload(process.pid),
                "recipe_id": recipe.get("id"),
                **({"isolation": isolation} if isolation else {}),
            },
            task_id=task_id,
            attempt_id=attempt_id,
        )

    def _wait_for(
        self, run_id: str, process: Any, recipe: Mapping[str, Any],
        stdout_file: Any, stderr_file: Any, *, grace_seconds: float = 0.0,
    ) -> tuple[str, str]:
        """Attend la commande ; annulation ou dépassement = erreur d'environnement."""

        deadline = time.monotonic() + float(recipe.get("timeout_seconds", 300)) + grace_seconds
        clock = getattr(process, "potato_clock", None)
        while True:
            pause = max(0.01, min(0.1, deadline - time.monotonic()))
            try:
                if clock is not None:
                    if not clock.join(pause):
                        raise subprocess.TimeoutExpired(process.args, pause)
                else:
                    process.wait(timeout=pause)
                break
            except subprocess.TimeoutExpired:
                cancelled = self.store.has_event(run_id, "run.cancel_requested")
                timed_out = time.monotonic() >= deadline
                if not cancelled and not timed_out:
                    continue
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
                stdout, _ = read_bounded_stream(stdout_file)
                stderr, _ = read_bounded_stream(stderr_file)
                reason = "run cancelled" if cancelled else "official command timed out"
                partial = "\n".join(part for part in (stdout.strip(), stderr.strip()) if part)
                raise VerificationEnvironmentError(reason, partial)
        stdout, _ = read_bounded_stream(stdout_file)
        stderr, _ = read_bounded_stream(stderr_file)
        return stdout, stderr

    def _judge(
        self, phase: str, recipe: Mapping[str, Any], command: Sequence[str],
        returncode: int, stdout: str, stderr: str,
        extra: Mapping[str, Any] | None = None,
    ) -> tuple[VerificationVerdict, dict[str, Any], str]:
        """Même jugement pour tous les confinements : attente, sortie, verdict."""

        output = "\n".join(part for part in (stdout.strip(), stderr.strip()) if part)
        expectation = recipe_expectation(recipe)
        reason = None
        if expectation.reason is not None:
            reason = expectation.reason
        elif (returncode == 0) is not expectation.expects_zero_exit:
            reason = "unexpected_exit_code"
        elif recipe.get("require_non_empty_output", False) and not output:
            reason = "empty_output"
        elif self._tests_absent_or_all_skipped(output):
            reason = "tests_absent_or_all_skipped"
        elif recipe.get("required_output") not in (None, "") and str(
            recipe["required_output"]
        ) not in output:
            reason = "required_output_missing"
        elif recipe.get("output_pattern") not in (None, ""):
            try:
                pattern_matches = re.search(str(recipe["output_pattern"]), output) is not None
            except re.error:
                reason = "invalid_output_pattern"
            else:
                if not pattern_matches:
                    reason = "output_pattern_missing"

        verdict = VerificationVerdict.PASSED if reason is None else VerificationVerdict.FAILED
        details = {
            "phase": phase,
            "recipe_id": recipe.get("id"),
            "required": recipe.get("required", True),
            "recipe_digest": recipe_digest([recipe]),
            "command": list(command),
            "exit_code": returncode,
            "reason": reason,
            **dict(extra or {}),
        }
        return verdict, details, output

    @staticmethod
    def _tests_absent_or_all_skipped(output: str) -> bool:
        lowered = output.lower()
        # « 0 tests » seul : « ran 10 tests » ou « 20 tests » ne sont pas une absence.
        absent = any(
            marker in lowered
            for marker in ("no tests ran", "collected 0 items", "no tests found")
        ) or re.search(r"(?<![\d.])0 tests\b", lowered) is not None
        skipped = bool(re.search(r"\b\d+\s+skipped\b", lowered)) and not bool(
            re.search(r"\b\d+\s+(passed|failed|error)\b", lowered)
        )
        return absent or skipped

    def _write_evidence(
        self,
        run_id: str,
        task_id: str,
        attempt_id: str,
        phase: str,
        recipe: Mapping[str, Any],
        verification: Verification,
        output: str,
    ) -> Artifact:
        payload = {
            "phase": phase,
            "recipe_id": recipe.get("id"),
            "verification_id": verification.id,
            "output": output,
        }
        content = (
            json.dumps(redact_sensitive(payload), ensure_ascii=False, separators=(",", ":"), sort_keys=True)
            + "\n"
        ).encode()
        evidence_dir = self.runtime_root / "evidence" / run_id / attempt_id
        evidence_dir.mkdir(parents=True, exist_ok=True)
        evidence_path = evidence_dir / f"{verification.id}.json"
        evidence_path.write_bytes(content)
        digest = hashlib.sha256(content).hexdigest()
        return self.store.record_artifact(
            run_id,
            ArtifactKind.EVIDENCE,
            str(evidence_path),
            task_id=task_id,
            attempt_id=attempt_id,
            metadata={
                "sha256": digest,
                "phase": phase,
                "verification_id": verification.id,
            },
        )
