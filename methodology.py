"""Catalogue unique et bindings figés des méthodologies Potato/Pstack."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, Sequence


CATALOG_VERSION = "phase1.v1"

PSTACK_PLAYBOOKS = (
    "investigation",
    "bug-fix",
    "perf-issue",
    "hillclimb",
    "runtime-forensics",
    "trace-forensics",
    "feature",
    "refactoring",
    "prototype",
    "visual-parity",
    "authoring-a-skill",
    "eval",
    "babysit",
    "shipping",
    "autonomous-run",
    "orchestrate",
    "autopilot-full",
    "autopilot-stack",
    "session-pickup",
    "pause-safely",
    "multi-phase-plan",
    "worktree-cleanup",
    "opening-a-pr",
)

PSTACK_SKILLS = (
    "architect",
    "arena",
    "automate-me",
    "benchmark-checklist",
    "blast-radius",
    "bro",
    "correct",
    "create-verification-skill",
    "figure-it-out",
    "how",
    "interrogate",
    "maintain-verification-skill",
    "make-bot-ui",
    "no-comments",
    "poteto-agent",
    "poteto-help",
    "poteto-mode",
    "recall",
    "reflect",
    "setup-pstack",
    "show-me-your-work",
    "swarm",
    "tdd",
    "teach",
    "technical-writing",
    "typescript-best-practices",
    "unslop",
    "why",
)

PSTACK_PRINCIPLES = (
    "attack-the-premise",
    "boundary-discipline",
    "build-the-lever",
    "encode-lessons-in-structure",
    "exhaust-the-design-space",
    "experience-first",
    "explain-the-number",
    "fix-root-causes",
    "foundational-thinking",
    "guard-the-context-window",
    "laziness-protocol",
    "make-operations-idempotent",
    "migrate-callers-then-delete-legacy-apis",
    "minimize-reader-load",
    "model-the-domain",
    "never-block-on-the-human",
    "outcome-oriented-execution",
    "prove-it-works",
    "redesign-from-first-principles",
    "separate-before-serializing-shared-state",
    "sequence-verifiable-units",
    "subtract-before-you-add",
    "test-behavior-not-implementation",
    "type-system-discipline",
)

PRINCIPLES_INDEX_ID = "skill.principles-index"

POTATO_NATIVE_PRIMITIVES = (
    "provider-configuration",
    "swarm-runtime",
    "decision-journal-lineage",
    "pause-recovery",
    "session-recovery",
    "project-explanation",
    "benchmark-eval",
    "idempotent-runtime",
    "evidence-contracts",
    "writer-isolation",
    "verifiable-sequencing",
    "governor-admission",
)

# Vocabulaire canonique du WHAT produit par SuperMode. Les composants aval
# peuvent le valider, mais ne doivent ni le réinterpréter ni maintenir une
# seconde liste concurrente.
METHODOLOGY_TASK_TYPES = {
    "investigation": "investigation",
    "bug-fix": "bug_fix",
    "bug-fix-causal-diagnosis": "bug_fix",
    "perf-issue": "performance",
    "hillclimb": "performance",
    "runtime-forensics": "runtime_forensics",
    "trace-forensics": "trace_forensics",
    "feature": "feature",
    "refactoring": "refactoring",
    "prototype": "feature",
    "visual-parity": "feature",
    "authoring-a-skill": "skill_authoring",
    "eval": "investigation",
    "babysit": "delivery_monitoring",
    "shipping": "feature",
    "autonomous-run": "autonomous",
    "orchestrate": "orchestration",
    "autopilot-full": "autopilot",
    "autopilot-stack": "autopilot",
    "session-pickup": "investigation",
    "pause-safely": "investigation",
    "multi-phase-plan": "planning",
    "worktree-cleanup": "maintenance",
    "opening-a-pr": "feature",
    "tdd": "bug_fix",
    "architect": "architecture",
    "arena": "architecture",
    "interrogate": "review",
    "figure-it-out": "investigation",
    "how": "investigation",
    "why": "investigation",
    "technical-writing": "feature",
}
CANONICAL_TASK_TYPES = frozenset((*METHODOLOGY_TASK_TYPES.values(), "judgment"))

# Workflows historiques dont la nature est fixée par leur définition même :
# `bugfix.v1` ne fait que corriger un bug. Un workflow générique (program.v2c)
# n'a pas de type de tâche et n'apparaît pas ici.
WORKFLOW_TASK_TYPES = {"bugfix.v1": "bug_fix"}


def canonical_task_type(task_type: Any, methodology: Any = None) -> str | None:
    """Type de tâche canonique d'un enregistrement, ou None s'il est inconnu.

    Le type déclaré prime ; sinon la méthodologie le fixe par la table
    ci-dessus. Aucune devinette : une valeur absente des tables reste inconnue.
    """
    for value in (task_type, methodology):
        if not isinstance(value, str):
            continue
        if value in CANONICAL_TASK_TYPES:
            return value
        mapped = METHODOLOGY_TASK_TYPES.get(value) or WORKFLOW_TASK_TYPES.get(value)
        if mapped is not None:
            return mapped
    return None


class MethodologyError(ValueError):
    pass


class MethodologyNotExecutable(MethodologyError):
    pass


class MethodologyBindingError(MethodologyError):
    pass


@dataclass(frozen=True)
class MethodologyEntry:
    id: str
    kind: str
    version: str
    provenance: Mapping[str, Any]
    execution_mode: str
    compatible_task_types: tuple[str, ...]
    methodology_dependencies: tuple[str, ...]
    required_capabilities: tuple[str, ...]
    evidence_requirements: tuple[Mapping[str, Any], ...]
    verification_requirements: tuple[Mapping[str, Any], ...]
    execution_role: str

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class MethodologyBinding:
    catalog_version: str
    selected_method_id: str
    selected_method_version: str
    root_entry_id: str
    playbook_id: str | None
    playbook_version: str | None
    skill_ids: tuple[str, ...]
    principle_ids: tuple[str, ...]
    native_ids: tuple[str, ...]
    source_references: tuple[Mapping[str, Any], ...]
    sources: tuple[Mapping[str, Any], ...]
    execution_role: str
    execution_mode: str
    compatible_task_types: tuple[str, ...]
    required_capabilities: tuple[str, ...]
    evidence_requirements: tuple[Mapping[str, Any], ...]
    verification_requirements: tuple[Mapping[str, Any], ...]
    binding_digest: str

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _canonical(value: Mapping[str, Any]) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _binding_digest(value: Mapping[str, Any]) -> str:
    material = {key: item for key, item in value.items() if key != "binding_digest"}
    return hashlib.sha256(_canonical(material).encode("utf-8")).hexdigest()


# Une méthodologie pstack déclare ses annexes par un chemin relatif sous son
# propre répertoire `references/`. Ce motif ne reconnaît que cette forme : un
# lien vers une autre méthodologie reste gouverné par le catalogue, pas par ce
# mécanisme, et n'est donc pas transformé en pièce jointe.
_DECLARED_REFERENCE = re.compile(r"(?<![\w.\-/])references/([A-Za-z0-9_.\-]+\.md)\b")


def declared_reference_paths(
    content: str, provenance: Mapping[str, Any]
) -> tuple[str, ...]:
    """Chemins des références qu'une source déclare, relatifs au dépôt vendoré."""

    source = provenance.get("source") if isinstance(provenance, Mapping) else None
    if not isinstance(source, str) or provenance.get("type") not in {
        None, "vendored_pstack"
    }:
        return ()
    if provenance.get("type") is None and "/" not in source:
        return ()
    base = PurePosixPath(source).parent
    return tuple(dict.fromkeys(
        str(base / "references" / name) for name in _DECLARED_REFERENCE.findall(content)
    ))


def validate_methodology_binding(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Valide un binding sans relire le catalogue courant."""

    if not isinstance(raw, Mapping):
        raise MethodologyBindingError("methodology_binding must be an object")
    required = {
        "catalog_version",
        "selected_method_id",
        "selected_method_version",
        "root_entry_id",
        "playbook_id",
        "playbook_version",
        "skill_ids",
        "principle_ids",
        "native_ids",
        "source_references",
        "sources",
        "execution_role",
        "execution_mode",
        "compatible_task_types",
        "required_capabilities",
        "evidence_requirements",
        "verification_requirements",
        "binding_digest",
    }
    if set(raw) != required:
        raise MethodologyBindingError("methodology_binding fields are invalid")
    for field in (
        "skill_ids",
        "principle_ids",
        "native_ids",
        "source_references",
        "sources",
        "compatible_task_types",
        "required_capabilities",
        "evidence_requirements",
        "verification_requirements",
    ):
        if not isinstance(raw[field], (list, tuple)):
            raise MethodologyBindingError(f"methodology_binding {field} must be a list")
    if raw["execution_role"] not in {"readonly", "writer", "reviewer", "judge"}:
        raise MethodologyBindingError("methodology execution role is invalid")
    source_ids: set[str] = set()
    normalized_sources: dict[str, Mapping[str, Any]] = {}
    for source in raw["sources"]:
        if not isinstance(source, Mapping) or set(source) != {
            "id", "kind", "version", "provenance", "sha256", "content", "references"
        }:
            raise MethodologyBindingError("methodology source is invalid")
        if not isinstance(source["content"], str):
            raise MethodologyBindingError("methodology source content is invalid")
        if hashlib.sha256(source["content"].encode("utf-8")).hexdigest() != source["sha256"]:
            raise MethodologyBindingError("methodology source digest mismatch")
        # Une source qui cite une référence doit la transporter. Le contrôle
        # vaut aussi à la relecture d'un binding figé : une référence dont le
        # contenu ne correspond plus à son empreinte n'est plus la même.
        if not isinstance(source["references"], (list, tuple)):
            raise MethodologyBindingError("methodology source references are invalid")
        declared = set(declared_reference_paths(source["content"], source["provenance"]))
        supplied: set[str] = set()
        for attachment in source["references"]:
            if not isinstance(attachment, Mapping) or set(attachment) != {
                "path", "sha256", "content"
            }:
                raise MethodologyBindingError("methodology reference is invalid")
            if not isinstance(attachment["content"], str):
                raise MethodologyBindingError("methodology reference content is invalid")
            if hashlib.sha256(
                attachment["content"].encode("utf-8")
            ).hexdigest() != attachment["sha256"]:
                raise MethodologyBindingError("methodology reference digest mismatch")
            supplied.add(attachment["path"])
        missing = sorted(declared - supplied)
        if missing:
            raise MethodologyBindingError(
                "methodology source cites references that are not supplied: "
                + ", ".join(missing)
            )
        if source["id"] in source_ids:
            raise MethodologyBindingError("duplicate methodology source")
        source_ids.add(source["id"])
        normalized_sources[source["id"]] = source
    if raw["root_entry_id"] not in source_ids:
        raise MethodologyBindingError("methodology root source is missing")
    if (
        normalized_sources[raw["root_entry_id"]]["version"]
        != raw["selected_method_version"]
    ):
        raise MethodologyBindingError("methodology selected version is inconsistent")
    if len(raw["source_references"]) != len(raw["sources"]):
        raise MethodologyBindingError("methodology source references are incomplete")
    for reference in raw["source_references"]:
        if not isinstance(reference, Mapping) or set(reference) != {
            "id", "kind", "version", "provenance", "sha256"
        }:
            raise MethodologyBindingError("methodology source reference is invalid")
        source = normalized_sources.get(reference["id"])
        if source is None or any(
            reference[field] != source[field]
            for field in ("kind", "version", "provenance", "sha256")
        ):
            raise MethodologyBindingError("methodology source reference mismatch")
    frozen = json.loads(_canonical(dict(raw)))
    if _binding_digest(frozen) != frozen["binding_digest"]:
        raise MethodologyBindingError("methodology binding digest mismatch")
    return frozen


class MethodologyCatalog:
    """Expose le catalogue complet sans modifier les sources vendored."""

    def __init__(self, repo_root: str | Path):
        self.repo_root = Path(repo_root).resolve(strict=True)
        self._entries = self._build_entries()
        self._aliases = self._build_aliases()

    def _pstack_entry(self, kind: str, name: str) -> MethodologyEntry:
        if kind == "playbook":
            relative = f"vendor/pstack/skills/poteto-mode/playbooks/{name}.md"
        elif kind == "principle":
            relative = f"vendor/pstack/skills/principle-{name}/SKILL.md"
        elif name == "poteto-agent":
            relative = "vendor/pstack/agents/poteto-agent.md"
        else:
            relative = f"vendor/pstack/skills/{name}/SKILL.md"
        return MethodologyEntry(
            id=f"{kind}.{name}",
            kind=kind,
            version="1",
            provenance={
                "type": "vendored_pstack",
                "source": relative,
                "vendor_commit": "3a604672c46c",
            },
            execution_mode="catalogued/not_implemented_runtime",
            compatible_task_types=(),
            methodology_dependencies=(),
            required_capabilities=("read_workspace",),
            evidence_requirements=(),
            verification_requirements=(),
            execution_role="readonly",
        )

    def _native_entry(self, name: str, source: str) -> MethodologyEntry:
        return MethodologyEntry(
            id=f"native.{name}",
            kind="native",
            version="1",
            provenance={"type": "potato_native", "source": source},
            execution_mode="native_runtime",
            compatible_task_types=("all",),
            methodology_dependencies=(),
            required_capabilities=(),
            evidence_requirements=(),
            verification_requirements=(),
            execution_role="readonly",
        )

    def _build_entries(self) -> dict[str, MethodologyEntry]:
        entries = {
            entry.id: entry
            for kind, names in (
                ("playbook", PSTACK_PLAYBOOKS),
                ("skill", PSTACK_SKILLS),
                ("principle", PSTACK_PRINCIPLES),
            )
            for entry in (self._pstack_entry(kind, name) for name in names)
        }
        native_sources = {
            "provider-configuration": "registry.py:Registry",
            "swarm-runtime": "routing.py:IntelligenceExecutor._execute_swarm",
            "decision-journal-lineage": "store.py:SQLiteStore",
            "pause-recovery": "program.py:ProgramCoordinator.cancel",
            "session-recovery": "program.py:ProgramCoordinator.resume",
            "project-explanation": "session_explain.py:ExplainFlow",
            "benchmark-eval": "benchmark.py:BenchmarkHarness",
            "idempotent-runtime": "program.py:ProgramCoordinator.reconcile",
            "evidence-contracts": "evidence.py:EvidenceEvaluator",
            "writer-isolation": "runtime.py:WriterRuntime",
            "verifiable-sequencing": "program.py:compute_frontier",
            "governor-admission": "admission.py:AdmittedRunner",
        }
        entries.update({
            entry.id: entry
            for name, source in native_sources.items()
            for entry in (self._native_entry(name, source),)
        })

        def active(identifier: str, **changes: Any) -> None:
            entries[identifier] = replace(entries[identifier], **changes)

        # Index des principes (section « ## Principles » de poteto-mode) : il voyage
        # avec les méthodes qui écrivent ou conçoivent, comme dans pstack.
        entries[PRINCIPLES_INDEX_ID] = MethodologyEntry(
            id=PRINCIPLES_INDEX_ID, kind="skill", version="1",
            provenance={"type": "vendored_pstack",
                        "source": "vendor/pstack/skills/poteto-mode/SKILL.md",
                        "section": "Principles", "vendor_commit": "aa86551"},
            execution_mode="composable_component", compatible_task_types=("all",),
            methodology_dependencies=(), required_capabilities=("read_workspace",),
            evidence_requirements=(), verification_requirements=(),
            execution_role="readonly",
        )

        active(
            "skill.how",
            execution_mode="governed_exploration_synthesis",
            compatible_task_types=("investigation", "architecture"),
            methodology_dependencies=(
                "principle.guard-the-context-window",
                "principle.minimize-reader-load",
            ),
        )
        active(
            "skill.why",
            execution_mode="governed_causal_investigation",
            compatible_task_types=("investigation",),
        )
        active(
            "skill.tdd",
            execution_mode="single_writer_verified",
            compatible_task_types=("bug_fix",),
            methodology_dependencies=(
                "principle.fix-root-causes",
                "principle.prove-it-works",
                PRINCIPLES_INDEX_ID,
            ),
            required_capabilities=(
                "read_workspace",
                "write_isolated_workspace",
                "execute_commands",
                "write_code",
            ),
            evidence_requirements=({"kind": "executed", "required": True},),
            verification_requirements=({"kind": "fixed_recipes", "required": True},),
            execution_role="writer",
        )
        for skill, task_types in (
            ("architect", ("architecture",)),
            ("interrogate", ("review",)),
            ("figure-it-out", ("investigation",)),
            # Topologie en lecture seule : une investigation ou une revue garde son type
            # sous Arena (SuperMode._ARENA_READONLY_TASK_TYPES), pour que ses mesures se
            # comparent à celles de la même tâche en Solo ; le runtime l'accepte.
            ("arena", ("architecture", "feature", "bug_fix", "judgment", "investigation",
                       "review")),
        ):
            active(
                f"skill.{skill}",
                execution_mode="prompt_methodology",
                compatible_task_types=task_types,
            )
        active(
            "skill.architect",
            execution_mode="governed_architecture_workflow",
            methodology_dependencies=("principle.foundational-thinking", PRINCIPLES_INDEX_ID),
        )
        active(
            "skill.interrogate",
            execution_mode="governed_review_panel",
            methodology_dependencies=("principle.prove-it-works",),
        )
        active(
            "skill.figure-it-out",
            methodology_dependencies=("principle.foundational-thinking", PRINCIPLES_INDEX_ID),
        )
        active(
            "skill.arena",
            execution_mode="governed_arena",
            methodology_dependencies=("principle.exhaust-the-design-space", PRINCIPLES_INDEX_ID),
        )

        active(
            "playbook.investigation",
            execution_mode="single_agent_readonly",
            compatible_task_types=("investigation",),
            methodology_dependencies=("skill.how", "skill.why"),
        )
        writer_capabilities = (
            "read_workspace",
            "write_isolated_workspace",
            "execute_commands",
            "write_code",
        )
        writer_methods = {
            "bug-fix": (
                "bug_fix",
                ("principle.fix-root-causes", "principle.prove-it-works"),
            ),
            "feature": (
                "feature",
                ("principle.model-the-domain", "principle.prove-it-works"),
            ),
            "refactoring": (
                "refactoring",
                (
                    "principle.laziness-protocol",
                    "principle.minimize-reader-load",
                    "principle.prove-it-works",
                ),
            ),
        }
        for name, (task_type, dependencies) in writer_methods.items():
            active(
                f"playbook.{name}",
                execution_mode="single_writer_verified",
                compatible_task_types=(task_type,),
                methodology_dependencies=(*dependencies, PRINCIPLES_INDEX_ID),
                required_capabilities=writer_capabilities,
                evidence_requirements=({"kind": "executed", "required": True},),
                verification_requirements=({"kind": "fixed_recipes", "required": True},),
                execution_role="writer",
            )

        # Les workflows Phase 4 sont de vrais parcours ProgramCoordinator. Un
        # adapter peut encore bloquer si sa capacité externe manque ; ce cas
        # reste distinct d'un runtime absent.
        writer_phase4 = {
            "authoring-a-skill",
            "autonomous-run",
            "hillclimb",
            "autopilot-full",
            "autopilot-stack",
        }
        # Playbooks dont le moteur (adaptateur ou driver) n'est branché par aucune
        # commande, ou seulement par sa commande dédiée (autonomous-run, hillclimb,
        # perf-issue : contrat confirmé avant tout) : jamais exécutables tels quels.
        external_phase4 = {
            "runtime-forensics",
            "visual-parity",
            "babysit",
            "shipping",
            "opening-a-pr",
            "perf-issue",
            "hillclimb",
            "autonomous-run",
        }
        dependencies = {
            "perf-issue": ("principle.prove-it-works", "skill.blast-radius"),
            "hillclimb": (
                "principle.sequence-verifiable-units",
                "principle.make-operations-idempotent",
            ),
            "runtime-forensics": ("native.evidence-contracts",),
            "trace-forensics": ("native.evidence-contracts",),
            "prototype": ("principle.exhaust-the-design-space",),
            "visual-parity": ("skill.maintain-verification-skill",),
            "authoring-a-skill": (
                "skill.technical-writing",
                "skill.create-verification-skill",
            ),
            "multi-phase-plan": (
                "skill.blast-radius",
                "native.verifiable-sequencing",
            ),
            "orchestrate": (
                "native.verifiable-sequencing",
                "native.decision-journal-lineage",
            ),
            "autonomous-run": (
                "native.governor-admission",
                "native.pause-recovery",
            ),
            "autopilot-stack": (
                "skill.blast-radius",
                "native.writer-isolation",
            ),
            "autopilot-full": (
                "native.writer-isolation",
                "native.evidence-contracts",
            ),
            "worktree-cleanup": ("principle.make-operations-idempotent",),
            "opening-a-pr": ("native.governor-admission",),
            "babysit": (
                "principle.make-operations-idempotent",
                "native.evidence-contracts",
            ),
            "shipping": (
                "native.governor-admission",
                "native.evidence-contracts",
            ),
        }
        for name in (
            "perf-issue", "hillclimb", "runtime-forensics", "trace-forensics",
            "prototype", "visual-parity", "authoring-a-skill", "babysit",
            "shipping", "autonomous-run", "orchestrate", "autopilot-full",
            "autopilot-stack", "multi-phase-plan", "worktree-cleanup",
            "opening-a-pr",
        ):
            writing = name in writer_phase4
            active(
                f"playbook.{name}",
                execution_mode=(
                    "program_workflow_external_capability"
                    if name in external_phase4 else "program_workflow"
                ),
                compatible_task_types=(METHODOLOGY_TASK_TYPES[name],),
                methodology_dependencies=dependencies[name],
                required_capabilities=(writer_capabilities if writing else ("read_workspace",)),
                evidence_requirements=({"kind": "executed", "required": True},),
                verification_requirements=({"kind": "official", "required": True},),
                execution_role="writer" if writing else "readonly",
            )

        # Ces skills sont des composants composables, pas des agents indépendants.
        for skill in (
            "technical-writing",
            "create-verification-skill",
            "maintain-verification-skill",
            "blast-radius",
            "typescript-best-practices",
        ):
            active(
                f"skill.{skill}",
                execution_mode="composable_component",
                compatible_task_types=("all",),
            )
        active(
            "skill.show-me-your-work",
            execution_mode="native_superseded",
            compatible_task_types=("all",),
            methodology_dependencies=("native.evidence-contracts",),
        )

        # Ces capacités restent natives : leur véritable point d'entrée Potato
        # est supérieur au playbook importé et reste l'autorité d'exécution.
        for playbook, native in (
            ("eval", "native.benchmark-eval"),
            ("pause-safely", "native.pause-recovery"),
            ("session-pickup", "native.session-recovery"),
        ):
            active(
                f"playbook.{playbook}",
                methodology_dependencies=(native,),
                execution_mode="native_superseded",
            )
        # /teach, /recall, /bro de `potato session` : lecture de l'histoire épinglée et
        # de l'historique enregistré du projet (project_history, project_recall).
        for skill in ("teach", "recall", "bro"):
            active(
                f"skill.{skill}",
                methodology_dependencies=("native.project-explanation",),
                execution_mode="native_superseded",
                compatible_task_types=("all",),
            )
        return entries

    @staticmethod
    def _build_aliases() -> dict[str, str]:
        aliases = {name: f"playbook.{name}" for name in PSTACK_PLAYBOOKS}
        aliases.update({
            "bug-fix-causal-diagnosis": "playbook.bug-fix",
            "how": "skill.how",
            "why": "skill.why",
            "tdd": "skill.tdd",
            "architect": "skill.architect",
            "arena": "skill.arena",
            "interrogate": "skill.interrogate",
            "figure-it-out": "skill.figure-it-out",
            "technical-writing": "skill.technical-writing",
            "fix-root-causes": "principle.fix-root-causes",
            "prove-it-works": "principle.prove-it-works",
            "foundational-thinking": "principle.foundational-thinking",
            "exhaust-the-design-space": "principle.exhaust-the-design-space",
            "attack-the-premise": "principle.attack-the-premise",
            "model-the-domain": "principle.model-the-domain",
            "laziness-protocol": "principle.laziness-protocol",
            "minimize-reader-load": "principle.minimize-reader-load",
            "decision-journal": "native.decision-journal-lineage",
            "project-verification": "native.evidence-contracts",
        })
        # Chaque principe épinglé est listé (statut et livraison), pas seulement
        # ceux que portait déjà un rôle.
        for name in PSTACK_PRINCIPLES:
            aliases.setdefault(name, f"principle.{name}")
        return aliases

    def entries(self, *, kind: str | None = None) -> tuple[MethodologyEntry, ...]:
        return tuple(
            entry
            for entry in sorted(self._entries.values(), key=lambda item: item.id)
            if kind is None or entry.kind == kind
        )

    def playbook_names(self) -> tuple[str, ...]:
        return PSTACK_PLAYBOOKS

    def method_names(self) -> tuple[str, ...]:
        return tuple(sorted(self._aliases))

    def resolve(self, identifier: str) -> MethodologyEntry:
        entry_id = self._aliases.get(identifier, identifier)
        try:
            return self._entries[entry_id]
        except KeyError as error:
            raise MethodologyError(f"unknown methodology: {identifier}") from error

    def _closure(self, identifiers: Sequence[str]) -> tuple[MethodologyEntry, ...]:
        ordered: list[MethodologyEntry] = []
        visited: set[str] = set()

        def visit(identifier: str) -> None:
            entry = self.resolve(identifier)
            if entry.id in visited:
                return
            visited.add(entry.id)
            ordered.append(entry)
            for dependency in entry.methodology_dependencies:
                visit(dependency)

        for identifier in identifiers:
            visit(identifier)
        return tuple(ordered)

    def _references(self, source: str, content: str) -> tuple[dict[str, Any], ...]:
        """Résout les références que la source déclare, ou refuse la compilation.

        Une méthodologie qui dit « shaped per `references/x.md` » impose une
        obligation dont le contenu vit dans un fichier voisin. Ce fichier
        n'était jamais transmis : l'agent recevait une consigne l'envoyant
        vers un gabarit qu'il ne possédait pas. Un contrat impossible est
        refusé ici, avant toute dépense, plutôt que constaté par une review.
        """

        attachments: list[dict[str, Any]] = []
        for relative in declared_reference_paths(content, {"source": source}):
            path = self.repo_root / relative
            if not path.is_file() or path.is_symlink():
                raise MethodologyError(
                    f"methodology source {source} cites reference {relative}, "
                    "which is unavailable in the vendored tree"
                )
            text = path.read_text(encoding="utf-8")
            attachments.append({
                "path": relative,
                "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                "content": text,
            })
        return tuple(attachments)

    def _source(self, entry: MethodologyEntry) -> dict[str, Any]:
        source = entry.provenance["source"]
        if entry.provenance["type"] == "vendored_pstack":
            path = self.repo_root / source
            if not path.is_file() or path.is_symlink():
                raise MethodologyError(f"methodology source unavailable: {source}")
            content = path.read_text(encoding="utf-8")
            if entry.provenance.get("section") == "Principles":
                from principles import extract_index

                content = extract_index(content)
                references = ()
            else:
                references = self._references(source, content)
        else:
            content = (
                "Potato native capability. The runtime implementation is authoritative.\n"
                + _canonical(entry.as_dict())
                + "\n"
            )
            references = ()
        return {
            "id": entry.id,
            "kind": entry.kind,
            "version": entry.version,
            "provenance": dict(entry.provenance),
            "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
            "content": content,
            "references": list(references),
        }

    def bind(
        self,
        selected_method_id: str,
        *,
        methodology_ids: Sequence[str] | None = None,
        require_executable: bool = True,
    ) -> MethodologyBinding:
        root = self.resolve(selected_method_id)
        if require_executable and root.execution_mode in {
            "catalogued/not_implemented_runtime",
            "native_superseded",
        }:
            raise MethodologyNotExecutable(
                f"methodology {selected_method_id} is catalogued but not implemented "
                "for the ProgramCoordinator runtime"
            )
        selected = tuple(dict.fromkeys((selected_method_id, *(methodology_ids or ()))))
        entries = self._closure(selected)
        sources = tuple(self._source(entry) for entry in entries)
        references = tuple({
            "id": source["id"],
            "kind": source["kind"],
            "version": source["version"],
            "provenance": source["provenance"],
            "sha256": source["sha256"],
        } for source in sources)
        capabilities = tuple(sorted({
            capability
            for entry in entries
            for capability in entry.required_capabilities
        }))
        evidence = tuple(
            requirement
            for entry in entries
            for requirement in entry.evidence_requirements
        )
        verification = tuple(
            requirement
            for entry in entries
            for requirement in entry.verification_requirements
        )
        playbook = next((entry for entry in entries if entry.kind == "playbook"), None)
        payload = {
            "catalog_version": CATALOG_VERSION,
            "selected_method_id": selected_method_id,
            "selected_method_version": root.version,
            "root_entry_id": root.id,
            "playbook_id": playbook.id.removeprefix("playbook.") if playbook else None,
            "playbook_version": playbook.version if playbook else None,
            "skill_ids": [entry.id.removeprefix("skill.") for entry in entries if entry.kind == "skill"],
            "principle_ids": [
                "principle-" + entry.id.removeprefix("principle.")
                for entry in entries if entry.kind == "principle"
            ],
            "native_ids": [entry.id.removeprefix("native.") for entry in entries if entry.kind == "native"],
            "source_references": references,
            "sources": sources,
            "execution_role": root.execution_role,
            "execution_mode": root.execution_mode,
            "compatible_task_types": root.compatible_task_types,
            "required_capabilities": capabilities,
            "evidence_requirements": evidence,
            "verification_requirements": verification,
            "binding_digest": "",
        }
        payload["binding_digest"] = _binding_digest(payload)
        frozen = validate_methodology_binding(payload)
        return MethodologyBinding(**{
            **frozen,
            "skill_ids": tuple(frozen["skill_ids"]),
            "principle_ids": tuple(frozen["principle_ids"]),
            "native_ids": tuple(frozen["native_ids"]),
            "source_references": tuple(frozen["source_references"]),
            "sources": tuple(frozen["sources"]),
            "compatible_task_types": tuple(frozen["compatible_task_types"]),
            "required_capabilities": tuple(frozen["required_capabilities"]),
            "evidence_requirements": tuple(frozen["evidence_requirements"]),
            "verification_requirements": tuple(frozen["verification_requirements"]),
        })
