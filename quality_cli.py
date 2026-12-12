"""`potato visual-parity`, `potato unslop`, `potato no-comments` : volets sans modèle.

Relecture par modèles, réécriture et réponses GitHub restent dans `potato session`
(/no-comments, /unslop --apply, /bugbot), où chacune a son « oui ».
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import comment_inventory as comments
import unslop
import visual_parity as visual
from final_report_render import terminal_safe


def _print(lines: list[str]) -> None:
    for line in lines:
        print(terminal_safe(line))


def run_visual_parity(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="polvito visual-parity", description=(
        "Comparaison pixel par pixel (RGBA exact) de PNG 8 bits appariés par nom, contre une "
        "référence figée par empreinte dans .potato/visual-parity.json. Écart non nul = échec "
        "(sortie 1). Les PNG sont fournis par toi : Polvito ne lance aucun outil de capture."))
    parser.add_argument("action", choices=["freeze", "compare"])
    parser.add_argument("folder", help="dossier de PNG, relatif au projet")
    parser.add_argument("--workspace", default=".")
    parser.add_argument("--replace-baseline", action="store_true")
    parser.add_argument("--evidence", help="dossier des images d'écart")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(arguments)
    workspace = Path(args.workspace).resolve()
    try:
        if args.action == "freeze":
            frozen = visual.freeze(workspace, args.folder, replace=args.replace_baseline)
            _print([f"Référence figée : {len(frozen['manifest']['images'])} image(s)."])
            return 0
        evidence = Path(args.evidence) if args.evidence else workspace / ".potato" / "visual-diff"
        result = visual.run(workspace, args.folder, evidence)
    except visual.VisualParityError as error:
        _print([f"Refusé : {error}."])
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        _print(visual.render(result))
    return 0 if result["identical"] else 1


def _scope_parser(prog: str, description: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=prog, description=description)
    parser.add_argument("paths", nargs="*", help="fichiers (sinon : diff contre --base)")
    parser.add_argument("--workspace", default=".")
    parser.add_argument("--base", help="référence Git (défaut main si aucun fichier)")
    parser.add_argument("--json", action="store_true")
    return parser


def run_unslop(arguments: list[str]) -> int:
    args = _scope_parser("potato unslop", unslop.__doc__.splitlines()[0]).parse_args(arguments)
    workspace = Path(args.workspace).resolve()
    base = args.base or (None if args.paths else "main")
    try:
        lines = (unslop.added_lines(workspace, base, args.paths) if base
                 else unslop.file_lines(workspace, args.paths))
    except ValueError as error:
        _print([f"Refusé : {error}."])
        return 2
    found = unslop.scan(lines)
    if args.json:
        print(json.dumps(found, ensure_ascii=False, indent=2))
    else:
        _print(unslop.render(found, f"diff {base}" if base else "fichiers"))
    return 1 if found else 0


def run_no_comments(arguments: list[str]) -> int:
    args = _scope_parser("potato no-comments", "Inventaire des commentaires ajoutés (sans "
                         "modèle) ; relecture et suppression : /no-comments dans potato "
                         "session.").parse_args(arguments)
    workspace = Path(args.workspace).resolve()
    try:
        scope, items = comments.collect(workspace, base=args.base or (None if args.paths
                                                                       else "main"),
                                        paths=args.paths)
    except ValueError as error:
        _print([f"Refusé : {error}."])
        return 2
    if args.json:
        print(json.dumps(items, ensure_ascii=False, indent=2))
    else:
        _print(comments.render(scope, items))
    return 0


# Étapes de playbooks/skills couvertes par une commande dédiée (`potato playbook list`).
COVERED_BY = {
    "visual-parity": "potato visual-parity / /visual-parity : comparaison d'images contre une "
                     "référence figée seulement ; la migration composant par composant reste "
                     "sans pilote visuel",
    "no-comments": "/no-comments (inventaire sans modèle : potato no-comments)",
    "unslop": "potato unslop / /unslop (détection mécanique ; réécriture par run vérifié)",
}

COMMANDS = {"visual-parity": run_visual_parity, "unslop": run_unslop,
            "no-comments": run_no_comments}


def main(command: str, arguments: list[str]) -> None:
    sys.exit(COMMANDS[command](arguments))
