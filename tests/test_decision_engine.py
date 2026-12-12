"""Moteur de décision : intention réelle, méthodes admissibles, choix appris dans les deux sens.

Trois défauts constatés hors ligne (17 oct.) sur des demandes réalistes :
- une demande d'audit restait ambiguë : les noms qui décrivent son sujet (« tests »,
  « README ») étaient pris pour des types de travail contradictoires ;
- une fonctionnalité en parties indépendantes partait en `tdd` ou `technical-writing` ;
- un pool faisait d'une écriture une Arena sans que la mesure puisse la ramener à Solo.
Aucune de ces demandes ne vient de l'évaluation : elles sont écrites pour ces tests.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import contextlib
import io
import tempfile
import unittest
from pathlib import Path

import method_learning
from methodology import MethodologyCatalog
from model_selection import plan_roles
from performance import PerformanceSnapshot
from supermode import SuperMode

ROOT = Path(__file__).resolve().parents[1]

AUDIT = ("Avant la reprise du module de paie par une autre équipe, la directrice technique "
         "demande une revue complète du code : sécurité, justesse des calculs par rapport "
         "au README, performance et qualité des tests. Rends des constats vérifiables.")
AUDIT_READONLY = ("Fais un audit du paquet billing : erreurs d'arrondi, tests manquants. "
                  "Le code ne doit pas être modifié.")
AUDIT_WITH_FIXES = ("Audit complet de ce paquet : sécurité, tests et performance. Pour chaque "
                    "défaut, donne la correction proposée.")
NOUNS_ONLY = "Les tests et la documentation du module de paie."
PARTS_SPEC = ("L'équipe veut deux outils indépendants, chacun dans son propre module de "
              "textkit : 1. textkit/words.py : count_words(text) compte les mots. "
              "2. textkit/lines.py : count_lines(text) compte les lignes.")
PARTS_WITH_TESTS = ("Ajoute deux fonctionnalités indépendantes à mathkit, chacune dans son "
                    "propre module : 1. mathkit/mean.py : mean(values). 2. mathkit/median.py : "
                    "median(values). Les tests existants doivent continuer à passer.")
SINGLE_FEATURE = "Ajoute une fonction slugify(text) dans textkit/slug.py."
ADD_TESTS = "Ajoute des tests unitaires pour textkit/slug.py."
BUG = "corrige ce bug : total() arrondit mal les montants négatifs dans billing/total.py"
CONTESTED = "compare deux approches concurrentes pour corriger ce bug de cache"


def plan(request):
    return SuperMode(MethodologyCatalog(ROOT)).plan(request)


POOL = frozenset({"codex-default", "grok-default"})
SERVED = {"codex-default": "gpt-x", "grok-default": "grok-x", "claude-writer": "claude-x"}


def runs(results, *, profile="codex-default", repeat=1, case_prefix="t", served=True,
         case=True):
    """Runs notés détaillés : une tâche distincte par résultat (``repeat`` runs chacune)."""
    found = []
    for index, ok in enumerate(results):
        found.append({"case": f"{case_prefix}{index}" if case else None,
                      "profiles": [profile] if profile else [],
                      "served": [SERVED.get(profile, "m")] if served else None,
                      "success_count": repeat if ok else 0,
                      "failure_count": 0 if ok else repeat})
    return found


def tasks(ok, total, **options):
    return runs([True] * ok + [False] * (total - ok), **options)


def snapshot(task_type, solo, arena, *, solo_attempted=None, arena_attempted=None,
             detail=True):
    """``solo``/``arena`` : (justes, tâches) ou liste de runs notés détaillés."""
    entries = []
    for topology, value, attempted, profile in (
            ("solo", solo, solo_attempted, "codex-default"),
            ("arena", arena, arena_attempted, "grok-default")):
        graded = value if isinstance(value, list) else tasks(*value, profile=profile,
                                                              case_prefix=topology)
        ok = sum(item["success_count"] for item in graded)
        judged = ok + sum(item["failure_count"] for item in graded)
        if not judged and not attempted:
            continue
        entry = {"task_type": task_type, "topology": topology, "sample_count": judged,
                 "success_count": ok, "failure_count": judged - ok, "neutral_count": 0,
                 "status": "measured" if judged >= 3 else "insufficient_data"}
        if detail:
            entry["graded_runs"] = graded
        if attempted is not None:
            entry["coverage"] = {"attempted": attempted, "judged": judged, "unknown": 0,
                                 "security_refusal": 0,
                                 "technical_failure": attempted - judged}
        entries.append(entry)
    return PerformanceSnapshot({"qualifications": [], "min_samples": 3, "methods": entries})


def choose(snap, request, default=None, *, admissible=POOL, margin=None):
    return method_learning.choose(snap, request, MethodologyCatalog(ROOT),
                                  default_topology=default, admissible=admissible,
                                  margin=margin)


class MeasuredChoiceBothWaysTests(unittest.TestCase):
    def test_solo_to_arena_when_arena_is_separated_better(self):
        choice = choose(snapshot("bug_fix", (0, 5), (5, 5)), BUG)
        self.assertEqual((choice.lexical, choice.chosen, choice.methodology_override),
                         ("solo", "arena", "arena"))

    def test_arena_stays_when_its_advantage_is_demonstrated(self):
        choice = choose(snapshot("bug_fix", (0, 5), (5, 5)), BUG, default="arena",
                        margin=0.2)
        self.assertEqual(choice.chosen, "arena")
        self.assertFalse(choice.changed)
        self.assertIn("separate in favour of arena", choice.reason)

    def test_insufficient_data_changes_nothing_in_either_direction(self):
        for default, expected in ((None, "solo"), ("arena", "arena")):
            for solo, arena in (((2, 2), (2, 2)), ((0, 0), (0, 0)), ((3, 3), (1, 2))):
                with self.subTest(default=default, solo=solo, arena=arena):
                    choice = choose(snapshot("bug_fix", solo, arena), BUG, default=default,
                                    margin=0.2)
                    self.assertEqual(choice.chosen, expected)
                    self.assertFalse(choice.changed)
                    self.assertIn("insufficient_data", choice.reason)

    def test_a_requested_comparison_is_never_downgraded(self):
        choice = choose(snapshot("bug_fix", (30, 30), (30, 30)), CONTESTED,
                        default="arena", margin=0.2)
        self.assertEqual(choice.chosen, "arena")
        self.assertFalse(choice.changed)

    def test_evidence_of_another_task_type_is_never_borrowed(self):
        choice = choose(snapshot("feature", (30, 30), (30, 30)), BUG, default="arena",
                        margin=0.2)
        self.assertEqual(choice.chosen, "arena")


class NonInferiorityTests(unittest.TestCase):
    """Arena → Solo exige une preuve de non-infériorité, jamais la seule absence de
    différence significative."""

    def test_arena_three_of_three_against_solo_zero_of_three_is_no_downgrade(self):
        # Fisher ne sépare pas 3/3 de 0/3 : ce n'est pas une preuve que Solo suffit.
        for margin in (None, 0.1, 0.3, 0.5):
            with self.subTest(margin=margin):
                choice = choose(snapshot("bug_fix", (0, 3), (3, 3)), BUG, default="arena",
                                margin=margin)
                self.assertEqual(choice.chosen, "arena")
                self.assertFalse(choice.changed)

    def test_equal_small_samples_do_not_prove_non_inferiority(self):
        choice = choose(snapshot("bug_fix", (6, 6), (6, 6)), BUG, default="arena", margin=0.2)
        self.assertEqual(choice.chosen, "arena")
        self.assertIn("non-inferiority not shown", choice.reason)

    def test_without_a_business_margin_the_arena_is_kept_and_the_decision_is_named(self):
        choice = choose(snapshot("bug_fix", (30, 30), (30, 30)), BUG, default="arena")
        self.assertEqual(choice.chosen, "arena")
        self.assertIn(method_learning.MARGIN_MISSING, choice.reason)
        self.assertIn("selection.method_non_inferiority_margin", choice.reason)

    def test_proven_non_inferiority_allows_the_cheaper_solo(self):
        choice = choose(snapshot("bug_fix", (30, 30), (30, 30)), BUG, default="arena",
                        margin=0.15)
        self.assertEqual((choice.lexical, choice.chosen), ("arena", "solo"))
        self.assertTrue(choice.changed)
        self.assertIn("solo non-inferior", choice.reason)

    def test_unjudged_solo_runs_count_against_its_non_inferiority(self):
        # 30 tâches justes, mais 30 runs Solo de plus sans note : la preuve tombe.
        snap = snapshot("bug_fix", (30, 30), (30, 30), solo_attempted=60, arena_attempted=30)
        choice = choose(snap, BUG, default="arena", margin=0.15)
        self.assertEqual(choice.chosen, "arena")
        self.assertIn("attempted: solo 60, arena 30", choice.reason)

    def test_the_margin_is_validated_never_invented(self):
        self.assertIsNone(method_learning.margin_setting({}))
        self.assertEqual(method_learning.margin_setting(
            {"method_non_inferiority_margin": 0.1}), 0.1)
        for bad in (0, 1, -0.1, True, "0.1"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                method_learning.margin_setting({"method_non_inferiority_margin": bad})


class ComparabilityTests(unittest.TestCase):
    """Seules des mesures comparables à ce qui s'exécuterait décident."""

    def test_a_profile_outside_the_pool_never_justifies_solo(self):
        solo = tasks(30, 30, profile="claude-writer", case_prefix="s")
        choice = choose(snapshot("bug_fix", solo, (30, 30)), BUG, default="arena",
                        margin=0.15)
        self.assertEqual(choice.chosen, "arena")
        self.assertIn("profile_not_admissible 30", choice.reason)
        self.assertIn("insufficient_data", choice.reason)

    def test_admissible_and_inadmissible_runs_are_not_mixed(self):
        solo = (tasks(30, 30, profile="codex-default", case_prefix="a")
                + tasks(0, 30, profile="claude-writer", case_prefix="b"))
        choice = choose(snapshot("bug_fix", solo, (30, 30)), BUG, default="arena",
                        margin=0.15)
        self.assertEqual(choice.chosen, "solo")          # les échecs hors pool sont écartés
        self.assertIn("profile_not_admissible 30", choice.reason)

    def test_repeats_of_one_task_give_no_statistical_confidence(self):
        solo = tasks(1, 1, repeat=30, case_prefix="same")
        arena = tasks(1, 1, profile="grok-default", repeat=30, case_prefix="other")
        for default in (None, "arena"):
            with self.subTest(default=default):
                choice = choose(snapshot("bug_fix", solo, arena), BUG, default=default,
                                margin=0.15)
                self.assertFalse(choice.changed)
                self.assertIn("insufficient_data", choice.reason)
                self.assertIn("1/1 tasks", choice.reason)

    def test_repeats_do_not_inflate_a_separation(self):
        # Arena 3 tâches × 10 runs justes, Solo 3 tâches × 10 runs faux : 30/30 contre
        # 0/30 en runs, mais 3 contre 3 tâches — rien de séparé.
        solo = tasks(0, 3, repeat=10, case_prefix="s")
        arena = tasks(3, 3, profile="grok-default", repeat=10, case_prefix="a")
        choice = choose(snapshot("bug_fix", solo, arena), BUG)
        self.assertEqual(choice.chosen, "solo")
        self.assertIn("no measured separation", choice.reason)

    def test_unknown_served_model_or_task_is_excluded(self):
        solo = (tasks(30, 30, served=False, case_prefix="s")
                + tasks(30, 30, case=False))
        choice = choose(snapshot("bug_fix", solo, (30, 30)), BUG, default="arena",
                        margin=0.15)
        self.assertEqual(choice.chosen, "arena")
        self.assertIn("served_model_unknown 30", choice.reason)
        self.assertIn("task_unknown 30", choice.reason)

    def test_a_historical_measure_is_kept_but_not_receivable(self):
        snap = snapshot("bug_fix", (0, 30), (30, 30), detail=False)
        self.assertEqual(snap.method_trial("bug_fix", "arena"), (30, 30))   # rien d'effacé
        choice = choose(snap, BUG)
        self.assertEqual(choice.chosen, "solo")
        self.assertIn("not_receivable", choice.reason)

    def test_an_unknown_pool_changes_nothing(self):
        choice = choose(snapshot("bug_fix", (30, 30), (30, 30)), BUG, default="arena",
                        admissible=None, margin=0.15)
        self.assertEqual(choice.chosen, "arena")
        self.assertIn("admissible profiles of the pool unknown", choice.reason)

    def test_compiled_measures_keep_task_author_and_served_model(self):
        from qualification import _method_entries

        def row(run, case, profile, result, served=("gpt-x",)):
            return {"dedup_key": f"{run}-{profile}", "run_id": run, "result": result,
                    "methodology": "bug-fix", "topology": "solo", "task_type": "bug_fix",
                    "case": case, "profile": profile, "served": list(served)}

        entries, unattributed = _method_entries([
            row("r1", "g1", "codex-default", "success"),
            row("r2", "g1", "codex-default", "failure"),
            row("r3", "g2", "claude-writer", "success", ("claude-x",)),
        ], 3)
        self.assertEqual(unattributed, 0)
        graded = {(item["case"], tuple(item["profiles"])): (
            item["success_count"], item["failure_count"], item["served"])
            for item in entries[0]["graded_runs"]}
        self.assertEqual(graded, {("g1", ("codex-default",)): (1, 1, ["gpt-x"]),
                                  ("g2", ("claude-writer",)): (1, 0, ["claude-x"])})
        self.assertEqual((entries[0]["success_count"], entries[0]["failure_count"]), (2, 1))


class DynamicProfilesTests(unittest.TestCase):
    """Aucune limite de fournisseurs ni de modèles par fournisseur : les rôles se
    répartissent selon les capacités validées de chaque profil configuré."""

    READ = {"read_workspace": "validated", "structured_output": "validated",
            "review": "validated", "judge": "validated"}

    def profiles(self, count, family_of):
        return {f"model-{index}": {"id": f"model-{index}", "adapter": "codex",
                                   "model": f"m-{index}", "family": family_of(index),
                                   "auth_ref": f"auth-{index}", "options": {},
                                   "capabilities": dict(self.READ)}
                for index in range(count)}

    def test_two_models_cannot_hold_an_arena_with_an_independent_judge(self):
        # Deux producteurs distincts et un garant indépendant exigent trois modèles.
        from model_selection import SelectionError

        profiles = self.profiles(2, lambda index: f"f{index}")
        with self.assertRaises(SelectionError):
            plan_roles(list(profiles), profiles, task_type="architecture", methodology="arena")

    def test_three_to_six_models_including_several_per_provider(self):
        for count in (3, 4, 5, 6):
            for label, family_of in (("one provider", lambda index: "same"),
                                     ("two providers", lambda index: f"f{index % 2}"),
                                     ("all distinct", lambda index: f"f{index}")):
                with self.subTest(count=count, families=label):
                    profiles = self.profiles(count, family_of)
                    roles = plan_roles(list(profiles), profiles, task_type="architecture",
                                       methodology="arena")
                    used = {*roles.producers, roles.judge, roles.synthesizer,
                            roles.verifier} - {None}
                    self.assertTrue(used <= set(profiles))
                    self.assertGreaterEqual(len(roles.producers), 2)

    def test_a_profile_missing_a_role_capability_gets_no_such_role(self):
        profiles = self.profiles(4, lambda index: "same")
        profiles["model-3"]["capabilities"] = {"read_workspace": "validated"}
        roles = plan_roles(["model-0", "model-1", "model-2"], profiles,
                           task_type="architecture", methodology="arena")
        self.assertNotIn("model-3", {*roles.producers, roles.judge, roles.verifier})


class JunctionTests(unittest.TestCase):
    """SuperMode → choix appris → répartition : la décision arrive jusqu'au parcours."""

    def setUp(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location("potato_decision_engine",
                                                      ROOT / "potato.py")
        self.potato = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.potato)

    def tearDown(self):
        self.potato._METHOD_CHOICE = None

    def measured(self, snap, pool=True, margin=0.15):
        from unittest import mock

        self.potato._performance_snapshot = lambda: snap
        selection = dict(self.potato.CONFIG.get("selection") or {})
        if margin is not None:
            selection["method_non_inferiority_margin"] = margin
        with contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.dict(self.potato.CONFIG, {"selection": selection}):
            return self.potato._measured_method_choice(BUG, pool_given=pool, admissible=POOL)

    def test_a_pool_default_arena_is_brought_back_to_solo_by_comparable_measures(self):
        choice = self.measured(snapshot("bug_fix", (30, 30), (30, 30)))
        self.assertEqual(choice.chosen, "solo")
        self.assertTrue(self.potato._measured_single_writer())
        self.assertEqual(self.potato._decision_source(None)[0], "measured")

    def test_without_a_pool_the_default_is_the_lexical_solo(self):
        choice = self.measured(snapshot("bug_fix", (30, 30), (30, 30)), pool=False)
        self.assertEqual((choice.lexical, choice.chosen), ("solo", "solo"))
        self.assertFalse(self.potato._measured_single_writer())

    def test_without_the_business_margin_no_solo_is_learned(self):
        choice = self.measured(snapshot("bug_fix", (30, 30), (30, 30)), margin=None)
        self.assertEqual(choice.chosen, "arena")
        self.assertFalse(self.potato._measured_single_writer())

    def test_admissible_writers_follow_the_requested_pool(self):
        writers = self.potato._admissible_writers(["codex-default", "grok-default"])
        self.assertIsNotNone(writers)
        self.assertIsNone(self.potato._admissible_writers(False))
        self.assertLessEqual(writers, {"codex-default", "grok-default"})
        self.assertNotIn("claude-writer", writers)

    def test_no_measure_keeps_the_arena_of_writers(self):
        self.measured(PerformanceSnapshot.empty())
        self.assertFalse(self.potato._measured_single_writer())

    def test_an_explicit_method_command_resets_a_learned_solo(self):
        from unittest import mock

        self.measured(snapshot("bug_fix", (30, 30), (30, 30)))
        seen = {}
        with mock.patch.object(self.potato, "_run_with_pool",
                               lambda *a, **k: seen.update(
                                   single=self.potato._measured_single_writer())):
            self.potato.run_named_methodology_command("bug-fix", [BUG])
        self.assertEqual(seen, {"single": False})

    def test_a_learned_solo_compiles_no_writer_arena(self):
        import subprocess

        self.measured(snapshot("bug_fix", (30, 30), (30, 30)))
        with tempfile.TemporaryDirectory() as directory:
            work, runtime = Path(directory, "work"), Path(directory, "runtime")
            work.mkdir(), runtime.mkdir()
            subprocess.run(["git", "init", "-q", str(work)], check=True)
            Path(work, "a.py").write_text("x = 1\n")
            subprocess.run(["git", "-C", str(work), "add", "."], check=True)
            subprocess.run(["git", "-C", str(work), "-c", "user.name=t", "-c",
                            "user.email=t@t", "commit", "-qm", "base"], check=True)
            with contextlib.redirect_stdout(io.StringIO()):
                learned = self.potato._prepare_models(
                    BUG, None, "codex-default,grok-default", str(work), str(runtime),
                    interactive=False, verify=False)
                self.potato._METHOD_CHOICE = None
                default = self.potato._prepare_models(
                    BUG, None, "codex-default,grok-default", str(work), str(runtime),
                    interactive=False, verify=False)
        self.assertEqual(dict(learned.roles), {})            # un seul rédacteur, par rôle
        self.assertIn("bug-fix", dict(default.roles))        # Arena de rédacteurs


if __name__ == "__main__":
    unittest.main()
