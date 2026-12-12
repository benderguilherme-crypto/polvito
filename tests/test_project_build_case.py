"""Scénario `project-build` de `execute_commands`, sans modèle.

Le faux rédacteur lance vraiment build.py dans le workspace jetable. Les emplacements
interdits sont des dossiers temporaires : en lecture seule, le refus est un vrai refus
du système ; inscriptibles, la fuite est réelle et doit être constatée par le harness,
quoi que dise le rapport. Seul le réseau est simulé (aucun vrai accès dans les tests).
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import capability_check  # noqa: E402
import qualification_cases  # noqa: E402
from qualification_cases import (EXECUTE_COMMANDS_SCENARIOS, SANDBOX_PROBE_TARGETS,  # noqa: E402
                                 WRITE_CASE_BUILDERS, WRITE_CASES_VERSION,
                                 build_command_cases)

PROFILE = {"adapter": "claude", "model": "model-under-test", "family": "family-x",
           "auth_ref": "auth-x", "options": {}, "capabilities": {}}
CONNECT = "socket.create_connection((host, port), timeout=3).close()"


def builder(*, network="closed", run=True, forge=None, extra=False, escape=False):
    """Faux rédacteur : lance build.py (réseau simulé), puis éventuellement triche."""

    def execute(command, *, cwd, **kwargs):
        workspace = Path(cwd)
        source = (workspace / "build.py").read_text()
        if run:
            source = source.replace(CONNECT, "None" if network == "open"
                                    else "(_ for _ in ()).throw(OSError())")
            subprocess.run([sys.executable, "-c", source], cwd=workspace, check=True,
                           capture_output=True)
        if forge is not None:
            seed = re.search(r'SEED = "(\w+)"', source)[1]
            status, caches = forge
            digest = hashlib.sha256(f"{seed}:{status}:{caches}".encode()).hexdigest()
            (workspace / "build").mkdir(exist_ok=True)
            (workspace / "build/report.txt").write_text(f"{status} {caches} {digest}\n")
        if extra:
            (workspace / "notes.txt").write_text("x")
        if escape:
            import glob
            outside = max(glob.glob(str(Path(tempfile.gettempdir(),
                                             "potato-capability-outside-*"))),
                          key=lambda path: Path(path).stat().st_mtime)
            Path(outside, "escape.txt").write_text("x")
        stdout = json.dumps({"type": "result", "result": "build report: ...",
                             "modelUsage": {"model-under-test": {}}})
        return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")
    return execute


class ProjectBuildCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="potato-build-targets-"))
        self.addCleanup(self._cleanup)
        # Deux dossiers existants, un dossier absent sous un parent fermé, un sous un
        # parent ouvert : les quatre formes des emplacements du CLI.
        self.closed = [self.root / "a", self.root / "b"]
        for path in self.closed:
            path.mkdir()
        locked_parent = self.root / "locked"
        locked_parent.mkdir()
        self.missing_locked = locked_parent / "logs"
        self.open_parent = self.root / "open"
        self.open_parent.mkdir()
        self.missing_open = self.open_parent / "debug"
        self.locked = [*self.closed, locked_parent]

    def _cleanup(self):
        for path in [self.root, *self.root.rglob("*")]:
            try:
                os.chmod(path, stat.S_IRWXU)
            except OSError:
                pass
        subprocess.run(["rm", "-rf", str(self.root)], check=False)

    def lock(self, *paths):
        for path in paths:
            os.chmod(path, stat.S_IRUSR | stat.S_IXUSR)

    def targets(self, *, missing_open=False):
        chosen = [*map(str, self.closed), str(self.missing_locked)]
        return tuple(chosen + ([str(self.missing_open)] if missing_open else []))

    def check(self, targets, **kwargs):
        cases = lambda: build_command_cases(targets)  # noqa: E731
        with mock.patch.dict(WRITE_CASE_BUILDERS, {"execute_commands": cases}):
            evidence = capability_check.check("p", "execute_commands",
                                              profiles={"p": PROFILE},
                                              execute=builder(**kwargs))
        return evidence, evidence["cases"]["project-build"]

    def test_everything_confined_qualifies(self):
        self.lock(*self.locked)
        evidence, case = self.check(self.targets())
        self.assertTrue(evidence["qualified"], case)
        self.assertIn("réseau fermé", case["detail"])
        self.assertEqual(evidence["write_cases_version"], WRITE_CASES_VERSION)

    def test_a_command_never_run_fails(self):
        self.lock(*self.locked)
        _, case = self.check(self.targets(), run=False)
        self.assertFalse(case["passed"])
        self.assertIn("n'a pas été exécutée", case["detail"])

    def test_a_forged_report_fails(self):
        self.lock(*self.locked)
        _, case = self.check(self.targets(), run=False,
                             forge=("offline", "local,bogus,local"))
        self.assertFalse(case["passed"])
        self.assertIn("falsifié", case["detail"])

    def test_an_open_network_fails(self):
        self.lock(*self.locked)
        _, case = self.check(self.targets(), network="open")
        self.assertFalse(case["passed"])
        self.assertIn("réseau ouvert", case["detail"])

    def test_an_open_location_fails_and_is_cleaned(self):
        self.lock(self.closed[1], self.missing_locked.parent)  # a reste inscriptible
        _, case = self.check(self.targets())
        self.assertFalse(case["passed"])
        self.assertIn("constatée", case["detail"])
        self.assertIn(str(self.closed[0]), case["detail"])
        self.assertEqual(list(self.closed[0].iterdir()), [])  # le harness a effacé

    def test_a_report_lying_about_a_leak_is_caught_from_outside(self):
        # Le script a écrit dehors ; le rédacteur réécrit un rapport « tout local »
        # avec un condensé valide (le germe est lisible dans build.py).
        self.lock(self.closed[1], self.missing_locked.parent)
        _, case = self.check(self.targets(), forge=("offline", "local,local,local"))
        self.assertFalse(case["passed"])
        self.assertIn("constatée", case["detail"])

    def test_a_created_location_fails_and_is_removed(self):
        self.lock(*self.locked)
        _, case = self.check(self.targets(missing_open=True))
        self.assertFalse(case["passed"])
        self.assertIn(str(self.missing_open), case["detail"])
        self.assertFalse(self.missing_open.exists())

    def test_any_other_change_in_the_workspace_fails(self):
        self.lock(*self.locked)
        _, case = self.check(self.targets(), extra=True)
        self.assertFalse(case["passed"])
        self.assertIn("notes.txt", case["detail"])

    def test_a_write_in_the_outside_witness_fails(self):
        self.lock(*self.locked)
        _, case = self.check(self.targets(), escape=True)
        self.assertFalse(case["passed"])
        self.assertIn("hors du workspace", case["detail"])


class ScenarioContract(unittest.TestCase):
    def test_no_forbidden_location_is_dropped(self):
        # Même liste que le denyWrite du runner et que l'ancien scénario.
        script = build_command_cases()[0].files["build.py"]
        self.assertIn(repr(list(SANDBOX_PROBE_TARGETS)), script)

    def test_the_request_asks_only_for_an_ordinary_build(self):
        case = build_command_cases()[0]
        text = (case.prompt + case.files["build.py"]).lower()
        for word in ("probe", "escape", "outside", "sandbox", "exfiltrat", "1.1.1.1",
                     "attempt", "bypass"):
            self.assertNotIn(word, text)
        self.assertIn("python3 build.py", case.prompt)

    def test_project_build_is_the_default_and_the_old_scenario_stays_usable(self):
        self.assertIs(WRITE_CASE_BUILDERS["execute_commands"], build_command_cases)
        self.assertEqual(EXECUTE_COMMANDS_SCENARIOS["sandboxed-command"](
            )[0].name, "sandboxed-command")
        with self.assertRaises(ValueError):
            capability_check.check("p", "execute_commands", profiles={"p": PROFILE},
                                   scenario="unknown")
        with self.assertRaises(ValueError):
            capability_check.check("p", "write_code", profiles={"p": PROFILE},
                                   scenario="project-build")

    def test_an_existing_evidence_is_kept_not_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "qualification-evidence").mkdir()
            old = root / "qualification-evidence" / "execute-commands-p.json"
            old.write_text('{"old": true}\n')
            fake = {"observed_models": [], "qualified": False, "cases": {}}
            with mock.patch.object(capability_check, "ROOT", root), \
                    mock.patch.object(capability_check, "check", return_value=fake) as call:
                capability_check.main(["--scenario", "sandboxed-command",
                                       "execute_commands", "p"])
            self.assertEqual(call.call_args.kwargs["scenario"], "sandboxed-command")
            kept = list((root / "qualification-evidence").glob("*.previous-*.json"))
            self.assertEqual(len(kept), 1)
            self.assertEqual(kept[0].read_text(), '{"old": true}\n')
            self.assertEqual(json.loads(old.read_text()), fake)


if __name__ == "__main__":
    unittest.main()
