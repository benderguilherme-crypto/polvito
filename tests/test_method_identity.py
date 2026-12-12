"""Apprentissage Solo / Arena (19 oct.) : mêmes garanties d'identité que pour les modèles.

Écart démontré sur le run réel p2-v03 : un participant sans modèle servi rapporté
(`gpt-5.6-luna`, candidat d'exploration) laissait le run compter comme un succès de la
méthode Arena (1 échantillon), alors qu'un modèle substitué l'en excluait. Désormais un
tel run reste visible comme neutre, jamais un échantillon : à la notation (contexte
`unconfirmed_identity_profiles`) comme pour l'historique (artefacts relus en lecture
seule). Rien n'est effacé ; sans preuve lisible, rien n'est requalifié. Aucun appel.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import hashlib
import json
import sqlite3
import unittest

from graded_outcomes import grid_events
from models import ArtifactKind
from qualification import _method_entries, _method_rows_at
from test_closure_gaps import grade_of
from test_served_identity import GridAndMethodTests


class MethodIdentityTests(GridAndMethodTests):
    def run_with(self, participant_identity):
        task = {"id": "implement", "kind": "writer", "objective": "fix", "depends_on": [],
                "required": True}
        run = self.store.create_program_run(
            {"workflow": "program.v2c", "request": "fix", "base_commit": "a" * 40,
             "repository_path": str(self.root), "methodology_binding": {},
             "decision_plan": {"task_type": "bug_fix", "selection_source": "natural"},
             "tasks": [task]}, {})
        (written,) = self.store.list_tasks(run.id)
        attempt = self.store.create_attempt(written.id)

        def artifact(profile, served, status):
            path = self.root / f"artifact-{run.id}-{profile}.bin"
            path.write_text(f"{run.id}-{profile}")
            return self.store.record_artifact(
                run.id, ArtifactKind.SOURCE_SNAPSHOT, str(path), task_id=written.id,
                attempt_id=attempt.id,
                metadata={"sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                          "role": "candidate", "profile_id": profile,
                          "observed_models": served, "served_identity": status})

        author = artifact("codex-default", ["gpt-5.6-sol"], "declared")
        if participant_identity is not None:
            artifact("auto-luna", [], participant_identity)
        events, _ = grid_events(self.store, run.id, grade_of((author, "PASS")))
        return run, events

    def entry(self):
        entries, _ = _method_entries(_method_rows_at(self.governor.database_path), 3)
        [entry] = entries
        return entry["sample_count"], entry["success_count"], entry["neutral_count"]

    def test_an_unconfirmed_participant_makes_the_run_no_method_sample(self):
        # Écart initial : (2, 2, 0) — le run au participant non confirmé comptait.
        _, events = self.run_with(None)
        self.governor.record_outcomes(events)
        _, events = self.run_with("unconfirmed")
        [event] = events
        self.assertEqual(event.context["unconfirmed_identity_profiles"], ["auto-luna"])
        self.assertEqual(event.result, "success")  # l'auteur, déclaré, reste crédité
        self.governor.record_outcomes(events)
        self.assertEqual(self.entry(), (1, 1, 1))

    def test_a_declared_participant_still_counts(self):
        for _ in range(2):
            _, events = self.run_with("declared")
            self.governor.record_outcomes(events)
        self.assertEqual(self.entry(), (2, 2, 0))

    def test_history_recorded_before_the_rule_is_read_from_its_artifacts(self):
        run, events = self.run_with("unconfirmed")
        # Note enregistrée avant la règle : contexte sans le marqueur.
        legacy = [type(event)(**{**event.__dict__, "context": {
            key: value for key, value in event.context.items()
            if key != "unconfirmed_identity_profiles"}}) for event in events]
        self.governor.record_outcomes(legacy)
        with sqlite3.connect(self.governor.database_path) as connection:
            stored = json.loads(connection.execute(
                "SELECT context_json FROM outcome_observations").fetchone()[0])
        self.assertNotIn("unconfirmed_identity_profiles", stored)
        self.assertEqual(self.entry(), (0, 0, 1))
        self.assertEqual(len(_method_rows_at(self.governor.database_path)), 1)  # rien d'effacé

    def test_an_unreadable_runtime_requalifies_nothing(self):
        run, events = self.run_with("unconfirmed")
        legacy = [type(event)(**{**event.__dict__, "runtime_db": str(self.root / "gone.db"),
                                 "context": {key: value for key, value in event.context.items()
                                             if key != "unconfirmed_identity_profiles"}})
                  for event in events]
        self.governor.record_outcomes(legacy)
        self.assertEqual(self.entry(), (1, 1, 0))


if __name__ == "__main__":
    unittest.main()
