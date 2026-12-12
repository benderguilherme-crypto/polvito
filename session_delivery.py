"""La dernière livraison est-elle intégrée dans l'histoire du commit de départ ?

Un run d'écriture part d'un commit précis. Après une livraison APPLIED, les
fichiers sont écrits mais jamais commités : un fichier créé reste non suivi,
invisible au contrôle « dépôt propre » et absent du commit de départ.

Règle : un même commit, accessible depuis le commit de départ, doit contenir
toute la livraison (empreinte Git complète et mode de chaque fichier écrit,
absence de chaque fichier supprimé). Les retouches commitées après lui sont
libres. Seules des preuves structurées servent : l'artefact vérifié (manifeste,
diff figé) et l'événement de livraison qui le désigne. Jamais le transcript ni
un rapport narratif, jamais le SHA256 d'un fichier sur disque (fins de ligne et
filtres Git le transforment).

Le commit d'intégration doit descendre de la base de la livraison et mener au
commit de départ : aucun commit antérieur à cette base n'est jamais retenu.
Si la base a quitté l'histoire (squash-merge, rebase, amend), le commit doit
être accessible depuis le commit de départ, jamais depuis la base, et daté
(committer) au plus tôt de la seconde où la livraison a été écrite.
Une preuve trouvée est mémorisée, liée au run, au workspace, à l'artefact et au
commit ; elle n'est réutilisée que si ces deux conditions tiennent encore et
que ce commit contient toujours la livraison.
"""

from __future__ import annotations

import sqlite3
import subprocess
from contextlib import closing
from datetime import datetime, timezone
import math
from pathlib import Path
from typing import Any, Iterable, Mapping

MAX_SEARCH = 500
SCHEMA = """
CREATE TABLE IF NOT EXISTS potato_delivery_integrations (
    run_id TEXT NOT NULL,
    workspace TEXT NOT NULL,
    artifact_id TEXT NOT NULL,
    artifact_sha256 TEXT NOT NULL,
    integration_commit TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (run_id, workspace)
);
"""
NEW_SESSION = ("Pour repartir sans tenir compte de cette livraison, /new démarre une session "
               "indépendante.")


class DeliveryUnverifiable(Exception):
    pass


class HistoryRewritten(DeliveryUnverifiable):
    """La base de la livraison n'est plus dans l'histoire du commit de départ."""


def _git(workspace: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(["git", "-C", str(workspace), *args], capture_output=True,
                            check=False)
    if check and result.returncode != 0:
        raise DeliveryUnverifiable(
            f"git {args[0]} : {result.stderr.decode(errors='replace').strip()}")
    return result


# --- Ce que la livraison a écrit --------------------------------------------------

def _post_image_modes(diff: bytes, paths: list[str]) -> dict[str, str]:
    """Mode final de chaque fichier écrit, lu dans le diff figé de l'artefact."""

    modes: dict[str, str] = {}
    current = None
    for line in diff.decode("utf-8", "surrogateescape").splitlines():
        if line.startswith("diff --git "):
            current = next((p for p in paths if line == f"diff --git a/{p} b/{p}"), None)
        elif current is None:
            continue
        elif line.startswith(("new file mode ", "new mode ")):
            modes[current] = line.rsplit(" ", 1)[1]
        elif line.startswith("index ") and current not in modes:
            parts = line.split()
            if len(parts) == 3:  # « index a..b 100644 » : mode inchangé
                modes[current] = parts[2]
    missing = [path for path in paths if path not in modes]
    if missing:
        raise DeliveryUnverifiable(f"mode illisible dans l'artefact pour {', '.join(missing)}")
    return modes


def _expected(store: Any, run: Any, applied: Mapping[str, Any]
              ) -> tuple[dict[str, tuple[str, str] | None], str, str]:
    """Chemin -> (mode, empreinte Git) écrits, ou None pour une suppression."""

    from verified_delivery import DeliveryRefused, _post_image_oids, verified_artifact
    from verify import ArtifactIntegrityError, verify_candidate_artifact

    try:
        artifact, verified_sha = verified_artifact(store, run)
        manifest, diff = verify_candidate_artifact(artifact, str(run.spec.get("base_commit")))
        written = [*manifest["created"], *manifest["modified"]]
        oids = _post_image_oids(diff, written)
    except (DeliveryRefused, ArtifactIntegrityError, KeyError, OSError) as error:
        raise DeliveryUnverifiable(f"artefact vérifié illisible ({error})") from error
    if applied.get("artifact_id") != artifact.id:
        raise DeliveryUnverifiable("la livraison ne désigne pas l'artefact vérifié")
    if applied.get("artifact_sha256") != verified_sha:
        raise DeliveryUnverifiable("l'empreinte de l'artefact livré diffère de celle vérifiée")
    files = applied.get("files")
    if not isinstance(files, dict) or set(files) != {*written, *manifest["deleted"]}:
        raise DeliveryUnverifiable("les chemins livrés ne correspondent pas au manifeste")
    if any(files[path] is not None for path in manifest["deleted"]) \
            or any(files[path] is None for path in written):
        raise DeliveryUnverifiable("les opérations livrées ne correspondent pas au manifeste")
    modes = _post_image_modes(diff, written)
    expected: dict[str, tuple[str, str] | None] = {
        path: (modes[path], oids[path]) for path in written}
    expected.update({path: None for path in manifest["deleted"]})
    return expected, artifact.id, verified_sha


def _delivery_state(store: Any, run_id: str) -> tuple[str, Mapping[str, Any] | None]:
    """« applied » (avec l'événement qui a écrit), « partial », ou « none »."""

    from verified_delivery import (APPLIED, EVENT_PREFIX, last_delivery,
                                   may_have_written_partially)

    events = store.list_events(run_id)
    last = last_delivery(events)
    if last is None:
        return "none", None
    if may_have_written_partially(last):
        return "partial", last
    # Un refus ou un échec annulé après une livraison réussie ne défait rien :
    # ce qui compte est l'événement qui a réellement écrit.
    applied = [event for event in events if event.event_type == f"{EVENT_PREFIX}{APPLIED}"]
    if applied:
        return "applied", {**applied[-1].payload, "applied_at": applied[-1].created_at}
    return "none", last  # refus avant écriture : rien n'a été écrit


def modified_since_delivery(store: Any, run: Any) -> list[str]:
    """Fichiers livrés que le disque ne porte plus tels que vérifiés ; vide si intacts.

    Une livraison APPLIED certifie un contenu précis (empreinte Git de l'artefact
    vérifié), jamais « ce qu'il y a sur le disque ». Toute retouche ultérieure (hôte,
    humain, outil) sort de cette certification : elle est dite, jamais absorbée.
    Une preuve illisible n'est jamais un « intact » : elle est dite comme écart.
    """

    from session_commit import _worktree_gaps
    from verified_delivery import DeliveryRefused

    state, applied = _delivery_state(store, run.id)
    if state != "applied":
        return []
    workspace = Path(str(applied.get("target") or run.spec.get("repository_path") or ""))
    try:
        expected, _artifact, _sha = _expected(store, run, applied)
        if not workspace.is_dir():
            return [f"{workspace} (dépôt livré introuvable)"]
        return _worktree_gaps(workspace.resolve(), expected)
    except (DeliveryUnverifiable, DeliveryRefused, OSError, subprocess.SubprocessError,
            RuntimeError) as error:
        return [f"livraison invérifiable ({error})"]


# --- Où trouver la livraison dans l'histoire --------------------------------------

def _tree(workspace: Path, commit: str, paths: list[str]) -> dict[str, tuple[str, str, str]]:
    output = _git(workspace, "ls-tree", "-z", commit, "--", *paths).stdout
    entries = {}
    for item in output.split(b"\0"):
        if item:
            meta, path = item.split(b"\t", 1)
            mode, kind, oid = meta.decode().split()
            entries[path.decode("utf-8", "surrogateescape")] = (mode, kind, oid)
    return entries


def _gaps(tree: Mapping[str, tuple[str, str, str]],
          expected: Mapping[str, tuple[str, str] | None]) -> dict[str, list[str]]:
    gaps: dict[str, list[str]] = {"missing": [], "content": [], "mode": [], "deleted": []}
    for path, wanted in sorted(expected.items()):
        found = tree.get(path)
        blob = found if found and found[1] == "blob" else None
        if wanted is None:
            if blob:
                gaps["deleted"].append(path)
        elif blob is None:
            gaps["missing"].append(path)
        elif blob[2] != wanted[1]:
            gaps["content"].append(path)
        elif blob[0] != wanted[0]:
            gaps["mode"].append(path)
    return gaps


def _is_ancestor(workspace: Path, commit: str, head: str) -> bool:
    return _git(workspace, "merge-base", "--is-ancestor", commit, head,
                check=False).returncode == 0


def _candidates(workspace: Path, head: str, base: str) -> list[str]:
    """Commits qui descendent de la base de la livraison ET mènent à ``head``.

    Jamais un commit antérieur à cette base : un vieux commit peut contenir par
    hasard le même état (une suppression, un contenu restauré) sans que la
    livraison y ait jamais été intégrée.
    """

    listed = _git(workspace, "rev-list", "--ancestry-path", f"--max-count={MAX_SEARCH}",
                  f"{base}..{head}").stdout.decode()
    return listed.split()


def _rewritten_candidates(workspace: Path, head: str, base: str,
                          applied_at: str | None) -> list[str]:
    """Base hors de l'histoire de ``head`` : commits de ``head`` créés après la livraison.

    Aucun commit accessible depuis la base (donc antérieur à la livraison), aucun
    commit daté d'avant l'écriture : un état identique par hasard n'est pas une
    intégration. Sans date de livraison, rien n'est retenu (échec fermé).
    """

    try:
        written = math.floor(datetime.fromisoformat(str(applied_at)).timestamp())
    except (TypeError, ValueError):
        return []
    excluded = ("--not", base) if _git(workspace, "cat-file", "-e", f"{base}^{{commit}}",
                                       check=False).returncode == 0 else ()
    listed = _git(workspace, "log", f"--max-count={MAX_SEARCH}", "--format=%H %ct", head,
                  *excluded).stdout.decode()
    return [commit for commit, stamp in (line.split() for line in listed.splitlines())
            if int(stamp) >= written]


def _proofs(database: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(str(database), timeout=30, isolation_level=None)
    connection.execute("PRAGMA busy_timeout = 30000")
    connection.executescript(SCHEMA)
    return connection


def _integrated(database: Path, workspace: Path, head: str, run: Any,
                expected: Mapping[str, tuple[str, str] | None], artifact_id: str,
                artifact_sha: str, applied_at: str | None = None,
                ) -> tuple[str | None, dict[str, list[str]]]:
    """Commit d'intégration entre la base de la livraison et ``head``, ou None et les écarts.

    Lève DeliveryUnverifiable si la base de la livraison n'est plus dans
    l'histoire de ``head`` : l'intégration ne peut plus être prouvée.
    """

    base = str(run.spec.get("base_commit") or "")
    paths = sorted(expected)
    if not base:
        raise HistoryRewritten(base)
    if not _is_ancestor(workspace, base, head):
        for commit in _rewritten_candidates(workspace, head, base, applied_at):
            if not any(_gaps(_tree(workspace, commit, paths), expected).values()):
                record_integration(database, run.id, workspace, artifact_id, artifact_sha, commit)
                return commit, {}
        raise HistoryRewritten(base)
    key = (run.id, str(workspace))
    with closing(_proofs(database)) as connection:
        row = connection.execute(
            "SELECT artifact_id, artifact_sha256, integration_commit FROM "
            "potato_delivery_integrations WHERE run_id = ? AND workspace = ?", key).fetchone()
    if (row and row[:2] == (artifact_id, artifact_sha) and row[2] != base
            and _is_ancestor(workspace, base, row[2]) and _is_ancestor(workspace, row[2], head)
            and not any(_gaps(_tree(workspace, row[2], paths), expected).values())):
        return row[2], {}
    for commit in _candidates(workspace, head, base):
        if not any(_gaps(_tree(workspace, commit, paths), expected).values()):
            record_integration(database, run.id, workspace, artifact_id, artifact_sha, commit)
            return commit, {}
    return None, _gaps(_tree(workspace, head, paths), expected)


def record_integration(database: Path, run_id: str, workspace: Path, artifact_id: str,
                       artifact_sha: str, commit: str) -> None:
    """Mémorise le commit qui contient la livraison (relu, jamais cru sur parole)."""

    with closing(_proofs(database)) as connection:
        connection.execute(
            "INSERT OR REPLACE INTO potato_delivery_integrations VALUES (?, ?, ?, ?, ?, ?)",
            (run_id, str(workspace), artifact_id, artifact_sha, commit,
             datetime.now(timezone.utc).isoformat()))


# --- Décision ---------------------------------------------------------------------

def _session_writers(store: Any, run_ids: Iterable[str], workspace: Path) -> list[Any]:
    """Runs d'écriture de la session sur ce workspace, du plus récent au plus ancien."""

    writers = []
    for run_id in run_ids:
        try:
            run = store.get_run(run_id)
        except Exception as error:  # noqa: BLE001 — une preuve illisible n'est jamais ignorée
            raise DeliveryUnverifiable(f"run {run_id[:8]} illisible ({error})") from error
        if (run.spec.get("methodology_binding") or {}).get("execution_role") != "writer":
            continue
        if Path(str(run.spec.get("repository_path") or "")).resolve() == workspace:
            writers.append(run)
    return writers


def delivery_blockers(database: Path, workspace: Path, run_ids: Iterable[str],
                      head: str) -> list[str]:
    """Raisons de bloquer un run qui partirait de ``head`` ; vide s'il peut partir.

    ``run_ids`` : runs de la session, du plus récent au plus ancien. Une erreur
    imprévue bloque : l'absence de preuve n'autorise jamais un run.
    """

    try:
        return _blockers(Path(database), Path(workspace).resolve(), list(run_ids), head)
    except Exception as error:  # noqa: BLE001 — échec fermé
        return [f"Impossible de vérifier que la dernière livraison est intégrée au commit de "
                f"départ ({type(error).__name__}: {error}). Rien n'a été lancé.", NEW_SESSION]


def _blockers(database: Path, workspace: Path, run_ids: list[str], head: str) -> list[str]:
    """Chaque livraison réellement appliquée dans la session doit être intégrée.

    Un run sans écriture (refusé, non approuvé, jamais livré) ne masque pas les
    livraisons antérieures : on remonte au-delà. Les événements sont relus à
    chaque contrôle, donc une application tardive est vue. Une livraison déjà
    intégrée reste dans l'histoire : son contrôle passe tant que l'histoire n'a
    pas été réécrite.
    """

    from store import SQLiteStore

    short = "?"
    checks = []
    with SQLiteStore(database) as store:
        try:
            for run in _session_writers(store, run_ids, workspace):
                short = run.id[:8]
                state, delivery = _delivery_state(store, run.id)
                if state == "none":
                    continue
                if state == "partial":
                    return [f"La livraison du run {short} a peut-être été écrite en partie "
                            f"({delivery['status']} : {delivery.get('reason')}). Polvito ne peut "
                            "pas savoir ce que le commit de départ doit contenir. Pour résoudre : "
                            f"inspecte le dépôt (git status, potato status {short}), remets-le "
                            "dans l'état voulu et commite-le. Rien n'a été lancé.", NEW_SESSION]
                checks.append((run, *_expected(store, run, delivery), delivery.get("applied_at")))
        except DeliveryUnverifiable as error:
            return [f"Impossible de vérifier la livraison du run {short} : {error}. "
                    "Rien n'a été lancé.", NEW_SESSION]
    for run, expected, artifact_id, artifact_sha, applied_at in checks:
        short = run.id[:8]
        try:
            commit, gaps = _integrated(database, workspace, head, run, expected,
                                       artifact_id, artifact_sha, applied_at)
        except HistoryRewritten as rewritten:
            return [f"L'histoire du dépôt a été réécrite : le commit {str(rewritten)[:12]} dont "
                    f"est partie la livraison du run {short} n'est plus dans l'histoire du "
                    f"commit de départ ({head[:12]}). L'intégration de cette livraison ne peut "
                    "plus être prouvée. Rien n'a été lancé.", NEW_SESSION]
        except DeliveryUnverifiable as error:
            return [f"Impossible de vérifier la livraison du run {short} : {error}. "
                    "Rien n'a été lancé.", NEW_SESSION]
        if commit is None:
            return _not_integrated(short, head, gaps)
    return []


def _not_integrated(short: str, head: str, gaps: Mapping[str, list[str]]) -> list[str]:
    lines = [f"La livraison du run {short} n'est intégrée dans aucun commit de l'histoire du "
             f"commit de départ ({head[:12]}). Polvito part de ce commit. Écarts avec lui :"]
    for key, label in (("missing", "absents du commit"),
                       ("content", "contenu différent de la livraison vérifiée"),
                       ("mode", "mode différent (bit exécutable)"),
                       ("deleted", "suppressions non commitées")):
        if gaps.get(key):
            lines.append(f"- {label} : {', '.join(gaps[key])}")
    lines.append("Commite exactement les fichiers livrés (git add <fichiers> && git commit) ; "
                 "tes retouches peuvent venir dans un commit suivant. Puis redis-moi ta "
                 "demande. Rien n'a été lancé.")
    lines.append(NEW_SESSION)
    return lines
