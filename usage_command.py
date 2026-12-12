"""`potato setup --usage` et `/setup --usage` : scénarios d'usage, un seul parcours.

1. ``show`` : carte des fonctionnalités et état de chacune (enregistré, vérifié,
   en échec, périmé, non piloté), avec l'empreinte de ce qui serait exécuté. Rien
   n'est exécuté ni écrit.
2. ``confirm`` : seulement avec l'empreinte montrée ; si le fichier, le commit ou le
   choix des fonctionnalités a changé, rien ne part.
"""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

import project_setup as setup
import project_usage as usage_mod
import project_usage_run as usage_run


@dataclass
class UsageShown:
    lines: list[str]
    signature: str | None = None
    features: tuple[str, ...] = ()
    question: str | None = None


def _context(workspace: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    diagnosis = setup.diagnose(workspace)
    root = diagnosis.get("root") or str(workspace)
    return diagnosis, usage_mod.read_usage(root)


def _selected(read: dict[str, Any], features: Sequence[str]) -> list[str]:
    known = [item["id"] for item in read["usage"]["features"]]
    unknown = [item for item in features if item not in known]
    if unknown:
        raise usage_run.UsageRefused([f"Fonctionnalité inconnue : {', '.join(unknown)} "
                                      f"(connues : {', '.join(known)})."])
    return list(features) or known


def show(workspace: Path, runtime_root: Path, features: Sequence[str] = ()) -> UsageShown:
    diagnosis, read = _context(workspace)
    root, head = diagnosis.get("root") or str(workspace), diagnosis["git"]["head"]
    records = usage_run.load_records(runtime_root, root)
    states = usage_mod.feature_states(read, records, root, head)
    lines = usage_mod.map_lines(read, states)
    if records is None:
        lines.append("Mémoire des exécutions illisible : rien n'est considéré comme vérifié.")
    if read["status"] != "valid":
        return UsageShown(lines)
    if not read["usage"]["driven"]:
        lines.append("Interfaces web, desktop ou mobile : Polvito ne les pilote pas. Ces "
                     "fonctionnalités restent non vérifiées par Polvito.")
        return UsageShown(lines)
    if not head:
        lines.append("Aucun commit : le scénario s'exécute toujours sur un commit.")
        return UsageShown(lines)
    chosen = _selected(read, features)
    signature = usage_mod.signature(read["sha256"], head, chosen)
    count = usage_mod.step_count(read["usage"], chosen)
    question = (f"Exécuter le scénario ({len(chosen)} fonctionnalité(s) : {', '.join(chosen)} ; "
                f"{count} commande(s) listées ci-dessus) dans une copie confinée du commit "
                f"{head[:12]}, réseau coupé ? (oui/non)")
    return UsageShown(lines, signature, tuple(chosen), question)


def confirm(workspace: Path, runtime_root: Path, signature: str,
            features: Sequence[str] = (), *, runner: Any = None) -> dict[str, Any]:
    diagnosis, read = _context(workspace)
    head = diagnosis["git"]["head"]
    if read["status"] != "valid" or not head:
        raise usage_run.UsageRefused(["Scénario absent, invalide ou dépôt sans commit : rien "
                                      "n'a été exécuté."])
    chosen = _selected(read, features)
    if usage_mod.signature(read["sha256"], head, chosen) != signature:
        raise usage_run.UsageRefused(["Le scénario, le commit ou le choix des fonctionnalités "
                                      "a changé depuis l'affichage : rien n'a été exécuté. "
                                      "Relis la nouvelle proposition."])
    root = diagnosis.get("root") or str(workspace)
    record = usage_run.execute(runtime_root, root, head, read, chosen, runner=runner)
    lines = usage_run.result_lines(record)
    states = usage_mod.feature_states(read, usage_run.load_records(runtime_root, root),
                                      root, head)
    return {"record": record, "lines": lines + [""] + usage_mod.map_lines(read, states)}


def run_usage_command(arguments: list[str]) -> None:
    """`potato setup --usage [--feature ID]… [--confirm EMPREINTE]`."""

    import potato
    from setup_command import _show

    parser = argparse.ArgumentParser(
        prog="polvito setup --usage",
        description="Scénarios d'usage (.potato/usage.json) : carte des fonctionnalités, "
                    "puis exécution confinée sur confirmation.")
    parser.add_argument("--workspace", default=".")
    parser.add_argument("--runtime-root")
    parser.add_argument("--feature", action="append", default=[], dest="features")
    parser.add_argument("--confirm", metavar="EMPREINTE")
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(arguments)
    workspace = Path(args.workspace).resolve()
    with potato._command_runtime(args.runtime_root):
        runtime_root = potato._runtime_root(args.runtime_root)
        runtime_root.mkdir(parents=True, exist_ok=True)
        try:
            if not args.confirm:
                shown = show(workspace, runtime_root, args.features)
                if args.as_json:
                    print(json.dumps({"signature": shown.signature,
                                      "features": list(shown.features)}))
                    return
                for line in shown.lines:
                    _show(line)
                if shown.signature:
                    extra = "".join(f" --feature {item}" for item in args.features)
                    _show(f"\nPour exécuter : potato setup --usage --workspace "
                          f"{json.dumps(str(workspace))}{extra} --confirm {shown.signature}")
                return
            result = confirm(workspace, runtime_root, args.confirm, args.features)
        except usage_run.UsageRefused as error:
            for line in error.lines:
                _show(line)
            raise SystemExit(3) from None
        for line in result["lines"]:
            _show(line)
        if result["record"]["status"] != "passed":
            raise SystemExit(1)
