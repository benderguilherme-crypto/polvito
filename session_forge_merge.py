"""Suivi d'une PR publiée, correction CI bornée et merge contrôlé, depuis `potato session`.

- `observe` lit la PR, les vérifications de son commit exact et ce qui empêche le
  merge ; chaque lecture est journalisée (l'état survit à la fermeture). Une
  absence de vérifications n'est jamais une réussite.
- `plan_fix` prépare une correction de l'échec CI par le parcours bug-fix existant,
  avec un budget explicite (plafond du governor) : une seule par commit en échec,
  au plus MAX_FIX_ROUNDS par PR.
- `plan_merge` / `execute_merge` : confirmation distincte portant sur la PR et les
  commits source/cible ; juste avant l'action, tout est relu (commits couverts,
  vérifications, règles GitHub). Le merge est épinglé sur le commit confirmé et
  n'emploie aucun contournement. Le résultat distant est relu : fusionné, refusé
  ou indéterminé ; une interruption est constatée avant toute nouvelle action.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Mapping

from github_forge import CI_LABELS, FAILURE, MERGE_BLOCKERS, SUCCESS, ForgeError
import ci_diagnostics
from session_forge import (ForgeFactory, ForgeRefused, _git, covered_commits, latest, record,
                           remote_sha, update)

MAX_FIX_ROUNDS = 2
MAX_FIX_BUDGET = 20
OPEN_STATES = ("pr_open",)
PENDING_MERGE = ("merge_requested", "merge_unknown")


def _published(database: Path, workspace: Path) -> dict[str, Any]:
    row = latest(database, workspace, "publish", *OPEN_STATES)
    if row is None or not row.get("pr_number"):
        raise ForgeRefused(["Aucune PR publiée depuis ce dépôt : /publish d'abord."])
    return row


def merge_blockers(pull: Mapping[str, Any]) -> list[str]:
    if pull.get("merged"):
        return ["la PR est déjà fusionnée"]
    if pull.get("state") != "open":
        return ["la PR est fermée"]
    blockers = []
    if pull.get("draft"):
        blockers.append(MERGE_BLOCKERS["draft"])
    if pull.get("mergeable") is False and pull.get("mergeable_state") != "dirty":
        blockers.append(MERGE_BLOCKERS["dirty"])
    state = pull.get("mergeable_state") or "unknown"
    if state not in {"clean", "has_hooks"}:
        blockers.append(MERGE_BLOCKERS.get(state, f"état GitHub « {state} »"))
    return blockers


def observe(database: Path, workspace: Path, forge_factory: ForgeFactory
            ) -> tuple[dict[str, Any], list[str]]:
    """État courant de la PR publiée ; journalisé, jamais conclu au-delà du lu."""

    row = _published(database, workspace)
    notes = recover_merge(database, workspace, forge_factory)
    forge = forge_factory(row["repo"])
    try:
        pull = dict(forge.fetch({"number": row["pr_number"]}))
    except ForgeError as error:
        return {"state": "unavailable"}, [*notes, f"PR #{row['pr_number']} : lecture GitHub "
                                          f"indisponible ({error})."]
    ci = dict(forge.comments_checks({"head_sha": pull["head_sha"]}))
    causes = forge.failure_causes(ci.get("items") or ()) if ci["state"] == FAILURE else []
    observation = {"pull": pull, "ci": ci, "blockers": merge_blockers(pull),
                   "published_head": row["head_sha"], "causes": causes}
    record(database, workspace=row["workspace"], repo=row["repo"], kind="observe",
           source_branch=row["source_branch"], target=row["target"],
           head_sha=pull["head_sha"] or "", state=ci["state"], pr_number=row["pr_number"],
           pr_url=row["pr_url"], detail=observation)
    lines = [*notes, f"PR #{pull['number']} — {pull['url']} ({pull['state']}"
             + (", fusionnée" if pull["merged"] else "") + ")",
             f"  source {pull['head_ref']} @ {str(pull['head_sha'])[:12]} → cible "
             f"{pull['base_ref']} @ {str(pull['base_sha'])[:12]}"]
    if pull.get("base_ref") != row["target"]:
        lines.append(f"  ATTENTION : la PR vise {pull.get('base_ref')}, pas la cible publiée "
                     f"{row['target']} : merge refusé tant que ce n'est pas corrigé.")
    if pull["head_sha"] != row["head_sha"]:
        lines.append(f"  ATTENTION : la PR pointe sur {str(pull['head_sha'])[:12]}, pas sur le "
                     f"commit publié {row['head_sha'][:12]} : preuves de Polvito invalidées.")
    lines.append(f"  vérifications du commit {str(ci['sha'])[:12]} : {CI_LABELS[ci['state']]}"
                 + (f" — {ci['error']}" if ci.get("error") else ""))
    lines += [f"    {item['state']:<9} {item['name']} ({item['conclusion'] or 'en cours'})"
              for item in ci.get("items") or ()]
    for cause in causes:
        lines.append(f"  cause : {cause['name']} — {cause['conclusion']} — provenance : "
                     f"{cause['provenance']}")
        lines += [f"    | {text}" for text in cause["excerpt"].splitlines()[-8:]]
    if causes:
        lines.append("  Correction possible : /fix-ci <budget> (bug-fix borné, après ton « oui »).")
    blockers = observation["blockers"]
    lines.append("  merge : " + ("aucun empêchement signalé par GitHub" if not blockers
                                 else "bloqué — " + " ; ".join(blockers)))
    return observation, lines


# --- Correction CI bornée ---------------------------------------------------------------

def plan_fix(database: Path, workspace: Path, forge_factory: ForgeFactory,
             budget: int | None) -> dict[str, Any]:
    if budget is None or not 1 <= budget <= MAX_FIX_BUDGET:
        raise ForgeRefused([f"Indique un budget explicite : /fix-ci <invocations> "
                            f"(1 à {MAX_FIX_BUDGET})."])
    observation, _ = observe(database, workspace, forge_factory)
    ci, pull = observation.get("ci") or {}, observation.get("pull") or {}
    if ci.get("state") != FAILURE or pull.get("head_sha") != observation.get("published_head"):
        raise ForgeRefused(["Aucun échec CI à corriger sur le commit publié "
                            f"({CI_LABELS.get(ci.get('state'), 'état inconnu')})."])
    number, sha = pull["number"], pull["head_sha"]
    branch = _git(workspace, "symbolic-ref", "-q", "--short", "HEAD", check=False)
    row = _published(database, workspace)
    on_source = branch == row["source_branch"] or (
        row["source_branch"].startswith("potato/") and branch == row["target"])
    if _git(workspace, "rev-parse", "HEAD") != sha or not on_source:
        raise ForgeRefused([f"Le dépôt local n'est pas sur le commit de la PR ({sha[:12]}, "
                            f"branche {row['source_branch']}) : la correction partirait "
                            "d'une autre base."])
    rounds = _fixes(database, workspace, number)
    if any(item["head_sha"] == sha for item in rounds):
        raise ForgeRefused([f"Une correction a déjà été lancée pour l'échec de {sha[:12]} : "
                            "pas de nouvel essai automatique."])
    if len(rounds) >= MAX_FIX_ROUNDS:
        raise ForgeRefused([f"{MAX_FIX_ROUNDS} corrections déjà tentées sur la PR #{number} : "
                            "Polvito s'arrête là."])
    # Consigne fixe (PR et commit validés) ; les journaux restent des données jointes.
    try:
        text = ci_diagnostics.instruction(number, sha)
        diagnostics = ci_diagnostics.build(row["repo"], number, sha, observation["causes"])
    except ci_diagnostics.DiagnosticsInvalid as error:
        raise ForgeRefused([f"Correction non proposée : {error}."]) from None
    return {"workspace": str(workspace), "repo": row["repo"], "number": number,
            "sha": sha, "budget": budget, "instruction": text, "diagnostics": diagnostics,
            "round": len(rounds) + 1}


def _fixes(database: Path, workspace: Path, number: int) -> list[dict[str, Any]]:
    from contextlib import closing

    from session_forge import _journal

    with closing(_journal(database)) as connection:
        rows = connection.execute(
            "SELECT head_sha, state FROM potato_forge_actions WHERE workspace = ? AND "
            "kind = 'fix' AND pr_number = ?", (str(workspace), number)).fetchall()
    return [dict(row) for row in rows]


def record_fix(database: Path, plan: Mapping[str, Any], row: Mapping[str, Any]) -> int:
    return record(database, workspace=plan["workspace"], repo=row["repo"], kind="fix",
                  source_branch=row["source_branch"], target=row["target"],
                  head_sha=plan["sha"], state="launched", pr_number=plan["number"],
                  detail={"budget": plan["budget"], "round": plan["round"],
                          "instruction": plan["instruction"],
                          "diagnostics": plan["diagnostics"]})


# --- Merge contrôlé ---------------------------------------------------------------------

@dataclass(frozen=True)
class MergePlan:
    workspace: str
    repo: str
    number: int
    url: str
    head_sha: str
    target: str
    target_sha: str
    commits: tuple[tuple[str, str], ...]
    checks: tuple[tuple[str, str], ...]

    def signature(self) -> dict[str, Any]:
        return json.loads(json.dumps(asdict(self)))


def plan_merge(database: Path, workspace: Path, forge_factory: ForgeFactory) -> MergePlan:
    workspace = Path(workspace).resolve()
    observation, _ = observe(database, workspace, forge_factory)
    pull, ci = observation.get("pull"), observation.get("ci") or {}
    if not pull:
        raise ForgeRefused(["État de la PR indisponible : merge non proposé."])
    row = _published(database, workspace)
    problems = []
    if pull["head_sha"] != row["head_sha"]:
        problems.append("la PR ne pointe plus sur le commit publié par Polvito")
    if pull.get("base_ref") != row["target"]:
        problems.append(f"la PR vise maintenant {pull.get('base_ref')}, pas {row['target']} "
                        "(cible publiée)")
    if ci.get("sha") != pull["head_sha"] or ci.get("state") != SUCCESS:
        problems.append(f"vérifications {CI_LABELS.get(ci.get('state'), 'inconnues')} sur "
                        f"{str(ci.get('sha'))[:12]} (il faut des vérifications réussies)")
    problems += observation["blockers"]
    try:  # ordre de la pile : parent fusionné d'abord, verdict de pile à jour
        import pr_stack

        problems += pr_stack.merge_problems(database, row["repo"], forge_factory(row["repo"]),
                                            pull)
    except ForgeError as error:
        problems.append(f"pile de PR illisible ({error}) : ordre de merge non vérifiable")
    target_sha = remote_sha(workspace, _remote(workspace), row["target"]) or ""
    commits: list[dict[str, Any]] = []
    if not problems:
        _git(workspace, "fetch", "-q", "--no-tags", _remote(workspace),
             f"refs/heads/{row['target']}")
        base = _git(workspace, "merge-base", target_sha, pull["head_sha"], check=False)
        if not base:
            problems.append("ancêtre commun introuvable entre la cible et la PR")
        else:
            commits, uncovered = covered_commits(database, workspace, base, pull["head_sha"])
            problems += uncovered
    if problems:
        raise ForgeRefused([f"Merge de la PR #{pull['number']} refusé :",
                            *[f"  {item}" for item in problems]])
    return MergePlan(str(workspace), row["repo"], pull["number"], pull["url"],
                     pull["head_sha"], row["target"], target_sha,
                     tuple((item["sha"], item["subject"]) for item in commits),
                     tuple(sorted((str(item["name"]), str(item["conclusion"]))
                                  for item in ci.get("items") or ())))


def _remote(workspace: Path) -> str:
    from session_forge import github_remote

    return github_remote(workspace)[0]


def describe_merge(plan: MergePlan) -> list[str]:
    return [f"Merge de la PR #{plan.number} sur {plan.repo} — {plan.url}",
            f"  source : {plan.head_sha[:12]} → cible {plan.target} @ {plan.target_sha[:12]}",
            "  commits fusionnés :",
            *[f"    {sha[:12]} {subject}" for sha, subject in plan.commits],
            "  vérifications : " + ", ".join(f"{name} {conclusion}"
                                            for name, conclusion in plan.checks),
            "Le merge est épinglé sur ce commit source ; aucune protection n'est contournée.",
            f"Je fusionne la PR #{plan.number} ? (oui/non)"]


def execute_merge(database: Path, confirmed: Mapping[str, Any],
                  forge_factory: ForgeFactory) -> list[str]:
    workspace = Path(confirmed["workspace"])
    plan = plan_merge(database, workspace, forge_factory)
    stale = sorted(key for key, value in plan.signature().items() if confirmed.get(key) != value)
    if stale:
        raise ForgeRefused([f"La confirmation de merge est périmée ({', '.join(stale)} "
                            "changé). Redemande /merge."])
    row = _published(database, workspace)
    action = record(database, workspace=plan.workspace, repo=plan.repo, kind="merge",
                    source_branch=row["source_branch"], target=plan.target,
                    head_sha=plan.head_sha, state="merge_requested", pr_number=plan.number,
                    pr_url=plan.url)
    forge = forge_factory(plan.repo)
    try:
        answer = forge.merge({"number": plan.number, "head_sha": plan.head_sha})
    except ForgeError as error:
        if error.status in {403, 405, 409, 422}:
            update(database, action, state="merge_refused", detail={"error": str(error)})
            raise ForgeRefused([f"GitHub a refusé le merge de la PR #{plan.number} : "
                                f"{error}"]) from None
        answer = {"merged": None, "message": str(error)}
    return _conclude_merge(database, action, forge, plan.number, answer)


def _conclude_merge(database: Path, action: int, forge: Any, number: int,
                    answer: Mapping[str, Any]) -> list[str]:
    """Le résultat distant fait foi : fusionné, refusé, ou indéterminé."""

    try:
        pull = forge.fetch({"number": number})
    except ForgeError as error:
        update(database, action, state="merge_unknown", detail={"answer": dict(answer)})
        return [f"Merge de la PR #{number} : résultat encore indéterminé ({error}). "
                "/pr le constatera ; aucune nouvelle demande ne sera envoyée avant."]
    if pull.get("merged"):
        update(database, action, state="merged",
               detail={"merge_commit": pull.get("merge_commit_sha")})
        return [f"PR #{number} fusionnée (vérifié sur GitHub) : commit "
                f"{str(pull.get('merge_commit_sha'))[:12]}."]
    if answer.get("merged") is False or pull.get("state") != "open":
        update(database, action, state="merge_refused", detail={"answer": dict(answer)})
        return [f"PR #{number} non fusionnée : {answer.get('message') or pull.get('state')}."]
    update(database, action, state="merge_unknown", detail={"answer": dict(answer)})
    return [f"Merge de la PR #{number} : résultat encore indéterminé (PR toujours ouverte). "
            "/pr le constatera ; aucune nouvelle demande ne sera envoyée avant."]


def recover_merge(database: Path, workspace: Path, forge_factory: ForgeFactory) -> list[str]:
    """Un merge interrompu est constaté sur GitHub avant toute autre action."""

    row = latest(database, workspace, "merge")
    if row is None or row["state"] not in PENDING_MERGE:
        return []
    forge = forge_factory(row["repo"])
    try:
        pull = forge.fetch({"number": row["pr_number"]})
    except ForgeError as error:
        return [f"Merge de la PR #{row['pr_number']} toujours indéterminé ({error})."]
    if pull.get("merged"):
        update(database, row["id"], state="merged",
               detail={"merge_commit": pull.get("merge_commit_sha"), "recovered": True})
        return [f"Constaté : la PR #{row['pr_number']} a bien été fusionnée "
                f"({str(pull.get('merge_commit_sha'))[:12]})."]
    update(database, row["id"], state="not_merged", detail={"recovered": True})
    return [f"Constaté : la PR #{row['pr_number']} n'a pas été fusionnée ; un nouveau merge "
            "demandera une nouvelle confirmation."]
