import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit
import ast
import json
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path

from governor import BudgetRefused, ResourceGovernor
from registry import lift_router_json
from routing import IntelligenceRouter


ROOT = Path(__file__).resolve().parent.parent
CANDIDATE = {"profile_id": "p", "access_binding_id": "b"}


class V2InvariantTests(unittest.TestCase):
    def test_token_assembly_is_owned_by_admission_and_governor_cannot_rank(self):
        for path in ROOT.glob("*.py"):
            if path.name != "admission.py":
                self.assertNotIn("AdmissionToken(", path.read_text(), path.name)
        self.assertFalse(hasattr(ResourceGovernor, "rank"))
        self.assertFalse(hasattr(ResourceGovernor, "ranked"))

    def test_layer_one_import_graph_has_no_upward_edge(self):
        forbidden = {
            "admission", "registry", "governor", "evidence", "catalog",
            "catalog_checks", "playbooks", "qualification",
        }
        layer_one = (
            "store", "runner", "workspace", "verify", "runtime", "program",
            "routing", "policy", "models", "planner", "prompt_builder",
            "redaction", "durability", "bounded_output", "observability",
        )
        for module in layer_one:
            tree = ast.parse((ROOT / f"{module}.py").read_text())
            imports = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imports.update(alias.name.split(".")[0] for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imports.add(node.module.split(".")[0])
            self.assertFalse(imports & forbidden, (module, imports & forbidden))

    def test_only_offline_qualification_reads_provider_observations(self):
        source = (ROOT / "governor.py").read_text()
        self.assertEqual(source.count("provider_observations"), 2)
        qualification = (ROOT / "qualification.py").read_text()
        self.assertIn("FROM provider_observations", qualification)
        self.assertNotIn("INSERT INTO provider_observations", qualification)
        for path in ROOT.glob("*.py"):
            if path.name not in {"governor.py", "qualification.py"}:
                self.assertNotIn("provider_observations", path.read_text(), path.name)

    def test_qualification_has_no_control_imports(self):
        tree = ast.parse((ROOT / "qualification.py").read_text())
        imports = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imports.add(node.module.split(".")[0])
        self.assertFalse(imports & {
            "governor", "admission", "routing", "ranking", "registry", "runtime", "program",
        })
        for name in ("routing", "ranking", "admission", "runtime", "program", "registry"):
            control_tree = ast.parse((ROOT / f"{name}.py").read_text())
            for node in ast.walk(control_tree):
                if isinstance(node, ast.Import):
                    self.assertTrue(all(alias.name.split(".")[0] != "qualification"
                                        for alias in node.names), name)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    self.assertNotEqual(node.module.split(".")[0], "qualification", name)

    def test_measured_qualifications_never_reach_control(self):
        control_modules = (
            "routing", "ranking", "admission", "registry", "runtime", "program",
            "policy", "observability", "governor", "evidence",
        )
        for module in control_modules:
            source = (ROOT / f"{module}.py").read_text()
            self.assertNotIn("qualifications.json", source, module)
            self.assertNotIn("load_qualifications", source, module)

    def test_process_identity_is_standalone_and_shared_by_all_process_writers(self):
        project_modules = {path.stem for path in ROOT.glob("*.py")}
        tree = ast.parse((ROOT / "process_identity.py").read_text())
        imports = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imports.add(node.module.split(".")[0])
        self.assertFalse(imports & project_modules)
        process_writer_count = 0
        for module in ("runtime", "program", "verify", "routing"):
            source = (ROOT / f"{module}.py").read_text()
            process_writer_count += source.count("process_started_payload(")
            consumer = ast.parse(source)
            self.assertTrue(any(
                isinstance(node, ast.ImportFrom)
                and node.module == "process_identity"
                for node in ast.walk(consumer)
            ), module)
        self.assertEqual(process_writer_count, 5)

    def test_data_policy_filters_before_merit_ranking(self):
        router_json = json.loads((ROOT / "router.json").read_text())
        registry = lift_router_json(router_json)
        codex = registry.profiles["codex-default"]
        binding = registry.bindings[codex.access_binding_id]
        registry.bindings[binding.id] = replace(binding, data_policy="remote")
        router = IntelligenceRouter(router_json["profiles"], registry=registry,
                                    data_policy="local")
        ids = [profile["id"] for profile in router._ranked({"read_workspace"}, "general")]
        self.assertNotIn("codex-default", ids)
        self.assertIn("claude-default", ids)

    def test_budget_equation_remains_true_through_optional_and_mandatory_work(self):
        with tempfile.TemporaryDirectory() as directory:
            governor = ResourceGovernor(directory, {"run": {"invocations": 4}})
            contracts = [
                {"requirement_id": "command-proof", "method": "command", "required": True},
                {"requirement_id": "review-proof", "method": "independent_review", "required": True},
            ]
            governor.admit_run("root", contracts)

            def equation():
                with governor._connection() as connection:
                    consumed = connection.execute(
                        "SELECT COUNT(*) FROM reservations WHERE state IN ('proposed','committed','settled_unknown')"
                    ).fetchone()[0]
                    held = connection.execute(
                        "SELECT COALESCE(SUM(invocations),0) FROM budget_holds WHERE state='held'"
                    ).fetchone()[0]
                    self.assertLessEqual(consumed + held, 4)
                    return consumed, held

            self.assertEqual(equation(), (0, 2))
            for index in range(2):
                governor.reserve(
                    CANDIDATE, root_run_id="root", run_id="root", store_path="db",
                    anchor_kind="adhoc", anchor_id=f"optional-{index}",
                )
                equation()
            with self.assertRaises(BudgetRefused):
                governor.reserve(
                    CANDIDATE, root_run_id="root", run_id="root", store_path="db",
                    anchor_kind="adhoc", anchor_id="extra",
                )
            for requirement_id, role in (
                ("command-proof", "verifier"),
                ("review-proof", "reviewer"),
            ):
                governor.reserve(
                    CANDIDATE, root_run_id="root", run_id="root", store_path="db",
                    anchor_kind="adhoc", anchor_id=requirement_id,
                    requirement_id=requirement_id, role=role,
                    execution_class=(
                        "mandatory_command" if role == "verifier" else "mandatory_review"
                    ),
                )
                equation()
            self.assertEqual(equation(), (4, 0))

    def test_busy_timeout_waits_for_cross_connection_writer(self):
        with tempfile.TemporaryDirectory() as directory:
            governor = ResourceGovernor(directory, {"run": {"invocations": 2}})
            governor.admit_run("root")
            locked = threading.Event()

            def writer():
                with governor._connection() as connection:
                    connection.execute("BEGIN IMMEDIATE")
                    locked.set()
                    time.sleep(0.2)
                    connection.commit()

            worker = threading.Thread(target=writer)
            worker.start()
            self.assertTrue(locked.wait(timeout=5))
            start = time.monotonic()
            governor.reserve(
                CANDIDATE, root_run_id="root", run_id="root", store_path="db",
                anchor_kind="adhoc", anchor_id="waited",
            )
            elapsed = time.monotonic() - start
            worker.join(timeout=5)
            self.assertFalse(worker.is_alive())
            self.assertGreaterEqual(elapsed, 0.15)
