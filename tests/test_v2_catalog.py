import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit
import json
import tempfile
import unittest
from pathlib import Path

from catalog import Catalog, CatalogError, CatalogObjectMissing, CatalogObjectTampered
from catalog_checks import operator_pin, validate_workflow_selection
from prompt_builder import build_selected_prompt, prompt_entry_id
from store import SQLiteStore


class CatalogTests(unittest.TestCase):
    def test_existing_run_prompt_uses_frozen_object_after_source_edit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            relative = "skills/poteto-mode/playbooks/feature.md"
            source = root / "vendor" / "pstack" / relative
            source.parent.mkdir(parents=True)
            source.write_text("methodology version one")
            catalog = Catalog(root)
            entry_id = prompt_entry_id(relative)
            catalog.add(entry_id, "playbook", source.read_bytes(),
                        source=f"vendor/pstack/{relative}")
            binding = catalog.binding([entry_id])
            with SQLiteStore(root / "runtime.db") as store:
                run = store.create_run({"catalog_binding": binding}, {})
                frozen_run_spec = store.get_run(run.id).spec
            loader = lambda path: catalog.read_binding(
                frozen_run_spec["catalog_binding"], prompt_entry_id(path)
            ).decode()
            options = dict(request="task", workspace="/tmp/clone",
                           task_type="feature", topology="solo", phase="writer",
                           playbooks=["feature"], source_loader=loader)
            before = build_selected_prompt(**options)
            source.write_text("methodology version two")
            self.assertEqual(build_selected_prompt(**options), before)
            self.assertNotIn("version two", before)
            object_path = root / "catalog" / ".objects" / binding[entry_id]["sha256"]
            object_path.write_text("tampered")
            with self.assertRaises(CatalogObjectTampered):
                build_selected_prompt(**options)
            object_path.unlink()
            with self.assertRaises(CatalogObjectMissing):
                build_selected_prompt(**options)

    def test_binding_reads_immutable_object_after_source_edit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "method.md"
            source.write_text("version one")
            catalog = Catalog(root)
            digest = catalog.add("method", "skill", source.read_bytes(), source="method.md")
            binding = catalog.binding(["method"])
            source.write_text("version two")
            self.assertEqual(catalog.read_binding(binding, "method"), b"version one")
            self.assertEqual(binding["method"]["sha256"], digest)
            self.assertEqual(json.loads((root / "catalog" / "catalog.lock.json").read_text())
                             ["entries"]["method"]["sha256"], digest)

    def test_traversal_symlink_missing_and_tampering_are_distinct(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            catalog = Catalog(root)
            for invalid in ("../escape", "/absolute", "catalog/../escape"):
                with self.subTest(invalid=invalid), self.assertRaises(CatalogError):
                    catalog.add("bad", "skill", b"x", source=invalid)
            outside = root.parent / "outside-catalog-test"
            symlink = root / "linked"
            symlink.symlink_to(outside)
            with self.assertRaises(CatalogError):
                catalog.add("bad", "skill", b"x", source="linked")
            digest = catalog.add("stable", "principle", b"original")
            path = root / "catalog" / ".objects" / digest
            path.write_bytes(b"tampered")
            with self.assertRaises(CatalogObjectTampered) as tampered:
                catalog.resolve(digest)
            self.assertEqual(tampered.exception.code, "catalog_object_tampered")
            path.unlink()
            with self.assertRaises(CatalogObjectMissing) as missing:
                catalog.resolve(digest)
            self.assertEqual(missing.exception.code, "catalog_object_missing")
            path.symlink_to(outside)
            with self.assertRaises(CatalogObjectTampered):
                catalog.resolve(digest)

    def test_closed_abstract_selection_allows_free_text_provider_names(self):
        validate_workflow_selection({
            "task_type": "feature", "topology": "solo",
            "risk": "low", "description": "Claude and Codex are mentioned in prose",
        })
        with self.assertRaises(CatalogError):
            validate_workflow_selection({"task_type": "codex"})
        self.assertEqual(operator_pin({"operator_pin": "codex-default"}), "codex-default")
        with self.assertRaises(CatalogError):
            operator_pin({"operator_pin": "../codex-default"})
