"""Pile de PR (/stack) : ordre, verdicts liés au patch exact, garde d'ordre de /merge.

Le patch-id est calculé par le vrai git sur un vrai dépôt nu ; /merge passe par la
vraie session et le faux GitHub de `test_session_forge` ; on vérifie qu'aucun merge
n'est envoyé quand l'ordre de la pile ou un verdict l'interdit.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import subprocess
import tempfile
import unittest
from pathlib import Path

import pr_stack
from session_commit_fixtures import git
from test_session_forge import FakeForge, ForgeFixture, run as check_run

REPO = "acme/demo"


def pull(number, head, base, head_sha="h", base_sha="b", state="open", merged=False):
    return {"number": number, "head_ref": head, "base_ref": base, "head_sha": head_sha * 40,
            "base_sha": base_sha * 40, "state": state, "merged": merged}


class StubForge:
    slug = REPO

    def __init__(self, pulls, heads=None, default="main"):
        self.pulls, self.heads, self.default = pulls, heads or {}, default

    def default_branch(self):
        return self.default

    def branch_head(self, repo, ref):
        # Par défaut, une branche de pile n'a pas bougé depuis sa PR.
        found = [item["head_sha"] for item in self.pulls if item["head_ref"] == ref]
        bases = [item["base_sha"] for item in self.pulls if item["base_ref"] == ref]
        return self.heads.get(ref, (found or bases or [None])[0])

    def open_pulls(self):
        return [item for item in self.pulls if item["state"] == "open"]

    def pulls_with_head(self, ref):
        return [item for item in self.pulls if item["head_ref"] == ref]


class OrderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.database = Path(self.temp.name) / "runtime.db"

    def tearDown(self):
        self.temp.cleanup()

    def test_chains_read_bottom_to_top_with_the_frontier_first(self):
        chains = pr_stack.order([pull(12, "c", "b"), pull(4, "d", "main"), pull(10, "a", "main"),
                                 pull(11, "b", "a")])
        self.assertEqual([[(p["number"], p["depth"], p["parent"]) for p in chain]
                          for chain in chains],
                         [[(4, 0, None)], [(10, 0, None), (11, 1, 10), (12, 2, 11)]])

    def test_branch_cycle_is_shown_without_an_order(self):
        chains = pr_stack.order([pull(1, "x", "y"), pull(2, "y", "x")])
        self.assertTrue(all(item.get("cycle") for item in chains[-1]))
        self.assertIn("ordre indéterminé", "\n".join(pr_stack.render(REPO, chains)))

    def test_verdict_goes_stale_when_head_or_base_moves_and_breaks_the_run(self):
        a, b, c = pull(10, "a", "main"), pull(11, "b", "a", base_sha="h"), pull(12, "c", "b")
        for item in (a, b, c):
            pr_stack.record_verdict(self.database, REPO, item, "p" * 40, pr_stack.PASS,
                                    "opérateur")
        chains = pr_stack.evaluate(self.database, REPO, pr_stack.order([a, b, c]))
        self.assertEqual([p["in_run"] for p in chains[0]], [True, True, True])
        moved = {**b, "base_sha": "n" * 40}  # le parent a reçu un commit
        chains = pr_stack.evaluate(self.database, REPO, pr_stack.order([a, moved, c]))
        self.assertEqual([p["in_run"] for p in chains[0]], [True, False, False])
        self.assertIn("base hhhhhhhhhhhh → nnnnnnnnnnnn", chains[0][1]["stale"][0])
        text = "\n".join(pr_stack.render(REPO, chains))
        self.assertIn("PÉRIMÉ", text)
        self.assertIn("plage livrable : #10", text)
        pushed = {**a, "head_sha": "z" * 40}
        self.assertTrue(pr_stack.staleness(pr_stack.latest_verdict(self.database, REPO, 10),
                                           pushed))

    def test_live_branch_refs_win_over_the_lagging_pr_object(self):
        # Constaté en réel (PR #4 de l'essai) : le parent reçoit un commit, l'objet PR
        # de l'enfant annonce toujours l'ancienne base.
        top = pull(4, "top", "base", head_sha="t", base_sha="o")
        pr_stack.record_verdict(self.database, REPO, top, "p", pr_stack.PASS, "opérateur")
        forge = StubForge([pull(3, "base", "main", head_sha="n"), top])
        forge.slug = REPO
        forge.branch_head = lambda repo, ref: {"base": "n" * 40, "top": "t" * 40,
                                               "main": "b" * 40}[ref]
        chains = pr_stack.evaluate(self.database, REPO, pr_stack.read(forge))
        child = chains[0][1]
        self.assertEqual(child["announced_base_sha"], "o" * 40)
        self.assertIn("base oooooooooooo → nnnnnnnnnnnn", child["stale"][0])
        self.assertIn("périmé", pr_stack.merge_problems(self.database, REPO, forge, top)[-1])

    def test_merge_guard_refuses_out_of_order_and_stale_verdicts(self):
        a, b = pull(10, "a", "main"), pull(11, "b", "a")
        forge = StubForge([a, b])
        self.assertIn("encore ouverte", pr_stack.merge_problems(self.database, REPO, forge, b)[0])
        self.assertIn("sans verdict PASS valide",
                      pr_stack.merge_problems(self.database, REPO, forge, a)[0])
        pr_stack.record_verdict(self.database, REPO, a, "p", pr_stack.PASS, "opérateur")
        self.assertEqual(pr_stack.merge_problems(self.database, REPO, forge, a), [])
        moved = StubForge([a, b], heads={"a": "z" * 40})  # la branche a avancé
        self.assertIn("périmé", pr_stack.merge_problems(self.database, REPO, moved, a)[0])
        merged = StubForge([{**a, "state": "closed", "merged": True}, b])
        self.assertIn("déjà fusionnée et inchangée depuis : re-cible-la toi-même",
                      pr_stack.merge_problems(self.database, REPO, merged, b)[0])
        lone = pull(5, "solo", "main")
        self.assertEqual(pr_stack.merge_problems(self.database, REPO, StubForge([lone]), lone),
                         [])

    def test_merge_guard_sees_every_parent_and_ignores_durable_branches(self):
        b = pull(11, "b", "a")
        # Une PR fermée plus récente ne cache pas une parente plus ancienne encore ouverte.
        hidden = StubForge([pull(9, "a", "main", state="closed"), pull(5, "a", "main"), b])
        self.assertIn("#5 encore ouverte",
                      pr_stack.merge_problems(self.database, REPO, hidden, b)[0])
        # Gitflow : develop→main fusionnée autrefois, develop a avancé depuis.
        fix = pull(30, "fix-x", "develop")
        release = pull(3, "develop", "main", head_sha="r", state="closed", merged=True)
        moved = StubForge([release, fix], heads={"develop": "n" * 40})
        self.assertEqual(pr_stack.merge_problems(self.database, REPO, moved, fix), [])
        # Une PR ouverte main→release ne bloque pas les PR vers main.
        to_main = pull(40, "feature", "main")
        backport = StubForge([pull(41, "main", "release"), to_main])
        self.assertEqual(pr_stack.merge_problems(self.database, REPO, backport, to_main), [])


class PatchIdTests(unittest.TestCase):
    def test_patch_id_is_git_s_and_a_moving_pr_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bare, work = root / "remote.git", root / "work"
            git(root, "init", "-q", "--bare", str(bare))
            git(root, "init", "-q", "-b", "main", str(work))
            git(work, "config", "user.email", "t@t")
            git(work, "config", "user.name", "t")
            (work / "f.txt").write_text("one\n")
            git(work, "add", "f.txt")
            git(work, "commit", "-qm", "base")
            git(work, "remote", "add", "origin", str(bare))
            git(work, "push", "-q", "origin", "main")
            git(work, "checkout", "-qb", "feat")
            (work / "f.txt").write_text("two\n")
            git(work, "commit", "-qam", "change")
            git(work, "push", "-q", "origin", "feat")
            head, base = git(work, "rev-parse", "feat"), git(work, "rev-parse", "main")
            item = {"number": 1, "head_ref": "feat", "base_ref": "main", "head_sha": head,
                    "base_sha": base}
            expected = subprocess.run(
                ["git", "-C", str(work), "patch-id", "--stable"], text=True, capture_output=True,
                input=git(work, "diff", "--binary", base, head) + "\n").stdout.split()[0]
            self.assertEqual(pr_stack.patch_id(work, "origin", item), expected)
            with self.assertRaises(pr_stack.StackRefused):
                pr_stack.patch_id(work, "origin", {**item, "head_sha": base})


class DynamicBaseForge(FakeForge):
    """La base annoncée suit la branche cible, comme GitHub pour une PR ouverte."""

    def view(self, pull_item):
        view = super().view(pull_item)
        if not pull_item["merged"]:
            view["base_sha"] = self.tip(pull_item["base_ref"])
        return view


class SessionStackTests(ForgeFixture):
    def setUp(self):
        super().setUp()
        self.forge = DynamicBaseForge(self.bare)
        self.published()
        self.forge.checks[self.delivery] = [check_run(self.delivery, "success")]
        # Une PR du dessus vise la branche de la PR #7 (master).
        git(self.repo, "push", "-q", "origin", f"{self.delivery}:refs/heads/upper")
        self.forge.pulls.append({**self.forge.pulls[0], "number": 8, "head_ref": "upper",
                                 "base_ref": "master", "url": "https://github.com/x/pull/8"})

    def test_stack_order_then_merge_needs_a_current_verdict_for_the_bottom(self):
        text = self.say("/stack")
        self.assertIn("frontière : PR #7", text)
        self.assertIn("#8 upper", text)
        refused = self.say("/merge", "oui")
        self.assertIn("sans verdict PASS valide", refused)
        self.assertEqual(self.forge.merges, [])
        self.assertIn("encore ouverte", self.say("/stack verify 8") + self.top_merge_refusal())
        verdict = self.say("/stack verify 7")
        self.assertIn("Verdict PASS enregistré pour la PR #7 (preuves Potato)", verdict)
        self.assertIn("PR #7 fusionnée", self.say("/merge", "oui"))

    def top_merge_refusal(self):
        return "\n".join(pr_stack.merge_problems(self.root / "runtime.db", "acme/demo",
                                                 self.forge, self.forge.fetch({"number": 8})))

    def test_operator_approval_needs_a_yes_and_records_nothing_on_no(self):
        asked = self.say("/stack approve 7")
        self.assertIn("Attester toi-même la PR #7", asked)
        self.say("non")
        self.assertIsNone(pr_stack.latest_verdict(self.root / "runtime.db", "acme/demo", 7))
        self.assertIn("Verdict PASS enregistré pour la PR #7 (opérateur)",
                      self.say("/stack approve 7", "oui"))

    def test_base_move_invalidates_the_verdict_and_blocks_the_merge(self):
        self.say("/stack approve 7", "oui")
        other = git(self.repo, "commit-tree", f"{self.helper.base}^{{tree}}", "-p",
                    self.helper.base, "-m", "cible avance")
        git(self.repo, "push", "-q", "origin", f"{other}:refs/heads/main")
        self.assertIn("PÉRIMÉ (base", self.say("/stack"))
        self.assertIn("verdict de pile périmé", self.say("/merge"))
        self.assertEqual(self.forge.merges, [])

    def test_failed_ci_gives_a_fail_verdict_not_a_pass(self):
        self.forge.checks[self.delivery] = [check_run(self.delivery, "failure")]
        self.assertIn("Verdict FAIL", self.say("/stack verify 7"))
        self.assertIn("plage livrable : aucune", self.say("/stack"))


if __name__ == "__main__":
    unittest.main()
