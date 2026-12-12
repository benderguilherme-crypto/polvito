"""Sélection mesurée : autorité d'abord, mérite ensuite, zéro nom de fournisseur.

Tous les profils de ce fichier sont fictifs. Aucun nom réel de fournisseur, de
famille ou de modèle n'y apparaît : si la sélection avait besoin d'en connaître
un, ces tests ne pourraient pas passer.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import tempfile
import unittest
from pathlib import Path

from performance import PerformanceSnapshot, distinguishable
from routing import IntelligenceRouter, task_plan_from_dict
from selection import (
    POLICIES, SelectionConstraints, SelectionError, select_profile_for_role,
)

READ = {"read_workspace"}
REVIEW = {"read_workspace", "review"}


def profile(profile_id, family, *, quals=None, caps=None, available=True, cost=None):
    options = {"available": available, "qualifications": dict(quals or {})}
    if cost is not None:
        options["cost_per_invocation"] = cost
    return {
        "id": profile_id, "adapter": f"adapter-{family}", "model": f"model-{profile_id}",
        "family": family, "auth_ref": f"auth-{profile_id}", "options": options,
        "capabilities": {
            "read_workspace": "validated", "structured_output": "validated",
            "review": "validated", "judge": "validated",
            "write_isolated_workspace": "rejected", "execute_commands": "rejected",
            "write_code": "rejected", **(caps or {}),
        },
    }


def measurement(profile_id, dimension, key, *, ok, task_fail=0, infra_fail=0,
                mean=None, status="measured"):
    samples = ok + task_fail + infra_fail
    return {
        "profile_id": profile_id, "provider_id": f"provider-{profile_id}",
        "dimension": dimension, "key": key, "sample_count": samples,
        "success_count": ok, "task_failure_count": task_fail,
        "infra_failure_count": infra_fail,
        "success_rate": round(ok / samples, 6) if samples else 0,
        "mean_duration_seconds": mean, "status": status,
        "provenance": {"record_count": samples, "digest": "d" * 64},
    }


def technical(profile_id, *, ok, failures=None, mean=None, status="measured"):
    counts = dict(failures or {})
    samples = ok + sum(counts.values())
    return {
        "profile_id": profile_id, "provider_id": f"provider-{profile_id}",
        "dimension": "technical", "key": "launch", "sample_count": samples,
        "success_count": ok, "failure_counts": counts,
        "success_rate": round(ok / samples, 6) if samples else 0,
        "mean_duration_seconds": mean, "status": status,
        "provenance": {"record_count": samples, "digest": "e" * 64},
    }


def snapshot(entries, *, min_samples=3):
    return PerformanceSnapshot({"min_samples": min_samples, "qualifications": list(entries)})


def choose(inventory, role, **kwargs):
    kwargs.setdefault("required_capabilities", READ)
    kwargs.setdefault("evidence_keys", (("role", role), ("benchmark_category", role)))
    kwargs.setdefault("declared_key", role)
    return select_profile_for_role(inventory, role=role, **kwargs)


class RoleSpecificMeritTests(unittest.TestCase):
    """A — cinq modèles admissibles ; le gagnant change selon le rôle."""

    def setUp(self):
        self.inventory = {
            item["id"]: item for item in (
                profile("profile-one", "family-one", quals={"reviewer": 0.5, "writer": 0.5}),
                profile("profile-two", "family-two", quals={"reviewer": 0.5, "writer": 0.5}),
                profile("profile-three", "family-three", quals={"reviewer": 0.5, "writer": 0.5}),
                profile("profile-four", "family-four", quals={"reviewer": 0.5, "writer": 0.5}),
                profile("profile-five", "family-five", quals={"reviewer": 0.5, "writer": 0.5}),
            )
        }
        self.view = snapshot([
            measurement("profile-one", "role", "reviewer", ok=38, task_fail=2),
            measurement("profile-one", "role", "writer", ok=8, task_fail=32),
            measurement("profile-two", "role", "reviewer", ok=10, task_fail=30),
            measurement("profile-two", "role", "writer", ok=39, task_fail=1),
            measurement("profile-three", "role", "reviewer", ok=22, task_fail=18),
            measurement("profile-three", "role", "writer", ok=21, task_fail=19),
            measurement("profile-four", "role", "reviewer", ok=25, task_fail=15),
            measurement("profile-four", "role", "writer", ok=24, task_fail=16),
            measurement("profile-five", "role", "reviewer", ok=27, task_fail=13),
            measurement("profile-five", "role", "writer", ok=12, task_fail=28),
        ])

    def test_winner_changes_with_the_role(self):
        reviewer = choose(self.inventory, "reviewer", snapshot=self.view)
        writer = choose(self.inventory, "writer", snapshot=self.view)
        self.assertEqual(reviewer.selected, "profile-one")
        self.assertEqual(writer.selected, "profile-two")
        self.assertEqual(reviewer.confidence, "measured")
        self.assertNotEqual(reviewer.selected, writer.selected)

    def test_a_strong_reviewer_is_not_declared_globally_best(self):
        writer = choose(self.inventory, "writer", snapshot=self.view)
        self.assertNotEqual(writer.ranked[0], "profile-one")
        self.assertEqual(writer.ranked[-1], "profile-one")


class AuthorityGateTests(unittest.TestCase):
    """B, C, E, P — l'autorité passe toujours avant la mesure."""

    def setUp(self):
        self.best = profile("profile-best", "family-one", quals={"reviewer": 0.9})
        self.plain = profile("profile-plain", "family-two", quals={"reviewer": 0.1})
        self.view = snapshot([
            measurement("profile-best", "role", "reviewer", ok=40, task_fail=0),
            measurement("profile-plain", "role", "reviewer", ok=21, task_fail=19),
        ])

    def test_best_score_without_permission_is_never_selected(self):
        forbidden = dict(self.best)
        forbidden["capabilities"] = {**self.best["capabilities"], "review": "rejected"}
        inventory = {"profile-best": forbidden, "profile-plain": self.plain}
        decision = choose(inventory, "reviewer", required_capabilities=REVIEW,
                          snapshot=self.view)
        self.assertEqual(decision.selected, "profile-plain")
        self.assertNotIn("profile-best", decision.ranked)
        self.assertIn(("profile-best", "capability_not_validated"), decision.excluded)

    def test_best_history_without_qualification_is_never_selected(self):
        unqualified = profile("profile-best", "family-one", quals={"general": 0.9})
        inventory = {"profile-best": unqualified, "profile-plain": self.plain}
        decision = choose(inventory, "reviewer", snapshot=self.view,
                          required_qualifications=("reviewer",))
        self.assertEqual(decision.selected, "profile-plain")
        self.assertIn(("profile-best", "qualification_missing"), decision.excluded)

    def test_unhealthy_provider_is_excluded_without_erasing_its_history(self):
        inventory = {"profile-best": self.best, "profile-plain": self.plain}
        constraints = SelectionConstraints(health={"profile-best": False})
        decision = choose(inventory, "reviewer", snapshot=self.view,
                          constraints=constraints)
        self.assertEqual(decision.selected, "profile-plain")
        self.assertIn(("profile-best", "provider_unhealthy"), decision.excluded)
        # La qualification historique reste intacte dans l'instantané.
        kept = self.view.evidence("profile-best", (("role", "reviewer"),))
        self.assertEqual((kept.successes, kept.status), (40, "measured"))
        healthy = choose(inventory, "reviewer", snapshot=self.view)
        self.assertEqual(healthy.selected, "profile-best")

    def test_selection_never_grants_capability_or_budget(self):
        inventory = {"profile-best": self.best, "profile-plain": self.plain}
        refused = choose(inventory, "reviewer", snapshot=self.view,
                         required_capabilities={"execute_commands"})
        self.assertIsNone(refused.selected)
        self.assertEqual(refused.excluded, (
            ("profile-best", "capability_not_validated"),
            ("profile-plain", "capability_not_validated"),
        ))
        # Le budget reste un refus opposable, jamais relevé par une mesure.
        broke = choose(inventory, "reviewer", snapshot=self.view,
                       can_fund=lambda profile_id: profile_id != "profile-best")
        self.assertEqual(broke.selected, "profile-plain")
        self.assertIn(("profile-best", "budget_refused"), broke.excluded)

    def test_operator_constraints_restrict_but_never_extend(self):
        inventory = {"profile-best": self.best, "profile-plain": self.plain}
        excluded = choose(inventory, "reviewer", snapshot=self.view,
                          constraints={"excluded_profiles": ["profile-best"]})
        self.assertEqual(excluded.selected, "profile-plain")
        allowed = choose(inventory, "reviewer", snapshot=self.view,
                         constraints={"allowed_profiles": ["profile-plain"]})
        self.assertEqual(allowed.selected, "profile-plain")
        # Un profil épinglé qui perd ses permissions n'est pas réadmis pour autant.
        blocked = dict(self.plain)
        blocked["capabilities"] = {**self.plain["capabilities"], "read_workspace": "rejected"}
        forced = choose({"profile-plain": blocked}, "reviewer", snapshot=self.view,
                        constraints={"forced_profile": "profile-plain"})
        self.assertIsNone(forced.selected)


class InsufficientDataTests(unittest.TestCase):
    """D — sans historique, un profil n'est ni champion ni condamné."""

    def test_new_profile_is_not_ranked_champion(self):
        inventory = {
            item["id"]: item for item in (
                profile("profile-known", "family-one", quals={"reviewer": 0.2}),
                profile("profile-new", "family-two", quals={"reviewer": 0.9}),
            )
        }
        view = snapshot([measurement("profile-known", "role", "reviewer", ok=36, task_fail=4)])
        decision = choose(inventory, "reviewer", snapshot=view)
        self.assertEqual(decision.ranked, ("profile-known", "profile-new"))
        merits = {item.profile_id: item for item in decision.merits}
        self.assertEqual(merits["profile-new"].quality, None)
        self.assertFalse(merits["profile-new"].sufficient)

    def test_new_profile_outranks_a_measured_failure(self):
        inventory = {
            item["id"]: item for item in (
                profile("profile-weak", "family-one", quals={"reviewer": 0.9}),
                profile("profile-new", "family-two", quals={"reviewer": 0.1}),
            )
        }
        view = snapshot([measurement("profile-weak", "role", "reviewer", ok=4, task_fail=36)])
        decision = choose(inventory, "reviewer", snapshot=view)
        self.assertEqual(decision.ranked, ("profile-new", "profile-weak"))

    def test_no_measurement_at_all_falls_back_deterministically(self):
        inventory = {
            item["id"]: item for item in (
                profile("profile-one", "family-one", quals={"reviewer": 0.4}),
                profile("profile-two", "family-two", quals={"reviewer": 0.8}),
            )
        }
        decision = choose(inventory, "reviewer", snapshot=snapshot([]))
        self.assertEqual(decision.confidence, "insufficient_data")
        self.assertEqual(decision.selected, "profile-two")
        self.assertTrue(any("insufficient_data" in line for line in decision.rationale))

    def test_measured_reliability_ranks_when_role_quality_is_unknown(self):
        # Cas réel : un fournisseur qui n'a jamais réussi à se lancer n'a
        # aucune qualité métier mesurable, mais sa fiabilité, elle, est mesurée.
        inventory = {
            item["id"]: item for item in (
                profile("profile-silent", "family-one", quals={"reviewer": 0.95}),
                profile("profile-live", "family-two", quals={"reviewer": 0.10}),
            )
        }
        view = snapshot([
            technical("profile-silent", ok=0, failures={"internal_error": 110}),
            technical("profile-live", ok=100, failures={"timeout": 2}),
            # Aucune qualité de rôle : les 110 échecs sont de l'infrastructure.
            measurement("profile-silent", "role", "reviewer", ok=0, infra_fail=110),
        ])
        evidence = view.evidence("profile-silent", (("role", "reviewer"),))
        self.assertEqual(evidence.task_failures, 0)
        self.assertIsNone(evidence.quality)
        decision = choose(inventory, "reviewer", snapshot=view)
        self.assertEqual(decision.confidence, "insufficient_data")
        self.assertEqual(decision.selected, "profile-live")
        self.assertTrue(any("reliability" in line for line in decision.rationale))

    def test_measurement_below_min_samples_is_not_a_hierarchy(self):
        inventory = {
            item["id"]: item for item in (
                profile("profile-one", "family-one", quals={"reviewer": 0.4}),
                profile("profile-two", "family-two", quals={"reviewer": 0.8}),
            )
        }
        view = snapshot([
            measurement("profile-one", "role", "reviewer", ok=2, status="insufficient_data"),
        ])
        decision = choose(inventory, "reviewer", snapshot=view)
        self.assertEqual(decision.confidence, "insufficient_data")
        self.assertEqual(decision.selected, "profile-two")


class CostAndLatencyTests(unittest.TestCase):
    """F, G — le coût ne bat pas la qualité, mais départage l'équivalent."""

    def test_cheaper_but_clearly_worse_does_not_win_under_quality_first(self):
        inventory = {
            item["id"]: item for item in (
                profile("profile-good", "family-one", quals={"reviewer": 0.5}, cost=10.0),
                profile("profile-cheap", "family-two", quals={"reviewer": 0.5}, cost=0.01),
            )
        }
        view = snapshot([
            measurement("profile-good", "role", "reviewer", ok=38, task_fail=2),
            measurement("profile-cheap", "role", "reviewer", ok=20, task_fail=20),
        ])
        self.assertTrue(distinguishable((38, 40), (20, 40), 0.95))
        self.assertEqual(choose(inventory, "reviewer", snapshot=view).selected,
                         "profile-good")

    def test_cost_first_still_respects_the_quality_floor(self):
        inventory = {
            item["id"]: item for item in (
                profile("profile-good", "family-one", quals={"reviewer": 0.5}, cost=10.0),
                profile("profile-cheap", "family-two", quals={"reviewer": 0.5}, cost=0.01),
                profile("profile-bad", "family-three", quals={"reviewer": 0.5}, cost=0.001),
            )
        }
        view = snapshot([
            measurement("profile-good", "role", "reviewer", ok=38, task_fail=2),
            measurement("profile-cheap", "role", "reviewer", ok=20, task_fail=20),
            measurement("profile-bad", "role", "reviewer", ok=4, task_fail=36),
        ])
        decision = choose(inventory, "reviewer", snapshot=view, policy="cost_first")
        self.assertEqual(decision.selected, "profile-cheap")
        self.assertEqual(decision.ranked[-1], "profile-bad")

    def test_indistinguishable_quality_is_broken_by_cost_then_latency(self):
        inventory = {
            item["id"]: item for item in (
                profile("profile-one", "family-one", quals={"reviewer": 0.9}, cost=5.0),
                profile("profile-two", "family-two", quals={"reviewer": 0.1}, cost=1.0),
            )
        }
        view = snapshot([
            measurement("profile-one", "role", "reviewer", ok=31, task_fail=9, mean=2.0),
            measurement("profile-two", "role", "reviewer", ok=30, task_fail=10, mean=1.0),
        ])
        self.assertFalse(distinguishable((31, 40), (30, 40), 0.95))
        decision = choose(inventory, "reviewer", snapshot=view)
        self.assertEqual(decision.selected, "profile-two")
        self.assertEqual(decision.confidence, "measured")

    def test_latency_first_orders_on_measured_duration(self):
        inventory = {
            item["id"]: item for item in (
                profile("profile-slow", "family-one", quals={"reviewer": 0.9}),
                profile("profile-fast", "family-two", quals={"reviewer": 0.1}),
            )
        }
        view = snapshot([
            measurement("profile-slow", "role", "reviewer", ok=32, task_fail=8, mean=40.0),
            measurement("profile-fast", "role", "reviewer", ok=30, task_fail=10, mean=2.0),
        ])
        self.assertEqual(
            choose(inventory, "reviewer", snapshot=view, policy="latency_first").selected,
            "profile-fast",
        )

    def test_unknown_cost_never_beats_a_known_one(self):
        inventory = {
            item["id"]: item for item in (
                profile("profile-priced", "family-one", quals={"reviewer": 0.5}, cost=1.0),
                profile("profile-unpriced", "family-two", quals={"reviewer": 0.5}),
            )
        }
        view = snapshot([
            measurement("profile-priced", "role", "reviewer", ok=30, task_fail=10),
            measurement("profile-unpriced", "role", "reviewer", ok=30, task_fail=10),
        ])
        self.assertEqual(choose(inventory, "reviewer", snapshot=view).selected,
                         "profile-priced")


class FailureAttributionTests(unittest.TestCase):
    """N, O — panne de fournisseur ou de runtime ≠ mauvaise note du modèle."""

    def test_provider_failures_leave_business_quality_untouched(self):
        clean = measurement("profile-one", "role", "reviewer", ok=30, task_fail=10)
        noisy = measurement("profile-one", "role", "reviewer", ok=30, task_fail=10,
                            infra_fail=50)
        self.assertEqual(
            snapshot([clean]).evidence("profile-one", (("role", "reviewer"),)).quality,
            snapshot([noisy]).evidence("profile-one", (("role", "reviewer"),)).quality,
        )

    def test_infrastructure_noise_does_not_change_the_ranking(self):
        inventory = {
            item["id"]: item for item in (
                profile("profile-one", "family-one", quals={"reviewer": 0.5}),
                profile("profile-two", "family-two", quals={"reviewer": 0.5}),
            )
        }
        quiet = snapshot([
            measurement("profile-one", "role", "reviewer", ok=38, task_fail=2),
            measurement("profile-two", "role", "reviewer", ok=20, task_fail=20),
        ])
        noisy = snapshot([
            measurement("profile-one", "role", "reviewer", ok=38, task_fail=2,
                        infra_fail=200),
            measurement("profile-two", "role", "reviewer", ok=20, task_fail=20),
        ])
        self.assertEqual(choose(inventory, "reviewer", snapshot=quiet).ranked,
                         choose(inventory, "reviewer", snapshot=noisy).ranked)

    def test_runtime_and_provider_errors_are_compiled_as_infrastructure(self):
        from qualification import INFRA_ERRORS, compile_qualifications

        self.assertIn("internal_error", INFRA_ERRORS)
        self.assertIn("provider_unavailable", INFRA_ERRORS)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            rows = [
                {"result_id": "row-one", "case_id": "bug-tenant-cache", "category": "bug",
                 "status": "completed", "verified_success": True,
                 "error_category": None, "duration_seconds": 1.0},
                {"result_id": "row-two", "case_id": "bug-tenant-cache", "category": "bug",
                 "status": "failed", "verified_success": False,
                 "error_category": "internal_error", "duration_seconds": 1.0},
                {"result_id": "row-three", "case_id": "bug-tenant-cache", "category": "bug",
                 "status": "failed", "verified_success": False,
                 "error_category": "provider_unavailable", "duration_seconds": 1.0},
            ]
            benchmark = root / "benchmark"
            benchmark.mkdir()
            (benchmark / "results.jsonl").write_text(
                "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows),
                encoding="utf-8",
            )
            for row in rows:
                evidence = benchmark / "executions" / row["result_id"] / "evidence"
                evidence.mkdir(parents=True)
                (evidence / "raw_output.json").write_text(json.dumps({"audit": {
                    "agents_launched": ["profile-one"], "profile_id": "profile-one",
                    "provider": "provider-one",
                }}), encoding="utf-8")
            payload = compile_qualifications(root, output=root / "out.json")
        entry = next(row for row in payload["qualifications"]
                     if row["dimension"] == "benchmark_category")
        self.assertEqual(entry["infra_failure_count"], 2)
        self.assertEqual(entry["task_failure_count"], 0)
        view = snapshot([entry])
        self.assertEqual(
            view.evidence("profile-one", (("benchmark_category", "bug"),)).quality, 1.0
        )


class DiversityTests(unittest.TestCase):
    """H, I — la diversité s'applique dans l'admissible, jamais contre lui."""

    def test_two_admissible_families_spread_the_arena(self):
        inventory = {
            item["id"]: item for item in (
                profile("profile-one", "family-one", quals={"candidate": 0.9}),
                profile("profile-two", "family-one", quals={"candidate": 0.8}),
                profile("profile-three", "family-two", quals={"candidate": 0.7}),
            )
        }
        view = snapshot([
            measurement("profile-one", "role", "candidate", ok=38, task_fail=2),
            measurement("profile-two", "role", "candidate", ok=37, task_fail=3),
            measurement("profile-three", "role", "candidate", ok=36, task_fail=4),
        ])
        decision = choose(inventory, "candidate", snapshot=view, count=2, diversity=True)
        families = {inventory[item]["family"] for item in decision.selected_profiles}
        self.assertEqual(len(families), 2)

    def test_a_single_admissible_family_duplicates_rather_than_violates(self):
        inventory = {
            item["id"]: item for item in (
                profile("profile-one", "family-one", quals={"candidate": 0.9}),
                profile("profile-two", "family-one", quals={"candidate": 0.8}),
                profile("profile-three", "family-two", quals={"general": 0.9}),
            )
        }
        decision = choose(inventory, "candidate", snapshot=snapshot([]), count=2,
                          diversity=True, required_qualifications=("candidate",))
        self.assertEqual(decision.selected_profiles, ("profile-one", "profile-two"))
        self.assertIn(("profile-three", "qualification_missing"), decision.excluded)


class CatalogueExtensionTests(unittest.TestCase):
    """J — un sixième modèle entre par le catalogue, sans toucher au sélecteur."""

    def test_adding_a_profile_changes_the_outcome_without_touching_the_code(self):
        before_source = Path("selection.py").read_bytes()
        base = {
            item["id"]: item for item in (
                profile(f"profile-{name}", f"family-{name}", quals={"reviewer": 0.5})
                for name in ("one", "two", "three", "four", "five")
            )
        }
        entries = [
            measurement(f"profile-{name}", "role", "reviewer", ok=ok, task_fail=40 - ok)
            for name, ok in (("one", 34), ("two", 20), ("three", 20), ("four", 20),
                             ("five", 20))
        ]
        self.assertEqual(choose(base, "reviewer", snapshot=snapshot(entries)).selected,
                         "profile-one")
        extended = dict(base)
        extended["profile-six"] = profile("profile-six", "family-six",
                                          quals={"reviewer": 0.5})
        entries.append(measurement("profile-six", "role", "reviewer", ok=40, task_fail=0))
        self.assertEqual(choose(extended, "reviewer", snapshot=snapshot(entries)).selected,
                         "profile-six")
        self.assertEqual(Path("selection.py").read_bytes(), before_source)


class SnapshotAuthorityTests(unittest.TestCase):
    """K, L, M — une décision reste attachée à son instantané et se rejoue."""

    def setUp(self):
        self.inventory = {
            item["id"]: item for item in (
                profile("profile-one", "family-one", quals={"investigation": 0.9,
                                                            "review": 0.9, "judge": 0.9}),
                profile("profile-two", "family-two", quals={"investigation": 0.5,
                                                            "review": 0.5, "judge": 0.5}),
            )
        }
        self.before = snapshot([
            measurement("profile-one", "role", "investigation", ok=38, task_fail=2),
            measurement("profile-two", "role", "investigation", ok=20, task_fail=20),
        ])
        self.after = snapshot([
            measurement("profile-one", "role", "investigation", ok=38, task_fail=2),
            measurement("profile-two", "role", "investigation", ok=400, task_fail=0),
        ])

    def test_a_later_measurement_does_not_reroute_a_decided_task(self):
        router = IntelligenceRouter(self.inventory, snapshot=self.before)
        plan = router.plan("analyse ce comportement", workspace=".")
        self.assertEqual(plan.team.candidates[0], "profile-one")
        self.assertEqual(plan.selection_snapshot_id, self.before.id)
        # L'instantané suivant classerait l'autre profil en tête.
        rerun = IntelligenceRouter(self.inventory, snapshot=self.after)
        self.assertNotEqual(
            rerun.plan("analyse ce comportement", workspace=".").team.candidates[0],
            plan.team.candidates[0],
        )
        # Le plan figé, lui, ne bouge pas.
        restored = task_plan_from_dict(json.loads(json.dumps(plan.as_dict())))
        self.assertEqual(restored.team.candidates, plan.team.candidates)
        self.assertEqual(restored.selection_snapshot_id, self.before.id)

    def test_recovery_restores_the_same_decision_and_its_explanation(self):
        router = IntelligenceRouter(self.inventory, snapshot=self.before)
        plan = router.plan("analyse ce comportement", workspace=".")
        restored = task_plan_from_dict(json.loads(json.dumps(plan.as_dict())))
        self.assertEqual(restored.selection_evidence, plan.selection_evidence)
        self.assertEqual(restored.team, plan.team)

    def test_the_decision_carries_candidates_exclusions_and_reasons(self):
        blocked = dict(self.inventory["profile-two"])
        blocked["options"] = {**blocked["options"], "available": False}
        router = IntelligenceRouter({**self.inventory, "profile-two": blocked},
                                    snapshot=self.before)
        plan = router.plan("analyse ce comportement", workspace=".")
        recorded = [item for item in plan.selection_evidence
                    if item["role"] == "investigation"]
        self.assertTrue(recorded)
        entry = recorded[0]
        self.assertEqual(entry["selected"], "profile-one")
        self.assertEqual(entry["snapshot_id"], self.before.id)
        self.assertIn({"profile_id": "profile-two", "reason": "unavailable"},
                      entry["excluded"])
        self.assertTrue(entry["rationale"])
        self.assertIn(entry["confidence"], {"measured", "insufficient_data"})
        # La trace survit au passage par JSON, comme dans le store.
        self.assertEqual(json.loads(json.dumps(entry)), entry)


class SelectorPurityTests(unittest.TestCase):
    """1 — aucun nom de fournisseur, de famille ou de modèle dans le mérite."""

    FORBIDDEN = ("claude", "codex", "grok", "openai", "anthropic", "xai", "cursor",
                 "gpt", "gemini", "deepseek", "llama", "mistral")

    def test_merit_modules_name_no_provider(self):
        for name in ("selection.py", "performance.py", "ranking.py"):
            text = Path(name).read_text(encoding="utf-8").lower()
            for marker in self.FORBIDDEN:
                self.assertNotIn(marker, text, f"{name} mentions {marker}")

    def test_unknown_policy_is_refused(self):
        with self.assertRaises(SelectionError):
            choose({}, "reviewer", policy="fastest")
        self.assertEqual(sorted(POLICIES),
                         ["balanced", "cost_first", "latency_first", "quality_first"])

    def test_balanced_widens_the_indistinguishable_band(self):
        inventory = {
            item["id"]: item for item in (
                profile("profile-one", "family-one", quals={"reviewer": 0.5}, cost=9.0),
                profile("profile-two", "family-two", quals={"reviewer": 0.5}, cost=1.0),
            )
        }
        view = snapshot([
            measurement("profile-one", "role", "reviewer", ok=380, task_fail=20),
            measurement("profile-two", "role", "reviewer", ok=360, task_fail=40),
        ])
        # Écart mesuré réel mais très faible : quality_first le respecte,
        # balanced le considère comme non matériel et laisse le coût trancher.
        self.assertTrue(distinguishable((380, 400), (360, 400), 0.95))
        self.assertEqual(choose(inventory, "reviewer", snapshot=view).selected,
                         "profile-one")
        self.assertEqual(
            choose(inventory, "reviewer", snapshot=view, policy="balanced").selected,
            "profile-two",
        )


if __name__ == "__main__":
    unittest.main()
