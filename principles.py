"""Index des principes pstack, tel que la référence épinglée le donne à ses agents.

Dans pstack, `poteto-mode` liste chaque principe avec son déclencheur (section
« ## Principles ») et l'agent lit la fiche complète du principe qu'il applique.
Potato remet cet index, tel quel et figé, dans les consignes des rôles qui écrivent
ou conçoivent ; les fiches complètes ne voyagent que pour les principes que chaque
rôle porte déjà (`prompt_builder.ROLE_CONTEXT`, dépendances de `methodology`).

Livraison de chaque principe, sans exagération :
- ``leaf`` : fiche complète injectée pour au moins un rôle ;
- ``index`` : seulement son déclencheur et sa règle, via l'index ;
- ``not_vendored`` : présent dans la référence épinglée, absent de `vendor/pstack`
  (resynchronisation requise) ; il n'atteint aucun modèle.
"""

from __future__ import annotations

import re
from pathlib import Path

PINNED_REFERENCE = "3a604672c46cd8187d2b19980eae0a34f9f91138"
# Les 24 principes de la référence épinglée (skills/principle-*), sans exception.
PINNED_PRINCIPLES = (
    "attack-the-premise", "boundary-discipline", "build-the-lever",
    "encode-lessons-in-structure", "exhaust-the-design-space", "experience-first",
    "explain-the-number", "fix-root-causes", "foundational-thinking",
    "guard-the-context-window", "laziness-protocol", "make-operations-idempotent",
    "migrate-callers-then-delete-legacy-apis", "minimize-reader-load", "model-the-domain",
    "never-block-on-the-human", "outcome-oriented-execution", "prove-it-works",
    "redesign-from-first-principles", "separate-before-serializing-shared-state",
    "sequence-verifiable-units", "subtract-before-you-add",
    "test-behavior-not-implementation", "type-system-discipline",
)
INDEX_SOURCE = "skills/poteto-mode/SKILL.md"
# Rôles qui écrivent ou conçoivent : ils reçoivent l'index.
INDEX_ROLES = frozenset({"feature", "bug-fix", "refactoring", "architecture", "hardest-tasks",
                         "arena", "judgment", "review"})
_ENTRY = re.compile(r"\(\*\*principle-([a-z0-9-]+)\*\*\)")


class PrinciplesIndexError(ValueError):
    """La source vendue ne contient plus d'index lisible : rien n'est envoyé."""


def extract_index(skill_text: str) -> str:
    """La section « ## Principles » de poteto-mode, mot pour mot."""

    lines = skill_text.splitlines()
    try:
        start = next(index for index, line in enumerate(lines)
                     if line.strip() == "## Principles")
    except StopIteration:
        raise PrinciplesIndexError("poteto-mode has no '## Principles' section") from None
    end = next((index for index in range(start + 1, len(lines))
                if lines[index].startswith("## ")), len(lines))
    section = "\n".join(lines[start:end]).strip()
    if not _ENTRY.search(section):
        raise PrinciplesIndexError("the principles section lists no principle")
    return section


def indexed_names(index_text: str) -> list[str]:
    return list(dict.fromkeys(_ENTRY.findall(index_text)))


def prompt_section(index_text: str, leaves: list[str]) -> str:
    """Bloc ajouté aux consignes : l'index, et ce qui est disponible en entier ici."""

    available = ", ".join(sorted(leaves)) or "aucune"
    return ("\n===== POTATO PRINCIPLES INDEX (pstack "
            f"{PINNED_REFERENCE[:12]}, {INDEX_SOURCE}) =====\n{index_text}\n"
            "Full principle texts included in this prompt: " + available + ". For any "
            "other principle, apply the rule stated in its index entry. In your reply, name "
            "each principle that shaped a decision and the specific choice it changed.\n")


def delivery(repo_root: Path | str) -> dict[str, str]:
    """``leaf`` / ``index`` / ``not_vendored`` pour chacun des principes épinglés."""

    from methodology import MethodologyCatalog
    from prompt_builder import ROLE_CONTEXT

    vendor = Path(repo_root) / "vendor" / "pstack"
    try:
        names = set(indexed_names(extract_index((vendor / INDEX_SOURCE).read_text())))
    except (OSError, PrinciplesIndexError):
        names = set()
    leaves = {path.split("/")[1].removeprefix("principle-")
              for paths in ROLE_CONTEXT.values() for path in paths
              if path.startswith("skills/principle-")}
    # Fiches liées par les dépendances des méthodes exécutables (parcours ProgramCoordinator).
    catalog = MethodologyCatalog(repo_root)
    leaves |= {dependency.removeprefix("principle.")
               for entry in catalog.entries()
               if entry.execution_mode not in {"catalogued/not_implemented_runtime",
                                               "native_superseded"}
               for dependency in entry.methodology_dependencies
               if dependency.startswith("principle.")}
    result = {}
    for name in PINNED_PRINCIPLES:
        vendored = (vendor / "skills" / f"principle-{name}" / "SKILL.md").is_file()
        if not vendored or name not in names:
            result[name] = "not_vendored"
        else:
            result[name] = "leaf" if name in leaves else "index"
    return result
