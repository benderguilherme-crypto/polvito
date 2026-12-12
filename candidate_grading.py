"""Notation hors ligne des correctifs des candidats Arena (`potato outcomes grade-candidates`).

Après le run, sans aucun agent ni appel de modèle. Pour chaque candidat comparé :

1. rapport relu avec son empreinte (un fichier changé n'est jamais noté) ;
2. correctif contrôlé statiquement (`candidate_patches.patch_problems`) et comparé à ce
   que le juge a reçu (un correctif masqué par l'anonymisation n'est pas celui jugé) ;
3. clone jetable du dépôt du run à son commit de base, jamais le dépôt actif ;
4. chemins revérifiés dans le clone (aucun lien symbolique sur le trajet, rien hors du
   clone), `git apply --check` puis application, changements relus après coup ;
5. sonde seule copiée hors des dossiers personnels et exécutée sous le confinement des
   recettes officielles (Seatbelt : pas de réseau, aucune lecture de /Users hors du
   clone, écriture limitée au clone), avec un délai borné ;
6. décision prise ici, hors du bac à sable, en comparant ses observations aux valeurs
   attendues.

Frontière de confiance. Le code candidat est non fiable et s'exécute dans le même
processus que tout ce qui l'importe : rien de ce que ce processus imprime ou renvoie
(code de sortie, marqueur, jeton) ne peut attester une réussite. L'oracle est donc
coupé en deux :
- la SONDE (`--probe`), non fiable : elle ne connaît que les entrées des cas, appelle le
  code candidat sous confinement et n'imprime que ses OBSERVATIONS (un objet JSON, une
  clé par cas) ;
- les VALEURS ATTENDUES (`--expected`), de confiance : lues par ce processus seulement,
  dans un fichier que le bac à sable ne peut pas lire (vérifié avant toute notation par
  une lecture confinée qui doit échouer), jamais copiées ni transmises.
PASS = observations complètes, toutes égales aux valeurs attendues, et code de sortie 0 ;
FAIL = observations complètes avec au moins un écart ; tout le reste (sortie précoce,
crash sans observations, délai, sortie illisible ou incomplète) est NOT_EVALUABLE.
Limite explicite : un candidat qui produit des observations exactes pour tous les cas
est jugé correct sur cette grille, quel que soit le moyen ; la grille ne prouve rien
au-delà de ses cas.

Correctif absent, dangereux, non applicable ou masqué : NOT_EVALUABLE, jamais une
défaite inventée. Le résultat est un fichier `potato.independent_grade.v1` qui porte, par
candidat, le motif, l'empreinte du correctif et l'identité du modèle ; son enregistrement
(`--apply`) passe par `graded_outcomes.record_grade`, qui note les candidats et le juge.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

import candidate_patches
from arena_outcomes import arena_judges
from graded_outcomes import GRADE_SCHEMA
from multi_agent import blind_candidate_content
from outcomes import _RunEvidence

GRADES_DIR = "candidate-grades"
SANDBOX_PYTHON = ("python3", "-I", "-B")
DEFAULT_TIMEOUT_SECONDS = 300


class CandidateGradingError(ValueError):
    """Notation impossible à poser sûrement (rien n'est écrit)."""


class SimpleClone:
    def __init__(self, path: Path):
        self.path = path


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def grid_digest(probe: Path, expected: Path) -> str:
    """Empreinte de la grille : la sonde et les valeurs attendues, octet pour octet."""
    digest = hashlib.sha256(b"potato-candidate-grid-v2\0")
    for path in (probe, expected):
        digest.update(Path(path).read_bytes() + b"\0")
    return digest.hexdigest()


def _load_expected(path: Path) -> dict[str, Any]:
    try:
        expected = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise CandidateGradingError(f"expected values unreadable: {error}") from error
    if not isinstance(expected, dict) or not expected or not all(
            isinstance(key, str) and key for key in expected):
        raise CandidateGradingError("expected values: a non-empty JSON object per case id")
    return expected


def _sealed_from_sandbox(path: Path) -> bool:
    """Le fichier des valeurs attendues est-il illisible depuis le confinement ?"""
    from verify import run_confined_measure

    with tempfile.TemporaryDirectory(prefix="potato-expected-check-") as directory:
        measured = run_confined_measure(
            [*SANDBOX_PYTHON, "-c", f"open({str(path)!r}, 'rb').read(1)"], Path(directory),
            protected=[], timeout_seconds=60, capture=True)
    return measured["problem"] is None and measured["exit_code"] not in (0, None)


def _canonical(value: Any) -> str:
    """Forme JSON canonique : booléen, entier, flottant et texte restent distincts."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                      allow_nan=True)


def judge_observations(output: str, exit_code: int | None,
                       expected: Mapping[str, Any]) -> tuple[str, str | None]:
    """Décision de confiance : seule la comparaison aux valeurs attendues décide."""
    last = next((line.strip() for line in reversed(output.splitlines()) if line.strip()), "")
    try:
        observed = json.loads(last)
    except ValueError:
        return "NOT_EVALUABLE", "observations_unreadable"
    if not isinstance(observed, dict):
        return "NOT_EVALUABLE", "observations_unreadable"
    missing = [key for key in expected if key not in observed]
    if missing:
        return "NOT_EVALUABLE", "observations_incomplete"
    if any(_canonical(observed[key]) != _canonical(value) for key, value in expected.items()):
        # Comparaison stricte, types compris : en Python True == 1 == 1.0 ; ici non.
        return "FAIL", None
    if exit_code != 0:
        return "NOT_EVALUABLE", "exit_status_unproven"
    return "PASS", None


def _candidates(evidence: Any) -> list[Any]:
    judged = [artifact_id for judge in arena_judges(evidence)
              for artifact_id in (judge.metadata.get("blind_mapping") or {}).values()]
    found = [evidence.artifacts[item] for item in dict.fromkeys(judged)
             if item in evidence.artifacts]
    return found or sorted(
        (item for item in evidence.artifacts.values()
         if item.metadata.get("multi_agent_role") == "arena_candidate"),
        key=lambda item: item.id)


def _identity_tokens(candidates: Sequence[Any]) -> list[str]:
    tokens = set()
    for item in candidates:
        for value in (item.metadata.get("profile_id"), item.metadata.get("model"),
                      *(item.metadata.get("observed_models") or ())):
            if isinstance(value, str) and value and value != "cli-default":
                tokens.add(value)
    return sorted(tokens)


def _inside(root: Path, relative: str) -> bool:
    """Le trajet de `relative` dans `root` ne traverse aucun lien et reste dans `root`."""
    current = root
    for part in relative.split("/"):
        current = current / part
        if current.is_symlink():
            return False
    return root.resolve() in (current.resolve(strict=False), *current.resolve(strict=False).parents)


def _changed(clone: Path) -> list[str]:
    done = subprocess.run(["git", "-C", str(clone), "status", "--porcelain", "-z",
                           "--untracked-files=all"], capture_output=True, check=True)
    entries = [item for item in done.stdout.decode(errors="replace").split("\0") if item]
    return sorted({entry[3:] for entry in entries})


def _disposable_clone(source: str, base_commit: str, target: Path) -> Path:
    """Clone jetable au commit de base, construit depuis les seuls commits du dépôt.

    Après la livraison, le dépôt du run porte le code livré, non commité : il n'est ni
    lu ni modifié ; seul l'objet du commit de base est extrait, puis vérifié.
    """
    subprocess.run(["git", "clone", "--quiet", "--no-local", "--no-hardlinks", "--no-checkout",
                    str(source), str(target)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(target), "checkout", "--quiet", "--detach", base_commit],
                   check=True, capture_output=True)
    head = subprocess.run(["git", "-C", str(target), "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()
    if head != base_commit or _changed(target):
        raise CandidateGradingError("disposable clone is not the run base")
    return target


def _evaluate(artifact: Any, *, spec: dict[str, Any], tokens: Sequence[str],
              protected: Sequence[str], probe: Path, expected: Mapping[str, Any],
              timeout: float, scratch: Path, index: int) -> dict[str, Any]:
    from verify import run_confined_measure

    meta = artifact.metadata
    row: dict[str, Any] = {
        "artifact_id": artifact.id, "artifact_sha256": meta.get("sha256"),
        "grade": "NOT_EVALUABLE", "reason": None, "patch_sha256": None,
        "profile_id": meta.get("profile_id"), "model_requested": meta.get("model"),
        "model_served": list(meta.get("observed_models") or []),
        "served_identity": meta.get("served_identity"),
    }

    def unevaluable(reason: str) -> dict[str, Any]:
        return {**row, "reason": reason}

    try:
        raw = Path(artifact.location).read_bytes()
    except OSError:
        return unevaluable("report_unreadable")
    if _sha(raw) != meta.get("sha256"):
        return unevaluable("report_integrity")
    try:
        content = json.loads(raw)
    except ValueError:
        return unevaluable("report_unreadable")
    result = content.get("result") if isinstance(content, dict) else None
    patch = result.get(candidate_patches.CONTRACT_FIELD) if isinstance(result, dict) else None
    if isinstance(patch, str):
        row["patch_sha256"] = _sha(patch.encode())
    problems = candidate_patches.patch_problems(
        patch, protected=protected, scope=spec.get("change_scope") or ("**",))
    if problems:
        return unevaluable(",".join(problems))
    seen = blind_candidate_content(content, tokens)
    if not isinstance(seen, dict) or seen.get(candidate_patches.CONTRACT_FIELD) != patch:
        # Le juge a reçu une version masquée : ce n'est pas le correctif qu'il a jugé.
        return unevaluable("patch_masked_for_the_judge")
    clone = None
    oracle_dir = Path(tempfile.mkdtemp(prefix="potato-oracle-"))
    try:
        try:
            clone = SimpleClone(_disposable_clone(spec["repository_path"], spec["base_commit"],
                                                  scratch / f"grade-{index}"))
        except (subprocess.CalledProcessError, CandidateGradingError, OSError) as error:
            return unevaluable(f"grading_environment:{type(error).__name__}")
        paths = candidate_patches.patch_paths(patch)
        if not all(_inside(clone.path, path) for path in paths):
            return unevaluable("path_escapes_clone")
        check = subprocess.run(["git", "-C", str(clone.path), "apply", "--check", "-"],
                               input=patch.encode(), capture_output=True)
        if check.returncode != 0:
            return unevaluable("patch_not_applicable")
        applied = subprocess.run(["git", "-C", str(clone.path), "apply", "-"],
                                 input=patch.encode(), capture_output=True)
        if applied.returncode != 0:
            return unevaluable("patch_not_applicable")
        changed = _changed(clone.path)
        if not changed or set(changed) - set(paths) or any(
                (clone.path / item).is_symlink() for item in changed):
            return unevaluable("unexpected_changes")
        # Seule la sonde (entrées des cas, aucune valeur attendue) entre dans le bac à sable.
        copied = oracle_dir / "probe.py"
        shutil.copy2(probe, copied)
        # Runtimes du dépôt source du run (jamais du clone noté).
        measured = run_confined_measure([*SANDBOX_PYTHON, str(copied), str(clone.path)],
                                        clone.path, protected=[], timeout_seconds=timeout,
                                        capture=True, project=spec["repository_path"])
        facts = {"oracle_exit_code": measured["exit_code"],
                 "oracle_seconds": measured["elapsed_seconds"], "changed_files": changed}
        if measured["problem"] is not None:
            return {**unevaluable(f"oracle_{measured['problem']}"), **facts}
        grade, reason = judge_observations(measured["output"], measured["exit_code"], expected)
        return {**row, **facts, "grade": grade, "reason": reason}
    finally:
        shutil.rmtree(oracle_dir, ignore_errors=True)
        if clone is not None and clone.path.exists():
            shutil.rmtree(clone.path, ignore_errors=True)


def grade_candidates(runtime_root: str | Path, run_id: str, *,
                     probe: str | Path, expected: str | Path, grid_id: str,
                     protected: Sequence[str] = (),
                     timeout: float = DEFAULT_TIMEOUT_SECONDS,
                     now: datetime | None = None) -> dict[str, Any]:
    """Note chaque candidat comparé du run et écrit le fichier de notes (jamais appliqué)."""
    from store import SQLiteStore

    root = Path(runtime_root).resolve()
    probe, expected_path = Path(probe).resolve(), Path(expected).resolve()
    if not probe.is_file() or not expected_path.is_file() or probe == expected_path:
        raise CandidateGradingError("a probe file and a separate expected-values file are required")
    expected_values = _load_expected(expected_path)
    if not _sealed_from_sandbox(expected_path):
        raise CandidateGradingError(
            "the expected values are readable from the sandbox: keep them outside it "
            "(for example under the home folder) and never next to the probe")
    if not grid_id.strip():
        raise CandidateGradingError("grid id required")
    database = root / "runtime.db"
    if not database.is_file():
        raise CandidateGradingError(f"runtime database not found: {database}")
    with SQLiteStore(database, initialize=False) as store:
        evidence = _RunEvidence(store, run_id)
        spec = dict(evidence.run.spec)
        if not spec.get("repository_path") or not spec.get("base_commit"):
            raise CandidateGradingError("run without repository or base commit")
        candidates = _candidates(evidence)
        if not candidates:
            raise CandidateGradingError("no Arena candidate in this run")
        tokens = _identity_tokens(candidates)
        with tempfile.TemporaryDirectory(prefix="potato-grade-candidates-") as scratch:
            rows = [_evaluate(item, spec=spec, tokens=tokens, protected=protected,
                              probe=probe, expected=expected_values,
                              timeout=timeout, scratch=Path(scratch), index=index)
                    for index, item in enumerate(candidates, 1)]
    payload = {
        "schema": GRADE_SCHEMA, "grid_id": grid_id,
        "grid_sha256": grid_digest(probe, expected_path), "grader": "deterministic",
        "artifacts": rows,
        "evidence": "candidate patches applied one by one to disposable clones of the run "
                    "base; untrusted probe run under the official confinement; observations "
                    "compared by Potato to expected values the sandbox cannot read",
    }
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%S%fZ")
    target = root / GRADES_DIR / f"{run_id}-{stamp}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=1, sort_keys=True)
                         + "\n", encoding="utf-8")
    os.replace(temporary, target)
    return {"grade_file": str(target), "grade": payload}
