"""Client planner structuré et sans autorité d'exécution."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Mapping
from uuid import uuid4

import runner
from bounded_output import decode_structured_output
from policy import ALL_CAPABILITIES, authorize, quota_execution_slot


# Le contrat exposé au planner et le validateur du cœur lisent le même
# vocabulaire fermé : une capacité absente d'ALL_CAPABILITIES n'existe pas.
LEGAL_CAPABILITIES = tuple(sorted(ALL_CAPABILITIES))


class PlannerProposalError(Exception):
    """La proposition planner est absente, invalide ou inexploitable."""


def parse_proposal(value: object) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            value = decode_structured_output(value).payload
        except json.JSONDecodeError as error:
            raise PlannerProposalError("planner output is not valid JSON") from error
    if not isinstance(value, dict):
        raise PlannerProposalError("planner output must be one JSON object")
    return value


class RunnerPlanner:
    """Planner LLM readonly utilisant un profil déjà validé par le core."""

    def __init__(
        self,
        profile: Mapping[str, Any],
        workspace: str | Path,
        log_root: str | Path,
        *,
        runner_backend: Any = runner,
        timeout_seconds: float = 120,
    ):
        self.profile = profile
        self.workspace = Path(workspace).resolve()
        self.log_root = Path(log_root).resolve()
        self.runner = runner_backend
        self.timeout_seconds = timeout_seconds
        # Métadonnées du dernier appel (modèle servi, compteurs d'usage) : jamais cachées.
        self.last_metadata: dict[str, Any] | None = None

    def propose(self, request: str, context: Mapping[str, Any]) -> dict[str, Any]:
        permissions = authorize(
            self.profile,
            {"read_workspace", "structured_output"},
        )
        prompt = json.dumps(
            {
                "role": "Potato planning advisor. Propose only; the core validates everything.",
                "request": request,
                "context": context,
                "output_contract": {
                    "task_type": "bug_fix|feature|refactoring|architecture|review|judgment|investigation",
                    "complexity": "low|medium|high",
                    "risk": "low|medium|high",
                    "topology": "solo|arena|swarm",
                    "needs_write": "boolean",
                    "playbooks": "subset of context.authority.playbooks for your "
                                 "task_type/topology, or omit",
                    "team": {
                        "candidates": "profile id list",
                        "writer": "profile id or null",
                        "reviewer": "profile id or null",
                        "judge": "profile id or null",
                    },
                    "units": [
                        {
                            "id": "stable unit id",
                            "objective": "autonomous objective",
                            "required_capabilities": (
                                "subset of legal_capabilities, nothing else"
                            ),
                            "preferred_profile": "profile id or null",
                            "write": "boolean",
                            "wave": "1 or 2",
                            "required": "boolean, defaults to true",
                        }
                    ],
                    "capabilities": (
                        "subset of context.authority.capabilities for your "
                        "task_type/topology/readonly|write, nothing else"
                    ),
                    "reason": "short string",
                },
                "legal_capabilities": list(LEGAL_CAPABILITIES),
                "vocabulary": (
                    "capabilities are exactly the closed legal_capabilities list. "
                    "Qualification names such as investigation, architecture, "
                    "security, planning or synthesis are ranking scores, never "
                    "capabilities, and are rejected if requested as such."
                ),
                "authority": (
                    "context.authority is computed by the core from the rules that "
                    "validate your plan: stay inside it. units are only for the swarm topology; omit them otherwise. If context.correction is "
                    "present, your previous plan was refused for the stated reason: "
                    "return one corrected plan for the same request."
                ),
                "security": (
                    "Never grant permissions. Return JSON only. Swarm is only for "
                    "independent units, with at most 4 total workers and 2 waves. "
                    "Do not answer the request itself: only the plan fields above "
                    "are read, any other content is discarded by the core."
                ),
            },
            ensure_ascii=False,
        )
        return self.complete(prompt, permissions)

    def complete(self, prompt: str, permissions: Any = None, *,
                 admission: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Un appel readonly à sortie JSON ; ``admission`` rattache sa réservation
        au budget d'un run déjà admis (sinon la portée du runner s'applique)."""

        if permissions is None:
            permissions = authorize(self.profile, {"read_workspace", "structured_output"})
        from workspace import create_readonly_snapshot, destroy_readonly_snapshot
        snapshot = create_readonly_snapshot(
            self.workspace, self.log_root, execution_id=f"planner-{uuid4()}")
        invocation = runner.RunnerInvocation(self.profile, prompt)
        context = runner.ExecutionContext(
            workspace=snapshot,
            permissions=permissions,
            log_dir=self.log_root / f"planner-{uuid4()}",
            isolated_sources=True,
            **({"admission": dict(admission)} if admission is not None else {}),
        )
        try:
            if hasattr(self.runner, "prepare"):
                context = self.runner.prepare(invocation, context)
            with quota_execution_slot(self.profile, role="planner"):
                handle = self.runner.start(invocation, context)
                deadline = time.monotonic() + self.timeout_seconds
                while True:
                    result = self.runner.poll(handle)
                    if result.technical_status != "running":
                        break
                    if time.monotonic() >= deadline:
                        self.runner.stop(handle, force=False)
                        raise PlannerProposalError("planner timed out")
                    time.sleep(0.05)
        except BaseException:
            if hasattr(self.runner, "cancel_prepared"):
                self.runner.cancel_prepared(context)
            raise
        finally:
            destroy_readonly_snapshot(snapshot, self.log_root)
        self.last_metadata = dict(result.metadata or {})
        if result.technical_status != "completed" or result.exit_code != 0:
            raise PlannerProposalError(
                f"planner failed: {result.error_code or result.technical_status}"
            )
        return parse_proposal(result.final_output)
