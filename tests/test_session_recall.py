"""/recall et /bro : historique du projet restitué sans modèle, états distincts, identité
du dépôt respectée, sources absentes ou corrompues jamais reconstituées."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import shutil
import sqlite3
import unittest

try:
    import tests.explain_fixtures as fx
    import tests.test_session as base
except ImportError:
    import explain_fixtures as fx
    import test_session as base


class Silent:
    """Narrateur qui échoue s'il est appelé : /recall et /bro n'appellent aucun modèle."""

    def __getattr__(self, name):
        raise AssertionError(f"modèle appelé ({name})")

    def __call__(self, *args, **kwargs):
        raise AssertionError("modèle appelé")


class RecallTests(fx.ExplainFixture, unittest.TestCase):
    def analysed(self, session, question):
        self.ask(session, f"/why {question}")
        self.ask(session, "oui")

    def test_several_works_are_offered_as_choices_then_detailed_without_model(self):
        session = self.session(narrator=Silent())
        self.analysed(session, "pourquoi total applique la taxe ?")
        self.analysed(session, "pourquoi pricing.py a été renommé ?")
        self.ask(session, "/blast-radius changer total dans billing.py")
        runs, estimates, before = self.run_count(), len(self.estimates), self.local_state()
        shown = self.ask(session, "/recall pourquoi")
        self.assertIn("2 travaux correspondent", shown)
        self.assertIn("Réponds par son numéro", shown)
        self.assertEqual(session.store.get(session.session.id).pending["kind"], "recall_choice")
        detail = self.ask(session, "2")
        self.assertIn("Objectif : pourquoi total applique la taxe ?", detail)
        self.assertIn("États : exécuté ✓", detail)
        self.assertIn(f"Explication liée à la révision {self.shas['helpers'][:12]} (= HEAD "
                      "actuel)", detail)
        self.assertIn("Sources consultées : billing.py:5", detail)
        blast = self.ask(session, "/recall changer total")
        self.assertIn("Impact observé alors : cli.py", blast)
        self.assertEqual((self.run_count(), len(self.estimates)), (runs, estimates))
        self.assertEqual(self.local_state(), before)

    def test_proposed_only_is_never_shown_as_done(self):
        session = self.session()
        self.ask(session, "/why pourquoi tax.py existe ?")
        self.ask(session, "non")
        shown = self.ask(session, "/recall tax.py")
        self.assertIn("États : proposé (jamais exécuté)", shown)
        self.assertNotIn("exécuté ✓", shown)

    def test_static_analysis_teach_title_and_superseded_proposals(self):
        session = self.session(launcher=self.launcher(synthesis=fx.HOW_RESULT,
                                                      role="how_synthesizer"))
        self.ask(session, "/blast-radius changer total dans billing.py")
        self.ask(session, "/teach comment total calcule le prix")
        self.ask(session, "non")
        self.ask(session, "/teach comment total calcule le prix")
        self.ask(session, "oui")
        shown = self.ask(session, "/recall")
        self.assertIn("analyse statique faite (sans modèle, rien à appliquer)", shown)
        self.assertIn("[teach] run ", shown)
        self.assertIn("comment total calcule le prix — exécuté ✓", shown)
        self.assertNotIn("Explique progressivement", shown)  # la consigne interne reste interne
        self.assertNotIn("proposé (jamais exécuté)", shown)  # proposition reprise ensuite

    def test_no_match_says_so(self):
        session = self.session()
        self.assertIn("Aucun travail antérieur trouvé pour « cryptographie »",
                      self.ask(session, "/recall cryptographie"))

    def test_bro_is_seven_lines_at_most_and_names_what_is_missing(self):
        session = self.session(narrator=Silent())
        self.analysed(session, "pourquoi total applique la taxe ?")
        runs = self.run_count()
        start = len(self.output)
        self.ask(session, "/bro")
        lines = self.output[start:]
        self.assertLessEqual(len(lines), 7)
        text = "\n".join(lines)
        for label in ("Objectif :", "État :", "Résultat :", "Blocage :", "Prochaine action",
                      "Source : run"):
            self.assertIn(label, text)
        self.assertIn("total() ajoute la TVA", text)
        self.assertIn("Manque : prochaine action", text)
        self.assertEqual(self.run_count(), runs)

    def test_old_explanation_stays_bound_to_its_revision(self):
        session = self.session()
        self.analysed(session, "pourquoi total applique la taxe ?")
        head = fx.commit(self.repo, {"tax.py": "RATE = 0.21\n"}, "Raise VAT",
                         "2026-02-01T10:00:00")
        shown = self.ask(session, "/recall taxe")
        self.assertIn(f"liée à la révision {self.shas['helpers'][:12]} ; HEAD actuel "
                      f"{head[:12]} : elle ne décrit pas forcément le code actuel", shown)

    def test_corrupted_or_missing_sources_are_absent_not_rebuilt(self):
        session = self.session()
        self.analysed(session, "pourquoi total applique la taxe ?")
        connection = sqlite3.connect(self.root / "runtime.db")
        connection.execute("UPDATE potato_explanations SET sources_json = '{corrompu'")
        connection.execute("INSERT INTO potato_explanations SELECT 'ghost', session_id, "
                           "workspace, identity, kind, 'pourquoi fantome ?', revision, "
                           "uncommitted_json, 'run-introuvable', '{}', created_at "
                           "FROM potato_explanations LIMIT 1")
        connection.commit()
        connection.close()
        shown = self.ask(session, "/recall taxe")
        self.assertIn("enregistrement illisible (non reconstitué)", shown)
        ghost = self.ask(session, "/recall fantome")
        self.assertIn("preuves du run run-intr absentes ou illisibles", ghost)
        self.assertIn("lancé, non terminé (état inconnu)", ghost)

    def test_two_projects_never_borrow_each_other(self):
        other = self.tmp / "other"
        fx.make_ledger(other)
        fx.commit(other, {"extra.py": "X = 1\n"}, "Other project", "2026-03-01T10:00:00")
        foreign = self.session(repo=other, launcher=self.launcher(repo=other))
        self.analysed(foreign, "pourquoi extra.py existe ?")
        mine = self.session()
        self.assertIn("Aucun travail antérieur", self.ask(mine, "/recall extra.py"))
        self.assertIn("Aucun travail antérieur", self.ask(mine, "/bro"))

    def test_same_path_with_another_repository_is_ignored(self):
        session = self.session()
        self.analysed(session, "pourquoi total applique la taxe ?")
        session.store.close()
        shutil.rmtree(self.repo)
        self.repo.mkdir()
        fx.git(self.repo, "init", "-q", "-b", "main")
        fx.git(self.repo, "config", "user.email", "x@example.com")
        fx.git(self.repo, "config", "user.name", "X")
        fx.commit(self.repo, {"total.py": "def total():\n    pass\n"}, "Unrelated",
                  "2026-04-01T10:00:00")
        fresh = self.session(new=True)
        shown = self.ask(fresh, "/recall")
        self.assertIn("2 trace(s) d'un autre dépôt au même chemin ignorée(s)", shown)
        self.assertIn("Aucun travail antérieur", shown)

    def test_reopened_session_recovers_the_project_context(self):
        session = self.session()
        self.analysed(session, "pourquoi total applique la taxe ?")
        self.ask(session, "/exit")
        session.store.close()
        reopened = self.session()
        self.assertTrue(reopened.resumed)
        self.assertIn("Objectif : pourquoi total applique la taxe ?",
                      self.ask(reopened, "/recall taxe"))
        fresh = self.session(new=True)
        self.assertIn("Objectif : pourquoi total applique la taxe ?",
                      self.ask(fresh, "/recall taxe"))


class DeliveryStateTests(base.SessionFixture, unittest.TestCase):
    """Run APPROVED + APPLIED non commité (fixture), APPROVED non appliqué, proposé, commité."""

    def journal(self, sha):
        from session_commit_git import SCHEMA

        connection = sqlite3.connect(self.root / "runtime.db")
        connection.executescript(SCHEMA)
        connection.execute("INSERT INTO potato_delivery_commits VALUES (?, ?, ?, 'main', ?, "
                           "'{}', 'recorded', '2026-01-01', NULL)",
                           (sha, self.run_id, str(self.repo.resolve()), sha))
        connection.commit()
        connection.close()

    def choose(self, session):
        """Liste puis choix du run livré du fixture, par son numéro affiché."""

        listed = self.ask(session, "/recall feature").splitlines()
        number = next(line.split(".")[0] for line in listed if self.run_id[:8] in line)
        return self.ask(session, number)

    def test_each_state_needs_its_own_evidence(self):
        self.helper.make_run({"app/extra.py": b"X = 1\n"})  # vérifié, jamais appliqué
        session = self.bound_session(models=base.POOL)
        session.store.record_launch(session.session.id, parent_run_id=None,
                                    user_message="ajoute un export CSV", request="r",
                                    methodology="feature")
        before = self.repo_state()
        listed = self.ask(session, "/recall")
        self.assertIn("exécuté ✓ · vérifié ✓ · appliqué ✓ · commité ✗", listed)
        self.assertIn("exécuté ✓ · vérifié ✓ · appliqué ✗ · commité ✗", listed)
        # Lancement sans run : identité invérifiable, jamais rappelé automatiquement.
        self.assertNotIn("ajoute un export CSV", listed)
        self.assertEqual(self.repo_state(), before)
        self.assertEqual(self.launches, [])

        self.journal("f" * 40)  # commit enregistré mais absent du dépôt : pas commité
        self.assertIn("commité ✗", self.ask(session, "/bro"))  # dernier run de la session
        self.assertIn("introuvable dans le dépôt", self.choose(session))
        self.commit_delivery()
        self.journal(base.git(self.repo, "rev-parse", "HEAD"))
        shown = self.choose(session)
        self.assertIn("exécuté ✓ · vérifié ✓ · appliqué ✓ · commité ✓", shown)
        self.assertIn("sur la branche actuelle", shown)
        self.assertIn("Fichiers de la livraison vérifiée : app/engine.py", shown)


if __name__ == "__main__":
    unittest.main()
