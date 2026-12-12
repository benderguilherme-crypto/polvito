"""Plafond d'appels par interface (pool Governor), Codex en tête : respecté avant et pendant.

Réel (2 nov., expérience 2, run df1dc59f) : une relecture a facturé 4 appels Codex
(connexion, relecture, réconciliation, réparation) alors que ses crédits sont limités.
Le plan des rôles choisit désormais une répartition qui tient le plafond déclaré
(`quota.max_invocations`, pire cas compris) ; le Governor refuse tout appel de plus.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import tempfile
import unittest
from pathlib import Path

import potato
from governor import BudgetRefused, ResourceGovernor
from model_selection import SelectionError, plan_roles, planned_calls, pool_excess

CODEX = {"pool_ids": ("codex:account",),
         "pool_limits": {"codex:account": {"max_invocations": 3, "max_concurrency": 4}}}
TEAM = ["claude-default", "claude-writer", "codex-default", "grok-default"]


class GovernorPoolInvocations(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.governor = ResourceGovernor(Path(self.temp.name), {"run": {
            "invocations": 20, "concurrency": 8, "retries": 2}})

    def reserve(self, root, profile="codex-default", candidate=CODEX):
        return self.governor.reserve(
            {"profile_id": profile, "access_binding_id": f"{profile}:access", **candidate},
            root_run_id=root, run_id=root, store_path="store.db",
            anchor_kind="adhoc", anchor_id="adhoc")

    def test_the_fourth_codex_call_of_a_run_is_refused(self):
        self.governor.admit_run("run")
        for _ in range(3):
            self.reserve("run")
        with self.assertRaises(BudgetRefused) as refused:
            self.reserve("run")
        self.assertIn("pool_invocations_exhausted", str(refused.exception))

    def test_the_limit_is_per_run_and_per_pool(self):
        for root in ("one", "two"):
            self.governor.admit_run(root)
        for _ in range(3):
            self.reserve("one")
        self.reserve("two")  # un autre lancement a son propre plafond
        other = {"pool_ids": ("claude:account",),
                 "pool_limits": {"claude:account": {"max_concurrency": 4}}}
        self.reserve("one", profile="claude-default", candidate=other)  # autre interface

    def test_a_cancelled_call_frees_its_place(self):
        self.governor.admit_run("run")
        reservations = [self.reserve("run") for _ in range(3)]
        # Une réservation annulée (jamais lancée) n'est pas facturée au pool.
        with self.governor._connection() as connection:
            connection.execute("UPDATE reservations SET state='voided' WHERE id=?",
                               (reservations[-1].id,))
        self.reserve("run")


class ConnectionChecksCountInTheCap(unittest.TestCase):
    """Nuit du 2 nov. : un contrôle de connexion Codex (avant le lancement ou à une
    reprise) échappait au plafond par interface — 1 contrôle + 3 appels = 4 Codex."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.governor = ResourceGovernor(self.root, {"run": {
            "invocations": 20, "concurrency": 8, "retries": 2}})

    def reserve(self, root):
        return self.governor.reserve(
            {"profile_id": "codex-default", "access_binding_id": "codex:access", **CODEX},
            root_run_id=root, run_id=root, store_path="store.db",
            anchor_kind="adhoc", anchor_id="adhoc")

    def test_a_launch_probe_and_its_run_share_the_codex_cap(self):
        for root in ("run", "run:connections"):
            self.governor.admit_run(root)
        self.reserve("run:connections")  # contrôle de connexion du lancement
        self.reserve("run")
        self.reserve("run")
        with self.assertRaises(BudgetRefused) as refused:
            self.reserve("run")
        self.assertIn("pool_invocations_exhausted", str(refused.exception))

    def test_a_resume_probe_beyond_the_cap_is_refused(self):
        for root in ("run", "run:connections"):
            self.governor.admit_run(root)
        for _ in range(3):
            self.reserve("run")
        with self.assertRaises(BudgetRefused):
            self.reserve("run:connections")

    def test_real_checks_without_user_budget_are_billed_to_the_launch(self):
        from types import SimpleNamespace
        from unittest import mock

        calls = []

        def real_probe(profile, *, execute, **_options):
            calls.append(profile["id"])
            return SimpleNamespace(profile_id=profile["id"], ok=True)

        patches = [mock.patch.object(potato, name, value) for name, value in (
            ("_COMMAND_RUNTIME_ROOT", self.root), ("_INVOCATION_BUDGET", None),
            ("_CONNECTION_ROOT", None), ("_FORCED_RUN_ID", None), ("_PROBE_ROOT", None),
            ("_LAUNCH_RUN_ID", None))]
        patches += [mock.patch("model_selection.probe_profile", real_probe),
                    mock.patch("autonomous_checks._candidate", lambda profile: {
                        "profile_id": profile, "access_binding_id": "codex:access", **CODEX})]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        potato._probe_profiles(["codex-default"], {"codex-default": {"adapter": "codex"}})
        self.assertEqual(calls, ["codex-default"])
        launch = potato._take_launch_run_id()
        self.assertIsNotNone(launch)
        governor = ResourceGovernor(self.root)
        self.assertEqual(governor.charged_invocations(f"{launch}:connections"), 1)
        # Le run démarre avec cet identifiant : il ne lui reste que 2 appels Codex.
        governor.admit_run(launch)
        self.reserve_on(governor, launch)
        self.reserve_on(governor, launch)
        with self.assertRaises(BudgetRefused):
            self.reserve_on(governor, launch)
        self.assertIsNone(potato._take_launch_run_id())  # remis une seule fois

    def test_a_refused_command_never_hands_its_launch_id_to_the_next(self):
        from unittest import mock

        with mock.patch.object(potato, "_LAUNCH_RUN_ID", None):
            with potato._command_runtime(str(self.root)):
                with potato._command_runtime(None):  # commande imbriquée : gardé
                    potato._launch_run_id()
                self.assertIsNotNone(potato._LAUNCH_RUN_ID)
            self.assertIsNone(potato._LAUNCH_RUN_ID)  # commande externe finie : effacé

    @staticmethod
    def reserve_on(governor, root):
        return governor.reserve(
            {"profile_id": "codex-default", "access_binding_id": "codex:access", **CODEX},
            root_run_id=root, run_id=root, store_path="store.db",
            anchor_kind="adhoc", anchor_id="adhoc")


class PlanRespectsPoolLimits(unittest.TestCase):
    def setUp(self):
        self.profiles = potato._active_profiles()

    def test_codex_declares_its_limit(self):
        quota = json.loads((Path(potato.ROOT) / "router.json").read_text())[
            "profiles"]["codex-default"]["options"]["quota"]
        self.assertEqual(quota["max_invocations"], 3)

    def test_the_real_review_plan_keeps_codex_within_three_calls_worst_case(self):
        plan = plan_roles(TEAM, self.profiles, task_type="review", methodology="interrogate")
        self.assertLessEqual(planned_calls(plan).get("codex-default", 0), 3)
        self.assertIsNone(pool_excess(plan, self.profiles))
        # Vérification indépendante intacte : le vérificateur n'a rien produit ni réconcilié.
        self.assertNotIn(plan.verifier, (*plan.producers, plan.synthesizer))

    def test_the_df1dc59f_assignment_is_recognized_as_over_the_limit(self):
        from model_selection import RolePlan

        real = RolePlan("interrogate", ("claude-default", "codex-default"), None,
                        "codex-default", "grok-default", True, False, allowed=tuple(TEAM))
        self.assertEqual(planned_calls(real)["codex-default"], 4)
        self.assertIn("codex", pool_excess(real, self.profiles))

    def test_no_feasible_plan_is_refused_before_any_call(self):
        tight = {key: dict(value) for key, value in self.profiles.items()}
        for name in ("claude-default", "grok-default"):
            options = dict(tight[name].get("options") or {})
            options["quota"] = {**(options.get("quota") or {}), "max_invocations": 1}
            tight[name]["options"] = options
        with self.assertRaises(SelectionError) as refused:
            plan_roles(["claude-default", "codex-default", "grok-default"], tight,
                       task_type="review", methodology="interrogate")
        self.assertIn("plafond d'appels par lancement", str(refused.exception))

    def test_writing_is_unchanged_and_never_uses_codex(self):
        plan = plan_roles(TEAM, self.profiles, task_type="feature", methodology="feature",
                          max_producers=1)
        self.assertEqual((plan.synthesizer, plan.judge), ("claude-writer", "grok-default"))


if __name__ == "__main__":
    unittest.main()
