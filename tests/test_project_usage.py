"""Scénarios d'usage (`/setup --usage`) : enregistré ≠ vérifié, exécution confinée réelle,
doctor en lecture, preuve conservée après nettoyage, refus sur empreinte périmée."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import sqlite3
import sys
import unittest
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import project_usage as usage_mod  # noqa: E402
import project_usage_run as usage_run  # noqa: E402
import usage_command  # noqa: E402
from tests.test_project_setup import SetupFixture, git  # noqa: E402

TODO = """import json, sys
from pathlib import Path
DATA = Path("tasks.json")
def load():
    return json.loads(DATA.read_text()) if DATA.exists() else []
argv = sys.argv[1:]
if argv[:1] == ["--version"]:
    print("todo 1.0")
elif argv[:1] == ["add"]:
    tasks = load(); tasks.append(" ".join(argv[1:])); DATA.write_text(json.dumps(tasks))
    print("added")
elif argv[:1] == ["list"]:
    for i, t in enumerate(load(), 1): print(f"{i}. {t}")
elif argv[:1] == ["touch"]:
    Path("doctor.log").write_text("x"); print("todo 1.0")
"""


def scenario(doctor=("python3", "todo.py", "--version"), surface="cli", end=None):
    return {"version": usage_mod.USAGE_VERSION, "surface": surface,
            "doctor": {"command": list(doctor), "output_contains": "todo 1.0"},
            "features": [{"id": "add-task", "title": "Ajouter", "reach": "todo.py add <t>",
                          "drive": [{"command": ["python3", "todo.py", "add", "pain"]},
                                    {"command": ["python3", "todo.py", "list"]}],
                          "end_state": end or {"output_contains": "1. pain",
                                               "files": {"tasks.json": "pain"}}}]}


class UsageFixture(SetupFixture):
    def project(self, data=None):
        return self.commit({"todo.py": TODO,
                            usage_mod.USAGE_PATH: json.dumps(data or scenario())})

    def show(self, features=()):
        return usage_command.show(self.repo, self.root, features)

    def states(self):
        read = usage_mod.read_usage(self.repo)
        head = git(self.repo, "rev-parse", "HEAD")
        return usage_mod.feature_states(read, usage_run.load_records(self.root, str(self.repo)),
                                        str(self.repo), head)


class ParseTests(unittest.TestCase):
    def test_shell_operators_and_escaping_paths_are_refused(self):
        bad = scenario()
        bad["features"][0]["drive"][0]["command"] = ["python3", "todo.py", "&&", "rm"]
        with self.assertRaises(usage_mod.UsageError):
            usage_mod.parse_usage(json.dumps(bad).encode())
        bad = scenario(end={"files": {"../outside": "x"}})
        with self.assertRaises(usage_mod.UsageError):
            usage_mod.parse_usage(json.dumps(bad).encode())

    def test_end_state_and_doctor_are_mandatory(self):
        bad = scenario()
        del bad["features"][0]["end_state"]
        with self.assertRaises(usage_mod.UsageError):
            usage_mod.parse_usage(json.dumps(bad).encode())
        bad = scenario()
        del bad["doctor"]
        with self.assertRaises(usage_mod.UsageError):
            usage_mod.parse_usage(json.dumps(bad).encode())


class ExecutionTests(UsageFixture):
    def test_registered_is_not_verified_until_a_real_confined_run_passes(self):
        head = self.project()
        self.assertEqual([item["state"] for item in self.states()], ["registered"])
        shown = self.show()
        self.assertIn("non vérifié", "\n".join(shown.lines))
        result = usage_command.confirm(self.repo, self.root, shown.signature)
        record = result["record"]
        self.assertEqual(record["status"], "passed", record)
        self.assertEqual(record["head"], head)
        self.assertEqual(record["features"], {"add-task": "passed"})
        # Les commandes réelles ont produit l'effet de bord dans la copie, pas dans le dépôt.
        self.assertIn("pain", record["end_states"]["add-task"]["checks"][1]["observed"])
        self.assertFalse((self.repo / "tasks.json").exists())
        # La preuve survit au nettoyage ; la copie, elle, a disparu.
        evidence = Path(record["evidence_dir"]) / "evidence.json"
        self.assertTrue(evidence.is_file())
        self.assertEqual(list((self.root / "setup-snapshots" / "readonly").glob("*")), [])
        # Une réservation du governor par commande (doctor + 2 pilotages).
        with closing(sqlite3.connect(self.root / "governor.db")) as connection:
            rows = connection.execute("SELECT state FROM reservations WHERE root_run_id "
                                      "LIKE 'setup-usage:%'").fetchall()
        self.assertEqual(rows, [("committed",)] * 3)
        self.assertEqual([item["state"] for item in self.states()], ["verified"])

    def test_changing_the_scenario_after_verification_makes_it_unverified(self):
        self.project()
        usage_command.confirm(self.repo, self.root, self.show().signature)
        changed = scenario()
        changed["features"][0]["title"] = "Ajouter une tâche"
        (self.repo / usage_mod.USAGE_PATH).write_text(json.dumps(changed))
        self.assertEqual([item["state"] for item in self.states()], ["registered"])

    def test_code_change_makes_it_stale(self):
        self.project()
        usage_command.confirm(self.repo, self.root, self.show().signature)
        self.commit({"todo.py": TODO + "\n# v2\n"})
        self.assertEqual([item["state"] for item in self.states()], ["stale"])

    def test_a_doctor_that_writes_fails_and_blocks_the_drive(self):
        self.project(scenario(doctor=("python3", "todo.py", "touch")))
        record = usage_command.confirm(self.repo, self.root, self.show().signature)["record"]
        self.assertEqual(record["status"], "failed")
        doctor = record["steps"][0]
        self.assertIn("lecture", doctor["reason"])
        self.assertEqual({item["status"] for item in record["steps"][1:]}, {"skipped"})
        self.assertEqual([item["state"] for item in self.states()], ["failed"])

    def test_wrong_end_state_fails(self):
        self.project(scenario(end={"files": {"tasks.json": "beurre"}}))
        record = usage_command.confirm(self.repo, self.root, self.show().signature)["record"]
        self.assertEqual(record["status"], "failed")
        self.assertEqual([item["state"] for item in self.states()], ["failed"])

    def test_stale_signature_runs_nothing(self):
        self.project()
        shown = self.show()
        self.commit({"todo.py": TODO + "\n# changed\n"})
        calls = []
        with self.assertRaises(usage_run.UsageRefused):
            usage_command.confirm(self.repo, self.root, shown.signature,
                                  runner=lambda *a, **k: calls.append(a) or {})
        self.assertEqual(calls, [])

    def test_web_surface_is_never_driven_nor_verified(self):
        self.project(scenario(surface="web"))
        shown = self.show()
        self.assertIsNone(shown.signature)
        self.assertIn("non pilot", "\n".join(shown.lines).lower())
        self.assertEqual([item["state"] for item in self.states()], ["not_driven"])

    def test_cleanup_terminates_only_processes_started_by_the_scenario(self):
        self.project()
        terminated = []

        def runner(command, workspace, **options):
            options["on_started"](424242)
            output = "todo 1.0" if "--version" in command else "1. pain"
            if "add" in command:
                (workspace / "tasks.json").write_text('["pain"]')
            return {"exit_code": 0, "problem": None, "output": output}

        head = git(self.repo, "rev-parse", "HEAD")
        read = usage_mod.read_usage(self.repo)
        record = usage_run.execute(self.root, str(self.repo), head, read, ["add-task"],
                                   runner=runner,
                                   terminate=lambda pids: terminated.extend(pids) or pids)
        self.assertEqual(terminated, [424242, 424242, 424242])
        self.assertEqual(record["status"], "passed")


class SessionUsageTests(UsageFixture):
    def test_session_usage_needs_yes_and_reports_verification(self):
        from tests.test_project_setup import SessionSetupTests

        self.project()
        output = []
        SessionSetupTests.session(self, ["/setup --usage", "non"], output).loop()
        self.assertIn("rien n'a été exécuté", "\n".join(output))
        self.assertEqual(usage_run.load_records(self.root, str(self.repo)), [])
        output = []
        SessionSetupTests.session(self, ["/setup --usage", "oui"], output).loop()
        self.assertIn("VÉRIFIÉ", "\n".join(output))


if __name__ == "__main__":
    unittest.main()
