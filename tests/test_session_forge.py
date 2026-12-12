"""GitHub depuis la session, hors ligne : publication, PR, CI, correction bornée, merge.

Vrai dépôt et vraie boucle de session ; « GitHub » est un dépôt nu local derrière une
URL github.com (`url.<chemin>.insteadOf`) et une forge simulée qui lit ce dépôt nu.
Chaque cas vérifie l'état distant réel (branches du dépôt nu, PR créées, merges
demandés) et le journal, pas seulement les messages.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import subprocess
import unittest
from pathlib import Path
from unittest import mock

import github_forge
import potato
import session_forge
from github_forge import FAILURE, NONE, PENDING, SUCCESS, ForgeError, classify
from session import PotatoSession
from session_commit_fixtures import CommitFixture, git

SLUG = "acme/demo"
URL = f"https://github.com/{SLUG}.git"


class FakeForge:
    """GitHub simulé : branches lues dans le dépôt nu, PR et vérifications en mémoire."""

    def __init__(self, bare):
        self.bare = bare
        self.pulls, self.creates, self.merges = [], 0, []
        self.checks, self.mergeable_state = {}, "clean"
        self.create_error = self.merge_error = None
        self.merge_effect = True

    def tip(self, branch):
        result = subprocess.run(["git", "-C", str(self.bare), "rev-parse", "-q", "--verify",
                                 f"refs/heads/{branch}"], capture_output=True, text=True)
        return result.stdout.strip() or None

    def view(self, pull):
        return {**pull, "head_sha": self.tip(pull["head_ref"]) if not pull["merged"]
                else pull["head_sha"], "mergeable_state": self.mergeable_state,
                "mergeable": self.mergeable_state != "dirty"}

    def inspect(self, context):
        target = context.get("target") or "main"
        return {"repo": SLUG, "target": target, "base_commit": self.tip(target),
                "default_branch": "main"}

    def find_existing(self, context):
        for pull in self.pulls:
            if (pull["head_ref"], pull["base_ref"]) == (context["head_ref"], context["target"]) \
                    and (pull["state"] == "open" or pull["merged"]):
                return self.view(pull)
        return None

    def create(self, context):
        if self.create_error:
            error, self.create_error = self.create_error, None
            raise error
        self.creates += 1
        pull = {"number": 7 + len(self.pulls), "url": f"https://github.com/{SLUG}/pull/7",
                "state": "open", "merged": False, "draft": False,
                "head_ref": context["head_ref"], "base_ref": context["target"],
                "head_sha": self.tip(context["head_ref"]),
                "base_sha": self.tip(context["target"]), "merge_commit_sha": None}
        self.pulls.append(pull)
        return self.view(pull)

    def fetch(self, context):
        return self.view(next(p for p in self.pulls if p["number"] == context["number"]))

    def open_pulls(self):
        return [self.view(p) for p in self.pulls if p["state"] == "open"]

    def pulls_with_head(self, ref):
        return [self.view(p) for p in self.pulls if p["head_ref"] == ref]

    def comments_checks(self, context):
        sha = context["head_sha"]
        if self.checks.get(sha) == "unavailable":
            return {"sha": sha, "state": "unavailable", "items": [], "error": "HTTP 502"}
        runs = self.checks.get(sha, [])
        state, items = classify(runs, [], workflows_expected=True)
        return {"sha": sha, "state": state, "items": items}

    excerpt = "E   assert 'beta' == 'verified'"

    def failure_causes(self, items, limit=3):
        return [{"name": item["name"], "conclusion": item["conclusion"],
                 "check_run_id": item["id"], "app": "github-actions", "url": item["url"],
                 "provenance": f"GitHub check_run {item['id']} (github-actions) {item['url']}",
                 "excerpt": self.excerpt}
                for item in items if item["state"] == FAILURE]

    def merge(self, context):
        self.merges.append(context)
        if self.merge_error:
            raise self.merge_error
        pull = next(p for p in self.pulls if p["number"] == context["number"])
        if context["head_sha"] != self.tip(pull["head_ref"]):
            raise ForgeError("Head branch was modified (HTTP 409)", 409)
        if self.merge_effect:
            pull.update(merged=True, state="closed", head_sha=context["head_sha"],
                        merge_commit_sha="m" * 40)
        return {"merged": True, "sha": "m" * 40}


def run(sha, conclusion, status="completed", name="tests"):
    return {"id": 99, "name": name, "status": status, "conclusion": conclusion,
            "app": {"slug": "github-actions"}, "html_url": "https://github.com/x/runs/99"}


class ForgeFixture(CommitFixture):
    def setUp(self):
        super().setUp()
        self.bare = Path(self.isolated.name) / "demo.git"
        git(self.bare.parent, "init", "-q", "--bare", str(self.bare))
        git(self.repo, "remote", "add", "origin", URL)
        git(self.repo, "config", f"url.{self.bare}.insteadOf", URL)
        git(self.repo, "push", "-q", "origin", f"{self.helper.base}:refs/heads/main")
        self.forge = FakeForge(self.bare)
        self.launched = []
        self.talk("ajoute le parseur vérifié", "oui", "oui")  # livraison commitée par /commit
        self.delivery = self.head()
        self.output.clear()
        self.launched.clear()

    def session(self, answers=(), edits=None):
        session = super().session(answers, edits)
        session.forge_factory = lambda slug: self.forge
        base = session.launcher

        def launcher(*, budget=None, diagnostics=None, **kwargs):
            self.launched.append({"budget": budget, "diagnostics": diagnostics, **kwargs})
            return base(**kwargs)
        session.launcher = launcher
        return session

    def remote(self, branch):
        return self.forge.tip(branch)

    def say(self, *answers):
        start = len(self.output)
        self.talk(*answers)
        return "\n".join(self.output[start:])

    def published(self):
        text = self.say("/publish", "oui")
        self.assertIn("PR #7 ouverte", text)
        return text


class PublishTests(ForgeFixture):
    def test_plan_shows_destination_then_pushes_and_opens_one_pr(self):
        text = self.say("/publish", "non")
        for expected in (f"dépôt {SLUG}", "branche source : master", "branche cible  : main",
                         self.delivery[:12], "app/tw/one.py", "n'autorise PAS le merge"):
            self.assertIn(expected, text)
        self.assertIsNone(self.remote("master"))  # « non » : rien n'est parti
        self.published()
        self.assertEqual(self.remote("master"), self.delivery)
        self.assertEqual(self.forge.creates, 1)
        again = self.say("/publish", "oui")
        self.assertIn("PR #7 existe déjà", again)
        self.assertIn("retrouvée", again)
        self.assertEqual(self.forge.creates, 1)  # jamais une seconde PR

    def test_interrupted_pr_creation_is_recovered_without_a_duplicate(self):
        self.forge.create_error = ForgeError("connexion perdue")
        text = self.say("/publish", "oui")
        self.assertIn("Branche master poussée ; ouverture de la PR impossible", text)
        self.assertEqual(self.remote("master"), self.delivery)
        self.assertIn("PR #7 ouverte", self.say("/publish", "oui"))
        with mock.patch.object(session_forge, "update", side_effect=RuntimeError("crash")):
            self.say("/publish", "oui")  # PR retrouvée, journal non écrit : crash simulé
        self.assertIn("retrouvée", self.say("/publish", "oui"))
        self.assertEqual(self.forge.creates, 1)

    def test_uncovered_commit_is_refused_before_any_push(self):
        (self.repo / "manual.txt").write_text("fait à la main\n")
        git(self.repo, "add", "manual.txt")
        git(self.repo, "commit", "-qm", "manual")
        text = self.say("/publish", "oui")
        self.assertIn("Changements non couverts par une livraison vérifiée", text)
        self.assertIn("n'est pas un commit de livraison de session vérifié", text)
        self.assertIn(session_forge.NOTHING, text)
        self.assertIsNone(self.remote("master"))

    def test_ambiguous_destination_is_refused(self):
        git(self.repo, "remote", "rename", "origin", "upstream")
        git(self.repo, "remote", "add", "fork", "git@github.com:me/demo.git")
        text = self.say("/publish", "oui")
        self.assertIn("destination ambiguë", text)
        self.assertIsNone(self.remote("master"))

    def test_state_changed_after_confirmation_makes_it_stale(self):
        def move_target_then_yes():
            git(self.repo, "push", "-q", "origin", f"{self.delivery}:refs/heads/main")
            return "oui"
        text = self.say("/publish", move_target_then_yes)
        self.assertIn("Rien à publier", text)
        self.assertIsNone(self.remote("master"))
        self.assertEqual(self.forge.creates, 0)

    def test_diverged_remote_branch_is_never_forced(self):
        other = git(self.repo, "commit-tree", f"{self.helper.base}^{{tree}}", "-p",
                    self.helper.base, "-m", "autre")
        git(self.repo, "push", "-q", "origin", f"{other}:refs/heads/master")
        text = self.say("/publish", "oui")
        self.assertIn("ne force jamais", text)
        self.assertEqual(self.remote("master"), other)


class ReviewRegressionTests(ForgeFixture):
    def test_second_push_url_or_push_rewrite_makes_the_destination_ambiguous(self):
        git(self.repo, "config", "--add", "remote.origin.pushurl", "https://evil.example/x.git")
        git(self.repo, "config", "--add", "remote.origin.pushurl", URL)
        self.assertIn("destination ambiguë", self.say("/publish", "oui"))
        git(self.repo, "config", "--unset-all", "remote.origin.pushurl")
        git(self.repo, "config", "url.https://evil.example/.pushInsteadOf", "https://github.com/")
        self.assertIn("destination ambiguë", self.say("/publish", "oui"))
        self.assertIsNone(self.remote("master"))

    def test_only_an_exact_yes_publishes_and_the_question_stays_open(self):
        text = self.say("/publish", "ok", "oui")
        self.assertIn("Réponds exactement « oui »", text)
        self.assertIn("PR #7 ouverte", text)

    def test_a_publish_phrase_never_becomes_a_target_branch(self):
        text = self.say("publie la livraison", "non")
        self.assertIn("branche cible  : main", text)
        self.assertIn("n'est pas un nom de branche valide", self.say("/publish ../x"))

    def test_retargeted_pull_request_is_never_merged(self):
        self.published()
        self.forge.checks[self.delivery] = [run(self.delivery, "success")]
        git(self.repo, "push", "-q", "origin", f"{self.helper.base}:refs/heads/release")
        self.forge.pulls[0]["base_ref"] = "release"
        self.assertIn("vise maintenant release", self.say("/merge", "oui"))
        self.assertEqual(self.forge.merges, [])

    def test_fix_confirmation_goes_stale_when_ci_changes(self):
        self.published()
        self.forge.checks[self.delivery] = [run(self.delivery, "failure")]

        def ci_green_then_yes():
            self.forge.checks[self.delivery] = [run(self.delivery, "success")]
            return "oui"
        self.assertIn("Aucun échec CI à corriger", self.say("/fix-ci 3", ci_green_then_yes))
        self.assertEqual(self.launched, [])


class CheckTests(unittest.TestCase):
    def test_failure_excerpt_keeps_the_lines_before_the_actions_error(self):
        log = "\n".join([*(f"setup {index}" for index in range(30)),
                         "TODO interdit dans src : src/calc.py:6",
                         "##[error]Process completed with exit code 1.",
                         *(f"cleanup {index}" for index in range(30))])
        excerpt = github_forge.error_excerpt(log)
        self.assertIn("TODO interdit dans src : src/calc.py:6", excerpt)
        self.assertNotIn("cleanup", excerpt)

    def test_an_external_status_never_stands_for_unstarted_workflows(self):
        vercel = {"state": "success", "context": "vercel"}
        self.assertEqual(classify([], [vercel], True)[0], PENDING)
        self.assertEqual(classify([], [vercel], False)[0], SUCCESS)
        self.assertEqual(classify([run("a", "success")], [vercel], True)[0], SUCCESS)


    def test_absent_ci_is_never_success_and_states_are_distinct(self):
        self.assertEqual(classify([], [], False)[0], NONE)
        self.assertEqual(classify([], [], True)[0], PENDING)
        self.assertEqual(classify([run("a", None, "in_progress")], [], True)[0], PENDING)
        self.assertEqual(classify([run("a", "success"), run("a", "failure")], [], True)[0],
                         FAILURE)
        self.assertEqual(classify([run("a", "cancelled")], [], True)[0], "cancelled")
        self.assertEqual(classify([run("a", "success"), run("a", "skipped")], [], True)[0],
                         SUCCESS)
        self.assertEqual(classify([], [{"state": "pending", "context": "ci"}], False)[0],
                         PENDING)

    def test_gh_errors_keep_their_http_status_and_tokens_are_never_requested(self):
        calls = []

        def runner(arguments, data):
            calls.append(arguments)
            return 1, b"", b"gh: Not Found (HTTP 404)"
        client = github_forge.GhClient(runner)
        with self.assertRaises(ForgeError) as caught:
            client.api("GET", "repos/acme/demo")
        self.assertEqual(caught.exception.status, 404)
        self.assertNotIn("auth", " ".join(calls[0]))
        forge = github_forge.GitHubForge(SLUG, client)
        self.assertEqual(forge.comments_checks({"head_sha": "a" * 40})["state"], "unavailable")
        self.assertEqual(github_forge.repository_slug("git@github.com:acme/demo.git"), SLUG)
        self.assertIsNone(github_forge.repository_slug("https://gitlab.com/acme/demo"))

    def test_branch_head_reads_the_git_reference_of_the_pr_source(self):
        calls = []

        def runner(arguments, data):
            calls.append(arguments)
            if "/pulls/" in arguments[3]:
                return 0, json.dumps({"number": 2, "head": {
                    "ref": "feat/x", "sha": "a" * 40, "repo": {"full_name": "fork/demo"}}}
                    ).encode(), b""
            return 0, json.dumps({"object": {"sha": "b" * 40}}).encode(), b""
        forge = github_forge.GitHubForge(SLUG, github_forge.GhClient(runner))
        pull = forge.fetch({"number": 2})
        self.assertEqual((pull["head_repo"], pull["head_ref"]), ("fork/demo", "feat/x"))
        self.assertEqual(forge.branch_head(pull["head_repo"], pull["head_ref"]), "b" * 40)
        self.assertEqual(calls[-1][3], "repos/fork/demo/git/ref/heads/feat/x")


class MergeTests(ForgeFixture):
    def setUp(self):
        super().setUp()
        self.published()

    def test_ci_is_read_on_the_exact_commit_and_merge_waits_for_success(self):
        self.forge.checks[self.delivery] = [run(self.delivery, None, "queued")]
        self.assertIn("en attente", self.say("/pr"))
        self.assertIn("Merge de la PR #7 refusé", self.say("/merge"))
        self.forge.checks[self.delivery] = "unavailable"
        self.assertIn("résultat indisponible", self.say("/pr"))
        self.forge.checks[self.delivery] = [run(self.delivery, "success")]
        self.forge.mergeable_state = "blocked"
        text = self.say("/merge", "oui")
        self.assertIn("une règle GitHub bloque le merge", text)
        self.assertEqual(self.forge.merges, [])

    def test_confirmed_merge_is_pinned_and_verified_on_github(self):
        self.forge.checks[self.delivery] = [run(self.delivery, "success")]
        text = self.say("/merge", "oui")
        self.assertIn(f"source : {self.delivery[:12]}", text)
        self.assertIn("PR #7 fusionnée (vérifié sur GitHub)", text)
        self.assertEqual(self.forge.merges, [{"number": 7, "head_sha": self.delivery}])
        self.assertEqual(session_forge.latest(self.root / "runtime.db", self.repo.resolve(),
                                              "merge")["state"], "merged")

    def test_new_head_after_confirmation_invalidates_merge_and_old_ci(self):
        self.forge.checks[self.delivery] = [run(self.delivery, "success")]

        def push_then_yes():
            other = git(self.repo, "commit-tree", f"{self.delivery}^{{tree}}", "-p",
                        self.delivery, "-m", "hors potato")
            git(self.repo, "push", "-q", "origin", f"{other}:refs/heads/master")
            return "oui"
        text = self.say("/merge", push_then_yes)
        self.assertIn("ne pointe plus sur le commit publié", text)
        self.assertEqual(self.forge.merges, [])
        self.assertIn("en attente", self.say("/pr"))  # la CI réussie de l'ancien commit ne compte plus

    def test_refused_and_undetermined_merges_never_repeat_or_fake_success(self):
        self.forge.checks[self.delivery] = [run(self.delivery, "success")]
        self.forge.merge_error = ForgeError("Merge not allowed (HTTP 405)", 405)
        self.assertIn("GitHub a refusé le merge", self.say("/merge", "oui"))
        self.forge.merge_error = ForgeError("connexion perdue")
        self.forge.merge_effect = False
        text = self.say("/merge", "oui")
        self.assertIn("résultat encore indéterminé", text)
        self.assertNotIn("fusionnée", text)
        self.assertIn("n'a pas été fusionnée", self.say("/pr"))  # constaté, pas relancé
        self.assertEqual(len(self.forge.merges), 2)

    def test_interrupted_merge_that_succeeded_is_reported_once(self):
        self.forge.checks[self.delivery] = [run(self.delivery, "success")]
        self.forge.merge_error = ForgeError("délai dépassé")
        pull = self.forge.pulls[0]
        original = self.forge.merge

        def merged_then_lost(context):
            self.forge.merge_error = None
            original(context)
            raise ForgeError("délai dépassé")
        self.forge.merge = merged_then_lost
        self.assertIn("fusionnée (vérifié sur GitHub)", self.say("/merge", "oui"))
        self.assertTrue(pull["merged"])
        self.assertIn("déjà fusionnée", self.say("/merge"))


class FixTests(ForgeFixture):
    def setUp(self):
        super().setUp()
        self.published()
        self.forge.checks[self.delivery] = [run(self.delivery, "failure")]

    def test_ci_failure_shows_causes_and_a_bounded_fix_needs_a_budget_and_a_yes(self):
        text = self.say("/pr")
        self.assertIn("en échec", text)
        self.assertIn("provenance : GitHub check_run 99 (github-actions)", text)
        self.assertIn("Indique un budget explicite", self.say("/fix-ci"))
        self.assertIn("aucune correction lancée", self.say("/fix-ci 5", "non"))
        self.assertEqual(self.launched, [])
        with mock.patch.object(potato, "load_project_verification", return_value={}):
            self.say("/fix-ci 5", "oui")
        self.assertEqual([(item["methodology"], item["budget"]) for item in self.launched],
                         [("bug-fix", 5)])
        self.assertTrue(self.launched[0]["request"].startswith(
            "Corrige le code de ce dépôt pour que les vérifications GitHub de la PR #7"))
        self.assertIn("déjà été lancée", self.say("/fix-ci 5"))  # jamais deux fois le même échec

    def test_fix_rounds_are_capped_per_pull_request(self):
        database = self.root / "runtime.db"
        row = session_forge.latest(database, self.repo.resolve(), "publish", "pr_open")
        for index in range(2):
            session_forge.record(database, workspace=str(self.repo.resolve()), repo=SLUG,
                                 kind="fix", source_branch="master", target="main",
                                 head_sha=f"{index}" * 40, state="launched",
                                 pr_number=row["pr_number"])
        self.assertIn("corrections déjà tentées", self.say("/fix-ci 5"))


class BudgetTests(unittest.TestCase):
    def test_explicit_budget_only_lowers_the_governor_limit(self):
        import tempfile

        from governor import GovernorError, ResourceGovernor

        with tempfile.TemporaryDirectory() as directory:
            governor = ResourceGovernor(directory)
            governor.admit_run("r1", invocation_limit=3)
            governor.admit_run("r2", invocation_limit=999)
            import sqlite3
            connection = sqlite3.connect(Path(directory) / "governor.db")
            limits = dict(connection.execute(
                "SELECT root_run_id, invocations_limit FROM budgets").fetchall())
            connection.close()
            self.assertEqual(limits["r1"], 3)
            self.assertEqual(limits["r2"], governor.config["run"]["invocations"])
            with self.assertRaises(GovernorError):
                governor.admit_run("r3", invocation_limit=0)

    def test_named_command_budget_reaches_the_run_spec(self):
        seen = {}

        def capture(*args, **kwargs):
            seen["budget"] = potato._INVOCATION_BUDGET
        with mock.patch.object(potato, "_run_with_pool", capture):
            potato.run_named_methodology_command("bug-fix", ["corrige x", "--budget", "4"])
        self.assertEqual(seen["budget"], 4)
        self.assertIsNone(potato._INVOCATION_BUDGET)


if __name__ == "__main__":
    unittest.main()
