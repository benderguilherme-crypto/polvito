"""Backend de vérification isolé dans une VM Linux dédiée (`vm-loopback`).

Le confinement Seatbelt reste le défaut. Il refuse tout réseau, y compris le
loopback : Seatbelt ne sait pas restreindre un `bind` à 127.0.0.1 (« localhost »
y désigne toutes les adresses de la machine), et ouvrir le loopback du Mac
exposerait ses services (bases, tunnels SSH…) au code candidat.

Une recette qui a besoin de sockets locaux peut donc déclarer
`"isolation": "vm-loopback"`. Elle s'exécute alors dans la VM Lima dédiée :

* le workspace candidat est COPIÉ (archive sur l'entrée standard), jamais
  monté, puis détruit à la fin de la commande ;
* la commande tourne dans un nouvel espace réseau qui ne contient que `lo` :
  ni Internet, ni réseau local, ni Mac, ni le réseau normal de la VM ;
* `/run` est masqué : aucun résolveur DNS ni bus système joignable ;
* elle tourne sans privilège, avec un runtime approuvé appartenant à root
  et non modifiable ;
* la VM ne doit monter aucun dossier de l'hôte.

Ce n'est pas un second moteur : `OfficialVerifier` garde l'admission, les
événements, les preuves et le verdict ; seul le lancement change.

Toute anomalie (VM absente ou arrêtée, configuration incohérente, montage
d'hôte, runtime modifiable, isolation réseau non prouvée, copie impossible)
lève une erreur d'environnement : jamais de repli vers moins d'isolation.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import tarfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, Sequence

ISOLATION_SEATBELT = "seatbelt"
ISOLATION_VM_LOOPBACK = "vm-loopback"
ISOLATIONS = frozenset({ISOLATION_SEATBELT, ISOLATION_VM_LOOPBACK})

CONFIG_FILE = "verification-vm.json"
CONFIG_VERSION = "potato-verification-vm-1"
# Code réservé par le script distant à ses propres refus d'infrastructure.
INFRA_EXIT = 125
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
# Un runtime approuvé vit sous une racine système, jamais dans un espace
# inscriptible ou temporaire de la VM.
_FORBIDDEN_RUNTIME_PREFIXES = ("/home", "/tmp", "/var/tmp", "/var/folders", "/run",
                               "/dev", "/proc", "/sys", "/var/lib/potato-verify")
SYSTEM_PATH = "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"


class VMBackendError(Exception):
    """Le backend VM ne peut pas garantir l'isolation demandée."""


@dataclass(frozen=True)
class VMConfig:
    instance: str
    runtimes: Mapping[str, tuple[str, ...]]
    limactl: str | None = None


@dataclass(frozen=True)
class VMRecipe:
    command: tuple[str, ...]
    runtime: str


def recipe_isolation(recipe: Mapping[str, Any]) -> str:
    value = recipe.get("isolation", ISOLATION_SEATBELT)
    if value is None:
        return ISOLATION_SEATBELT
    if not isinstance(value, str) or value not in ISOLATIONS:
        raise VMBackendError(f"unknown verification isolation: {value!r}")
    return value


def vm_recipe(recipe: Mapping[str, Any]) -> VMRecipe:
    """La commande Linux est explicite : un binaire macOS ne tourne pas dans Linux."""

    command = recipe.get("vm_command")
    if not isinstance(command, list) or not command or not all(
        isinstance(part, str) and part and "\0" not in part for part in command
    ):
        raise VMBackendError("vm-loopback recipe requires a non-empty `vm_command` string list")
    runtime = recipe.get("runtime_profile", "system")
    if not isinstance(runtime, str) or not _NAME.match(runtime):
        raise VMBackendError("vm-loopback recipe has an invalid `runtime_profile`")
    return VMRecipe(tuple(command), runtime)


def _runtime_path(path: Any) -> str:
    if not isinstance(path, str) or not path.startswith("/") or ":" in path:
        raise VMBackendError(f"runtime path must be an absolute guest path: {path!r}")
    pure = PurePosixPath(path)
    if ".." in pure.parts or str(pure) != path.rstrip("/") or path == "/":
        raise VMBackendError(f"runtime path is not canonical: {path!r}")
    if any(path == prefix or path.startswith(prefix + "/")
           for prefix in _FORBIDDEN_RUNTIME_PREFIXES):
        raise VMBackendError(f"runtime path lives in a writable guest area: {path!r}")
    return path


def config_path(root: str | Path) -> Path:
    return Path(root) / CONFIG_FILE


def load_vm_config(root: str | Path) -> VMConfig:
    """Lit l'approbation opérateur ; toute incohérence refuse le backend.

    Format :
    {"version": "potato-verification-vm-1", "instance": "potato-verify",
     "runtimes": {"py312": {"path": ["/opt/potato-verify/<venv>/bin"]}}}
    Le profil `system` (aucun chemin ajouté) existe toujours.
    """

    path = config_path(root)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise VMBackendError(f"vm-loopback backend is not configured ({path})") from error
    except (OSError, ValueError) as error:
        raise VMBackendError(f"vm-loopback configuration is unreadable: {error}") from error
    if not isinstance(payload, dict) or payload.get("version") != CONFIG_VERSION:
        raise VMBackendError("vm-loopback configuration has an unsupported version")
    if set(payload) - {"version", "instance", "runtimes", "limactl"}:
        raise VMBackendError("vm-loopback configuration has unknown fields")
    instance = payload.get("instance")
    if not isinstance(instance, str) or not _NAME.match(instance):
        raise VMBackendError("vm-loopback configuration names an invalid instance")
    runtimes: dict[str, tuple[str, ...]] = {"system": ()}
    raw = payload.get("runtimes", {})
    if not isinstance(raw, dict):
        raise VMBackendError("vm-loopback runtimes must be an object")
    for name, entry in raw.items():
        if not isinstance(name, str) or not _NAME.match(name) or name == "system":
            raise VMBackendError(f"invalid runtime profile name: {name!r}")
        if not isinstance(entry, dict) or set(entry) != {"path"} or not isinstance(
            entry["path"], list
        ) or not entry["path"]:
            raise VMBackendError(f"runtime profile {name!r} must declare a `path` list")
        runtimes[name] = tuple(_runtime_path(item) for item in entry["path"])
    limactl = payload.get("limactl")
    if limactl is not None and (not isinstance(limactl, str) or not os.path.isabs(limactl)):
        raise VMBackendError("vm-loopback `limactl` must be an absolute path")
    return VMConfig(instance=instance, runtimes=runtimes, limactl=limactl)


def _limactl(config: VMConfig) -> str:
    found = config.limactl or shutil.which("limactl")
    if not found or not os.access(found, os.X_OK):
        raise VMBackendError("limactl is not available: the vm-loopback backend cannot run")
    return found


def host_environment() -> dict[str, str]:
    """`limactl` est un outil hôte de confiance : il garde HOME pour trouver ~/.lima."""

    keep = ("PATH", "HOME", "LIMA_HOME", "USER", "LOGNAME", "TMPDIR", "LANG")
    return {key: os.environ[key] for key in keep if key in os.environ}


def ensure_instance_ready(config: VMConfig) -> str:
    """La VM existe, tourne, et ne déclare aucun montage d'hôte."""

    limactl = _limactl(config)
    try:
        listed = subprocess.run(
            [limactl, "list", "--json", config.instance],
            capture_output=True, text=True, timeout=30, env=host_environment(),
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise VMBackendError(f"cannot query the verification VM: {error}") from error
    lines = [line for line in listed.stdout.splitlines() if line.strip()]
    if listed.returncode != 0 or len(lines) != 1:
        raise VMBackendError(f"verification VM {config.instance!r} is absent")
    try:
        record = json.loads(lines[0])
    except ValueError as error:
        raise VMBackendError("verification VM status is unreadable") from error
    if record.get("name") != config.instance:
        raise VMBackendError(f"verification VM {config.instance!r} is absent")
    if record.get("status") != "Running":
        raise VMBackendError(
            f"verification VM {config.instance!r} is {record.get('status')}: "
            f"run `limactl start {config.instance}`"
        )
    declared = (record.get("config") or {}).get("mounts")
    if declared:
        raise VMBackendError("verification VM declares host mounts: refused")
    return limactl


def workspace_archive(workspace: Path, destination: Path) -> None:
    """Copie, pas montage : fichiers, dossiers et liens seulement, sans propriétaire."""

    root = Path(workspace)

    def clean(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
        if not (info.isfile() or info.isdir() or info.issym() or info.islnk()):
            return None
        info.uid = info.gid = 0
        info.uname = info.gname = ""
        info.mode &= 0o755
        return info

    with tarfile.open(destination, "w", format=tarfile.PAX_FORMAT) as archive:
        for entry in sorted(root.iterdir()):
            archive.add(entry, arcname=entry.name, filter=clean)


# Utilisateur dédié qui exécute la commande candidate : sans sudo, sans shell,
# sans home. Jamais l'utilisateur Lima, qui a sudo et un home persistant.
RUNNER_USER = "potato-verify-runner"
AF_VSOCK = 40

# Lanceur seccomp : le socket vsock (canal VM ↔ hôte) n'est pas couvert par
# l'espace réseau ; il est refusé avant d'exécuter la commande.
# io_uring est refusé aussi : il ouvrirait un socket sans appeler socket().
# Toute erreur avant l'exécution sort en 127, lu comme défaut d'environnement.
SECCOMP_LAUNCHER = (
    "import os, sys\n"
    "try:\n"
    "    import errno, seccomp\n"
    "    f = seccomp.SyscallFilter(defaction=seccomp.ALLOW)\n"
    "    for call in ('socket', 'socketpair'):\n"
    "        f.add_rule(seccomp.ERRNO(errno.EAFNOSUPPORT), call,\n"
    f"                   seccomp.Arg(0, seccomp.MASKED_EQ, 0xffffffff, {AF_VSOCK}))\n"
    "    for call in ('io_uring_setup', 'io_uring_enter', 'io_uring_register'):\n"
    "        f.add_rule(seccomp.ERRNO(errno.EPERM), call)\n"
    "    f.load()\n"
    "    os.execvp(sys.argv[1], sys.argv[1:])\n"
    "except BaseException as error:\n"
    "    print(f'potato-verify launcher: {error}', file=sys.stderr)\n"
    "    os._exit(127)\n"
)

# Script exécuté dans la VM par `sudo -n sh -c`. Arguments : nonce, PATH du
# runtime (éventuellement vide), délai en secondes, lanceur seccomp, `--`,
# commande. Le nonce n'existe que dans ce processus root, invisible depuis
# l'espace de PID de la commande : seul ce script peut écrire le statut final.
REMOTE_SCRIPT = r"""
set -u
NONCE=$1; RUNTIME_PATH=$2; LIMIT=$3; LAUNCHER=$4; shift 5
RUNNER=__RUNNER__
fail() { printf 'POTATO_VM_ERROR:%s:%s\n' "$NONCE" "$1" >&2; exit 125; }
[ "$(id -u)" = 0 ] || fail not_root
RU=$(id -u "$RUNNER" 2>/dev/null) || fail runner_missing
RG=$(id -g "$RUNNER") || fail runner_missing
[ "$RU" != 0 ] || fail runner_is_root
sudo -n -l -U "$RUNNER" 2>&1 | grep -q "not allowed" || fail runner_has_sudo
for kind in $(findmnt -rn -o FSTYPE); do
  case "$kind" in virtiofs|9p|fuse.sshfs|sshfs|nfs|nfs4|cifs|smb3) fail host_mount_present;; esac
done
[ -e /Users ] && fail host_users_tree_present
safe() {
  meta=$(stat -c '%u %a' "$1") || return 1
  owner=${meta% *}; mode=${meta#* }
  [ "$owner" = 0 ] || return 1
  case "$mode" in *[2367]?|*?[2367]) return 1;; esac
  return 0
}
OLDIFS=$IFS; IFS=:
for dir in $RUNTIME_PATH; do
  IFS=$OLDIFS
  [ -d "$dir" ] || fail "runtime_missing:$dir"
  top=$(dirname "$dir"); probe=$top
  while :; do
    safe "$probe" || fail "runtime_writable:$probe"
    [ "$probe" = / ] && break
    probe=$(dirname "$probe")
  done
  bad=$(find "$top" -xdev \( ! -user root -o -perm -g+w -o -perm -o+w \) ! -type l -print -quit 2>/dev/null)
  [ -z "$bad" ] || fail "runtime_writable:$bad"
  # Chaque lien est résolu puis vérifié jusqu'à la racine, noms à espaces compris.
  bad=$(find "$top" -xdev -type l -exec sh -c '
    for link; do
      probe=$(readlink -f "$link") || { echo "$link"; exit 0; }
      while :; do
        meta=$(stat -c "%u %a" "$probe") || { echo "$link"; exit 0; }
        [ "${meta% *}" = 0 ] || { echo "$link"; exit 0; }
        case "${meta#* }" in *[2367]?|*?[2367]) echo "$link"; exit 0;; esac
        [ "$probe" = / ] && break
        probe=$(dirname "$probe")
      done
    done' potato-verify-links {} + 2>/dev/null | head -n 1)
  [ -z "$bad" ] || fail "runtime_link_writable:$bad"
done
IFS=$OLDIFS
# Une seule vérification à la fois dans la VM : elles partagent l'utilisateur
# d'exécution, et le nettoyage de l'une ne doit jamais tuer l'autre.
install -d -m 0711 -o root -g root /var/lib/potato-verify || fail run_root
exec 9>/var/lib/potato-verify/.lock || fail lock
flock -w 45 9 || fail vm_busy
# Aucun processus d'une vérification précédente ne survit.
pkill -KILL -u "$RUNNER" 2>/dev/null; sleep 0.2
pgrep -u "$RUNNER" >/dev/null && fail runner_processes_survive
BASE=/var/lib/potato-verify/runs
install -d -m 0711 -o root -g root /var/lib/potato-verify "$BASE" || fail run_root
RUN=$(mktemp -d "$BASE/run.XXXXXXXX") || fail run_dir
trap 'pkill -KILL -u "$RUNNER" 2>/dev/null; rm -rf "$RUN"' EXIT INT TERM HUP
chmod 0711 "$RUN" || fail run_dir
install -d -m 0700 -o "$RU" -g "$RG" "$RUN/ws" || fail run_dir
# Les diagnostics de la copie (horloge de la VM en retard sur l'hôte, etc.) ne
# sont jamais mêlés à la sortie du candidat : ils repartent étiquetés du nonce.
setup_notes() {
  [ -s "$RUN/setup.err" ] && head -n 50 "$RUN/setup.err" | sed "s/^/POTATO_VM_SETUP:$NONCE:/" >&2
  rm -f "$RUN/setup.err"
}
setpriv --reuid="$RU" --regid="$RG" --clear-groups --no-new-privs \
  tar -x -f - -C "$RUN/ws" --no-same-owner 2>"$RUN/setup.err" \
  || { setup_notes; fail workspace_copy_failed; }
setup_notes
mkdir -p /var/folders || fail var_folders
FULL_PATH=__SYSTEM_PATH__
[ -n "$RUNTIME_PATH" ] && FULL_PATH="$RUNTIME_PATH:__SYSTEM_PATH__"
START=$(date +%s)
unshare --net --mount --pid --ipc --uts --fork --kill-child --mount-proc \
  --propagation private -- sh -c 9>&- '
  U=$1; G=$2; RUN=$3; FULL_PATH=$4; LIMIT=$5; LAUNCHER=$6; shift 6
  f() { printf "POTATO_VM_SETUP_FAILED:%s\n" "$1" >&2; exit 125; }
  mount -t tmpfs -o mode=0755 tmpfs /run || f mask_run
  mount -t tmpfs -o mode=0755 tmpfs /home || f mask_home
  mount -t tmpfs -o mode=0700 tmpfs /root || f mask_root
  mount -t tmpfs -o mode=1777 tmpfs /var/tmp || f mask_var_tmp
  mount -t tmpfs -o mode=1777 tmpfs /dev/shm || f mask_shm
  mount -t tmpfs -o mode=1777 tmpfs /tmp || f private_tmp
  mount -t tmpfs -o mode=0755 tmpfs /var/folders || f private_home
  mount -t sysfs sysfs /sys || f private_sysfs
  ip link set lo up || f loopback
  [ "$(ls /sys/class/net)" = "lo" ] || f network_not_isolated
  [ -z "$(ip -4 route show; ip -6 route show | grep -v "^::1 \|^fe80")" ] || f route_present
  H=/var/folders/potato/verify-home
  install -d -m 0755 /var/folders/potato || f private_home
  install -d -m 0700 -o "$U" -g "$G" "$H" "$H/T" "$H/cache" || f private_home
  cd "$RUN/ws" || f workspace_missing
  : > "$RUN/isolated" || f sentinel
  exec setpriv --reuid="$U" --regid="$G" --clear-groups --no-new-privs \
    --bounding-set=-all --inh-caps=-all \
    env -i PATH="$FULL_PATH" HOME="$H" TMPDIR="$H/T" XDG_CACHE_HOME="$H/cache" \
    LANG=C.UTF-8 LC_ALL=C.UTF-8 PYTHONDONTWRITEBYTECODE=1 \
    timeout -k 5 "$LIMIT" /usr/bin/python3 -I -c "$LAUNCHER" "$@" </dev/null
' potato-verify-isolated "$RU" "$RG" "$RUN" "$FULL_PATH" "$LIMIT" "$LAUNCHER" "$@"
RC=$?
END=$(date +%s)
[ -e "$RUN/isolated" ] || fail isolation_setup_failed
TIMED=0
if [ $((END - START)) -ge "$LIMIT" ] && { [ "$RC" = 124 ] || [ "$RC" = 137 ]; }; then TIMED=1; fi
pkill -KILL -u "$RUNNER" 2>/dev/null
printf 'POTATO_VM_STATUS:%s:%s:%s\n' "$NONCE" "$RC" "$TIMED" >&2
exit 0
""".replace("__RUNNER__", RUNNER_USER).replace("__SYSTEM_PATH__", SYSTEM_PATH)


@dataclass(frozen=True)
class VMInvocation:
    argv: list[str]
    nonce: str
    instance: str
    runtime: str


def build_invocation(
    config: VMConfig, limactl: str, recipe: VMRecipe, timeout_seconds: float,
) -> VMInvocation:
    if recipe.runtime not in config.runtimes:
        raise VMBackendError(f"runtime profile {recipe.runtime!r} is not approved")
    nonce = secrets.token_hex(12)
    limit = str(max(1, int(timeout_seconds)))
    argv = [
        limactl, "shell", "--workdir", "/", config.instance, "--",
        "sudo", "-n", "sh", "-c", REMOTE_SCRIPT, "potato-verify-exec",
        nonce, ":".join(config.runtimes[recipe.runtime]), limit, SECCOMP_LAUNCHER, "--",
        *recipe.command,
    ]
    return VMInvocation(argv, nonce, config.instance, recipe.runtime)


@dataclass(frozen=True)
class VMResult:
    returncode: int
    timed_out: bool
    stdout: str
    stderr: str
    # Diagnostics du script root avant la commande (copie du workspace) : jamais
    # une sortie du candidat, jamais une preuve de son résultat.
    setup_notes: tuple[str, ...] = ()


def interpret(invocation: VMInvocation, returncode: int, stdout: str, stderr: str
              ) -> VMResult:
    """Le statut fait foi seulement s'il vient du script root, en dernière ligne.

    La commande candidate ne connaît pas le nonce et meurt avant que le
    statut soit écrit : elle ne peut ni le forger, ni écrire après lui.
    """

    error = re.search(
        rf"^POTATO_VM_ERROR:{invocation.nonce}:(.+)$", stderr, flags=re.MULTILINE
    )
    if returncode == INFRA_EXIT and error:
        raise VMBackendError(f"verification VM refused to run: {error.group(1)}")
    lines = stderr.rstrip("\n").split("\n")
    status = re.fullmatch(
        rf"POTATO_VM_STATUS:{invocation.nonce}:(\d+):([01])", lines[-1] if lines else ""
    )
    if returncode != 0 or status is None:
        raise VMBackendError(
            f"verification VM did not report a trusted status (exit {returncode})"
        )
    # Seul le script root connaît le nonce : une ligne au bon préfixe vient de lui.
    prefix = f"POTATO_VM_SETUP:{invocation.nonce}:"
    notes = tuple(line[len(prefix):] for line in lines[:-1] if line.startswith(prefix))
    return VMResult(
        returncode=int(status.group(1)),
        timed_out=status.group(2) == "1",
        stdout=stdout,
        stderr="\n".join(line for line in lines[:-1] if not line.startswith(prefix)),
        setup_notes=notes,
    )
