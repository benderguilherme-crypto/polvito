"""Closed workflow vocabulary and catalogue integrity checks."""

from __future__ import annotations

from typing import Any, Mapping

from catalog import Catalog, CatalogError
from registry import validate_operator_pin


TASK_TYPES = frozenset({
    "bug_fix", "feature", "refactoring", "architecture", "review",
    "judgment", "investigation", "verification",
})
TOPOLOGIES = frozenset({"solo", "arena", "swarm"})
LEVELS = frozenset({"low", "medium", "high"})
WORKFLOW_FIELDS = {
    "task_type": TASK_TYPES,
    "topology": TOPOLOGIES,
    "complexity": LEVELS,
    "risk": LEVELS,
}


def validate_workflow_selection(selection: Mapping[str, Any]) -> None:
    for field, allowed in WORKFLOW_FIELDS.items():
        value = selection.get(field)
        if value is not None and value not in allowed:
            raise CatalogError(f"invalid abstract workflow field: {field}")


def operator_pin(selection: Mapping[str, Any]) -> str | None:
    try:
        return validate_operator_pin(selection)
    except ValueError as error:
        raise CatalogError(str(error)) from error


def check_catalog(catalog: Catalog) -> None:
    lock = catalog._load_lock()
    for entry in lock["entries"].values():
        catalog.resolve(entry["sha256"])
