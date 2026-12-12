"""Vérification réelle des profils choisis, avec la commande exacte du run.

Chaque profil répond à un appel léger lancé comme pendant le run : un lecteur
part isolé (commande confinée et session transmise par Potato, comme tout lecteur
d'un run, `runner.prepared_launch`) ; un rédacteur garde la commande de
`runner._build_command` et ses permissions d'écriture. Seule la session du
lecteur isolé est lue, par les mêmes fonctions que le run ; rien n'est affiché.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import runner
from redaction import redact_sensitive

PROBE_PROMPT = "Reply with exactly: OK"


PROBE_TIMEOUT_SECONDS = 180

# Posée par Codex sur chaque commande qu'il confine (vérifié le 27 oct. avec
# `codex sandbox -- env`), absente d'une commande qu'il exécute hors bac à sable.
HOST_SANDBOX_DETAIL = (
    "Potato tourne dans le bac à sable de Codex : son confinement ne s'y imbrique pas et "
    "les modèles ne peuvent pas s'y connecter. Rien n'a été appelé. Relance la même "
    "commande en demandant à l'utilisateur de l'autoriser hors bac à sable.")


def inside_host_sandbox() -> bool:
    return bool(os.environ.get("CODEX_SANDBOX"))


WRITE_CAPABILITIES = ("write_isolated_workspace", "execute_commands", "write_code")


def reconnect_command(profile: Mapping[str, Any]) -> str:
    """Commande de reconnexion propre à l'outil de CE profil."""

    return runner.reconnect_command_for(profile)


def _comparable(name: str) -> str:
    """« cursor-grok-4.6-high » et « Grok 4.6 High » désignent le même modèle."""

    lowered = str(name).lower().removeprefix("cursor-")
    return re.sub(r"[^a-z0-9]", "", lowered)


def _display(name: str) -> str:
    return " ".join(str(name).replace("\u200b", "").split())


def catalog_for(profile: Mapping[str, Any]) -> Callable[[], Mapping[str, str]] | None:
    """Catalogue du fournisseur d'un profil, quand son flux ne nomme pas l'identifiant ;
    lu seulement si la correspondance directe échoue."""
    return runner.cursor_model_catalog if profile.get("adapter") == "cursor" else None


def served_matches(requested: str, served: str,
                   catalog: Callable[[], Mapping[str, str]] | None = None) -> bool:
    """Le modèle servi est celui demandé, suffixe de version ou de contexte admis.

    « claude-opus-5-5 » correspond à « claude-opus-5-5[1m] » ou à une variante
    datée ; « claude-opus-5 » ne correspond pas à « claude-opus-5-5 », ni
    « gpt-5.6-sol » à « gpt-5.6-sol-mini ».
    """


    wanted = str(requested).lower().removeprefix("cursor-")
    actual = str(served).lower().removeprefix("cursor-")
    if _comparable(wanted) == _comparable(actual):
        return True
    rest = actual[len(wanted):] if actual.startswith(wanted) else None
    # Seuls un contexte entre crochets ou une date peuvent suivre l'identifiant.
    if rest is not None and re.fullmatch(
            r"(?:\[[^\]]*\]|[-@]\d{8}|[-@]\d{4}-\d{2}-\d{2})+", rest):
        return True
    if catalog is None:
        return False
    # Le flux ne nomme que le nom affiché : le catalogue du fournisseur le relie à un
    # seul identifiant, par égalité exacte (jamais par ressemblance).
    listed = catalog()
    if requested not in listed:
        return False
    display = _display(listed[requested])
    return (_display(served) == display
            and sum(_display(item) == display for item in listed.values()) == 1)


# Identité du modèle réellement servi, établie à chaque appel d'un run :
# - « mismatch » : le fournisseur ou le client nomme un autre modèle que celui demandé ;
#   le résultat n'est jamais une preuve du modèle demandé ;
# - « unconfirmed » : aucun modèle rapporté ; le résultat n'est pas vérifié ;
# - « declared » : le client nomme le modèle demandé, sans confirmation du fournisseur ;
# - « confirmed » : le fournisseur lui-même déclare le modèle demandé.
SERVED_MISMATCH = "mismatch"
SERVED_IDENTITIES = ("confirmed", "declared", "unconfirmed", SERVED_MISMATCH)


def served_identity(profile: Mapping[str, Any], metadata: Mapping[str, Any]) -> str:
    """Statut d'identité d'un appel, d'après ce que le run a réellement rapporté.

    Même correspondance qu'au contrôle de connexion (``served_matches``) : suffixe de
    contexte ou de date, ou nom affiché relié à un seul identifiant par le catalogue
    du fournisseur ; jamais une ressemblance. Une seule déclaration contraire suffit.
    """
    requested = str(profile.get("model") or "")
    named = bool(requested) and requested != runner.CLI_DEFAULT_MODEL

    def models(key: str) -> list[str]:
        return [str(item) for item in metadata.get(key) or () if isinstance(item, str) and item]

    observed = models("observed_models")
    provider = models("provider_confirmed_models")
    reported = [*models("provider_declared_models"), *provider, *observed]
    if named and reported:
        catalog = catalog_for(profile)
        if any(not served_matches(requested, item, catalog) for item in reported):
            return SERVED_MISMATCH
    if not observed and not provider:
        return "unconfirmed"
    source = str(metadata.get("served_identity_source") or "")
    return "confirmed" if source.startswith("provider_") or provider else "declared"


READ_PERMISSIONS = frozenset({"read_workspace"})


WRITE_PERMISSIONS = frozenset({"read_workspace", *WRITE_CAPABILITIES})


@dataclass(frozen=True)
class ProbeResult:
    profile_id: str
    adapter: str
    requested_model: str
    observed_models: tuple[str, ...]
    ok: bool
    detail: str
    reconnect: str | None = None
    # Compteurs par modèle mentionné (Claude : `modelUsage`), sans aucun texte.
    model_usage: Mapping[str, Mapping[str, int]] = field(default_factory=dict)
    # « authentication », « confinement » ou « configuration » quand l'échec en relève.
    error_kind: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def identity_breakdown(requested: str, observed: Sequence[str],
                       usage: Mapping[str, Mapping[str, int]],
                       catalog: Callable[[], Mapping[str, str]] | None = None,
                       ) -> list[dict[str, Any]]:
    """Modèles mentionnés, séparés du modèle demandé, avec leurs compteurs.

    « produced_output » dit seulement si le CLI a compté des jetons de sortie pour ce
    modèle : c'est une preuve à lire, pas une règle. Un modèle autre que celui demandé
    reste un modèle servi différent pour le contrôle, quels que soient ses compteurs.
    """
    rows = []
    for name in dict.fromkeys([*observed, *usage]):
        counters = dict(usage.get(name) or {})
        output = counters.get("output_tokens")
        rows.append({
            "model": name,
            "requested": served_matches(requested, name, catalog),
            "produced_output": None if output is None else output > 0,
            "counters": counters,
        })
    return rows


def _remove_late(paths: Sequence[str], attempts: int = 20) -> None:
    for _ in range(attempts):
        for path in paths:
            shutil.rmtree(path, ignore_errors=True)
        if not any(os.path.exists(path) for path in paths):
            return
        time.sleep(0.25)


def _stop_group(process: subprocess.Popen) -> None:
    """Arrête le groupe du client : ses descendants ne survivent pas au contrôle."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def run_probe_process(
    command: Sequence[str],
    *,
    input: str | None = None,
    stdin: Any = None,
    timeout: float | None = None,
    check: bool = False,
    capture_output: bool = True,
    on_start: Callable[[int], None] | None = None,
    **options: Any,
) -> subprocess.CompletedProcess:
    """Exécuteur de tous les contrôles : groupe de processus propre, comme un run
    (`start_new_session`), arrêté en entier à la fin, au délai ou sur exception.
    ``on_start`` reçoit le pid réel (déclaration au governor)."""
    process = subprocess.Popen(
        list(command), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        stdin=subprocess.PIPE if input is not None else stdin,
        start_new_session=True, **options)
    try:
        if on_start is not None:
            on_start(process.pid)
        out, err = process.communicate(input=input, timeout=timeout)
    except BaseException:
        _stop_group(process)
        process.communicate()
        raise
    # Le client a rendu sa réponse ; un descendant resté actif est arrêté aussi.
    _stop_group(process)
    return subprocess.CompletedProcess(list(command), process.returncode, out, err)


def _refused(base: Mapping[str, Any], profile: Mapping[str, Any], kind: str,
             error: BaseException) -> ProbeResult:
    """Lancement refusé avant tout processus : rien n'a été appelé."""
    detail = f"échec {kind} : {redact_sensitive(str(error))[:240]} — rien n'a été lancé"
    return ProbeResult(**base, observed_models=(), ok=False, detail=detail,
                       reconnect=reconnect_command(profile) if kind == "authentication" else None,
                       error_kind=kind)


def probe_profile(
    profile: Mapping[str, Any],
    *,
    execute: Callable[..., subprocess.CompletedProcess] | None = None,
    timeout: int = PROBE_TIMEOUT_SECONDS,
    permissions: frozenset[str] = READ_PERMISSIONS,
) -> ProbeResult:
    """Appel réel et léger, avec le lancement du run.

    Lecteur : commande confinée et session isolée, préparées par
    `runner.prepared_launch`, comme tout lecteur d'un run (`isolated_sources`).
    Rédacteur : commande de `runner._build_command`, inchangée. Seul le répertoire
    de travail est un dossier vide jetable. Aucun repli non confiné.
    """

    from claude_session import SessionUnavailable

    execute = execute or run_probe_process
    requested = str(profile["model"])
    base = dict(
        profile_id=str(profile["id"]), adapter=str(profile["adapter"]),
        requested_model=requested,
    )
    if inside_host_sandbox():
        # Sinon le CLI échoue en « Not logged in » et une reconnexion serait proposée.
        return ProbeResult(**base, observed_models=(), ok=False, detail=HOST_SANDBOX_DETAIL)
    try:
        isolated = runner.launch_kind(permissions) == "reader"
    except ValueError as error:
        return _refused(base, profile, "configuration", error)
    # Un processus fils de cursor-agent écrit encore dans son HOME jetable juste après le
    # retour du CLI (« Directory not empty » au nettoyage, 27 oct.) : nettoyage tolérant,
    # puis suppression réessayée.
    with tempfile.TemporaryDirectory(prefix="potato-probe-",
                                     ignore_cleanup_errors=True) as directory, \
            tempfile.TemporaryDirectory(prefix="potato-probe-logs-",
                                        ignore_cleanup_errors=True) as logs:
        cleanup = (directory, logs)
        workspace = Path(directory)
        context = runner.ExecutionContext(
            workspace=workspace,
            # Mêmes permissions que le rôle du run (écriture pour le rédacteur).
            permissions=frozenset(permissions),
            # Hors du workspace : un rédacteur n'écrit pas ses propres fichiers de lancement.
            log_dir=Path(logs),
            isolated_sources=isolated,
        )
        tampered = None
        try:
            outcome = _launch(profile, context, execute, timeout, base, SessionUnavailable)
        finally:
            # Tous les chemins : session enregistrée d'un lecteur Cursor retirée, politique
            # d'un rédacteur Cursor relue — comme à la fin d'un run.
            tampered = runner.writer_launch_finished(context, profile)
    _remove_late(cleanup)
    if isinstance(outcome, ProbeResult):
        return outcome
    completed = outcome
    if tampered is not None:
        return ProbeResult(**base, observed_models=(), ok=False, detail=tampered,
                           reconnect=None)
    result = runner.normalize_output(
        adapter=str(profile["adapter"]), auth_ref=profile.get("auth_ref"),
        exit_code=completed.returncode,
        stdout=completed.stdout or "", stderr=completed.stderr or "",
    )
    # Chemin dédié : ses journaux bruts (en-têtes des réponses) ne sont jamais cités.
    stderr_text = "" if runner.is_qual_profile(profile) else (completed.stderr or "")
    observed = tuple(result.metadata.get("observed_models") or ())
    base["model_usage"] = dict(result.metadata.get("model_usage") or {})
    if result.technical_status != "completed":
        # Le message utile peut venir de stderr ou de la réponse elle-même.
        provider_error = str(result.metadata.get("provider_error") or "").strip()
        excerpt = provider_error or next(
            (line.strip() for line in stderr_text.splitlines()
             if re.search(r"error|unauthori|expired|login|denied", line, re.I)),
            "",
        )
        detail = f"échec {result.error_code}" + (
            f" : {redact_sensitive(excerpt)[:240]}" if excerpt else ""
        )
        auth = result.error_code == "authentication"
        return ProbeResult(**base, observed_models=observed, ok=False, detail=detail,
                           reconnect=reconnect_command(profile) if auth else None,
                           error_kind="authentication" if auth else None)
    if runner.is_qual_profile(profile):
        return _qual_identity(base, observed, result.metadata)
    if requested != runner.CLI_DEFAULT_MODEL and (not observed or not all(
        served_matches(requested, item, catalog_for(profile)) for item in observed
    )):
        # Le choix de l'opérateur n'est pas remplacé : un modèle servi
        # différent, ou non déclaré, arrête le lancement. Même règle que
        # `served_identity` pendant le run : un seul modèle contraire suffit.
        served = ", ".join(observed) or "non déclaré par l'outil"
        return ProbeResult(**base, observed_models=observed, ok=False,
                           detail=f"modèle servi différent du modèle demandé ({served})")
    return ProbeResult(**base, observed_models=observed, ok=True,
                       detail="réponse reçue")


def _launch(profile, context, execute, timeout, base, session_unavailable):
    """Prépare puis lance ; les refus de préparation sont distingués et rien ne part."""
    invocation = runner.RunnerInvocation(profile, PROBE_PROMPT)
    # Verrou et descripteurs de session fermés à la sortie du bloc, exception comprise ;
    # un échec de préparation n'enregistre rien à fermer.
    stack = contextlib.ExitStack()
    try:
        if context.isolated_sources:
            prepared = stack.enter_context(runner.prepared_launch(invocation, context))
        else:
            # Rédacteur : commande et environnement inchangés, aucune session isolée.
            command, env, via_stdin = runner._build_command(invocation, context)
            prepared = runner.PreparedLaunch(command, env, via_stdin, ())
    except session_unavailable as error:
        return _refused(base, profile, "authentication", error)
    except runner.LaunchConfinementError as error:
        return _refused(base, profile, "confinement", error)
    except (ValueError, OSError) as error:
        return _refused(base, profile, "configuration", error)
    with stack:
        try:
            return execute(
                prepared.command, env=prepared.env, cwd=context.workspace,
                capture_output=True, text=True, timeout=timeout, check=False,
                # Sans prompt sur l'entrée standard, aucun CLI ne doit l'attendre.
                **({"input": PROBE_PROMPT} if prepared.prompt_via_stdin
                   else {"stdin": subprocess.DEVNULL}),
                **({"pass_fds": prepared.pass_fds} if prepared.pass_fds else {}),
            )
        except FileNotFoundError:
            return ProbeResult(**base, observed_models=(), ok=False,
                               detail=f"outil introuvable : {prepared.command[0]}",
                               reconnect=None)
        except subprocess.TimeoutExpired:
            return ProbeResult(**base, observed_models=(), ok=False,
                               detail=f"aucune réponse en {timeout} s",
                               reconnect=reconnect_command(profile))


def probe_profiles(
    selected: Sequence[str],
    profiles: Mapping[str, Mapping[str, Any]],
    *,
    probe: Callable[..., ProbeResult] = probe_profile,
    writers: Sequence[str] = (),
) -> list[ProbeResult]:
    """Vérifie les profils choisis en parallèle, dans l'ordre de la sélection.

    Un profil qui écrira pendant le run est vérifié avec les permissions
    d'écriture (bac à sable d'écriture pour Codex), comme pendant le run.
    """

    def check(item):
        profile = {**profiles[item], "id": item}
        if item in writers:
            return probe(profile, permissions=WRITE_PERMISSIONS)
        return probe(profile)

    with ThreadPoolExecutor(max_workers=len(selected) or 1) as pool:
        return list(pool.map(check, selected))


def render_probe_results(results: Sequence[ProbeResult]) -> list[str]:
    lines = ["VÉRIFICATION DES MODÈLES"]
    for item in results:
        served = ", ".join(item.observed_models) or "—"
        source = runner.SERVED_IDENTITY_SOURCES.get(item.adapter) or ""
        if item.observed_models and source and "identité fournisseur" not in item.detail:
            # Niveau de preuve de l'identité rapportée : jamais une confirmation implicite.
            served += (" (confirmé par le fournisseur)" if source.startswith("provider_")
                       else " (déclaré par le client)")
        status = "OK" if item.ok else "ÉCHEC"
        lines.append(
            f"  {item.profile_id}: demandé {item.requested_model} | servi {served} | {status} — {item.detail}"
        )
        if item.model_usage and (len(item.observed_models) > 1 or not item.ok):
            # Preuve à recueillir : quel modèle mentionné a réellement produit des jetons.
            parts = []
            for row in identity_breakdown(item.requested_model, item.observed_models,
                                          item.model_usage):
                counters = row["counters"]
                parts.append(
                    f"{row['model']} [{'demandé' if row['requested'] else 'autre modèle'}] "
                    f"entrée {counters.get('input_tokens', '?')} · "
                    f"sortie {counters.get('output_tokens', '?')} · "
                    f"cache {counters.get('cache_read_tokens', '?')}"
                    f"/{counters.get('cache_creation_tokens', '?')}")
            lines.append("    usage par modèle (modelUsage, cumul de session) : "
                         + " ; ".join(parts))
        if item.reconnect:
            lines.append(f"    reconnexion : {item.reconnect}")
    return lines


def _qual_identity(base: Mapping[str, Any], observed: tuple[str, ...],
                   metadata: Mapping[str, Any]) -> ProbeResult:
    """Chemin dédié : la déclaration du fournisseur est facultative (décision de
    l'opérateur) ; une déclaration contraire, ou une lecture invalide, refuse."""
    requested = str(base["requested_model"])
    declared = [str(item) for item in metadata.get("provider_declared_models") or ()]
    state = (metadata.get("served_confirmation") or {}).get("status")
    if len(set(declared)) > 1:
        return ProbeResult(**base, observed_models=observed, ok=False,
                           detail=f"le fournisseur déclare plusieurs modèles ({', '.join(declared)})")
    if declared and not served_matches(requested, declared[0]):
        return ProbeResult(**base, observed_models=observed, ok=False,
                           detail=f"le fournisseur déclare un autre modèle ({declared[0]})")
    if state in ("unreadable", "unproven"):
        return ProbeResult(**base, observed_models=observed, ok=False,
                           detail=f"lecture de l'identité du modèle invalide ({state})")
    if declared and state == "complete":
        return ProbeResult(**base, observed_models=observed, ok=True,
                           detail="réponse reçue — identité fournisseur confirmée")
    return ProbeResult(**base, observed_models=observed, ok=True,
                       detail=f"réponse reçue — modèle demandé : {requested} ; "
                              "identité fournisseur non confirmée")
