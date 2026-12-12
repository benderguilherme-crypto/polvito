"""`potato setup` et `/setup` : un seul parcours, deux interfaces.

1. ``show`` : diagnostic + proposition + état de préparation, avec l'empreinte de
   la proposition. Rien n'est exécuté ni écrit.
2. ``confirm`` : seulement avec l'empreinte montrée. Si le projet, la configuration
   ou les fichiers lus ont changé entre-temps, rien ne part : la nouvelle
   proposition doit être relue. Sinon les recettes s'exécutent (confinées), leur
   résultat réel est gardé, et la configuration est enregistrée si elles réussissent.
3. ``save_failing`` : enregistrer malgré une recette en échec, sur demande
   explicite et distincte ; l'échec reste affiché et mémorisé tel quel.
"""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

import project_setup as setup
import project_setup_run as setup_run
import project_setup_view as view


@dataclass
class Shown:
    lines: list[str]
    proposal: dict[str, Any] | None = None
    snapshot: dict[str, Any] = field(default_factory=dict)
    question: str | None = None


def blocking(diagnosis: dict[str, Any]) -> list[str]:
    """Situations où /setup lirait une autre configuration que les runs : rien n'est
    proposé, exécuté ni écrit.

    - dossier qui n'est pas la racine du dépôt : /setup lit et écrit
      `<racine>/.potato/verification.json`, un run lancé depuis ce dossier lit
      `<dossier>/.potato/verification.json` (même refus que /commit) ;
    - configuration présente mais inutilisable (lien symbolique, fichier spécial) :
      la remplacer par une autre serait l'écrire à l'aveugle.
    """

    lines = []
    root = diagnosis["root"]
    workspace = Path(diagnosis["workspace"]).resolve()
    if diagnosis["git"]["is_repo"] and workspace != Path(root).resolve():
        lines.append(f"{diagnosis['workspace']} n'est pas la racine du dépôt Git ({root}) : "
                     f"un run lancé ici ne lirait pas le {setup.CONFIG_PATH} de la racine. "
                     "Relance /setup (ou la session) depuis la racine du dépôt.")
    if diagnosis["config"].get("unusable"):
        lines.append(f"{setup.CONFIG_PATH} est présent mais inutilisable "
                     f"({diagnosis['config']['error']}) : remplace-le par un fichier "
                     "ordinaire, commite-le, puis relance /setup.")
    return lines + ["Rien n'a été exécuté ni écrit."] if lines else []


def show(workspace: Path, runtime_root: Path, commands: Sequence[str] = (), *,
         recheck: bool = False) -> Shown:
    diagnosis = setup.diagnose(workspace)
    lines = view.diagnosis_lines(diagnosis)
    refused = blocking(diagnosis)
    if refused:
        return Shown(lines + [""] + refused)
    try:
        proposal = setup.propose(diagnosis, commands)
    except setup.SetupInputError as error:
        lines += [f"Commande refusée : {error}", "Rien n'a été exécuté ni écrit."]
        return Shown(lines)
    lines += [""] + view.proposal_lines(proposal)
    readiness = setup_run.readiness(runtime_root, diagnosis)
    question, note = _question(runtime_root, diagnosis, proposal, recheck)
    # Quand une question suit, c'est elle la prochaine action (pas « /setup »).
    lines += [""] + view.readiness_lines(readiness, next_action=question is None)
    if note:
        lines.append(note)
    return Shown(lines, proposal, setup.snapshot(diagnosis), question)


def _question(runtime_root: Path, diagnosis: dict[str, Any], proposal: dict[str, Any],
              recheck: bool) -> tuple[str | None, str | None]:
    if proposal["status"] == "needs_input" or not diagnosis["git"]["head"]:
        return None, None
    runnable = [item for item in proposal["config_recipes"]
                if item["id"] not in proposal["vm_recipes"]]
    if not runnable:
        return None, None
    last = setup_run.last_validation(runtime_root, diagnosis["root"])
    if (proposal["content"] is None and last and last["status"] == "passed"
            and last["config_sha256"] == diagnosis["config"]["sha256"]
            and setup_run.same_code(diagnosis["root"], last["head"], diagnosis["git"]["head"])
            and not recheck):
        return None, ("Déjà validée sur ce code avec cette configuration : rien à refaire "
                      "(/setup --recheck pour la réexécuter).")
    write = (f", puis {'créer' if proposal['status'] == 'create' else 'modifier'} "
             f"{setup.CONFIG_PATH} si elles réussissent" if proposal["content"] else "")
    return (f"Exécuter ces {len(runnable)} commande(s) du dépôt maintenant, dans une copie "
            f"confinée du commit {diagnosis['git']['head'][:12]}{write} ? (oui/non)"), None


def _current(workspace: Path, signature: str, commands: Sequence[str],
             snapshot: dict[str, Any] | None) -> tuple[dict[str, Any], dict[str, Any]]:
    diagnosis = setup.diagnose(workspace)
    refused = blocking(diagnosis)
    if refused:
        raise setup_run.SetupRefused(refused)
    try:
        proposal = setup.propose(diagnosis, commands)
    except setup.SetupInputError as error:
        raise setup_run.SetupRefused([f"Commande refusée : {error}"]) from None
    if proposal["signature"] != signature:
        changed = setup.changed_between(snapshot, diagnosis) if snapshot else []
        raise setup_run.SetupRefused(
            ["La situation a changé depuis la proposition"
             + (f" ({', '.join(changed)})" if changed else "")
             + " : rien n'a été exécuté ni écrit. Relis la nouvelle proposition (/setup)."])
    return diagnosis, proposal


def confirm(workspace: Path, runtime_root: Path, signature: str,
            commands: Sequence[str] = (), *, snapshot: dict[str, Any] | None = None,
            save_failing: bool = False, runner: Any = None) -> dict[str, Any]:
    """Exécute la proposition montrée ; refus nommé si elle a changé (rien ne part)."""

    diagnosis, proposal = _current(workspace, signature, commands, snapshot)
    if proposal["status"] == "needs_input":
        raise setup_run.SetupRefused(["Aucune recette à exécuter : donne une commande "
                                      "(/setup --command \"…\")."])
    record = setup_run.execute(runtime_root, diagnosis, proposal, runner=runner)
    lines = view.result_lines(record)
    saved = False
    if proposal["content"] is not None:
        if record["status"] == "passed" or (save_failing and record["status"] == "failed"):
            setup_run.save_config(runtime_root, diagnosis, proposal, record)
            saved = True
            how = ("recettes réussies" if record["status"] == "passed"
                   else "ENREGISTRÉ MALGRÉ UN ÉCHEC, marqué en échec")
            lines.append(f"Enregistré : {setup.CONFIG_PATH} ({how}).")
        elif record["status"] == "failed":
            lines.append(f"Non enregistré : une recette échoue sur le commit vérifié. "
                         f"{setup.CONFIG_PATH} n'a pas été écrit.")
        else:
            lines.append(f"Non enregistré : une recette n'a pas pu s'exécuter (cause "
                         f"ci-dessus). {setup.CONFIG_PATH} n'a pas été écrit ; corrige le "
                         "prérequis puis relance /setup.")
    after = setup.diagnose(workspace)
    if saved or after["config"].get("at_head") in {"absent", "differs"}:
        if after["config"]["status"] == "valid":
            lines += [""] + view.commit_lines()
    lines += [""] + view.readiness_lines(setup_run.readiness(runtime_root, after))
    return {"record": record, "saved": saved, "lines": lines, "proposal": proposal,
            "can_save_failing": (proposal["content"] is not None and not saved
                                 and record["status"] == "failed")}


def save_failing(workspace: Path, runtime_root: Path, signature: str,
                 commands: Sequence[str] = (), *,
                 snapshot: dict[str, Any] | None = None) -> list[str]:
    """Enregistre malgré l'échec mémorisé de CETTE proposition, sans rien réexécuter."""

    diagnosis, proposal = _current(workspace, signature, commands, snapshot)
    last = setup_run.last_validation(runtime_root, diagnosis["root"])
    if not last or last.get("signature") != signature or last["status"] != "failed" \
            or proposal["content"] is None:
        raise setup_run.SetupRefused(["Aucun échec mémorisé pour cette proposition : rien "
                                      "n'est écrit. Relance /setup."])
    setup_run.save_config(runtime_root, diagnosis, proposal, last)
    after = setup.diagnose(workspace)
    return ([f"Enregistré malgré l'échec : {setup.CONFIG_PATH}. L'échec reste mémorisé ; un "
             "run d'écriture ne sera approuvé que si les recettes passent.", ""]
            + view.commit_lines() + [""]
            + view.readiness_lines(setup_run.readiness(runtime_root, after)))


def banner_lines(workspace: Path, runtime_root: Path) -> list[str]:
    """Une ligne d'ouverture de session : ce qui bloque l'écriture, sans rien exécuter."""

    try:
        diagnosis = setup.diagnose(workspace)
        items = setup_run.readiness(runtime_root, diagnosis)
    except Exception:  # noqa: BLE001 — l'accueil ne bloque jamais la session
        return []
    write = next(item for item in items if item["usage"] == "write")
    recipes = next(item for item in items if item["usage"] == "recipes")
    if write["state"] == "blocked":
        return [f"Écriture bloquée : {write['detail']}. Tape /setup pour préparer le projet "
                "(lecture seule tant que tu n'as pas dit « oui »)."]
    if recipes["state"] in {"unverified", "failed", "environment"}:
        return [f"Recettes de vérification {view.STATE[recipes['state']]} : "
                f"{recipes['detail']}. /setup pour les exécuter."]
    return []


def _show(line: str) -> None:
    """Le texte vient en partie du dépôt (scripts, README, sortie des tests) : jamais
    de séquence de terminal brute, comme dans la session."""

    from final_report_render import terminal_safe

    for part in str(line).split("\n"):
        print(terminal_safe(part))


def run_setup_command(arguments: list[str]) -> None:
    import potato

    parser = argparse.ArgumentParser(
        prog="polvito setup",
        description="Prépare un projet : diagnostic sans exécution, proposition de "
                    "vérification, puis exécution confinée et enregistrement sur confirmation.")
    parser.add_argument("--workspace", default=".")
    parser.add_argument("--runtime-root")
    parser.add_argument("--command", action="append", default=[], dest="commands",
                        help="commande de test explicite (répétable), exécutée sans shell")
    parser.add_argument("--confirm", metavar="EMPREINTE",
                        help="exécute la proposition affichée avec cette empreinte")
    parser.add_argument("--save-failing", action="store_true",
                        help="avec --confirm : enregistre même si une recette échoue")
    parser.add_argument("--recheck", action="store_true",
                        help="propose de réexécuter une configuration déjà validée")
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(arguments)
    workspace = Path(args.workspace).resolve()
    with potato._command_runtime(args.runtime_root):
        runtime_root = potato._runtime_root(args.runtime_root)
        runtime_root.mkdir(parents=True, exist_ok=True)
        if not args.confirm:
            shown = show(workspace, runtime_root, args.commands, recheck=args.recheck)
            if args.as_json:
                print(json.dumps({"proposal": shown.proposal, "snapshot": shown.snapshot},
                                 ensure_ascii=False, sort_keys=True, default=str))
                return
            for line in shown.lines:
                _show(line)
            if shown.question and shown.proposal:
                extra = "".join(f" --command {json.dumps(item, ensure_ascii=False)}"
                                for item in args.commands)
                _show(f"\nPour exécuter : potato setup --workspace {json.dumps(str(workspace))}"
                      f"{extra} --confirm {shown.proposal['signature']}")
            return
        try:
            result = confirm(workspace, runtime_root, args.confirm, args.commands,
                             save_failing=args.save_failing)
        except setup_run.SetupRefused as error:
            for line in error.lines:
                _show(line)
            raise SystemExit(3) from None
        for line in result["lines"]:
            _show(line)
        if result["can_save_failing"]:
            print("\nPour l'enregistrer quand même (l'échec reste affiché) : relance la même "
                  "commande avec --save-failing.")
        if result["record"]["status"] != "passed":
            raise SystemExit(1)
