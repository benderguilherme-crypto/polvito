"""Validation minimale des capacités accordées par les profils Potato."""

from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from threading import BoundedSemaphore, Condition, Lock
from typing import Any


VALIDATED = "validated"
CAPABILITY_STATES = {"untested", VALIDATED, "rejected"}
MAX_GLOBAL_EXECUTIONS = 4

# Vocabulaire fermé des capacités, hébergé par le module qui les valide.
# Les capacités techniques décrivent ce qu'un fournisseur sait faire ; les
# capacités de rôle décrivent une garantie de posture (relire le travail d'un
# autre, arbitrer). Ni les unes ni les autres ne sont des qualifications :
# celles-ci ne servent qu'au classement et n'accordent jamais un droit.
TECHNICAL_CAPABILITIES = frozenset({
    "read_workspace", "write_isolated_workspace", "execute_commands",
    "structured_output", "write_code",
})
LEGACY_ROLE_CAPABILITIES = frozenset({"review", "judge"})
ALL_CAPABILITIES = TECHNICAL_CAPABILITIES | LEGACY_ROLE_CAPABILITIES


class ExecutionLimiter:
    """Plafond partagé par tous les lancements réels du processus Potato."""

    def __init__(self, maximum: int = MAX_GLOBAL_EXECUTIONS):
        if maximum < 1:
            raise ValueError("execution limit must be positive")
        self.maximum = maximum
        self._semaphore = BoundedSemaphore(maximum)

    @contextmanager
    def slot(self):
        self._semaphore.acquire()
        try:
            yield
        finally:
            self._semaphore.release()


GLOBAL_EXECUTION_LIMITER = ExecutionLimiter()


class QuotaCapacityError(Exception):
    """La configuration ne laisse aucune place au rôle demandé."""


class ExecutionQuotaManager:
    """Plafonds en mémoire par profil/compte, en plus du plafond global."""

    CONTROL_ROLES = {"judge", "reviewer", "verifier", "synthesizer"}

    def __init__(self, global_maximum: int = MAX_GLOBAL_EXECUTIONS):
        if global_maximum < 1:
            raise ValueError("global execution limit must be positive")
        self.global_maximum = global_maximum
        self._global = BoundedSemaphore(global_maximum)
        self._condition = Condition(Lock())
        self._profile_active: dict[str, int] = {}
        self._account_active: dict[str, int] = {}
        self._profile_max: dict[str, int] = {}
        self._account_max: dict[str, int] = {}
        self._global_active = 0
        self._max_observed_global = 0

    @staticmethod
    def _positive_limit(value: object, fallback: int) -> int:
        if value is None:
            return fallback
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise QuotaCapacityError("quota concurrency limits must be positive integers")
        return value

    @contextmanager
    def slot(
        self,
        profile: Mapping[str, Any] | None = None,
        *,
        role: str = "worker",
        reserve_control_slots: int = 0,
    ):
        profile_id = account_id = None
        if profile is not None:
            validate_profile(profile)
            options = profile.get("options", {})
            quota = options.get("quota", {}) if isinstance(options, Mapping) else {}
            if not isinstance(quota, Mapping):
                raise QuotaCapacityError("profile quota must be an object")
            profile_id = str(profile["id"])
            account_id = str(quota.get("account", profile.get("auth_ref", profile_id)))
            profile_limit = self._positive_limit(
                quota.get("max_concurrency"), self.global_maximum
            )
            account_limit = self._positive_limit(
                quota.get("account_max_concurrency"), profile_limit
            )
            reserve = max(0, int(reserve_control_slots))
            if role not in self.CONTROL_ROLES:
                profile_limit -= reserve
                account_limit -= reserve
            if profile_limit < 1 or account_limit < 1:
                raise QuotaCapacityError(
                    "quota is insufficient after reserving control capacity"
                )
            with self._condition:
                while (
                    self._profile_active.get(profile_id, 0) >= profile_limit
                    or self._account_active.get(account_id, 0) >= account_limit
                ):
                    self._condition.wait()
                self._profile_active[profile_id] = self._profile_active.get(profile_id, 0) + 1
                self._account_active[account_id] = self._account_active.get(account_id, 0) + 1
                self._profile_max[profile_id] = max(
                    self._profile_max.get(profile_id, 0), self._profile_active[profile_id]
                )
                self._account_max[account_id] = max(
                    self._account_max.get(account_id, 0), self._account_active[account_id]
                )
        global_limit = self.global_maximum
        if role not in self.CONTROL_ROLES:
            global_limit -= max(0, int(reserve_control_slots))
        if global_limit < 1:
            if profile_id is not None and account_id is not None:
                with self._condition:
                    self._profile_active[profile_id] -= 1
                    self._account_active[account_id] -= 1
                    self._condition.notify_all()
            raise QuotaCapacityError(
                "global quota is insufficient after reserving control capacity"
            )
        with self._condition:
            while self._global_active >= global_limit:
                self._condition.wait()
            self._global_active += 1
            self._max_observed_global = max(
                self._max_observed_global, self._global_active
            )
        self._global.acquire()
        try:
            yield
        finally:
            with self._condition:
                self._global_active -= 1
                self._condition.notify_all()
            self._global.release()
            if profile_id is not None and account_id is not None:
                with self._condition:
                    self._profile_active[profile_id] -= 1
                    self._account_active[account_id] -= 1
                    self._condition.notify_all()

    def snapshot(self) -> dict[str, Any]:
        with self._condition:
            return {
                "active_global": self._global_active,
                "max_observed_global": self._max_observed_global,
                "profiles": dict(self._profile_max),
                "accounts": dict(self._account_max),
            }


GLOBAL_QUOTA_MANAGER = ExecutionQuotaManager()


@contextmanager
def execution_slot():
    """Réserve une place globale jusqu'à la terminaison du processus lancé."""

    with GLOBAL_QUOTA_MANAGER.slot():
        yield


@contextmanager
def quota_execution_slot(
    profile: Mapping[str, Any],
    *,
    role: str = "worker",
    reserve_control_slots: int = 0,
    manager: ExecutionQuotaManager | None = None,
):
    """Applique les plafonds du profil et de son compte sans changer ses droits."""

    selected = manager or GLOBAL_QUOTA_MANAGER
    with selected.slot(
        profile,
        role=role,
        reserve_control_slots=reserve_control_slots,
    ):
        yield


class PolicyError(Exception):
    """Erreur de politique d'exécution."""


class AdmissionRefused(PolicyError):
    """Le budget ne permet pas cette exécution."""


class InvalidProfileError(PolicyError):
    """Le profil ne respecte pas le contrat minimal."""


class CapabilityNotValidatedError(PolicyError):
    """Une capacité requise n'a pas été validée."""


class PrivilegeEscalationError(PolicyError):
    """L'invocation demande plus de droits que le workflow."""


def validate_profile(profile: Mapping[str, Any]) -> None:
    required_fields = {
        "id",
        "adapter",
        "model",
        "family",
        "auth_ref",
        "options",
        "capabilities",
    }
    missing = sorted(required_fields - profile.keys())
    if missing:
        raise InvalidProfileError(f"profile fields missing: {', '.join(missing)}")

    capabilities = profile["capabilities"]
    if not isinstance(capabilities, Mapping):
        raise InvalidProfileError("profile capabilities must be a mapping")
    invalid = {
        name: state
        for name, state in capabilities.items()
        if state not in CAPABILITY_STATES
    }
    if invalid:
        raise InvalidProfileError(f"invalid capability states: {invalid}")


def authorize(
    profile: Mapping[str, Any],
    required_capabilities: Iterable[str],
    *,
    requested_capabilities: Iterable[str] | None = None,
) -> frozenset[str]:
    """Retourne uniquement les droits validés et bornés par le workflow."""

    validate_profile(profile)
    required = frozenset(required_capabilities)
    requested = (
        required
        if requested_capabilities is None
        else frozenset(requested_capabilities)
    )

    # Une demande issue d'un agent reste bornée par le workflow appelant.
    excess = requested - required
    if excess:
        raise PrivilegeEscalationError(
            f"capabilities exceed workflow authority: {', '.join(sorted(excess))}"
        )

    capabilities = profile["capabilities"]
    refused = sorted(
        capability
        for capability in required
        if capabilities.get(capability) != VALIDATED
    )
    if refused:
        raise CapabilityNotValidatedError(
            f"capabilities are not validated for profile {profile['id']}: "
            f"{', '.join(refused)}"
        )

    return requested
