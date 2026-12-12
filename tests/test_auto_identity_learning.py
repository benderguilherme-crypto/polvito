"""Modèles auto-qualifiés Codex (19 oct.) : explorés, mais apprentissage signalé impossible
tant que l'identité servie n'est pas confirmée par le fournisseur.

Run réel p2-v03 : `gpt-5.6-luna` a répondu 4 fois sur le chemin dédié sans en-tête
`openai-model` (`served_confirmation.status = absent`) ; le client ne nomme aucun modèle.
Aucune preuve fiable n'existe hors ligne : l'exploration reste, les observations brutes
restent, elles sortent des classements (D3), et le plan le dit. Une autorisation de
l'opérateur (exploration, pool) ne devient jamais une confirmation. Aucun appel.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import unittest

from model_selection import identity_can_learn
from test_governed_exploration import NEW, POOL, newcomer, plan, pool_profiles


def with_identity(status):
    profiles = pool_profiles()
    profiles[NEW]["options"]["auto_qualification"] = {"served_identity": status}
    return profiles


class LearningSignalTests(unittest.TestCase):
    def test_an_unconfirmed_explorer_still_explores_and_the_plan_says_it_cannot_learn(self):
        result = plan(POOL, with_identity("unconfirmed"), explore=True)
        self.assertEqual(result.explorers, (NEW,))
        self.assertEqual(result.trace["exploration"]["cannot_learn"], [NEW])
        self.assertTrue(any(line.startswith(f"Apprentissage impossible pour {NEW}")
                            for line in result.explanation))

    def test_a_provider_confirmed_explorer_has_no_such_warning(self):
        result = plan(POOL, with_identity("provider_confirmed"), explore=True)
        self.assertEqual(result.trace["exploration"]["cannot_learn"], [])
        self.assertFalse(any("Apprentissage impossible" in line for line in result.explanation))

    def test_operator_authorisation_is_never_a_confirmation(self):
        profile = newcomer(join=True)  # rejoint les pools : autorisation, pas une preuve
        profile["options"]["auto_qualification"] = {"served_identity": "unconfirmed"}
        self.assertFalse(identity_can_learn(profile))
        self.assertFalse(identity_can_learn(newcomer()))  # aucune information : non
        configured = json.loads(json.dumps(pool_profiles()["codex-default"]))
        self.assertTrue(identity_can_learn(configured))  # règle de chaque appel inchangée


if __name__ == "__main__":
    unittest.main()
