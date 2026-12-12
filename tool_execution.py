"""Exécution d'un plan d'outils (tool_actions) : mêmes garde-fous que /setup --usage.

Chaque commande — sonde comprise — est admise par le governor (classe « command », jamais
un appel de modèle) et lancée par ``verify.run_confined_measure`` : Seatbelt, réseau coupé,
environnement minimal, écriture limitée à une copie jetable du commit. Le projet de
l'utilisateur n'est jamais touché ; les fichiers produits sont copiés dans
``<runtime>/tool-runs/<plan>/outputs`` et la preuve (``record.json``) est écrite avant le
nettoyage.

Au moment d'exécuter, tout est revérifié : même commit, même exécutable (chemin réel),
commande identique à celle que l'action de confiance produit — sinon refus. Une étape
n'est « passée » que si Potato lit lui-même son fichier produit ; le résultat final n'est
« vérifié » que si Potato y retrouve ce que la demande attend. Une reprise réutilise les
étapes déjà vérifiées PAR CE PROCESSUS (empreintes en mémoire) ; après un redémarrage, les
preuves restent lisibles mais les étapes sont relancées : un fichier du dossier de preuves
ne vaut jamais vérification.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

OUTPUT_TAIL = 800
TIMEOUT = 120
# Empreintes des fichiers produits ET vérifiés par CE processus : le dossier de preuves est
# modifiable (un résultat « vérifié » s'y plante) ; seule cette mémoire autorise une reprise.
_PRODUCED: dict[tuple[str, str], str] = {}


def _digest(path: Path) -> str:
    import hashlib

    return hashlib.sha256(path.read_bytes()).hexdigest()


def _governed(runtime_root: Path, workspace: Path, command: list[str], *, purpose: str,
              runner: Callable[..., dict[str, Any]] | None, root_id: str) -> dict[str, Any]:
    from governor import BudgetRefused, ResourceGovernor
    from redaction import redact_sensitive
    from verify import run_confined_measure

    governor = ResourceGovernor(runtime_root)
    candidate = {"profile_id": "local-command", "access_binding_id": "local-process"}
    try:
        if not governor.can_fund(candidate, root_run_id=root_id):
            raise BudgetRefused("tool step cannot be funded")
        reservation = governor.reserve(
            candidate, root_run_id=root_id, run_id=root_id, store_path="", anchor_kind="adhoc",
            anchor_id=f"{purpose}:{uuid.uuid4()}", phase=purpose, role="verifier",
            execution_class="command", expected_contribution=purpose)
    except BudgetRefused as error:
        return {"exit_code": None, "problem": f"budget : {error}", "output": ""}
    try:
        outcome = (runner or run_confined_measure)(
            command, workspace, protected=[runtime_root], timeout_seconds=float(TIMEOUT),
            on_started=lambda pid: governor.process_started(reservation.id, pid))
    finally:
        governor.settle(reservation.id)
    outcome = dict(outcome)
    outcome["output"] = str(redact_sensitive(outcome.get("output") or ""))
    return outcome


def _admit(runtime_root: Path, root_id: str, limit: int) -> None:
    import potato

    potato._admitted_runner(runtime_root).admit_run(root_id, [], invocation_limit=limit)


def probe(runtime_root: str | Path, tool: str, path: str, arguments: list[str], *,
          runner: Callable[..., dict[str, Any]] | None = None) -> dict[str, Any]:
    """L'outil répond-il vraiment ? Sonde confinée dans un dossier vide."""

    runtime_root = Path(runtime_root)
    root_id = f"tool-probe:{uuid.uuid4()}"
    _admit(runtime_root, root_id, 1)
    runtime_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=runtime_root, prefix="tool-probe-") as empty:
        outcome = _governed(runtime_root, Path(empty), [path, *arguments], purpose="tool-probe",
                            runner=runner, root_id=root_id)
    output = outcome.get("output") or ""
    if outcome.get("problem") or outcome.get("exit_code") != 0:
        return {"available": False, "reason": f"sonde refusée ou en échec "
                f"({outcome.get('problem') or 'code ' + str(outcome.get('exit_code'))})",
                "output": output}
    return {"available": True, "version": output.splitlines()[0][:80] if output else None,
            "output": output, "reason": ""}


def _check_unchanged(plan: Mapping[str, Any], workspace: Path,
                     which: Callable[[str], str | None]) -> None:
    from tool_actions import (ExecutionRefused, _git, _safe_relative, load_actions, plan_id,
                              render_command)

    if not plan.get("executable"):
        reasons = list(plan.get("blocked") or []) + [
            item["reason"] for item in plan.get("sensitive") or []]
        raise ExecutionRefused("plan non exécutable : " + ("; ".join(reasons)
                                                            or "aucune étape"))
    if plan_id(plan) != plan.get("plan_id"):
        raise ExecutionRefused("le plan a été modifié depuis sa préparation")
    if _git(workspace, "rev-parse", "HEAD").strip() != plan["head"]:
        raise ExecutionRefused("le projet a changé de commit depuis le plan : refais le plan")
    loaded, languages = load_actions()
    actions = {item["id"]: item for item in loaded}
    for step in plan["steps"]:
        action = actions.get(step["action"])
        if action is None or which(step["tool"]) != step["path"]:
            raise ExecutionRefused(f"{step['tool']} n'est plus l'exécutable vérifié "
                                   f"({step['path']}) : rien n'est lancé")
        names = dict(step.get("names") or {})
        unsafe = [value for key, value in names.items() if key != "lang"
                  and value and _safe_relative(value) is None]
        if unsafe or names.get("lang") not in languages or names.get("output") != step["output"]:
            raise ExecutionRefused(f"arguments de l'étape {step['tool']} refusés")
        if render_command(action, names) != step["command"] or step["command"][0] != step["tool"]:
            raise ExecutionRefused(f"commande de l'étape {step['tool']} différente de celle de "
                                   "son action de confiance")


def _produced(path: Path, kind: str) -> tuple[bool, str]:
    """Potato lit lui-même le fichier produit (jamais la parole de l'outil)."""

    if not path.is_file() or path.stat().st_size == 0:
        return False, "fichier attendu absent ou vide"
    if kind == "sqlite":
        try:
            with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as connection:
                rows = connection.execute("SELECT count(*) FROM documents").fetchone()[0]
        except sqlite3.Error as error:
            return False, f"base illisible ({error})"
        return rows > 0, f"{rows} ligne(s) dans la table documents"
    return True, f"{path.stat().st_size} octets"


def _final_check(path: Path, kind: str, expected: str | None) -> dict[str, Any]:
    """Trois niveaux, jamais confondus : exécuté (vu ailleurs), critère de la mission,
    complet et exact — ce dernier n'est jamais affirmé sans référence pour comparer."""

    if kind == "sqlite":
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as connection:
            texts = [(row[0] or b"").decode("utf-8", errors="replace") if isinstance(row[0], bytes)
                     else row[0] or "" for row in connection.execute("SELECT texte FROM documents")]
        content = "\n".join(texts)
    else:
        content = path.read_text(encoding="utf-8", errors="replace")
    words = len(content.split())
    completeness = {"complete": None, "detail": (
        f"complétude et exactitude NON démontrées : {words} mot(s) extrait(s), aucune référence "
        "pour les comparer (un OCR peut perdre ou déformer des mots)")}
    if expected:
        found = expected in content
        return {"passed": found, "criteria": "met" if found else "missing",
                "detail": f"« {expected} » " + ("trouvé" if found else "absent")
                + f" dans {path.name}", "completeness": completeness, "words": words}
    return {"passed": bool(content.strip()), "criteria": "none", "completeness": completeness,
            "words": words, "detail": f"{path.name} non vide (aucune valeur précise attendue "
                                      "par la demande)"}


def _write(path: Path, payload: Mapping[str, Any]) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    temporary.replace(path)


def execute(plan: Mapping[str, Any], runtime_root: str | Path, workspace: str | Path, *,
            consent_id: str | None,
            which: Callable[[str], str | None] = shutil.which,
            runner: Callable[..., dict[str, Any]] | None = None) -> dict[str, Any]:
    """Revérifie plan, outils et autorisation au moment d'agir ; l'autorisation est
    consommée avant la première étape (elle ne sert pas à une reprise)."""

    from tool_actions import ExecutionRefused
    from tool_consent import PLAN, bound_plan, claim
    from workspace import create_readonly_snapshot, destroy_readonly_snapshot

    runtime_root, workspace = Path(runtime_root), Path(workspace).resolve()
    _check_unchanged(plan, workspace, which)
    from agent_confinement import already_confined

    if runner is None and already_confined():
        # Aucun confinement affaibli en silence : un Seatbelt ne s'imbrique pas.
        raise ExecutionRefused("Polvito tourne dans le confinement d'un agent : ses étapes "
                               "confinées ne peuvent pas s'y imbriquer ; passe par le canal "
                               "de session servi hors confinement (copie protégée)")
    consent, reason = claim(runtime_root, PLAN, bound_plan(plan), consent_id) if consent_id \
        else (None, "aucune autorisation donnée pour ce plan")
    if consent is None:  # vérifiée et consommée sous verrou : un seul lancement possible
        raise ExecutionRefused(reason)
    evidence = runtime_root / "tool-runs" / plan["plan_id"]
    outputs = evidence / "outputs"
    outputs.mkdir(parents=True, exist_ok=True)
    previous = {}
    if (evidence / "record.json").is_file():
        previous = json.loads((evidence / "record.json").read_text(encoding="utf-8"))
    done = {step["output"] for step in previous.get("steps", [])
            if step.get("status") in {"passed", "reused"} and (outputs / step["output"]).is_file()
            and _PRODUCED.get((plan["plan_id"], step["output"])) == _digest(
                outputs / step["output"])}
    _write(evidence / "plan.json", plan)
    root_id = f"tool-run:{plan['plan_id']}:{uuid.uuid4().hex[:8]}"
    _admit(runtime_root, root_id, len(plan["steps"]))
    snapshots = runtime_root / "tool-snapshots"
    copy = create_readonly_snapshot(workspace, snapshots, execution_id=f"tools-{uuid.uuid4().hex[:12]}",
                                    source_commit=plan["head"])
    results: list[dict[str, Any]] = []
    record = {"plan_id": plan["plan_id"], "request": plan["request"], "head": plan["head"],
              "status": "in_progress", "steps": results, "resumed": bool(done),
              "consent": {"id": consent["id"], "source": consent["source"],
                          "source_label": consent["source_label"]},
              "governor_root": root_id, "outputs_dir": str(outputs),
              "evidence_dir": str(evidence)}
    failed = False
    try:
        for step in plan["steps"]:
            entry = {"tool": step["tool"], "path": step["path"], "command": step["command"],
                     "input": step["input"], "output": step["output"]}
            if failed:
                results.append({**entry, "status": "skipped"})
                continue
            produced = copy / step["output"]
            if step["output"] in done:
                shutil.copy2(outputs / step["output"], produced)
                results.append({**entry, "status": "reused",
                                "detail": "vérifiée lors d'une exécution précédente"})
                continue
            # Lancé par le chemin vérifié, jamais par un nom résolu ailleurs dans le PATH.
            outcome = _governed(runtime_root, copy, [step["path"], *step["command"][1:]],
                                purpose="tool-step",
                                runner=runner, root_id=root_id)
            entry.update(exit_code=outcome.get("exit_code"),
                         output_tail=(outcome.get("output") or "")[-OUTPUT_TAIL:])
            if outcome.get("problem"):
                entry.update(status="environment", detail=str(outcome["problem"])[:200])
            elif outcome.get("exit_code") != 0:
                entry.update(status="failed", detail=f"code de sortie {outcome.get('exit_code')}")
            else:
                ok, detail = _produced(produced, step["produces"])
                entry.update(status="passed" if ok else "failed", detail=detail)
                if ok:
                    shutil.copy2(produced, outputs / step["output"])
                    _PRODUCED[(plan["plan_id"], step["output"])] = _digest(
                        outputs / step["output"])
            failed = entry["status"] != "passed"
            results.append(entry)
            # Preuve écrite après chaque étape : une interruption garde ce qui est vérifié.
            _write(evidence / "record.json", {**record, "at": _now()})
        last = plan["steps"][-1]
        verification = ({"passed": False, "criteria": "not_checked", "detail":
                         "chaîne interrompue : rien n'est vérifié", "completeness":
                         {"complete": None, "detail": "non évaluée"}}
                        if failed else _final_check(outputs / last["output"], last["produces"],
                                                    plan.get("expected")))
        status = ("passed" if verification["passed"] else
                  "environment" if any(item.get("status") == "environment" for item in results)
                  else "failed")
        record.update(status=status, verification=verification, at=_now(),
                      quality={"executed": not failed, "criteria": verification["criteria"],
                               "complete": verification["completeness"]["complete"]})
        _write(evidence / "record.json", record)
    finally:
        destroy_readonly_snapshot(copy, snapshots)
    return record


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def result_lines(record: Mapping[str, Any]) -> list[str]:
    labels = {"passed": "réussie, fichier lu par Potato", "reused": "reprise (déjà vérifiée)",
              "failed": "en échec", "environment": "non exécutée (environnement ou budget)",
              "skipped": "non exécutée (étape précédente en échec)"}
    lines = [f"{index}. {step['tool']} : {labels[step['status']]}"
             + (f" — {step['detail']}" if step.get("detail") else "")
             for index, step in enumerate(record["steps"], 1)]
    quality, verification = record.get("quality") or {}, record["verification"]
    lines.append("Exécution : " + ("réussie" if quality.get("executed") else "incomplète") + ".")
    lines.append(("Critère de la mission vérifié" if record["status"] == "passed" else
                  "Résultat NON vérifié") + f" : {verification['detail']}.")
    lines.append(f"Qualité : {verification['completeness']['detail']}.")
    lines.append(f"Autorisation utilisée : {record['consent']['source_label']}.")
    lines.append(f"Fichiers produits : {record['outputs_dir']} ; preuve : "
                 f"{record['evidence_dir']}/record.json. Ton projet n'a pas été modifié.")
    return lines
