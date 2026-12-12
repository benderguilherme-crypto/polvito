#!/usr/bin/env python3
"""Préflight Adaptive Engineering + Verified Memory : la chaîne, zéro fournisseur.

Tout est réel : classification, consultation mémoire locale, MissionPlan figé,
compilation des méthodologies, governor, admission, spécialistes, rapport
mécanique, déclencheur, AdaptiveDecision persistée, créneau adaptatif, Model
Intelligence, conclusion, promotion en mémoire, lecture produit et reprise
après crash. Seul le binaire du fournisseur est remplacé.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock
from uuid import uuid4

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import potato  # noqa: E402
import runner  # noqa: E402
from memory import MemoryEntry, MemoryQuery, MemoryScope, WorkspaceProbe  # noqa: E402
from memory_store import MemoryStore  # noqa: E402
from mission import AdaptiveEnvelope, MissionBudget  # noqa: E402
from performance import PerformanceSnapshot  # noqa: E402
from store import SQLiteStore  # noqa: E402

GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "potato", "GIT_AUTHOR_EMAIL": "potato@example.invalid",
    "GIT_COMMITTER_NAME": "potato", "GIT_COMMITTER_EMAIL": "potato@example.invalid",
}

OBJECTIVE = (
    "pourquoi l'import de commandes perd-il des lignes par intermittence quand "
    "la base de donnees est sollicitee en concurrence pendant un appel a l'api "
    "externe ?"
)

# Matière du dépôt. `orders_window.py` ne porte aucun marqueur des trois axes
# nommés : aucun spécialiste du plan figé ne l'aura en portée.
FILES = {
    "orders_store.py": (
        "import sqlite3\n\n\n"
        "def save(row):\n"
        "    connection = sqlite3.connect('orders.db')\n"
        "    connection.execute('INSERT INTO orders VALUES (?)', (row,))\n"
        "    connection.commit()\n"
    ),
    "orders_worker.py": (
        "import threading\n\nLOCK = threading.Lock()\n\n\n"
        "def run(job):\n    with LOCK:\n        return job\n"
    ),
    "orders_api_client.py": (
        "import http.client\n\n\n"
        "def fetch(path):\n"
        "    connection = http.client.HTTPConnection('orders.invalid')\n"
        "    connection.request('GET', path)\n"
        "    return connection.getresponse().read()\n"
    ),
    "orders_window.py": (
        "import datetime\n\n\n"
        "def batch_bounds(now):\n"
        "    start = now.replace(minute=0, second=0, microsecond=0)\n"
        "    return start, start + datetime.timedelta(minutes=59)\n"
    ),
}

CAUSE = "the batch window ends one minute early and skips the last rows"

def _investigator(evidence, *, ruled_out=(), facts=(), gap=None,
                  relation="contradicts", observed="true"):
    """Sortie complète du contrat `why` : tous les champs obligatoires.

    La lecture est locale : elle dit ce que cette matière fait au lien entre son
    propre mécanisme et le symptôme, jamais qui est la cause de la mission.
    """
    payload = {
        "facts": list(facts), "hypotheses": [], "historical_reasons": [],
        "plausible_reasons": [], "unknowns": [], "evidence": list(evidence),
        "ruled_out": list(ruled_out),
        "local_assessment": {
            "mechanism_observed": observed,
            "relation_to_symptom": relation,
            "rationale": "what this material does to the link, and nothing more",
            "evidence_for": list(evidence) if relation == "supports" else [],
            "evidence_against": list(evidence) if relation == "contradicts" else [],
        },
        "scope_exhausted": bool(gap),
    }
    if gap:
        payload["remaining_gap"] = gap
    return payload


SPECIALIST_SCRIPT = {
    "persistence": _investigator(
        ["orders_store.py:5"],
        ruled_out=["the database drops the inserted row"],
    ),
    "concurrency": _investigator(
        ["orders_worker.py:6"],
        ruled_out=["two workers interleave on the same batch"],
    ),
    "external_api": _investigator(
        ["orders_api_client.py:6"],
        ruled_out=["the remote service returns fewer rows"],
        gap="the batch bounds computed in orders_window.py are outside my scope",
    ),
}

ADAPTIVE_OUTPUT = _investigator(["orders_window.py:6"], facts=[CAUSE])


def _profile(profile_id, family):
    return {
        "id": profile_id, "adapter": f"adapter-{family}", "model": f"model-{family}",
        "family": family, "auth_ref": f"auth-{profile_id}",
        "options": {
            "available": True,
            "quota": {"max_concurrency": 4, "account_max_concurrency": 4,
                      "max_retries": 0, "backoff_seconds": 0},
            "qualifications": {key: 0.5 for key in (
                "general", "investigation", "bug_fix", "feature", "review",
                "judge", "synthesis", "architecture", "planning")},
        },
        "capabilities": {
            "read_workspace": "validated", "structured_output": "validated",
            "review": "validated", "judge": "validated",
            "write_isolated_workspace": "rejected", "execute_commands": "rejected",
            "write_code": "rejected",
        },
    }


INVENTORY = {
    "profile-north": _profile("profile-north", "family-north"),
    "profile-south": _profile("profile-south", "family-south"),
    "profile-east": _profile("profile-east", "family-east"),
}


def _canned_output(prompt: str) -> str:
    plain = prompt.replace("\\", "")

    def has(role):
        return f'"role": "{role}"' in plain or f'"execution_role": "{role}"' in plain

    # Les rôles de synthèse et de vérification citent les identifiants des
    # spécialistes : ils doivent être reconnus avant eux, sinon la synthèse
    # répondrait comme un spécialiste.
    # La review finale reçoit toute la chaîne amont : son propre rôle doit
    # être reconnu avant ceux qu'elle cite, sinon elle répondrait au contrat
    # d'une synthèse.
    if has("final_verifier"):
        return json.dumps({"verdict": "passed", "findings": [],
                           "evidence": ["orders_window.py:6"]})
    if has("causal_synthesizer"):
        established = [CAUSE] if "orders_window.py:6" in plain else []
        payload = {
            "established_facts": established, "hypotheses": [],
            "proven_historical_reasons": [], "plausible_reasons": [],
            "unknowns": [], "evidence": ["orders_window.py:6"],
            "conclusion": CAUSE if established else "the cause is not established",
            "sources_consulted": ["code: orders_window.py"],
        }
        if '"global_hypothesis_shape"' in plain:
            # La synthèse tranche : la cause si elle la tient, et les pistes
            # locales des trois axes réfutées globalement.
            payload["global_hypotheses"] = [
                *([{"hypothesis": CAUSE, "status": "supported",
                    "mechanism": "the window excludes the last minute",
                    "evidence_for": ["orders_window.py:6"],
                    "evidence_against": [], "remaining_gap": ""}]
                  if established else []),
                *({"hypothesis": item, "status": "refuted",
                   "mechanism": "this axis cannot produce the symptom",
                   "evidence_for": [], "evidence_against": [reference],
                   "remaining_gap": ""}
                  for item, reference in (
                      ("the database drops the inserted row", "orders_store.py:5"),
                      ("two workers interleave on the same batch",
                       "orders_worker.py:6"),
                      ("the remote service returns fewer rows",
                       "orders_api_client.py:6"),
                  )),
            ]
            payload["required_questions"] = [{
                "question": "which step computes the batch bounds?",
                "target_concept": "the computation of the batch time window",
                "required_for_conclusion": not established,
                "why": ("the conclusion is established without it"
                        if established else
                        "no axis can explain the loss without this answer"),
            }]
        return json.dumps(payload)
    if "Potato readonly swarm synthesizer" in plain:
        return json.dumps({"agreements": [], "conflicts": [],
                           "missing_coverage": [], "key_findings": [],
                           "recommendation": "keep reading the batch bounds"})
    if '"specialist_id": "adaptive-' in plain:
        return json.dumps(ADAPTIVE_OUTPUT)
    for specialist_id, payload in SPECIALIST_SCRIPT.items():
        if f'"specialist_id": "{specialist_id}"' in plain:
            return json.dumps(payload)
    return json.dumps(_investigator([]))


def _fake_command(invocation, execution_context):
    output = _canned_output(invocation.prompt)
    temporary = Path(execution_context.log_dir) / "tmp"
    temporary.mkdir(parents=True, exist_ok=True)
    environment = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(Path.home()), "TMPDIR": str(temporary),
    }
    return ([sys.executable, "-c", f"import sys; sys.stdout.write({output!r})"],
            environment, False)


def _snapshot(*_args, **_kwargs):
    return PerformanceSnapshot.empty()


def _workspace(root: Path, name: str) -> tuple[Path, str]:
    workspace = root / name
    workspace.mkdir(parents=True)
    for relative, content in FILES.items():
        (workspace / relative).write_text(content, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
    subprocess.run(["git", "add", "-A"], cwd=workspace, check=True)
    subprocess.run(["git", "commit", "-qm", "base"], cwd=workspace, check=True,
                   env=GIT_ENV)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=workspace, check=True,
                          capture_output=True, text=True).stdout.strip()
    return workspace, head


def _seed_memory(runtime_root: Path, workspace: Path) -> str:
    """Une mémoire historique réaliste, pertinente mais partiellement périmée."""
    probe = WorkspaceProbe(workspace)
    store = MemoryStore(runtime_root / "memory.db")
    try:
        written = store.promote([MemoryEntry(
            kind="verified_finding",
            statement=(
                "an earlier incident on this repository came from the remote "
                "order service truncating its response"
            ),
            scope=MemoryScope(probe.repo_id(), str(workspace)),
            evidence_refs=("orders_api_client.py:6", "run-legacy"),
            source_run_id="run-legacy", source_mission_id="mission-legacy",
            # Commit d'une version antérieure : inconnu du dépôt d'aujourd'hui.
            source_commit="0" * 40,
            tags={"paths": ["orders_api_client.py"],
                  "components": ["external_api"],
                  "task_category": "investigation", "methodology": "why"},
        )])
        return written[0].memory_id
    finally:
        store.close()


def _mission_store(runtime_root: Path):
    return SQLiteStore(runtime_root / "runtime.db")


def _run(runtime_root: Path, workspace: Path, *, extra=("--adaptive",)):
    """L'adaptation est désactivée par défaut : ce préflight l'active pour la
    mesurer, et la scène C s'en passe pour vérifier le comportement par défaut."""
    arguments = [OBJECTIVE, "--workspace", str(workspace),
                 "--runtime-root", str(runtime_root), "--budget", "12",
                 "--verification-reserve", "2", *extra]
    return potato.run_mission_command(arguments)


def _latest_mission(runtime_root: Path) -> str:
    with _mission_store(runtime_root) as store:
        missions = sorted(store.list_missions(),
                          key=lambda item: item["updated_at"])
        return missions[-1]["id"]


def _decisions(runtime_root: Path, mission_id: str):
    with _mission_store(runtime_root) as store:
        return store.list_adaptive_decisions(mission_id)


def main() -> int:  # noqa: C901 - un préflight est une séquence, pas un moteur
    failures: list[str] = []
    lines: list[str] = []
    potato._PROFILE_OVERRIDE = dict(INVENTORY)

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        runtime_root = root / "runtime"
        runtime_root.mkdir()
        (runtime_root / "governor.json").write_text(json.dumps({
            "run": {"invocations": 12, "concurrency": 4, "retries": 0},
            "adhoc": {"invocations": 1}, "planning": {"invocations": 1},
        }))

        with mock.patch.object(runner, "_build_command", _fake_command), \
             mock.patch.object(runner, "_cli_version", return_value="preflight"), \
             mock.patch.object(potato, "_active_registry", return_value=None), \
             mock.patch.object(potato, "_performance_snapshot", _snapshot):

            # ── B. l'observation change réellement la stratégie ─────────────
            workspace, head = _workspace(root, "adaptive")
            memory_id = _seed_memory(runtime_root, workspace)
            lines.append("=== B. hypothèse réfutée → stratégie différente ===")
            lines.append(f"  mémoire semée     : {memory_id[:8]} (commit inconnu)")
            outcome = _run(runtime_root, workspace)
            mission_id = _latest_mission(runtime_root)
            decisions = _decisions(runtime_root, mission_id)
            lines.append(f"  issue             : {outcome.status} "
                         f"cause={outcome.cause or '-'}")
            lines.append(f"  étapes            : "
                         f"{[item.stage_id for item in outcome.stages]}")
            lines.append(f"  invocations       : {outcome.invocations}")
            for item in decisions:
                lines.append(
                    f"  décision {item['sequence']}        : {item['trigger']} → "
                    f"{item['selected_action']}"
                )
                lines.append(f"      why: {item['rationale'][:140]}")
                if item.get("action_payload", {}).get("scope"):
                    lines.append(
                        f"      scope: {item['action_payload']['scope']}")
            if not decisions:
                failures.append("aucune décision adaptative n'a été prise")
            launched = [item for item in decisions
                        if item["selected_action"] == "LAUNCH_SPECIALIST"]
            if not launched:
                failures.append("aucun spécialiste adaptatif n'a été décidé")
            else:
                scope = launched[0]["action_payload"]["scope"]
                if scope != ["orders_window.py"]:
                    failures.append(f"portée adaptative inattendue : {scope}")
            if any(item.get("provider_calls", 0) for item in decisions):
                failures.append("une décision adaptative a consommé un fournisseur")
            stages = [item.stage_id for item in outcome.stages]
            if "adapt" not in stages:
                failures.append("le créneau adaptatif n'a pas été exécuté")
            lines.append("")

            # ── mémoire : consultée localement, jamais tenue pour vraie ─────
            lines.append("=== mémoire consultée pendant la mission ===")
            memory_store = MemoryStore(runtime_root / "memory.db")
            try:
                lookups = memory_store.lookups(mission_id)
                seeded_used = [
                    entry for record in lookups
                    for entry in record["entries_used"]
                    if entry["memory_id"] == memory_id
                ]
                seeded_considered = [
                    entry for record in lookups
                    for entry in record["entries_considered"]
                    if entry["memory_id"] == memory_id
                ]
                lines.append(f"  consultations     : {len(lookups)}")
                lines.append(f"  semée considérée  : {len(seeded_considered)}")
                lines.append(f"  semée retenue     : {len(seeded_used)}")
                if seeded_used:
                    failures.append(
                        "une mémoire périmée a été traitée comme fait établi")
                promoted = memory_store.promoted_for(mission_id)
                lines.append(f"  promues           : "
                             f"{[(item.kind, item.statement[:60]) for item in promoted]}")
                if not any(item.kind == "verified_finding" for item in promoted):
                    failures.append("aucune connaissance vérifiée n'a été promue")
                if not any(item.kind == "successful_diagnostic" for item in promoted):
                    failures.append("aucun diagnostic réussi n'a été promu")
                if memory_store.provider_calls:
                    failures.append("la mémoire a consommé un fournisseur")
            finally:
                memory_store.close()
            lines.append("")

            # ── A. la mémoire évite une investigation redondante ────────────
            lines.append("=== A. mémoire → investigation évitée ===")
            second_workspace, _ = _workspace(root, "reuse")
            probe = WorkspaceProbe(second_workspace)
            scope = MemoryScope(probe.repo_id(), str(second_workspace))
            store = MemoryStore(runtime_root / "memory-reuse.db")
            try:
                store.promote([MemoryEntry(
                    kind="verified_finding",
                    statement="the order store writes every row exactly once",
                    scope=scope, evidence_refs=("orders_store.py:5",),
                    source_run_id="run-a", source_commit=probe.head(),
                    tags={"paths": ["orders_store.py"],
                          "components": ["persistence"],
                          "task_category": "investigation"},
                )])
                lookup = store.search(
                    MemoryQuery(scope=scope, components=("persistence",),
                                task_category="investigation"),
                    probe=probe,
                )
                _, units, avoided = potato._decompose(
                    OBJECTIVE, str(second_workspace), False, lookup,
                )
                lines.append(f"  mémoires retenues : {len(lookup.used)}")
                lines.append(f"  spécialistes      : {[item['id'] for item in units]}")
                lines.append(f"  évités            : {avoided}")
                if not lookup.used:
                    failures.append("une mémoire active n'a pas été retrouvée")
                if not avoided:
                    failures.append(
                        "une mémoire active couvrant un axe entier n'a évité aucun "
                        "spécialiste"
                    )
                if any(item["id"] == "persistence" for item in units):
                    failures.append("l'axe déjà prouvé a quand même été relancé")
            finally:
                store.close()
            lines.append("")

            # ── C. aucun trigger utile → comportement inchangé ──────────────
            lines.append("=== C. comportement par défaut : aucune adaptation ===")
            plain_workspace, _ = _workspace(root, "plain")
            plain_root = root / "runtime-plain"
            plain_root.mkdir()
            shutil.copy(runtime_root / "governor.json", plain_root / "governor.json")
            plain = _run(plain_root, plain_workspace, extra=["--no-memory"])
            plain_id = _latest_mission(plain_root)
            lines.append(f"  issue             : {plain.status} "
                         f"cause={plain.cause or '-'}")
            lines.append(f"  étapes            : "
                         f"{[item.stage_id for item in plain.stages]}")
            lines.append(f"  décisions         : "
                         f"{len(_decisions(plain_root, plain_id))}")
            if _decisions(plain_root, plain_id):
                failures.append("une adaptation a eu lieu sans --adaptive")
            if "adapt" in [item.stage_id for item in plain.stages]:
                failures.append("un créneau adaptatif a été réservé par défaut")
            if (plain_root / "memory.db").exists():
                failures.append("une mémoire a été écrite malgré --no-memory")
            lines.append("")

            # ── D. budget : l'adaptation optionnelle n'est pas financée ─────
            lines.append("=== D. budget insuffisant → pas d'adaptation payante ===")
            tight_workspace, _ = _workspace(root, "tight")
            tight_root = root / "runtime-tight"
            tight_root.mkdir()
            shutil.copy(runtime_root / "governor.json",
                        tight_root / "governor.json")
            tight = potato.run_mission_command([
                OBJECTIVE, "--workspace", str(tight_workspace),
                "--runtime-root", str(tight_root), "--budget", "6",
                "--verification-reserve", "2", "--adaptive",
            ])
            tight_id = _latest_mission(tight_root)
            tight_decisions = _decisions(tight_root, tight_id)
            lines.append(f"  issue             : {tight.status} "
                         f"cause={tight.cause or '-'}")
            lines.append(f"  étapes            : "
                         f"{[item.stage_id for item in tight.stages]}")
            for item in tight_decisions:
                lines.append(f"  décision          : {item['trigger']} → "
                             f"{item['selected_action']}")
                for excluded in item.get("excluded_actions", []):
                    lines.append(f"      excluded {excluded['action']}: "
                                 f"{excluded['why'][:110]}")
            if any(item["selected_action"] == "LAUNCH_SPECIALIST"
                   for item in tight_decisions):
                spent = tight.invocations
                if spent > 6:
                    failures.append(
                        f"l'adaptation a dépassé le budget figé ({spent} > 6)")
            if "adapt" in [item.stage_id for item in tight.stages]:
                failures.append(
                    "le créneau adaptatif a été financé malgré un budget serré")
            lines.append("")

            # ── E. crash après AdaptiveDecision → reprise identique ─────────
            lines.append("=== E. crash après décision → reprise identique ===")
            before = json.dumps(
                [{k: v for k, v in item.items() if k != "created_at"}
                 for item in decisions], sort_keys=True,
            )
            potato.run_runtime_command("resume", [mission_id, "--runtime-root",
                                                  str(runtime_root)])
            after = json.dumps(
                [{k: v for k, v in item.items() if k != "created_at"}
                 for item in _decisions(runtime_root, mission_id)], sort_keys=True,
            )
            lines.append(f"  décisions avant   : {len(decisions)}")
            lines.append(f"  décisions après   : "
                         f"{len(_decisions(runtime_root, mission_id))}")
            if before != after:
                failures.append("la reprise a réécrit une décision déjà prise")
            lines.append("")

            # ── lecture produit ─────────────────────────────────────────────
            lines.append("=== inspect : adaptation et mémoire lisibles ===")
            view = potato.run_inspect_command([mission_id, "--runtime-root",
                                               str(runtime_root), "--json"])
            adaptation = view.get("adaptation", {})
            memory = view.get("memory", {})
            lines.append(f"  décisions         : {len(adaptation.get('decisions', []))}")
            lines.append(f"  provider calls    : {adaptation.get('provider_calls')}")
            lines.append(f"  mémoires promues  : {len(memory.get('promoted', []))}")
            lines.append(f"  mémoires écartées : {len(memory.get('rejected', []))}")
            if not adaptation.get("decisions"):
                failures.append("inspect n'explique aucune adaptation")
            if adaptation.get("provider_calls") != 0:
                failures.append("inspect rapporte un appel fournisseur d'adaptation")
            if not memory.get("promoted"):
                failures.append("inspect ne montre aucune mémoire promue")
            lines.append("")

    print("\n".join(lines))
    if failures:
        print("PREFLIGHT FAILED")
        for item in failures:
            print(f"  - {item}")
        return 1
    print("PREFLIGHT OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
