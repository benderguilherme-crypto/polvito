"""Déclenchement automatique de la qualification (`auto_trigger`, sous-lot 2b).

Aux points de découverte existants (démarrage de `potato session`, sélection
d'un run), une évaluation hors ligne et rapide décide s'il faut demander une
campagne : interrupteur `auto_trigger` allumé, politique active, configuration
du dossier Codex dédié conforme, cache de qualification frais, au moins un
candidat éligible jamais tenté, aucune campagne en cours, budget de la fenêtre
suffisant pour un candidat entier. Aucun réseau, aucune écriture.

L'évaluation n'est jamais conditionnée à un changement du cache : un cache
inchangé est évalué au premier passage, puis après une activation ou un
changement de politique. Rien n'est mémorisé comme « fait » par ce module :
un refus (budget, campagne déjà ouverte, échec de création du processus) est
réévalué au passage suivant. Seule une tentative enregistrée par le moteur
(`auto_qualification.run_campaign`) retire un candidat, définitivement pour
l'automatisme (`auto_qualification_plan.never_attempted`).

La campagne tourne dans un processus enfant détaché qui reçoit le runtime
exact (`--runtime-root`, et POTATO_RUNTIME_ROOT) ; il prend un verrou
exclusif pour toute la campagne, réévalue sous ce verrou, puis appelle
`run_campaign` avec toutes ses protections. Son état est écrit, sans journal
brut du fournisseur, dans `auto-qualification/requests/<id>.json` : la
session distingue le lancement demandé, la campagne démarrée et son résultat,
chacun annoncé une seule fois.

Cache de qualification périmé (il existait, il a plus de trois jours) : l'évaluation
reste hors ligne et demande seulement un enfant, qui rafraîchit la liste sous le même
verrou par `codex debug models` (catalogue, aucune génération), dans le dossier dédié,
avec un environnement minimal (aucune clé héritée), en au plus
`CATALOG_REFRESH_TIMEOUT` secondes et au plus une fois par `CATALOG_REFRESH_INTERVAL`.
La tentative est enregistrée avant la commande. Un modèle listé reste une simple
annonce : seule la campagne, avec toutes ses protections, peut l'admettre.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import quote
from uuid import uuid4

import auto_qualification_plan as planning
import auto_qualification_policy as policies
import runner
from final_report_render import terminal_safe

SCHEMA = "potato.auto_qualification_request.v1"
STATE_DIR = Path("auto-qualification")
LOCK_NAME = "auto_qualification.lock"
ANNOUNCED_NAME = "announced.json"
KEPT_REQUESTS = 20
TERMINAL = ("finished", "not_started", "failed")
REQUEST_ID = re.compile(r"[A-Za-z0-9-]{1,64}")
CATALOG_REFRESH_NAME = "catalog_refresh.json"
CATALOG_REFRESH_INTERVAL = timedelta(hours=12)
CATALOG_REFRESH_TIMEOUT = 60
CATALOG_REFRESH_COMMAND = ("codex", "debug", "models")


@dataclass(frozen=True)
class Evaluation:
    launch: bool
    reason: str | None = None
    candidates: tuple[str, ...] = ()
    calls_cap: int = 0
    notice: str | None = None
    refresh: bool = False  # l'enfant rafraîchit d'abord le cache, puis réévalue


def _requests_dir(root: Path) -> Path:
    return root / STATE_DIR / "requests"


def lock_path(root: Path) -> Path:
    return root / "locks" / LOCK_NAME


# ── Verrou de campagne ──────────────────────────────────────────────────────


def _try_lock(path: Path):
    """Descripteur verrouillé, ou None si une autre campagne automatique le tient."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+b")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        handle.close()
        if error.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
            return None
        raise
    return handle


def lock_held(root: Path) -> bool:
    """Sans créer le verrou : un fichier absent signifie qu'aucune campagne ne le tient."""
    path = lock_path(root)
    try:
        handle = open(path, "rb")
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
    except OSError as error:
        if error.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
            return True
        raise
    finally:
        handle.close()
    return False


# ── Évaluation hors ligne ───────────────────────────────────────────────────


def _ledger_state(root: Path, now: datetime, window: timedelta) -> tuple[bool, int]:
    """(campagne ouverte, appels comptés sur la fenêtre), en lecture seule."""
    from qualification_ledger import _charged, stamp

    path = root / "governor.db"
    if not path.exists():
        return False, 0
    connection = sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True, timeout=1)
    try:
        tables = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"qualification_campaigns", "qualification_calls", "qualification_holds",
                "reservations"} <= tables:
            return False, 0
        running = connection.execute(
            "SELECT COUNT(*) FROM qualification_campaigns WHERE state='open' AND deadline_at>=?",
            (stamp(now),)).fetchone()[0]
        used = _charged(connection, "q.created_at>=?", (stamp(now - window),))
        return bool(running), int(used)
    finally:
        connection.close()


def _refresh_path(root: Path) -> Path:
    return root / STATE_DIR / CATALOG_REFRESH_NAME


def refresh_due(root: Path, now: datetime) -> bool:
    """Aucune tentative de rafraîchissement depuis ``CATALOG_REFRESH_INTERVAL`` ; une
    trace illisible ou datée du futur compte comme récente (jamais de rafale)."""
    try:
        recorded = json.loads(_refresh_path(root).read_text())
    except FileNotFoundError:
        return True
    except (OSError, ValueError):
        return False
    try:
        attempted = datetime.fromisoformat(str(recorded.get("attempted_at")))
    except (AttributeError, TypeError, ValueError):
        return False
    if attempted.tzinfo is None:
        return False
    return timedelta(0) <= now - attempted and now - attempted >= CATALOG_REFRESH_INTERVAL


def refresh_environment() -> dict[str, str]:
    """Environnement minimal : le dossier Codex dédié, aucune variable d'accès héritée."""
    environment = {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(Path.home()),
                   "LANG": os.environ.get("LANG", "C.UTF-8"),
                   "LC_ALL": os.environ.get("LC_ALL", "C.UTF-8"),
                   "CODEX_HOME": str(runner.potato_codex_qual_home())}
    return environment


def refresh_catalog(root: Path, now: datetime, *,
                    execute: Callable[..., Any] = subprocess.run) -> dict[str, Any]:
    """Une tentative bornée, enregistrée avant la commande ; aucune sortie conservée."""
    record: dict[str, Any] = {"attempted_at": now.isoformat(),
                              "command": " ".join(CATALOG_REFRESH_COMMAND)}
    _write_json(_refresh_path(root), {**record, "outcome": "started"})
    try:
        completed = execute(list(CATALOG_REFRESH_COMMAND), env=refresh_environment(),
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, timeout=CATALOG_REFRESH_TIMEOUT,
                            check=False)
    except FileNotFoundError:
        record["outcome"] = "tool_missing"
    except subprocess.TimeoutExpired:
        record["outcome"] = "timeout"
    except OSError as error:
        record["outcome"] = type(error).__name__
    else:
        record["outcome"] = "exit_0" if completed.returncode == 0 else (
            f"exit_{completed.returncode}")
    _write_json(_refresh_path(root), record)
    return record


def evaluate(root: str | Path, profiles, *,
             now: datetime | None = None, check_lock: bool = True,
             allow_refresh: bool = True) -> Evaluation:
    """Faut-il demander une campagne ? Lecture seule ; ``check_lock=False``
    quand l'appelant tient déjà le verrou (processus enfant). ``profiles`` :
    profils configurés, ou fonction qui les renvoie. ``allow_refresh=False`` :
    après le rafraîchissement de l'enfant, jamais un second."""
    from codex_model_cache import qual_origin, read_codex_cache
    from codex_qual_config import check_config
    import model_discovery

    root = Path(root)
    moment = now or datetime.now(UTC)
    try:
        policy = policies.load_policy(root)
    except policies.PolicyError:
        return Evaluation(False, "policy_invalid",
                          notice="politique invalide : déclenchement automatique inactif")
    if not policy["auto_trigger"]:
        return Evaluation(False, "auto_disabled")
    reason = policies.inactive_reason(policy, moment)
    if reason is not None:
        text = "expirée" if reason == "policy_expired" else "désactivée"
        return Evaluation(False, reason, notice=f"politique {text} : déclenchement "
                          "automatique inactif (`potato models policy enable`)")
    configuration = check_config(runner.potato_codex_qual_home())
    if not configuration.ok:
        return Evaluation(False, "isolation_config", notice="configuration du dossier "
                          f"Codex dédié non conforme ({configuration.reason})")
    observation = read_codex_cache(origin=qual_origin(), now=moment)
    if callable(profiles):
        profiles = profiles()  # résolus seulement quand l'automatisme est allumé
    current = model_discovery.discover(root, profiles, now=moment, persist=False,
                                       observations=(observation,)).inventory
    source = planning.source_reason(current, moment)
    if (source == "source_not_fresh" and observation.state == "stale" and allow_refresh
            and refresh_due(root, moment)):
        if check_lock and lock_held(root):
            return Evaluation(False, "campaign_running",
                              notice="une qualification automatique est déjà en cours")
        return Evaluation(True, "catalog_refresh", refresh=True)
    if source is not None:
        text = "absent" if observation.state == "missing" else "périmé ou illisible"
        return Evaluation(False, source, notice=(
            f"cache de qualification {text} : rien à qualifier automatiquement (il se met "
            f"à jour quand Codex tourne dans {runner.potato_codex_qual_home()})"))
    eligible, _ = planning.plan(current, policy, moment, config_sha256=configuration.config_sha256)
    budget = policy["budget"]
    new = planning.never_attempted(current, eligible)[:budget["max_candidates_per_campaign"]]
    if not new:
        return Evaluation(False, "no_new_candidate")
    if check_lock and lock_held(root):
        return Evaluation(False, "campaign_running",
                          notice="une qualification automatique est déjà en cours")
    running, used = _ledger_state(root, moment, timedelta(hours=budget["window_hours"]))
    if running:
        return Evaluation(False, "campaign_running",
                          notice="une campagne de qualification est déjà ouverte : "
                          "lancement automatique reporté")
    # Un candidat entier doit tenir dans la fenêtre : sinon le moteur
    # l'interromprait et la tentative serait perdue pour l'automatisme.
    need = min(budget["max_calls_per_candidate"], budget["max_calls_per_campaign"])
    if budget["max_calls_per_window"] - used < need:
        return Evaluation(False, "window_budget", notice=(
            f"budget de qualification insuffisant ({used}/{budget['max_calls_per_window']} "
            f"appels sur {budget['window_hours']} h, {need} nécessaires) : lancement reporté"))
    return Evaluation(True, candidates=tuple(new),
                      calls_cap=min(budget["max_calls_per_campaign"],
                                    need * len(new)))


# ── Demande (processus de la session ou du run) ─────────────────────────────


_PENDING: dict[str, subprocess.Popen] = {}
_SHOWN: dict[str, str | None] = {}


def spawn_child(root: Path, request_id: str) -> subprocess.Popen:
    """Enfant détaché : runtime exact, aucune entrée, aucune sortie conservée."""
    import potato

    environment = dict(os.environ, POTATO_RUNTIME_ROOT=str(root))
    return subprocess.Popen(
        [sys.executable, str(Path(potato.__file__).resolve()), "models", "qualify", "--auto",
         "--request-id", request_id, "--runtime-root", str(root)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env=environment, start_new_session=True, close_fds=True)


def _model(candidate_id: str) -> str:
    return candidate_id.rsplit("/", 1)[-1]


def request(root: str | Path, profiles, *,
            now: datetime | None = None,
            spawn: Callable[[Path, str], Any] | None = None) -> list[str]:
    """Évalue et, si tout est réuni, demande une campagne en arrière-plan.

    Ne lève jamais d'exception et n'attend jamais l'enfant. Une même notice
    n'est pas répétée dans ce processus ; un refus n'est jamais mémorisé.
    """
    root = Path(root).resolve()
    key = str(root)
    pending = _PENDING.get(key)
    if pending is not None and pending.poll() is None:
        return []  # demande de ce processus encore en cours
    _PENDING.pop(key, None)
    try:
        evaluation = evaluate(root, profiles, now=now)
    except Exception as error:  # noqa: BLE001 — l'automatisme ne bloque jamais
        evaluation = Evaluation(False, "evaluation_failed", notice=(
            f"déclenchement automatique ignoré ({type(error).__name__})"))
    if not evaluation.launch:
        return _once(key, evaluation.notice)
    request_id = uuid4().hex[:16]
    try:
        _PENDING[key] = (spawn or spawn_child)(root, request_id)
    except Exception as error:  # noqa: BLE001 — réévalué au prochain passage
        return _once(key, f"lancement automatique impossible ({type(error).__name__})")
    _SHOWN[key] = None
    if evaluation.refresh:
        return _lines(["cache de qualification périmé : rafraîchissement demandé en arrière-"
                       "plan (liste des modèles, aucune génération ; le résultat sera annoncé "
                       "ici)"])
    models = ", ".join(_model(item) for item in evaluation.candidates)
    return _lines([f"qualification automatique : lancement demandé pour {models} "
                   f"(au plus {evaluation.calls_cap} appels ; le résultat sera annoncé ici)"])


def _once(key: str, notice: str | None) -> list[str]:
    if notice is None or _SHOWN.get(key) == notice:
        return []
    _SHOWN[key] = notice
    return _lines([notice])


def _lines(texts) -> list[str]:
    return [terminal_safe(f"modèles : {text}.") for text in texts]


# ── Processus enfant ────────────────────────────────────────────────────────


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()
    with tempfile.NamedTemporaryFile("wb", dir=path.parent, prefix=f".{path.name}.",
                                     delete=False) as stream:
        stream.write(encoded)
        stream.flush()
        os.fsync(stream.fileno())
        temporary = stream.name
    os.replace(temporary, path)


def _summary(report: Mapping[str, Any]) -> dict[str, Any]:
    """Résumé du rapport du moteur (déjà nettoyé) ; aucune sortie brute."""
    keys = ("candidate_id", "requested_model", "outcome", "reason", "calls_charged",
            "capabilities", "served_identity")
    return {"campaign_id": report.get("campaign_id"), "refused": report.get("refused"),
            "stopped": report.get("stopped"), "remediation": report.get("remediation"),
            "usage": report.get("usage"),
            "candidates": [{key: item.get(key) for key in keys}
                           for item in report.get("candidates", [])]}


def run_child(root: str | Path, profiles: Mapping[str, Mapping[str, Any]], request_id: str, *,
              campaign: Callable[..., Mapping[str, Any]] | None = None,
              now: Callable[[], datetime] | None = None,
              refresh: Callable[[Path, datetime], Mapping[str, Any]] | None = None,
              **options) -> dict[str, Any]:
    """`potato models qualify --auto` : verrou tenu pendant toute la campagne."""
    import auto_qualification

    if not REQUEST_ID.fullmatch(str(request_id)):
        raise ValueError("request id must be 1-64 letters, digits or dashes")
    root = Path(root).resolve()
    clock = now or (lambda: datetime.now(UTC))
    path = _requests_dir(root) / f"{request_id}.json"
    status: dict[str, Any] = {"schema": SCHEMA, "request_id": request_id,
                              "requested_at": clock().isoformat(), "pid": os.getpid()}

    def write(state: str, **fields) -> None:
        status.update(fields, state=state, updated_at=clock().isoformat())
        _write_json(path, status)

    try:
        handle = _try_lock(lock_path(root))
    except OSError as error:
        write("failed", reason=type(error).__name__)
        return status
    if handle is None:
        write("not_started", reason="campaign_running")
        return status
    try:
        try:
            evaluation = evaluate(root, profiles, now=clock(), check_lock=False)
            if evaluation.refresh:
                status["catalog_refresh"] = (refresh or refresh_catalog)(root, clock())
                evaluation = evaluate(root, profiles, now=clock(), check_lock=False,
                                      allow_refresh=False)
        except Exception as error:  # noqa: BLE001 — inventaire illisible, etc.
            write("failed", reason=type(error).__name__)
            return status
        if not evaluation.launch:
            write("not_started", reason=evaluation.reason)
            return status

        def opened(campaign_id: str, candidates: list[str]) -> None:
            write("started", campaign_id=campaign_id, candidates=candidates)

        try:
            report = (campaign or auto_qualification.run_campaign)(
                root, profiles, only_new=True, on_open=opened, now=clock, **options)
        except Exception as error:  # noqa: BLE001 — état lisible plutôt qu'un silence
            write("failed", reason=type(error).__name__)
            return status
        if report.get("campaign_id") is None:
            write("not_started", reason=report.get("refused") or "no_candidate")
        else:
            write("finished", result=_summary(report))
        return status
    finally:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()
        _prune(root)


def _prune(root: Path) -> None:
    try:
        files = sorted(_requests_dir(root).glob("*.json"), key=lambda item: item.stat().st_mtime)
        for item in files[:-KEPT_REQUESTS]:
            item.unlink(missing_ok=True)
    except OSError:
        pass


# ── Annonces ────────────────────────────────────────────────────────────────


def _render(status: Mapping[str, Any], state: str) -> list[str]:
    from auto_qualification import identity_text

    refreshed = status.get("catalog_refresh")
    prefix = ([f"cache de qualification : rafraîchissement tenté ({refreshed.get('outcome')})"]
              if isinstance(refreshed, Mapping) and state != "started" else [])
    return prefix + _render_state(status, state, identity_text)


def _render_state(status: Mapping[str, Any], state: str, identity_text) -> list[str]:
    if state == "started":
        models = ", ".join(_model(item) for item in status.get("candidates") or [])
        return [f"qualification automatique : campagne {status.get('campaign_id')} "
                f"démarrée pour {models or '?'}"]
    if state == "interrupted":
        return [f"qualification automatique : campagne {status.get('campaign_id') or '?'} "
                "interrompue sans résultat (réévaluée au prochain passage si rien n'a été "
                "enregistré)"]
    if state == "not_started":
        return [f"qualification automatique non démarrée ({status.get('reason')})"]
    if state == "failed":
        return [f"qualification automatique arrêtée par une erreur ({status.get('reason')})"]
    result = status.get("result") or {}
    lines = [f"qualification automatique terminée (campagne {result.get('campaign_id')})"]
    for item in result.get("candidates", []):
        capabilities = ", ".join(f"{name} {value}" for name, value in
                                 (item.get("capabilities") or {}).items())
        lines.append(f"  {item.get('requested_model')} : {item.get('outcome')}"
                     + (f" ({item['reason']})" if item.get("reason") else "")
                     + f" — {item.get('calls_charged')} appel(s) comptés — "
                     + (capabilities or "aucune capacité"))
        lines.append("  " + identity_text(str(item.get("requested_model")),
                                          item.get("served_identity") or "unconfirmed"))
        if item.get("outcome") == "admissible":
            lines.append("  profil utilisable par son identifiant (voir `potato profiles`) ; "
                         "non ajouté à ton pool, runs en cours inchangés")
    if not result.get("candidates") and result.get("refused"):
        lines.append(f"  refus : {result['refused']}")
    if result.get("remediation"):
        lines.append(f"  reconnexion du dossier dédié (par l'opérateur) : {result['remediation']}")
    return lines


def announcements(root: str | Path) -> list[str]:
    """Démarrage et résultat des campagnes automatiques, une seule fois chacun."""
    root = Path(root).resolve()
    directory = _requests_dir(root)
    if not directory.is_dir():
        return []
    marker = root / STATE_DIR / ANNOUNCED_NAME
    try:
        announced = json.loads(marker.read_text())
        if not isinstance(announced, dict):
            announced = {}
    except (OSError, ValueError):
        announced = {}
    lines: list[str] = []
    changed = False
    for path in sorted(directory.glob("*.json")):
        try:
            status = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(status, dict) or status.get("schema") != SCHEMA:
            continue
        request_id, state = str(status.get("request_id")), status.get("state")
        if state == "started" and not lock_held(root):
            state = "interrupted"  # l'enfant est mort sans écrire de résultat
        if state not in (*TERMINAL, "started", "interrupted"):
            continue
        seen = announced.get(request_id)
        if seen == state or seen in (*TERMINAL, "interrupted"):
            continue
        lines += _render(status, state)
        announced[request_id] = state
        changed = True
    if changed:
        kept = {path.stem for path in directory.glob("*.json")}
        try:
            _write_json(marker, {key: value for key, value in announced.items() if key in kept})
        except OSError:
            pass
    return [terminal_safe(f"modèles : {line}") for line in lines]
