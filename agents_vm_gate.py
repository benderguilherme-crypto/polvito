"""Porte de confiance de la VM potato-agents, côté Mac.

Les agents tournent DANS la VM, sans sudo, sans accès réseau au Mac, sans dossier
partagé : ils ne peuvent ni joindre cette porte, ni lire le manifeste, ni ouvrir
une session administrateur Lima. Seule la porte installe, avec :

1. une capacité figée dans ``config/agents-vm/capabilities.json`` (version,
   adresses, empreintes SHA-512) ou une zone d'exécution déclarée ;
2. une approbation humaine hors de portée des agents : Touch ID quand la porte
   Potato est activée (``potato_gate``), sinon un code aléatoire lu sur le
   terminal de contrôle (``/dev/tty``), jamais sur l'entrée standard ;
3. un script root calculé ici (aucun texte venant de la VM), qui télécharge,
   VÉRIFIE l'empreinte dans la VM avant d'extraire, installe sous
   ``/opt/potato-tools`` (root, non inscriptible) et inscrit l'empreinte de
   l'exécutable dans le registre ``/etc/potato-agents/capabilities.json``.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shlex
from pathlib import Path
from typing import Any, Callable, Mapping

CONFIG_DIR = Path(__file__).resolve().parent / "config" / "agents-vm"
MANIFEST_FORMAT = "potato-agents-capabilities-1"
TOOLS_ROOT = "/opt/potato-tools"
LEDGER = "/etc/potato-agents/capabilities.json"
_CAP_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")
_VERSION = re.compile(r"^[0-9A-Za-z.+-]{1,40}$")
_HEX512 = re.compile(r"^[0-9a-f]{128}$")
_REL = re.compile(r"^(\.|[A-Za-z0-9@._-]+(/[A-Za-z0-9@._-]+)*)$")
_ZONE = re.compile(r"^(/home/agent/\.(cursor-server|vscode-server|orca-remote)|/work/[a-z0-9][a-z0-9-]{0,40})$")
# Variables posées par des agents connus : défense en profondeur, pas une garantie.
AGENT_ENV_MARKERS = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CODEX_SANDBOX",
                     "CODEX_SANDBOX_NETWORK_DISABLED", "CURSOR_AGENT", "CURSOR_TRACE_ID")

Approver = Callable[[str], bool]


class GateError(Exception):
    """La porte refuse : rien n'a été exécuté dans la VM."""


# --- Manifeste ------------------------------------------------------------------------

def load_manifest(path: Path | None = None) -> dict[str, Any]:
    path = Path(path or CONFIG_DIR / "capabilities.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    problems = manifest_problems(data)
    if problems:
        raise GateError("manifeste refusé : " + "; ".join(problems))
    return data


def manifest_problems(data: Mapping[str, Any]) -> list[str]:
    """Tout ce qui finira dans un script root doit avoir une forme sûre."""

    problems: list[str] = []
    if data.get("format") != MANIFEST_FORMAT:
        problems.append("format inconnu")
    for name, cap in (data.get("capabilities") or {}).items():
        if not _CAP_NAME.match(name):
            problems.append(f"nom invalide {name!r}")
            continue
        if not _VERSION.match(str(cap.get("version", ""))):
            problems.append(f"{name}: version invalide")
        archives = cap.get("archives") or []
        if not archives:
            problems.append(f"{name}: aucune archive")
        for archive in archives:
            if not str(archive.get("url", "")).startswith("https://registry.npmjs.org/") \
                    or any(c in archive["url"] for c in " '\"`$\\;\n"):
                problems.append(f"{name}: adresse hors registre de confiance")
            if not _HEX512.match(str(archive.get("sha512", ""))):
                problems.append(f"{name}: empreinte SHA-512 absente ou invalide")
            if not _REL.match(str(archive.get("into", ""))) or ".." in archive["into"]:
                problems.append(f"{name}: destination invalide")
        for entry, spec in (cap.get("entries") or {}).items():
            if not _CAP_NAME.match(entry) or spec.get("kind") not in ("binary", "node") \
                    or not _REL.match(str(spec.get("path", ""))) or ".." in spec["path"]:
                problems.append(f"{name}: commande {entry!r} invalide")
        if not cap.get("entries"):
            problems.append(f"{name}: aucune commande")
    for key, zone in (data.get("exec_zones") or {}).items():
        if not _ZONE.match(str(zone)):
            problems.append(f"zone {key!r} invalide")
    plan = data.get("default_plan") or {}
    for name in plan.get("capabilities", []):
        if name not in (data.get("capabilities") or {}):
            problems.append(f"plan: capacité inconnue {name!r}")
    for key in plan.get("exec_zones", []):
        if key not in (data.get("exec_zones") or {}):
            problems.append(f"plan: zone inconnue {key!r}")
    return problems


# --- Scripts root calculés par la porte ------------------------------------------------

def install_script(name: str, manifest: Mapping[str, Any]) -> str:
    cap = (manifest.get("capabilities") or {}).get(name)
    if cap is None:
        raise GateError(f"capacité non approuvée : {name!r} n'est pas dans le manifeste")
    q = shlex.quote
    dest = f"{TOOLS_ROOT}/{name}/{cap['version']}"
    lines = [
        "set -euo pipefail", "umask 022",
        f"DEST={q(dest)}",
        'WORK="$(mktemp -d /root/potato-install.XXXXXX)"',
        'trap \'rm -rf "$WORK" "$DEST.partial"\' EXIT',
        'rm -rf "$DEST.partial"; install -d -m 0755 "$DEST.partial"',
    ]
    for index, archive in enumerate(cap["archives"]):
        tgz = f'"$WORK/a{index}.tgz"'
        into = f'"$DEST.partial"/{q(archive["into"])}'
        lines += [
            f"curl -fsSL --proto =https --tlsv1.2 --max-time 600 -o {tgz} {q(archive['url'])}",
            # Vérifiée AVANT toute extraction : une archive différente n'est jamais ouverte.
            f"echo {q(archive['sha512'] + '  ')}{tgz} | sha512sum -c --quiet -",
            f"install -d -m 0755 {into}",
            f"tar -xzf {tgz} --no-same-owner --strip-components=1 -C {into}",
        ]
    lines += [
        'chown -R root:root "$DEST.partial"; chmod -R go-w "$DEST.partial"',
        'rm -rf "$DEST"; mv "$DEST.partial" "$DEST"',
    ]
    entries: dict[str, str] = {}
    for entry, spec in cap["entries"].items():
        target = f"/usr/local/bin/{entry}"
        if spec["kind"] == "binary":
            lines += [f'test -f "$DEST"/{q(spec["path"])}',
                      f'chmod 0755 "$DEST"/{q(spec["path"])}',
                      f'ln -sfn "$DEST"/{q(spec["path"])} {q(target)}']
        else:
            lines += [f'test -f "$DEST"/{q(spec["path"])}',
                      f"printf '#!/bin/sh\\nexec /usr/bin/node %s \"$@\"\\n' "
                      f'"$DEST"/{q(spec["path"])} > {q(target)}',
                      f"chmod 0755 {q(target)}"]
        entries[entry] = target
    record = json.dumps({"name": name, "version": cap["version"], "entries": entries})
    lines += [
        f"python3 - {q(LEDGER)} {q(record)} <<'PY'",
        "import hashlib, json, os, sys",
        "path, record = sys.argv[1], json.loads(sys.argv[2])",
        "ledger = json.load(open(path)) if os.path.exists(path) else {'installed': {}}",
        "entries = {}",
        "for entry, target in record['entries'].items():",
        "    real = os.path.realpath(target)",
        "    entries[entry] = {'path': target, 'sha256': hashlib.sha256(open(real, 'rb').read()).hexdigest()}",
        "ledger.setdefault('installed', {})[record['name']] = {'version': record['version'], 'entries': entries}",
        "tmp = path + '.tmp'",
        "json.dump(ledger, open(tmp, 'w'), indent=1)",
        "os.chmod(tmp, 0o644); os.replace(tmp, path)",
        "PY",
        f"echo {q('installé : ' + name + ' ' + cap['version'])}",
    ]
    return "\n".join(lines) + "\n"


def exec_zone_script(zone: str) -> str:
    """Ajoute une zone d'exécution approuvée (montage lié, source root-only)."""

    if not _ZONE.match(zone):
        raise GateError(f"zone d'exécution refusée : {zone!r}")
    q = shlex.quote
    src = "/var/lib/potato-agents/exec/" + zone.replace("/", "_")
    line = f"{src} {zone} none bind,nosuid,nodev,noauto 0 0"
    return "\n".join([
        "set -euo pipefail",
        f"ZONE={q(zone)}; SRC={q(src)}; LINE={q(line)}",
        "grep -qxF \"$ZONE\" /etc/potato-agents/exec-zones || echo \"$ZONE\" >> /etc/potato-agents/exec-zones",
        "grep -qxF \"$LINE\" /etc/fstab || sed -i \"/^# <<< potato-agents\\$/i $LINE\" /etc/fstab",
        # Montage par le script root de la VM : parent verrouillé, lien refusé, cible
        # jamais donnée à l'agent, résultat vérifié (voir provision.sh).
        "/etc/potato-agents/mount-zones.sh",
        'echo "zone approuvée : $ZONE"',
    ]) + "\n"


# --- Approbation humaine ----------------------------------------------------------------

def agent_environment(env: Mapping[str, str] | None = None) -> list[str]:
    env = os.environ if env is None else env
    return [name for name in AGENT_ENV_MARKERS if env.get(name)]


class TTYCodeApprover:
    """Code à 6 chiffres affiché et relu sur /dev/tty (pas l'entrée standard)."""

    def __init__(self, tty_path: str = "/dev/tty") -> None:
        self.tty_path = tty_path

    def __call__(self, text: str) -> bool:
        try:
            tty = open(self.tty_path, "r+", encoding="utf-8")
        except OSError:
            return False  # aucun terminal de contrôle : un programme ne peut pas approuver
        with tty:
            if not tty.isatty():
                return False
            code = f"{secrets.randbelow(10**6):06d}"
            tty.write(f"\n=== APPROBATION POTATO-AGENTS ===\n{text}\n\n"
                      f"Pour approuver, tape ce code : {code}\n> ")
            tty.flush()
            return tty.readline().strip() == code


def default_approver(gate_dir: Path | None = None) -> tuple[Approver, str]:
    """Touch ID si la porte Potato est activée et intacte, sinon le code terminal."""

    from potato_gate import DEFAULT_GATE_DIR, MANIFEST, TouchIDApprover, manifest_intact

    gate_dir = Path(gate_dir or DEFAULT_GATE_DIR)
    helper = gate_dir / "touchid"
    if helper.is_file() and (gate_dir / MANIFEST).is_file():
        intact, _ = manifest_intact(gate_dir)
        expected = json.loads((gate_dir / MANIFEST).read_text()).get("touchid")
        if intact and expected:
            return TouchIDApprover(helper, expected), "Touch ID (porte Potato activée)"
    return TTYCodeApprover(), "code sur le terminal de contrôle (porte Touch ID non activée)"


def approve(text: str, approver: Approver, env: Mapping[str, str] | None = None) -> None:
    markers = agent_environment(env)
    if markers:
        raise GateError("refusé : lancé depuis un agent (" + ", ".join(markers) + ")")
    if not approver(text):
        raise GateError("refusé : approbation humaine absente ou incorrecte")
