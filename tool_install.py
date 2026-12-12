"""Exécuteur d'installation supervisé (V5 lot 2) — DÉSACTIVÉ hors environnement jetable.

Une seule sorte d'opération : installer une formule Homebrew nommée par un mode d'emploi
de confiance (``tool_actions.json``). Jamais de shell, jamais de commande fournie par une
source : Potato construit lui-même ``[gestionnaire vérifié, "install", "--formula", nom]``.
Avant de lancer : autorisation SENSIBLE réclamée et consommée atomiquement (tool_consent :
code humain vérifié, signature de l'autorité du processus, opération exacte, non expirée),
gestionnaire revérifié (chemin réel, empreinte SHA-256, droits, propriétaire), formule
toujours au catalogue, réseau permis, préfixe inscriptible sans élévation, budget du
Governor. Pendant : délai, arrêt par fichier STOP, journal. Après : Potato vérifie
lui-même (version listée par le gestionnaire, dossier installé, empreintes des fichiers).
Une installation réussie ne dit rien de la mission : le plan est refait et vérifié.

Pourquoi désactivé : le code de Potato et Homebrew appartiennent au compte de
l'utilisateur ; tout programme de ce compte (un agent compris) peut les modifier ou
lancer le gestionnaire lui-même. Aucune autorisation vérifiée par Potato ne peut donc
garantir qu'un agent ne contourne pas l'exécuteur. Tant qu'aucune séparation de
confiance n'existe (compte système distinct, assistant privilégié non modifiable par
l'utilisateur), l'exécuteur n'accepte que des environnements jetables sous le dossier
temporaire, avec un gestionnaire de test : aucune installation réelle n'est possible.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import stat
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

FORMULA = re.compile(r"^[a-z0-9][a-z0-9@+._-]{0,60}$")
TIMEOUT = 900.0
LOG_TAIL = 4000
DISABLED = ("exécuteur d'installation désactivé : aucune séparation de confiance démontrée "
            "sur cette machine — le code de Polvito et Homebrew sont modifiables par tout "
            "programme de ton compte, agent compris ; l'action reste préparée")


class InstallRefused(Exception):
    """Rien n'est installé : le motif est dans le message."""


def _temporary_roots() -> list[Path]:
    return [Path(tempfile.gettempdir()).resolve(), Path("/private/tmp").resolve(),
            Path("/private/var/folders").resolve()]


@dataclass(frozen=True)
class Environment:
    brew: Path                      # gestionnaire, chemin absolu
    prefix: Path                    # là où l'installation doit apparaître
    home: Path                      # HOME du gestionnaire
    network: bool = False           # réseau permis pour l'installation (décision humaine)
    timeout: float = TIMEOUT
    extra_env: Mapping[str, str] = field(default_factory=dict)
    catalogue: Path | None = None   # copie figée du catalogue (porte) ; sinon celui du dépôt
    confine: bool = False           # gestionnaire confiné (agent_confinement.install_profile)
    user_home: Path | None = None   # dossier personnel réel, illisible pour le gestionnaire


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


def manager_facts(environment: Environment) -> dict[str, Any]:
    """Le gestionnaire est-il celui qu'on croit ? Refus sinon (fail closed)."""

    brew = Path(environment.brew)
    if not brew.is_absolute():
        raise InstallRefused("gestionnaire désigné par un chemin relatif")
    real = brew.resolve()
    prefix = Path(environment.prefix).resolve()
    if not real.is_file() or not real.is_relative_to(prefix):
        raise InstallRefused(f"gestionnaire hors du préfixe vérifié ({real})")
    info = real.stat()
    if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise InstallRefused("gestionnaire modifiable par d'autres comptes")
    if info.st_uid not in {os.getuid(), 0}:
        raise InstallRefused("gestionnaire d'un autre propriétaire")
    return {"manager": str(real), "manager_sha256": _sha256(real)}


class Installer:
    """Exécuteur lié à UN environnement jetable et à UNE autorité (celle de la session)."""

    def __init__(self, environment: Environment, authority: Any, *,
                 spawn: Callable[..., dict[str, Any]] | None = None) -> None:
        prefix = Path(environment.prefix).resolve()
        if not any(prefix.is_relative_to(root) for root in _temporary_roots()):
            raise InstallRefused(DISABLED)
        if os.geteuid() == 0:
            raise InstallRefused("Polvito ne s'exécute jamais avec les droits root")
        self.environment, self.authority = environment, authority
        self.spawn = spawn or self._spawn

    # --- préparation (lecture seule) -----------------------------------------------

    def _query(self, *arguments: str) -> str:
        """Lecture seule ; mais le gestionnaire évalue le code des formules (tiers) :
        confinée comme l'installation quand l'environnement le demande."""

        command = [str(Path(self.environment.brew).resolve()), *arguments]
        with tempfile.TemporaryDirectory() as scratch:
            env = self._env()
            if self.environment.confine:
                from agent_confinement import confined, install_profile

                env.update(TMPDIR=scratch, HOMEBREW_TEMP=scratch)
                command = confined(command, install_profile(
                    self.environment.home, self.environment.prefix, writable=[Path(scratch)],
                    user_home=self.environment.user_home))
            outcome = subprocess.run(command, capture_output=True, text=True, timeout=60,
                                     env=env, stdin=subprocess.DEVNULL)
        if outcome.returncode != 0:
            raise InstallRefused(f"gestionnaire : « {' '.join(arguments[:2])} » en échec")
        return outcome.stdout

    def describe(self, formula: str) -> dict[str, Any]:
        """Opération exacte montrée à l'utilisateur : formule, version, dépendances,
        gestionnaire et son empreinte. Tout cela entre dans l'autorisation."""

        _trusted_formula(formula, self.environment.catalogue)
        facts = manager_facts(self.environment)
        data = json.loads(self._query("info", "--json=v2", "--formula", formula))
        version = str(((data.get("formulae") or [{}])[0].get("versions") or {}).get("stable")
                      or "")
        if not version:
            raise InstallRefused(f"version de {formula} illisible")
        dependencies = sorted(line.strip() for line in self._query(
            "deps", "--formula", formula).splitlines() if line.strip())
        bad = [name for name in dependencies if not FORMULA.match(name)]
        if bad:
            raise InstallRefused("dépendance au nom invalide : " + ", ".join(bad[:3]))
        return {"type": "brew_formula", "formula": formula, "version": version,
                "dependencies": dependencies, "network": self.environment.network, **facts}

    # --- exécution ----------------------------------------------------------------

    def _env(self) -> dict[str, str]:
        """Environnement minimal. HOME, configuration, cache et journaux du gestionnaire
        sont ceux de la porte (``home``, protégé) : ni ``brew.env`` ni cache d'API qu'un
        agent aurait écrits. L'API lue pour l'affichage sert aussi à l'installation."""

        home = Path(self.environment.home)
        return {"PATH": f"{Path(self.environment.prefix) / 'bin'}:/usr/bin:/bin",
                "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"),
                "HOMEBREW_USER_CONFIG_HOME": str(home / ".homebrew"),
                "HOMEBREW_CACHE": str(home / "Library/Caches/Homebrew"),
                "HOMEBREW_LOGS": str(home / "Library/Logs/Homebrew"),
                "HOMEBREW_API_AUTO_UPDATE_SECS": "86400", "HOMEBREW_NO_AUTO_UPDATE": "1",
                "HOMEBREW_NO_ANALYTICS": "1", "HOMEBREW_NO_ENV_HINTS": "1",
                "HOMEBREW_NO_INSTALLED_DEPENDENTS_CHECK": "1", "SUDO_ASKPASS": "/usr/bin/false",
                "LANG": "C", **dict(self.environment.extra_env)}

    def _spawn(self, command: list[str], workspace: Path, *, timeout_seconds: float,
               on_started: Callable[[int], None] | None = None, **_: Any) -> dict[str, Any]:
        """Hors confinement (le réseau peut être nécessaire), sans shell, sans entrée
        standard (aucune invite de mot de passe), groupe de processus arrêtable."""

        log = workspace / "install.log"
        env = self._env()
        descriptor = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        if self.environment.confine:  # le code tiers de la formule reste confiné
            from agent_confinement import confined, install_profile

            scratch = workspace / f"tmp-{uuid.uuid4().hex[:8]}"
            scratch.mkdir()  # neuf : jamais un lien posé d'avance
            env.update(TMPDIR=str(scratch), HOMEBREW_TEMP=str(scratch))
            command = confined(command, install_profile(
                self.environment.home, self.environment.prefix, writable=[scratch],
                user_home=self.environment.user_home))
        with os.fdopen(descriptor, "wb") as handle:
            process = subprocess.Popen(command, cwd=workspace, env=env,
                                       stdin=subprocess.DEVNULL, stdout=handle,
                                       stderr=subprocess.STDOUT, start_new_session=True)
            if on_started:
                on_started(process.pid)
            started, reason = time.monotonic(), None
            while process.poll() is None:
                if (workspace / "STOP").exists():
                    reason = "arrêt demandé (fichier STOP)"
                elif time.monotonic() - started > timeout_seconds:
                    reason = f"délai dépassé ({timeout_seconds:.0f} s)"
                if reason:
                    _stop(process)
                    break
                time.sleep(0.05)
        output = log.read_text(encoding="utf-8", errors="replace")[-LOG_TAIL:]
        return {"exit_code": process.returncode, "problem": reason, "output": output}

    def install(self, runtime_root: str | Path, operation: Mapping[str, Any],
                bound: Mapping[str, Any], consent_id: str | None) -> dict[str, Any]:
        from tool_consent import SENSITIVE, claim, mark_executed

        if dict(bound.get("operation") or {}) != dict(operation):
            return self._record(Path(runtime_root), consent_id, operation, "refused",
                                "l'opération à exécuter n'est pas celle qui a été autorisée")

        def take() -> tuple[bool, str]:
            entry, reason = claim(runtime_root, SENSITIVE, bound, consent_id,
                                  authority=self.authority)
            return entry is not None, reason

        return self.run(runtime_root, operation, consent_id or "sans-autorisation", take,
                        lambda status: mark_executed(runtime_root, consent_id, status))

    def _record(self, runtime_root: Path, name: str | None, operation: Mapping[str, Any],
                status: str, detail: str) -> dict[str, Any]:
        evidence = _evidence_dir(runtime_root, name or "sans-autorisation")
        result = {"operation": dict(operation), "consent": name, "evidence_dir": str(evidence),
                  "status": status, "detail": detail}
        _write(evidence / "record.json", result)
        return result

    def run(self, runtime_root: str | Path, operation: Mapping[str, Any], name: str,
            take: Callable[[], tuple[bool, str]],
            mark: Callable[[str], None] = lambda status: None) -> dict[str, Any]:
        """Revérifie tout, PUIS prend l'autorisation (``take`` : consentement consommé, ou
        approbation de la porte de confiance), revérifie le gestionnaire, lance, vérifie."""

        from tool_execution import _admit, _governed

        runtime_root = Path(runtime_root)
        evidence = _evidence_dir(runtime_root, name)
        result: dict[str, Any] = {"operation": dict(operation), "consent": name,
                                  "evidence_dir": str(evidence), "status": "refused"}

        def finish(status: str, detail: str, **extra: Any) -> dict[str, Any]:
            result.update(status=status, detail=detail, **extra)
            _write(evidence / "record.json", result)
            return result

        root_id = f"tool-install:{name}:{uuid.uuid4().hex[:8]}"
        _admit(runtime_root, root_id, 1)
        try:  # tout est revérifié avant de prendre l'autorisation
            self._preflight(operation, runtime_root, root_id)
        except InstallRefused as error:
            return finish("refused", str(error))
        granted, reason = take()
        if not granted:
            return finish("refused", reason)
        try:  # l'approbation peut durer : le gestionnaire est revérifié juste avant
            if manager_facts(self.environment) != {key: operation.get(key)
                                                   for key in ("manager", "manager_sha256")}:
                raise InstallRefused("le gestionnaire a changé pendant l'approbation")
        except InstallRefused as error:
            mark("refused")
            return finish("refused", str(error))
        command = [operation["manager"], "install", "--formula", operation["formula"]]
        result["command"] = command
        outcome = _governed(runtime_root, evidence, command, purpose="tool-install",
                            runner=lambda cmd, ws, **kw: self.spawn(
                                cmd, ws, **{**kw, "timeout_seconds": self.environment.timeout}),
                            root_id=root_id)
        result["log_tail"] = outcome.get("output", "")[-LOG_TAIL:]
        if outcome.get("problem"):
            status = "refused" if str(outcome["problem"]).startswith("budget") else "interrupted"
            mark(status)
            return finish(status, str(outcome["problem"]))
        if outcome.get("exit_code") != 0:
            mark("failed")
            return finish("failed", f"code de sortie {outcome.get('exit_code')}")
        verified, detail, files = self.verify(operation)
        mark("verified" if verified else "unverified")
        return finish("installed_verified" if verified else "verification_failed", detail,
                      files=files)

    def _preflight(self, operation: Mapping[str, Any], runtime_root: Path,
                   root_id: str) -> None:
        from governor import ResourceGovernor

        if operation.get("type") != "brew_formula":
            raise InstallRefused("type d'opération hors du catalogue fermé")
        _trusted_formula(str(operation.get("formula")), self.environment.catalogue)
        facts = manager_facts(self.environment)
        if facts != {key: operation.get(key) for key in facts}:
            raise InstallRefused("le gestionnaire a changé depuis l'autorisation (chemin ou "
                                 "empreinte) : rien n'est lancé")
        if not self.environment.network or not operation.get("network"):
            raise InstallRefused("réseau non permis pour cette installation")
        if not os.access(self.environment.prefix, os.W_OK):
            raise InstallRefused("préfixe non inscriptible : une élévation de droits serait "
                                 "nécessaire, Polvito ne la demande jamais")
        if not ResourceGovernor(runtime_root).can_fund(
                {"profile_id": "local-command", "access_binding_id": "local-process"},
                root_run_id=root_id):
            raise InstallRefused("budget : le Governor refuse cette installation")

    def verify(self, operation: Mapping[str, Any]) -> tuple[bool, str, dict[str, str]]:
        """Potato vérifie lui-même : version listée, dossier installé, empreintes."""

        formula, version = operation["formula"], operation["version"]
        try:
            listed = self._query("list", "--versions", formula).split()
        except (InstallRefused, subprocess.TimeoutExpired):
            listed = []
        keg = Path(self.environment.prefix) / "Cellar" / formula / version
        if listed[:1] != [formula] or version not in listed[1:]:
            return False, (f"le gestionnaire ne liste pas {formula} {version} (lu : "
                           f"« {' '.join(listed) or 'rien'} »)"), {}
        if not keg.is_dir() or keg.is_symlink() or not keg.resolve().is_relative_to(
                Path(self.environment.prefix).resolve()):
            return False, f"dossier installé absent ou hors du préfixe ({keg})", {}
        files = {str(path.relative_to(keg)): _sha256(path)
                 for path in sorted(keg.rglob("*"))[:200] if path.is_file()}
        return True, (f"{formula} {version} listé par le gestionnaire, {len(files)} fichier(s) "
                      "installé(s), empreintes gardées (aucune empreinte de référence "
                      "publiée vérifiée)"), files

    def resume(self, operation: Mapping[str, Any]) -> tuple[bool, str]:
        """Après une interruption : déjà installé et vérifié ? Sinon une NOUVELLE
        autorisation est nécessaire (l'ancienne a été consommée)."""

        verified, detail, _ = self.verify(operation)
        return verified, (detail if verified else
                          "installation absente ou incomplète : nouvelle autorisation requise")


def _stop(process: subprocess.Popen) -> None:
    for sig, wait in ((signal.SIGTERM, 3.0), (signal.SIGKILL, 3.0)):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            return
        try:
            process.wait(timeout=wait)
            return
        except subprocess.TimeoutExpired:
            continue


def _trusted_formula(formula: str, catalogue: Path | None = None) -> None:
    """Seules les formules nommées par un mode d'emploi de confiance s'installent."""

    from tool_actions import ACTIONS_FILE, load_actions

    if not FORMULA.match(formula):
        raise InstallRefused("nom de formule invalide")
    actions, _ = load_actions(catalogue or ACTIONS_FILE)
    allowed = {str((action.get("install") or {}).get("formula")) for action in actions} | {
        str(((action.get("languages") or {}).get("install") or {}).get("formula"))
        for action in actions}
    if formula not in allowed:
        raise InstallRefused(f"« {formula} » n'est nommée par aucun mode d'emploi de confiance "
                             "(une recommandation ou une documentation n'autorise rien)")


def _evidence_dir(runtime_root: Path, name: str) -> Path:
    """Dossier de preuves : un vrai dossier sous le runtime, jamais un lien posé d'avance."""

    if not re.match(r"^[\w.-]{1,80}$", name):
        raise InstallRefused("nom de preuve invalide")
    base = runtime_root / "tool-runs" / "installs"
    base.mkdir(parents=True, exist_ok=True)
    evidence = base / name
    evidence.mkdir(exist_ok=True)
    if evidence.is_symlink() or base.is_symlink() or not evidence.resolve().is_relative_to(
            runtime_root.resolve()):
        raise InstallRefused("dossier de preuves détourné (lien) : rien n'est lancé")
    return evidence


def _write(path: Path, payload: Mapping[str, Any]) -> None:
    """Nom temporaire neuf (O_EXCL, O_NOFOLLOW) puis renommage : aucun lien suivi."""

    temporary = path.with_name(f".{uuid.uuid4().hex}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        stream.write(json.dumps(payload, ensure_ascii=False, indent=1))
    os.replace(temporary, path)


def result_lines(result: Mapping[str, Any]) -> list[str]:
    labels = {"installed_verified": "Installation réussie et vérifiée par Polvito",
              "verification_failed": "Installation lancée mais NON vérifiée",
              "failed": "Installation en échec", "interrupted": "Installation interrompue",
              "refused": "Installation refusée, rien n'a été lancé"}
    return [f"{labels[result['status']]} : {result.get('detail')}.",
            f"Preuve : {result['evidence_dir']}/record.json."]
