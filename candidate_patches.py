"""Correctifs des candidats Arena d'écriture : demande explicite et contrôle statique.

Un candidat Arena reste en lecture seule ; il peut joindre à son approche un correctif
complet en texte (`patch`, diff unifié au format `git apply`, borné). Le juge voit
l'approche ET le correctif : c'est exactement ce qui sera noté après le run par
`potato outcomes grade-candidates`, hors de portée des agents.

Activation explicite par le dossier runtime (`potato models candidate-patches enable`),
désactivée par défaut et limitée à 30 jours : sans elle, le contrat et les consignes des
missions restent exactement ceux d'avant. Une proposition sans correctif reste valide.

`patch_problems` refuse statiquement tout ce qui pourrait sortir du périmètre ou ne pas
se relire : chemins absolus ou remontants, `.git`, liens symboliques, binaires, modes,
renommages, copies, chemins protégés. Un correctif refusé n'est jamais appliqué.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Mapping, Sequence

from durability import sync_canonical_file

SCHEMA = "potato.candidate_patches_policy.v1"
FILE_NAME = "candidate_patches.json"
MAX_ACTIVATION_DAYS = 30
MAX_PATCH_CHARS = 30_000
CONTRACT_FIELD = "patch"
CONTRACT_DESCRIPTOR = (
    "optional string: complete unified diff (git apply format, paths a/… b/…) against the "
    f"workspace base that implements this approach, at most {MAX_PATCH_CHARS} characters; "
    "text only, never write any file")
JUDGE_RULE = (
    "A candidate may include a `patch`: it is part of its proposal. Judge each proposal "
    "as written, patch included; do not credit an approach whose patch contradicts it.")


class CandidatePatchPolicyError(ValueError):
    pass


def default_policy() -> dict[str, Any]:
    return {"schema": SCHEMA, "enabled": False, "activated_at": None, "expires_at": None}


def policy_path(runtime_root: str | Path) -> Path:
    return Path(runtime_root) / FILE_NAME


def _instant(value: Any, name: str) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 64:
        raise CandidatePatchPolicyError(f"{name}: timestamp expected")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise CandidatePatchPolicyError(f"{name}: invalid timestamp") from error
    if parsed.tzinfo is None:
        raise CandidatePatchPolicyError(f"{name}: timezone required")
    return parsed


def validate_policy(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict) or set(payload) != set(default_policy()):
        raise CandidatePatchPolicyError(f"policy: keys must be {sorted(default_policy())}")
    if payload["schema"] != SCHEMA or type(payload["enabled"]) is not bool:
        raise CandidatePatchPolicyError("invalid candidate patches policy")
    activated = _instant(payload["activated_at"], "activated_at")
    expires = _instant(payload["expires_at"], "expires_at")
    if payload["enabled"] and (activated is None or expires is None or expires <= activated
                               or expires - activated > timedelta(days=MAX_ACTIVATION_DAYS)):
        raise CandidatePatchPolicyError("an enabled policy needs a bounded activation window")
    return payload


def load_policy(runtime_root: str | Path) -> dict[str, Any]:
    try:
        raw = policy_path(runtime_root).read_bytes()
    except FileNotFoundError:
        return default_policy()
    try:
        return validate_policy(json.loads(raw))
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise CandidatePatchPolicyError(f"invalid candidate patches policy: {error}") from error


def active(runtime_root: str | Path, now: datetime | None = None) -> bool:
    """Demande de correctifs active à cet instant ; toute erreur de lecture l'éteint."""
    try:
        policy = load_policy(runtime_root)
    except (CandidatePatchPolicyError, OSError):
        return False
    expires = _instant(policy["expires_at"], "expires_at") if policy["enabled"] else None
    return expires is not None and (now or datetime.now(UTC)) < expires


def write_policy(runtime_root: str | Path, policy: dict[str, Any]) -> Path:
    path = policy_path(runtime_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = (json.dumps(validate_policy(policy), indent=2, sort_keys=True) + "\n").encode()
    with tempfile.NamedTemporaryFile("wb", dir=path.parent, prefix=f".{path.name}.",
                                     delete=False) as stream:
        stream.write(encoded)
        stream.flush()
        os.fsync(stream.fileno())
        temporary = stream.name
    os.replace(temporary, path)
    sync_canonical_file(path)
    return path


def enable(runtime_root: str | Path, *, days: int, now: datetime | None = None) -> dict[str, Any]:
    if type(days) is not int or not 1 <= days <= MAX_ACTIVATION_DAYS:
        raise CandidatePatchPolicyError(f"days must be between 1 and {MAX_ACTIVATION_DAYS}")
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    policy = {**default_policy(), "enabled": True, "activated_at": moment.isoformat(),
              "expires_at": (moment + timedelta(days=days)).isoformat()}
    write_policy(runtime_root, policy)
    return policy


def disable(runtime_root: str | Path) -> dict[str, Any]:
    policy = default_policy()
    write_policy(runtime_root, policy)
    return policy


def requested(routing_plan: Mapping[str, Any] | None) -> bool:
    """Le plan figé du run demande-t-il des correctifs aux candidats ?"""
    assignment = (routing_plan or {}).get("role_assignment")
    return isinstance(assignment, Mapping) and assignment.get("candidate_patches") is True


def output_problem(contract: Mapping[str, Any], payload: Mapping[str, Any]) -> str | None:
    """Sortie d'un candidat : correctif facultatif, mais texte borné s'il est présent."""
    if CONTRACT_FIELD not in contract or CONTRACT_FIELD not in payload:
        return None
    patch = payload[CONTRACT_FIELD]
    if not isinstance(patch, str) or len(patch) > MAX_PATCH_CHARS:
        return "multi_agent_output_invalid_patch"
    return None


# ── Contrôle statique ────────────────────────────────────────────────────────

_GIT_HEADER = re.compile(r"^diff --git a/(\S+) b/(\S+)$")
_FORBIDDEN_LINES = (
    "GIT binary patch", "Binary files ", "new file mode 120000", "deleted file mode 120000",
    "old mode ", "new mode ", "rename from ", "rename to ", "copy from ", "copy to ",
    "similarity index ", "dissimilarity index ",
)


def _unsafe_path(path: str) -> str | None:
    if not path or len(path) > 400:
        return "path_length"
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in path) or "\\" in path:
        return "path_characters"
    if path.startswith(("/", "~")) or re.match(r"^[A-Za-z]:", path):
        return "absolute_path"
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return "path_traversal"
    if any(part == ".git" for part in parts):
        return "git_metadata"
    return None


def patch_paths(text: str) -> list[str]:
    """Chemins touchés, lus dans les en-têtes (`diff --git`, `---`, `+++`)."""
    found: list[str] = []
    for line in text.splitlines():
        header = _GIT_HEADER.match(line)
        if header:
            found.extend(header.groups())
        elif line.startswith(("--- ", "+++ ")):
            target = line[4:].split("\t", 1)[0].strip()
            if target != "/dev/null":
                found.append(target[2:] if target.startswith(("a/", "b/")) else target)
    return list(dict.fromkeys(found))


def patch_problems(text: Any, *, protected: Sequence[str] = (),
                   scope: Sequence[str] = ("**",)) -> list[str]:
    """Motifs qui interdisent d'appliquer ce correctif ; vide = statiquement recevable."""
    if not isinstance(text, str) or not text.strip():
        return ["patch_absent"]
    problems: list[str] = []
    if len(text) > MAX_PATCH_CHARS:
        problems.append("patch_too_large")
    if "\x00" in text:
        problems.append("nul_byte")
    lines = text.splitlines()
    if not any(line.startswith(("diff --git ", "--- ")) for line in lines):
        problems.append("not_a_unified_diff")
    for marker in _FORBIDDEN_LINES:
        if any(line.startswith(marker) for line in lines):
            problems.append("forbidden_header:" + marker.strip())
    paths = patch_paths(text)
    if not paths:
        problems.append("no_target_path")
    for path in paths:
        unsafe = _unsafe_path(path)
        if unsafe:
            problems.append(f"{unsafe}:{path}")
        elif any(fnmatch.fnmatchcase(path, pattern) for pattern in protected):
            problems.append(f"protected_path:{path}")
        elif not any(fnmatch.fnmatchcase(path, pattern) for pattern in scope):
            problems.append(f"outside_change_scope:{path}")
    return list(dict.fromkeys(problems))
