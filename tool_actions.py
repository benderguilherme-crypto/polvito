"""Plan d'exécution d'outils pour une mission : actions de confiance, disponibilité, garde-fous.

Une action (``tool_actions.json``, livré avec Potato) dit quel outil appeler, sur quel type
de fichier et ce qu'elle produit ; Potato enchaîne les actions par types (pdf → image →
texte → base), en préférant le chemin qui couvre les capacités demandées (OCR pour un
document scanné). C'est le seul lien entre un outil choisi et une capacité d'exécution :
un outil découvert sur Internet ou déclaré par une source du dépôt n'a pas d'action et
n'est jamais exécutable, quoi que dise sa description.

Disponibilité : le chemin réel de l'exécutable (PATH) et une sonde confinée (``--version``,
langues installées) — jamais une déclaration. Ce qui manque devient une action SENSIBLE
préparée (installation : commande exacte, destination, données, conséquences), jamais
exécutée sans accord. Les interdictions de la mission s'appliquent aux fichiers produits.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Mapping, Sequence

ACTIONS_FILE = Path(__file__).with_name("tool_actions.json")
ACTIONS_FORMAT = "potato-tool-actions-1"
TYPES = {".pdf": "pdf", ".png": "image", ".jpg": "image", ".jpeg": "image", ".tif": "image",
         ".tiff": "image", ".txt": "text", ".db": "sqlite", ".sqlite": "sqlite",
         ".sqlite3": "sqlite"}
_FILE = re.compile(r"(?<![\w.-])((?:/|\.{1,2}/)?[\w./-]*\w\.(?:pdf|png|jpe?g|tiff?|txt|db|"
                   r"sqlite3?))(?![\w-])", re.IGNORECASE)
_NAME = re.compile(r"^[\w-][\w.-]{0,80}$")
_TOOL = re.compile(r"^[a-z0-9][a-z0-9._+-]{0,40}$")
_EXPECTED = re.compile(r"\b(?:verifie|vérifie|verify|check|assure-toi)\s+que\s+"
                       r"([A-Za-z0-9][\w./-]{2,60}[A-Za-z0-9])", re.IGNORECASE)
_PLACEHOLDERS = {"{input}", "{output}", "{output_stem}", "{lang}", "{target}"}


class ExecutionRefused(Exception):
    """Rien n'est exécuté : le motif est dans le message."""


def load_actions(path: Path = ACTIONS_FILE) -> tuple[list[dict[str, Any]], dict[str, list[str]]]:
    """Actions de confiance seulement ; une entrée mal formée est ignorée (fail closed)."""

    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("format") != ACTIONS_FORMAT:
        raise ExecutionRefused("catalogue d'actions illisible")
    actions = []
    for item in data.get("actions") or []:
        command = item.get("command")
        if not (isinstance(command, list) and command and all(isinstance(p, str) for p in command)
                and _TOOL.match(str(item.get("tool"))) and command[0] == item["tool"]
                and item.get("consumes") in TYPES.values() and item.get("produces")
                in TYPES.values()):
            continue
        actions.append(item)
    return actions, dict(data.get("languages") or {})


def _git(workspace: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(workspace), *args], check=True,
                          capture_output=True, text=True).stdout


def _safe_relative(text: str) -> str | None:
    path = PurePosixPath(text)
    if path.is_absolute() or ".." in path.parts or not all(_NAME.match(part) for part in path.parts):
        return None
    return str(path)


def _chains(start: str, goal: str, actions: Sequence[dict]) -> list[list[dict]]:
    """Toutes les chaînes d'actions sans boucle, du type de départ au type voulu."""

    found: list[list[dict]] = []

    def walk(kind: str, path: list[dict]) -> None:
        if kind == goal and path:
            found.append(path)
            return
        for action in actions:
            if action["consumes"] == kind and action not in path and len(path) < 4:
                walk(action["produces"], path + [action])

    walk(start, [])
    return found


def render_command(action: Mapping[str, Any], names: Mapping[str, str]) -> list[str]:
    command = []
    for part in action["command"]:
        for key, value in names.items():
            part = part.replace("{" + key + "}", value)
        command.append(part)
    return command


def _language(request: str, languages: Mapping[str, Sequence[str]]) -> str:
    from tool_needs import fold

    folded = fold(request)
    return next((code for code, words in languages.items()
                 if any(re.search(rf"\b{re.escape(word)}\b", folded) for word in words)), "eng")


def action_candidates(context: Any) -> tuple[list[Any], dict[str, Any]]:
    """Outils des modes d'emploi de confiance, proposés à la sélection comme les autres :
    c'est la sélection qui les range face aux services et outils découverts."""

    from tool_discovery import Candidate, Evidence, _date

    actions, _ = load_actions(context.actions)
    tools: dict[str, list[dict[str, Any]]] = {}
    for action in actions:
        tools.setdefault(action["tool"], []).append(action)
    found = []
    for tool, items in tools.items():
        located = context.which(tool)
        found.append(Candidate(
            id=tool, name=tool, kind="cli",
            capabilities=tuple(dict.fromkeys(item["capability"] for item in items)),
            availability="installed" if located else "known",
            evidence=(Evidence("modes d'emploi de confiance Potato", ACTIONS_FILE.name,
                               "declared", None, ", ".join(item["id"] for item in items)),)
            + ((Evidence("PATH", located, "observed", _date(context.now()),
                         "exécutable présent"),) if located else ()),
            delivery="local", account=False, works_with=("any",),
            uncertainties=("qualité du résultat non évaluée",)))
    return found, {"name": "modes d'emploi de confiance Potato", "status": "lue",
                   "count": len(found)}


def _standing(chain: Sequence[dict], chosen: Mapping[str, Any]) -> tuple:
    """Rang que la sélection donne aux outils d'une chaîne (choisi, finaliste, autre)."""

    from tool_bridge import _matches

    score = []
    for action in chain:
        items = chosen["candidates"].get(action["capability"]) or []
        item = next((entry for entry in items if _matches(action["tool"], entry)), None)
        if item is not None:
            score.append((0 if item["chosen"] else 1 if item["finalist"] else 2, item["rank"]))
    return tuple(sorted(score))


def _recommendation(request: str, workspace: Path, runtime_root: Path, which: Callable,
                    context: Any, actions_file: Path) -> Any:
    from dataclasses import replace

    from tool_discovery import Context
    from tool_selection import recommend

    context = context or Context(workspace=workspace, runtime_root=runtime_root, which=which)
    if context.actions is None:
        context = replace(context, actions=actions_file)
    return recommend(request, context, level="compare")


def build_plan(request: str, workspace: str | Path, runtime_root: str | Path, *,
               which: Callable[[str], str | None] = shutil.which,
               runner: Callable[..., dict[str, Any]] | None = None,
               actions_file: Path = ACTIONS_FILE, context: Any = None,
               recommendation: Any = None, installer: Any = None, authority: Any = None,
               session_id: str | None = None) -> dict[str, Any]:
    """Plan à partir de la sélection (V3) : seuls ses outils retenus qui ont un mode
    d'emploi de confiance disponible deviennent des étapes."""

    from mission_constraints import protected_by_mission
    from tool_bridge import bind, preferred, requests_for, selection
    from tool_execution import probe
    from tool_needs import LABELS
    from workspace import protected_matches

    workspace = Path(workspace).resolve()
    head = _git(workspace, "rev-parse", "HEAD").strip()
    tracked = set(_git(workspace, "ls-files").splitlines())
    result = recommendation or _recommendation(request, workspace, Path(runtime_root), which,
                                               context, actions_file)
    needs, chosen = result.needs, selection(result)
    actions, languages = load_actions(actions_file)
    blocked: list[str] = []
    notes: list[str] = []
    inputs, target = [], None
    for raw in dict.fromkeys(match.group(1) for match in _FILE.finditer(request)):
        name = _safe_relative(raw)
        kind = TYPES.get(PurePosixPath(raw).suffix.lower())
        if name is None:
            blocked.append(f"chemin refusé : « {raw[:60]} » (absolu, remontant ou invalide)")
        elif kind == "sqlite":
            target = target or name
        elif name in tracked:
            inputs.append((name, kind))
        else:
            blocked.append(f"« {name} » n'est pas un fichier suivi par Git dans ce projet")
    goal = "sqlite" if target or "database" in needs.capabilities else "text"
    target = target or "resultat.db"
    lang = _language(request, languages)
    steps: list[dict[str, Any]] = []
    sensitive: list[dict[str, Any]] = []
    availability: dict[str, dict[str, Any]] = {}
    if not inputs and not blocked:
        blocked.append("aucun fichier d'entrée (pdf, image, texte) nommé dans la demande")
    wanted, main = set(needs.capabilities), needs.main
    verdicts = {action["id"]: bind(action, chosen) for action in actions}
    for source, kind in inputs[:1]:
        chains = _chains(kind, goal, actions)
        eligible = [chain for chain in chains if all(verdicts[a["id"]][0] for a in chain)]
        # Chaîne qui couvre le plus de capacités demandées (OCR d'un scan), puis les outils
        # les mieux placés par la sélection, puis la plus courte.
        eligible.sort(key=lambda chain: (main not in {a["capability"] for a in chain},
                                         -len({a["capability"] for a in chain} & wanted),
                                         _standing(chain, chosen), len(chain)))
        reaches = [chain for chain in chains if main in {a["capability"] for a in chain}]
        if main in wanted and main in chosen["governed"] and not any(
                main in {a["capability"] for a in chain} for chain in eligible):
            label = LABELS.get(main, main)
            prepared, question = requests_for(chosen, main, request=request)
            sensitive += prepared
            blocked.append(question or f"« {label} » demandé : aucun outil retenu par la "
                           "sélection n'a de mode d'emploi approuvé")
            notes += list(dict.fromkeys(verdicts[a["id"]][1] for chain in reaches
                                        for a in chain if not verdicts[a["id"]][0]))
            continue
        if not eligible:
            blocked.append(f"aucune chaîne d'outils connue de {kind} vers {goal}")
            continue
        current = source
        for action in eligible[0]:
            stem = PurePosixPath(current).stem + action.get("suffix", "")
            names = {"input": current, "output_stem": stem, "lang": lang, "target": target}
            names["output"] = render_command({"command": [action["output"]]}, names)[0]
            tool = action["tool"]
            if tool not in availability:
                path = which(tool)
                state = probe(runtime_root, tool, path, action.get("probe") or ["--version"],
                              runner=runner) if path else {"available": False,
                                                          "reason": "absent du PATH"}
                availability[tool] = {"tool": tool, "path": path, **state}
            if not availability[tool]["available"]:
                install = action.get("install") or {}
                sensitive.append(_installation(tool, install.get("command"),
                                               f"{tool} indisponible ({availability[tool]['reason']})",
                                               formula=install.get("formula")))
            if "{lang}" in json.dumps(action["command"]) and availability[tool]["available"]:
                langs = probe(runtime_root, tool, availability[tool]["path"],
                              action["languages"]["probe"], runner=runner)
                if lang not in (langs.get("output") or "").split():
                    sensitive.append(_installation(
                        tool, action["languages"]["install"]["command"],
                        f"langue « {lang} » absente de {tool}",
                        action["languages"]["install"].get("consequences"),
                        formula=action["languages"]["install"].get("formula")))
            steps.append({"action": action["id"], "tool": tool, "capability": action["capability"],
                          "path": availability[tool]["path"], "input": current,
                          "output": names["output"], "produces": action["produces"],
                          "names": names, "command": render_command(action, names),
                          "why": verdicts[action["id"]][1]})
            current = names["output"]
            if action["capability"] == main:
                notes += preferred(chosen, main, tool)
    found = protected_by_mission(request, workspace, head)
    hits = protected_matches([step["output"] for step in steps], found.paths)
    if hits:
        blocked.append("fichier protégé par la mission : " + ", ".join(hits))
    if found.unresolved:
        blocked.append("interdiction non résolue : " + ", ".join(found.unresolved))
    expected = _EXPECTED.search(request)
    plan = {"request": request, "workspace": str(workspace), "head": head,
            "inputs": [name for name, _ in inputs], "goal": goal, "language": lang,
            "steps": steps, "availability": list(availability.values()),
            "sensitive": sensitive, "blocked": blocked,
            "expected": expected.group(1) if expected else None,
            "capabilities": list(needs.capabilities), "selection": chosen, "notes": notes}
    plan["executable"] = bool(steps) and not blocked and not sensitive
    plan["plan_id"] = plan_id(plan)
    describe_installations(plan, installer)
    _consents(plan, runtime_root, authority, session_id)
    return plan


def _consents(plan: dict[str, Any], runtime_root: str | Path, authority: Any = None,
              session_id: str | None = None) -> None:
    """État de l'autorisation de chaque action sensible, revérifié à chaque plan."""

    from tool_consent import SENSITIVE, bound_action, check

    for action in plan["sensitive"]:
        entry, reason = check(runtime_root, SENSITIVE, bound_action(action, plan, session_id),
                              authority=authority)
        action["consent"] = {"valid": entry is not None, "reason": reason,
                             "source": entry["source_label"] if entry else None}


def plan_id(plan: Mapping[str, Any]) -> str:
    body = {key: plan[key] for key in ("request", "workspace", "head", "expected")}
    body["steps"] = [{key: value for key, value in step.items() if key != "why"}
                     for step in plan["steps"]]
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:16]


def _installation(tool: str, command: Sequence[str] | None, reason: str,
                  consequences: str | None = None, formula: str | None = None) -> dict[str, Any]:
    """Installation préparée. Avec une formule du catalogue : opération exacte que
    l'exécuteur (tool_install) peut seul lancer ; la commande montrée est celle-là."""

    operation = {"type": "brew_formula", "formula": formula} if formula else None
    return {"kind": "installation", "tool": tool, "reason": reason, "operation": operation,
            "command": f"brew install --formula {formula}" if formula else (
                " ".join(command) if command else f"(installer {tool} : commande inconnue)"),
            "destination": "Homebrew, par le réseau (dépôt public Homebrew)",
            "data": "aucune donnée du projet n'est envoyée",
            "consequences": consequences or f"installe {tool} sur cette machine (taille, version "
                                            "et dépendances non vérifiées) ; réversible par "
                                            "« brew uninstall »"}


def describe_installations(plan: dict[str, Any], installer: Any) -> None:
    """Avec un exécuteur : version, dépendances et gestionnaire lus avant la question,
    pour que l'autorisation porte sur eux. Sans exécuteur : rien n'est lu."""

    from tool_install import InstallRefused

    for action in plan["sensitive"]:
        operation = action.get("operation")
        if not operation or installer is None:
            continue
        try:
            described = installer.describe(operation["formula"])
        except (InstallRefused, OSError, ValueError) as error:
            action["operation"] = {**operation, "refused": str(error)[:200]}
            continue
        action["operation"] = described
        action["command"] = f"{described['manager']} install --formula {described['formula']}"
        action["destination"] = (f"gestionnaire {described['manager']}, préfixe "
                                 f"{installer.environment.prefix}" + (", par le réseau"
                                 if described["network"] else ", réseau non permis"))
        deps = ", ".join(described["dependencies"]) or "aucune"
        action["consequences"] = (f"installe {described['formula']} {described['version']} "
                                  f"(dépendances : {deps}) dans {installer.environment.prefix}")


def sensitive_text(action: Mapping[str, Any]) -> str:
    return (f"Action sensible ({action['kind']}) — {action['reason']}. Commande exacte : "
            f"« {action['command']} ». Destination : {action['destination']}. Données : "
            f"{action['data']}. Conséquences : {action['consequences']}.")


def plan_lines(plan: Mapping[str, Any]) -> list[str]:
    from tool_bridge import selection_lines

    lines = [f"Plan d'outils pour « {plan['request'][:120]} » (aucun modèle appelé) :"]
    lines += selection_lines(plan.get("selection"), plan.get("notes") or ())
    for item in plan["availability"]:
        lines.append(f"- {item['tool']} : " + (
            f"disponible ({item['path']}, {item.get('version') or 'version lue'}, sonde "
            "confinée)" if item["available"] else f"indisponible — {item['reason']}"))
    for number, step in enumerate(plan["steps"], 1):
        lines.append(f"{number}. {step['tool']} ({step['capability']}) : {step['input']} → "
                     f"{step['output']} — confiné, sans réseau, sur une copie jetable du commit "
                     f"{plan['head'][:8]}" + (f" ; pourquoi : {step['why']}"
                                              if step.get("why") else ""))
    if plan.get("expected"):
        lines.append(f"Vérification par Polvito : « {plan['expected']} » doit figurer dans le "
                     "résultat final (lu par Polvito, pas déclaré par un outil). Cela ne "
                     "prouve pas que l'extraction est complète.")
    for action in plan["sensitive"]:
        consent = action.get("consent") or {}
        state = (f" Autorisation déjà enregistrée ({consent['source']}) pour cette opération "
                 "exacte ; exécution hors confinement non disponible." if consent.get("valid")
                 else f" Autorisation précédente invalide : {consent['reason']}."
                 if consent.get("reason", "").startswith(("l'opération a changé", "réponse de",
                                                          "autorisation déjà"))
                 else " Non exécutée sans ton accord.")
        if action.get("option"):
            state = " Option préparée, non soumise à l'accord tant que tu n'as pas choisi."
        lines.append(sensitive_text(action) + state
                     + (f" {action['after']}." if action.get("after") else ""))
    for reason in plan["blocked"]:
        lines.append(f"Bloqué : {reason}.")
    if not plan["executable"]:
        lines.append("Plan non exécuté : rien n'est lancé tant que ce qui précède n'est pas réglé.")
    else:
        lines.append("Résultat gardé dans le dossier runtime de Polvito ; ton projet n'est pas "
                     "modifié.")
    return lines
