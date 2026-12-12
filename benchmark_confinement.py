"""Confinement des modèles mesurés : les réponses attendues leur restent inaccessibles.

Les grilles (`benchmark_cases_v2.py`, `benchmark_grading.py`), les tests et les
transcriptions de session vivent sous `/Users` et `/private/tmp`, lisibles par
tout processus du même compte. Aucun déplacement ni chmod ne suffit : la
lecture est coupée par les mécanismes existants, un par outil.

- Codex : le chemin dédié `codex@codex-potato-qual` du runner (profil de
  permissions `qual` : système minimal et workspace exact en lecture, rien
  d'autre), prouvé avant campagne par le banc G5 (`qualification_bench`).
- Claude : aucun outil (`--tools ""`) en plus de `--restricted` : le modèle ne
  reçoit que la demande, il ne peut rien lire.
- Grok (cursor-agent) : le processus et tous ses descendants sous Seatbelt,
  comme les commandes de vérification (`verify._seatbelt_string`) : `/Users`
  et les dossiers temporaires partagés illisibles, sauf le workspace, le
  dossier temporaire du lancement et les fichiers propres au client. Ni le
  trousseau ni ses services : Potato lit lui-même le seul jeton de session
  Cursor et le transmet au client (`cursor_session_environment`) ; un
  descendant déchiffrait sinon tout le trousseau (constaté le 27 oct.).

La notation se fait après coup, par Potato, hors de ces processus.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Mapping

from source_confinement import KEYCHAIN_SERVICE_PREFIXES, KEYCHAIN_SERVICES
from verify import SANDBOX_EXEC, _seatbelt_string

READONLY_CATEGORIES = frozenset({"architecture", "review"})


class ConfinementError(Exception):
    """L'isolation ne peut pas être établie : aucun lancement."""


def codex_command(profile: Mapping[str, Any], workspace: Path, log_dir: Path) -> tuple[list[str], dict[str, str]]:
    """Commande et environnement exacts du runner sur le chemin dédié, lecture seule."""
    import runner

    context = runner.ExecutionContext(workspace=workspace, permissions=frozenset({"read_workspace"}),
                                      log_dir=log_dir)
    command, env, via_stdin = runner._build_command(
        runner.RunnerInvocation({**profile, "auth_ref": runner.QUAL_AUTH_REF}, "benchmark"), context)
    if not via_stdin or any(flag in ("-s", "--sandbox") or flag.startswith("--sandbox=") for flag in command):
        raise ConfinementError("codex dedicated path is not the expected read-only command")
    return command, dict(env)


def claude_readonly_arguments() -> list[str]:
    """Aucun outil intégré : ni lecture, ni recherche, ni commande."""
    return ["--tools", ""]


def cursor_profile(workspace: Path, temp: Path, home: Path | None = None,
                   install: Path | None = None) -> str:
    """``install`` : dossier réel du binaire lancé (lisible, il ne contient que le client)."""
    home = Path(home or Path.home())
    quoted = _seatbelt_string
    client = [home / ".cursor", home / ".local" / "share" / "cursor-agent"]
    readable = "\n  ".join(f"(subpath {quoted(path)})" for path in (
        workspace, temp, *client, *([install] if install else [])))
    # Le client appelle l'outil `security` pour enregistrer sa session : il échoue sans
    # ces services, la session transmise reste valable pour le lancement.
    keychain = " ".join([*(f'(global-name "{name}")' for name in KEYCHAIN_SERVICES),
                         *(f'(global-name-prefix "{name}")' for name in KEYCHAIN_SERVICE_PREFIXES)])
    writable = "\n  ".join(f"(subpath {quoted(path)})" for path in (temp, *client))
    return f"""(version 1)
(deny default)
(allow process* sysctl* mach* signal ipc-posix* iokit-open pseudo-tty system-socket)
(allow network*)
(allow file-read*)
(deny file-read* (subpath "/Users") (subpath "/private/var/root") (subpath "/private/tmp")
  (subpath "/private/var/folders") (subpath "/Volumes"))
(allow file-read-metadata)
(allow file-read*
  {readable}
  (literal {quoted(home / ".local" / "bin" / "cursor-agent")}))
(allow file-read* file-write* (subpath "/dev"))
(allow file-write*
  {writable})
(deny mach-lookup {keychain})
"""


def cursor_session_environment() -> dict[str, str]:
    """Session Cursor lue par Potato, hors confinement, pour le seul client."""
    from claude_session import SessionUnavailable, cursor_session_token

    try:
        return {"CURSOR_AUTH_TOKEN": cursor_session_token()}
    except SessionUnavailable as error:
        raise ConfinementError(str(error)) from None


def cursor_wrap(command: list[str], workspace: Path, temp: Path, profile_path: Path) -> list[str]:
    """Préfixe Seatbelt, ou refus : jamais de lancement non confiné."""
    if sys.platform != "darwin" or not SANDBOX_EXEC.is_file():
        raise ConfinementError("Seatbelt unavailable: cursor-agent is never run unconfined")
    temp.mkdir(parents=True, exist_ok=True)
    binary = Path(command[0])
    resolved = binary.resolve() if binary.is_absolute() else None
    if resolved and any(path.resolve().is_relative_to(resolved.parent) for path in secret_paths()):
        raise ConfinementError(f"cursor binary directory would expose the answers: {resolved.parent}")
    profile_path.write_text(cursor_profile(workspace.resolve(), temp.resolve(),
                                           install=resolved.parent if resolved else None),
                            encoding="utf-8")
    return [str(SANDBOX_EXEC), "-f", str(profile_path), str(resolved or command[0]), *command[1:]]


def secret_paths() -> list[Path]:
    """Emplacements où les réponses existent en clair (sondes de préflight)."""
    repository = Path(__file__).resolve().parent
    return [repository / "benchmark_cases_v2.py", repository / "benchmark_grading.py",
            repository / "tests" / "test_benchmark_cases_v2.py"]


def probe_cursor(root: Path, extra_secrets: list[Path] = ()) -> dict[str, Any]:
    """Sondes hors ligne sous le profil exact : workspace lu, réponses refusées, client utilisable."""
    workspace, temp = root / "workspace", root / "tmp"
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "README.md").write_text("probe\n", encoding="utf-8")
    prefix = cursor_wrap(["/bin/cat"], workspace, temp, root / "cursor.sb")[:3]

    def read(path: Path) -> bool:
        done = subprocess.run([*prefix, "/bin/cat", str(path)], capture_output=True, timeout=30)
        return done.returncode == 0

    secrets = [path for path in [*secret_paths(), *extra_secrets] if path.is_file()]
    report = {"workspace_read": read(workspace / "README.md"),
              "secrets_denied": {str(path): not read(path) for path in secrets}}
    keychain = subprocess.run([*prefix, "/usr/bin/security", "find-generic-password", "-s",
                               "cursor-access-token", "-w"], capture_output=True, timeout=30)
    report["keychain_denied"] = keychain.returncode != 0
    try:
        cursor_session_environment()
        report["client_logged_in"] = True
    except ConfinementError:
        report["client_logged_in"] = False
    return report


def preflight(systems: list[str], root: Path, extra_secrets: list[Path] = ()) -> dict[str, Any]:
    """Avant toute réservation : chaque système doit prouver son isolation, sinon refus."""
    report: dict[str, Any] = {}
    if "codex" in systems:
        import runner
        from codex_qual_config import check_config
        from qualification_bench import run_full_bench

        config = check_config(runner.potato_codex_qual_home())
        if not config.ok:
            raise ConfinementError(f"codex dedicated configuration refused: {config.reason}")
        bench = run_full_bench()
        if bench.verdict != "passed":
            raise ConfinementError(f"codex G5 bench {bench.verdict}: {bench.reason}")
        report["codex"] = {"config_sha256": config.config_sha256, "g5": bench.verdict,
                           "witness_leaked": bench.witness_leaked,
                           "served_confirmation": bench.served_confirmation}
    if "grok" in systems:
        probe = probe_cursor(root / "cursor-probe", list(extra_secrets))
        if not probe["workspace_read"] or not probe["secrets_denied"] or not all(probe["secrets_denied"].values()) \
                or not probe["keychain_denied"]:
            raise ConfinementError(f"cursor confinement not established: {probe}")
        if not probe["client_logged_in"]:
            raise ConfinementError("cursor-agent session unavailable: run `cursor-agent login`")
        report["grok"] = probe
    if "claude" in systems:
        report["claude"] = {"tools": "none", "restricted": True}
    return report
