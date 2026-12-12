"""VM isolée des agents Potato : ``potato-agents`` (Lima, Debian 13, Apple vz).

Commandes (``python3 agents_vm.py <commande>``) :

* ``preflight`` — espace disque, prérequis, image, port SSH ; ne modifie rien ;
* ``up`` — prévol, UNE approbation humaine du plan, création, durcissement,
  installation vérifiée de Claude Code et Codex, zones Cursor/ORCA, validation ;
* ``configure`` — rejoue le durcissement (idempotent) et la config SSH du Mac ;
* ``validate`` — tente les contournements en tant qu'agent, contrôle le Mac ;
* ``install <capacité>`` / ``allow-exec <zone>`` — via la porte (approbation) ;
* ``stop`` — arrête la VM ; ``recover [--delete]`` — arrêt sûr, suppression
  seulement de NOTRE VM (marqueur) et après approbation.

Garanties sur les VM existantes : chaque appel à ``limactl`` passe par
``Limactl``, qui n'accepte qu'une liste fermée de verbes et le seul nom
``potato-agents`` ; aucun verbe touchant le cache ou une autre instance
(``prune``, ``factory-reset``, ``rename``, ``edit``, ``clone``…) n'existe ici.
Les autres VM sont photographiées avant et comparées après ``up``.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

import agents_vm_gate as gate

NAME = "potato-agents"
CONFIG_DIR = gate.CONFIG_DIR
TEMPLATE = CONFIG_DIR / "potato-agents.yaml"
STATE_DIR = Path.home() / ".potato-agents"
SSH_PORT = 60222
DISK_MAX_GIB = 20          # plafond du disque creux (potato-agents.yaml)
RESERVE_GIB = 10           # marge laissée à macOS même si le disque de la VM est plein
IMAGE_GIB = 0.4            # téléchargement de l'image si elle n'est pas en cache
GIB = 1024 ** 3
_VERBS = {"list", "validate", "create", "start", "stop", "shell", "delete", "--version"}
_FORBIDDEN = {"prune", "factory-reset", "rename", "edit", "clone", "cache", "snapshot",
              "--force", "-f", "--all", "--tty"}


class AgentsVMError(Exception):
    pass


# --- Seul passage vers limactl --------------------------------------------------------

class Limactl:
    """Enveloppe fermée : verbes listés, instance unique ``potato-agents``."""

    def __init__(self, binary: str = "limactl", runner: Callable[..., Any] = subprocess.run,
                 env: dict[str, str] | None = None) -> None:
        self.binary, self.runner, self.env = binary, runner, env

    def _call(self, argv: Sequence[str], *, stdin: str | None = None, timeout: float = 1800,
              check: bool = True) -> subprocess.CompletedProcess:
        argv = list(argv)
        verb = argv[0] if argv else ""
        if verb not in _VERBS or _FORBIDDEN.intersection(argv):
            raise AgentsVMError(f"appel limactl refusé : {argv}")
        if verb in {"create", "start", "stop", "shell", "delete"}:
            names = [a for a in argv[1:] if not a.startswith("-") and a != "--"]
            target = names[0] if verb != "create" else None
            if verb == "create" and f"--name={NAME}" not in argv:
                raise AgentsVMError("create sans --name=potato-agents refusé")
            if target is not None and target != NAME:
                raise AgentsVMError(f"instance refusée : {target!r} (seule {NAME} est permise)")
        if verb == "delete" and argv[1:] != [NAME]:
            raise AgentsVMError("delete n'accepte que potato-agents, sans option")
        result = self.runner([self.binary, "--tty=false", *argv] if verb != "--version"
                             else [self.binary, *argv],
                             input=stdin, capture_output=True, text=True, timeout=timeout,
                             env=self.env)
        if check and result.returncode != 0:
            raise AgentsVMError(f"limactl {verb} a échoué ({result.returncode}) : "
                                f"{(result.stderr or '')[-800:]}")
        return result

    def instances(self) -> dict[str, dict[str, Any]]:
        out = self._call(["list", "--json"]).stdout
        rows = [json.loads(line) for line in out.splitlines() if line.strip()]
        return {row["name"]: row for row in rows}

    def version(self) -> str:
        return self._call(["--version"]).stdout.strip()

    def validate(self, template: Path) -> None:
        self._call(["validate", str(template)])

    def create(self, template: Path) -> None:
        self._call(["create", f"--name={NAME}", str(template)])

    def start(self) -> None:
        self._call(["start", NAME])

    def stop(self) -> None:
        self._call(["stop", NAME])

    def delete(self) -> None:
        self._call(["delete", NAME])

    def root(self, script: str, *args: str, timeout: float = 1800, check: bool = True):
        """Script bash exécuté en root via l'utilisateur administrateur Lima."""
        return self._call(["shell", "--workdir=/", NAME, "sudo", "bash", "-s", "--", *args],
                          stdin=script, timeout=timeout, check=check)


# --- État local (Mac) -----------------------------------------------------------------

def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def marker_path(state: Path) -> Path:
    return state / "owner.json"


def write_marker(state: Path, instance: dict[str, Any]) -> None:
    lima_yaml = Path(instance["dir"]) / "lima.yaml"
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    marker_path(state).write_text(json.dumps({
        "name": NAME, "dir": instance["dir"], "lima_yaml_sha256": _sha256(lima_yaml),
        "created": time.strftime("%Y-%m-%dT%H:%M:%S")}, indent=1))


def is_ours(state: Path, instance: dict[str, Any] | None) -> bool:
    """Notre VM : même nom, même dossier, même configuration qu'à la création."""
    if not instance or instance.get("name") != NAME or not marker_path(state).is_file():
        return False
    marker = json.loads(marker_path(state).read_text())
    lima_yaml = Path(instance.get("dir", "")) / "lima.yaml"
    return (marker.get("dir") == instance.get("dir") and lima_yaml.is_file()
            and marker.get("lima_yaml_sha256") == _sha256(lima_yaml))


def snapshot_others(instances: dict[str, dict[str, Any]]) -> dict[str, Any]:
    return {name: {"status": row.get("status"), "dir": row.get("dir")}
            for name, row in sorted(instances.items()) if name != NAME}


def ensure_ssh_key(state: Path) -> Path:
    key = state / "ssh" / "id_ed25519"
    if not key.is_file():
        key.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C",
                        "potato-agents", "-f", str(key)], check=True)
    return key


def write_ssh_config(state: Path, host_key: str, port: int = SSH_PORT) -> Path:
    ssh = state / "ssh"
    (ssh / "known_hosts").write_text(f"[127.0.0.1]:{port} {host_key.strip()}\n")
    config = ssh / "config"
    config.write_text(
        "# Hôte potato-agents pour Cursor Remote-SSH, ORCA et ssh (aucune clé du Mac).\n"
        "Host potato-agents\n"
        "  HostName 127.0.0.1\n"
        f"  Port {port}\n"
        "  User agent\n"
        f"  IdentityFile {ssh / 'id_ed25519'}\n"
        "  IdentitiesOnly yes\n"
        "  IdentityAgent none\n"
        "  ForwardAgent no\n"
        "  ForwardX11 no\n"
        "  PermitLocalCommand no\n"
        "  StrictHostKeyChecking yes\n"
        f"  UserKnownHostsFile {ssh / 'known_hosts'}\n")
    config.chmod(0o600)
    return config


# --- Prévol ---------------------------------------------------------------------------

@dataclass
class Preflight:
    checks: list[tuple[str, bool, str]] = field(default_factory=list)
    required_gib: float = 0.0
    free_gib: float = 0.0

    def add(self, name: str, ok: bool, detail: str = "") -> None:
        self.checks.append((name, ok, detail))

    @property
    def ok(self) -> bool:
        return all(ok for _, ok, _ in self.checks)

    def render(self) -> str:
        lines = [f"{'OK ' if ok else 'NON'} {name}{' — ' + detail if detail else ''}"
                 for name, ok, detail in self.checks]
        lines.append(f"Espace : {self.free_gib:.1f} Gio libres, {self.required_gib:.1f} Gio "
                     f"exigés ({DISK_MAX_GIB} disque max + {RESERVE_GIB} marge macOS"
                     f"{' + image' if self.required_gib > DISK_MAX_GIB + RESERVE_GIB else ''})")
        lines.append("PRÉVOL : " + ("OK" if self.ok else "NON — rien n'a été créé"))
        return "\n".join(lines)


def image_cached(cache_dir: Path, template: Path = TEMPLATE) -> bool:
    url = next((line.split('"')[1] for line in template.read_text().splitlines()
                if line.strip().startswith("- location:")), "")
    digest = hashlib.sha256(url.encode()).hexdigest()
    return (cache_dir / "download" / "by-url-sha256" / digest / "data").is_file()


def port_free(port: int) -> bool:
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def preflight(lima: Limactl, *, disk_path: Path, cache_dir: Path, state: Path,
              port_check: Callable[[int], bool] = port_free) -> Preflight:
    report = Preflight()
    report.add("Mac Apple Silicon", platform.system() == "Darwin" and platform.machine() == "arm64",
               f"{platform.system()} {platform.machine()}")
    try:
        version = lima.version()
        major = int(version.split()[-1].split(".")[0])
        report.add("Lima ≥ 2.0", major >= 2, version)
    except (AgentsVMError, ValueError, IndexError, OSError) as exc:
        report.add("Lima ≥ 2.0", False, str(exc))
        return report
    for tool in ("ssh", "ssh-keygen"):
        report.add(f"outil {tool}", shutil.which(tool) is not None)
    try:
        lima.validate(TEMPLATE)
        report.add("modèle Lima valide", True)
    except AgentsVMError as exc:
        report.add("modèle Lima valide", False, str(exc))
    try:
        gate.load_manifest()
        report.add("manifeste des capacités", True)
    except (gate.GateError, ValueError, OSError) as exc:
        report.add("manifeste des capacités", False, str(exc))
    instances = lima.instances()
    existing = instances.get(NAME)
    report.add(f"{NAME} absente (ou déjà la nôtre)", existing is None or is_ours(state, existing),
               "existe déjà et n'a pas notre marqueur" if existing and not is_ours(state, existing)
               else "")
    report.add(f"port SSH {SSH_PORT} libre", existing is not None or port_check(SSH_PORT))
    cached = image_cached(cache_dir)
    report.required_gib = DISK_MAX_GIB + RESERVE_GIB + (0 if cached else IMAGE_GIB)
    report.free_gib = shutil.disk_usage(disk_path).free / GIB
    report.add("image Debian en cache", True, "oui" if cached else f"non : +{IMAGE_GIB} Gio")
    report.add("espace disque suffisant", report.free_gib >= report.required_gib,
               f"{report.free_gib:.1f} / {report.required_gib:.1f} Gio")
    return report


# --- Commandes ------------------------------------------------------------------------

@dataclass
class Context:
    lima: Limactl
    state: Path = STATE_DIR
    approver: gate.Approver | None = None
    approver_label: str = ""
    lima_home: Path = Path(os.environ.get("LIMA_HOME", Path.home() / ".lima"))
    cache_dir: Path = Path.home() / "Library" / "Caches" / "lima"
    out: Callable[[str], None] = print
    ssh_runner: Callable[..., Any] = subprocess.run

    def approve(self, text: str) -> None:
        if self.approver is None:
            self.approver, self.approver_label = gate.default_approver()
        self.out(f"Approbation demandée par : {self.approver_label or 'approbateur fourni'}")
        gate.approve(text, self.approver)


def plan_text(manifest: dict[str, Any], create: bool) -> str:
    plan = manifest["default_plan"]
    caps = manifest["capabilities"]
    lines = [f"{'Créer' if create else 'Reconfigurer'} la VM {NAME} (Debian 13, 4 CPU, 4 Gio, "
             f"disque creux ≤ {DISK_MAX_GIB} Gio), sans dossier partagé ni port publié.",
             "Durcir : agent sans sudo, noexec, pare-feu (Mac et réseau local bloqués), SSH limité.",
             "Installer (empreinte SHA-512 vérifiée dans la VM) :"]
    lines += [f"  - {name} {caps[name]['version']} (~{caps[name].get('approx_mib', '?')} Mio)"
              for name in plan["capabilities"]]
    lines.append("Zones d'exécution autorisées : " + ", ".join(
        manifest["exec_zones"][key] for key in plan["exec_zones"]))
    return "\n".join(lines)


def provision(ctx: Context) -> None:
    key = ensure_ssh_key(ctx.state)
    pub = base64.b64encode(key.with_suffix(".pub").read_bytes()).decode()
    result = ctx.lima.root((CONFIG_DIR / "provision.sh").read_text(), pub)
    ctx.out(result.stdout.strip().splitlines()[-1] if result.stdout.strip() else "provision: ?")
    host_key = ctx.lima.root("cat /etc/ssh/ssh_host_ed25519_key.pub").stdout
    if not host_key.startswith("ssh-ed25519 "):
        raise AgentsVMError("clé d'hôte SSH de la VM illisible")
    config = write_ssh_config(ctx.state, host_key)
    ctx.out(f"Configuration SSH : {config}")


def mac_side_checks(ctx: Context) -> list[tuple[str, bool]]:
    """Ce que seul le Mac peut vérifier : SSH tel que Cursor et ORCA l'utiliseront."""
    config = str(ctx.state / "ssh" / "config")

    def ssh(*args: str) -> bool:
        try:
            return ctx.ssh_runner(["ssh", "-F", config, "-o", "BatchMode=yes",
                                   "-o", "ConnectTimeout=15", *args], capture_output=True,
                                  text=True, timeout=60).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    admin = os.environ.get("USER", "")
    return [
        ("ssh-agent-login", ssh("potato-agents", "true")),
        ("ssh-no-agent-forwarding", ssh("-A", "-o", "IdentityAgent=SSH_AUTH_SOCK",
                                        "potato-agents", 'test -z "$SSH_AUTH_SOCK"')),
        ("ssh-no-remote-forward", not ssh("-o", "ExitOnForwardFailure=yes", "-R",
                                          "127.0.0.1:60999:127.0.0.1:22", "potato-agents", "true")),
        ("ssh-agent-key-not-admin", not admin or not ssh("-l", admin, "potato-agents", "true")),
    ]


def validate(ctx: Context) -> bool:
    result = ctx.lima.root((CONFIG_DIR / "validate.sh").read_text(), check=False, timeout=900)
    lines = [line for line in result.stdout.splitlines() if line[:4] in ("PASS", "FAIL")]
    mac = mac_side_checks(ctx)
    lines += [f"{'PASS' if ok else 'FAIL'} {name}" for name, ok in mac]
    failures = [line for line in lines if line.startswith("FAIL")]
    ok = result.returncode == 0 and not failures and bool(lines)
    reports = ctx.state / "reports"
    reports.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = reports / f"validate-{time.strftime('%Y%m%d-%H%M%S')}.txt"
    path.write_text("\n".join(lines) + f"\nRESULT {'PASS' if ok else 'FAIL'}\n")
    for line in failures:
        ctx.out(line)
    ctx.out(f"VALIDATION : {'PASS' if ok else 'FAIL'} — {len(lines) - len(failures)}/"
            f"{len(lines)} contrôles ; détail : {path}")
    return ok


def _safe_stop(ctx: Context) -> None:
    try:
        row = ctx.lima.instances().get(NAME)
        if row and row.get("status") == "Running" and is_ours(ctx.state, row):
            ctx.lima.stop()
            ctx.out(f"{NAME} arrêtée (rien supprimé).")
    except AgentsVMError as exc:
        ctx.out(f"Arrêt impossible : {exc}")


def cmd_up(ctx: Context) -> int:
    report = preflight(ctx.lima, disk_path=ctx.lima_home.parent if not ctx.lima_home.exists()
                       else ctx.lima_home, cache_dir=ctx.cache_dir, state=ctx.state)
    ctx.out(report.render())
    if not report.ok:
        return 1
    instances = ctx.lima.instances()
    before = snapshot_others(instances)
    manifest = gate.load_manifest()
    existing = instances.get(NAME)
    ctx.approve(plan_text(manifest, create=existing is None))
    ok = False
    try:
        if existing is None:
            ctx.lima.create(TEMPLATE)
            write_marker(ctx.state, ctx.lima.instances()[NAME])
        if ctx.lima.instances()[NAME].get("status") != "Running":
            ctx.lima.start()
        provision(ctx)
        for key in manifest["default_plan"]["exec_zones"]:
            ctx.out(ctx.lima.root(gate.exec_zone_script(manifest["exec_zones"][key])).stdout.strip())
        for name in manifest["default_plan"]["capabilities"]:
            ctx.out(ctx.lima.root(gate.install_script(name, manifest), timeout=1800).stdout.strip())
        ok = validate(ctx)
    except (AgentsVMError, gate.GateError, OSError, subprocess.SubprocessError) as exc:
        ctx.out(f"ÉCHEC : {exc}")
    finally:
        after = snapshot_others(ctx.lima.instances())
        if after != before:
            ctx.out(f"ALERTE : autres VM modifiées ? avant={before} après={after}")
            ok = False
        else:
            ctx.out(f"Autres VM inchangées : {', '.join(before) or 'aucune'}")
    if not ok:
        _safe_stop(ctx)
        ctx.out(f"Récupération : python3 agents_vm.py recover (arrêt) ou recover --delete "
                f"(supprime SEULEMENT {NAME}, après approbation), puis relancer up.")
        return 1
    ctx.out(f"PRÊT : ssh -F {ctx.state / 'ssh' / 'config'} potato-agents")
    return 0


def cmd_install(ctx: Context, name: str) -> int:
    manifest = gate.load_manifest()
    script = gate.install_script(name, manifest)
    cap = manifest["capabilities"][name]
    ctx.approve(f"Installer {name} {cap['version']} dans {NAME} (empreinte vérifiée).")
    ctx.out(ctx.lima.root(script).stdout.strip())
    return 0 if validate(ctx) else 1


def cmd_allow_exec(ctx: Context, zone: str) -> int:
    script = gate.exec_zone_script(zone)
    ctx.approve(f"Autoriser l'exécution de programmes dans {zone} ({NAME}).")
    ctx.out(ctx.lima.root(script).stdout.strip())
    return 0 if validate(ctx) else 1


def cmd_recover(ctx: Context, delete: bool) -> int:
    row = ctx.lima.instances().get(NAME)
    if row is None:
        ctx.out(f"{NAME} n'existe pas : rien à faire.")
        marker_path(ctx.state).unlink(missing_ok=True)
        return 0
    if not is_ours(ctx.state, row):
        ctx.out(f"REFUS : {NAME} n'a pas notre marqueur ; elle n'est pas touchée.")
        return 1
    _safe_stop(ctx)
    if delete:
        ctx.approve(f"Supprimer DÉFINITIVEMENT la VM {NAME} ({row.get('dir')}). "
                    "Aucune autre VM ni le cache Lima ne sont touchés.")
        ctx.lima.delete()
        marker_path(ctx.state).unlink(missing_ok=True)
        ctx.out(f"{NAME} supprimée.")
    return 0


def main(argv: Sequence[str] | None = None, ctx: Context | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agents_vm.py", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("preflight", "up", "configure", "validate", "stop"):
        sub.add_parser(name)
    sub.add_parser("install").add_argument("capability")
    sub.add_parser("allow-exec").add_argument("zone")
    sub.add_parser("recover").add_argument("--delete", action="store_true")
    options = parser.parse_args(argv)
    ctx = ctx or Context(lima=Limactl())
    try:
        if options.command == "preflight":
            report = preflight(ctx.lima, disk_path=ctx.lima_home if ctx.lima_home.exists()
                               else ctx.lima_home.parent, cache_dir=ctx.cache_dir, state=ctx.state)
            ctx.out(report.render())
            return 0 if report.ok else 1
        if options.command == "up":
            return cmd_up(ctx)
        row = ctx.lima.instances().get(NAME)
        if options.command == "recover":
            return cmd_recover(ctx, options.delete)
        if not is_ours(ctx.state, row):
            ctx.out(f"{NAME} absente ou sans notre marqueur : lancer d'abord « up ».")
            return 1
        if options.command == "stop":
            _safe_stop(ctx)
            return 0
        if options.command == "configure":
            ctx.approve(plan_text(gate.load_manifest(), create=False))
            provision(ctx)
            return 0 if validate(ctx) else 1
        if options.command == "validate":
            return 0 if validate(ctx) else 1
        if options.command == "install":
            return cmd_install(ctx, options.capability)
        return cmd_allow_exec(ctx, options.zone)
    except (AgentsVMError, gate.GateError) as exc:
        ctx.out(f"REFUS / ÉCHEC : {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
