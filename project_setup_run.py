"""`/setup` après confirmation : exécuter les recettes, mémoriser, enregistrer.

Les recettes partent dans le confinement et l'environnement minimal de verify.py
(`run_confined_measure`), sur une copie jetable du commit HEAD : jamais dans le
dossier de l'utilisateur, jamais sans réservation au governor (commandes locales).
Le verdict est celui de la vérification officielle (`OfficialVerifier._judge`) :
une sortie « 0 tests » reste un échec, une syntaxe valide n'est jamais un succès.

La configuration approuvée s'écrit avec le mécanisme existant
(`.potato/verification.json`), atomiquement, seulement si son contenu n'a pas
bougé depuis la proposition. Potato ne la commite pas : la procédure est donnée.
Chaque validation est gardée (échecs compris) dans `<runtime>/setup/`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import project_setup as setup

RECORD_DIR = "setup"
KEEP = 20
OUTPUT_TAIL = 1200
COMMIT_MESSAGE = "chore: declare Potato verification"


class SetupRefused(Exception):
    def __init__(self, lines: list[str]):
        self.lines = lines
        super().__init__(lines[0] if lines else "refus")


# --- Mémoire des validations ------------------------------------------------------

def record_path(runtime_root: Path, root: str) -> Path:
    key = hashlib.sha256(str(root).encode()).hexdigest()[:16]
    return Path(runtime_root) / RECORD_DIR / f"{key}.json"


def load_records(runtime_root: Path, root: str) -> list[dict[str, Any]] | None:
    """Validations passées (la plus récente en dernier) ; None si le fichier est illisible."""

    path = record_path(runtime_root, root)
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        records = data["validations"]
        if data.get("workspace") != str(root) or not isinstance(records, list):
            return None
        return records
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _save_record(runtime_root: Path, root: str, record: dict[str, Any]) -> None:
    path = record_path(runtime_root, root)
    path.parent.mkdir(parents=True, exist_ok=True)
    previous = load_records(runtime_root, root) or []
    payload = {"workspace": str(root), "validations": [*previous, record][-KEEP:]}
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=1, sort_keys=True),
                         encoding="utf-8")
    os.replace(temporary, path)


def same_code(root: str, validated: str | None, head: str | None) -> bool:
    """Vrai si ``head`` ne diffère du commit validé que par la configuration Potato."""

    import project_history as history

    if not validated or not head:
        return False
    if validated == head:
        return True
    if not history.is_ancestor(root, validated, head):
        return False
    changed = history.git(root, "diff", "--name-only", "--no-renames", validated, head,
                          check=False).split()
    return set(changed) <= {setup.CONFIG_PATH}


def last_validation(runtime_root: Path, root: str) -> dict[str, Any] | None:
    records = load_records(runtime_root, root)
    return records[-1] if records else None


# --- Exécution --------------------------------------------------------------------

def _explain_failure(output: str, command: list[str]) -> str | None:
    """Cause probable lisible dans la sortie ; jamais une action automatique."""

    module = re.search(r"No module named '([\w.]+)'", output)
    if module:
        return (f"module Python « {module.group(1)} » absent de l'environnement de "
                "vérification. Action : installe-le toi-même dans un environnement approuvé "
                "(potato verification-runtime approve <python>) ; Polvito n'installe rien.")
    if re.search(r"Cannot find module|command not found|not found: \w+|ERR_MODULE_NOT_FOUND",
                 output):
        return ("dépendance JavaScript absente de la copie vérifiée (node_modules n'est pas "
                "versionné). Action : rends les tests exécutables sans installation, ou "
                "garde l'écriture bloquée ; Polvito n'installe rien et le réseau est coupé.")
    if re.search(r"Operation not permitted|PermissionError|EPERM|sandbox", output):
        return ("le confinement a refusé un accès (fichier hors du dossier, réseau ou "
                "/Users). Action : rends le test autonome ; le confinement n'est pas élargi.")
    return None


def _environment_text(problem: str, command: list[str]) -> str:
    if problem == "command_unavailable":
        return (f"« {command[0]} » introuvable dans le PATH de vérification. Action : "
                "installe-le toi-même ou donne une autre commande (/setup --command …).")
    if problem == "timeout":
        return (f"délai de {setup.DEFAULT_TIMEOUT} s dépassé : la commande a été arrêtée. "
                "Action : choisis une recette plus courte.")
    return f"confinement indisponible ou refusé ({problem[:200]})."


def execute(runtime_root: Path, diagnosis: dict[str, Any], proposal: dict[str, Any], *,
            runner: Any = None) -> dict[str, Any]:
    """Exécute les recettes proposées (sauf VM) et mémorise le résultat, échecs compris.

    ``runner`` remplace l'exécution confinée en test seulement (même contrat que
    `verify.run_confined_measure`).
    """

    from governor import BudgetRefused, ResourceGovernor
    from redaction import redact_sensitive
    from verify import OfficialVerifier, run_confined_measure
    from workspace import create_readonly_snapshot, destroy_readonly_snapshot

    import potato

    runtime_root = Path(runtime_root)
    head = diagnosis["git"]["head"]
    if not head:
        raise SetupRefused(["Aucun commit : /setup vérifie toujours un commit. Fais un premier "
                            "commit puis relance /setup."])
    recipes = [item for item in proposal["config_recipes"]
               if item["id"] not in proposal["vm_recipes"]]
    if not recipes:
        raise SetupRefused(["Aucune recette exécutable par /setup (recettes en VM seulement) : "
                            "elles seront exécutées par un run. Rien n'a été exécuté."])
    root_id = f"setup:{uuid.uuid4()}"
    potato._admitted_runner(runtime_root).admit_run(root_id, [], invocation_limit=len(recipes))
    governor = ResourceGovernor(runtime_root)
    judge = OfficialVerifier(None, runtime_root)
    snapshots = runtime_root / "setup-snapshots"
    run = runner or run_confined_measure
    results = []
    for recipe in recipes:
        command = list(recipe["command"])
        candidate = {"profile_id": "local-command", "access_binding_id": "local-process"}
        try:
            if not governor.can_fund(candidate, root_run_id=root_id):
                raise BudgetRefused("setup command cannot be funded")
            reservation = governor.reserve(
                candidate, root_run_id=root_id, run_id=root_id, store_path="",
                anchor_kind="adhoc", anchor_id=f"setup:{recipe['id']}:{uuid.uuid4()}",
                phase="setup", role="verifier", execution_class="command",
                expected_contribution=recipe["id"])
        except BudgetRefused as error:
            results.append({"id": recipe["id"], "command": command, "status": "environment",
                            "reason": "budget", "explanation": f"refusé par le governor : {error}"})
            continue
        copy = create_readonly_snapshot(diagnosis["root"], snapshots,
                                        execution_id=f"setup-{uuid.uuid4().hex[:12]}",
                                        source_commit=head)
        try:
            outcome = run(command, copy, protected=[runtime_root],
                          timeout_seconds=float(setup.DEFAULT_TIMEOUT),
                          on_started=lambda pid: governor.process_started(reservation.id, pid))
        finally:
            governor.settle(reservation.id)
            destroy_readonly_snapshot(copy, snapshots)
        output = str(redact_sensitive(outcome.get("output") or ""))
        entry = {"id": recipe["id"], "command": command, "exit_code": outcome.get("exit_code"),
                 "elapsed_seconds": outcome.get("elapsed_seconds"),
                 "output_tail": output[-OUTPUT_TAIL:]}
        if outcome.get("problem"):
            entry.update(status="environment", reason=outcome["problem"],
                         explanation=_environment_text(str(outcome["problem"]), command))
        else:
            verdict, details, _ = judge._judge("setup", recipe, command,
                                               int(outcome["exit_code"]), output, "", {})
            passed = verdict.value == "passed"
            entry.update(status="passed" if passed else "failed", reason=details.get("reason"),
                         explanation=None if passed else _explain_failure(output, command))
        results.append(entry)
    statuses = {item["status"] for item in results}
    status = ("failed" if "failed" in statuses else "environment" if "environment" in statuses
              else "passed" if results else "not_run")
    content = proposal["content"]
    config_sha = (hashlib.sha256(content.encode()).hexdigest() if content is not None
                  else diagnosis["config"].get("sha256"))
    record = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "head": head, "config_sha256": config_sha, "status": status,
              "signature": proposal["signature"], "governor_root": root_id,
              "not_run_vm": list(proposal["vm_recipes"]), "results": results,
              "saved": False}
    _save_record(runtime_root, diagnosis["root"], record)
    return record


# --- Enregistrement ---------------------------------------------------------------

def save_config(runtime_root: Path, diagnosis: dict[str, Any], proposal: dict[str, Any],
                record: dict[str, Any]) -> Path:
    """Écrit le contenu montré, atomiquement, si rien n'a bougé ; seul ce fichier est touché."""

    root = Path(diagnosis["root"])
    folder = root / ".potato"
    target = root / setup.CONFIG_PATH
    if folder.is_symlink() or target.is_symlink():
        raise SetupRefused([f"{setup.CONFIG_PATH} ou .potato est un lien symbolique : rien "
                            "n'est écrit."])
    # Même lecture que le diagnostic (et que les runs) : un gros fichier n'est pas absent.
    current, unusable = setup.read_config(target)
    if unusable:
        raise SetupRefused([f"{setup.CONFIG_PATH} {unusable} : rien n'est écrit."])
    current_sha = hashlib.sha256(current).hexdigest() if current is not None else None
    if current_sha != diagnosis["config"].get("sha256"):
        raise SetupRefused([f"{setup.CONFIG_PATH} a changé depuis la proposition : rien n'est "
                            "écrit. Relance /setup."])
    folder.mkdir(exist_ok=True)
    temporary = folder / f".verification.json.{uuid.uuid4().hex}.tmp"
    try:
        temporary.write_text(proposal["content"], encoding="utf-8")
        os.replace(temporary, target)
    finally:
        if temporary.exists():
            temporary.unlink()
    records = load_records(runtime_root, diagnosis["root"]) or []
    if records and records[-1].get("signature") == record.get("signature"):
        records[-1]["saved"] = True
        path = record_path(runtime_root, diagnosis["root"])
        payload = {"workspace": diagnosis["root"], "validations": records}
        temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=1, sort_keys=True),
                             encoding="utf-8")
        os.replace(temporary, path)
    return target


def commit_procedure() -> list[str]:
    return [f"git add {setup.CONFIG_PATH}",
            f'git commit -m "{COMMIT_MESSAGE}" -- {setup.CONFIG_PATH}']


# --- État de préparation ------------------------------------------------------------

def readiness(runtime_root: Path, diagnosis: dict[str, Any]) -> list[dict[str, Any]]:
    """Prêt pour quels usages, ce qui bloque les autres, et l'action précise ; jamais un
    « prêt » global qui masquerait un blocage d'écriture."""

    git_state, config = diagnosis["git"], diagnosis["config"]
    items: list[dict[str, Any]] = []
    if not git_state["is_repo"]:
        items.append({"usage": "read", "state": "ready",
                      "detail": "lecture d'une copie du dossier (pas de dépôt Git)"})
    elif not git_state["head"]:
        items.append({"usage": "read", "state": "blocked", "detail": "dépôt sans commit",
                      "action": "fais un premier commit"})
    else:
        items.append({"usage": "read", "state": "ready",
                      "detail": f"lit le commit {git_state['head'][:12]}"
                      + (" (modifications non commitées ignorées)"
                         if git_state["tracked_changes"] or git_state["untracked"] else "")
                      + " ; modèles contrôlés au lancement, pas par /setup"})
    write = {"usage": "write", "state": "ready", "action": None,
             "detail": "vérification déclarée et commitée, aucune modification suivie en cours"}
    validation = None
    records = load_records(runtime_root, diagnosis["root"])
    if records is None:
        validation = {"state": "unreadable"}
    elif records:
        validation = records[-1]
    if not git_state["is_repo"] or not git_state["head"]:
        write.update(state="blocked", detail="Polvito écrit seulement depuis un commit Git",
                     action="git init, puis un premier commit")
    elif config["status"] == "absent":
        write.update(state="blocked", detail="aucune vérification déclarée",
                     action="/setup (propose, exécute puis enregistre les recettes)")
    elif config["status"] == "invalid":
        write.update(state="blocked", detail=f"{setup.CONFIG_PATH} invalide : {config['error']}",
                     action="/setup (affiche la correction proposée)")
    elif config["at_head"] != "same":
        why = {"absent": "jamais commité", "differs": "différent de la version commitée"}
        write.update(state="blocked",
                     detail=f"{setup.CONFIG_PATH} n'est pas commité tel quel "
                     f"({why.get(config['at_head'], config['at_head'])}) : les runs lisent "
                     "la version commitée",
                     action=" && ".join(commit_procedure()))
    elif git_state["tracked_changes"]:
        shown = ", ".join(git_state["tracked_changes"][:5])
        write.update(state="blocked", detail=f"modifications suivies non commitées ({shown})",
                     action="commite-les ou mets-les de côté (git stash)")
    items.append(write)
    items.append(_validation_item(config, git_state, validation, diagnosis["root"]))
    items.append(_publish_item(diagnosis))
    return items


def _validation_item(config: dict[str, Any], git_state: dict[str, Any],
                     validation: dict[str, Any] | None, root: str) -> dict[str, Any]:
    item: dict[str, Any] = {"usage": "recipes"}
    if config["status"] != "valid":
        item.update(state="absent", detail="aucune recette valide")
    elif validation is None:
        item.update(state="unverified", detail="syntaxe valide, recettes jamais exécutées par "
                    "/setup : ce n'est pas encore une vérification réussie",
                    action="/setup (les exécute après ton « oui »)")
    elif validation.get("state") == "unreadable":
        item.update(state="unknown", detail="mémoire des validations illisible",
                    action="/setup pour revalider")
    elif validation.get("config_sha256") != config["sha256"]:
        item.update(state="unverified", detail="la configuration a changé depuis la dernière "
                    "validation", action="/setup")
    else:
        failed = [entry["id"] for entry in validation["results"]
                  if entry["status"] != "passed"]
        when = f"{str(validation['head'])[:12]} ({validation['at'][:10]})"
        if validation["status"] == "passed":
            item.update(state="passed", detail=f"réussies sur {when}")
        else:
            item.update(state=validation["status"],
                        detail=f"{', '.join(failed)} en échec sur {when} : un run d'écriture "
                        "ne sera approuvé que si elles passent",
                        action="corrige la cause affichée puis /setup")
        if validation["head"] != git_state["head"] and validation["status"] == "passed":
            if same_code(root, validation["head"], git_state["head"]):
                item["detail"] += " ; depuis, seul " + setup.CONFIG_PATH + " a changé"
            else:
                item.update(state="stale", detail=f"réussies sur {when}, le code a changé "
                            "depuis", action="/setup --recheck pour revalider (facultatif)")
        if validation.get("not_run_vm"):
            item["detail"] += ("; recettes VM non exécutées par /setup : "
                               + ", ".join(validation["not_run_vm"]))
    return item


def _publish_item(diagnosis: dict[str, Any]) -> dict[str, Any]:
    if not diagnosis["git"]["is_repo"]:
        return {"usage": "publish", "state": "blocked", "detail": "pas de dépôt Git"}
    try:
        from session_forge import ForgeRefused, github_remote

        remote, slug = github_remote(Path(diagnosis["root"]))
    except ForgeRefused as error:
        return {"usage": "publish", "state": "unavailable", "detail": error.lines[0]}
    except Exception as error:  # noqa: BLE001 — la publication reste facultative
        return {"usage": "publish", "state": "unknown", "detail": type(error).__name__}
    return {"usage": "publish", "state": "ready",
            "detail": f"{remote} → {slug} (après /commit ; gh non contrôlé ici)"}
