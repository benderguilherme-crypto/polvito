"""FIX 2 — une source citée est une source réellement transmise.

La méthodologie Architect dit « shaped per `references/rationale-template.md` ».
Ce fichier n'était jamais transmis et n'était pas dans l'espace readonly de
l'agent : le prompt imposait une obligation dont le contenu manquait. Un
contrat impossible est désormais refusé avant tout appel fournisseur.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import dataclasses
import hashlib
import shutil
import tempfile
import unittest
from pathlib import Path

import prompt_builder
from methodology import (
    MethodologyBindingError,
    MethodologyCatalog,
    MethodologyError,
    declared_reference_paths,
    validate_methodology_binding,
)
from prompt_builder import MethodologyReferenceUnavailable


ROOT = Path(__file__).resolve().parent.parent
ARCHITECT_REFERENCES = {
    "vendor/pstack/skills/architect/references/rationale-template.md",
    "vendor/pstack/skills/architect/references/design-red-flags.md",
    "vendor/pstack/skills/architect/references/runner-prompt.md",
}


def binding_payload(catalog, method="architect", ids=("principle.foundational-thinking",)):
    binding = catalog.bind(method, methodology_ids=ids, require_executable=False)
    payload = {
        field.name: getattr(binding, field.name)
        for field in dataclasses.fields(binding)
    }
    return {
        key: (list(value) if isinstance(value, tuple) else value)
        for key, value in payload.items()
    }


def rendered(catalog, method="architect"):
    return prompt_builder.build_methodology_prompt(
        request="Conçois l'architecture de ce service.",
        workspace="/tmp/workspace",
        task_type="architecture",
        topology="solo",
        phase="synthesis",
        methodology_binding=binding_payload(catalog, method),
    )


class DeclarationTests(unittest.TestCase):
    """Le compilateur sait nommer ce qu'une source déclare."""

    def test_a_declared_reference_is_read_from_the_source_own_directory(self):
        content = "shaped per `references/rationale-template.md` and nothing else"
        self.assertEqual(
            declared_reference_paths(
                content,
                {"type": "vendored_pstack",
                 "source": "vendor/pstack/skills/architect/SKILL.md"},
            ),
            ("vendor/pstack/skills/architect/references/rationale-template.md",),
        )

    def test_a_link_to_another_methodology_is_not_turned_into_an_attachment(self):
        """Une autre méthodologie reste gouvernée par le catalogue."""
        content = "see [arena](../../arena/SKILL.md) and ../SKILL.md#phase-b"
        self.assertEqual(
            declared_reference_paths(
                content,
                {"type": "vendored_pstack",
                 "source": "vendor/pstack/skills/architect/SKILL.md"},
            ),
            (),
        )


class SuppliedReferenceTests(unittest.TestCase):
    """A / D — la référence obligatoire est réellement visible, avec son identité."""

    def setUp(self):
        self.catalog = MethodologyCatalog(ROOT)

    def test_the_binding_carries_every_reference_the_source_declares(self):
        payload = binding_payload(self.catalog)
        architect = next(
            item for item in payload["sources"] if item["id"] == "skill.architect"
        )
        self.assertEqual(
            {reference["path"] for reference in architect["references"]},
            ARCHITECT_REFERENCES,
        )

    def test_each_reference_keeps_its_path_and_its_digest(self):
        payload = binding_payload(self.catalog)
        for source in payload["sources"]:
            for reference in source["references"]:
                with self.subTest(path=reference["path"]):
                    self.assertEqual(
                        hashlib.sha256(
                            reference["content"].encode("utf-8")
                        ).hexdigest(),
                        reference["sha256"],
                    )
                    on_disk = (ROOT / reference["path"]).read_text(encoding="utf-8")
                    self.assertEqual(reference["content"], on_disk)

    def test_the_obligation_and_its_template_reach_the_same_prompt(self):
        prompt = rendered(self.catalog)
        # L'obligation, telle que la méthodologie l'énonce.
        self.assertIn("structurally distinct candidates", prompt)
        self.assertIn("rationale-template.md", prompt)
        # Et le gabarit qu'elle désigne, qui manquait entièrement.
        self.assertIn("Alternatives considered", prompt)
        self.assertIn("Usage (caller's view)", prompt)
        self.assertIn("Shallow module", prompt)
        for path in ARCHITECT_REFERENCES:
            self.assertIn(f"METHODOLOGY REFERENCE: {path}", prompt)

    def test_the_context_stays_bounded_to_what_is_declared(self):
        """E — aucune source non autorisée n'entre : ni le dépôt, ni tout pstack."""
        prompt = rendered(self.catalog)
        vendored = {
            path.relative_to(ROOT).as_posix()
            for path in (ROOT / "vendor" / "pstack").rglob("*.md")
        }
        payload = binding_payload(self.catalog)
        supplied = {
            reference["path"]
            for source in payload["sources"]
            for reference in source["references"]
        }
        self.assertTrue(supplied)
        self.assertLess(len(supplied), len(vendored) / 4)
        for path in vendored - supplied:
            name = Path(path).name
            if name in {Path(item).name for item in supplied}:
                continue
            with self.subTest(path=path):
                self.assertNotIn(f"METHODOLOGY REFERENCE: {path}", prompt)


# Fichiers temporaires d'écriture du catalogue (verrou, objet) : un autre processus
# peut les créer puis les effacer pendant la copie ; ils ne font pas partie du livré.
CATALOG_TEMPORARIES = shutil.ignore_patterns(".catalog-lock-*", ".object-*")


def copy_shipped_tree(source, target):
    """Copie de vendor/, catalog/ et config/ sans les fichiers temporaires du catalogue."""
    shutil.copytree(source / "vendor", target / "vendor", ignore=CATALOG_TEMPORARIES)
    for name in ("catalog", "config"):
        if (source / name).is_dir():
            shutil.copytree(source / name, target / name, ignore=CATALOG_TEMPORARIES)


class ShippedCopyTests(unittest.TestCase):
    def test_catalog_write_temporaries_are_never_copied(self):
        with tempfile.TemporaryDirectory() as source, tempfile.TemporaryDirectory() as target:
            source, target = Path(source), Path(target)
            for path in ("vendor/a.md", "catalog/catalog.lock.json", "catalog/objects/ab",
                         "catalog/.catalog-lock-x1", "catalog/objects/.object-x2",
                         "config/c.json"):
                (source / path).parent.mkdir(parents=True, exist_ok=True)
                (source / path).write_text("x", encoding="utf-8")
            copy_shipped_tree(source, target)
            copied = sorted(str(path.relative_to(target)) for path in target.rglob("*")
                            if path.is_file())
            self.assertEqual(copied, ["catalog/catalog.lock.json", "catalog/objects/ab",
                                      "config/c.json", "vendor/a.md"])


class MissingReferenceTests(unittest.TestCase):
    """B / C — absente et obligatoire : refus avant tout appel fournisseur."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        copy_shipped_tree(ROOT, self.root)
        self.addCleanup(self.temporary.cleanup)

    def test_an_unavailable_reference_refuses_the_binding(self):
        missing = self.root / "vendor/pstack/skills/architect/references/rationale-template.md"
        missing.unlink()
        catalog = MethodologyCatalog(self.root)
        with self.assertRaises(MethodologyError) as raised:
            catalog.bind("architect", require_executable=False)
        message = str(raised.exception)
        self.assertIn("rationale-template.md", message)
        self.assertIn("unavailable", message)

    def test_the_refusal_names_the_source_that_cites_it(self):
        missing = self.root / "vendor/pstack/skills/architect/references/design-red-flags.md"
        missing.unlink()
        catalog = MethodologyCatalog(self.root)
        with self.assertRaises(MethodologyError) as raised:
            catalog.bind("architect", require_executable=False)
        self.assertIn("skills/architect/SKILL.md", str(raised.exception))

    def test_a_source_with_no_reference_needs_no_attachment(self):
        """C — rien n'est inventé pour une source qui ne cite rien."""
        catalog = MethodologyCatalog(self.root)
        payload = binding_payload(catalog, "architect")
        principle = next(
            item for item in payload["sources"]
            if item["id"].startswith("principle.")
        )
        self.assertEqual(principle["references"], [])
        self.assertNotIn("references/", principle["content"])

    def test_a_frozen_binding_that_dropped_a_reference_is_refused(self):
        """La preuve vaut aussi à la relecture : déclarée puis retirée, refusée."""
        payload = binding_payload(MethodologyCatalog(ROOT))
        for source in payload["sources"]:
            if source["id"] == "skill.architect":
                source["references"] = []
        with self.assertRaises(MethodologyBindingError) as raised:
            validate_methodology_binding(payload)
        self.assertIn("not supplied", str(raised.exception))


class NoRegressionTests(unittest.TestCase):
    """F — How, Why et Architect restent compilables et inchangés par ailleurs."""

    def setUp(self):
        self.catalog = MethodologyCatalog(ROOT)

    def test_every_governed_methodology_still_binds(self):
        for method in ("how", "why", "architect", "interrogate", "arena"):
            with self.subTest(method=method):
                payload = binding_payload(self.catalog, method, ids=())
                self.assertTrue(payload["sources"])
                validate_methodology_binding(payload)

    def test_the_prompt_still_names_its_binding_and_its_role(self):
        prompt = rendered(self.catalog, "how")
        self.assertIn("METHODOLOGY BINDING", prompt)
        self.assertIn("Methodology never grants permissions", prompt)

    def test_the_legacy_renderer_refuses_an_unavailable_reference(self):
        def loader(relative):
            if relative.endswith("references/rationale-template.md"):
                raise FileNotFoundError(relative)
            return "shaped per `references/rationale-template.md`"

        with self.assertRaises(MethodologyReferenceUnavailable):
            prompt_builder.build_prompt(
                "architecture", "conçois", "/tmp/workspace", source_loader=loader
            )


if __name__ == "__main__":
    unittest.main()
