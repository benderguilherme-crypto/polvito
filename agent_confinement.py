"""Frontière imposée par macOS (Seatbelt, appliqué par le noyau) entre les agents et ce
qui installe ou autorise.

Constat mesuré sur cette machine : les agents (Claude Code, Codex CLI, Cursor, ORCA)
tournent sous le compte principal, propriétaire de Homebrew ; sans frontière, n'importe
lequel peut lancer ``brew install`` lui-même ou modifier un fichier de confiance. Interdire
l'EXÉCUTION de brew ne sert à rien (``bash brew`` la contourne : vérifié) ; ce qui tient
est l'interdiction d'ÉCRIRE, refusée par le noyau quel que soit le programme.

Deux profils :

- ``agent_profile`` : pour tout agent lancé par ``potato confine -- <commande>``. Écriture
  refusée dans les préfixes Homebrew, le dossier de la porte de confiance (potato_gate),
  les fichiers lancés plus tard hors confinement (démarrage du shell, LaunchAgents,
  configuration et hooks Git, réglages des agents) ; ``sudo``, l'installateur système et
  ``osascript`` ne se lancent pas ; aucun événement Apple (pas d'automatisation d'une
  autre application). Le reste (projets, réseau) reste permis : l'agent travaille.
- ``install_profile`` : pour le gestionnaire lancé par la porte. Une formule exécute du
  code tiers : il ne lit ni tes documents, ni tes secrets, ni tes projets, et n'écrit que
  dans le préfixe, ses caches et le dossier temporaire.

Limites : un confinement ne s'imbrique pas (``sandbox_apply`` refusé) — un agent confiné
ne peut pas lancer lui-même les étapes confinées de Potato ; un programme NON confiné du
même compte (application graphique, terminal ordinaire) n'est pas concerné : chaque
lanceur d'agent doit passer par ``potato confine``.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Iterable, Sequence

SANDBOX_EXEC = Path("/usr/bin/sandbox-exec")
HOMEBREW_PREFIXES = (Path("/opt/homebrew"), Path("/usr/local/Homebrew"), Path("/usr/local/Cellar"))
# Fichiers exécutés plus tard par un programme NON confiné : y écrire serait une évasion.
PERSISTENCE = (".zshrc", ".zprofile", ".zshenv", ".zlogin", ".zlogout", ".bashrc",
               ".bash_profile", ".bash_logout", ".profile", ".zsh", ".oh-my-zsh", ".config/fish",
               ".gitconfig", ".config/git", "Library/LaunchAgents",
               ".claude/settings.json", ".claude/settings.local.json", ".codex/config.toml",
               ".cursor/mcp.json", ".ssh/config",
               # Ce que la PORTE lit en installant : cache et API Homebrew (sommes de contrôle
               # et adresses des paquets), configuration de brew, modules Python utilisateur.
               "Library/Caches/Homebrew", "Library/Logs/Homebrew", ".homebrew",
               ".config/homebrew", "Library/Python", ".local/lib")
# Lanceurs qui feraient exécuter quelque chose HORS du confinement (launchd, cron,
# LaunchServices), élévation et automatisation.
DENIED_EXEC = ("/usr/bin/sudo", "/usr/sbin/installer", "/usr/sbin/softwareupdate",
               "/usr/bin/osascript", "/bin/launchctl", "/usr/bin/crontab", "/usr/bin/at",
               "/usr/bin/batch", "/usr/bin/open", "/usr/bin/automator", "/usr/bin/shortcuts")
DENIED_SERVICES = ("com.apple.coreservices.launchservicesd",)


def _real(path: Path) -> str:
    """Seatbelt compare les chemins RÉELS (/var → /private/var) : toujours résolus."""

    return str(Path(path).expanduser().resolve())


def _quote(path: str) -> str:
    if '"' in path or "\\" in path or "\n" in path:
        raise ValueError(f"chemin refusé dans un profil : {path!r}")
    return f'"{path}"'


def _ancestors(paths: Iterable[str]) -> list[str]:
    """Dossiers parents : les renommer ou les supprimer déplacerait le dossier protégé
    (puis un faux serait recréé à sa place). Seul le nœud lui-même est bloqué."""

    found: list[str] = []
    for path in paths:
        for parent in Path(path).parents:
            if str(parent) != "/" and str(parent) not in found:
                found.append(str(parent))
    return found


def agent_profile(home: Path, gate_dir: Path, *, prefixes: Iterable[Path] = HOMEBREW_PREFIXES,
                  extra_protected: Sequence[Path] = ()) -> str:
    protected = [_real(path) for path in [*prefixes, gate_dir, *extra_protected]]
    persistence = [_real(Path(home) / item) for item in PERSISTENCE]
    lines = ["(version 1)", "(allow default)",
             "(deny file-write* " + " ".join(f"(subpath {_quote(path)})"
                                             for path in protected + persistence) + ")",
             "(deny file-write* " + " ".join(f"(literal {_quote(path)})"
                                             for path in _ancestors(protected + persistence))
             + ")",
             "(deny mach-lookup " + " ".join(f'(global-name "{name}")'
                                             for name in DENIED_SERVICES) + ")",
             # Hooks et configuration Git d'un dépôt : lancés par ton git non confiné.
             '(deny file-write* (regex #"/\\.git/hooks(/|$)") (regex #"/\\.git/config$"))',
             "(deny process-exec " + " ".join(f"(literal {_quote(path)})"
                                              for path in DENIED_EXEC) + ")",
             "(deny appleevent-send)"]
    return "\n".join(lines)


def install_profile(home: Path, prefix: Path, *, writable: Sequence[Path] = (),
                    user_home: Path | None = None) -> str:
    """Le gestionnaire et le code tiers qu'il lance. Lecture refusée dans TOUT le dossier
    personnel réel (navigateurs, identifiants, projets, historiques…), sauf le HOME propre
    du gestionnaire (``home``, dans la porte) ; écriture limitée au préfixe, à ce HOME et
    au dossier temporaire de CETTE installation."""

    user = _real(user_home or Path.home())
    allowed = [_real(prefix), _real(home), "/dev", *[_real(path) for path in writable]]
    readable = [_real(home), _real(prefix), *[_real(path) for path in writable]]
    return "\n".join([
        "(version 1)", "(allow default)",
        f"(deny file-read* (subpath {_quote(user)}))",
        "(allow file-read* " + " ".join(f"(subpath {_quote(path)})" for path in readable) + ")",
        # Traverser le chemin jusqu'au HOME du gestionnaire (métadonnées seulement).
        "(allow file-read-metadata " + " ".join(f"(literal {_quote(path)})"
                                                for path in _ancestors(readable)) + ")",
        "(deny file-write*)",
        "(allow file-write* " + " ".join(f"(subpath {_quote(path)})" for path in allowed) + ")",
        "(deny process-exec " + " ".join(f"(literal {_quote(path)})"
                                         for path in DENIED_EXEC) + ")",
        "(deny mach-lookup " + " ".join(f'(global-name "{name}")'
                                        for name in DENIED_SERVICES) + ")",
        "(deny appleevent-send)"])


def confined(command: Sequence[str], profile: str) -> list[str]:
    if not SANDBOX_EXEC.is_file():
        raise RuntimeError("sandbox-exec absent : aucun confinement possible, rien n'est lancé")
    return [str(SANDBOX_EXEC), "-p", profile, *command]


def already_confined() -> bool:
    """Vrai si ce processus tourne déjà dans un confinement (il ne s'imbrique pas)."""

    if not SANDBOX_EXEC.is_file():
        return False  # pas de Seatbelt ici : aucune imbrication possible à détecter
    try:
        outcome = subprocess.run(confined(["/usr/bin/true"], "(version 1)(allow default)"),
                                 capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return True
    return outcome.returncode != 0


def run_confine_command(arguments: list[str]) -> int:
    """`potato confine [--gate DIR] [--print-profile] -- commande…` : lance un agent
    derrière la frontière du noyau (aucun réglage système modifié)."""

    import argparse

    parser = argparse.ArgumentParser(prog="polvito confine", description=(
        "Lance un agent confiné par macOS : il ne peut écrire ni dans Homebrew, ni dans la "
        "porte de confiance, ni dans les fichiers lancés plus tard hors confinement."))
    parser.add_argument("--gate", default=None, help="dossier de la porte de confiance")
    parser.add_argument("--print-profile", action="store_true")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    options = parser.parse_args(arguments)
    from potato_gate import DEFAULT_GATE_DIR

    profile = agent_profile(Path.home(), Path(options.gate or DEFAULT_GATE_DIR))
    if options.print_profile:
        print(profile)
        return 0
    command = options.command[1:] if options.command[:1] == ["--"] else options.command
    command = command or [os.environ.get("SHELL", "/bin/zsh")]
    os.execv(str(SANDBOX_EXEC), confined(command, profile))
    return 1  # jamais atteint
