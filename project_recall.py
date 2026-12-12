"""/recall et /bro : retrouver les travaux antérieurs d'un projet, sans aucun appel de modèle.

Sources lues (lecture seule) : lancements des sessions de ce workspace, runs et
missions du runtime, livraisons et commits enregistrés, explications épinglées
(/why, /teach, /blast-radius). Chaque travail affiche une échelle d'états
distincts — proposé, exécuté, vérifié, appliqué, commité — établie chacune par
sa propre preuve : une intention ancienne ne devient jamais un travail terminé.

Le projet est identifié par son dossier physique (identité de S2, figée dans la spec
de chaque run sous `project_identity`) : deux clones d'un même modèle, ou un dossier
recréé au même chemin, ne voient rien l'un de l'autre ; un projet déplacé sur le même
disque garde son historique. Un historique dont l'identité ne peut pas être vérifiée
(ancien run, lancement sans run, mission sans run identifié) n'est jamais rappelé.
Une source absente ou illisible reste absente.

Ce module ne retient aucune préférence et ne modifie aucune consigne : il restitue.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

import project_history as history
from session_intent import _fold

SCHEMA = """
CREATE TABLE IF NOT EXISTS potato_explanations (
    id TEXT PRIMARY KEY,
    session_id TEXT,
    workspace TEXT NOT NULL,
    identity TEXT NOT NULL,
    kind TEXT NOT NULL,
    question TEXT NOT NULL,
    revision TEXT NOT NULL,
    uncommitted_json TEXT NOT NULL,
    run_id TEXT,
    sources_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS potato_explanations_by_workspace
ON potato_explanations(workspace, created_at);
"""
COMMITTED = {"branch_updated", "index_aligned", "recorded"}
STEPS = ("proposé", "exécuté", "vérifié", "appliqué", "commité")
TERMINAL = {"finished", "cancelled", "done", "blocked", "needs_approval"}
MAX_LISTED = 8


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _connect(database: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(str(database), timeout=30, isolation_level=None)
    connection.execute("PRAGMA busy_timeout = 30000")
    connection.executescript(SCHEMA)
    connection.row_factory = sqlite3.Row
    return connection


def _read(database: Path, query: str, arguments: tuple = ()) -> list[sqlite3.Row]:
    if not database.is_file():
        return []
    try:
        with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True, timeout=30)) as conn:
            conn.row_factory = sqlite3.Row
            return conn.execute(query, arguments).fetchall()
    except sqlite3.Error:
        return []


# --- Explications épinglées ----------------------------------------------------------

def record_explanation(database: Path, *, session_id: str | None, pin: history.Pin, kind: str,
                       question: str, sources: dict[str, Any]) -> str:
    identifier = str(uuid.uuid4())
    with closing(_connect(database)) as connection:
        connection.execute(
            "INSERT INTO potato_explanations VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)",
            (identifier, session_id, pin.workspace, pin.identity, kind, question[:2000],
             pin.head, json.dumps(list(pin.dirty)), json.dumps(sources, ensure_ascii=False),
             _now()))
    return identifier


def bind_explanation(database: Path, identifier: str, run_id: str) -> None:
    with closing(_connect(database)) as connection:
        connection.execute("UPDATE potato_explanations SET run_id = ? WHERE id = ? AND run_id "
                           "IS NULL", (run_id, identifier))


def explanations(database: Path, workspace: str, identity: str) -> list[dict[str, Any]]:
    """Explications de ce projet physique, où qu'il ait été (le chemin ne suffit pas)."""

    del workspace  # l'identité physique suit un déplacement ; le chemin, non
    if not identity:
        return []  # identité incertaine : rien n'est rappelé
    rows = _read(database, "SELECT * FROM potato_explanations WHERE identity = ? "
                 "ORDER BY created_at", (identity,))
    found = []
    for row in rows:
        item = dict(row)
        try:
            item["sources"] = json.loads(item.pop("sources_json"))
            item["uncommitted"] = json.loads(item.pop("uncommitted_json"))
        except ValueError:
            item["sources"], item["uncommitted"] = None, []  # corrompu : absent, pas reconstitué
        found.append(item)
    return found


def find_explanation(database: Path, workspace: str, identity: str, kind: str,
                     question: str) -> list[dict[str, Any]]:
    """Explications antérieures de la même question (même genre), la plus récente d'abord."""

    folded = _fold(question)
    return [item for item in reversed(explanations(database, workspace, identity))
            if item["kind"] == kind and _fold(item["question"]) == folded]


# --- Travaux ---------------------------------------------------------------------------

@dataclass
class Work:
    key: str
    title: str
    methodology: str | None
    run_id: str | None
    when: str
    origin: str                     # session <id> | cli | explication
    outcome: str | None = None      # issue du lancement de session
    explanation: dict[str, Any] | None = None
    facts: dict[str, Any] | None = None
    status: dict[str, Any] = field(default_factory=dict)


def collect(runtime_root: Path, workspace: Path | str, *, identity: str | None = None
            ) -> tuple[list[Work], list[str]]:
    """Travaux de ce projet (toutes sessions), du plus ancien au plus récent, et notices."""

    database = Path(runtime_root) / "runtime.db"
    root = str(Path(workspace).resolve())
    identity = identity if identity is not None else history.identity(root)
    if not identity:
        return [], ["Identité du projet incertaine : aucun travail antérieur n'est rappelé."]
    notices: list[str] = []
    works: dict[str, Work] = {}
    # Seule preuve d'appartenance : l'identité figée dans la spec du run (sous son
    # empreinte). Ni le chemin, ni la base Git, partagés avec un dossier recréé.
    identities: dict[str, Any] = {}
    for row in _read(database, "SELECT id, spec_json FROM runs"):
        try:
            identities[row["id"]] = json.loads(row["spec_json"]).get("project_identity")
        except (ValueError, AttributeError):
            identities[row["id"]] = None
    stages: dict[str, set[Any]] = {}
    for row in _read(database, "SELECT mission_id, run_id FROM mission_stages "
                     "WHERE run_id IS NOT NULL"):
        stages.setdefault(row["mission_id"], set()).add(identities.get(row["run_id"]))

    def ours(target: str | None) -> bool:
        if not target:
            return False  # lancement sans run : invérifiable
        if target in identities:
            return identities[target] == identity
        return stages.get(target) == {identity}  # mission : tous ses runs identifiés

    launches = _read(database, "SELECT r.*, s.id AS sid FROM potato_session_runs r JOIN "
                     "potato_sessions s ON s.id = r.session_id ORDER BY r.launched_at")
    for row in launches:
        if not ours(row["run_id"]):
            continue
        key = row["run_id"]
        works[key] = Work(key, history.clean(row["user_message"], 300), row["methodology"],
                          row["run_id"], row["launched_at"], f"session {row['sid'][:8]}",
                          outcome=row["outcome"])
    foreign = 0
    for row in _read(database, "SELECT id, spec_json, created_at FROM runs WHERE parent_run_id "
                     "IS NULL ORDER BY created_at"):
        try:
            spec = json.loads(row["spec_json"])
        except ValueError:
            continue
        if spec.get("project_identity") != identity:
            # Même chemin, autre projet (ou identité invérifiable) : compté, jamais montré.
            foreign += str(spec.get("repository_path")) == root and row["id"] not in works
            continue
        if row["id"] in works:
            continue
        plan = spec.get("decision_plan") or {}
        works[row["id"]] = Work(row["id"], history.clean(spec.get("request") or "", 300),
                                plan.get("selected_methodology") or spec.get("playbook"),
                                row["id"], row["created_at"], "cli")
    for key, work in list(works.items()):
        base = _base_commit(database, work.run_id) if work.run_id else None
        if base and not history.commit_exists(root, base):
            del works[key]  # base inconnue de ce dépôt : l'historique d'un autre projet
            foreign += 1
    found = explanations(database, root, identity)
    for index, item in enumerate(found):
        target = works.get(item["run_id"]) if item["run_id"] else None
        if target is not None:
            target.explanation = item
            # Le sujet posé, pas la consigne composée pour la méthode.
            target.title = history.clean(item["question"], 300)
            target.methodology = item["kind"]
            continue
        if not item["run_id"] and any(
                later["kind"] == item["kind"] and later["revision"] == item["revision"]
                and _fold(later["question"]) == _fold(item["question"])
                for later in found[index + 1:]):
            continue  # proposition reprise ensuite (même question, même révision)
        works[f"explain:{item['id']}"] = Work(
            f"explain:{item['id']}", history.clean(item["question"], 300), item["kind"],
            item["run_id"], item["created_at"], "explication", explanation=item)
    other = _read(database, "SELECT COUNT(*) AS n FROM potato_explanations WHERE workspace = ? "
                  "AND identity != ?", (root, identity))
    foreign += other[0]["n"] if other else 0
    if foreign:
        notices.append(f"{foreign} trace(s) d'un autre dépôt au même chemin ignorée(s) "
                       "(identité du projet différente).")
    ordered = sorted(works.values(), key=lambda work: work.when)
    return ordered, notices


def run_preferences(database: Path, run_id: str | None) -> list[dict[str, Any]]:
    """Préférences figées avec un run (sa spec), jamais celles d'aujourd'hui."""

    rows = _read(database, "SELECT spec_json FROM runs WHERE id = ?", (run_id,))
    if not rows:
        return []
    try:
        import preferences

        return preferences.from_spec(json.loads(rows[0]["spec_json"]))
    except ValueError:
        return []


def conditions_line(database: Path, run_id: str | None) -> str | None:
    if not run_id:
        return None
    frozen = run_preferences(database, run_id)
    if not frozen:
        return "Conditions : aucune préférence appliquée à ce run."
    return ("Conditions : préférences figées avec ce run — " + "; ".join(
        f"« {item.get('text')} » (v{item.get('version')})" for item in frozen[:3]) + ".")


def _base_commit(database: Path, run_id: str | None) -> str | None:
    rows = _read(database, "SELECT spec_json FROM runs WHERE id = ?", (run_id,))
    if not rows:
        return None
    try:
        return json.loads(rows[0]["spec_json"]).get("base_commit") or None
    except ValueError:
        return None


def search(works: Sequence[Work], query: str) -> list[Work]:
    """Travaux dont le texte contient tous les mots de la recherche (accents ignorés)."""

    terms = [term for term in _fold(query).split() if len(term) > 2]
    if not terms:
        return list(works)
    found = []
    for work in works:
        haystack = _fold(" ".join(filter(None, (
            work.title, work.methodology, work.run_id,
            " ".join((work.explanation or {}).get("sources", {}).get("anchors", {})
                     .get("paths", []) if isinstance((work.explanation or {}).get("sources"),
                                                     dict) else [])))))
        if all(term in haystack for term in terms):
            found.append(work)
    return found


# --- États --------------------------------------------------------------------------

def evaluate(runtime_root: Path, workspace: Path | str, work: Work) -> Work:
    """Échelle d'états de ``work``, chacun établi par sa propre preuve enregistrée."""

    import session_bridge as bridge
    import session_context as context

    root = Path(runtime_root)
    database = root / "runtime.db"
    facts = None
    if work.run_id:
        try:
            facts = (context.gather_mission(root, work.run_id)
                     if bridge.is_mission(database, work.run_id)
                     else context.gather(root, work.run_id))
        except Exception:  # noqa: BLE001 — preuves illisibles : absentes, jamais reconstituées
            facts = None
    work.facts = facts
    state = (facts or {}).get("state")
    mission = (facts or {}).get("mission") or {}
    if mission:
        state = mission.get("state")
    if work.run_id and state is None:
        state = bridge.run_state(database, work.run_id)  # état seul, sans autre preuve
    commits = _commits(database, Path(workspace), work.run_id) if work.run_id else []
    status = {
        "proposé": True,
        "exécuté": bool(work.run_id and state in TERMINAL),
        "vérifié": bool(facts and facts.get("result") == "approved"),
        "appliqué": bool(facts and facts.get("delivery") in context.APPLIED),
        "commité": any(item["on_branch"] for item in commits),
        "state": state, "commits": commits,
        "launched": bool(work.run_id),
        "static": bool(work.explanation and work.explanation["kind"] == "blast-radius"),
        "database": database,
    }
    if work.run_id and facts is None:
        status["missing"] = f"preuves du run {work.run_id[:8]} absentes ou illisibles"
    work.status = status
    return work


def _commits(database: Path, workspace: Path, run_id: str) -> list[dict[str, Any]]:
    rows = _read(database, "SELECT commit_sha, branch, state FROM potato_delivery_commits WHERE "
                 "run_id = ? AND workspace = ?", (run_id, str(workspace.resolve())))
    found = []
    for row in rows:
        if row["state"] not in COMMITTED:
            continue
        exists = history.commit_exists(workspace, row["commit_sha"])
        found.append({"sha": row["commit_sha"], "branch": row["branch"], "exists": exists,
                      "on_branch": exists and history.is_ancestor(workspace, row["commit_sha"],
                                                                  "HEAD")})
    return found


def ladder(status: dict[str, Any]) -> str:
    """« exécuté ✓ · vérifié ✓ · appliqué ✗ · commité ✗ » : jamais un état supposé."""

    if status.get("static"):
        return "analyse statique faite (sans modèle, rien à appliquer)"
    if not status.get("launched"):
        return "proposé (jamais exécuté)"
    if not status.get("exécuté"):
        return f"lancé, non terminé (état {status.get('state') or 'inconnu'})"
    return " · ".join(f"{step} {'✓' if status.get(step) else '✗'}" for step in STEPS[1:])


# --- Rendu ---------------------------------------------------------------------------

def _revision_note(work: Work, head: str) -> str | None:
    item = work.explanation
    if not item:
        return None
    if item["revision"] == head:
        return f"Explication liée à la révision {item['revision'][:12]} (= HEAD actuel)."
    return (f"Explication liée à la révision {item['revision'][:12]} ; HEAD actuel "
            f"{head[:12]} : elle ne décrit pas forcément le code actuel.")


def choice_lines(works: Sequence[Work]) -> list[str]:
    lines = []
    for work in works[:MAX_LISTED]:
        run = f"run {work.run_id[:8]}" if work.run_id else "sans run"
        lines.append(f"{work.when[:16].replace('T', ' ')} [{work.methodology or '?'}] {run} — "
                     f"{work.title[:90]} — {ladder(work.status)}")
    return lines


def detail_lines(work: Work, head: str) -> list[str]:
    facts, status = work.facts or {}, work.status
    lines = [f"Objectif : {work.title}", f"Origine : {work.origin}, {work.when[:16].replace('T', ' ')}"
             + (f", méthode {work.methodology}" if work.methodology else "") + "."]
    lines.append("États : " + ladder(status) + ".")
    if work.run_id:
        lines.append(f"Run : {work.run_id} — état {status.get('state') or 'inconnu'}"
                     + (f", résultat {facts['result']}" if facts.get("result") else "") + ".")
    elif work.outcome:
        lines.append(f"Lancement sans run relié (issue : {work.outcome}).")
    if status.get("missing"):
        lines.append(f"Information absente : {status['missing']}.")
    decisions = (facts.get("decisions") or {}).get("reasons") or []
    for reason in decisions[:2]:
        lines.append(f"Décision enregistrée : {history.clean(reason, 200)}")
    synthesis = facts.get("synthesis") or {}
    if synthesis.get("conclusion") and facts.get("result") == "not_approved":
        lines.append(f"Vérification finale : refusée ({facts['result']}, vérificateur "
                     f"{synthesis.get('verifier_verdict') or 'absent'}) ; la conclusion "
                     "ci-dessous n'est pas approuvée.")
    if synthesis.get("conclusion"):
        lines.append(f"{synthesis.get('main_label', 'Conclusion')} (run "
                     f"{(work.run_id or '')[:8]}) : {history.clean(synthesis['conclusion'], 300)}")
    files = facts.get("files") or {}
    delivered = [path for kind in ("created", "modified", "deleted") for path in files.get(kind, [])]
    if delivered:
        lines.append("Fichiers de la livraison vérifiée : " + ", ".join(delivered[:8]) + ".")
    for commit in status.get("commits", []):
        where = "sur la branche actuelle" if commit["on_branch"] else (
            "absent de la branche actuelle" if commit["exists"] else "introuvable dans le dépôt")
        lines.append(f"Commit {commit['sha'][:10]} ({commit['branch']}) : {where}.")
    blockers = _blockers(work)
    for blocker in blockers:
        lines.append(f"Blocage : {blocker}")
    next_step = (facts.get("report") or {}).get("next_step")
    if next_step:
        lines.append(f"Prochaine action proposée (non exécutée) : {history.clean(next_step, 240)}")
    note = _revision_note(work, head)
    if note:
        lines.append(note)
    if work.run_id and work.status.get("database"):
        line = conditions_line(work.status["database"], work.run_id)
        if line:
            lines.append(line)
    sources = (work.explanation or {}).get("sources")
    if work.explanation and not isinstance(sources, dict):
        lines.append("Sources de l'explication : enregistrement illisible (non reconstitué).")
    elif isinstance(sources, dict):
        if sources.get("kind") == "blast-radius":
            observed = sources.get("observed") or {}
            lines.append("Impact observé alors : " + ", ".join(
                observed.get("consumers") or ["aucun consommateur"])[:200] + ".")
        anchors = (sources.get("anchors") or {}).get("lines") or []
        cited = [f"{item['path']}:{item['line']}" for item in anchors[:4]]
        commits = [item["sha"][:10] for item in sources.get("commits", [])[:4]]
        if cited or commits:
            lines.append("Sources consultées : " + ", ".join(cited + [f"commit {sha}"
                                                                      for sha in commits]) + ".")
    return lines


def _blockers(work: Work) -> list[str]:
    facts, status = work.facts or {}, work.status
    found = []
    if status.get("state") in {"blocked", "needs_approval"}:
        found.append(f"run {status['state']}")
    if facts.get("result") and facts["result"] not in {"approved"}:
        found.append(f"résultat {facts['result']}")
    if facts.get("delivery") == "human_required":
        found.append("livraison en attente d'un humain (human_required)")
    if work.outcome and work.outcome not in {"finished", "reattached"} and not work.run_id:
        found.append(f"lancement {work.outcome}")
    return found


def bro_lines(work: Work, head: str) -> list[str]:
    """Au plus sept lignes : objectif, état, résultat, blocage, prochaine action, source."""

    facts, status = work.facts or {}, work.status
    synthesis = facts.get("synthesis") or {}
    result = (history.clean(synthesis["conclusion"], 200) if synthesis.get("conclusion")
              else facts.get("result") or None)
    if result and facts.get("result") == "not_approved":
        # Une conclusion refusée n'est jamais restituée comme un résultat acquis.
        result = f"NON APPROUVÉ par la vérification finale ({facts['result']}) — {result}"
    elif result and facts.get("result") == "finished_unverified":
        result = f"non vérifié (aucune vérification finale prévue) — {result}"
    blockers = _blockers(work)
    next_step = (facts.get("report") or {}).get("next_step")
    lines = [f"Objectif : {work.title[:160]}", f"État : {ladder(status)}"]
    lines.append(f"Résultat : {result}" if result else "Résultat : absent des preuves.")
    lines.append(f"Blocage : {'; '.join(blockers)}" if blockers else "Blocage : aucun enregistré.")
    lines.append(f"Prochaine action proposée : {history.clean(next_step, 160)}" if next_step
                 else "Prochaine action : aucune enregistrée.")
    note = _revision_note(work, head)
    source = f"run {work.run_id[:8]}" if work.run_id else "explication sans run"
    lines.append(f"Source : {source}" + (f" — {note}" if note else "."))
    missing = [label for label, value in (("résultat", result), ("prochaine action", next_step))
               if not value]
    if missing or status.get("missing"):
        lines.append("Manque : " + ", ".join(filter(None, [*missing, status.get("missing")])) + ".")
    return lines[:7]
