"""Contrôles d’accès sans génération, séparés des qualifications des modèles."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import runner
from claude_session import isolated_session, SessionUnavailable
from source_confinement import confine_readonly
from model_selection import configured_profiles
from provider_selection import model_label, provider_key

ROOT = Path(__file__).resolve().parent
# Chaque nouvel adaptateur peut ajouter son contrôle ici sans changer la conversation.
# Aucune commande de génération, de connexion interactive ou de qualification.
STATUS_COMMANDS = {
    "claude": ("claude", "auth", "status", "--json"),
    "codex": ("codex", "login", "status"),
    "cursor": ("cursor-agent", "status", "--format", "json"),
}


def load_live_profiles():
    from registry import compile_legacy_profile, load_registry
    from potato import _auto_profiles, _runtime_root, _runtime_unavailable
    registry = load_registry(ROOT)
    profiles = {key: compile_legacy_profile(registry, key) for key in registry.profiles}
    for key, profile in _auto_profiles().items():
        profiles.setdefault(key, profile)
    # Le service a son runtime jetable : les indisponibilités se lisent dans celui
    # de l'opérateur, comme pour `potato profiles`.
    return _runtime_unavailable(profiles, root=_runtime_root())


def describe_models(profiles, connections=None):
    result = configured_profiles(profiles)
    for item in result:
        profile = profiles[item["id"]]
        item.update(label=model_label(profile),
                    provider=(profile.get("options") or {}).get("provider_label") or provider_key(profile))
        caps = profile.get("capabilities") or {}
        item["qualification_label"] = ("Lecture et sortie structurée qualifiées"
            if all(caps.get(key) == "validated" for key in ("read_workspace", "structured_output"))
            else "Capacités incomplètes pour l’analyse")
        # Projection fermée : aucun identifiant, environnement ou résultat brut de CLI.
        connection = (connections or {}).get(item["id"], {})
        item["connection"] = {key: connection[key] for key in ("status", "label", "checked_at") if key in connection}
    return result


def check_connection(profile):
    adapter = profile.get("adapter")
    command = STATUS_COMMANDS.get(adapter)
    def result(status, label):
        return {"status": status, "label": label, "checked_at": time.time()}
    if command is None:
        return result("unknown", "Contrôle sans génération non disponible pour cet accès")
    if not shutil.which(command[0]):
        return result("missing", "Outil local absent")
    try:
        with tempfile.TemporaryDirectory(prefix="potato-connection-") as folder:
            root = Path(folder)
            # Même compte et même environnement que le run, sans exécuter sa commande.
            context = runner.ExecutionContext(root, frozenset({"read_workspace"}), root / "logs")
            _, env, _ = runner._build_command(
                runner.RunnerInvocation(profile, "", ()),
                context)
            if adapter == "claude":
                # Même accès au trousseau, options de sécurité et confinement que le run.
                command = confine_readonly([command[0], "--safe-mode", "--restricted", *command[1:]],
                                          env, context, profile)
            with isolated_session(profile, env, isolated=adapter == "claude") as (status_env, auth_fds):
                options = {"pass_fds": auth_fds} if auth_fds else {}
                response = subprocess.run(command, env=status_env, cwd=root, stdin=subprocess.DEVNULL,
                                          capture_output=True, text=True, timeout=20, **options)
        if adapter == "codex":
            output = response.stdout + "\n" + response.stderr
            authenticated = response.returncode == 0 and bool(re.search(r"(?im)^logged in\b", output))
            signed_out = bool(re.search(r"(?im)^not logged in\b", output))
        else:
            payload = json.loads(response.stdout)
            field = "loggedIn" if adapter == "claude" else "isAuthenticated"
            authenticated = response.returncode == 0 and payload.get(field) is True
            signed_out = payload.get(field) is False
        if authenticated:
            return result("authenticated", "Session accessible dans l’isolation · modèle non testé" if adapter == "claude"
                          else "Session détectée · modèle non testé")
        if signed_out:
            return result("signed_out", "Session non disponible · reconnexion nécessaire")
        return result("unknown", "Connexion non vérifiable sans essai réel")
    except SessionUnavailable:
        return result("signed_out", "Session Claude inutilisable · reconnexion nécessaire")
    except (OSError, ValueError, TypeError, AttributeError, subprocess.SubprocessError):
        return result("unknown", "Contrôle de connexion indisponible")


def check_connections(profiles):
    # Un seul contrôle par accès partagé, même pour plusieurs modèles du fournisseur.
    groups = {}
    for key, profile in profiles.items():
        access = (profile.get("adapter"), profile.get("auth_ref"))
        groups.setdefault(access, []).append(key)
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {access: pool.submit(check_connection, profiles[keys[0]]) for access, keys in groups.items()}
        results = {}
        for access, future in futures.items():
            try:
                results[access] = future.result()
            except Exception:
                # Un accès défectueux ne masque jamais les contrôles des autres.
                results[access] = {"status": "unknown", "label": "Contrôle indisponible", "checked_at": time.time()}
    return {key: dict(results[access]) for access, keys in groups.items() for key in keys}
