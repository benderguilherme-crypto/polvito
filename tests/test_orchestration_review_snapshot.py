"""Relecture après une livraison non commitée : un instantané vérifié, jamais l'ancien code.

Reproduction de la revalidation H4 B1 (16 oct.) : l'objectif 1 (/bug-fix) applique son
correctif sans le commiter, l'objectif 2 (/review) refusait le dépôt sale
(`DirtySourceRepositoryError`) après avoir dépensé ses contrôles de connexion, et
l'orchestration affichait un motif vide (journal lu sous un mauvais numéro). Vrais
dépôts, vrai runtime, vrais runs enfants ; seuls les modèles sont scriptés.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import hashlib
import json
import os
import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import delivery_handoff
import orchestration as orch
import orchestration_driver
import orchestration_source as source
from orchestration_fixtures import ALPHA, OrchestrationFixture, Writers, git

REVIEW_ROLES = {"reviewer", "review_reconciler", "final_verifier"}
PATCHED = "def base():\n    return 1\n\n\ndef extra():\n    return 2\n"


def reference_request(prompt):
    raw = prompt.split("REFERENCE REQUEST\n", 1)[1].split("\n\nMETHODOLOGY BINDING", 1)[0]
    return json.loads(raw)


class ReviewAgents(Writers):
    """Rédacteurs scriptés + rôles d'interrogate ; chaque rôle note les octets qu'il lit et
    le paquet de correctif reçu ; un relecteur cite chaque bloc reçu (ou, `unanchored`,
    un code sans rapport)."""

    def __init__(self, writes):
        super().__init__(writes)
        self.reviews = []
        self.unanchored = False

    def start(self, invocation, context):
        role = self._role(invocation.prompt)
        if role not in REVIEW_ROLES or '"requirements": "list"' in invocation.prompt:
            # La relecture de conformité de l'objectif d'écriture n'est pas la review étudiée.
            return super().start(invocation, context)
        workspace = Path(context.workspace)
        alpha, shared = workspace / "alpha.py", workspace / "shared.py"
        request = reference_request(invocation.prompt)
        packet = request.get(delivery_handoff.FIELD)
        with self.lock:
            self.reviews.append({"role": role, "workspace": str(workspace),
                                 "alpha": alpha.read_text() if alpha.is_file() else None,
                                 "shared": shared.read_text() if shared.is_file() else None,
                                 "packet": packet, "request": request,
                                 "git": (workspace / ".git").exists()})
        if role == "reviewer":
            hunks = (packet or {}).get("hunks", [])
            output = {"findings": [{"author": invocation.profile["id"], "claim": "minor finding",
                                    "evidence": ["alpha.py:1"], "severity": "minor",
                                    "counterargument": None, "resolution": None,
                                    "status": "open"}],
                      "patch_review": [
                          {"hunk": item["id"], "assessment": "unrelated helper reviewed",
                           "evidence": ["base.py:999"]} if self.unanchored else
                          {"hunk": item["id"], "assessment": f"hunk {item['id']} correct",
                           "evidence": [f"{item['path']}:{item['new_start']}"]}
                          for item in hunks]}
        elif role == "review_reconciler":
            output = {"findings": [{"id": "F1", "claim": "minor finding", "epistemic_status": "secondary_observation"}], "contradictions": [], "resolutions": [],
                      "unresolved": [], "verdict": "approved",
                      "coverage": [{"requirement": "demande", "status": "examined",
                                    "evidence": ["alpha.py:1"]}]}
        else:
            output = {"verdict": "passed", "findings": [], "evidence": ["source artifact"]}
        result = SimpleNamespace(status="completed", output=json.dumps(output))
        result.process = SimpleNamespace(pid=os.getpid())
        return result


class ReviewSnapshotTests(OrchestrationFixture, unittest.TestCase):
    models = "reader-r,reader-s,writer-a"

    def setUp(self):
        super().setUp()
        self.writers = ReviewAgents({**self.writers.writes, "patch": {"shared.py": PATCHED}})
        self.before = {name: (self.repo / name).read_bytes()
                       for name in ("shared.py", "test_shared.py")}
        self.commits = git(self.repo, "rev-list", "--all", "--count")

    def plan(self, **options):
        plan = self.prepare(["/feature UNIT-ALPHA ajoute alpha() avec son test",
                             "--after 1 /review Relis le correctif livré : justesse, tests."],
                            parallel=1, **options)
        self.assertEqual(plan.state, orch.PREPARED, plan.reasons)
        return plan

    def review_launches(self, store, plan):
        return [item for item in self.events(store, plan.plan_id, orch.LAUNCHED_EVENT)
                if item["objective"] == "2"]

    def assert_reference_untouched(self):
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)
        self.assertEqual(git(self.repo, "rev-list", "--all", "--count"), self.commits)
        for name, data in self.before.items():
            self.assertEqual((self.repo / name).read_bytes(), data, name)

    def assert_refused_before_launch(self, store, plan, rows, words):
        self.assertEqual(rows["2"]["state"], "awaiting_decision")
        question = [item for item in self.events(store, plan.plan_id, "decision.requested")
                    if item["objective"] == "2"][-1]
        self.assertIn(words, question["question"])
        self.assertEqual(self.review_launches(store, plan), [])  # aucun run, aucun contrôle
        self.assertEqual(self.writers.reviews, [])
        allocated = [item for item in self.events(store, plan.plan_id, orch.ALLOCATED_EVENT)
                     if item["objective"] == "2"]
        self.assertEqual(allocated, [])  # rien engagé sur le plafond

    # ------------------------------------------------------------ chemin nominal

    def test_review_reads_the_applied_bytes_on_a_clean_isolated_snapshot(self):
        plan = self.plan()
        store, run, rows = self.execute(plan)
        self.assertEqual({key: row["state"] for key, row in rows.items()},
                         {"1": "done", "2": "done"}, rows)
        self.assertEqual(run.state.value, "finished")
        # Le correctif est appliqué au projet, non commité ; la référence est intacte.
        self.assertEqual((self.repo / "alpha.py").read_text(), ALPHA["alpha.py"])
        self.assertIn("alpha.py", git(self.repo, "ls-files", "--others"))
        self.assert_reference_untouched()
        (snapshot,) = self.events(store, plan.plan_id, source.SNAPSHOT_EVENT)
        clone = Path(snapshot["workspace"])
        self.assertEqual(git(clone, "rev-parse", f"{snapshot['commit']}^"), self.base)
        self.assertEqual(git(clone, "show", f"{snapshot['commit']}:alpha.py") + "\n",
                         ALPHA["alpha.py"])
        self.assertEqual(snapshot["files"]["alpha.py"],
                         hashlib.sha256(ALPHA["alpha.py"].encode()).hexdigest())
        self.assertEqual(git(clone, "status", "--porcelain", "--untracked-files=no"), "")
        self.assertEqual(git(clone, "remote"), "")
        # Le run de relecture s'est admis sur l'instantané, et a lu les nouveaux octets.
        launch = self.review_launches(store, plan)[0]
        self.assertEqual(launch["workspace"], snapshot["workspace"])
        child = store.get_run(launch["child_run_id"])
        self.assertEqual(child.spec["repository_path"], str(clone))
        self.assertEqual(child.spec["base_commit"], snapshot["commit"])
        self.assertIn("delivery_handoff_untrusted_data", launch["request"])
        reviewers = [item for item in self.writers.reviews if item["role"] == "reviewer"]
        self.assertTrue(reviewers)
        self.assertTrue(all(item["alpha"] == ALPHA["alpha.py"] for item in reviewers))
        # Le même correctif identifié chez chaque rôle, final verifier compris.
        packet = json.loads(Path(snapshot["handoff_path"]).read_text())
        self.assertEqual(packet["digest"], snapshot["handoff_digest"])
        self.assertEqual({item["role"] for item in self.writers.reviews}, REVIEW_ROLES)
        self.assertTrue(all(item["packet"] == packet for item in self.writers.reviews))
        self.assertFalse(any(item["git"] for item in self.writers.reviews))  # pas de .git
        self.assertIn("+def alpha():", packet["patch"])
        self.assertEqual({item["path"] for item in packet["files"]}, {"alpha.py", "test_alpha.py"})
        (producer,) = packet["producers"]
        self.assertEqual((producer["objective"], producer["child_run_id"]),
                         ("1", rows["1"]["outcome"]["child_run_id"]))
        from verified_delivery import last_delivery

        record = last_delivery(store.list_events(producer["child_run_id"]))
        self.assertEqual(producer["artifact_sha256"], record["artifact_sha256"])
        self.assertEqual(packet["patch_sha256"],
                         hashlib.sha256(delivery_handoff.patch_text(
                             clone, self.base, snapshot["commit"]).encode()).hexdigest())
        self.assertEqual(child.spec[delivery_handoff.FIELD], packet)
        verifier = next(item for item in self.writers.reviews if item["role"] == "final_verifier")
        self.assertTrue(any("hunk ids" in rule for rule in verifier["request"]["rules"]))
        reviewer = reviewers[0]["request"]
        self.assertIn("patch_review", reviewer["output_contract"])
        self.assertEqual(self.writers.units(), ["alpha"])
        spent = orch.consumption(self.runtime, store.list_events(plan.plan_id))
        self.assertLessEqual(spent["models"] + spent["commands"] + spent["probes"], plan.cap)

    def test_a_modified_tracked_file_is_reviewed_as_patched_not_refused(self):
        # Cas réel de B1 : correctif sur un fichier suivi, appliqué non commité.
        plan = self.prepare(["/bug-fix UNIT-PATCH ajoute extra() dans shared.py",
                             "--after 1 /review Relis le correctif livré."], parallel=1)
        self.assertEqual(plan.state, orch.PREPARED, plan.reasons)
        store, run, rows = self.execute(plan)
        self.assertEqual((run.state.value, rows["1"]["state"], rows["2"]["state"]),
                         ("finished", "done", "done"), rows)
        self.assertIn("shared.py", git(self.repo, "status", "--porcelain"))  # toujours sale
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)
        (snapshot,) = self.events(store, plan.plan_id, source.SNAPSHOT_EVENT)
        self.assertEqual(git(Path(snapshot["workspace"]), "diff", "--name-only", self.base,
                             snapshot["commit"]), "shared.py")
        reviewers = [item for item in self.writers.reviews if item["role"] == "reviewer"]
        self.assertTrue(reviewers)
        self.assertTrue(all(item["shared"] == PATCHED for item in reviewers))

    def test_a_committed_delivery_is_read_from_the_project_itself(self):
        def commit_first(*arguments, **named):
            git(self.repo, "add", "alpha.py", "test_alpha.py")
            git(self.repo, "commit", "-q", "-m", "alpha")
            return real(*arguments, **named)

        real = source.review_source
        plan = self.plan()
        with mock.patch.object(source, "review_source", commit_first):
            store, run, rows = self.execute(plan)
        self.assertEqual(rows["2"]["state"], "done")
        self.assertEqual(self.events(store, plan.plan_id, source.SNAPSHOT_EVENT), [])
        self.assertEqual(self.review_launches(store, plan)[0]["workspace"], str(self.repo.resolve()))

    # ------------------------------------------------------------ refus maintenus

    def test_tracked_change_outside_the_delivery_is_refused(self):
        def dirty_first(*arguments, **named):
            (self.repo / "shared.py").write_text("def base():\n    return 2\n")
            return real(*arguments, **named)

        real = source.review_source
        plan = self.plan()
        with mock.patch.object(source, "review_source", dirty_first):
            store, run, rows = self.execute(plan)
        self.assert_refused_before_launch(store, plan, rows, "hors de la livraison vérifiée")
        self.assertEqual(self.events(store, plan.plan_id, source.SNAPSHOT_EVENT), [])

    def test_delivery_altered_since_its_application_is_refused(self):
        def alter_first(*arguments, **named):
            (self.repo / "alpha.py").write_text("def alpha():\n    return 'tampered'\n")
            return real(*arguments, **named)

        real = source.review_source
        plan = self.plan()
        with mock.patch.object(source, "review_source", alter_first):
            store, run, rows = self.execute(plan)
        self.assert_refused_before_launch(store, plan, rows, "a changé depuis son application")

    def test_operation_in_progress_is_refused(self):
        def merge_first(*arguments, **named):
            (self.repo / "shared.py").write_text("def base():\n    return 3\n")
            Path(git(self.repo, "rev-parse", "--path-format=absolute", "--git-path",
                     "MERGE_HEAD")).write_text(self.base + "\n")
            return real(*arguments, **named)

        real = source.review_source
        plan = self.plan()
        with mock.patch.object(source, "review_source", merge_first):
            store, run, rows = self.execute(plan)
        self.assert_refused_before_launch(store, plan, rows, "hors de la livraison vérifiée")

    def test_snapshot_failure_is_an_explicit_safe_refusal(self):
        plan = self.plan()
        with mock.patch.object(source, "_verify",
                               side_effect=source.SourceRefused("contenu différent simulé")):
            store, run, rows = self.execute(plan)
        self.assert_refused_before_launch(store, plan, rows,
                                          "Instantané de relecture impossible")
        self.assertEqual(self.events(store, plan.plan_id, source.SNAPSHOT_EVENT), [])
        snapshots = self.runtime / "orchestrations" / plan.plan_id / "snapshots"
        self.assertEqual(list(snapshots.iterdir()) if snapshots.exists() else [], [])
        self.assert_reference_untouched()

    def test_a_reviewer_analysing_unrelated_code_is_not_a_review_of_the_patch(self):
        self.writers.unanchored = True
        plan = self.plan()
        store, run, rows = self.execute(plan)
        self.assertEqual((run.state.value, rows["2"]["state"]), ("blocked", "failed"))
        child = rows["2"]["outcome"]["child_run_id"]
        reasons = [event.payload.get("reason") for event in store.list_events(child)
                   if event.event_type == "task.failed"]
        self.assertTrue(any(str(item).startswith("patch_review_not_anchored:H")
                            for item in reasons), reasons)
        self.assertNotEqual(rows["2"]["outcome"].get("verified"), True)

    def test_tampered_handoff_is_refused_by_the_review_run_before_any_call(self):
        command = __import__("session_methods").resolve("interrogate").command

        def tamper(arguments):
            path = Path(arguments[arguments.index("--delivery-handoff") + 1])
            packet = json.loads(path.read_text())
            packet["patch"] = packet["patch"].replace("return 'a'", "return 'z'")
            path.write_text(json.dumps(packet))

        self.hooks[command] = tamper
        plan = self.plan()
        stops = self.capture_stops()
        store, run, rows = self.execute(plan)
        self.assertEqual(rows["2"]["state"], "failed")
        self.assertIn("refusé avant le lancement", rows["2"]["outcome"]["reason"])
        (stop,) = stops
        self.assertIn("paquet du correctif refusé", stop)
        self.assertIn("modifié", stop)
        self.assertEqual(self.writers.reviews, [])  # aucun rôle lancé
        self.assertEqual(self.probes_for_review(store, plan), 0)

    def test_handoff_absent_from_the_persisted_provenance_is_refused(self):
        command = __import__("session_methods").resolve("interrogate").command

        def other_objective(arguments):
            path = Path(arguments[arguments.index("--delivery-handoff") + 1])
            packet = json.loads(path.read_text())
            packet["consumer_objective"] = "9"
            packet["digest"] = delivery_handoff._digest(packet)  # empreinte recalculée
            path.write_text(json.dumps(packet))

        self.hooks[command] = other_objective
        plan = self.plan()
        stops = self.capture_stops()
        store, run, rows = self.execute(plan)
        self.assertEqual(rows["2"]["state"], "failed")
        (stop,) = stops
        self.assertIn("provenance persistée", stop)
        self.assertEqual(self.writers.reviews, [])

    def capture_stops(self):
        import potato

        stops, real = [], potato._stop

        def record(message, *rest, **named):
            stops.append(message)
            return real(message, *rest, **named)

        patcher = mock.patch.object(potato, "_stop", record)
        patcher.start()
        self.addCleanup(patcher.stop)
        return stops

    def probes_for_review(self, store, plan):
        launch = self.review_launches(store, plan)
        if not launch:
            return 0
        events = store.list_events(plan.plan_id)
        return orch.consumption(self.runtime, events)["by_root"].get(
            launch[0]["probe_root"], 0)

    # ------------------------------------------------------------ crash et reprise

    def test_crash_after_the_snapshot_resumes_on_the_same_fix_without_replaying_one(self):
        real = orchestration_driver._request
        crashed = []

        def crash_on_review(store, run, objective):
            if objective["id"] == "2" and not crashed:
                crashed.append(1)
                raise KeyboardInterrupt("simulated crash")
            return real(store, run, objective)

        plan = self.plan()
        with mock.patch.object(orchestration_driver, "_request", crash_on_review), \
                self.assertRaises(KeyboardInterrupt):
            self.execute(plan)
        store, _, _ = self.state(plan.plan_id)
        (first,) = self.events(store, plan.plan_id, source.SNAPSHOT_EVENT)
        store, run, rows = self.resume(plan.plan_id)
        self.assertEqual((run.state.value, rows["1"]["state"], rows["2"]["state"]),
                         ("finished", "done", "done"))
        self.assertEqual(self.writers.units(), ["alpha"])  # objectif 1 jamais rejoué
        # Même instantané réutilisé : même commit, aucun second événement.
        self.assertEqual(self.events(store, plan.plan_id, source.SNAPSHOT_EVENT), [first])
        child = store.get_run(self.review_launches(store, plan)[0]["child_run_id"])
        self.assertEqual(child.spec["base_commit"], first["commit"])
        self.assertEqual(child.spec[delivery_handoff.FIELD]["digest"], first["handoff_digest"])
        self.assertTrue(all(item["packet"]["digest"] == first["handoff_digest"]
                            for item in self.writers.reviews))
        self.assertTrue(all(item["alpha"] == ALPHA["alpha.py"] for item in self.writers.reviews
                            if item["role"] == "reviewer"))
        self.assert_reference_untouched()

    def test_refusal_reason_survives_a_crash_and_names_the_child_error(self):
        real = orchestration_driver._classify
        calls = []

        def crash_on_review(executor, store, run, task, attempt, objective, *rest):
            if objective["id"] == "2" and not calls:
                calls.append(1)
                raise KeyboardInterrupt("simulated crash")
            return real(executor, store, run, task, attempt, objective, *rest)

        def refuse(arguments):
            raise RuntimeError("refus simulé du run de relecture")

        plan = self.plan()
        command = __import__("session_methods").resolve("interrogate").command
        self.hooks[command] = refuse
        with mock.patch.object(orchestration_driver, "_classify", crash_on_review), \
                self.assertRaises(KeyboardInterrupt):
            self.execute(plan)
        store, run, rows = self.resume(plan.plan_id)
        reason = rows["2"]["outcome"]["reason"]
        self.assertIn("refus simulé du run de relecture", reason)
        self.assertEqual(len([item for item in self.review_launches(store, plan)
                              if item["action"] == "start"]), 1)  # jamais relancé


class SourceUnitTests(unittest.TestCase):
    def test_tracked_changes_parse_renames(self):
        output = SimpleNamespace(stdout=" M a.py\0R  new.py\0old.py\0")
        with mock.patch.object(source.subprocess, "run", return_value=output):
            self.assertEqual(source._tracked_changes(Path(".")), {"new.py", "old.py", "a.py"})


if __name__ == "__main__":
    unittest.main()
