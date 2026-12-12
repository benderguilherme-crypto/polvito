import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

import potato
from governor import ResourceGovernor
from observability import build_run_report
from store import SQLiteStore


class Phase1ReportingTests(unittest.TestCase):
    def test_swarm_writer_discovery_and_parent_tree(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with SQLiteStore(root / "intelligence.db") as store:
                parent = store.create_program_run({
                    "workflow": "program.v2c", "tasks": [{
                        "id": "root", "kind": "agent_readonly", "objective": "root",
                        "depends_on": [], "required": True,
                    }],
                }, {})
            writer_database = root / "swarm-writers" / "swarm-1" / "writer.db"
            writer_database.parent.mkdir(parents=True)
            with SQLiteStore(writer_database) as store:
                child = store.create_run(
                    {"request": "child"}, {}, root_run_id=parent.id,
                    parent_run_id=parent.id, parent_attempt_id="parent-attempt",
                )
            self.assertEqual(potato._find_run_database(root, child.id), writer_database)
            tree = potato._run_tree(root, child.id)
            self.assertEqual(tree["run_id"], parent.id)
            self.assertEqual(tree["children"][0]["run_id"], child.id)
            self.assertEqual(tree["children"][0]["parent_attempt_id"], "parent-attempt")
            output = io.StringIO()
            with redirect_stdout(output):
                potato.run_runtime_command("report", [
                    child.id, "--tree", "--json", "--runtime-root", str(root),
                ])
            self.assertEqual(json.loads(output.getvalue())["children"][0]["run_id"], child.id)

    def test_budget_journal_evidence_and_qualification_report_sections(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            governor = ResourceGovernor(root)
            with SQLiteStore(root / "runtime.db") as store:
                run = store.create_run({"request": "report"}, {
                    "profile": {"id": "local", "adapter": "codex", "auth_ref": "local",
                                "options": {"qualifications": {"general": 0.5}},
                                "capabilities": {"read_workspace": "validated"}},
                })
                store.record_decision(run.id, "run_admitted", {"source": "core"})
                governor.admit_run(run.id)
                report = build_run_report(store, run.id)
            self.assertEqual(report["budget"]["invocations_limit"], 8)
            self.assertEqual(report["budget"]["consumed"], 0)
            self.assertEqual(report["decision_journal"][0]["decision_type"], "run_admitted")
            self.assertEqual(report["qualifications"][0]["declared"], {"general": 0.5})
            self.assertEqual(report["qualifications"][0]["qualification_labels"],
                             {"general": "declared"})
            self.assertEqual(report["qualifications"][0]["validated"], ["read_workspace"])
            self.assertEqual(report["evidence_contracts"], [])
            output = io.StringIO()
            with redirect_stdout(output):
                potato.run_phase1_command("budget", [run.id, "--runtime-root", str(root)])
            self.assertEqual(json.loads(output.getvalue())["invocations_limit"], 8)
            with redirect_stdout(output := io.StringIO()):
                potato.run_phase1_command("journal", [run.id, "--runtime-root", str(root)])
            self.assertEqual(json.loads(output.getvalue())[0]["decision_type"], "run_admitted")

    def test_report_shows_the_served_profile_and_flags_a_mismatch(self):
        # Vrai run du 30/09 : « question » annoncée sur Claude, servie par
        # Codex. Le rapport recopiait l'annonce et masquait l'écart.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with SQLiteStore(root / "runtime.db") as store:
                run = store.create_program_run({
                    "workflow": "program.v2c", "tasks": [
                        {"id": task_id, "kind": "agent_readonly", "objective": task_id,
                         "depends_on": [], "required": True, "profile": "claude-default"}
                        for task_id in ("question", "decide")
                    ],
                }, {"profiles": {
                    "claude-default": {"adapter": "claude", "family": "anthropic",
                                       "model": "claude-opus-5-5"},
                    "codex-default": {"adapter": "codex", "family": "openai",
                                      "model": "gpt-5.6-sol"},
                }})
                served = {"question": "codex-default", "decide": "claude-default"}
                for task_id, profile_id in served.items():
                    task = store.get_task_by_step(run.id, task_id)
                    attempt = store.create_attempt(task.id)
                    location = root / f"{task_id}.json"
                    location.write_text("{}")
                    store.record_artifact(
                        run.id, "report", str(location), task_id=task.id,
                        attempt_id=attempt.id, metadata={"profile_id": profile_id},
                    )
                report = build_run_report(store, run.id)
            rows = {item["task"]: item for item in report["execution"]}
            self.assertEqual(rows["question"]["profile"], "codex-default")
            self.assertEqual(rows["question"]["model"], "gpt-5.6-sol")
            self.assertEqual(rows["question"]["announced_profile"], "claude-default")
            self.assertIsNone(rows["decide"]["announced_profile"])
            from observability import render_run_report

            text = render_run_report(report)
            self.assertIn("PROFILE_MISMATCH announced=claude-default", text)
            self.assertEqual(text.count("PROFILE_MISMATCH"), 1)

    def test_playbook_list_cli_is_read_only(self):
        output = io.StringIO()
        with redirect_stdout(output):
            potato.run_phase1_command("playbook", ["list"])
        self.assertIn("bug-fix-causal-diagnosis", json.loads(output.getvalue()))
