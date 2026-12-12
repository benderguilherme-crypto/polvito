"""Core-assigned evidence contracts and contradiction-aware readiness checks."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from models import Artifact, Run, Verification, VerificationKind, VerificationVerdict
from governor import ResourceGovernor


EVIDENCE_KINDS = frozenset({
    "policy", "executed", "independent_review",
    "claimed_sourced", "claimed_real_surface", "reproduced",
})
READINESS_KINDS = frozenset({"policy", "executed", "independent_review", "reproduced"})
METHOD_KIND = {
    "policy": "policy",
    "command": "executed",
    "independent_review": "independent_review",
}
INDEPENDENCE_DIMENSIONS = frozenset({
    "different_attempt", "different_profile", "different_access_binding",
    "different_provider", "different_model", "different_model_family",
    "independent_context",
})


class EvidenceContractError(ValueError):
    pass


@dataclass(frozen=True)
class EvidenceContract:
    requirement_id: str
    claim: str
    method: str
    method_ref: str
    required_kind: str
    required: bool
    independence: tuple[str, ...]
    limitations: tuple[str, ...]

    @classmethod
    def from_spec(cls, raw: Mapping[str, Any]) -> EvidenceContract:
        required_fields = {
            "requirement_id", "claim", "method", "method_ref", "required_kind",
            "required", "independence", "limitations",
        }
        missing = required_fields - raw.keys()
        if missing:
            raise EvidenceContractError(f"evidence contract fields missing: {sorted(missing)}")
        if not all(isinstance(raw[key], str) and raw[key]
                   for key in ("requirement_id", "claim", "method", "method_ref", "required_kind")):
            raise EvidenceContractError("evidence contract identifiers and claim must be non-empty")
        if type(raw["required"]) is not bool:
            raise EvidenceContractError("required must be boolean")
        method = raw["method"]
        kind = raw["required_kind"]
        if method not in METHOD_KIND or kind not in EVIDENCE_KINDS:
            raise EvidenceContractError("unknown or reserved evidence method/kind")
        if kind == "reproduced" and method != "command":
            raise EvidenceContractError("reproduced evidence requires a command method")
        if raw["required"] and kind not in READINESS_KINDS:
            raise EvidenceContractError("claim-only evidence has zero readiness weight")
        if (raw["required"] and METHOD_KIND[method] != kind
                and not (method == "command" and kind == "reproduced")):
            raise EvidenceContractError("required method and kind disagree")
        independence = raw["independence"]
        limitations = raw["limitations"]
        if not isinstance(independence, list) or not all(isinstance(x, str) for x in independence):
            raise EvidenceContractError("independence must be a list")
        if not isinstance(limitations, list) or not all(isinstance(x, str) for x in limitations):
            raise EvidenceContractError("limitations must be a list")
        if set(independence) - INDEPENDENCE_DIMENSIONS:
            raise EvidenceContractError("unsupported independence dimension")
        if method == "independent_review" and raw["required"]:
            independence = sorted(set(independence) | {"different_attempt", "different_profile"})
        return cls(
            raw["requirement_id"], raw["claim"], method, raw["method_ref"], kind,
            raw["required"], tuple(independence), tuple(limitations),
        )


def validate_contracts(raw_contracts: Sequence[Mapping[str, Any]]) -> tuple[EvidenceContract, ...]:
    if not isinstance(raw_contracts, (list, tuple)):
        raise EvidenceContractError("evidence_contracts must be a list")
    contracts = tuple(EvidenceContract.from_spec(raw) for raw in raw_contracts)
    identifiers = [contract.requirement_id for contract in contracts]
    if len(set(identifiers)) != len(identifiers):
        raise EvidenceContractError("duplicate requirement_id")
    return contracts


def _core_kind(verification: Verification) -> str:
    # Les déclarations de l'agent dans details ne changent jamais ce classement.
    return {
        VerificationKind.POLICY: "policy",
        VerificationKind.COMMAND: "executed",
        VerificationKind.REVIEW: "independent_review",
    }[verification.kind]


class EvidenceEvaluator:
    def __init__(self, governor: ResourceGovernor, registry: Any = None):
        self.governor = governor
        self.registry = registry

    def _independent(
        self, contract: EvidenceContract, verification: Verification,
        run: Run, artifacts: Sequence[Artifact],
    ) -> bool:
        if contract.method != "independent_review":
            return True
        details = verification.details
        candidate = next(
            (item for item in artifacts if item.id == details.get("candidate_artifact_id")), None
        )
        if candidate is None:
            return False
        writer_profile = details.get("writer_profile") or run.spec.get("writer_profile")
        reviewer_profile = details.get("reviewer_profile") or run.spec.get("reviewer_profile")
        for dimension in contract.independence:
            if dimension == "different_attempt" and (
                not candidate.attempt_id or not verification.attempt_id
                or candidate.attempt_id == verification.attempt_id
            ):
                return False
            if dimension == "different_profile" and (
                not writer_profile or not reviewer_profile or writer_profile == reviewer_profile
            ):
                return False
            if dimension == "independent_context" and details.get("independent_context") is not True:
                return False
            if dimension.startswith("different_") and dimension not in {
                "different_attempt", "different_profile",
            }:
                if self.registry is None:
                    return False
                writer = self.registry.profiles.get(writer_profile)
                reviewer = self.registry.profiles.get(reviewer_profile)
                if writer is None or reviewer is None:
                    return False
                left = self.registry.bindings[writer.access_binding_id]
                right = self.registry.bindings[reviewer.access_binding_id]
                values = {
                    "different_access_binding": (left.id, right.id),
                    "different_provider": (left.provider_id, right.provider_id),
                    "different_model": (left.model_id, right.model_id),
                    "different_model_family": (
                        self.registry.models[left.model_id].family,
                        self.registry.models[right.model_id].family,
                    ),
                }
                if values[dimension][0] == values[dimension][1]:
                    return False
        return True

    @staticmethod
    def _applies(contract: EvidenceContract, verification: Verification) -> bool:
        details = verification.details
        tagged = details.get("requirement_id")
        if tagged is not None and tagged != contract.requirement_id:
            return False
        if contract.method == "command":
            return details.get("recipe_id") == contract.method_ref
        if contract.method == "independent_review":
            return contract.method_ref == "review" and verification.kind is VerificationKind.REVIEW
        return details.get("policy_id") == contract.method_ref

    @staticmethod
    def _matches_kind(contract: EvidenceContract, verification: Verification) -> bool:
        if contract.required_kind == "reproduced":
            return (verification.kind is VerificationKind.COMMAND
                    and verification.details.get("phase") == "reproduce")
        return _core_kind(verification) == contract.required_kind

    def reasons(
        self, run: Run, artifacts: Sequence[Artifact],
        verifications: Sequence[Verification],
    ) -> tuple[str, ...]:
        contracts = validate_contracts(run.spec.get("evidence_contracts", []))
        if not contracts:
            return ()
        root_run_id = run.id
        with self.governor._connection() as connection:
            holds = {
                row["requirement_id"]: row["state"]
                for row in connection.execute(
                    "SELECT requirement_id,state FROM budget_holds WHERE root_run_id=?",
                    (root_run_id,),
                )
            }
        reasons: list[str] = []
        for contract in contracts:
            if not contract.required:
                continue
            applicable = [
                verification for verification in verifications
                if self._matches_kind(contract, verification)
                and self._applies(contract, verification)
                and self._independent(contract, verification, run, artifacts)
            ]
            verdicts = {item.verdict for item in applicable}
            if (VerificationVerdict.PASSED in verdicts
                    and VerificationVerdict.FAILED in verdicts):
                reasons.append(f"contradictory_evidence:{contract.requirement_id}")
            elif VerificationVerdict.PASSED not in verdicts:
                reasons.append(f"evidence_unsatisfied:{contract.requirement_id}")
            if contract.method != "policy" and holds.get(contract.requirement_id) != "discharged":
                reasons.append(f"mandatory_hold_unsatisfied:{contract.requirement_id}")
        return tuple(reasons)
