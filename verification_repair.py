"""Réparation automatique après une vérification officielle rouge.

Avant ce module, un parcours d'écriture s'arrêtait au premier échec de ses
recettes officielles : writer → verify rouge → run bloqué. Le chantier ne
crée pas de second moteur. Il réutilise le mécanisme déjà présent pour la
réparation de review : des branches conditionnelles compilées dans le DAG figé
(`activation`), lancées seulement si leur condition se réalise, sautées sinon.

Chaque tour de réparation est une paire de tâches ordinaires :

* `repair-N` (writer) reçoit l'artefact rouge, les recettes en échec et leurs
  erreurs utiles, corrige dans un clone isolé repartant de cet artefact ;
* `verify-repair-N` (verify) relance d'abord les recettes en échec, puis le
  reste de l'ensemble obligatoire sur le même artefact.

Les identités, empreintes et attributions restent celles du moteur existant :
chaque artefact réparé est un artefact writer à part entière, produit par son
propre Attempt et attribué à son propre profil.

Ce qui n'est pas imputable au code (sandbox, environnement, outil absent,
secret manquant, recette inexécutable) n'ouvre aucune réparation : le run
s'arrête avec la vraie raison, pour un humain.
"""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

# Condition d'activation, lue par `program.repair_activation_state`.
VERIFICATION_FAILED = "verification_failed"
DEFAULT_REPAIR_ROUNDS = 3
# Tentatives d'agent par tour : la première, puis une reprise (autre writer
# admissible s'il existe, sinon le même). Jamais de boucle ouverte.
REPAIR_AGENT_ATTEMPTS = 2
DIAGNOSIS_TASK_ID = "repair-diagnosis"
DIAGNOSTICIAN_ROLE = "repair_diagnostician"
FEEDBACK_ROLE = "verification_feedback"
FEEDBACK_SCHEMA = "potato.verification_feedback.v1"

CODE = "code"
ENVIRONMENT = "environment"

# Événements writer qui ouvrent une reprise contrôlée. Un arrêt non confirmé
# (processus peut-être vivant) ou une annulation n'en ouvrent jamais.
RETRIABLE_WRITER_EVENTS = frozenset({
    "writer.failed", "writer.timed_out", "writer.start_failed",
    "writer.change_scope_rejected",
})

# Bornes du retour d'erreurs : utile au réparateur, jamais un journal entier.
EXCERPT_LIMIT = 6_000
FEEDBACK_EXCERPT_BUDGET = 24_000
DIFF_LIMIT = 60_000

# Signatures d'un échec que le code candidat ne peut pas corriger. Elles sont
# volontairement étroites : dans le doute, l'échec reste imputé au code.
ENVIRONMENT_SIGNATURES: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (name, re.compile(pattern))
    for name, pattern in (
        # Le confinement Seatbelt refuse réseau et écritures hors workspace.
        ("sandbox_denied", r"Operation not permitted"),
        ("sandbox_denied", r"\bdeny\(\d+\)"),
        ("permission_denied", r"PermissionError: \[Errno 13\]"),
        ("read_only_filesystem", r"Read-only file system"),
        ("disk_full", r"No space left on device"),
        ("resource_exhausted", r"Too many open files"),
        ("network_unavailable",
         r"Temporary failure in name resolution|nodename nor servname|"
         r"Could not resolve host|Network is unreachable"),
        ("tool_missing",
         r"No module named '?(?:pytest|unittest|coverage)'?(?:\s|$)|"
         r"command not found"),
        ("credentials_missing",
         r"(?i)\b(?:api[_ -]?key|access[_ -]?token|credentials?|secret)\b"
         r"[^\n]{0,40}\b(?:missing|not set|not configured)\b"),
    )
)
# Codes de sortie qui disent que la commande n'a pas pu tourner.
ENVIRONMENT_EXIT_CODES = {126: "tool_not_executable", 127: "tool_missing"}
# Codes pytest : 3 erreur interne, 4 usage invalide de la recette.
PYTEST_ENVIRONMENT_EXIT_CODES = {3: "test_runner_internal_error", 4: "recipe_invalid"}
ENVIRONMENT_REASONS = {
    "environment_error": "verification_environment_error",
    "official_recipe_absent": "official_recipe_absent",
    "invalid_output_pattern": "recipe_invalid",
}


def repair_task_id(round_number: int) -> str:
    return f"repair-{round_number}"


def verify_task_id(round_number: int) -> str:
    return f"verify-repair-{round_number}"


@dataclass(frozen=True)
class RecipeClass:
    recipe_id: str | None
    kind: str
    signal: str


@dataclass(frozen=True)
class FailureClassification:
    """`code` ouvre une réparation ; `environment` arrête pour un humain."""

    kind: str
    reason: str
    recipes: tuple[RecipeClass, ...]

    @property
    def repairable(self) -> bool:
        return self.kind == CODE

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "reason": self.reason,
            "recipes": [
                {"recipe_id": item.recipe_id, "class": item.kind, "signal": item.signal}
                for item in self.recipes
            ],
        }


def _is_pytest(command: Any) -> bool:
    return isinstance(command, list) and "pytest" in " ".join(map(str, command))


def classify_recipe(details: Mapping[str, Any], verdict: str, output: str) -> RecipeClass:
    """Classe une recette obligatoire non passée, à partir de sa preuve seule."""

    recipe_id = details.get("recipe_id")
    reason = details.get("reason")
    if isinstance(reason, str) and reason.startswith("recipe_expect_"):
        # Recette mal déclarée (`expect` absent ou invalide) : le code n'y peut rien.
        return RecipeClass(recipe_id, ENVIRONMENT, "recipe_invalid")
    if verdict == "inconclusive" or reason in ENVIRONMENT_REASONS:
        return RecipeClass(recipe_id, ENVIRONMENT,
                           ENVIRONMENT_REASONS.get(str(reason), "verification_inconclusive"))
    exit_code = details.get("exit_code")
    if exit_code in ENVIRONMENT_EXIT_CODES:
        return RecipeClass(recipe_id, ENVIRONMENT, ENVIRONMENT_EXIT_CODES[exit_code])
    if _is_pytest(details.get("command")) and exit_code in PYTEST_ENVIRONMENT_EXIT_CODES:
        return RecipeClass(recipe_id, ENVIRONMENT, PYTEST_ENVIRONMENT_EXIT_CODES[exit_code])
    for name, pattern in ENVIRONMENT_SIGNATURES:
        if pattern.search(output or ""):
            return RecipeClass(recipe_id, ENVIRONMENT, name)
    return RecipeClass(recipe_id, CODE, str(reason or "official_check_failed"))


def classify_failure(failures: Iterable[tuple[Mapping[str, Any], str, str]]) -> FailureClassification:
    """Une seule recette d'environnement suffit à refuser la réparation.

    Corriger le code ne rendrait jamais verte une recette que le sandbox ou
    l'environnement empêche de tourner : l'approbation resterait impossible,
    et chaque tour dépenserait du budget pour rien.
    """

    classes = tuple(classify_recipe(details, verdict, output)
                    for details, verdict, output in failures)
    if not classes:
        return FailureClassification(ENVIRONMENT, "no_failing_recipe_evidence", ())
    environment = [item for item in classes if item.kind == ENVIRONMENT]
    if environment:
        signals = sorted({item.signal for item in environment})
        return FailureClassification(ENVIRONMENT, ",".join(signals), classes)
    return FailureClassification(CODE, "official_checks_failed", classes)


def failure_excerpt(output: str, limit: int = EXCERPT_LIMIT) -> str:
    """Les erreurs utiles d'une sortie : résumé, lignes d'erreur, puis la fin."""

    text = output or ""
    if len(text) <= limit:
        return text
    lines = text.splitlines()
    parts: list[str] = []
    marker = next((index for index, line in enumerate(lines)
                   if "short test summary info" in line), None)
    if marker is not None:
        parts.append("\n".join(lines[marker:marker + 60]))
    errors = list(dict.fromkeys(
        line for line in lines
        if line.startswith(("E ", "ERROR ", "FAILED "))
        or re.match(r"^\S.*(?:Error|Exception):", line)
    ))[:80]
    if errors:
        parts.append("\n".join(errors))
    parts.append("\n".join(lines[-30:]))
    excerpt = "\n...\n".join(parts)
    return excerpt[:limit]


def build_feedback(
    *,
    verify_task: str,
    round_number: int,
    artifact: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    recipe_ids: Sequence[str],
    classification: FailureClassification,
    candidate_diff: str,
) -> dict[str, Any]:
    """Rapport compact d'une vérification rouge, borné pour la liaison d'entrées.

    `rows` : une entrée par recette exécutée, avec `verification_id`,
    `evidence_id`, `verdict`, `details` et `output`.
    """

    budget = FEEDBACK_EXCERPT_BUDGET
    failed: list[dict[str, Any]] = []
    passed: list[str] = []
    for row in rows:
        details = row["details"]
        recipe = details.get("recipe") if isinstance(details.get("recipe"), Mapping) else {}
        if row["verdict"] == "passed":
            passed.append(str(details.get("recipe_id")))
            continue
        excerpt = failure_excerpt(row["output"], min(EXCERPT_LIMIT, max(budget, 500)))
        budget -= len(excerpt)
        failed.append({
            "recipe_id": details.get("recipe_id"),
            "required": recipe.get("required", True) is not False,
            "command": details.get("command") or recipe.get("command"),
            "exit_code": details.get("exit_code"),
            "reason": details.get("reason"),
            "verification_id": row["verification_id"],
            "evidence_id": row["evidence_id"],
            "excerpt": excerpt,
        })
    executed = {str(row["details"].get("recipe_id")) for row in rows}
    return {
        "schema": FEEDBACK_SCHEMA,
        "verify_task": verify_task,
        "round": round_number,
        "artifact": dict(artifact),
        "classification": classification.as_dict(),
        "failed_recipes": failed,
        "passed_recipes": sorted(passed),
        "not_run_recipes": sorted(item for item in recipe_ids if item not in executed),
        "candidate_diff": candidate_diff[:DIFF_LIMIT],
        "candidate_diff_truncated": len(candidate_diff) > DIFF_LIMIT,
    }


def ordered_recipes(
    recipes: Sequence[Mapping[str, Any]], failed_ids: Iterable[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Recettes en échec d'abord (vérification ciblée), puis toutes les autres.

    Chaque lot passé au vérificateur officiel doit contenir une recette
    obligatoire. Un reste fait seulement de recettes facultatives rejoint donc
    le lot ciblé ; sans recette obligatoire ciblée, l'ensemble tourne d'un seul
    tenant.
    """

    failed = set(failed_ids)
    targeted = [dict(item) for item in recipes if str(item.get("id")) in failed]
    rest = [dict(item) for item in recipes if str(item.get("id")) not in failed]
    if not any(item.get("required", True) for item in targeted):
        return [dict(item) for item in recipes], []
    if not any(item.get("required", True) for item in rest):
        return targeted + rest, []
    return targeted, rest


def repair_metadata(task_metadata: Mapping[str, Any]) -> Mapping[str, Any] | None:
    value = task_metadata.get("verification_repair")
    return value if isinstance(value, Mapping) else None


def diagnosis_profile(routing_plan: Mapping[str, Any] | None, writer: str | None) -> str | None:
    """Un diagnosticien indépendant du writer : juge, vérificateur, sinon un autre profil."""

    if not isinstance(routing_plan, Mapping):
        return None
    assignment = routing_plan.get("role_assignment")
    assignment = assignment if isinstance(assignment, Mapping) else {}
    team = routing_plan.get("team") if isinstance(routing_plan.get("team"), Mapping) else {}
    ordered = [
        assignment.get("judge"), assignment.get("verifier"),
        team.get("judge"), team.get("reviewer"),
        *(routing_plan.get("agents") or ()),
    ]
    return next((item for item in ordered
                 if isinstance(item, str) and item and item != writer), None)


def writer_fallbacks(routing_plan: Mapping[str, Any] | None, writer: str | None) -> list[str]:
    """Writers de repli, dans l'ordre déjà décidé par la sélection figée du run.

    Aucune nouvelle sélection : le classement vient de `selection_evidence`
    quand il nomme ce writer, sinon du pool autorisé du plan.
    """

    if not isinstance(routing_plan, Mapping):
        return []
    ranked: list[str] = []
    for entry in routing_plan.get("selection_evidence") or ():
        if isinstance(entry, Mapping) and entry.get("selected") == writer:
            ranked = [item for item in entry.get("ranked") or () if isinstance(item, str)]
            break
    pool = [item for item in routing_plan.get("agents") or () if isinstance(item, str)]
    ordered = ranked or pool
    if pool:
        # Le pool autorisé par l'opérateur borne toujours le repli.
        ordered = [item for item in ordered if item in pool]
    return [item for item in dict.fromkeys(ordered) if item != writer]


def compile_verification_repairs(
    *,
    writer_task: Mapping[str, Any],
    verify_task: Mapping[str, Any],
    methodology: str,
    rounds: int = DEFAULT_REPAIR_ROUNDS,
) -> list[dict[str, Any]]:
    """Chaîne bornée : `rounds` paires repair/verify, un diagnostic avant la dernière.

    Toutes les tâches existent dans le DAG figé et ne tournent que si la
    vérification précédente a échoué pour une raison imputable au code.
    """

    from multi_agent import _role_task

    routing_plan = writer_task.get("routing_plan")
    writer_profile = writer_task.get("profile")
    tasks: list[dict[str, Any]] = []
    previous_verify = str(verify_task["id"])
    previous_writer = str(writer_task["id"])
    for round_number in range(1, rounds + 1):
        activation = {"when": VERIFICATION_FAILED, "source": previous_verify}
        depends_on = [previous_verify]
        diagnosis = None
        if rounds >= 2 and round_number == rounds:
            # Plusieurs échecs persistent : un regard indépendant lit l'historique
            # des vérifications avant la dernière réparation. Il est facultatif :
            # son absence n'empêche pas la réparation.
            diagnosis = _role_task(
                DIAGNOSIS_TASK_ID,
                "Diagnose why the candidate still fails its official checks after "
                "repeated repairs. Compare the successive failures, name the root "
                "cause and the smallest correction. Do not write code.",
                methodology=methodology,
                role=DIAGNOSTICIAN_ROLE,
                depends_on=(previous_verify,),
                required=False,
                output_contract={
                    "root_cause": "string", "evidence": "list",
                    "recommended_changes": "list", "persisting_failures": "list",
                },
                routing_plan=routing_plan if isinstance(routing_plan, Mapping) else None,
                profile=diagnosis_profile(routing_plan, writer_profile),
                activation=activation,
            )
            diagnosis["verification_repair"] = {
                "round": round_number, "of": rounds, "diagnosis": True,
                "failed_verify": previous_verify,
            }
            tasks.append(diagnosis)
            depends_on.append(DIAGNOSIS_TASK_ID)
        repair = {
            key: copy.deepcopy(value)
            for key, value in writer_task.items()
            if key in {"change_scope", "required_capabilities", "routing_plan",
                       "task_type", "profile", "timeout_seconds"}
        }
        repair.update({
            "id": repair_task_id(round_number),
            "kind": "writer",
            "objective": str(writer_task.get("objective", "")),
            "depends_on": depends_on,
            "required": False,
            "activation": dict(activation),
            "verification_repair": {
                "round": round_number, "of": rounds,
                "repairs": previous_writer, "failed_verify": previous_verify,
                "agent_attempts": REPAIR_AGENT_ATTEMPTS,
            },
        })
        if diagnosis is not None:
            repair["soft_dependencies"] = [DIAGNOSIS_TASK_ID]
            repair["minimum_successful_soft_dependencies"] = 0
        check = {
            "id": verify_task_id(round_number),
            "kind": "verify",
            "objective": "Re-run the fixed checks on the repaired candidate",
            "depends_on": [repair["id"]],
            "required": False,
            "recipes": copy.deepcopy(list(verify_task.get("recipes", []))),
            "activation": dict(activation),
            "verification_repair": {
                "round": round_number, "of": rounds, "targeted_from": previous_verify,
            },
        }
        tasks.extend([repair, check])
        previous_verify = check["id"]
        previous_writer = repair["id"]
    return tasks


def superseded_verifications(tasks: Sequence[Any], logical_id: Any) -> set[str]:
    """Vérifications rouges remplacées par une vérification verte plus tardive.

    La chaîne est linéaire : si `verify-repair-k` a réussi, toutes les
    vérifications rouges qui l'ont précédée dans sa chaîne sont dépassées.
    Elles restent conservées comme preuves ; elles ne décident plus du run.
    """

    by_id = {logical_id(task): task for task in tasks}
    superseded: set[str] = set()
    # Révision après les réponses de l'utilisateur, revérifiée au vert : elle remplace
    # toutes les vérifications de la version relue avant elle (multi_agent.clarification_round).
    for task in tasks:
        if (task.kind == "verify" and (getattr(task, "metadata", {}) or {}).get("clarification")
                and task.state.value == "completed"):
            superseded |= {name for name, other in by_id.items()
                           if other.kind == "verify" and name != logical_id(task)}
    # Réponse au refus contesté, revérifiée au vert (multi_agent.contest_round) : elle
    # remplace les vérifications de la version relue avant elle, jamais celle d'une
    # révision après clarification, qui vient après elle.
    for task in tasks:
        if (task.kind == "verify" and (getattr(task, "metadata", {}) or {}).get("contest")
                and task.state.value == "completed"):
            superseded |= {name for name, other in by_id.items()
                           if other.kind == "verify" and name != logical_id(task)
                           and not (getattr(other, "metadata", {}) or {}).get("clarification")}
    # Lecture multi-agents (repair_continuation) : le premier verdict du vérificateur final
    # est remplacé par la vérification neuve, terminée, de la réparation unique. Si elle
    # refuse à son tour, son refus décide. Réel (8 nov., run aeda0339) : APPROVED au run,
    # mais « not_verified » dans le rapport, qui comptait encore le premier refus.
    reviewed_repairs = set()
    for task in tasks:
        role = ((getattr(task, "metadata", {}) or {}).get("multi_agent") or {})
        if role.get("role") == "final_verifier" and task.state.value == "completed" \
                and isinstance(role.get("reviewed_task"), str):
            reviewed_repairs.add(role["reviewed_task"])
    for task in tasks:
        role = ((getattr(task, "metadata", {}) or {}).get("multi_agent") or {})
        if role.get("role") == "final_verifier" and \
                role.get("repair_continuation") in reviewed_repairs:
            superseded.add(logical_id(task))
    for task in tasks:
        meta = repair_metadata(getattr(task, "metadata", {}) or {})
        if task.kind != "verify" or meta is None or task.state.value != "completed":
            continue
        source = meta.get("targeted_from")
        while isinstance(source, str) and source in by_id:
            superseded.add(source)
            parent = repair_metadata(by_id[source].metadata or {})
            source = parent.get("targeted_from") if parent else None
    return superseded


def feedback_text(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)
