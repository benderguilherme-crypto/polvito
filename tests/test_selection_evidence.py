"""Lecture honnête des preuves de sélection : absence ≠ note nulle, mesuré ≠ comparé.

Réel (29 oct.) : `claude-writer` n'avait aucune note déclarée, lue comme 0 ; il n'était
jamais choisi pour écrire, donc jamais mesuré, et Codex accumulait seul des mesures
d'écriture. Ces tests figent la lecture corrigée, sans aucun appel de modèle.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import unittest

from model_selection import (_evidence_basis, _role_rankings, declared_from_same_model,
                             plan_roles, same_model_siblings)
from performance import PerformanceSnapshot
from selection import calibrated_policy, select_profile_for_role

WRITE = ("write_isolated_workspace", "execute_commands", "write_code")


def profile(profile_id, *, model, quals=None, writer=False, review=True):
    capabilities = {"read_workspace": "validated", "structured_output": "validated",
                    "review": "validated" if review else "untested",
                    "judge": "validated" if review else "untested"}
    capabilities.update({name: "validated" if writer else "rejected" for name in WRITE})
    return {"id": profile_id, "adapter": f"adapter-{model}", "model": model,
            "family": f"family-{model}", "auth_ref": f"auth-{profile_id}",
            "capabilities": capabilities,
            "options": {"available": True, "qualifications": dict(quals or {})}}


PROFILES = {
    "opus": profile("opus", model="opus", quals={"bug_fix": 0.65, "judge": 0.9}),
    "opus-writer": profile("opus-writer", model="opus", writer=True),
    "gpt": profile("gpt", model="gpt", quals={"bug_fix": 1.0, "judge": 0.8}, writer=True),
    "lonely": profile("lonely", model="lonely", writer=True),
}


def writer_outcome(profile_id, passed):
    return {"profile_id": profile_id, "provider_id": None, "dimension": "outcome",
            "key": "writer/bug_fix", "sample_count": passed, "success_count": passed,
            "task_failure_count": 0, "infra_failure_count": 0, "success_rate": 1.0,
            "mean_duration_seconds": None, "status": "measured",
            "provenance": {"record_count": passed, "digest": "d" * 64, "neutral_count": 0,
                           "by_signal": {"writer/official_recipes": {
                               "success": passed, "failure": 0, "neutral": 0}}}}


class DeclaredAbsenceIsNotZero(unittest.TestCase):
    def test_a_profile_without_notes_takes_those_of_its_own_model(self):
        found = declared_from_same_model(["opus-writer", "gpt"], PROFILES)
        self.assertEqual(found, {"opus-writer": "opus"})

    def test_an_auto_qualified_profile_never_borrows_hand_declared_notes(self):
        newcomer = profile("auto-opus", model="opus", writer=True)
        newcomer["options"]["auto_qualified"] = True
        self.assertEqual(declared_from_same_model(["auto-opus"],
                                                  {**PROFILES, "auto-opus": newcomer}), {})

    def test_no_note_is_borrowed_from_another_model(self):
        self.assertEqual(declared_from_same_model(["lonely", "gpt"], PROFILES), {})

    def test_the_role_plan_says_the_notes_are_borrowed_and_declared(self):
        plan = plan_roles(["opus-writer", "gpt", "opus"], PROFILES, task_type="bug_fix",
                          methodology="bug-fix")
        self.assertIn("Notes déclarées de opus reprises pour opus-writer (même modèle, aucune "
                      "note propre) : déclarées, pas mesurées.", plan.explanation)


class MeasuredIsNotCompared(unittest.TestCase):
    def decision(self):
        inventory = {item: dict(PROFILES[item], id=item) for item in ("gpt", "lonely")}
        return select_profile_for_role(
            inventory, role="bug_fix", required_capabilities=WRITE,
            evidence_keys=(("outcome", "writer/bug_fix"),), declared_key="bug_fix",
            snapshot=PerformanceSnapshot({"qualifications": [writer_outcome("gpt", 14)],
                                          "min_samples": 3}),
            count=2)

    def test_an_unmeasured_competitor_is_named_not_condemned(self):
        decision = self.decision()
        self.assertEqual(decision.selected, "gpt")
        self.assertEqual(decision.unmeasured_competitors, ("lonely",))
        self.assertTrue(any("comparison incomplete" in line for line in decision.rationale))
        self.assertEqual(decision.as_dict()["unmeasured_competitors"], ["lonely"])

    def test_without_measurement_nothing_is_added(self):
        inventory = {item: dict(PROFILES[item], id=item) for item in ("gpt", "lonely")}
        decision = select_profile_for_role(inventory, role="bug_fix",
                                           required_capabilities=WRITE, declared_key="bug_fix")
        self.assertEqual(decision.unmeasured_competitors, ())
        self.assertNotIn("unmeasured_competitors", decision.as_dict())

    def test_the_role_plan_states_the_comparison_is_missing(self):
        lines = _evidence_basis([self.decision().as_dict()], "bug-fix", "opus",
                                profiles=PROFILES)
        self.assertTrue(any(line.startswith("Non comparatif (bug_fix) : gpt a des mesures, "
                                            "lonely aucune") for line in lines))

    def test_a_sibling_profile_of_the_same_model_is_not_a_missing_comparison(self):
        decision = dict(self.decision().as_dict(), selected="opus",
                        unmeasured_competitors=["opus-writer"])
        lines = _evidence_basis([decision], "bug-fix", None, profiles=PROFILES)
        self.assertFalse(any(line.startswith("Non comparatif") for line in lines))


def bench(profile_id, category, successes, attempts, context=None):
    return {"profile_id": profile_id, "provider_id": None, "dimension": "benchmark_category",
            "key": category, "sample_count": attempts, "success_count": successes,
            "task_failure_count": attempts - successes, "infra_failure_count": 0,
            "success_rate": successes / attempts, "mean_duration_seconds": 30.0,
            "status": "measured" if attempts >= 3 else "insufficient_data",
            "provenance": {"case_ids": [f"c{i}" for i in range(attempts)],
                           **({"execution_context": context} if context else {})}}


def launches(profile_id, successes, attempts):
    return {"profile_id": profile_id, "provider_id": None, "dimension": "technical",
            "key": "launch", "sample_count": attempts, "success_count": successes,
            "task_failure_count": 0, "infra_failure_count": attempts - successes,
            "success_rate": successes / attempts, "mean_duration_seconds": 10.0,
            "status": "measured", "failure_counts": {}}


CALIBRATED = calibrated_policy("quality_first", scope="run")


class BenchmarkMeasuresTheModel(unittest.TestCase):
    """Réel (1er nov.) : le banc rangeait Claude sous `claude-default`, lecture seule dans
    Potato ; le rédacteur `claude-writer` (même modèle) restait sans mesure et perdait."""

    def writer_decision(self, *entries, policy=CALIBRATED):
        ranked = _role_rankings(["opus-writer", "gpt", "opus"], PROFILES, policy=policy,
                                snapshot=PerformanceSnapshot({"qualifications": list(entries),
                                                              "min_samples": 3}),
                                task_type="bug_fix")
        ranked("bug_fix", WRITE)
        return ranked.decisions[-1]

    def test_the_writer_profile_reads_the_benchmark_of_its_model(self):
        decision = self.writer_decision(bench("opus", "bug", 6, 6), bench("gpt", "bug", 4, 6))
        merits = {item["profile_id"]: item for item in decision["merits"]}
        self.assertEqual(merits["opus-writer"]["measured_from"], "opus")
        self.assertEqual(merits["opus-writer"]["data_sufficiency"], "measured")
        self.assertEqual(decision["unmeasured_competitors"] if "unmeasured_competitors"
                         in decision else [], [])
        # 6/6 contre 4/6 : non séparés (test exact) ; c'est un départage, pas un meilleur.
        self.assertFalse(decision["leader_separated"])

    def test_the_plan_says_where_the_measure_comes_from_and_that_it_is_a_tie(self):
        plan = plan_roles(["opus-writer", "gpt", "opus"], PROFILES, task_type="bug_fix",
                          methodology="bug-fix", policy=CALIBRATED,
                          snapshot=PerformanceSnapshot({"qualifications": [
                              bench("opus", "bug", 6, 6), bench("gpt", "bug", 4, 6)],
                              "min_samples": 3}))
        self.assertIn("Mesure de banc de opus reprise pour opus-writer (même modèle, aucune "
                      "mesure propre) : mesurée sur ce modèle, pas sur ce profil.",
                      plan.explanation)
        self.assertTrue(any(line.startswith("Égalité (writer) : aucun écart significatif")
                            for line in plan.explanation))

    def test_own_measurement_wins_over_the_sibling(self):
        decision = self.writer_decision(bench("opus", "bug", 6, 6), bench("opus-writer", "bug", 1, 3),
                                        bench("gpt", "bug", 4, 6))
        merits = {item["profile_id"]: item for item in decision["merits"]}
        self.assertNotIn("measured_from", merits["opus-writer"])
        self.assertEqual(merits["opus-writer"]["evidence"]["successes"], 1)

    def test_no_measurement_is_borrowed_from_another_model(self):
        self.assertNotIn("lonely", same_model_siblings(["lonely"], PROFILES))
        self.assertEqual(same_model_siblings(["opus-writer"], PROFILES)["opus-writer"],
                         (["opus"], ["opus"]))

    def test_launch_reliability_needs_the_same_client(self):
        other_client = dict(PROFILES["opus"], adapter="another-client")
        found = same_model_siblings(["opus-writer"], {**PROFILES, "opus": other_client})
        self.assertEqual(found["opus-writer"], (["opus"], []))


class RouterReadsTheSameModelEvidence(unittest.TestCase):
    """Réel (1er nov.) : le routeur des demandes naturelles disait encore « aucune mesure
    pour claude-writer » et faisait toujours écrire l'autre modèle."""

    def test_the_router_inventory_carries_same_model_measurements(self):
        from routing import _with_same_model_evidence

        inventory = _with_same_model_evidence(
            {item: dict(PROFILES[item], id=item) for item in ("opus", "opus-writer", "gpt")})
        self.assertEqual(inventory["opus-writer"]["options"]["measured_from"], ["opus"])
        self.assertNotIn("measured_from", PROFILES["opus-writer"]["options"])  # copie
        decision = select_profile_for_role(
            inventory, role="bug_fix", required_capabilities=WRITE,
            evidence_keys=(("outcome", "writer/bug_fix"), ("benchmark_category", "bug")),
            declared_key="bug_fix",
            snapshot=PerformanceSnapshot({"qualifications": [
                bench("opus", "bug", 6, 6), writer_outcome("gpt", 14)], "min_samples": 3}),
            count=2)
        self.assertEqual(decision.unmeasured_competitors, ())
        self.assertEqual(decision.ranked[0], "opus-writer")  # égalité : le moins mesuré


    def test_the_router_never_reviews_a_writer_with_another_profile_of_its_model(self):
        # Réel (2 nov.) : à qualité égale, claude-default (même modèle que claude-writer)
        # relisait son rédacteur ; le Program refusait alors le run avant tout appel.
        from routing import IntelligenceRouter

        scarce = dict(PROFILES["gpt"], id="gpt")
        scarce["options"] = {**scarce["options"], "scarce_credits": True}
        inventory = {"opus": dict(PROFILES["opus"], id="opus"),
                     "opus-writer": dict(PROFILES["opus-writer"], id="opus-writer"),
                     "gpt": scarce}
        router = IntelligenceRouter(inventory)
        team = router._select_team({"task_type": "bug_fix", "topology": "solo",
                                    "needs_write": True})
        self.assertEqual((team.writer, team.reviewer), ("opus-writer", "gpt"))

class TiesGoToTheLeastMeasured(unittest.TestCase):
    def decide(self, *entries):
        inventory = {item: dict(PROFILES[item], id=item) for item in ("gpt", "lonely")}
        return select_profile_for_role(
            inventory, role="bug_fix", required_capabilities=WRITE,
            evidence_keys=(("benchmark_category", "bug"),), declared_key="bug_fix",
            snapshot=PerformanceSnapshot({"qualifications": list(entries), "min_samples": 3}),
            policy=CALIBRATED, count=2)

    def test_an_unseparated_tie_gives_the_work_to_the_less_measured(self):
        decision = self.decide(bench("gpt", "bug", 8, 9), bench("lonely", "bug", 3, 3))
        self.assertEqual(decision.ranked, ("lonely", "gpt"))
        self.assertEqual(decision.order_basis["decided_by"], "least_measured")
        self.assertFalse(decision.leader_separated)

    def test_equal_measurement_falls_back_to_declared_notes_said_as_such(self):
        decision = self.decide(bench("gpt", "bug", 3, 3), bench("lonely", "bug", 3, 3))
        self.assertEqual(decision.ranked[0], "gpt")
        self.assertEqual(decision.order_basis["decided_by"], "declared_qualification")

    def test_a_significant_gap_still_decides(self):
        decision = self.decide(bench("gpt", "bug", 1, 12), bench("lonely", "bug", 12, 12))
        self.assertEqual(decision.ranked[0], "lonely")
        self.assertTrue(decision.leader_separated)


class CurrentReadingTies(unittest.TestCase):
    """Lecture opérationnelle (non calibrée) : même règle d'égalité avant les notes."""

    def test_an_unseparated_measured_tie_goes_to_the_less_measured(self):
        inventory = {item: dict(PROFILES[item], id=item) for item in ("gpt", "lonely")}
        decision = select_profile_for_role(
            inventory, role="bug_fix", required_capabilities=WRITE,
            evidence_keys=(("benchmark_category", "bug"),), declared_key="bug_fix",
            snapshot=PerformanceSnapshot({"qualifications": [
                bench("gpt", "bug", 8, 9), bench("lonely", "bug", 3, 3)], "min_samples": 3}),
            count=2)
        self.assertEqual(decision.ranked, ("lonely", "gpt"))


class ScarceCreditsAreSpared(unittest.TestCase):
    """Contrat produit (docs/CONTRAT-PRODUIT.md, §2) : Codex est autorisé mais ses crédits
    sont plus limités. À qualité non départagée par une mesure, l'accès aux crédits rares
    passe après les autres, avant toute note déclarée ; une qualité mesurée décide toujours."""

    def inventory(self):
        scarce = dict(PROFILES["gpt"], id="gpt")
        scarce["options"] = {**scarce["options"], "scarce_credits": True}
        return {"gpt": scarce, "lonely": dict(PROFILES["lonely"], id="lonely")}

    def decide(self, *entries, policy=None):
        return select_profile_for_role(
            self.inventory(), role="bug_fix", required_capabilities=WRITE,
            evidence_keys=(("benchmark_category", "bug"),), declared_key="bug_fix",
            snapshot=PerformanceSnapshot({"qualifications": list(entries), "min_samples": 3}),
            policy=policy, count=2)

    def test_without_any_measure_the_scarce_access_goes_after_despite_its_declared_note(self):
        decision = self.decide()
        self.assertEqual(decision.ranked, ("lonely", "gpt"))
        self.assertTrue(any("scarce credits last" in line for line in decision.rationale))

    def test_an_unseparated_measured_tie_spares_the_scarce_access(self):
        for policy in (None, CALIBRATED):
            decision = self.decide(bench("gpt", "bug", 3, 3), bench("lonely", "bug", 3, 3),
                                   policy=policy)
            self.assertEqual(decision.ranked[0], "lonely")
        self.assertEqual(decision.order_basis["decided_by"], "scarce_credits")

    def test_a_measured_quality_still_wins_over_scarcity(self):
        decision = self.decide(bench("gpt", "bug", 12, 12), bench("lonely", "bug", 1, 12))
        self.assertEqual(decision.ranked[0], "gpt")
        decision = self.decide(bench("gpt", "bug", 3, 3))  # mesuré contre jamais mesuré
        self.assertEqual(decision.ranked[0], "gpt")

    def test_the_plan_says_it_spares_the_scarce_credits_and_that_it_is_no_note(self):
        lines = _evidence_basis([{"role": "bug_fix", "confidence": "insufficient_data",
                                  "merits": [{"profile_id": "gpt", "scarce_credits": True},
                                             {"profile_id": "lonely"}]}], "bug-fix", None)
        self.assertTrue(any(line.startswith("Crédits limités : gpt") and "ni une note" in line
                            for line in lines))


if __name__ == "__main__":
    unittest.main()
