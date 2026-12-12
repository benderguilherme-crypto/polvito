"""Surveillance continue d'une PR (/watch) : arrêts, échéance, reprise sans doublon, contrat.

Horloge injectée (aucune attente réelle), barrière pour la concurrence. Les cas de
session passent par la vraie boucle de session et le faux GitHub de
`test_session_forge` ; ils vérifient l'état persisté et les runs réellement lancés.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import potato
import pr_watch
import session_watch
from github_forge import ForgeError, classify
from test_session_forge import ForgeFixture, run as check_run

SHA, OTHER = "a" * 40, "b" * 40


class Clock:
    def __init__(self):
        self.now = datetime(2026, 10, 13, 12, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += timedelta(seconds=seconds)


class WatchForge:
    """PR en mémoire ; ``script`` donne l'état CI de chaque lecture successive."""

    def __init__(self, script=("pending",)):
        self.pull = {"number": 7, "url": "https://github.com/acme/demo/pull/7", "state": "open",
                     "merged": False, "head_ref": "feat", "head_sha": SHA, "base_ref": "main",
                     "base_sha": "c" * 40, "merge_commit_sha": None, "head_repo": "acme/demo"}
        self.branch = SHA
        self.script, self.reads, self.errors = list(script), 0, 0
        self.gate = None

    def fetch(self, context):
        if self.gate is not None:
            self.gate()
        if self.errors:
            self.errors -= 1
            raise ForgeError("HTTP 502", 502)
        return dict(self.pull)

    def branch_head(self, repo, ref):
        return self.branch

    def comments_checks(self, context):
        state = self.script[min(self.reads, len(self.script) - 1)]
        self.reads += 1
        conclusion = {"pending": None, "success": "success", "failure": "failure",
                      "cancelled": "cancelled"}[state]
        runs = [{"id": 1, "name": "tests", "status": "completed" if conclusion else "queued",
                 "conclusion": conclusion, "app": {"slug": "github-actions"}}]
        ci_state, items = classify(runs, [], True)
        return {"sha": context["head_sha"], "state": ci_state, "items": items}


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.database = Path(self.temp.name) / "runtime.db"
        self.clock = Clock()

    def tearDown(self):
        self.temp.cleanup()

    def contract(self, forge, **options):
        return pr_watch.plan_watch(forge, workspace=Path(self.temp.name), repo="acme/demo",
                                   number=7, **options)

    def watch(self, forge, **options):
        watch, created = pr_watch.create(self.database, self.contract(forge, **options),
                                         clock=self.clock)
        self.assertTrue(created)
        return watch

    def run_watch(self, forge, watch, **options):
        return pr_watch.run(self.database, watch["id"], forge, clock=self.clock,
                            sleep=self.clock.sleep, **options)

    def test_green_stop_after_pending_reads_with_events_recorded_once(self):
        forge = WatchForge(["pending", "pending", "success"])
        watch = self.watch(forge)
        self.assertEqual(self.run_watch(forge, watch), "green")
        stored = pr_watch.get(self.database, watch["id"])
        self.assertEqual((stored["state"], stored["polls"]), ("stopped", 3))
        kinds = [item["kind"] for item in pr_watch.events(self.database, watch["id"])]
        self.assertEqual(kinds, ["created", "observed", "observed", "stopped"])
        self.assertEqual(self.clock.now - datetime(2026, 10, 13, 12, tzinfo=timezone.utc),
                         timedelta(seconds=120))

    def test_each_terminal_condition_stops_with_its_reason(self):
        cases = {"red": lambda f: f.script.__setitem__(0, "failure"),
                 "ci_cancelled": lambda f: f.script.__setitem__(0, "cancelled"),
                 "merged": lambda f: f.pull.update(merged=True, state="closed"),
                 "closed": lambda f: f.pull.update(state="closed"),
                 # L'objet PR de GitHub est en retard : la branche fait foi.
                 "new_commit": lambda f: setattr(f, "branch", OTHER)}
        for reason, mutate in cases.items():
            with self.subTest(reason=reason):
                forge = WatchForge()
                watch, _ = pr_watch.create(self.database, {**self.contract(forge),
                                                           "head_sha": SHA}, clock=self.clock)
                mutate(forge)
                self.assertEqual(self.run_watch(forge, watch), reason)
                pr_watch.stop(self.database, watch["id"], "cancelled")  # libère l'index

    def test_deadline_from_the_injected_clock_bounds_the_loop(self):
        forge = WatchForge(["pending"])
        watch = self.watch(forge, duration=timedelta(minutes=5), interval=60)
        self.assertEqual(self.run_watch(forge, watch), "deadline")
        self.assertEqual(pr_watch.get(self.database, watch["id"])["polls"], 5)

    def test_cancellation_is_seen_at_the_next_read_and_nothing_else_runs(self):
        forge = WatchForge(["pending"])
        watch = self.watch(forge)

        def cancel_while_sleeping(seconds):
            self.clock.sleep(seconds)
            pr_watch.stop(self.database, watch["id"], "cancelled", clock=self.clock)
        self.assertEqual(pr_watch.run(self.database, watch["id"], forge, clock=self.clock,
                                      sleep=cancel_while_sleeping), "cancelled")
        self.assertEqual(forge.reads, 1)

    def test_github_errors_stop_only_after_repeated_failures(self):
        forge = WatchForge(["success"])
        watch = self.watch(forge)
        forge.errors = 2
        self.assertEqual(self.run_watch(forge, watch), "green")  # deux erreurs puis lecture
        forge = WatchForge(["pending"])
        forge.errors = 99
        forge.pull["head_ref"] = "other"
        watch, _ = pr_watch.create(self.database, {**self.contract(WatchForge()),
                                                   "number": 8}, clock=self.clock)
        self.assertEqual(self.run_watch(forge, watch), "unavailable")
        self.assertEqual(pr_watch.get(self.database, watch["id"])["errors"],
                         pr_watch.MAX_ERRORS)

    def test_same_pr_and_commit_never_get_two_active_watches(self):
        forge = WatchForge()
        first = self.watch(forge)
        again, created = pr_watch.create(self.database, self.contract(forge), clock=self.clock)
        self.assertFalse(created)
        self.assertEqual(again["id"], first["id"])
        self.assertEqual(len(pr_watch.listing(self.database)), 1)
        # Un autre contrat (droit de corriger, durée, dossier) n'hérite jamais de celui-ci.
        other = {**self.contract(forge), "fix_budget": 6, "workspace": "/ailleurs",
                 "duration_seconds": 86400}
        with self.assertRaises(pr_watch.WatchRefused):
            pr_watch.create(self.database, other, clock=self.clock)
        self.assertEqual(len(pr_watch.listing(self.database)), 1)

    def test_a_second_runner_never_reads_while_the_first_holds_the_lease(self):
        forge = WatchForge(["pending", "success"])
        watch = self.watch(forge)
        inside, release = threading.Event(), threading.Event()

        def hold():
            inside.set()
            release.wait(5)
        forge.gate = hold
        results = {}
        first = threading.Thread(target=lambda: results.setdefault(
            "first", self.run_watch(forge, watch, owner="first")))
        first.start()
        self.assertTrue(inside.wait(5))
        forge.gate = None
        results["second"] = self.run_watch(forge, watch, owner="second")
        reads_by_second = forge.reads
        release.set()
        first.join(5)
        self.assertIsNone(results["second"])  # bail tenu : rien lu, rien fait
        self.assertEqual(reads_by_second, 0)
        self.assertEqual(results["first"], "green")

    def test_crashed_runner_lease_expires_and_resume_adds_no_duplicate_event(self):
        forge = WatchForge(["pending", "pending", "success"])
        watch = self.watch(forge)
        self.assertIsNone(self.run_watch(forge, watch, owner="dead", max_polls=1))
        pr_watch.acquire(self.database, watch["id"], "dead", clock=self.clock, seconds=240)
        self.assertIsNone(self.run_watch(forge, watch, owner="new"))  # bail encore valide
        self.clock.sleep(241)  # l'exécutant mort ne renouvelle plus : bail expiré
        self.assertEqual(self.run_watch(forge, watch, owner="new"), "green")
        kinds = [item["kind"] for item in pr_watch.events(self.database, watch["id"])]
        self.assertEqual(kinds.count("observed"), 2)  # « en attente » une seule fois
        self.assertEqual(kinds.count("stopped"), 1)

    def test_contract_refusals_happen_before_anything_is_stored(self):
        forge = WatchForge()
        with self.assertRaises(pr_watch.WatchRefused):
            self.contract(forge, fix_budget=5, published_number=3)  # pas la PR publiée
        forge.branch = OTHER
        with self.assertRaises(pr_watch.WatchRefused):
            self.contract(forge)  # PR en mouvement
        forge.branch = SHA
        forge.pull["state"] = "closed"
        with self.assertRaises(pr_watch.WatchRefused):
            self.contract(forge)
        with self.assertRaises(pr_watch.WatchRefused):
            pr_watch.parse_duration("48h")
        self.assertEqual(pr_watch.listing(self.database), [])

    def test_contract_lists_observe_only_unless_a_fix_budget_is_granted(self):
        forge = WatchForge()
        text = "\n".join(pr_watch.describe(self.contract(forge)))
        self.assertIn("actions autorisées : observer", text)
        self.assertNotIn("corriger UN échec", text)
        self.assertIn("jamais : publier, fusionner", text)
        granted = self.contract(forge, fix_budget=4, published_number=7)
        self.assertEqual(granted["actions"], ["observer", "corriger"])
        self.assertIn("budget 4", "\n".join(pr_watch.describe(granted)))


class SessionWatchTests(ForgeFixture):
    def setUp(self):
        super().setUp()
        self.published()
        self.spawned = []
        self.clock = Clock()
        patches = [mock.patch.object(session_watch.WatchFlow, "watch_spawner",
                                     staticmethod(lambda root, wid: self.spawned.append(wid))),
                   mock.patch.object(session_watch.WatchFlow, "watch_clock",
                                     staticmethod(self.clock)),
                   mock.patch.object(session_watch.WatchFlow, "watch_sleep",
                                     staticmethod(self.clock.sleep))]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.database = self.root / "runtime.db"

    def test_no_means_nothing_stored_and_yes_starts_one_background_runner(self):
        text = self.say("/watch 7", "non")
        self.assertIn(f"commit épinglé : {self.delivery[:12]}", text)
        self.assertIn("actions autorisées : observer", text)
        self.assertEqual(pr_watch.listing(self.database), [])
        self.say("/watch 7", "oui")
        watches = pr_watch.listing(self.database)
        self.assertEqual(self.spawned, [watches[0]["id"]])
        self.assertIn("déjà surveillée", self.say("/watch 7", "oui"))
        self.assertEqual(len(pr_watch.listing(self.database)), 1)
        self.assertEqual(self.spawned, [watches[0]["id"]] * 2)  # même surveillance relancée
        self.assertIn("annulée", self.say(f"/watch stop {watches[0]['id'][:8]}"))

    def test_observe_only_contract_never_launches_a_fix_on_red(self):
        self.forge.checks[self.delivery] = [check_run(self.delivery, "failure")]
        text = self.say("/watch 7 --ici", "oui")
        self.assertIn("vérifications en échec", text)
        self.assertIn("non autorisée par ce contrat", text)
        self.assertEqual(self.launched, [])
        watch = pr_watch.listing(self.database)[0]
        self.assertIn("n'autorise pas de correction", self.say(f"/watch corriger {watch['id'][:8]}"))
        self.assertEqual(self.launched, [])

    def test_granted_fix_budget_goes_through_fix_ci_once(self):
        self.forge.checks[self.delivery] = [check_run(self.delivery, "failure")]
        with mock.patch.object(potato, "load_project_verification", return_value={}):
            self.say("/watch 7 --fix-ci 4 --ici", "oui")
        self.assertEqual([(item["methodology"], item["budget"]) for item in self.launched],
                         [("bug-fix", 4)])
        watch = pr_watch.listing(self.database)[0]
        self.assertIn("fix_launched", [e["kind"] for e in pr_watch.events(self.database,
                                                                        watch["id"])])
        self.assertIn("déjà été lancée", self.say(f"/watch corriger {watch['id'][:8]}"))
        self.assertEqual(len(self.launched), 1)

    def test_fix_budget_for_a_pr_not_published_here_is_refused_before_effect(self):
        self.forge.pulls.append({**self.forge.pulls[0], "number": 8, "head_ref": "main"})
        self.assertIn("n'est pas la PR publiée", self.say("/watch 8 --fix-ci 4"))
        self.assertEqual(pr_watch.listing(self.database), [])

    def test_new_commit_after_the_contract_makes_it_stale(self):
        from session_commit_fixtures import git

        def push_then_yes():
            other = git(self.repo, "commit-tree", f"{self.delivery}^{{tree}}", "-p",
                        self.delivery, "-m", "hors potato")
            git(self.repo, "push", "-q", "origin", f"{other}:refs/heads/master")
            return "oui"
        self.assertIn("périmée", self.say("/watch 7", push_then_yes))
        self.assertEqual(pr_watch.listing(self.database), [])
        self.assertEqual(self.spawned, [])

    def test_stopped_watch_is_reported_once_at_reopening(self):
        self.forge.checks[self.delivery] = [check_run(self.delivery, "success")]
        self.say("/watch 7", "oui")
        watch = pr_watch.listing(self.database)[0]
        pr_watch.run(self.database, watch["id"], self.forge, clock=self.clock,
                     sleep=self.clock.sleep)
        first = self.say("/status")
        self.assertIn("vérifications réussies", first)
        self.assertIn("/merge (confirmation à part)", first)
        self.assertNotIn("vérifications réussies", self.say("/status"))


if __name__ == "__main__":
    unittest.main()
