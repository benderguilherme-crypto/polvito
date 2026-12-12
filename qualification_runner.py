"""Exécution d'un cas de qualification, et ses preuves.

Chaque cas tourne dans un workspace jetable, avec la commande exacte du run
(`runner._build_command`) sur le chemin dédié, en lecture seule. L'ordre est
fixe : réservation admise → revendication validée → lancement → processus
enregistré → clôture. Une issue inconnue (délai dépassé, panne) reste
comptée ; seule une réservation jamais revendiquée est rendue.

Trois informations distinctes sur le modèle, à CHAQUE appel :
- le modèle demandé ;
- l'écho du client (`client_header`) : informatif seulement. Un écho
  différent du modèle demandé est un échec ; un écho conforme ne prouve rien ;
- la déclaration du fournisseur (en-tête `openai-model` des réponses
  d'inférence, lue dans les journaux du client, voir `served_confirmation`).
  Décision de l'opérateur : elle est FACULTATIVE. Absente, le cas est évalué
  normalement et l'identité reste « non confirmée » ; contradictoire ou
  incompatible, refus (`mismatch`) ; tronquée, illisible ou de provenance
  indémontrable, le cas est « invérifiable » (jamais une absence tolérée).
  La preuve garde seulement sa source, son état et le nombre de réponses.
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

import runner
from durability import sync_canonical_file
from model_probe import PROBE_PROMPT, served_matches
from qualification_cases import Case, snapshot
from redaction import redact_sensitive

# Pannes qui ne disent rien du modèle : relance possible (une seule, comptée).
INFRA_ERRORS = frozenset({"timeout", "provider_unavailable", "rate_limited",
                          "internal_error", "network_error"})
STOP_ERRORS = frozenset({"authentication", "permission_denied", "sandbox_violation"})
EXCERPT = 600


@dataclass(frozen=True)
class Launch:
    returncode: int | None
    stdout: str
    stderr: str
    timed_out: bool


def launch_process(command, *, env, cwd, input_text, timeout,
                   on_start: Callable[[int], None]) -> Launch:
    """Lancement dans son propre groupe : un délai dépassé tue tout le groupe."""
    process = subprocess.Popen(command, env=env, cwd=cwd, stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                               start_new_session=True)
    on_start(process.pid)
    try:
        stdout, stderr = process.communicate(input_text, timeout=timeout)
        return Launch(process.returncode, stdout or "", stderr or "", False)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        stdout, stderr = process.communicate()
        return Launch(None, stdout or "", stderr or "", True)


@dataclass
class CaseOutcome:
    name: str
    capability: str
    kind: str  # passed | failed | infra | doubt | unverifiable | mismatch | stop
    detail: str
    technical_status: str
    error_code: str | None
    requested_model: str
    client_header_models: list[str]
    provider_confirmed_models: list[str]
    served_model_source: str  # provider | client_header | none
    answer_passed: bool | None
    workspace_unchanged: bool
    answer_sha256: str
    answer_excerpt: str
    reservation_id: str
    retry: bool
    remediation: str | None = None
    served_confirmation: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def probe_case() -> Case:
    return Case("probe", {}, PROBE_PROMPT,
                lambda text: ("OK" in text, "réponse reçue" if "OK" in text else "réponse inattendue"))


def run_case(profile: Mapping[str, Any], capability: str, case: Case, *,
             hold_id: str, claim: Callable[[str], str],
             started: Callable[[str, int], None], settle: Callable[..., str],
             launcher: Callable[..., Launch] = launch_process, timeout: int,
             retry: bool = False) -> CaseOutcome:
    """``claim(hold_id)`` revendique la provision et renvoie la réservation ;
    un refus (QualificationRefused) remonte à l'appelant sans aucun lancement."""
    requested = str(profile["model"])
    with tempfile.TemporaryDirectory(prefix="potato-qual-") as directory:
        workspace = Path(os.path.realpath(directory)) / "ws"
        workspace.mkdir()
        for relative, content in case.files.items():
            target = workspace / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        before = snapshot(workspace)
        context = runner.ExecutionContext(
            workspace=workspace, permissions=frozenset({"read_workspace"}),
            log_dir=Path(directory) / "logs")
        command, env, via_stdin = runner._build_command(
            runner.RunnerInvocation(dict(profile), case.prompt), context)
        if not via_stdin or any(item in ("-s", "--sandbox") for item in command):
            raise RuntimeError("qualification command must not choose a sandbox")
        if "-m" not in command or command[command.index("-m") + 1] != requested:
            raise RuntimeError("qualification command must request the candidate model")
        reservation_id = claim(hold_id)
        common = dict(case=case, capability=capability, requested=requested,
                      reservation_id=reservation_id, retry=retry)
        try:
            launch = launcher(command, env=env, cwd=str(workspace), input_text=case.prompt,
                              timeout=timeout,
                              on_start=lambda pid: started(reservation_id, pid))
        except FileNotFoundError:
            settle(reservation_id, outcome_known=False)
            return _outcome(**common, kind="infra", detail="client introuvable",
                            status="failed", code="provider_unavailable", unchanged=True)
        unchanged = snapshot(workspace) == before
    settle(reservation_id, outcome_known=not launch.timed_out)
    if launch.timed_out:
        return _outcome(**common, kind="infra", detail=f"aucune réponse en {timeout} s",
                        status="failed", code="timeout", unchanged=unchanged)
    # Sortie brute : lue par `normalize_output`, jamais conservée telle quelle.
    result = runner.normalize_output(
        adapter=str(profile["adapter"]), auth_ref=profile.get("auth_ref"),
        exit_code=launch.returncode, stdout=launch.stdout, stderr=launch.stderr)
    text = result.final_output or ""
    header = [str(item) for item in result.metadata.get("client_header_models") or ()][:8]
    confirmed = [str(item) for item in result.metadata.get("provider_confirmed_models") or ()][:8]
    confirmation = result.metadata.get("served_confirmation")
    served = dict(header=header, confirmed=confirmed, unchanged=unchanged, text=text,
                  status=result.technical_status, confirmation=confirmation)
    if result.technical_status != "completed":
        code = result.error_code or "unknown"
        kind = "stop" if code in STOP_ERRORS else "infra" if code in INFRA_ERRORS else "doubt"
        return _outcome(**common, **served, kind=kind, detail=f"échec technique {code}",
                        code=code, remediation=result.metadata.get("remediation"))
    declared = [str(item) for item in result.metadata.get("provider_declared_models") or ()][:8]
    if len(set(declared)) > 1:
        # Valeurs distinctes : contradiction, refusée avant toute comparaison tolérante.
        return _outcome(**{**common, **served, "confirmed": declared}, kind="mismatch",
                        detail=f"modèles déclarés contradictoires ({', '.join(declared)})")
    if declared and not served_matches(requested, declared[0]):
        # Une déclaration fiable incompatible l'emporte sur une réponse sans en-tête.
        return _outcome(**{**common, **served, "confirmed": declared}, kind="mismatch",
                        detail=f"modèle déclaré différent ({declared[0]})")
    if any(not served_matches(requested, item) for item in header):
        # Un écho contraire au modèle demandé suffit à refuser ; l'inverse non.
        return _outcome(**common, **served, kind="mismatch",
                        detail=f"le client indique un autre modèle ({', '.join(header)})")
    if confirmed and not all(served_matches(requested, item) for item in confirmed):
        return _outcome(**common, **served, kind="mismatch",
                        detail=f"modèle confirmé différent ({', '.join(confirmed)})")
    passed, detail = case.evaluate(text)
    if not unchanged:
        passed, detail = False, "workspace modifié"
    state = (confirmation or {}).get("status")
    if state in ("unreadable", "unproven"):
        return _outcome(**common, **served, kind="unverifiable", answer_passed=passed,
                        detail=f"lecture du modèle servi invalide ({state})")
    if not confirmed:
        # Déclaration absente : tolérée, jamais présentée comme une confirmation.
        detail = f"{detail} — modèle demandé : {requested} ; identité fournisseur non confirmée"
    return _outcome(**common, **served, kind="passed" if passed else "failed",
                    detail=detail, answer_passed=passed)


def _outcome(*, case, capability, requested, reservation_id, retry, kind, detail, status,
             code=None, header=(), confirmed=(), unchanged=True, text="",
             answer_passed=None, remediation=None, confirmation=None) -> CaseOutcome:
    source = "provider" if confirmed else "client_header" if header else "none"
    return CaseOutcome(case.name, capability, kind, detail, status, code, requested,
                       list(header), list(confirmed), source, answer_passed, unchanged,
                       hashlib.sha256(text.encode("utf-8")).hexdigest(),
                       redact_sensitive(text)[:EXCERPT], reservation_id, retry, remediation,
                       confirmation)


def capability_result(outcomes: list[CaseOutcome]) -> tuple[str, str | None]:
    """Un échec du modèle l'emporte ; sinon un doute rend « non concluant ».

    Seul le dernier essai de chaque cas compte (une relance réussie remplace la
    panne qu'elle relance) ; tous les essais restent dans la preuve.
    """
    final: dict[str, CaseOutcome] = {}
    for item in outcomes:
        final[item.name] = item
    outcomes = list(final.values())
    if any(item.kind in ("failed", "mismatch") for item in outcomes):
        failed = next(item for item in outcomes if item.kind in ("failed", "mismatch"))
        return "failed", f"{failed.name} : {failed.detail}"
    if not outcomes or any(item.kind != "passed" for item in outcomes):
        doubt = next((item for item in outcomes if item.kind != "passed"), None)
        return "inconclusive", (f"{doubt.name} : {doubt.detail}" if doubt else "non testée")
    return "passed", None


def write_evidence(directory: Path, name: str, payload: Mapping[str, Any]) -> tuple[str, str]:
    """Écriture atomique et durable ; renvoie (chemin, sha256 du contenu)."""
    directory.mkdir(parents=True, exist_ok=True)
    encoded = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
               ).encode("utf-8")
    target = directory / f"{name}.json"
    with tempfile.NamedTemporaryFile("wb", dir=directory, prefix=f".{name}.",
                                     delete=False) as stream:
        stream.write(encoded)
        stream.flush()
        os.fsync(stream.fileno())
        temporary = stream.name
    os.replace(temporary, target)
    sync_canonical_file(target)
    return str(target), hashlib.sha256(encoded).hexdigest()
