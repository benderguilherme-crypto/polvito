"""Principes : aucun principe de la référence épinglée ne manque au catalogue, l'index
voyage avec les rôles qui écrivent ou conçoivent, et la livraison est dite exactement."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import principles  # noqa: E402
from methodology import PRINCIPLES_INDEX_ID, PSTACK_PRINCIPLES, MethodologyCatalog  # noqa: E402
from prompt_builder import PSTACK, build_prompt, build_selected_prompt  # noqa: E402


class PrinciplesCatalogTests(unittest.TestCase):
    def test_no_pinned_principle_is_missing_from_the_catalog(self):
        self.assertEqual(len(principles.PINNED_PRINCIPLES), 24)
        self.assertEqual(set(PSTACK_PRINCIPLES), set(principles.PINNED_PRINCIPLES))
        catalog = MethodologyCatalog(ROOT)
        names = set(catalog.method_names())
        self.assertFalse(set(principles.PINNED_PRINCIPLES) - names)

    def test_vendored_index_lists_every_vendored_principle(self):
        index = principles.extract_index((PSTACK / principles.INDEX_SOURCE).read_text())
        listed = set(principles.indexed_names(index))
        vendored = {path.parent.name.removeprefix("principle-")
                    for path in (PSTACK / "skills").glob("principle-*/SKILL.md")}
        self.assertEqual(listed, vendored)
        # Tant que vendor/pstack n'est pas resynchronisé sur 3a604672c46c, seuls les
        # principes absents du vendor sont « not_vendored » : rien n'est inventé.
        missing = set(principles.PINNED_PRINCIPLES) - vendored
        delivery = principles.delivery(ROOT)
        self.assertEqual({name for name, state in delivery.items()
                          if state == "not_vendored"}, missing)

    def test_playbook_list_reports_the_delivery_of_each_principle(self):
        completed = subprocess.run([sys.executable, str(ROOT / "potato.py"), "playbook",
                                    "list"], capture_output=True, text=True, check=True)
        listed = json.loads(completed.stdout)
        rows = {name: row for name, row in listed.items() if row["kind"] == "principle"}
        self.assertEqual(set(rows), set(principles.PINNED_PRINCIPLES))
        self.assertEqual(rows["prove-it-works"]["delivery"], "leaf")
        self.assertEqual(rows["boundary-discipline"]["delivery"], "index")
        # Un principe n'est jamais présenté comme un parcours exécutable.
        self.assertEqual({row["status"] for row in rows.values()},
                         {"catalogued/runtime_not_implemented"})


class PrinciplesPromptTests(unittest.TestCase):
    def test_writer_and_design_prompts_carry_the_index(self):
        prompt = build_prompt("feature", "Ajoute X", "/tmp/w")
        self.assertIn("POTATO PRINCIPLES INDEX", prompt)
        self.assertIn("principle-boundary-discipline", prompt)
        self.assertIn("Full principle texts included in this prompt: model-the-domain, "
                      "prove-it-works", prompt)
        self.assertNotIn("POTATO PRINCIPLES INDEX", build_prompt("cross-judge", "x", "/tmp/w"))
        selected = build_selected_prompt(request="r", workspace="/tmp/w", task_type="bug_fix",
                                         topology="t", phase="writer", playbooks=["bug-fix"])
        self.assertIn("POTATO PRINCIPLES INDEX", selected)

    def test_frozen_loader_is_used_for_the_index(self):
        asked = []

        def loader(relative):
            asked.append(relative)
            return (PSTACK / relative).read_text()

        build_prompt("refactoring", "r", "/tmp/w", source_loader=loader)
        self.assertIn(principles.INDEX_SOURCE, asked)

    def test_methodology_binding_carries_only_the_index_section(self):
        catalog = MethodologyCatalog(ROOT)
        binding = catalog.bind("feature")
        source = next(item for item in binding.as_dict()["sources"]
                      if item["id"] == PRINCIPLES_INDEX_ID)
        self.assertTrue(source["content"].startswith("## Principles"))
        self.assertNotIn("## Playbooks", source["content"])

    def test_a_missing_index_section_is_refused(self):
        with self.assertRaises(principles.PrinciplesIndexError):
            principles.extract_index("# poteto\n## Other\n")


if __name__ == "__main__":
    unittest.main()
