"""`potato integrations` : brancher Potato dans un projet, puis l'en débrancher.

Rien n'est installé globalement. Chaque interface reçoit, DANS le projet, le
fichier de configuration que son éditeur documente pour un serveur MCP local :

    Claude Code  .mcp.json            (mcpServers)
    Cursor       .cursor/mcp.json     (mcpServers ; lu par l'éditeur et cursor-agent)
                 .cursor/cli.json     (permissions du CLI : outils en lecture seule permis)
    Codex CLI    .codex/config.toml   ([mcp_servers.potato] ; projets de confiance)
    ORCA         aucun fichier : ORCA héberge Claude Code ou Codex dans ses espaces ;
                 l'activer autorise Potato à mettre à jour la carte de l'espace et à
                 ouvrir le cockpit dans le navigateur intégré, par le CLI `orca`.

Codex et Cursor reçoivent aussi la skill Potato (la même que Claude Code) dans
`.agents/skills/potato/SKILL.md`, emplacement de projet que leurs CLI lisent : le
serveur MCP ne lance que des lectures, la skill couvre tout le reste.

Tous pointent vers le même serveur (`potato mcp`) et le même runtime. Le marqueur
`.potato/integrations.json` dit ce qui a été posé ; `remove` retire exactement cela
et laisse le reste des fichiers intact. Retirer une intégration ne touche ni
Potato, ni le runtime, ni les autres interfaces.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

import integrations

MARKER = Path(".potato") / "integrations.json"
JSON_TARGETS = {"claude-code": Path(".mcp.json"), "cursor": Path(".cursor") / "mcp.json"}
CODEX_TARGET = Path(".codex") / "config.toml"
# Permissions du CLI Cursor : les outils en lecture seule passent, potato_launch demande.
CURSOR_PERMISSIONS = Path(".cursor") / "cli.json"
READ_ONLY_TOOLS = ("potato_profiles", "potato_status", "potato_runs", "potato_cockpit")
BEGIN, END = "# >>> potato (managed by `potato integrations`) >>>", "# <<< potato <<<"
SERVER = "potato"
TOOL_TIMEOUT = integrations.MAX_WAIT_SECONDS + 60  # une attente de statut tient dans le délai
SKILL_SOURCE = integrations.ROOT / "claude-skill" / "potato" / "SKILL.md"
SKILL_TARGET = Path(".agents") / "skills" / "potato" / "SKILL.md"
SKILL_HOSTS = {"codex", "cursor"}


def skill_text() -> str:
    """La skill de Claude Code, avec la commande de secours de ce checkout."""
    text = SKILL_SOURCE.read_text(encoding="utf-8")
    note = (f"\n> Commande : `potato` ; si elle est introuvable dans ce terminal : "
            f"`{sys.executable} {integrations.ROOT / 'potato.py'}`.\n")
    head, sep, body = text.partition("\n---\n")
    return head + sep + note + body if sep else note + text


SKILL_MARK = "> Commande : `potato` ; si elle est introuvable"


def _skill_path(workspace: Path) -> Path:
    """Le fichier de skill, refusé s'il sortirait du projet : aucun lien symbolique
    sur le chemin (un dépôt piégé pourrait viser un fichier de l'utilisateur)."""
    workspace = workspace.resolve()
    current = workspace
    for part in SKILL_TARGET.parts:
        current = current / part
        if current.is_symlink():
            raise integrations.IntegrationRefused(
                f"{current} est un lien symbolique : la skill n'est pas posée")
    if not current.resolve().is_relative_to(workspace):
        raise integrations.IntegrationRefused(f"{current} sort du projet")
    return current


def _is_potato_skill(path: Path) -> bool:
    # Le contenu fait foi, jamais le marqueur du dépôt (il peut être falsifié).
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    return text.startswith("---\nname: potato\n") and SKILL_MARK in text


def _install_skill(workspace: Path) -> bool:
    path = _skill_path(workspace)
    created = not path.exists()
    if not created and not _is_potato_skill(path):
        raise integrations.IntegrationRefused(
            f"{path} existe déjà et n'a pas été posé par Polvito : rien n'est écrasé")
    path.parent.mkdir(parents=True, exist_ok=True)
    _skill_path(workspace)  # revérifié après la création des dossiers
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(skill_text())
    return created


def _remove_skill(workspace: Path, created: bool) -> None:
    try:
        path = _skill_path(workspace)
    except integrations.IntegrationRefused:
        return  # chemin piégé : rien n'est supprimé
    if created and path.is_file() and _is_potato_skill(path):
        path.unlink()
        # Dossiers vides seulement, jusqu'au projet : rien d'autre n'est retiré.
        for parent in path.parents:
            if parent == workspace or any(parent.iterdir()):
                break
            parent.rmdir()


def server_command(interface: str, runtime_root: Path,
                   port: int = integrations.COCKPIT_PORT) -> list[str]:
    return [sys.executable, str(integrations.ROOT / "potato.py"), "mcp",
            "--interface", interface, "--runtime-root", str(runtime_root),
            "--cockpit-port", str(port)]


def installed_interfaces(workspace: Path) -> list[str]:
    try:
        data = json.loads((Path(workspace) / MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [item for item in data.get("interfaces", []) if item in integrations.INTERFACES]


def _marker(workspace: Path) -> dict[str, Any]:
    try:
        return json.loads((workspace / MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"interfaces": [], "created_files": []}


def _toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)  # chaîne TOML de base valide


def codex_block(runtime_root: Path, port: int = integrations.COCKPIT_PORT) -> str:
    command = server_command("codex", runtime_root, port)
    args = ", ".join(_toml_string(item) for item in command[1:])
    # « writes » : les outils en lecture seule passent, potato_launch demande l'accord.
    return (f"{BEGIN}\n[mcp_servers.{SERVER}]\ncommand = {_toml_string(command[0])}\n"
            f"args = [{args}]\ndefault_tools_approval_mode = \"writes\"\n"
            f"tool_timeout_sec = {TOOL_TIMEOUT}\n{END}\n")


def codex_overrides(runtime_root: Path, port: int = integrations.COCKPIT_PORT) -> list[str]:
    """Même serveur passé à une seule invocation (`codex -c …`), sans fichier."""
    command = server_command("codex", runtime_root, port)
    return ["-c", f"mcp_servers.{SERVER}.command={_toml_string(command[0])}",
            "-c", f"mcp_servers.{SERVER}.args=[{', '.join(_toml_string(a) for a in command[1:])}]",
            "-c", f'mcp_servers.{SERVER}.default_tools_approval_mode="writes"',
            "-c", f"mcp_servers.{SERVER}.tool_timeout_sec={TOOL_TIMEOUT}"]


def _install_json(path: Path, interface: str, runtime_root: Path, port: int) -> bool:
    created = not path.exists()
    data = {} if created else json.loads(path.read_text(encoding="utf-8") or "{}")
    servers = data.setdefault("mcpServers", {})
    command = server_command(interface, runtime_root, port)
    servers[SERVER] = {"type": "stdio", "command": command[0], "args": command[1:]}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return created


def _remove_json(path: Path, created: bool) -> None:
    if not path.exists():
        return
    data = json.loads(path.read_text(encoding="utf-8") or "{}")
    data.get("mcpServers", {}).pop(SERVER, None)
    if not data.get("mcpServers"):
        data.pop("mcpServers", None)
    if created and not data:
        path.unlink()
        return
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _strip_block(text: str) -> str:
    if BEGIN not in text:
        return text
    head, _, rest = text.partition(BEGIN)
    _, _, tail = rest.partition(END)
    return head.rstrip("\n") + ("\n" if head.strip() else "") + tail.lstrip("\n")


def _cursor_tokens() -> list[str]:
    return [f"Mcp({SERVER}:{tool})" for tool in READ_ONLY_TOOLS]


def _install_cursor_permissions(path: Path) -> bool:
    created = not path.exists()
    data = {} if created else json.loads(path.read_text(encoding="utf-8") or "{}")
    permissions = data.setdefault("permissions", {})
    allow = permissions.setdefault("allow", [])
    allow.extend(token for token in _cursor_tokens() if token not in allow)
    permissions.setdefault("deny", [])  # le schéma du CLI exige les deux listes
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return created


def _remove_cursor_permissions(path: Path, created: bool) -> None:
    if not path.exists():
        return
    data = json.loads(path.read_text(encoding="utf-8") or "{}")
    permissions = data.get("permissions", {})
    permissions["allow"] = [token for token in permissions.get("allow", [])
                            if token not in _cursor_tokens()]
    if not permissions.get("allow") and not permissions.get("deny"):
        data.pop("permissions", None)
    if created and not data:
        path.unlink()
        return
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _install_codex(path: Path, runtime_root: Path, port: int) -> bool:
    created = not path.exists()
    text = "" if created else path.read_text(encoding="utf-8")
    text = _strip_block(text)
    if f"[mcp_servers.{SERVER}]" in text:
        raise integrations.IntegrationRefused(
            f"{path} déclare déjà un serveur « {SERVER} » qui n'est pas géré par Polvito")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text((text.rstrip("\n") + "\n\n" if text.strip() else "")
                    + codex_block(runtime_root, port), encoding="utf-8")
    return created


def _remove_codex(path: Path, created: bool) -> None:
    if not path.exists():
        return
    text = _strip_block(path.read_text(encoding="utf-8"))
    if created and not text.strip():
        path.unlink()
        return
    path.write_text(text, encoding="utf-8")


def install(workspace: Path, interfaces: list[str], runtime_root: Path,
            port: int = integrations.COCKPIT_PORT) -> dict[str, Any]:
    workspace = Path(workspace).resolve()
    if not (workspace / ".git").exists():
        raise integrations.IntegrationRefused("workspace : dépôt git attendu")
    unknown = [item for item in interfaces if item not in integrations.INTERFACES]
    if unknown or not interfaces:
        raise integrations.IntegrationRefused(f"interfaces inconnues : {unknown}")
    marker = _marker(workspace)
    hosted = set(interfaces) | set(marker.get("interfaces", []))
    if "orca" in interfaces and not hosted & {"claude-code", "codex"}:
        raise integrations.IntegrationRefused(
            "ORCA lance Claude Code ou Codex : installe aussi claude-code ou codex")
    created = set(marker.get("created_files", []))
    if set(interfaces) & SKILL_HOSTS:
        # Refus avant toute écriture : aucun état partiel sans marqueur.
        skill = _skill_path(workspace)
        if skill.exists() and not _is_potato_skill(skill):
            raise integrations.IntegrationRefused(
                f"{skill} existe déjà et n'a pas été posé par Polvito : rien n'est écrasé")
    for interface in interfaces:
        if interface in JSON_TARGETS:
            if _install_json(workspace / JSON_TARGETS[interface], interface, runtime_root,
                             port):
                created.add(str(JSON_TARGETS[interface]))
            if interface == "cursor" and _install_cursor_permissions(
                    workspace / CURSOR_PERMISSIONS):
                created.add(str(CURSOR_PERMISSIONS))
        elif interface == "codex":
            if _install_codex(workspace / CODEX_TARGET, runtime_root, port):
                created.add(str(CODEX_TARGET))
        if interface in SKILL_HOSTS and _install_skill(workspace):
            created.add(str(SKILL_TARGET))
    marker = {"interfaces": sorted(hosted), "runtime_root": str(Path(runtime_root).resolve()),
              "cockpit_port": port, "created_files": sorted(created)}
    (workspace / MARKER).parent.mkdir(parents=True, exist_ok=True)
    (workspace / MARKER).write_text(json.dumps(marker, indent=1) + "\n", encoding="utf-8")
    return marker


def remove(workspace: Path, interfaces: list[str] | None = None) -> dict[str, Any]:
    workspace = Path(workspace).resolve()
    marker = _marker(workspace)
    targets = set(interfaces or marker.get("interfaces", []))
    created = set(marker.get("created_files", []))
    for interface in targets:
        if interface in JSON_TARGETS:
            name = str(JSON_TARGETS[interface])
            _remove_json(workspace / name, name in created)
            created.discard(name)
            if interface == "cursor":
                _remove_cursor_permissions(workspace / CURSOR_PERMISSIONS,
                                           str(CURSOR_PERMISSIONS) in created)
                created.discard(str(CURSOR_PERMISSIONS))
        elif interface == "codex":
            _remove_codex(workspace / CODEX_TARGET, str(CODEX_TARGET) in created)
            created.discard(str(CODEX_TARGET))
    left = sorted(set(marker.get("interfaces", [])) - targets)
    if not set(left) & SKILL_HOSTS:
        # La skill sert Codex et Cursor : retirée quand plus aucun des deux ne reste.
        _remove_skill(workspace, str(SKILL_TARGET) in created)
        created.discard(str(SKILL_TARGET))
    if left:
        marker.update(interfaces=left, created_files=sorted(created))
        (workspace / MARKER).write_text(json.dumps(marker, indent=1) + "\n", encoding="utf-8")
    elif (workspace / MARKER).exists():
        (workspace / MARKER).unlink()
    return {"removed": sorted(targets), "remaining": left}


def run_integrations_command(arguments: list[str]) -> None:
    import potato

    parser = argparse.ArgumentParser(prog="polvito integrations")
    parser.add_argument("action", choices=["install", "remove", "status", "supervise",
                                           "runs", "codex-flags"])
    parser.add_argument("target", nargs="?", help="run_id (supervise, status)")
    parser.add_argument("--workspace", default=".")
    parser.add_argument("--interfaces", default="claude-code,codex,cursor")
    parser.add_argument("--runtime-root")
    parser.add_argument("--cockpit-port", type=int, default=integrations.COCKPIT_PORT)
    args = parser.parse_args(arguments)
    if args.action in {"supervise", "status"} and not args.target:
        parser.error(f"{args.action} demande un run_id")
    root = potato._runtime_root(args.runtime_root)
    try:
        if args.action == "install":
            result: Any = install(Path(args.workspace), args.interfaces.split(","), root,
                                  args.cockpit_port)
        elif args.action == "remove":
            result = remove(Path(args.workspace),
                            None if args.interfaces == "all" else args.interfaces.split(","))
        elif args.action == "supervise":
            result = integrations.supervise(root, args.target)
        elif args.action == "status":
            result = integrations.status(root, args.target)
        elif args.action == "codex-flags":
            result = codex_overrides(root, args.cockpit_port)
        else:
            result = integrations.sessions(root, None if args.workspace == "." else
                                           args.workspace)
    except integrations.IntegrationRefused as error:
        print(json.dumps({"refused": str(error)}, ensure_ascii=False))
        raise SystemExit(3)
    print(json.dumps(result, ensure_ascii=False, indent=1, default=str))
