"""Sélection proportionnée et reprise d'un candidat ou du juge en panne."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import unittest

import program
from model_selection import plan_roles
from runner import RunnerResult
from tests.test_multi_agent_intelligence import MultiAgentBackend, profile
import tests.test_multi_agent_intelligence as multi_agent_tests


class FailingProfile(MultiAgentBackend):
    """Le premier appel d'un profil donné tombe en panne (code de sortie 1)."""

    def __init__(self, failing, reason="process_exit_1", **options):
        super().__init__(**options)
        self.failing, self.reason, self.failed_once = failing, reason, False

    def start(self, invocation, context):
        handle = super().start(invocation, context)
        if invocation.profile["id"] == self.failing and not self.failed_once:
            self.failed_once = True
            return {"broken": True}
        return handle

    def poll(self, handle):
        if handle.get("broken"):
            return RunnerResult("failed", None, 1, self.reason, None, {})
        return super().poll(handle)


def arena(backend, *, pool=None, reserve=None):
    helper = multi_agent_tests.MultiAgentIntelligenceTests()
    temporary, _, _, store, coordinator, compiled, _ = helper._run(
        "arena", "arena with two alternatives", topology="arena", fanout=2, backend=backend)
    if reserve is not None:
        coordinator.profiles[reserve["id"]] = reserve
    spec = dict(compiled.program_spec)
    if pool is not None:
        spec["model_selection"] = pool
    return temporary, store, coordinator, spec


def failover_events(store, run_id):
    return {event.event_type: event.payload for event in store.list_events(run_id)
            if event.event_type.startswith("arena.failover")}


class FailoverTests(unittest.TestCase):
    POOL = ["alpha", "beta", "gamma", "judge", "delta"]

    def test_a_failed_candidate_is_retried_once_on_an_independent_reserve(self):
        backend = FailingProfile("beta")
        temporary, store, coordinator, spec = arena(
            backend, pool=self.POOL, reserve=profile("delta", "family-d"))
        with temporary, store:
            status = coordinator.start(spec)
            events = failover_events(store, status.run.id)
        outcome = status.outcome
        self.assertEqual(events[program.FAILOVER_STARTED]["from"], "beta")
        self.assertEqual(events[program.FAILOVER_STARTED]["to"], "delta")
        self.assertEqual(events[program.FAILOVER_STARTED]["cause"], "process_exit_1")
        self.assertEqual(outcome["result"], "approved")
        self.assertEqual(outcome["candidates"]["missing"], [])
        replaced = [item for item in outcome["roles"] if item.get("replaced")]
        self.assertEqual([(item["profile"], item["replaced"]["profile"]) for item in replaced],
                         [("delta", "beta")])
        # Le profil de réserve a réellement été appelé, une seule fois.
        self.assertEqual([call["profile"] for call in backend.calls].count("delta"), 1)

    def test_the_frozen_reserve_of_the_command_path_takes_over(self):
        # Chemin réel : la spec ne nomme que les profils planifiés ; la réserve
        # autorisée est figée à part et invisible à la sélection ordinaire.
        backend = FailingProfile("beta")
        temporary, store, coordinator, spec = arena(
            backend, pool=["alpha", "beta", "gamma", "judge"])
        coordinator.reserve_profiles = {"delta": profile("delta", "family-d")}
        with temporary, store:
            status = coordinator.start(spec)
            events = failover_events(store, status.run.id)
            config = store.get_run(status.run.id).config
        self.assertIn("delta", config["reserve_profiles"])
        self.assertNotIn("delta", config["profiles"])
        self.assertEqual(events[program.FAILOVER_STARTED]["to"], "delta")
        self.assertEqual(status.outcome["result"], "approved")
        served = {item["task"]: item for item in status.outcome["roles"]}
        self.assertEqual(served["candidate-2"]["requested_model"], "model-delta")

    def test_a_reserve_is_never_called_without_a_failure(self):
        backend = MultiAgentBackend()
        temporary, store, coordinator, spec = arena(
            backend, pool=["alpha", "beta", "gamma", "judge"])
        coordinator.reserve_profiles = {"delta": profile("delta", "family-d")}
        with temporary, store:
            status = coordinator.start(spec)
        self.assertNotIn("delta", [call["profile"] for call in backend.calls])
        self.assertEqual(status.outcome["result"], "approved")

    def test_without_an_authorized_pool_nothing_is_substituted(self):
        # Profils épinglés sans pool explicite : jamais de remplacement silencieux.
        backend = FailingProfile("beta")
        temporary, store, coordinator, spec = arena(
            backend, reserve=profile("delta", "family-d"))
        with temporary, store:
            status = coordinator.start(spec)
            events = failover_events(store, status.run.id)
        self.assertEqual(events, {})
        self.assertNotIn("delta", [call["profile"] for call in backend.calls])
        self.assertEqual(status.outcome["result"], "not_approved")

    def test_a_refused_content_is_never_a_reason_to_switch_model(self):
        backend = FailingProfile("beta", reason="simulated_dropout")
        temporary, store, coordinator, spec = arena(
            backend, pool=self.POOL, reserve=profile("delta", "family-d"))
        with temporary, store:
            status = coordinator.start(spec)
            events = failover_events(store, status.run.id)
        self.assertEqual(events, {})
        self.assertEqual(status.outcome["result"], "not_approved")

    def test_a_reserve_of_the_same_model_as_another_role_is_not_independent(self):
        backend = FailingProfile("beta")
        twin = {**profile("delta", "family-d"),
                "model": multi_agent_tests.profiles()["judge"]["model"]}
        temporary, store, coordinator, spec = arena(backend, pool=self.POOL, reserve=twin)
        with temporary, store:
            status = coordinator.start(spec)
            events = failover_events(store, status.run.id)
        self.assertIn(program.FAILOVER_UNAVAILABLE, events)
        self.assertNotIn(program.FAILOVER_STARTED, events)
        self.assertEqual(status.outcome["result"], "not_approved")

    def test_only_infrastructure_failures_open_a_failover(self):
        for reason in ("failed:process_exit_1", "failed:provider_unavailable",
                       "failed:rate_limited", "failed:timeout", "failed:authentication"):
            self.assertTrue(program._infrastructure_failure(reason), reason)
        for reason in ("failed:simulated_dropout", "multi_agent_output_invalid_json",
                       "failed:permission_denied", None):
            self.assertFalse(program._infrastructure_failure(reason), reason)


class HistoricalVerdictTests(unittest.TestCase):
    def test_a_run_created_before_the_tolerance_keeps_its_historical_verdict(self):
        import json
        import sqlite3

        backend = MultiAgentBackend(fail_candidates={3})
        helper = multi_agent_tests.MultiAgentIntelligenceTests()
        temporary, _, _, store, coordinator, compiled, _ = helper._run(
            "arena", "arena with three alternatives", topology="arena", fanout=3,
            backend=backend)
        with temporary, store:
            status = coordinator.start(compiled.program_spec)
            run_id = status.run.id
            self.assertEqual(status.outcome["result"], "approved")  # règles v2
            self.assertIsNone(status.outcome["reevaluation"])
            # Run créé avant la version 2 des règles : sa configuration n'en porte pas.
            with sqlite3.connect(store.database_path) as connection:
                config = json.loads(connection.execute(
                    "SELECT config_json FROM runs WHERE id = ?", (run_id,)).fetchone()[0])
                config.pop("outcome_rules")
                connection.execute("UPDATE runs SET config_json = ? WHERE id = ?",
                                   (json.dumps(config), run_id))
            events = len(store.list_events(run_id))
            outcome = coordinator.outcome(run_id)
            self.assertEqual(len(store.list_events(run_id)), events)  # aucune preuve écrite
        self.assertEqual(outcome["result"], "not_approved")
        self.assertIn("candidates_missing", outcome["reasons"])
        self.assertEqual(outcome["reevaluation"]["result"], "approved")
        self.assertIn("pas le résultat exécuté", outcome["reevaluation"]["note"])


class ProportionateSelectionTests(unittest.TestCase):
    def profiles(self):
        return multi_agent_tests.profiles()

    def test_a_simple_write_takes_one_writer_and_an_independent_controller(self):
        profiles = self.profiles()
        roles = plan_roles(list(profiles), profiles, task_type="bug_fix",
                           methodology="bug-fix", max_producers=1)
        self.assertEqual(len(roles.producers), 1)
        self.assertEqual(roles.synthesizer, roles.producers[0])
        self.assertNotEqual(roles.judge, roles.synthesizer)
        self.assertTrue(roles.independent)

    def test_two_profiles_of_one_model_are_not_an_independent_controller(self):
        profiles = {"a": profile("a", "family-a"), "b": profile("b", "family-b")}
        profiles["b"]["model"] = profiles["a"]["model"]
        from model_selection import SelectionError

        with self.assertRaises(SelectionError):
            plan_roles(["a", "b"], profiles, task_type="bug_fix", methodology="bug-fix",
                       max_producers=1)

    def test_simple_complex_and_ambiguous_writes_are_told_apart(self):
        import potato

        simple = ("corrige le bug du total mensuel",
                  "ajoute un champ email au formulaire client",
                  "renomme la fonction calc en compute",
                  "corrige le bug pour que tous les tests passent",
                  "ajoute un test complet pour le rapport mensuel")
        complex_ = ("refactoring complet de toute l'architecture du module de facturation",
                    "réécris toute l'application en TypeScript",
                    "migre le stockage des factures vers PostgreSQL",
                    "refonte du module de paiement",
                    "renomme tout le module de facturation et ses dépendances",
                    "corrige ce bug critique en production")
        for request in simple:
            self.assertTrue(potato._simple_write(request), request)
        for request in complex_:
            self.assertFalse(potato._simple_write(request), request)
        # Sans jugement explicite du routeur : la méthode la plus sûre (l'arène).
        self.assertFalse(potato._simple_write("améliore la facturation"))

    def test_the_router_judgement_decides_the_proportion(self):
        import potato

        self.assertTrue(potato._simple_write("corrige ce bug du rapport mensuel"))
        self.assertFalse(potato._simple_write("compare trois approches pour corriger ce bug"))
        self.assertFalse(potato._simple_write(
            "corrige ce bug critique en production sur les paiements"))


if __name__ == "__main__":
    unittest.main()
