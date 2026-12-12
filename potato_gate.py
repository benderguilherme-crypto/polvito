"""Porte de confiance d'installation (V5 lot 3) : hors du confinement des agents, sous le
compte de l'utilisateur, sans droits root. Elle seule installe.

Chemin d'une demande : un agent (confiné, agent_confinement) dépose une DEMANDE dans la
boîte ``~/.potato-gate/inbox`` — un nom de formule et un texte libre, rien d'autre ne
compte. La porte :

1. ne lit que la formule ; elle doit figurer dans SA copie figée du catalogue de
   confiance (dossier de la porte, non inscriptible par un agent confiné) ;
2. calcule elle-même l'opération exacte (gestionnaire, empreinte, version, dépendances,
   préfixe, réseau) et l'affiche dans la demande d'approbation ;
3. demande l'approbation à l'``approver`` : en réel, Touch ID biométrique seul
   (aucun bouton à cliquer, aucun mot de passe à taper) affiché par un assistant de la
   porte ; dans les tests, une approbation simulée ;
4. revérifie le gestionnaire juste avant, puis installe dans le confinement
   ``install_profile`` (le code tiers ne lit ni documents, ni secrets, ni projets) ;
5. vérifie l'installation et écrit le résultat dans ``outbox``.

Une approbation ne vaut que pour l'opération calculée en mémoire et affichée, une seule
fois, immédiatement (aucun fichier entre l'approbation et l'exécution) ; les demandes sont
traitées une à une. Une demande trop vieille, annulée (fichier ``<id>.cancel``) ou au-delà
du plafond de demandes par heure est refusée sans rien afficher. Le résultat écrit dans
``outbox`` n'est qu'une information : Potato refait le plan et revérifie l'outil.

État de ce lot : la porte n'accepte que des préfixes jetables (tool_install) ; aucune
porte n'est installée ni lancée sur la machine (voir ``activation_plan``).
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

DEFAULT_GATE_DIR = Path.home() / "Library" / "Application Support" / "PotatoGate"
DEFAULT_SPOOL = Path.home() / ".potato-gate"
REQUEST_FORMAT = "potato-gate-request-1"
REQUEST_ID = re.compile(r"^[a-f0-9]{16}$")
MAX_REQUEST_BYTES = 16_384
REQUEST_TTL = 900.0
MAX_PROMPTS_PER_HOUR = 5
HEARTBEAT_SECONDS = 30.0

TOUCHID_SWIFT = r'''
import Foundation
import LocalAuthentication
// Assistant de la porte : Touch ID biométrique seul, texte fourni par la porte.
let context = LAContext()
context.localizedFallbackTitle = ""          // pas de « Utiliser le mot de passe »
let reason = CommandLine.arguments.dropFirst().joined(separator: " ")
var approved = false
let done = DispatchSemaphore(value: 0)
var problem: NSError?
guard context.canEvaluatePolicy(.deviceOwnerAuthenticationWithBiometrics, error: &problem) else {
    exit(3)
}
context.evaluatePolicy(.deviceOwnerAuthenticationWithBiometrics, localizedReason: reason) { ok, _ in
    approved = ok
    done.signal()
}
done.wait()
exit(approved ? 0 : 1)
'''


class TouchIDApprover:
    """Approbation réelle : l'assistant compilé dans le dossier de la porte."""

    def __init__(self, helper: Path, expected_sha256: str) -> None:
        self.helper, self.expected = Path(helper), expected_sha256

    def __call__(self, text: str) -> bool:
        from tool_install import _sha256

        if not self.helper.is_file() or _sha256(self.helper) != self.expected:
            return False  # assistant absent ou modifié : rien n'est approuvé
        reason = "Potato veut installer : " + " ".join(text.split())[:400]
        try:
            return subprocess.run([str(self.helper), reason], timeout=120).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False


def operation_text(operation: Mapping[str, Any], prefix: Path) -> str:
    """Uniquement ce que la porte a calculé : aucun texte fourni par l'agent (il pourrait
    rassurer à tort)."""

    deps = ", ".join(operation["dependencies"]) or "aucune"
    return (f"{operation['formula']} {operation['version']} (dépendances : {deps}) dans "
            f"{prefix}, par {operation['manager']} (empreinte "
            f"{operation['manager_sha256'][:12]}), réseau "
            f"{'permis' if operation['network'] else 'refusé'}")


MANIFEST = "manifest.json"


def freeze_manifest(gate_dir: Path) -> dict[str, str]:
    """Empreintes de la copie protégée (à l'activation)."""

    from tool_install import _sha256

    files = {str(path.relative_to(gate_dir)): _sha256(path)
             for path in sorted(gate_dir.rglob("*"))
             if path.is_file() and path.suffix in {".py", ".json"} and path.name != MANIFEST
             and "home" not in path.relative_to(gate_dir).parts
             and "runtime" not in path.relative_to(gate_dir).parts}
    (gate_dir / MANIFEST).write_text(json.dumps(files, indent=1, sort_keys=True))
    return files


def manifest_intact(gate_dir: Path) -> tuple[bool, str]:
    """La porte ne sert que si sa copie est exactement celle qui a été figée."""

    from tool_install import _sha256

    try:
        expected = json.loads((gate_dir / MANIFEST).read_text())
    except (OSError, ValueError):
        return False, "empreintes de la porte absentes"
    current = {str(path.relative_to(gate_dir)) for path in gate_dir.rglob("*")
               if path.is_file() and path.suffix in {".py", ".json"} and path.name != MANIFEST
               and "home" not in path.relative_to(gate_dir).parts
               and "runtime" not in path.relative_to(gate_dir).parts}
    if current != set(expected):
        return False, "fichiers ajoutés ou retirés dans la porte"
    for name, digest in expected.items():
        if _sha256(gate_dir / name) != digest:
            return False, f"{name} modifié depuis l'activation"
    return True, ""


class Gate:
    def __init__(self, spool: Path, installer: Any, approver: Callable[[str], bool],
                 runtime_root: Path, *, clock: Callable[[], float] = time.time,
                 gate_dir: Path | None = None) -> None:
        self.spool, self.installer, self.approver = Path(spool), installer, approver
        self.gate_dir = Path(gate_dir) if gate_dir else None
        self.runtime_root, self.clock = Path(runtime_root), clock
        self.prompts: list[float] = []
        for name in ("inbox", "outbox", "taken"):
            (self.spool / name).mkdir(parents=True, exist_ok=True)

    def _write(self, path: Path, text: str) -> None:
        """Jamais à travers un lien : nom temporaire neuf (O_EXCL, O_NOFOLLOW), puis
        renommage (qui remplace un lien éventuel au lieu de le suivre)."""

        temporary = path.with_name(f".{uuid.uuid4().hex}.tmp")
        handle = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.replace(temporary, path)

    def _sound(self) -> bool:
        """La boîte est-elle faite de vrais dossiers (pas de liens posés par un agent) ?"""

        parts = [self.spool, *(self.spool / name for name in ("inbox", "outbox", "taken"))]
        return all(part.is_dir() and not part.is_symlink() for part in parts)

    def _reply(self, request_id: str, result: Mapping[str, Any]) -> dict[str, Any]:
        result = {"id": request_id, "at": self.clock(), **result}
        self._write(self.spool / "outbox" / f"{request_id}.json",
                    json.dumps(result, ensure_ascii=False, indent=1))
        return result

    @contextlib.contextmanager
    def _exclusive(self) -> Iterator[None]:
        descriptor = os.open(self.spool / "gate.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                             0o600)
        with os.fdopen(descriptor, "r+") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def _cancelled(self, request_id: str) -> bool:
        return (self.spool / "inbox" / f"{request_id}.cancel").exists()

    def handle(self, path: Path) -> dict[str, Any] | None:
        from tool_install import InstallRefused

        request_id = path.stem
        # Boîte inscriptible par les agents : un nom inconnu, un lien ou autre chose qu'un
        # fichier ordinaire est ignoré — jamais effacé ni suivi.
        if not REQUEST_ID.match(request_id) or path.is_symlink() or not path.is_file():
            return None
        with self._exclusive():  # une demande à la fois, entre processus aussi
            taken = self.spool / "taken" / f"{request_id}.json"
            try:  # prise atomique : une seule porte obtient la demande
                age = self.clock() - path.stat().st_mtime
                os.replace(path, taken)
                raw = taken.read_bytes()[:MAX_REQUEST_BYTES + 1]
                taken.unlink()
            except OSError:
                return None
            try:
                request = json.loads(raw) if len(raw) <= MAX_REQUEST_BYTES else {}
            except ValueError:
                request = {}
            if request.get("format") != REQUEST_FORMAT or not isinstance(
                    request.get("formula"), str):
                return self._reply(request_id, {"status": "refused",
                                                "detail": "demande illisible"})
            if age > REQUEST_TTL or self._cancelled(request_id):
                return self._reply(request_id, {"status": "refused", "detail":
                                                "demande expirée ou annulée"})
            now = self.clock()
            self.prompts = [moment for moment in self.prompts if now - moment < 3600]
            if len(self.prompts) >= MAX_PROMPTS_PER_HOUR:
                return self._reply(request_id, {"status": "refused", "detail":
                                                "trop de demandes cette heure-ci"})
            try:  # la porte calcule l'opération ; la demande ne fournit que la formule
                operation = self.installer.describe(request["formula"])
            except (InstallRefused, OSError, ValueError, subprocess.TimeoutExpired) as error:
                return self._reply(request_id, {"status": "refused", "detail": str(error)[:200]})
            text = operation_text(operation, self.installer.environment.prefix)

            def take() -> tuple[bool, str]:
                if self._cancelled(request_id):
                    return False, "demande annulée avant l'approbation"
                self.prompts.append(self.clock())
                approved = bool(self.approver(text))  # seule preuve de consentement
                if approved and self._cancelled(request_id):
                    return False, "demande annulée pendant l'approbation"
                return approved, "refusée à l'approbation (Touch ID)"

            try:
                result = self.installer.run(self.runtime_root, operation, f"gate-{request_id}",
                                            take)
            except (InstallRefused, OSError) as error:  # piège : refus net, la porte continue
                return self._reply(request_id, {"status": "refused", "detail": str(error)[:200]})
            return self._reply(request_id, {key: result.get(key) for key in (
                "status", "detail", "operation", "command", "evidence_dir")} | {"shown": text})

    def serve_once(self) -> list[dict[str, Any]]:
        if not self._sound():
            return []  # boîte trafiquée : la porte ne lit ni n'écrit rien
        if self.gate_dir is not None and not manifest_intact(self.gate_dir)[0]:
            return []  # copie de la porte modifiée : elle ne sert plus rien
        self.heartbeat()
        handled = []
        for path in sorted((self.spool / "inbox").glob("*.json")):
            outcome = self.handle(path)
            if outcome is not None:
                handled.append(outcome)
        return handled

    def heartbeat(self) -> None:
        self._write(self.spool / "heartbeat", str(self.clock()))

    def serve(self, stop: threading.Event, poll: float = 0.2) -> None:
        while not stop.is_set():
            self.serve_once()
            stop.wait(poll)


class GateClient:
    """Côté Potato (session, CLI) : dépose une demande, attend la réponse. La réponse
    n'est qu'une information ; Potato revérifie toujours l'outil lui-même."""

    def __init__(self, spool: Path, *, wait_seconds: float = 300.0, poll: float = 0.1) -> None:
        self.spool, self.wait_seconds, self.poll = Path(spool), wait_seconds, poll

    @classmethod
    def discover(cls, gate_dir: Path = DEFAULT_GATE_DIR,
                 spool: Path = DEFAULT_SPOOL) -> "GateClient | None":
        """Une porte n'existe que si elle a été activée (dossier protégé) et vit."""

        heartbeat = spool / "heartbeat"
        if not (gate_dir / "gate.json").is_file() or not heartbeat.is_file():
            return None
        try:
            alive = time.time() - float(heartbeat.read_text()) < HEARTBEAT_SECONDS * 3
        except (OSError, ValueError):
            return None
        return cls(spool) if alive else None

    def submit(self, formula: str, requester: str, mission: str) -> str:
        request_id = uuid.uuid4().hex[:16]
        inbox = self.spool / "inbox"
        temporary = inbox / f".{request_id}.tmp"
        temporary.write_text(json.dumps({"format": REQUEST_FORMAT, "formula": formula,
                                         "requester": requester, "mission": mission[:400]},
                                        ensure_ascii=False), encoding="utf-8")
        temporary.replace(inbox / f"{request_id}.json")
        return request_id

    def cancel(self, request_id: str) -> None:
        (self.spool / "inbox" / f"{request_id}.cancel").write_text("")

    def wait(self, request_id: str) -> dict[str, Any]:
        path = self.spool / "outbox" / f"{request_id}.json"
        deadline = time.monotonic() + self.wait_seconds
        while time.monotonic() < deadline:
            if path.is_file():
                try:
                    return json.loads(path.read_text(encoding="utf-8"))
                except ValueError:
                    pass
            time.sleep(self.poll)
        self.cancel(request_id)
        return {"id": request_id, "status": "refused", "detail": "aucune réponse de la porte "
                                                                 "(délai) : demande annulée"}


def activation_plan(gate_dir: Path = DEFAULT_GATE_DIR) -> list[str]:
    """Ce qui reste à faire par l'utilisateur pour une activation réelle (rien n'est fait)."""

    swiftc = shutil.which("swiftc") or "swiftc (Xcode)"
    return [
        f"1. Copier Potato entier (commit figé) dans {gate_dir}, y figer les empreintes "
        f"(freeze_manifest), compiler l'assistant Touch ID avec {swiftc} ; HOME, runtime et "
        "cache Homebrew de la porte à l'intérieur de ce dossier.",
        "2. Déclarer la porte comme LaunchAgent de ton compte (aucun droit root), lancée par "
        "« python3 -I » (modules et .pth du dossier utilisateur ignorés), et tester "
        "UNE approbation Touch ID réelle sur une petite formule.",
        "3. Lancer chaque agent en ligne de commande par « potato confine -- claude|codex » "
        "(ou régler ORCA/Cursor pour que leurs terminaux passent par ce lanceur).",
    ]
