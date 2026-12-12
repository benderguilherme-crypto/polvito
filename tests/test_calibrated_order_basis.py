"""Lecture calibrée : l'ordre dit sur quoi il repose, jamais une fausse supériorité.

Cas réel (campagne arch-v2-1, 14 oct 2026) : codex 9/9, grok 8/9, claude 5/9,
aucun écart significatif ; l'ordre calibré venait du départage par note
déclarée, alors que la justification parlait de « mérite mesuré ». Les
décisions ne changent pas : seule l'explication devient fidèle.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import unittest

from test_absolute_evidence_priority import bench
from test_selection_calibration import CALIBRATED, choose, profile, snapshot

DECLARED = {"claude": 1.0, "codex": 0.85, "grok": 0.75}
PROFILES = [profile(name, quals={"architecture": value}) for name, value in DECLARED.items()]


def decide(view, policy=CALIBRATED):
    return choose(view, PROFILES, "architecture", policy=policy)


class OrderBasis(unittest.TestCase):
    CAMPAIGN = snapshot(bench("codex", "architecture", 9, 9), bench("grok", "architecture", 8, 9),
                        bench("claude", "architecture", 5, 9))

    def test_an_unseparated_tier_is_reported_as_a_tie_break(self):
        decision = decide(self.CAMPAIGN)
        basis = decision.as_dict()["order_basis"]
        self.assertEqual(decision.ranked, ("claude", "codex", "grok"))  # inchangé
        self.assertFalse(decision.leader_separated)
        self.assertEqual(basis["rule"], "tie_break")
        self.assertEqual(sorted(basis["tier"]), ["claude", "codex", "grok"])
        # Rien d'autre ne les distingue ici : la note déclarée, en dernier recours.
        self.assertEqual(basis["tie_break"][-2:], ["declared_qualification", "profile_id"])
        self.assertEqual(basis["decided_by"], "declared_qualification")
        self.assertEqual(basis["declared"], DECLARED)
        # Classement observé, distinct de l'ordre retenu, avec son incertitude.
        self.assertEqual([(item["profile_id"], item["successes"], item["attempts"])
                          for item in basis["observed"]],
                         [("codex", 9, 9), ("grok", 8, 9), ("claude", 5, 9)])
        self.assertTrue(all(len(item["interval"]) == 2 for item in basis["observed"]))
        text = " ".join(decision.rationale)
        self.assertIn("NO measured separation", text)
        self.assertIn("not a ranking", text)
        self.assertNotIn("merit ranked on measured evidence", text)

    def test_a_separated_leader_is_reported_as_measured(self):
        view = snapshot(bench("codex", "architecture", 9, 10), bench("grok", "architecture", 3, 10),
                        bench("claude", "architecture", 3, 10))
        basis = decide(view).as_dict()["order_basis"]
        self.assertEqual((basis["rule"], basis["tier"], basis["tie_break"]), ("separated", ["codex"], None))

    def test_without_measurement_the_order_is_declared(self):
        basis = decide(snapshot()).as_dict()["order_basis"]
        self.assertEqual(basis["rule"], "unmeasured")

    def test_the_operational_reading_is_unchanged(self):
        decision = decide(self.CAMPAIGN, policy="quality_first")
        self.assertEqual(decision.ranked, ("codex", "grok", "claude"))
        self.assertNotIn("order_basis", decision.as_dict())
        self.assertNotIn("leader_separated", decision.as_dict())
        self.assertTrue(any(line.startswith("merit ranked on measured evidence")
                            for line in decision.rationale))


if __name__ == "__main__":
    unittest.main()
