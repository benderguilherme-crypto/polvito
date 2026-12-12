"""Branchements de la session sur les capacités existantes de Potato.

Rien n'est réimplémenté ici : lancer un run, le reprendre ou l'annuler passe
par la commande one-shot existante, dans un processus enfant ; lire un état ou
un rapport passe par les fonctions de lecture de `potato`. Le processus de
session ne possède ainsi aucune réservation du governor : un crash se comporte
exactement comme en one-shot, et `resume` retrouve des PID morts (identité de
processus), jamais celui de la session encore vivante.

Pendant un run lancé ou repris par la session, l'enfant est dans son propre
groupe de processus : le premier Ctrl+C n'atteint que la session, qui écrit une
demande de pause durable (`potato pause`, voir run_pause). Le second Ctrl+C
garde l'ancien sens : interruption immédiate de l'enfant, comme en one-shot.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import signal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import run_pause

CHILD_CONTROLS = {"resume", "cancel"}
WRITER_BUDGET_METHODS = {"bug-fix", "feature", "refactoring"}
MISSION_PREFIX = "mission:"  # état d'une mission, distinct de l'état d'un run


def _read(database: Path, query: str, arguments: tuple = ()) -> list[tuple]:
    if not database.is_file():
        return []
    connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True, timeout=30)
    try:
        return connection.execute(query, arguments).fetchall()
    except sqlite3.Error:
        return []
    finally:
        connection.close()


def known_runs(database: Path) -> set[str]:
    return {row[0] for row in _read(database, "SELECT id FROM runs")}


def known_missions(database: Path) -> set[str]:
    return {row[0] for row in _read(database, "SELECT id FROM missions")}


def is_mission(database: Path, target: str | None) -> bool:
    return bool(target) and bool(_read(database, "SELECT 1 FROM missions WHERE id = ?",
                                       (target,)))


def run_state(database: Path, run_id: str | None) -> str | None:
    """État d'un run ; pour une mission, « mission:<état> ».

    Une pause est un état affiché à part, jamais confondu avec un blocage :
    « pause_requested » tant que l'exécution vivante n'a pas atteint sa frontière
    sûre, puis « paused » (reprenable).
    """

    if not run_id:
        return None
    runtime_root = database.parent
    rows = _read(database, "SELECT state FROM runs WHERE id = ?", (run_id,))
    if rows:
        events = [SimpleNamespace(event_type=row[0]) for row in _read(
            database, "SELECT event_type FROM events WHERE run_id = ? AND event_type IN "
            "(?, ?, ?, 'run.cancel_requested', 'run.cancelled') ORDER BY id",
            (run_id, run_pause.PAUSE_REQUESTED, run_pause.PAUSED, run_pause.RESUMED))]
        return run_pause.display_state(events, runtime_root, run_id, rows[0][0])
    rows = _read(database, "SELECT state, outcome_json FROM missions WHERE id = ?", (run_id,))
    if not rows:
        return None
    state, outcome = rows[0]
    if state == "blocked" and (json.loads(outcome or "{}") or {}).get("cause") == "paused":
        return MISSION_PREFIX + "paused"
    controls = [SimpleNamespace(event_type=row[0]) for row in _read(
        database, "SELECT event_type FROM mission_controls WHERE mission_id = ? ORDER BY id",
        (run_id,))]
    if (state in {"pending", "running"}
            and run_pause.pause_state(controls) == run_pause.REQUESTED
            and run_pause.executing(runtime_root, f"mission-{run_id}")):
        return MISSION_PREFIX + "pause_requested"
    return MISSION_PREFIX + state


def resume_kind(database: Path, run_id: str | None) -> str | None:
    """« paused » ou « resumable » : /resume a du travail à reprendre ; « terminal » :
    le run s'est arrêté sur un échec définitif (vérification refusée après sa correction,
    tâche en échec sans reprise prévue) — seule une relance explicite repart.

    Lecture seule des états enregistrés (frontière du programme) ; une mission garde
    son propre affichage (None).
    """

    if not run_id or is_mission(database, run_id):
        return None
    state = run_state(database, run_id)
    if state in {"paused", "pause_requested"}:
        return "paused"
    if state in {"pending", "running"}:
        return "resumable"
    if state != "blocked":
        return None
    from program import compute_frontier
    from store import SQLiteStore

    try:
        with SQLiteStore(database, initialize=False) as store:
            frontier = compute_frontier(store, run_id)
    except Exception:  # noqa: BLE001 — sans preuve lisible, on ne promet pas une reprise
        return "terminal"
    return "resumable" if frontier.runnable or frontier.running else "terminal"


TERMINAL_HINT = ("Ce run s'est arrêté sur un échec définitif (par exemple une vérification "
                 "refusée après sa correction unique) : /resume ne le relancera pas. Pour un "
                 "nouvel essai, relance la demande explicitement (coût annoncé avant ton "
                 "« oui »).")


STATE_LABELS = {"paused": "en pause", "pause_requested": "pause demandée"}


def state_label(state: str | None) -> str | None:
    """Libellé affiché d'un état (« en pause », « mission:pause demandée »…)."""

    if state is None:
        return None
    prefix = MISSION_PREFIX if state.startswith(MISSION_PREFIX) else ""
    bare = state[len(prefix):]
    return prefix + STATE_LABELS.get(bare, bare)


def request_pause(runtime_root: Path, target: str) -> tuple[str, list[str]]:
    """Même chemin que `potato pause <id>` (aucun modèle) : (statut, lignes)."""

    import potato

    return potato._request_pause(runtime_root, target)


def mission_stage_runs(database: Path, mission_id: str) -> list[str]:
    """Runs des étapes d'une mission, de la plus récente à la plus ancienne."""

    rows = _read(database, "SELECT run_id FROM mission_stages WHERE mission_id = ? "
                 "AND run_id IS NOT NULL ORDER BY position DESC", (mission_id,))
    return [row[0] for row in rows]


def find_launched_mission(database: Path, *, workspace: str, objective: str, since: str,
                          known: set[str] | None = None) -> str | None:
    """Mission créée par un lancement de session : même objectif, même workspace, après."""

    rows = _read(database, "SELECT id, objective, plan_json FROM missions "
                 "WHERE created_at >= ? ORDER BY created_at", (since,))
    wanted, matches = " ".join(objective.split()), []
    for mission_id, recorded, plan_json in rows:
        if known and mission_id in known:
            continue
        try:
            plan = json.loads(plan_json)
        except ValueError:
            continue
        if (" ".join(str(recorded).split()) == wanted
                and str(Path(str(plan.get("workspace") or "")).resolve())
                == str(Path(workspace).resolve())):
            matches.append(mission_id)
    return matches[0] if len(matches) == 1 else None


def readonly_notice(workspace: Path) -> list[str]:
    """Ce qu'un run en lecture seule lira : le commit HEAD, jamais le non commité."""

    try:
        head = subprocess.run(["git", "-C", str(workspace), "rev-parse", "HEAD"],
                              check=True, capture_output=True, text=True).stdout.strip()
        dirty = _porcelain(workspace, "--untracked-files=all")
    except (OSError, subprocess.CalledProcessError):
        return ["Ce workspace n'est pas un dépôt git : Polvito refusera probablement de le lire."]
    lines = [f"Lecture seule : aucun fichier ne sera modifié. Polvito lit le dernier commit "
             f"(HEAD {head[:12]})."]
    if dirty:
        shown = ", ".join(dirty[:6]) + (" …" if len(dirty) > 6 else "")
        lines.append(f"Tes fichiers non commités ne seront pas lus ({shown}).")
    return lines


def read_blockers(workspace: Path) -> list[str]:
    """Fichiers suivis modifiés : le moteur refuse alors toute lecture (workspace.
    validate_source_repo) ; le dire avant la question plutôt qu'après le « oui »
    (réel, 28 oct. : livraison appliquée non commitée, lecture arrêtée sur une trace)."""

    try:
        changed = _porcelain(workspace, "--untracked-files=no")
    except (OSError, subprocess.CalledProcessError):
        return []
    return changed


def _porcelain(workspace: Path, *options: str) -> list[str]:
    # Pas de strip() global : il mangerait l'espace de statut de la première ligne.
    raw = subprocess.run(["git", "-C", str(workspace), "status", "--porcelain", *options],
                         check=True, capture_output=True, text=True).stdout
    return [line[3:] for line in raw.splitlines() if line.strip()]


def resolve_pool(models: Any) -> tuple[list[str], str]:
    import potato

    return potato._resolve_pool(models, interactive=False, label="session",
                                maximum=potato._pool_limit(), stop=False)


def team_pool(runtime_root: Path) -> Any:
    """Pool de l'équipe durable (profils qualifiés de ses fournisseurs), None sans équipe ;
    une équipe inutilisable lève son motif (team.TeamError)."""
    import potato
    import team

    with potato._command_runtime(runtime_root):
        return team.pool_argument(runtime_root, potato._active_profiles(),
                                  maximum=potato._pool_limit())


def describe_pool(runtime_root: Path, pool: Any) -> list[str]:
    """Profils autorisés avec leur modèle ; un profil auto-qualifié dit sobrement
    si l'identité fournisseur est confirmée. Aucun appel, aucune écriture."""
    import potato
    from auto_profiles import admissible_profiles, identity_line
    from registry import compile_legacy_profile, load_registry

    profiles = dict(potato.CONFIG["profiles"])
    try:
        registry = load_registry(potato.ROOT)
        for profile_id in registry.profiles:
            profiles.setdefault(profile_id, compile_legacy_profile(registry, profile_id))
    except Exception:  # noqa: BLE001 — l'affichage ne bloque jamais la session
        pass
    try:
        profiles.update(admissible_profiles(runtime_root))
    except Exception:  # noqa: BLE001
        pass
    lines = []
    for profile_id in pool:
        profile = profiles.get(profile_id)
        if profile is None:
            lines.append(f"{profile_id} (indisponible : corrige avec /pool <profils>, "
                         "voir `potato profiles`)")
        else:
            lines.append(f"{profile_id} ({identity_line(profile) or 'modèle : ' + str(profile.get('model'))})")
    return lines


def resolve_pool_interactively() -> tuple[list[str], str]:
    import potato

    if not potato._interactive_terminal():
        raise RuntimeError("terminal non interactif : choisis le pool avec /pool <profils>")
    return potato._resolve_pool(None, interactive=True, label="session",
                                maximum=potato._pool_limit(), stop=False)


# Session pilotée par le canal : la sortie des enfants (vérification des modèles, plan
# des rôles, OUTCOME, cause d'un arrêt) doit atteindre la conversation, pas seulement
# le journal du serveur (réel, 28 oct. : arrêt « code 3 » sans cause visible).
_RELAY: Callable[[str], None] | None = None


def set_relay(relay: Callable[[str], None] | None) -> None:
    global _RELAY
    _RELAY = relay


def _pump(stream: Any, relay: Callable[[str], None], closed: Any) -> None:
    for line in stream:
        if closed.is_set():  # l'enfant est rendu : plus rien n'est relayé
            return
        relay(line.rstrip("\n"))


def child(runtime_root: Path, arguments: list[str],
          on_interrupt: Callable[[], bool] | None = None) -> int:
    """Commande `potato` dans un processus enfant ; un code non nul devient SystemExit.

    ``on_interrupt`` : appelé au premier Ctrl+C (demande de pause) puis toutes les
    secondes tant qu'il rend False (run pas encore créé ou pas encore exécuté).
    """

    import potato

    # Ce que la session a déjà affiché passe avant la sortie de l'enfant, même redirigée.
    sys.stdout.flush()
    sys.stderr.flush()
    command = [sys.executable, str(Path(potato.__file__).resolve()),
               *arguments, "--runtime-root", str(runtime_root)]
    relay = _RELAY
    piped = ({"stdout": subprocess.PIPE, "stderr": subprocess.STDOUT, "text": True,
              "bufsize": 1} if relay is not None else {})
    if on_interrupt is None:
        process = subprocess.Popen(command, **piped)
    else:
        # Groupe à part : le Ctrl+C du terminal n'atteint que la session. L'enfant ne
        # lit jamais le terminal (pool explicite) : stdin fermé, aucun arrêt SIGTTIN.
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, process_group=0,
                                   **piped)
    pump = None
    if relay is not None:
        import threading

        closed = threading.Event()
        pump = threading.Thread(target=_pump, args=(process.stdout, relay, closed),
                                daemon=True)
        pump.start()
    asked = pending = False
    hangup = _on_hangup() if on_interrupt is not None else None
    try:
        while True:
            try:
                code = process.wait(timeout=1) if pending else process.wait()
                break
            except subprocess.TimeoutExpired:
                pending = not _ask(on_interrupt, process)
            except KeyboardInterrupt:
                if on_interrupt is not None and not asked:
                    asked = True  # le Ctrl+C suivant sera l'arrêt immédiat
                    pending = not _ask(on_interrupt, process)
                    continue
                _interrupt_child(process, grouped=on_interrupt is not None)
                raise
    except _Hangup:
        # Terminal fermé : comme avant, l'enfant ne survit pas à la session.
        _interrupt_child(process, grouped=True)
        raise SystemExit(129) from None
    finally:
        if hangup is not None:
            signal.signal(signal.SIGHUP, hangup)
        if pump is not None:
            pump.join(5)
            closed.set()
    if code:
        raise SystemExit(code)
    return code


class _Hangup(BaseException):
    """SIGHUP reçu pendant un enfant isolé du terminal."""


def _on_hangup():
    def handler(signum, frame):
        raise _Hangup()
    try:
        return signal.signal(signal.SIGHUP, handler)
    except ValueError:  # hors du fil principal : pas de gestionnaire possible
        return None


def _ask(on_interrupt: Callable[[], bool], process: subprocess.Popen) -> bool:
    """Demande de pause ; un Ctrl+C pendant la demande arrête l'enfant, jamais orphelin."""

    try:
        return on_interrupt()
    except KeyboardInterrupt:
        _interrupt_child(process, grouped=True)
        raise


def _interrupt_child(process: subprocess.Popen, *, grouped: bool) -> None:
    """Arrêt immédiat, comme le Ctrl+C d'un one-shot ; jamais d'enfant orphelin."""

    if grouped and process.poll() is None:
        try:
            os.killpg(process.pid, signal.SIGINT)
        except ProcessLookupError:
            pass
    try:
        process.wait(timeout=30)
    except (subprocess.TimeoutExpired, KeyboardInterrupt):
        pass
    finally:
        _stop_child(process)


def _stop_child(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=10)
    except (subprocess.TimeoutExpired, KeyboardInterrupt):
        process.kill()
        process.wait()


def preferences_file(runtime_root: Path, snapshot: dict) -> Path:
    """Instantané de préférences en fichier (`--user-preferences`), jamais dans la demande."""

    import hashlib

    payload = json.dumps(snapshot, ensure_ascii=False, sort_keys=True)
    folder = Path(runtime_root) / "user-preferences"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{hashlib.sha256(payload.encode()).hexdigest()}.json"
    path.write_text(payload, encoding="utf-8")
    return path


def preference_arguments(runtime_root: Path, snapshot: dict | None) -> list[str]:
    return ["--user-preferences", str(preferences_file(runtime_root, snapshot))] \
        if snapshot else []


def launch(workspace: Path, runtime_root: Path, *, request: str, methodology: str,
           models: str, base_commit: str | None = None, budget: int | None = None,
           diagnostics: list | None = None, sources: dict | None = None,
           preferences: dict | None = None, run_id: str | None = None,
           on_interrupt: Callable[[], bool] | None = None,
           hold_delivery: bool = False) -> int:
    """Même chemin, mêmes gardes, mêmes affichages que `potato <méthode> "<demande>"`
    (ou `potato run "<objectif>"` pour une mission).

    ``methodology`` : méthode de session (voir `session_methods.METHODS`).
    ``base_commit`` : commit contrôlé par la session ; l'enfant l'impose comme base.
    """

    from session_methods import resolve

    method = resolve(methodology)
    if method is None:
        raise RuntimeError(f"méthodologie non lançable depuis la session : {methodology}")
    pinned = ["--expected-base", base_commit] if base_commit else []
    if run_id is not None and method.mission:
        raise RuntimeError("une mission ne se lance pas sous le plafond d'une session")
    extra = ["--budget", str(int(budget))] if budget is not None else []
    if run_id is not None:
        # Identifiant connu d'avance : la session relit au governor ce qu'il a coûté.
        extra += ["--run-id", run_id]
    if diagnostics is not None and method.key not in WRITER_BUDGET_METHODS:
        raise RuntimeError("des diagnostics CI ne se joignent qu'à une méthode d'écriture")
    if diagnostics is not None:
        # Données CI non fiables : un fichier à part, jamais mêlé à la demande.
        import hashlib

        import ci_diagnostics

        payload = json.dumps(ci_diagnostics.validate(diagnostics), ensure_ascii=False,
                             sort_keys=True)
        folder = runtime_root / "ci-diagnostics"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{hashlib.sha256(payload.encode()).hexdigest()}.json"
        path.write_text(payload, encoding="utf-8")
        extra += ["--ci-diagnostics", str(path)]
    if sources is not None:
        # Sources épinglées d'une explication : données à part, jamais dans la demande.
        import hashlib

        if method.key not in {"how", "why"}:
            raise RuntimeError("des sources d'explication ne se joignent qu'à how ou why")
        payload = json.dumps(sources, ensure_ascii=False, sort_keys=True)
        folder = runtime_root / "project-sources"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{hashlib.sha256(payload.encode()).hexdigest()}.json"
        path.write_text(payload, encoding="utf-8")
        extra += ["--project-sources", str(path)]
    if hold_delivery and method.key in WRITER_BUDGET_METHODS:
        # Écriture examinée avant application (ORCA) : rien n'est écrit sans « oui ».
        extra.append("--hold-delivery")
    if preferences is not None:
        # Préférences figées : un fichier daté, jamais mêlé à la demande.
        extra += ["--user-preferences", str(preferences_file(runtime_root, preferences))]
    return child(runtime_root, [method.command, request, "--workspace", str(workspace),
                                "--models", models, *pinned, *extra], on_interrupt)


def pause_hook(runtime_root: Path, locate: Callable[[], str | None],
               say: Callable[[str], None],
               request: Callable[[Path, str], tuple[str, list[str]]] | None = None
               ) -> Callable[[], bool]:
    """Demande de pause au Ctrl+C ; vrai quand c'est réglé (accepté ou refus définitif)."""

    announced: set[str] = set()

    def pause() -> bool:
        target = locate()
        if target is None:
            if "waiting" not in announced:
                announced.add("waiting")
                say("\n(Ctrl+C) Pause demandée : le run n'est pas encore créé, elle lui sera "
                    "transmise dès son démarrage. Ctrl+C encore = arrêt immédiat.")
            return False
        status, lines = (request or request_pause)(runtime_root, target)
        if status == "refused:not_executing":
            return False  # pas encore sous exécution : nouvel essai dans une seconde
        accepted = not status.startswith("refused")
        say(("\n(Ctrl+C) " if accepted else "\n") + " ".join(lines)
            + " Ctrl+C encore = arrêt immédiat.")
        return True

    return pause


def control(runtime_root: Path, command: str, run_id: str) -> str | None:
    """status/report en lecture dans la session ; resume/cancel dans un enfant."""

    import potato

    try:
        if command == "resume":
            child(runtime_root, [command, run_id],
                  pause_hook(runtime_root, lambda: run_id, lambda text: print(text, flush=True)))
        elif command in CHILD_CONTROLS:
            child(runtime_root, [command, run_id])
        else:
            potato.run_runtime_command(command, [run_id, "--runtime-root", str(runtime_root)])
    except KeyboardInterrupt:
        return "\nInterrompu. Tape /resume pour reprendre, /status pour l'état."
    except SystemExit as stop:
        if stop.code not in (0, None):
            return f"[session] {command} terminé avec le code {stop.code}."
    except Exception as error:  # noqa: BLE001 — la session survit à une commande en échec
        return f"[session] {command} impossible : {error}"
    return None


def committed_calls(runtime_root: Path, database: Path, run_ids: list[str]) -> int:
    """Appels engagés par des lancements faits sous le plafond de l'utilisateur, lus au
    governor : contrôles de connexion facturés, plus, par run, sa dépense s'il est clos,
    sinon sa limite entière (une reprise peut encore la dépenser)."""

    from governor import ResourceGovernor

    governor = ResourceGovernor(runtime_root)
    total = 0
    for run_id in run_ids:
        total += governor.charged_invocations(f"{run_id}:connections")
        limit = governor.invocation_limit(run_id)
        if limit is None:
            continue  # jamais admis : seuls ses contrôles ont pu coûter
        spent = governor.charged_invocations(run_id)
        closed = run_state(database, run_id) in {"finished", "cancelled"}
        total += spent if closed else max(limit, spent)
    return total


def report_narrator(runtime_root: Path, pool: tuple[str, ...]) -> Any:
    """Même garde que le FinalReport : profil du pool, data policy locale, appel éphémère."""

    import potato

    with potato._selected_profiles(pool):
        profile = potato._report_profile(runtime_root, allowed=set(pool))
    return potato._report_narrator(runtime_root, profile) if profile else None


def current_owner() -> dict[str, Any]:
    from process_identity import process_started_payload

    return process_started_payload(os.getpid())


def held_elsewhere(owner: dict[str, Any] | None) -> bool:
    """Vrai si un autre processus vivant, d'identité vérifiée, tient la session.

    Un PID mort, réutilisé (identité différente) ou illisible ne retient rien :
    on ne suppose jamais qu'un processus est vivant sans preuve d'identité.
    """

    from process_identity import _persisted_process_status

    if not owner or owner.get("pid") == os.getpid():
        return False
    return _persisted_process_status(owner) == "process_identity_match"


def admitted_for_run(database: Path, run_id: str | None, pool: tuple[str, ...]) -> tuple[str, ...]:
    """Profils du pool de session déjà admis pour ce run ; le pool seul sans sélection connue."""

    if not pool:
        return ()
    if not run_id:
        return tuple(pool)
    import potato
    from store import SQLiteStore

    try:
        with SQLiteStore(database) as store:
            selection = potato._run_selection(store.get_run(run_id))
    except Exception:  # noqa: BLE001 — run illisible : aucun modèle
        return ()
    if not selection:
        return tuple(pool)
    return tuple(item for item in pool if item in set(selection))


def readiness(workspace: Path, methodology: str, *, database: Path, run_ids: list[str],
              after_run: bool) -> tuple[list[str], str | None]:
    """Raisons de ne pas lancer, et le commit de départ contrôlé (None si aucun).

    Le même commit sert aux deux contrôles puis au lancement : l'enfant le reçoit
    (`--expected-base`) et refuse de partir si HEAD a changé entre-temps.
    """

    from session_delivery import delivery_blockers

    problems, head = write_blockers(workspace, methodology, after_run=after_run)
    if problems or head is None:
        return problems, head
    return delivery_blockers(database, workspace, run_ids, head), head


def write_blockers(workspace: Path, methodology: str, *,
                   after_run: bool) -> tuple[list[str], str | None]:
    """Raisons simples de ne pas lancer un run d'écriture, et le HEAD contrôlé."""

    import potato
    from methodology import MethodologyCatalog

    try:
        entry = MethodologyCatalog(potato.ROOT).resolve(methodology)
    except Exception:  # noqa: BLE001 — méthodologie inconnue : rien n'est lancé
        return [f"Méthodologie inconnue ({methodology}) : rien n'a été lancé."], None
    if entry.execution_role != "writer":
        return [], None
    try:
        head = subprocess.run(["git", "-C", str(workspace), "rev-parse", "HEAD"],
                              check=True, capture_output=True, text=True).stdout.strip()
        dirty = _porcelain(workspace, "--untracked-files=no")
    except (OSError, subprocess.CalledProcessError):
        return ["Ce workspace n'est pas un dépôt git : Polvito ne peut pas y écrire."], None
    if dirty:
        files = dirty[:10]
        problems = [f"Le dépôt a des modifications non commitées ({', '.join(files)}). "
                    "Polvito part toujours d'un commit propre. Rien n'a été lancé."]
        if after_run:
            problems.append("Si ce sont les fichiers livrés par le run précédent : relis-les, "
                            "commite-les (git add <fichiers> && git commit), puis redis-moi "
                            "ta demande.")
        return problems, head
    try:
        declared = potato.load_project_verification(workspace, head)
    except SystemExit as refused:
        # Configuration présente mais non commitée, différente ou invalide : refus lisible,
        # jamais une sortie de la session.
        return [f"Vérification déclarée inutilisable : {refused.code}. Rien n'a été lancé. "
                "Tape /setup : il montre la cause et la procédure exacte."], head
    if declared is None:
        return [f"Aucune vérification officielle déclarée ({potato.PROJECT_VERIFICATION_PATH}) : "
                "Polvito refuse d'écrire sans savoir comment prouver le changement. "
                "Rien n'a été lancé. Tape /setup pour préparer le projet."], head
    return [], head
