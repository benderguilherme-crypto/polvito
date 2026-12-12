"""Confinement des lectures des agents : aucune racine de projet originale autorisée."""

from pathlib import Path
import json
import shutil
import tomllib

from agent_confinement import DENIED_EXEC, DENIED_SERVICES, _quote, confined

# Trousseau : ses fichiers sont déjà illisibles (aucune lecture sous /Users hors des
# exceptions) ; ses services et son outil sont refusés en plus. La session Claude arrive
# par un descripteur (`claude_session`), jamais par le trousseau.
KEYCHAIN_SERVICES = ("com.apple.SecurityServer", "com.apple.securityd")
KEYCHAIN_SERVICE_PREFIXES = ("com.apple.securityd.", "com.apple.security.")
KEYCHAIN_EXEC = ("/usr/bin/security",)


def readonly_profile(workspace, scratch, *, client_paths=(), keychain_tool=False):
    """``keychain_tool`` : le client Cursor appelle `security` pour enregistrer sa
    session et s'arrête s'il ne peut pas le lancer ; sans les services du trousseau,
    l'outil ne lit rien (vérifié le 27 oct., même copié ailleurs)."""
    # Les exceptions sont des ressources du client, jamais HOME ni tout /tmp.
    readable = [str(Path(path).resolve()) for path in (workspace, scratch, *client_paths)]
    system = ["/System", "/usr", "/bin", "/sbin", "/Library", "/opt", "/dev",
              "/private/etc", "/private/var/db", "/private/preboot"]
    write = [str(Path(scratch).resolve()), "/dev"]
    return "\n".join([
        "(version 1)", "(allow default)", "(deny file-read*)", "(deny file-write*)",
        # dyld doit pouvoir ouvrir le nœud racine ; cela n'autorise pas ses enfants.
        '(allow file-read* (literal "/"))',
        "(allow file-read* " + " ".join(f"(subpath {_quote(p)})" for p in readable + system) + ")",
        "(allow file-read-metadata)",
        "(allow file-write* " + " ".join(f"(subpath {_quote(p)})" for p in write) + ")",
        "(deny process-exec " + " ".join(f"(literal {_quote(p)})"
                                         for p in (*DENIED_EXEC,
                                                   *(() if keychain_tool else KEYCHAIN_EXEC)))
        + ")",
        "(deny mach-lookup " + " ".join(f'(global-name "{p}")'
                                        for p in (*DENIED_SERVICES, *KEYCHAIN_SERVICES))
        + " " + " ".join(f'(global-name-prefix "{p}")' for p in KEYCHAIN_SERVICE_PREFIXES)
        + ")",
        "(deny appleevent-send)",
    ])


def confine_readonly(command, environment, context, profile):
    if profile.get("options", {}).get("extra_args"):
        raise ValueError("readonly source confinement refuses extra_args overrides")
    workspace = context.workspace.resolve(strict=True)
    adapter = profile["adapter"]
    if adapter == "codex":
        # Un serveur d'outils externe ne partage pas nécessairement le bac à sable.
        # Refuser ces configurations évite un élargissement silencieux par MCP.
        codex_home = Path(environment["CODEX_HOME"]).resolve()
        configs = [codex_home / "config.toml", Path("/etc/codex/config.toml")]
        # `~/.codex` est le home Codex par défaut, pas une couche de projet : avec un
        # autre CODEX_HOME, le CLI ne le charge pas (vérifié avec `codex mcp list`).
        # Le compter refusait toute lecture dès que le runtime est sous HOME.
        user_default = (Path.home() / ".codex").resolve()
        configs += [parent / ".codex" / "config.toml" for parent in (workspace, *workspace.parents)
                    if (parent / ".codex").resolve() != user_default or user_default == codex_home]
        for path in configs:
            if path.is_file():
                configuration = tomllib.loads(path.read_text())
                if configuration.get("mcp_servers") or configuration.get("sandbox_mode"):
                    raise ValueError("readonly source boundary refuses MCP or legacy sandbox overrides")
        # Le mode natif évite l'imbrication Seatbelt, impossible sur macOS.
        # `-s read-only` permettrait toutes les lectures : un profil précis le remplace.
        command = list(command)
        if "-s" in command:
            index = command.index("-s")
            del command[index:index + 2]
        filesystem = {":minimal": "read", "/private/tmp": "none",
                      str(Path(environment["CODEX_HOME"]).resolve()): "none",
                      str(workspace): "read"}
        entries = ", ".join(f"{json.dumps(key)} = {json.dumps(value)}"
                            for key, value in filesystem.items())
        overrides = ["-c", 'default_permissions="potato_sources"', "-c",
                     "permissions={potato_sources={filesystem={" + entries +
                     "},network={enabled=false}}}", "-c", "mcp_servers={}"]
        return command[:2] + overrides + command[2:]
    if adapter not in {"claude", "cursor"}:
        raise ValueError("adapter has no enforced readonly source boundary")
    if adapter == "claude":
        # --restricted borne déjà les outils de fichiers au cwd ; les serveurs
        # MCP doivent aussi être explicitement désactivés (contrat du CLI installé).
        command = [command[0], "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
                   *command[1:]]
    executable = shutil.which(command[0])
    if executable is None:
        raise ValueError("readonly client executable unavailable")
    # Le client peut lire ses identifiants ; ses écritures restent dans le journal du run.
    # Cursor : HOME jetable sous ce journal et session transmise (`isolated_session`).
    home = Path(environment["HOME"])
    client_paths = [Path(executable).resolve().parent]
    if adapter == "claude":
        client_paths += [home / ".claude" / ".credentials.json", home / ".claude.json"]
    return confined([executable, *command[1:]], readonly_profile(
        workspace, context.log_dir, client_paths=client_paths,
        keychain_tool=adapter == "cursor"))
