"""Mesures de performance confinées, alternées et comptées. Aucun second exécuteur :

- dans un run (cycles d'amélioration, confirmation finale) : chaque mesure est une
  recette du vérificateur officiel (même confinement, même admission au governor,
  preuve et durée enregistrées). Une reprise relit les mesures déjà enregistrées pour
  la tâche : aucune commande terminée n'est rejouée ni refacturée ;
- hors run (/benchmark, /perf-issue) : `verify.run_confined_measure`, chaque commande
  réservée puis déclarée au governor comme les critères du mode autonome.

Référence et variantes sont mesurées en alternance (R1 V1 R2 V2…), dans des
environnements frais tirés du même commit, après contrôle d'intégrité des fichiers
figés du protocole. L'échauffement est mesuré puis écarté.

Les deux chemins enregistrent la même valeur officielle : la durée prise par Potato
autour du processus confiné (`verify.ExitClock`, protocole TIMING). Une valeur imprimée
par le programme est gardée à part (`self_reported`), jamais dans `samples`.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any, Mapping, Sequence

import performance_protocol as protocol_module
from performance_protocol import IMPOSSIBLE, TAMPERED

MEASURE_PHASE = "measure"


def _empty() -> dict[str, Any]:
    return {"samples": [], "failures": [], "integrity": True,
            "timing": protocol_module.TIMING, "self_reported": []}


def _record(entry: dict[str, Any], index: int, warmup: int,
            reading: tuple[float | None, float | None, str | None]) -> None:
    value, reported, reason = reading
    if index <= warmup:
        entry.setdefault("warmup", []).append(value)
        return
    if reason is None and value is not None:
        entry["samples"].append(value)
        if reported is not None:
            entry["self_reported"].append(reported)
    else:
        entry["failures"].append({"index": index, "reason": reason or "unreadable_output"})


def status_of(entry: Mapping[str, Any]) -> str | None:
    """Statut propre à une série : None si elle est exploitable."""

    if not entry.get("integrity", True):
        return TAMPERED
    if entry.get("failures"):
        return IMPOSSIBLE
    return None


# --- dans un run --------------------------------------------------------------------

def _evidence_output(store: Any, run_id: str, verification_id: str) -> str:
    from models import ArtifactKind

    for artifact in store.list_artifacts(run_id):
        if artifact.kind is ArtifactKind.EVIDENCE and \
                artifact.metadata.get("verification_id") == verification_id:
            try:
                return str(json.loads(Path(artifact.location).read_text(encoding="utf-8"))
                           .get("output") or "")
            except (OSError, ValueError):
                return ""
    return ""


def _value(store: Any, run_id: str, verification: Any, protocol: Mapping[str, Any]
           ) -> tuple[float | None, float | None, str | None]:
    from models import VerificationVerdict

    details = verification.details or {}
    if verification.verdict is not VerificationVerdict.PASSED:
        return None, None, str(details.get("reason") or "command_failed")
    return protocol_module.reading(
        protocol, _evidence_output(store, run_id, verification.id),
        details.get("elapsed_seconds"))


def measure_in_run(executor: Any, store: Any, run: Any, task: Any, attempt: Any, *,
                   subjects: Sequence[tuple[str, Any]], protocol: Mapping[str, Any],
                   expected_hashes: Mapping[str, str], prefix: str) -> dict[str, Any]:
    """{label: {samples, failures, integrity}} ; ``subjects`` : (étiquette, artefact ou
    None pour la base). Les identifiants de recette `prefix:label:k` rendent chaque
    mesure unique dans la tâche : après un crash, seules les manquantes s'exécutent."""

    from models import VerificationKind
    from verify import OfficialVerifier, create_candidate_environment
    from workspace import destroy_writer_clone

    verifier = OfficialVerifier(
        store, executor.runtime_root,
        command_admission=getattr(executor.runner_backend, "command_admission", None))
    recorded = {str(item.details.get("recipe_id")): item
                for item in store.list_verifications(run.id)
                if item.task_id == task.id and item.kind is VerificationKind.COMMAND
                and item.details.get("phase") == MEASURE_PHASE}
    results = {label: _empty() for label, _ in subjects}
    warmup = int(protocol["warmup"])
    total = warmup + int(protocol["repetitions"])

    def fresh(label: str, artifact: Any) -> Any:
        return create_candidate_environment(
            source_repo=run.spec["repository_path"], base_commit=run.spec["base_commit"],
            artifact=artifact, runtime_root=verifier.workspace_root, run_id=run.id,
            label=f"measure-{label}", protected_paths=run.spec.get("protected_paths", []))[0]

    # Un environnement neuf par mesure : rien de ce qu'une exécution écrit (cache,
    # fichier figé modifié puis remis) ne survit jusqu'à la suivante. Les fichiers
    # figés sont contrôlés avant et après chaque exécution.
    for index in range(1, total + 1):
        for label, artifact in subjects:
            identifier = f"{prefix}:{label}:{index}"
            verification = recorded.get(identifier)
            if verification is None:
                workspace = fresh(label, artifact)
                try:
                    if protocol_module.tree_hashes(workspace.path, protocol) \
                            != dict(expected_hashes):
                        results[label]["integrity"] = False
                        return results
                    outcome = verifier._run_recipes(
                        run.id, task.id, attempt.id, workspace.path, MEASURE_PHASE,
                        [protocol_module.measure_recipe(protocol, identifier)],
                        artifact=artifact, base_commit=run.spec["base_commit"],
                        project=run.spec["repository_path"])
                    verification = outcome.verifications[0]
                    intact = protocol_module.tree_hashes(workspace.path, protocol) \
                        == dict(expected_hashes)
                finally:
                    if workspace.path.exists():
                        destroy_writer_clone(workspace)
                if not intact:
                    results[label]["integrity"] = False
                    return results
            _record(results[label], index, warmup,
                    _value(store, run.id, verification, protocol))
    return results


# --- hors run (/benchmark, /perf-issue) ---------------------------------------------

def _reserve(governor: Any, root_id: str, label: str) -> Any:
    from governor import BudgetRefused

    candidate = {"profile_id": "local-command", "access_binding_id": "local-process"}
    if not governor.can_fund(candidate, root_run_id=root_id):
        raise BudgetRefused("measurement command cannot be funded")
    return governor.reserve(
        candidate, root_run_id=root_id, run_id=root_id, store_path="",
        anchor_kind="adhoc", anchor_id=f"measure:{label}:{uuid.uuid4()}",
        phase=MEASURE_PHASE, role="verifier", execution_class="command",
        expected_contribution=label)


def measure_outside(runtime_root: Path, root_id: str, workspace: Path, *,
                    subjects: Sequence[tuple[str, str]], protocol: Mapping[str, Any],
                    expected_hashes: Mapping[str, str],
                    correctness: Sequence[Mapping[str, Any]] = ()) -> dict[str, Any]:
    """Mesure confinée de commits existants : ``subjects`` = (étiquette, commit).

    Chaque commande (mesure ou contrôle fonctionnel) est réservée sur le budget
    ``root_id`` avant de partir (BudgetRefused sinon), puis déclarée lancée."""

    from governor import ResourceGovernor
    from verify import run_confined_measure
    from workspace import create_readonly_snapshot, destroy_readonly_snapshot

    governor = ResourceGovernor(runtime_root)
    potato_root = Path(runtime_root) / "performance-snapshots"
    results = {label: {**_empty(), "commit": commit, "correctness": {}}
               for label, commit in subjects}
    snapshots: dict[str, Path] = {}
    warmup = int(protocol["warmup"])
    total = warmup + int(protocol["repetitions"])

    def run(label: str, command: Sequence[str], timeout: float) -> dict[str, Any]:
        reservation = _reserve(governor, root_id, label)
        try:
            # Runtimes du projet mesuré (le dépôt source, jamais l'instantané).
            return run_confined_measure(
                command, snapshots[label], protected=[Path(runtime_root)],
                timeout_seconds=timeout, project=workspace,
                on_started=lambda pid: governor.process_started(reservation.id, pid))
        finally:
            governor.settle(reservation.id)

    def snapshot(label: str, commit: str) -> Path:
        snapshots[label] = create_readonly_snapshot(
            workspace, potato_root, execution_id=f"perf-{uuid.uuid4().hex[:12]}",
            source_commit=commit)
        return snapshots[label]

    def drop(label: str) -> None:
        path = snapshots.pop(label, None)
        if path is not None:
            destroy_readonly_snapshot(path, potato_root)

    try:
        # Un instantané neuf par exécution, fichiers figés contrôlés avant et après.
        for index in range(1, total + 1):
            for label, commit in subjects:
                if protocol_module.tree_hashes(snapshot(label, commit), protocol) \
                        != dict(expected_hashes):
                    results[label]["integrity"] = False
                    return results
                outcome = run(label, protocol["command"], float(protocol["timeout_seconds"]))
                intact = protocol_module.tree_hashes(snapshots[label], protocol) \
                    == dict(expected_hashes)
                drop(label)
                if not intact:
                    results[label]["integrity"] = False
                    return results
                reason = outcome["problem"] or (None if outcome["exit_code"] == 0
                                                else "command_failed")
                _record(results[label], index, warmup,
                        (None, None, reason) if reason else
                        protocol_module.reading(protocol, outcome["output"],
                                                outcome["elapsed_seconds"]))
        for label, commit in subjects:
            for recipe in correctness:
                snapshot(label, commit)
                outcome = run(label, recipe["command"],
                              float(recipe.get("timeout_seconds", protocol["timeout_seconds"])))
                drop(label)
                results[label]["correctness"][recipe["id"]] = (
                    "environment" if outcome["problem"] else
                    "passed" if outcome["exit_code"] == 0 else "failed")
    finally:
        for label in list(snapshots):
            drop(label)
    return results


def correctness_status(entry: Mapping[str, Any]) -> str | None:
    """INCORRECT si un contrôle fonctionnel échoue ; IMPOSSIBLE si l'environnement manque."""

    verdicts = dict(entry.get("correctness") or {})
    if any(value == "failed" for value in verdicts.values()):
        return protocol_module.INCORRECT
    if any(value == "environment" for value in verdicts.values()):
        return IMPOSSIBLE
    return None
