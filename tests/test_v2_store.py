import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from models import ArtifactKind, VerificationKind, VerificationVerdict
from store import SQLiteStore, StoreError


class V2StoreMigrationTests(unittest.TestCase):
    def test_actual_v1_4_schema_and_rows_migrate_idempotently(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "v1_4.db"
            fixture = Path(__file__).parent / "fixtures" / "v1_4_schema.sql"
            connection = sqlite3.connect(database)
            connection.executescript(fixture.read_text())
            connection.execute(
                "INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("old-run", "pending", '{"request":"old"}', "{}", "digest", "t", "t"),
            )
            connection.execute(
                """INSERT INTO tasks
                   (id,run_id,step,number,state,kind,dependencies_json,required,
                    metadata_json,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                ("old-task", "old-run", "reproduce", 1, "pending",
                 "workflow_step", "[]", 1, "{}", "t", "t"),
            )
            connection.commit()
            connection.close()

            for _ in range(2):
                with SQLiteStore(database) as store:
                    row = store.connection.execute(
                        "SELECT root_run_id,parent_run_id,parent_attempt_id FROM runs"
                    ).fetchone()
                    self.assertEqual(tuple(row), ("old-run", None, None))
                    self.assertEqual(store.get_task("old-task").id, "old-task")
                    self.assertEqual(
                        store.connection.execute("PRAGMA foreign_key_check").fetchall(), []
                    )
                    self.assertEqual(len(store.list_decisions("old-run")), 0)

    def test_decisions_and_definitions_are_append_only(self):
        with tempfile.TemporaryDirectory() as directory:
            with SQLiteStore(Path(directory) / "db.sqlite") as store:
                run = store.create_run({"request": "x"}, {})
                task = store.list_tasks(run.id)[0]
                attempt = store.create_attempt(task.id)
                evidence_path = Path(directory) / "evidence.txt"
                evidence_path.write_text("proof")
                artifact = store.record_artifact(
                    run.id, ArtifactKind.EVIDENCE, str(evidence_path),
                    task_id=task.id, attempt_id=attempt.id,
                )
                verification = store.record_verification(
                    run.id, VerificationKind.POLICY, VerificationVerdict.PASSED,
                    task_id=task.id, attempt_id=attempt.id, details={"policy_id": "test"},
                )
                decision_id = store.record_decision(
                    run.id, "run_admitted", {"source": "core"}
                )
                self.assertEqual(
                    store.list_decisions(run.id)[0]["payload"], {"source": "core"}
                )
                with self.assertRaises(StoreError):
                    store.record_decision(run.id, "agent_claim", {})
                for statement, args in (
                    ("UPDATE decisions SET payload_json=? WHERE id=?", ("{}", decision_id)),
                    ("DELETE FROM decisions WHERE id=?", (decision_id,)),
                    ("UPDATE tasks SET kind=? WHERE id=?", ("writer", task.id)),
                    ("UPDATE artifacts SET kind=? WHERE id=?", ("report", artifact.id)),
                    ("DELETE FROM artifacts WHERE id=?", (artifact.id,)),
                    ("UPDATE verifications SET verdict=? WHERE id=?", ("failed", verification.id)),
                    ("DELETE FROM verifications WHERE id=?", (verification.id,)),
                ):
                    with self.assertRaises(sqlite3.IntegrityError):
                        store.connection.execute(statement, args)
