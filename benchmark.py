"""Harness indépendant: fixtures Git jetables et verdicts externes reproductibles."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import tempfile
import threading
import time
import zipfile
from contextlib import closing, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any, Mapping
from uuid import uuid4

import benchmark_confinement
import benchmark_grading
import served_confirmation
from benchmark_cases import CASE_DEFINITIONS, CHECK
from benchmark_cases_v2 import ARCHITECTURE_V2
from bounded_output import bound_text, read_bounded_stream
from observability import categorize_error
from redaction import redact_sensitive
from workspace import create_writer_clone, freeze_candidate, inspect_changes


SYSTEMS = {"potato", "potato-solo", "codex", "claude", "grok", "pstack-original"}
# Systèmes mesurés seuls : un lancement de CLI par répétition, rien d'autre.
AGENT_PROFILES = {"codex": "codex-default", "claude": "claude-default", "grok": "grok-default"}
AGENT_BINARIES = {"codex": "codex", "claude": "claude", "grok": "cursor-agent"}
CAMPAIGN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
INFRA_ERRORS = {"timeout", "provider_unavailable", "rate_limited", "authentication", "permission_denied", "sandbox_violation", "internal_error"}
FIXED_GIT_DATE = "2020-01-01T00:00:00 +0000"


class BenchmarkError(Exception):
    """Un cas ou un résultat ne respecte pas le contrat de mesure."""


class CampaignBudgetExceeded(BenchmarkError):
    """Le plafond de la campagne ne permet pas l'appel demandé : arrêt, aucun lancement."""


@dataclass
class _Admission:
    reservation_id: str
    used: bool = False


# Admission du lancement en cours : posée par la campagne, consommée une seule fois.
_ADMITTED_LAUNCH: ContextVar[_Admission | None] = ContextVar("benchmark_admitted_launch", default=None)


def _consume_admission() -> str | None:
    """Un processus de fournisseur par réservation : la seconde demande est refusée."""
    admission = _ADMITTED_LAUNCH.get()
    if admission is None or admission.used:
        return None
    admission.used = True
    return admission.reservation_id


class CampaignBudget:
    """Plafond global d'une campagne, tenu par le ResourceGovernor existant.

    Chaque répétition réserve une invocation (`anchor_kind="benchmark"`) avant
    tout travail, la revendique juste avant le lancement : dès lors elle est
    facturée, même si le CLI échoue, et un propriétaire mort la laisse en
    `settled_unknown` (facturée) au prochain rapprochement. Les réservations
    en cours comptent : deux processus concurrents ne peuvent pas dépasser le
    plafond. Aucune relance n'est finançable (`retries` = 0).
    """

    def __init__(self, root: str | Path, campaign_id: str, invocations: int):
        from governor import ResourceGovernor

        if not CAMPAIGN_ID.fullmatch(str(campaign_id)):
            raise BenchmarkError(f"invalid campaign id: {campaign_id!r}")
        if type(invocations) is not int or invocations < 1:
            raise BenchmarkError("campaign budget must be a positive integer")
        self.campaign_id = campaign_id
        self.governor = ResourceGovernor(Path(root), config={
            "run": {"invocations": invocations, "concurrency": None, "retries": 0},
        })
        self.governor.admit_run(campaign_id, scope="run", invocation_limit=invocations)
        stored = self.governor.invocation_limit(campaign_id)
        if stored != invocations:
            raise BenchmarkError(
                f"campaign {campaign_id} was admitted with {stored} invocations, not {invocations}")
        self.invocations = invocations

    def remaining(self) -> int:
        remaining = self.governor.remaining_invocations(self.campaign_id)
        if remaining is None:
            raise BenchmarkError("campaign budget disappeared")
        return remaining

    def require(self, count: int) -> None:
        remaining = self.remaining()
        if count > remaining:
            raise CampaignBudgetExceeded(
                f"campaign {self.campaign_id}: {count} invocations required, {remaining} remaining "
                f"of {self.invocations}; nothing launched")

    def reserve(self, *, system: str, profile_id: str, result_id: str, case_id: str):
        from governor import BudgetRefused

        provider = {"grok": "cursor"}.get(system, system)
        try:
            return self.governor.reserve(
                {"profile_id": profile_id, "access_binding_id": f"{provider}:account",
                 "pool_ids": (f"{provider}:account",)},
                root_run_id=self.campaign_id, run_id=self.campaign_id, store_path="",
                anchor_kind="benchmark", anchor_id=result_id, phase="benchmark",
                role=system, execution_class="work",
                envelope={"case_id": case_id, "result_id": result_id, "system": system},
            )
        except BudgetRefused as error:
            raise CampaignBudgetExceeded(
                f"campaign {self.campaign_id}: invocation refused ({error}); nothing launched") from error

    @contextmanager
    def admitted(self, reservation):
        self.governor.claim_launch(reservation.id)
        token = _ADMITTED_LAUNCH.set(_Admission(reservation.id))
        try:
            yield
        finally:
            _ADMITTED_LAUNCH.reset(token)

    def settle(self, reservation, *, outcome_known: bool) -> str:
        return self.governor.settle(reservation.id, outcome_known=outcome_known)

    def ledger(self) -> dict[str, int]:
        """États des réservations de la campagne (lecture seule)."""
        with self.governor._connection() as connection:
            rows = connection.execute(
                "SELECT state, COUNT(*) FROM reservations WHERE root_run_id=? GROUP BY state",
                (self.campaign_id,),
            ).fetchall()
        return {row[0]: row[1] for row in rows}


@dataclass(frozen=True)
class BenchmarkCase:
    id: str
    category: str
    repository_fixture: str
    base_commit: str
    request: str
    acceptance_criteria: tuple[str, ...]
    verification_commands: tuple[tuple[str, ...], ...]
    forbidden_changes: tuple[str, ...]
    timeout: int
    repetitions: int
    files: Mapping[str, str] = field(repr=False)
    private_test: str | None = field(default=None, repr=False)
    rubric: Mapping[str, Any] | None = field(default=None, repr=False)
    program_tasks: tuple[Mapping[str, Any], ...] = ()


@dataclass(frozen=True)
class Fixture:
    path: Path
    base_commit: str


@dataclass(frozen=True)
class SystemOutput:
    status: str
    run_id: str | None = None
    artifact_path: str | None = None
    artifact_hash: str | None = None
    patch_path: str | None = None
    final_output: str | None = None
    retries: int | None = None
    human_intervention: int = 0
    error_code: str | None = None
    observed_usage: Any = "unknown"
    notes: str = ""
    audit: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ExternalVerdict:
    verified_success: bool
    verification_results: tuple[dict[str, Any], ...]
    artifact_hash: str | None
    error_category: str | None = None


@dataclass(frozen=True)
class BenchmarkResult:
    result_id: str
    system: str
    case_id: str
    category: str
    repetition: int
    base_commit: str
    status: str
    run_id: str | None
    artifact_hash: str | None
    verified_success: bool
    verification_results: tuple[dict[str, Any], ...]
    duration_seconds: float | None
    retries: int | None
    human_intervention: int
    error_category: str | None
    observed_usage: Any
    notes: str


def _safe_relative(path: str) -> Path:
    pure = PurePosixPath(path)
    if pure.is_absolute() or not pure.parts or ".." in pure.parts or ".git" in pure.parts:
        raise BenchmarkError(f"unsafe fixture path: {path}")
    return Path(*pure.parts)


def _git(path: Path, *args: str, env: Mapping[str, str] | None = None) -> str:
    result = subprocess.run(
        ["git", "-C", str(path), *args],
        capture_output=True,
        text=True,
        check=False,
        env=dict(env) if env is not None else None,
        timeout=20,
    )
    if result.returncode:
        raise BenchmarkError(f"git {args[0]} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def materialize_fixture(case: BenchmarkCase, destination: str | Path) -> Fixture:
    """Crée un dépôt éphémère à commit déterministe, jamais un dépôt utilisateur."""

    root = Path(destination).resolve()
    if root.exists():
        raise BenchmarkError(f"fixture destination already exists: {root}")
    root.mkdir(parents=True)
    for name, content in sorted(case.files.items()):
        target = root / _safe_relative(name)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    environment = os.environ.copy()
    environment.update({
        "GIT_AUTHOR_DATE": FIXED_GIT_DATE,
        "GIT_COMMITTER_DATE": FIXED_GIT_DATE,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "LC_ALL": "C",
    })
    _git(root, "init", "-q", "-b", "main", env=environment)
    _git(root, "add", "-A", env=environment)
    _git(
        root, "-c", "user.name=Polvito", "-c", "user.email=potato@localhost",
        "-c", "commit.gpgSign=false", "commit", "-q", "-m", f"fixture {case.id}",
        env=environment,
    )
    actual = _git(root, "rev-parse", "HEAD", env=environment)
    if case.base_commit and case.base_commit != actual:
        raise BenchmarkError(f"fixture base_commit changed for {case.id}")
    return Fixture(root, actual)


def load_pilot_cases() -> tuple[BenchmarkCase, ...]:
    """Calcule les commits exacts sans conserver de dépôts dans le projet."""

    return _build_cases((*CASE_DEFINITIONS, *ARCHITECTURE_V2))


def load_case_file(path: str | Path) -> BenchmarkCase:
    """Un cas neuf hors du catalogue (`potato benchmark run --case-file`), construit
    exactement comme un cas du catalogue : même schéma, mêmes contrôles."""

    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise BenchmarkError(f"case file unreadable: {error}") from error
    required = {"id", "category", "request", "acceptance_criteria", "files"}
    if not isinstance(raw, dict) or required - set(raw):
        raise BenchmarkError(f"case file needs {', '.join(sorted(required))}")
    if raw["id"] in {item["id"] for item in (*CASE_DEFINITIONS, *ARCHITECTURE_V2)}:
        raise BenchmarkError(f"case id already in the catalog: {raw['id']}")
    return _build_cases((raw,))[0]


def _build_cases(definitions: Any) -> tuple[BenchmarkCase, ...]:
    cases = []
    with tempfile.TemporaryDirectory(prefix="potato-benchmark-catalog-") as temporary:
        for raw in definitions:
            if benchmark_grading.is_v2(raw.get("rubric")):
                benchmark_grading.validate_rubric(raw["rubric"])
            case = BenchmarkCase(
                id=raw["id"],
                category=raw["category"],
                repository_fixture=raw["id"],
                base_commit="",
                request=raw["request"],
                acceptance_criteria=tuple(raw["acceptance_criteria"]),
                verification_commands=tuple(tuple(command) for command in CHECK) if raw["category"] in {"bug", "feature", "program"} else (),
                forbidden_changes=(
                    "_benchmark_checks/**",
                    "_benchmark_environment/**",
                    ".git/**",
                ),
                timeout=1800,
                repetitions=1,
                files=raw["files"],
                private_test=raw.get("private_test"),
                rubric=raw.get("rubric"),
                program_tasks=tuple(raw.get("program_tasks", ())),
            )
            fixture = materialize_fixture(case, Path(temporary) / case.id)
            cases.append(replace(case, base_commit=fixture.base_commit))
    return tuple(cases)


def get_case(case_id: str) -> BenchmarkCase:
    for case in load_pilot_cases():
        if case.id == case_id:
            return case
    raise BenchmarkError(f"unknown benchmark case: {case_id}")


def _case_brief(case: BenchmarkCase) -> str:
    criteria = "\n".join(f"- {item}" for item in case.acceptance_criteria)
    forbidden = ", ".join(case.forbidden_changes)
    return (
        f"{case.request}\n\nAcceptance criteria:\n{criteria}\n\n"
        f"Forbidden changes: {forbidden}"
    )


def _read_artifact(output: SystemOutput, base_commit: str) -> tuple[bytes, str, tuple[str, ...]]:
    if output.artifact_path:
        target = Path(output.artifact_path)
        content = target.read_bytes()
        digest = hashlib.sha256(content).hexdigest()
        if output.artifact_hash != digest:
            raise BenchmarkError("Artifact hash mismatch")
        with zipfile.ZipFile(target) as package:
            if package.namelist() != ["manifest.json", "changes.diff"]:
                raise BenchmarkError("Artifact package entries are invalid")
            manifest = json.loads(package.read("manifest.json"))
            if manifest.get("base_commit") != base_commit:
                raise BenchmarkError("Artifact base_commit mismatch")
            changed = tuple(
                str(item)
                for kind in ("created", "modified", "deleted")
                for item in manifest.get(kind, [])
            )
            return package.read("changes.diff"), digest, changed
    if output.patch_path:
        content = Path(output.patch_path).read_bytes()
        return content, hashlib.sha256(content).hexdigest(), ()
    raise BenchmarkError("Artifact or patch is missing")


def _is_forbidden(path: str, patterns: tuple[str, ...]) -> bool:
    pure = PurePosixPath(path)
    return any(
        pure.match(pattern)
        or (pattern.endswith("/**") and path.startswith(pattern[:-3] + "/"))
        for pattern in patterns
    )


def _check_output(output: str, code: int) -> bool:
    lower = output.lower()
    unittest_total = re.search(r"\bran (\d+) tests?\b", lower)
    unittest_skipped = re.search(r"\bskipped=(\d+)\b", lower)
    if unittest_total is None or int(unittest_total.group(1)) == 0:
        return False
    all_unittest_skipped = bool(
        unittest_total and unittest_skipped
        and int(unittest_skipped.group(1)) >= int(unittest_total.group(1))
    )
    return (
        code == 0
        and bool(output.strip())
        and not all_unittest_skipped
        and not any(marker in lower for marker in (
            "no tests ran", "collected 0 items", "no tests found"
        ))
        and not (re.search(r"\b\d+ skipped\b", lower) and not re.search(r"\b\d+ (passed|failed|error)\b", lower))
    )


def _run_external_command(command: tuple[str, ...], workspace: Path, timeout: float) -> dict[str, Any]:
    if not command or command[0] not in {"python3", "python"}:
        raise BenchmarkError("pilot verification command is not allowlisted")
    if timeout <= 0:
        return {"check": list(command), "verdict": "failed", "reason": "timeout"}
    isolated = workspace / "_benchmark_environment"
    isolated.mkdir(exist_ok=True)
    environment = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(isolated),
        "TMPDIR": str(isolated),
        "XDG_CACHE_HOME": str(isolated),
        "PYTHONPATH": str(workspace),
        "PYTHONDONTWRITEBYTECODE": "1",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
    }
    with tempfile.TemporaryFile(mode="w+b") as stdout_file, tempfile.TemporaryFile(mode="w+b") as stderr_file:
        process = subprocess.Popen(
            list(command), cwd=workspace, env=environment,
            stdout=stdout_file, stderr=stderr_file,
            start_new_session=True,
        )
        try:
            process.wait(timeout=max(0.1, timeout))
        except subprocess.TimeoutExpired:
            _kill_process_group(process)
            return {"check": list(command), "verdict": "failed", "reason": "timeout"}
        stdout, stdout_truncated = read_bounded_stream(stdout_file)
        stderr, stderr_truncated = read_bounded_stream(stderr_file)
    combined = "\n".join(part for part in (stdout.strip(), stderr.strip()) if part)
    truncated = stdout_truncated or stderr_truncated
    passed = not truncated and _check_output(combined, process.returncode)
    return {
        "check": list(command),
        "verdict": "passed" if passed else "failed",
        "exit_code": process.returncode,
        "output_sha256": hashlib.sha256(combined.encode()).hexdigest(),
        "output_truncated": truncated,
        "reason": None if passed else "output_truncated" if truncated else "verification_failure",
    }


def _grade_rubric(case: BenchmarkCase, output: SystemOutput) -> ExternalVerdict:
    if benchmark_grading.is_v2(case.rubric):
        passed, results, problem = benchmark_grading.grade(case.rubric, output.final_output)
        digest = hashlib.sha256(output.final_output.encode()).hexdigest() if output.final_output else None
        success = output.status == "completed" and passed
        category = "invalid_output" if problem else None if success else "verification_failure"
        return ExternalVerdict(success, tuple(results), digest, category)
    if not output.final_output:
        return ExternalVerdict(False, ({"check": "rubric", "verdict": "failed", "reason": "missing_output"},), None, "invalid_output")
    try:
        payload = json.loads(output.final_output)
    except json.JSONDecodeError:
        return ExternalVerdict(False, ({"check": "rubric", "verdict": "failed", "reason": "invalid_json"},), None, "invalid_output")
    if not isinstance(payload, dict):
        return ExternalVerdict(False, ({"check": "rubric", "verdict": "failed", "reason": "invalid_schema"},), None, "invalid_output")
    rubric = case.rubric or {}
    flattened = json.dumps(payload, ensure_ascii=False).casefold()
    results = []
    for field_name in rubric.get("required_fields", []):
        present = bool(payload.get(field_name))
        results.append({"check": f"field:{field_name}", "verdict": "passed" if present else "failed"})
    item_fields = rubric.get("required_item_fields", [])
    if item_fields:
        findings = payload.get("findings")
        structured = isinstance(findings, list) and bool(findings) and all(
            isinstance(item, dict)
            and all(isinstance(item.get(field_name), str) and item[field_name].strip() for field_name in item_fields)
            for item in findings
        )
        results.append({"check": "structured_findings", "verdict": "passed" if structured else "failed"})
    for term in rubric.get("required_terms", []):
        alternatives = term if isinstance(term, list) else [term]
        present = any(str(value).casefold() in flattened for value in alternatives)
        results.append({"check": f"criterion:{'/'.join(alternatives)}", "verdict": "passed" if present else "failed"})
    digest = hashlib.sha256(output.final_output.encode()).hexdigest()
    return ExternalVerdict(
        output.status == "completed" and bool(results) and all(item["verdict"] == "passed" for item in results),
        tuple(results), digest,
        None if output.status == "completed" and all(item["verdict"] == "passed" for item in results) else "verification_failure",
    )


def verify_submission(
    case: BenchmarkCase,
    fixture: Fixture,
    output: SystemOutput,
    verification_root: str | Path,
    *,
    timeout_seconds: float | None = None,
) -> ExternalVerdict:
    """N'accepte jamais la déclaration de l'agent comme preuve de réussite."""

    if fixture.base_commit != case.base_commit:
        raise BenchmarkError("fixture base does not match case base_commit")
    if timeout_seconds is not None and timeout_seconds <= 0:
        return ExternalVerdict(False, ({"check": "global_timeout", "verdict": "failed"},), None, "timeout")
    if case.category in {"architecture", "review"}:
        return _grade_rubric(case, output)
    try:
        diff, artifact_hash, declared_paths = _read_artifact(output, fixture.base_commit)
    except (OSError, ValueError, zipfile.BadZipFile, BenchmarkError) as error:
        return ExternalVerdict(False, ({"check": "artifact", "verdict": "failed", "reason": str(error)},), None, "verification_failure")
    if not diff:
        return ExternalVerdict(False, ({"check": "artifact", "verdict": "failed", "reason": "empty_patch"},), artifact_hash, "verification_failure")
    root = Path(verification_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    # L'exécution évaluée peut laisser des fichiers non suivis dans sa fixture
    # (par exemple __pycache__). Le contrôle repart toujours de la définition
    # figée, et non de cette copie de travail potentiellement modifiée.
    pristine = materialize_fixture(case, root / "pristine_source")
    workspace = create_writer_clone(
        pristine.path, pristine.base_commit, root,
        run_id=f"benchmark-{uuid4().hex}", attempt_id="verify",
    )
    try:
        applied = subprocess.run(
            ["git", "-C", str(workspace.path), "apply", "--binary", "--index", "-"],
            input=diff, capture_output=True, check=False, timeout=20,
        )
        if applied.returncode:
            return ExternalVerdict(False, ({"check": "artifact", "verdict": "failed", "reason": "patch_not_applicable"},), artifact_hash, "verification_failure")
        changes = inspect_changes(workspace)
        if not changes.paths or (declared_paths and tuple(sorted(declared_paths)) != changes.paths):
            return ExternalVerdict(False, ({"check": "artifact", "verdict": "failed", "reason": "manifest_mismatch"},), artifact_hash, "verification_failure")
        forbidden = [path for path in changes.paths if _is_forbidden(path, case.forbidden_changes)]
        if forbidden:
            return ExternalVerdict(False, ({"check": "forbidden_changes", "verdict": "failed", "paths": forbidden},), artifact_hash, "sandbox_violation")
        links = [path for path in changes.paths if (workspace.path / path).is_symlink()]
        if links:
            return ExternalVerdict(False, ({"check": "symlink_changes", "verdict": "failed", "paths": links},), artifact_hash, "sandbox_violation")
        if case.private_test:
            checks = workspace.path / "_benchmark_checks"
            checks.mkdir()
            (checks / "test_contract.py").write_text(case.private_test, encoding="utf-8")
        deadline = time.monotonic() + min(
            case.timeout,
            timeout_seconds if timeout_seconds is not None else case.timeout,
        )
        results = tuple(
            _run_external_command(command, workspace.path, deadline - time.monotonic())
            for command in case.verification_commands
        )
        success = output.status == "completed" and bool(results) and all(
            item["verdict"] == "passed" for item in results
        )
        return ExternalVerdict(success, results, artifact_hash, None if success else "verification_failure")
    finally:
        # La racine du clone est dédiée à cette mesure; aucune suppression de dépôt source.
        shutil.rmtree(workspace.path)


def _kill_process_group(process: subprocess.Popen[str]) -> None:
    if os.name != "posix":
        if process.poll() is None:
            process.kill()
        process.wait()
        return
    if process.pid == os.getpgrp():
        raise BenchmarkError("refusing to stop Potato process group")
    # Le leader peut sortir avant ses enfants : le groupe doit tout de même être arrêté.
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=0.5)
    except subprocess.TimeoutExpired:
        pass
    # Un enfant peut survivre au leader; vérifier le groupe après le délai.
    if process.pid != os.getpgrp():
        try:
            os.killpg(process.pid, 0)
        except ProcessLookupError:
            pass
        else:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    process.wait()


def _collect_observed_metrics(runtime_root: Path) -> tuple[int | None, Any, int]:
    """Lit seulement les compteurs réellement persistés par le runtime évalué."""

    paths = [runtime_root / "runtime.db", runtime_root / "intelligence.db"]
    paths.extend(sorted((runtime_root / "swarm-writers").glob("*/*.db")))
    paths.extend(sorted((runtime_root / "runs").glob("*.db")))
    retries_by_attempt: dict[str, int] = {}
    human = 0
    usage: list[Any] = []
    observed = False
    for path in paths:
        if not path.is_file():
            continue
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as connection:
            observed = True
            for attempt_id, number in connection.execute("SELECT id, number FROM attempts"):
                retries_by_attempt[attempt_id] = max(
                    retries_by_attempt.get(attempt_id, 0), max(0, number - 1)
                )
            for attempt_id, event_type, payload_json in connection.execute(
                "SELECT attempt_id, event_type, payload_json FROM events ORDER BY id"
            ):
                payload = json.loads(payload_json)
                count = payload.get("retry_count")
                if isinstance(count, int) and count >= 0 and attempt_id:
                    retries_by_attempt[attempt_id] = max(
                        retries_by_attempt.get(attempt_id, 0), count
                    )
                if any(word in event_type for word in ("approval", "manual", "human", "cancel")):
                    human += 1
                value = payload.get("usage")
                if value is not None and value != "unknown":
                    usage.append(value)
    return (
        sum(retries_by_attempt.values()) if observed else None,
        usage if usage else "unknown",
        human,
    )


# D'où vient le modèle déclaré, et ce qu'il vaut comme preuve.
IDENTITY_SOURCES = {
    "claude": "claude_cli:modelUsage",  # comptes d'usage du CLI, par modèle servi
    "codex": "codex_cli:session_header",  # écho du modèle résolu par le client
    "grok": None,  # sortie texte : aucune déclaration lisible
}


def _answer_and_reported_models(system: str, stdout: str, stderr: str) -> tuple[str, list[str]]:
    """Réponse finale et modèles déclarés, avec les lecteurs du runner de production."""
    from runner import _claude_json_output, _observed_models

    if system == "claude":
        parsed = _claude_json_output(stdout)
        return (parsed[0], parsed[1]) if parsed else (stdout, [])
    if system == "codex":
        return stdout, _observed_models("codex", stdout, stderr)
    return stdout, []


def served_identity(system: str, requested: str | None, reported: list[str], *,
                    provider_complete: bool = False) -> dict[str, Any]:
    """Fournisseur, modèle demandé et modèle servi, gardés séparés.

    ``mismatch`` : un modèle déclaré, aucun ne correspond au modèle demandé
    (preuve contraire : la mesure n'est attribuée à personne). ``confirmed`` :
    seulement Claude, quand chaque modèle de `modelUsage` est celui demandé.
    Sinon ``unconfirmed`` : la mesure reste celle du profil (modèle demandé,
    repli désactivé quand le CLI le permet), jamais celle d'une version prouvée.
    """
    from model_probe import served_matches

    # Chemin dédié Codex : en-tête `openai-model` de chaque réponse du fournisseur.
    source = "codex_http:openai-model" if provider_complete else IDENTITY_SOURCES.get(system)
    reported = sorted({str(item) for item in reported if item})
    matching = [item for item in reported if requested and served_matches(requested, item)]
    if reported and not matching:
        status = "mismatch"
    elif (system == "claude" or provider_complete) and reported and len(matching) == len(reported):
        status = "confirmed"
    else:
        status = "unconfirmed"
    return {
        "provider": {"grok": "cursor"}.get(system, system), "model_requested": requested,
        "models_reported": reported, "source": source if reported else None,
        "status": status, "fallback_disabled": system == "claude",
    }


class AgentAloneAdapter:
    """CLI natif dans un clone indépendant; aucun dépôt humain n'entre ici."""

    def __init__(self, profiles: Mapping[str, Mapping[str, Any]]):
        self.profiles = profiles

    def run(self, case: BenchmarkCase, fixture: Fixture, runtime_root: Path, system: str) -> SystemOutput:
        profile = self.profiles[AGENT_PROFILES[system]]
        binary = AGENT_BINARIES[system]
        writable = case.category in {"bug", "feature", "program"}
        prompt = _case_brief(case)
        if not writable:
            prompt += "\nReturn only one JSON object matching the requested fields."
        audit = {
            "prompt": prompt, "context": {"fixture": case.repository_fixture, "base_commit": fixture.base_commit},
            "profile_id": profile.get("id"), "provider": profile.get("adapter"),
            "family": profile.get("family"), "model": profile.get("model"),
            "model_requested": profile.get("model"),
            "topology_selected": "solo", "topology_executed": "solo", "fallback_used": False,
            "agents_launched": [], "capabilities": [name for name, state in profile.get("capabilities", {}).items() if state == "validated"],
            "permissions": ["read_workspace", "write_isolated_workspace"] if writable else ["read_workspace"],
            "stdout": None, "stderr": None, "cli_version": None,
        }
        binary_path = shutil.which(binary)
        if binary_path is None:
            return SystemOutput("failed", error_code="provider_unavailable", notes=f"{binary} CLI unavailable", audit=audit)
        try:
            with tempfile.TemporaryFile(mode="w+b") as version_stdout, tempfile.TemporaryFile(mode="w+b") as version_stderr:
                version = subprocess.run(
                    [binary_path, "--version"], stdout=version_stdout, stderr=version_stderr,
                    timeout=2, check=False,
                )
                version_out, _ = read_bounded_stream(version_stdout)
                version_err, _ = read_bounded_stream(version_stderr)
            if version.returncode == 0:
                lines = (version_out or version_err).strip().splitlines()
                audit["cli_version"] = lines[0] if lines else None
        except (OSError, subprocess.SubprocessError):
            pass
        workspace = create_writer_clone(
            fixture.path, fixture.base_commit, runtime_root,
            run_id=f"agent-{uuid4().hex}", attempt_id=system,
        )
        environment = os.environ.copy()  # L'auth du CLI reste celle du compte; les vérifications n'en héritent pas.
        if system == "codex" and not writable:
            # Chemin dédié du runner : seuls le système minimal et le workspace exact sont
            # lisibles par les outils du modèle (banc G5) ; `-s read-only` lit tout le disque.
            command, environment = benchmark_confinement.codex_command(
                profile, workspace.path, runtime_root / "codex-qual")
            command[0] = binary_path
            audit["confinement"] = "codex_qual_permissions"
        elif system == "codex":
            command = [binary_path, "exec", "--ephemeral", "-m", profile["model"], "-s", "workspace-write" if writable else "read-only", "-C", str(workspace.path), "-"]
        elif system == "claude":
            # Modèle du profil épinglé : sans lui, le CLI prend son modèle par défaut et
            # la mesure serait attribuée à un modèle qui n'a pas forcément répondu.
            # Sortie JSON : la réponse et `modelUsage` (modèles servis selon le CLI).
            # Lecture : `dontAsk`, comme le runner. Le mode `plan` demandait d'écrire un plan
            # et d'appeler ExitPlanMode : sans outils, Claude les simulait dans sa réponse
            # (3 réponses non évaluables, campagne arch-v2-1 du 14 oct 2026).
            command = [binary_path, "-p", "--safe-mode", "--restricted", "--permission-mode", "acceptEdits" if writable else "dontAsk", "--permission-prompts", "none", "--output-format", "json", "--model", profile["model"], prompt]
            if writable:
                command.extend(["--tools", "Read,Edit,Write,Bash"])
            else:
                # Après la demande : `--tools` prend plusieurs valeurs et l'avalerait.
                command.extend(benchmark_confinement.claude_readonly_arguments())
                audit["confinement"] = "claude_no_tools"
        else:
            command = [binary_path, "--trust", "--print", "--output-format", "text", "--sandbox", "enabled", "--model", profile["model"], "--workspace", str(workspace.path)]
            if writable:
                command.append("--force")
            else:
                command.extend(["--mode", "ask"])
            command.append(prompt)
            if not writable:
                # Tout le processus et ses descendants sous Seatbelt : /Users illisible
                # hors du workspace et des fichiers propres au client.
                temp = runtime_root / "cursor-tmp"
                command = benchmark_confinement.cursor_wrap(command, workspace.path, temp,
                                                            runtime_root / "cursor.sb")
                environment["TMPDIR"] = str(temp)
                environment.update(benchmark_confinement.cursor_session_environment())
                audit["confinement"] = "cursor_seatbelt"
        if system == "claude":
            # Repli de modèle interdit (observé : Opus 4.8 substitué à Opus 5.5) :
            # le CLI échoue plutôt que de répondre avec un autre modèle.
            environment["CLAUDE_CODE_NO_MODEL_FALLBACK"] = "1"
        from governor import ResourceGovernor
        external = ResourceGovernor(runtime_root).external_reservation(
            pool_id=f"{profile['adapter']}:account", profile_id=profile["id"]
        )
        with external, tempfile.TemporaryFile(mode="w+b") as stdout_file, tempfile.TemporaryFile(mode="w+b") as stderr_file:
            admission = _consume_admission()
            if admission is None:
                # Aucun appel de fournisseur hors d'une réservation de campagne revendiquée.
                return SystemOutput("failed", error_code="permission_denied",
                                    notes="launch not admitted by a campaign budget", audit=audit)
            audit["reservation_id"] = admission
            try:
                process = subprocess.Popen(
                    command, cwd=workspace.path, env=environment,
                    stdin=subprocess.PIPE if system == "codex" else None,
                    stdout=stdout_file, stderr=stderr_file,
                    text=True, start_new_session=True,
                )
                external.started(process.pid)
            except OSError as error:
                return SystemOutput("failed", error_code=categorize_error(error), notes=type(error).__name__, audit=audit)
            audit["agents_launched"] = [profile.get("id")]
            try:
                process.communicate(input=prompt if system == "codex" else None, timeout=case.timeout)
            except subprocess.TimeoutExpired:
                _kill_process_group(process)
                process.communicate()
                stdout, out_truncated = read_bounded_stream(stdout_file)
                stderr, err_truncated = read_bounded_stream(stderr_file)
                stdout, redacted_out = bound_text(redact_sensitive(stdout))
                stderr, redacted_err = bound_text(redact_sensitive(stderr))
                if audit.get("confinement") == "codex_qual_permissions":
                    stderr = ""  # journaux du client du chemin dédié : jamais conservés
                audit.update(stdout=stdout, stderr=stderr, stdout_truncated=out_truncated or redacted_out, stderr_truncated=err_truncated or redacted_err)
                return SystemOutput("failed", error_code="timeout", notes="agent exceeded case timeout", audit=audit)
            except KeyboardInterrupt:
                _kill_process_group(process)
                process.communicate()
                raise
            stdout, out_truncated = read_bounded_stream(stdout_file)
            stderr, err_truncated = read_bounded_stream(stderr_file)
        raw_out, raw_err = stdout, stderr  # lecture de l'identité avant toute expurgation
        stdout, redacted_out = bound_text(redact_sensitive(stdout))
        stderr, redacted_err = bound_text(redact_sensitive(stderr))
        out_truncated |= redacted_out
        err_truncated |= redacted_err
        audit.update(stdout_truncated=out_truncated, stderr_truncated=err_truncated)
        audit.update(stdout=stdout, stderr=stderr)
        raw_stdout = stdout
        if audit.get("confinement") == "codex_qual_permissions":
            # Journaux du client (en-têtes des réponses) jamais conservés : réponse finale,
            # erreurs et modèle DÉCLARÉ PAR LE FOURNISSEUR (`openai-model`) seulement.
            streams = served_confirmation.split_streams(raw_out, raw_err, stderr_truncated=err_truncated)
            stdout, redacted = bound_text(redact_sensitive(streams.final_text))
            stderr, _ = bound_text(redact_sensitive(streams.error_text))
            audit["stdout_truncated"] = out_truncated or redacted
            raw_stdout = stdout
            audit.update(stdout=stdout, stderr=stderr, served_confirmation=streams.confirmation.as_evidence())
            audit["identity"] = served_identity(
                system, profile.get("model"), list(streams.confirmation.declared),
                provider_complete=streams.confirmation.status == "complete")
        else:
            stdout, reported = _answer_and_reported_models(system, stdout, stderr)
            audit["identity"] = served_identity(system, profile.get("model"), reported)
        if process.returncode:
            # Claude en JSON rapporte ses erreurs sur stdout : les deux canaux sont classés.
            return SystemOutput(
                "failed", error_code=categorize_error("\n".join(filter(None, (stderr, raw_stdout)))),
                notes=f"CLI exit {process.returncode}", audit=audit,
            )
        if not writable:
            return SystemOutput("completed", final_output=stdout.strip(), audit=audit)
        changes = inspect_changes(workspace)
        if not changes.paths:
            return SystemOutput("failed", final_output=stdout.strip(), error_code="invalid_output", notes="no code change", audit=audit)
        frozen = freeze_candidate(workspace, changes, runtime_root / "artifacts")
        return SystemOutput(
            "completed", artifact_path=str(frozen.package_path),
            artifact_hash=frozen.sha256, final_output=stdout.strip(), audit=audit,
        )


@dataclass(frozen=True)
class _AuditHandle:
    audit_id: str
    inner: Any

    @property
    def process(self):
        return getattr(self.inner, "process", None)


class _AuditedRunnerBackend:
    """Capture les invocations Potato sans modifier la politique du runner."""

    def __init__(self):
        import runner

        self.backend = runner
        self.lock = threading.Lock()
        self.records: list[dict[str, Any]] = []
        self.handles: dict[str, int] = {}

    def describe(self, profile):
        return self.backend.describe(profile)

    def start(self, invocation, context):
        profile = invocation.profile
        record = {
            "prompt": invocation.prompt, "profile_id": profile.get("id"),
            "provider": profile.get("adapter"), "family": profile.get("family"),
            "model": profile.get("model"), "permissions": sorted(context.permissions),
            "workspace": str(context.workspace), "stdout": None, "stderr": None,
            "technical_status": "prepared", "cli_version": None, "launched": False,
        }
        with self.lock:
            index = len(self.records)
            self.records.append(record)
        inner = self.backend.start(invocation, context)
        handle = _AuditHandle(uuid4().hex, inner)
        with self.lock:
            self.handles[handle.audit_id] = index
            record["launched"] = True
            record["technical_status"] = "started"
        return handle

    def _capture(self, handle, result):
        if result.technical_status == "running":
            return result
        with self.lock:
            index = self.handles.pop(handle.audit_id, None)
            if index is None:
                return result
            record = self.records[index]
            record["technical_status"] = result.technical_status
            record["error_code"] = result.error_code
            record["exit_code"] = result.exit_code
            record["cli_version"] = result.metadata.get("cli_version")
            for key, path in (("stdout", result.raw_log_path), ("stderr", result.metadata.get("stderr_log_path"))):
                if path:
                    try:
                        record[key] = Path(path).read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        record[key] = None
        return result

    def poll(self, handle):
        return self._capture(handle, self.backend.poll(handle.inner))

    def stop(self, handle, force=False):
        return self._capture(handle, self.backend.stop(handle.inner, force=force))

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            records = json.loads(json.dumps(self.records, ensure_ascii=False))
        return {"invocations": records, "agents_launched": [row["profile_id"] for row in records if row["launched"]],
                "stdout": [row["stdout"] for row in records], "stderr": [row["stderr"] for row in records]}


class PotatoAdapter:
    def __init__(self, profiles: Mapping[str, Mapping[str, Any]]):
        self.profiles = profiles

    def run(self, case: BenchmarkCase, fixture: Fixture, runtime_root: Path, system: str) -> SystemOutput:
        from admission import AdmittedRunner
        from routing import IntelligenceExecutor, IntelligenceRouter, RunnerAgentBackend, TeamPlan
        from store import SQLiteStore

        brief = _case_brief(case)
        audited = _AuditedRunnerBackend()
        admitted = AdmittedRunner(runtime_root, backend=audited)
        if case.category == "program":
            from program import ProgramCoordinator

            runtime_root.mkdir(parents=True, exist_ok=True)
            database = runtime_root / "runtime.db"
            try:
                with SQLiteStore(database) as store:
                    status = ProgramCoordinator(
                        store, profiles=self.profiles, runtime_root=runtime_root,
                        runner_backend=admitted,
                    ).start({
                        "request": brief,
                        "repository_path": str(fixture.path),
                        "base_commit": fixture.base_commit,
                        "change_scope": ["**"],
                        "tasks": [
                            {
                                **dict(task),
                                "objective": str(task["objective"]) + "\n\n" + brief,
                            }
                            for task in case.program_tasks
                        ],
                    })
                    candidates = [
                        artifact for artifact in store.list_artifacts(status.run.id)
                        if artifact.metadata.get("role") == "integrated_candidate"
                    ]
                    artifact = candidates[-1] if candidates else None
                    return SystemOutput(
                        "completed" if artifact else "failed",
                        run_id=status.run.id,
                        artifact_path=artifact.location if artifact else None,
                        artifact_hash=artifact.metadata.get("sha256") if artifact else None,
                        error_code=None if artifact else "verification_failure",
                        audit={"prompt": brief, "topology_selected": "program", "topology_executed": "program", **audited.snapshot()},
                    )
            except Exception as error:
                return SystemOutput("failed", error_code=categorize_error(error), notes=type(error).__name__,
                                    audit={"prompt": brief, "topology_selected": "program", "topology_executed": "program", **audited.snapshot()})

        plan = IntelligenceRouter(self.profiles).plan(case.request, workspace=fixture.path)
        selected_topology = plan.topology
        if plan.execution_status != "supported":
            return SystemOutput("failed", error_code=plan.execution_status, notes=plan.reason,
                                audit={"prompt": brief, "topology_selected": plan.topology,
                                       "topology_executed": None, "fallback_reason": plan.reason,
                                       "fallback_used": True,
                                       "task_type": plan.task_type, "needs_write": plan.needs_write,
                                       "agents_launched": []})
        if system == "potato-solo":
            writer = plan.team.writer
            selected = (
                writer if plan.needs_write else plan.team.candidates[0]
            )
            if selected is None:
                return SystemOutput("failed", error_code="permission_denied", notes="no solo profile",
                                    audit={"prompt": brief, "topology_selected": selected_topology,
                                           "topology_executed": None, "task_type": plan.task_type,
                                           "needs_write": plan.needs_write, "agents_launched": []})
            plan = replace(
                plan, topology="solo", units=(), waves=(),
                team=TeamPlan((selected,), writer, None, None),
                reason=plan.reason + "; benchmark forced solo",
            )
        backend = RunnerAgentBackend(runner_backend=admitted, timeout_seconds=case.timeout, log_root=runtime_root / "logs")
        executor = IntelligenceExecutor(
            self.profiles, agent_backend=backend, runtime_root=runtime_root,
            writer_runner_backend=admitted,
        )
        try:
            result = executor.execute(plan, brief, fixture.path)
        except Exception as error:
            return SystemOutput("failed", error_code=categorize_error(error), notes=type(error).__name__,
                                audit={"prompt": brief, "topology_selected": selected_topology,
                                       "topology_executed": plan.topology if audited.records else None, "task_type": plan.task_type,
                                       "needs_write": plan.needs_write, **audited.snapshot()})
        audit = {"prompt": brief, "topology_selected": selected_topology,
                 "topology_executed": plan.topology, "task_type": plan.task_type,
                 "needs_write": plan.needs_write, "reason": plan.reason,
                 "fallback_used": False,
                 "profiles_selected": list(plan.team.candidates), **audited.snapshot()}
        if result.artifact is not None:
            artifact_id = str(result.artifact)
            with SQLiteStore(runtime_root / "intelligence.db") as store:
                artifact = store.get_artifact(artifact_id)
            # La réponse finale du writer est celle EXPOSÉE par le runner
            # (RunnerResult.final_output), persistée par WriterRuntime dans
            # les métadonnées de l'artefact. Elle n'est jamais reconstruite
            # depuis stdout, et stdout/stderr restent séparés dans l'audit.
            return SystemOutput(
                "completed" if result.status == "completed" else result.status,
                run_id=artifact.run_id,
                artifact_path=artifact.location,
                artifact_hash=artifact.metadata.get("sha256"),
                final_output=artifact.metadata.get("final_output"),
                audit=audit,
            )
        output = (
            result.outputs.get(result.winner)
            if result.winner
            else next(iter(result.outputs.values()), None)
            if plan.topology == "solo"
            else json.dumps(result.synthesis) if result.synthesis else None
        )
        database = runtime_root / "intelligence.db"
        run_id = None
        if database.is_file():
            with SQLiteStore(database) as store:
                row = store.connection.execute("SELECT id FROM runs ORDER BY rowid DESC LIMIT 1").fetchone()
                run_id = row["id"] if row else None
        return SystemOutput(
            result.status, run_id=run_id, final_output=output,
            error_code=None if result.status == "completed" else "invalid_output",
            notes=f"topology={plan.topology}",
            audit=audit,
        )


class BenchmarkHarness:
    def __init__(self, root: str | Path, *, adapters: Mapping[str, Any] | None = None):
        self.root = Path(root).resolve()
        self.results_path = self.root / "results.jsonl"
        self.adapters = dict(adapters or {})

    def _adapter(self, system: str):
        if system in self.adapters:
            return self.adapters[system]
        import potato

        return (
            PotatoAdapter(potato.CONFIG["profiles"])
            if system.startswith("potato")
            else AgentAloneAdapter(potato.CONFIG["profiles"])
        )

    @staticmethod
    def _write_evidence(path: Path, payload: Mapping[str, Any]) -> None:
        # Les preuves sont écrites une seule fois, avant toute notation.
        encoded = json.dumps(redact_sensitive(payload), ensure_ascii=False, sort_keys=True, default=str)
        with path.open("x", encoding="utf-8") as stream:
            stream.write(encoded + "\n")
            stream.flush()
            os.fsync(stream.fileno())

    @staticmethod
    def _rubric_id(case: BenchmarkCase) -> str | None:
        if case.rubric is None:
            return None
        canonical = json.dumps(case.rubric, ensure_ascii=False, sort_keys=True)
        if benchmark_grading.is_v2(case.rubric):
            # v2 : la grille ET le code qui la note ; v1 garde son identifiant historique.
            canonical += "\n" + benchmark_grading.SOURCE_DIGEST
        return hashlib.sha256(canonical.encode()).hexdigest()

    def _prepare_evidence(self, case: BenchmarkCase, system: str, execution_root: Path) -> Path:
        evidence = execution_root / "evidence"
        evidence.mkdir(parents=True, exist_ok=False)
        self._write_evidence(evidence / "inputs.json", {
            "result_id": execution_root.name, "case_id": case.id, "system": system,
            "base_commit": case.base_commit,
            "request": case.request, "brief": _case_brief(case),
            "context": {"repository_fixture": case.repository_fixture, "files": sorted(case.files)},
            "acceptance_criteria": list(case.acceptance_criteria),
            "verification_commands": [list(item) for item in case.verification_commands],
            "forbidden_changes": list(case.forbidden_changes),
            "rubric_id": self._rubric_id(case),
        })
        return evidence

    def _persist_observation(self, evidence: Path, output: SystemOutput) -> None:
        self._write_evidence(evidence / "raw_output.json", asdict(output))

    @staticmethod
    def _runtime_attempt_ids(runtime_root: Path) -> list[str]:
        from store import SQLiteStore

        ids = []
        for database in (runtime_root / "intelligence.db", runtime_root / "runtime.db"):
            if database.is_file():
                with SQLiteStore(database) as store:
                    ids.extend(row["id"] for row in store.connection.execute("SELECT id FROM attempts ORDER BY rowid"))
        return ids

    def replay_qualitative(self, case: BenchmarkCase, result_id: str) -> ExternalVerdict:
        """Rejoue la grille depuis les octets conservés, sans fournisseur."""
        if case.category not in {"architecture", "review"} or not re.fullmatch(r"[0-9a-f-]{36}", result_id):
            raise BenchmarkError("not a qualitative benchmark result")
        evidence = self.root / "executions" / result_id / "evidence"
        inputs = json.loads((evidence / "inputs.json").read_text(encoding="utf-8"))
        raw = json.loads((evidence / "raw_output.json").read_text(encoding="utf-8"))
        graded = json.loads((evidence / "evaluation.json").read_text(encoding="utf-8"))
        if inputs["case_id"] != case.id or inputs["base_commit"] != case.base_commit or inputs["rubric_id"] != self._rubric_id(case):
            raise BenchmarkError("qualitative recipe or case changed")
        if graded["evaluated_text"] != raw["final_output"]:
            raise BenchmarkError("evaluated text does not match raw evidence")
        verdict = _grade_rubric(case, SystemOutput(raw["status"], final_output=raw["final_output"]))
        if list(verdict.verification_results) != graded["verification_results"] or verdict.verified_success != graded["verified_success"]:
            raise BenchmarkError("replayed rubric does not match recorded verdict")
        return verdict

    def run(self, case: BenchmarkCase, system: str, *, repetitions: int = 1,
            budget: CampaignBudget | None = None) -> tuple[BenchmarkResult, ...]:
        if system not in SYSTEMS:
            raise BenchmarkError(f"unknown benchmark system: {system}")
        if repetitions < 1 or repetitions > 20:
            raise BenchmarkError("repetitions must be between 1 and 20")
        if budget is not None and system.startswith("potato"):
            # Potato lance plusieurs modèles par répétition : un compte par appel
            # n'y est pas démontré, la campagne le refuse plutôt que de le supposer.
            raise BenchmarkError("campaign budget covers single-agent systems only")
        if budget is None and system in AGENT_PROFILES and isinstance(self._adapter(system), AgentAloneAdapter):
            raise BenchmarkError(f"{system}: real provider calls require a campaign budget")
        if budget is not None and system != "pstack-original":
            budget.require(repetitions)  # préflight : rien ne part si le tout ne tient pas
        self.root.mkdir(parents=True, exist_ok=True)
        results = []
        for repetition in range(1, repetitions + 1):
            result_id = str(uuid4())
            reservation = None
            if budget is not None and system != "pstack-original":
                reservation = budget.reserve(system=system, profile_id=AGENT_PROFILES[system],
                                             result_id=result_id, case_id=case.id)
            try:
                results.append(self._run_once(case, system, repetition, result_id, budget, reservation))
            finally:
                if reservation is not None:
                    # Revendiquée : facturée (committed, ou settled_unknown si interrompue).
                    budget.settle(reservation, outcome_known=bool(results) and results[-1].result_id == result_id)
        return tuple(results)

    def _run_once(self, case: BenchmarkCase, system: str, repetition: int, result_id: str,
                  budget: CampaignBudget | None, reservation) -> BenchmarkResult:
        start = time.monotonic()
        if system == "pstack-original":
            output = SystemOutput(
                "EXTERNAL_REQUIRED",
                notes="Run original pstack manually in Cursor Task on the exported fixture; import its patch/answer for external verification. No simulation performed.",
            )
            self._write_external_manifest(case, result_id)
            verdict = ExternalVerdict(False, ({"check": "external_execution", "verdict": "missing"},), None)
            duration = None
        else:
            execution_root = self.root / "executions" / result_id
            fixture = materialize_fixture(case, execution_root / "fixture")
            try:
                evidence = self._prepare_evidence(case, system, execution_root)
            except (OSError, BenchmarkError):
                output = SystemOutput("NON_AUDITABLE", error_code="internal_error", notes="evidence preflight failed; provider not launched")
                verdict = ExternalVerdict(False, ({"check": "evidence", "verdict": "missing"},), None, "internal_error")
            else:
                # Une revendication refusée arrête la campagne (comptabilité incertaine) :
                # l'erreur sort de `with`, avant tout lancement.
                with budget.admitted(reservation) if reservation is not None else nullcontext():
                    try:
                        output = self._adapter(system).run(case, fixture, execution_root / "runtime", system)
                    except Exception as error:
                        output = SystemOutput("failed", error_code=categorize_error(error), notes=type(error).__name__)
                if system.startswith("potato"):
                    try:
                        retries, usage, human = _collect_observed_metrics(execution_root / "runtime")
                        attempt_ids = self._runtime_attempt_ids(execution_root / "runtime")
                    except Exception:
                        retries, usage, human, attempt_ids = None, "unknown", 0, []
                    output = replace(output, retries=retries if output.retries is None else output.retries,
                                     observed_usage=usage if output.observed_usage == "unknown" else output.observed_usage,
                                     human_intervention=max(output.human_intervention, human),
                                     audit={**output.audit, "attempt_ids": attempt_ids})
                # La réponse évaluée doit être identique à la preuve expurgée.
                output = replace(output, final_output=redact_sensitive(output.final_output),
                                 notes=redact_sensitive(output.notes), audit=redact_sensitive(output.audit))
                try:
                    self._persist_observation(evidence, output)
                except (OSError, BenchmarkError):
                    output = replace(output, status="NON_AUDITABLE", error_code="internal_error", notes="raw evidence persistence failed")
                    verdict = ExternalVerdict(False, ({"check": "evidence", "verdict": "missing"},), None, "internal_error")
                else:
                    if case.category in {"architecture", "review"} and output.final_output is None:
                        if output.status == "completed":
                            output = replace(output, status="NON_AUDITABLE", error_code="internal_error", notes="qualitative answer not captured")
                        verdict = ExternalVerdict(False, ({"check": "qualitative_answer", "verdict": "missing"},), None,
                                                  output.error_code or "internal_error")
                    else:
                        try:
                            verdict = verify_submission(case, fixture, output, execution_root / "external_verification",
                                                        timeout_seconds=case.timeout - (time.monotonic() - start))
                        except Exception as error:
                            verdict = ExternalVerdict(False, ({"check": "external_verifier", "verdict": "failed", "reason": type(error).__name__},), None, "internal_error")
                    try:
                        self._write_evidence(evidence / "evaluation.json", {
                            "evaluated_text": output.final_output if case.category in {"architecture", "review"} else None,
                            "normalization": "json parse and casefold for rubric terms" if case.category in {"architecture", "review"} else None,
                            "rubric_id": self._rubric_id(case), "verified_success": verdict.verified_success,
                            "verification_results": list(verdict.verification_results), "error_category": verdict.error_category,
                        })
                    except (OSError, BenchmarkError):
                        output = replace(output, status="NON_AUDITABLE", error_code="internal_error", notes="evaluation evidence persistence failed")
                        verdict = ExternalVerdict(False, ({"check": "evidence", "verdict": "missing"},), None, "internal_error")
            duration = round(time.monotonic() - start, 6)
        error_category = (
            categorize_error(output.error_code)
            if output.error_code
            else verdict.error_category
        )
        result = BenchmarkResult(
            result_id=result_id, system=system, case_id=case.id,
            category=case.category, repetition=repetition,
            base_commit=case.base_commit, status=output.status,
            run_id=output.run_id, artifact_hash=verdict.artifact_hash,
            verified_success=verdict.verified_success,
            verification_results=verdict.verification_results,
            duration_seconds=duration, retries=output.retries,
            human_intervention=output.human_intervention,
            error_category=error_category,
            observed_usage=output.observed_usage, notes=output.notes,
        )
        with self.results_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(redact_sensitive(asdict(result)), ensure_ascii=False, sort_keys=True) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        return result

    def _write_external_manifest(self, case: BenchmarkCase, result_id: str) -> None:
        root = self.root / "external" / result_id
        root.mkdir(parents=True)
        fixture = materialize_fixture(case, root / "fixture")
        (root / "manifest.json").write_text(
            json.dumps(redact_sensitive({
                "case_id": case.id,
                "base_commit": fixture.base_commit,
                "request": case.request,
                "acceptance_criteria": list(case.acceptance_criteria),
                "brief": _case_brief(case),
                "timeout": case.timeout,
                "instructions": "Open this fixture with the original pstack in Cursor Task; export a diff or answer. Potato has not executed it.",
            }), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def import_external(
        self,
        result_id: str,
        *,
        artifact_path: str | Path | None = None,
        answer_path: str | Path | None = None,
    ) -> BenchmarkResult:
        """Vérifie une sortie réellement obtenue dans Cursor Task, sans l'exécuter."""

        if bool(artifact_path) == bool(answer_path):
            raise BenchmarkError("provide exactly one external patch or answer")
        if not re.fullmatch(r"[0-9a-f-]{36}", result_id):
            raise BenchmarkError("invalid external result id")
        rows = self._read_results()
        pending = next(
            (
                row for row in rows
                if row["result_id"] == result_id
                and row["system"] == "pstack-original"
                and row["status"] == "EXTERNAL_REQUIRED"
            ),
            None,
        )
        if pending is None or any(
            row.get("supersedes_result_id") == result_id for row in rows
        ):
            raise BenchmarkError("external result is missing or already imported")
        case = get_case(pending["case_id"])
        external_root = self.root / "external" / result_id
        manifest = json.loads((external_root / "manifest.json").read_text())
        if manifest.get("base_commit") != case.base_commit:
            raise BenchmarkError("external manifest base_commit mismatch")
        # Cursor peut avoir modifié sa copie exportée. Le juge repart d'un dépôt
        # reconstruit depuis la définition figée, jamais de l'état de Cursor.
        fixture = materialize_fixture(case, external_root / "verification_source")
        source = Path(artifact_path or answer_path).resolve()
        if not source.is_file():
            raise BenchmarkError("external submission is not a file")
        copied = external_root / (
            "submission.patch" if artifact_path else "submission.json"
        )
        if copied.exists():
            raise BenchmarkError("external submission already exists")
        shutil.copyfile(source, copied)
        output = SystemOutput(
            "completed",
            patch_path=str(copied) if artifact_path else None,
            final_output=copied.read_text() if answer_path else None,
            human_intervention=1,
            notes="Original pstack executed externally; submission verified by Potato benchmark",
        )
        verdict = verify_submission(
            case, fixture, output, external_root / "external_verification"
        )
        result = BenchmarkResult(
            result_id=str(uuid4()), system="pstack-original", case_id=case.id,
            category=case.category, repetition=pending["repetition"],
            base_commit=case.base_commit, status="completed",
            run_id=None, artifact_hash=verdict.artifact_hash,
            verified_success=verdict.verified_success,
            verification_results=verdict.verification_results,
            duration_seconds=None, retries=None, human_intervention=1,
            error_category=verdict.error_category, observed_usage="unknown",
            notes=output.notes,
        )
        payload = {**asdict(result), "supersedes_result_id": result_id}
        with self.results_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(redact_sensitive(payload), ensure_ascii=False, sort_keys=True) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        return result

    def invalidate(self, result_id: str, *, reason: str) -> dict[str, Any]:
        """Écarte un résultat de la compilation sans le modifier (registre ajout seul)."""
        if not isinstance(reason, str) or not reason.strip():
            raise BenchmarkError("an invalidation needs a reason")
        if result_id not in {row["result_id"] for row in self._read_results()}:
            raise BenchmarkError(f"unknown result_id: {result_id}")
        path = self.root / "invalidations.jsonl"
        known = set()
        if path.is_file():
            known = {json.loads(line)["result_id"] for line in path.read_text().splitlines() if line.strip()}
        if result_id in known:
            raise BenchmarkError(f"result already invalidated: {result_id}")
        record = {"result_id": result_id, "reason": reason.strip(),
                  "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        return record

    def _read_results(self) -> list[dict[str, Any]]:
        if not self.results_path.is_file():
            return []
        return [
            json.loads(line)
            for line in self.results_path.read_text().splitlines()
            if line.strip()
        ]


def report_summary(results_path: str | Path) -> dict[str, Any]:
    path = Path(results_path)
    rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()] if path.is_file() else []
    superseded = {row.get("supersedes_result_id") for row in rows}
    rows = [row for row in rows if row["result_id"] not in superseded]

    def aggregate(group: list[dict[str, Any]]) -> dict[str, Any]:
        durations = [row["duration_seconds"] for row in group if row["duration_seconds"] is not None]
        return {
            "executions": len(group),
            "verified_success": sum(bool(row["verified_success"]) for row in group),
            "non_auditable": sum(row["status"] == "NON_AUDITABLE" for row in group),
            "auditable_executions": sum(
                row["status"] not in {"NON_AUDITABLE", "EXTERNAL_REQUIRED"}
                for row in group
            ),
            "mean_duration_seconds": round(sum(durations) / len(durations), 6) if durations else None,
            "retries": sum(row["retries"] or 0 for row in group),
            "retries_unknown": sum(row["retries"] is None for row in group),
            "human_interventions": sum(row["human_intervention"] for row in group),
            "infrastructure_errors": sum(row["error_category"] in INFRA_ERRORS for row in group),
            "external_required": sum(row["status"] == "EXTERNAL_REQUIRED" for row in group),
        }

    by_system = {
        system: aggregate([row for row in rows if row["system"] == system])
        for system in sorted({row["system"] for row in rows})
    }
    by_category = {
        category: aggregate([row for row in rows if row["category"] == category])
        for category in sorted({row["category"] for row in rows})
    }
    routed = {
        (row["case_id"], row["repetition"]): row
        for row in rows if row["system"] == "potato"
    }
    solo = {
        (row["case_id"], row["repetition"]): row
        for row in rows if row["system"] == "potato-solo"
    }
    paired = routed.keys() & solo.keys()
    return {
        "total": len(rows),
        "non_auditable": sum(row["status"] == "NON_AUDITABLE" for row in rows),
        "auditable_executions": sum(
            row["status"] not in {"NON_AUDITABLE", "EXTERNAL_REQUIRED"}
            for row in rows
        ),
        "by_system": by_system,
        "by_category": by_category,
        "potato_vs_solo": {
            "same_cases": len({case_id for case_id, _ in paired}),
            "paired_executions": len(paired),
            "potato_verified_success": sum(bool(routed[key]["verified_success"]) for key in paired),
            "solo_verified_success": sum(bool(solo[key]["verified_success"]) for key in paired),
        },
    }


def render_summary(summary: Mapping[str, Any]) -> str:
    lines = [f"BENCHMARK: {summary['total']} executions", "SYSTEMS"]
    for system, data in summary["by_system"].items():
        lines.append(
            f"{system}: verified={data['verified_success']}/{data['executions']} "
            f"auditable={data['auditable_executions']} non_auditable={data['non_auditable']} "
            f"mean={data['mean_duration_seconds']}s retries={data['retries']} "
            f"human={data['human_interventions']} infrastructure_errors={data['infrastructure_errors']}"
        )
    lines.append("CATEGORIES")
    for category, data in summary["by_category"].items():
        lines.append(
            f"{category}: verified={data['verified_success']}/{data['executions']} "
            f"auditable={data['auditable_executions']} non_auditable={data['non_auditable']}"
        )
    comparison = summary["potato_vs_solo"]
    lines.append(
        "POTATO++ vs SOLO: "
        f"same_cases={comparison['same_cases']} "
        f"paired={comparison['paired_executions']} "
        f"verified={comparison['potato_verified_success']}/{comparison['solo_verified_success']}"
    )
    return "\n".join(lines)
