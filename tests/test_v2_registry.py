import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit
import json
import tempfile
import unittest
from dataclasses import fields
from pathlib import Path

from registry import (
    LEGACY_ROLE_CAPABILITIES, Model, compile_legacy_profile,
    lift_router_json, load_registry,
)
from routing import IntelligenceRouter


ROOT = Path(__file__).resolve().parent.parent


class RegistryTests(unittest.TestCase):
    def test_legacy_profile_byte_identity(self):
        source = json.loads((ROOT / "router.json").read_text())
        registry = lift_router_json(source)
        for profile_id, profile in source["profiles"].items():
            self.assertEqual(
                json.dumps(compile_legacy_profile(registry, profile_id), ensure_ascii=False),
                json.dumps(profile, ensure_ascii=False),
            )

    def test_fourth_provider_needs_no_workflow_change(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "router.json").write_bytes((ROOT / "router.json").read_bytes())
            (root / "registry.json").write_text(json.dumps({
                "providers": [{"id": "fourth", "operator": "fourth", "adapter": "codex", "kind": "cli"}],
                "models": [{"id": "fourth-model", "family": "fourth", "revision": "1"}],
                "resource_pools": [{"id": "fourth-pool", "kind": "account", "limits": {"max_concurrency": 1}}],
                "access_bindings": [{"id": "fourth-access", "provider_id": "fourth",
                    "model_id": "fourth-model", "provider_model_ref": "fourth-model",
                    "auth_ref": "fourth-cli", "endpoint": None, "pool_ids": ["fourth-pool"],
                    "data_policy": "local"}],
                "profiles": [{"id": "fourth-default", "access_binding_id": "fourth-access",
                    "version": "1", "technical_capabilities": {"read_workspace": "validated"},
                    "role_qualifications": {"general": 0.01, "review": 0.2},
                    "qualification_source": "operator", "execution_limits": {}}],
            }))
            registry = load_registry(root)
            self.assertIn("fourth-default", [p.id for p in registry.eligible({"read_workspace"})])
            self.assertIn("fourth-default", [p.id for p in registry.eligible({"review"})])
            compiled = compile_legacy_profile(registry, "fourth-default")
            self.assertEqual(compiled["adapter"], "codex")
            self.assertEqual(compiled["capabilities"]["review"], "validated")
            profiles = {**json.loads((root / "router.json").read_text())["profiles"],
                        compiled["id"]: compiled}
            self.assertIn("fourth-default", [item["id"] for item in
                          IntelligenceRouter(profiles, registry=registry)._ranked(
                              {"read_workspace"}, "general")])
            self.assertEqual(
                [p.id for p in registry.eligible({"read_workspace"})],
                sorted(p.id for p in registry.eligible({"read_workspace"})),
            )
            (root / "router.json").unlink()
            with self.assertRaises(FileNotFoundError):
                load_registry(root)

    def test_role_set_frozen_and_filter_precedes_merit(self):
        self.assertNotIn("provider_id", {field.name for field in fields(Model)})
        self.assertEqual(LEGACY_ROLE_CAPABILITIES, {"review", "judge"})
        registry = load_registry(ROOT)
        self.assertEqual(registry.eligible({"review"}, data_policy="remote"), [])
        self.assertFalse(hasattr(registry, "rank"))
        with self.assertRaises(ValueError):
            registry.eligible({"architect"})
