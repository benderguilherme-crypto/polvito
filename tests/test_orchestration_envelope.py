"""Préparation d'une orchestration : une enveloppe insuffisante est refusée hors ligne.

Même calcul que la commande enfant (plan des rôles, programme compilé, règle du
garde, réservations du governor), mais avant tout contrôle de connexion, tout appel
de modèle et toute création de run. Le contrôle au lancement reste en place.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import sqlite3
import unittest
from unittest import mock

import orchestration as orch
from orchestration_fixtures import OrchestrationFixture
from orchestration_view import plan_lines

FEATURE = "/feature UNIT-ALPHA ajoute alpha() avec son test"
REAL_PRINT = print


class EnvelopeTests(OrchestrationFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.probes = []
        probe = self.ok_probe

        def counted(profile, **options):
            self.probes.append(profile["id"])
            return probe(profile, **options)

        patcher = mock.patch("model_probe.probe_profile", counted)
        patcher.start()
        self.addCleanup(patcher.stop)

    def nothing_spent(self):
        self.assertEqual(self.probes, [])  # aucun contrôle de connexion
        self.assertEqual(self.writers.calls, [])  # aucun appel de modèle
        path = self.runtime / "governor.db"
        if path.is_file():
            with sqlite3.connect(path) as connection:
                self.assertEqual(connection.execute(
                    "SELECT COUNT(*) FROM reservations").fetchone()[0], 0)

    def test_an_offline_refusal_carries_its_exact_reason(self):
        # Aucun profil capable d'écrire : le refus hors ligne nomme sa cause
        # (écrite sur la sortie d'erreur), pas un message générique.
        self.models = "reader-r,reader-s"
        with mock.patch("builtins.print", REAL_PRINT):  # le montage rend print muet
            plan = self.prepare([FEATURE])
        self.assertEqual(plan.state, orch.REFUSED)
        reason = " ".join(plan.reasons)
        self.assertIn("write_code", reason)
        self.assertNotIn("refusé avant tout appel de modèle", reason)
        self.nothing_spent()

    def test_the_trial_envelope_is_refused_before_any_check_or_call(self):
        # Même règle que l'essai réel, pour l'écriture proportionnée (rédacteur +
        # contrôleur) : limite d'un run 7, une commande réservée → 6, pour 10 tâches : le
        # rédacteur et sa relecture indépendante, puis 8 conditionnelles (réparations,
        # révision après clarification, ronde de contestation, et leurs relectures) ;
        # même sans la ronde retirable (8), elles ne tiennent pas dans 6.
        self.budget_file(7)
        plan = self.prepare(["--budget 7 " + FEATURE], budget=24)
        self.assertEqual(plan.state, orch.REFUSED)
        reason = " ".join(plan.reasons)
        for expected in ("enveloppe insuffisante, refus avant tout contrôle de connexion",
                         "limite effective du travail, 6 (limite d'un run 7",
                         "10 tâche(s) de modèle prévues (2 du parcours, 8 de correction "
                         "conditionnelle)",
                         "1 commande(s) officielle(s) réservée(s) par le governor",
                         "3 contrôle(s) de connexion, comptés à part", "plafond global 24"):
            self.assertIn(expected, reason)
        envelope = plan.objectives[0]["envelope"]
        self.assertEqual((envelope["model_tasks"], envelope["planned"], envelope["holds"],
                          envelope["work_limit"]), (10, 2, 1, 6))
        self.nothing_spent()
        self.assertFalse((self.runtime / "runtime.db").exists()
                         and sqlite3.connect(self.runtime / "runtime.db").execute(
                             "SELECT COUNT(*) FROM runs").fetchone()[0])
        with self.assertRaises(orch.OrchestrationRefused):
            self.execute(plan)  # un contrat refusé ne se lance pas
        self.nothing_spent()

    def test_an_objective_share_below_its_own_path_is_refused(self):
        plan = self.prepare(["--budget 2 " + FEATURE], budget=24)
        self.assertEqual(plan.state, orch.REFUSED)
        self.assertIn("part de 2 insuffisante — le parcours lui-même engage 2 tâche(s) de "
                      "modèle et 1 commande(s) réservée(s)", " ".join(plan.reasons))
        self.nothing_spent()

    def test_a_sufficient_envelope_is_shown_then_runs_with_its_launch_checks(self):
        self.budget_file(9)
        plan = self.prepare([FEATURE], budget=24)
        self.assertEqual(plan.state, orch.PREPARED, plan.reasons)
        shown = "\n".join(plan_lines(plan))
        self.assertIn("enveloppe vérifiée hors ligne : 2 tâche(s) de modèle du parcours + 8 "
                      "de correction", shown)
        self.assertIn("limite du travail 8 (run 9)", shown)
        self.nothing_spent()  # la préparation n'a rien dépensé
        import potato

        reports, real = [], potato._final_report

        def recorded(*arguments, **options):
            reports.append(options.get("use_model"))
            return real(*arguments, **options)

        with mock.patch.object(potato, "_final_report", recorded):
            store, run, rows = self.execute(plan)
        self.assertEqual(rows["1"]["state"], "done")
        # Compte rendu sans narration de modèle : rien hors de la part de l'objectif.
        self.assertEqual(reports, [False])
        # Au lancement, un contrôle par profil planifié : rédacteur et contrôleur ;
        # le troisième profil autorisé reste en réserve, ni vérifié ni appelé.
        self.assertEqual(sorted(self.probes), ["reader-s", "writer-a"])
        self.assertTrue((self.repo / "alpha.py").is_file())
        # Tout ce qui est réservé l'est dans les parts de l'orchestration : aucun appel
        # (compte rendu narré compris) hors du plafond commun.
        spent = orch.consumption(self.runtime, store.list_events(plan.plan_id))
        with sqlite3.connect(self.runtime / "governor.db") as connection:
            rows = connection.execute(
                "SELECT root_run_id, profile_id FROM reservations WHERE state IN "
                "('proposed','committed','settled_unknown')").fetchall()
        roots = {item["root"] for item in self.events(store, plan.plan_id, orch.ALLOCATED_EVENT)}
        self.assertEqual([row for row in rows if row[0] not in roots], [])
        self.assertEqual(spent["models"] + spent["commands"], len(rows))


if __name__ == "__main__":
    unittest.main()
