"""Bilan des rapports : états officiels relus, action suivante compatible, sans modèle.

Vrais dépôts et runtimes temporaires ; les runs sont de vrais runs du store (artefact
figé, vérification de commande, livraison appliquée par le coordinateur réel). Sont
SIMULÉS, et nommés comme tels : le journal GitHub (lignes `potato_forge_actions`
écrites directement, aucun appel réseau), le registre du governor (réservations
écrites par le vrai ResourceGovernor, sans lancement), la pause (événements du run)
et la mission (plan compilé réel, états écrits comme `potato run` les écrirait).
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import contextlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import potato
import run_pause
from governor import ResourceGovernor
from models import RunState
from run_overview import build
from run_overview_view import lines, next_actions, reopening_line
from session import PotatoSession

try:
    import tests.test_session_methods as methods_tests
except ImportError:
    import test_session_methods as methods_tests

git = methods_tests.git


class OverviewTests(methods_tests.MethodFixture, unittest.TestCase):
    def overview(self, target=None):
        return build(self.root, target or self.run_id)

    def text(self, target=None, language=None):
        return "\n".join(lines(self.overview(target), language))

    def commit_delivery(self):
        """Commit de livraison par le vrai /commit de la session (deux messages réels)."""

        session = self.session(models=methods_tests.POOL)
        session.store.set_last_run(session.session.id, self.run_id)
        session.session = session.store.get(session.session.id)
        session.handle("/commit")
        session.handle("oui")
        return git(self.repo, "rev-parse", "HEAD")

    def forge_rows(self, head, *, merged):
        # SIMULÉ : journal GitHub écrit directement (aucun appel à GitHub).
        import session_forge

        database = self.root / "runtime.db"
        action = session_forge.record(
            database, workspace=str(self.repo), repo="owner/demo", kind="publish",
            source_branch="feature/demo", target="main", head_sha=head, state="pushing")
        session_forge.update(database, action, state="pr_open", pr_number=7,
                             pr_url="https://github.com/owner/demo/pull/7")
        if merged:
            merge = session_forge.record(
                database, workspace=str(self.repo), repo="owner/demo", kind="merge",
                source_branch="feature/demo", target="main", head_sha=head,
                state="merge_requested")
            session_forge.update(database, merge, state="merged", pr_number=7)

    # --- écriture ----------------------------------------------------------------------

    def test_applied_but_not_committed_offers_commit_and_never_zero_calls(self):
        overview = self.overview()
        self.assertEqual(overview["delivery"], "applied")
        self.assertEqual(overview["commits"], [])
        self.assertEqual(next_actions(overview)[0].split(" :")[0], "/commit")
        text = self.text()
        self.assertIn("appliqué ✓ · commité ✗", text)
        self.assertIn("total inconnu", text)  # aucun registre : jamais « 0 appel »
        self.assertNotIn("0 appel", text)

    def test_committed_delivery_is_found_and_commit_is_not_offered_again(self):
        head = self.commit_delivery()
        overview = self.overview()
        self.assertEqual([item["sha"] for item in overview["commits"]], [head])
        actions = " ".join(next_actions(overview))
        self.assertNotIn("/commit", actions)
        self.assertIn("pas de remote GitHub", actions)
        text = self.text()
        self.assertIn(f"commité ✓ ({head[:10]}", text)
        # Le compte rendu final conservé disait « commiter » : signalé comme dépassé.
        self.assertIn("déjà fait", text)

    def test_published_then_merged(self):
        head = self.commit_delivery()
        self.forge_rows(head, merged=False)
        overview = self.overview()
        self.assertEqual(overview["published"]["pr"], 7)
        self.assertIn("/pr", next_actions(overview)[0])
        self.forge_rows(head, merged=True)
        overview = self.overview()
        self.assertTrue(overview["merged"])
        self.assertEqual(next_actions(overview), ["rien : livraison fusionnée"])
        self.assertIn("fusionné ✓", self.text())

    def test_change_only_in_a_clone_is_not_called_applied(self):
        run = self.helper.make_run({"app/extra.py": b"VALUE = 3\n"})
        overview = self.overview(run)
        self.assertEqual(overview["result"], "approved")
        self.assertNotIn(overview["delivery"], {"applied", "already_applied"})
        self.assertIn("clone seulement", self.text(run))
        self.assertIn(f"potato apply {run} --check", next_actions(overview)[0])

    def test_failed_verification_offers_an_explicit_new_run_only(self):
        run = self.helper.make_run({"app/extra.py": b"VALUE = 3\n"}, verdict="failed")
        overview = self.overview(run)
        self.assertEqual(overview["result"], "not_approved")
        actions = " ".join(next_actions(overview))
        self.assertIn("relance", actions)
        self.assertNotIn("/commit", actions)
        self.assertNotIn("apply", actions)
        self.assertIn("1 échouée(s)", self.text(run))

    # --- lecture, pause, interruption ---------------------------------------------------

    def test_readonly_run_has_nothing_to_deliver(self):
        self.readonly_launch(synthesis=methods_tests.HOW_RESULT)(
            request="comment marche le moteur ?", models="x")
        run = self.store.connection.execute(
            "SELECT id FROM runs ORDER BY created_at DESC LIMIT 1").fetchone()[0]
        overview = self.overview(run)
        self.assertFalse(overview["writer"])
        text = self.text(run)
        self.assertIn("lecture seule : rien à livrer", text)
        self.assertNotIn("/commit", text)

    def test_paused_run_offers_resume_and_interrupted_run_offers_status(self):
        self.fake_launch(state=RunState.RUNNING)(request="ajoute un test", methodology="feature",
                                                 models="x")
        run = self.store.connection.execute(
            "SELECT id FROM runs ORDER BY created_at DESC LIMIT 1").fetchone()[0]
        # Interrompu (aucun processus) : reprenable, jamais déclaré terminé.
        self.assertIn("/resume seulement", next_actions(self.overview(run))[0])
        # SIMULÉ : pause atteinte, comme `potato pause` l'enregistre.
        self.store.append_event(run, run_pause.PAUSE_REQUESTED, {"note": "test"})
        self.store.append_event(run, run_pause.PAUSED, {})
        self.store.set_run_state(run, RunState.BLOCKED)
        self.assertTrue(next_actions(self.overview(run))[0].startswith("/resume"))

    # --- mission composée ----------------------------------------------------------------

    def test_partial_mission_keeps_the_blocked_stage_visible(self):
        self.mission_launch(awaiting=True)(request="ajoute extra", methodology="mission",
                                           models="x")
        mission = self.store.connection.execute(
            "SELECT id FROM missions ORDER BY created_at DESC LIMIT 1").fetchone()[0]
        overview = self.overview(mission)
        self.assertEqual(overview["kind"], "mission")
        states = {stage["id"]: stage["state"] for stage in overview["stages"]}
        self.assertEqual(states["understand"], "succeeded")
        self.assertNotEqual(states["main"], "succeeded")
        self.assertIn(f"potato resume {mission}", next_actions(overview)[0])
        stage = overview["evidence_stage"]
        self.assertIn("décidée par la mission", next_actions(stage)[0])
        text = self.text(mission)
        self.assertIn("understand réussie", text)
        self.assertIn("main en attente", text)

    # --- preuves absentes ou corrompues ----------------------------------------------------

    def test_missing_or_corrupt_evidence_is_never_reported_as_nothing_done(self):
        missing = build(self.root, "00000000-0000-0000-0000-000000000000")
        self.assertEqual(missing["evidence"], "missing")
        copy = Path(self.helper.temporary.name) / "corrupt-runtime"
        copy.mkdir()
        (copy / "runtime.db").write_bytes(b"pas une base sqlite" * 50)
        broken = build(copy, self.run_id)
        self.assertEqual(broken["evidence"], "unreadable")
        text = "\n".join(lines(broken))
        self.assertIn("ILLISIBLES", text)
        self.assertIn("ce n'est pas la preuve que rien n'a été fait", text)
        self.assertIn("aucune action n'est proposée", text)

    # --- appels enregistrés ------------------------------------------------------------------

    def test_recorded_calls_are_split_and_probes_stay_unknown(self):
        # SIMULÉ : registre écrit par le vrai governor, sans lancement de processus.
        governor = ResourceGovernor(self.root)
        governor.admit_run(self.run_id, [], invocation_limit=6)
        for profile, role, kind in (("claude-default", "writer", "work"),
                                    ("local-command", "verifier", "command")):
            candidate = {"profile_id": profile, "access_binding_id": f"{profile}-binding"}
            reservation = governor.reserve(
                candidate, root_run_id=self.run_id, run_id=self.run_id, store_path="",
                anchor_kind="adhoc", anchor_id=f"test:{profile}", phase="test", role=role,
                execution_class=kind)
            governor.process_started(reservation.id, os.getpid())
            governor.settle(reservation.id)
        calls = self.overview()["calls"]
        self.assertEqual((calls["models"], calls["commands"], calls["limit"]), (1, 1, 6))
        text = self.text()
        self.assertIn("1 appel(s) de modèles enregistrés, 1 commande(s) locale(s) ; "
                      "plafond 6", text)
        self.assertIn("total exact inconnu", text)

    def test_model_narration_of_the_final_report_is_counted_apart(self):
        # Compte rendu rédigé par un modèle : appel ad hoc, rattaché au run par son événement.
        self.store.append_event(self.run_id, "final_report.generated",
                                {"source": "model:claude-default"})
        self.assertEqual(self.overview()["calls"]["narrations"], 1)
        self.assertIn("au moins 1 rédaction(s) du compte rendu final", self.text())

    # --- consultation et réouverture sans modèle -----------------------------------------------

    def test_report_and_reopening_call_no_model(self):
        def no_model(pool):
            raise AssertionError("aucun modèle pour un rapport")

        session = PotatoSession(
            self.repo, self.root, out=self.output.append, read=lambda _p: "/exit",
            narrator_factory=no_model, launcher=self.fake_launch(),
            pool_resolver=self.resolve_pool, model_notices=lambda root: [],
            auto_qualification=lambda root: [], auto_announcements=lambda root: [])
        self.addCleanup(session.store.close)
        session.store.set_last_run(session.session.id, self.run_id)
        session.session = session.store.get(session.session.id)
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            session.handle("/report")
        report = printed.getvalue()
        self.assertTrue(report.startswith("BILAN"))
        self.assertIn("Prochaine action : /commit", report)
        self.assertIn("FINAL REPORT", report)  # le détail existant suit le bilan
        self.assertFalse((self.root / "governor.db").exists()
                         and sqlite3.connect(self.root / "governor.db").execute(
                             "SELECT COUNT(*) FROM reservations").fetchone()[0])
        session.store.mark_exited(session.session.id)
        reopened = PotatoSession(
            self.repo, self.root, out=self.output.append, read=lambda _p: "/exit",
            narrator_factory=no_model, launcher=self.fake_launch(),
            pool_resolver=self.resolve_pool, model_notices=lambda root: [],
            auto_qualification=lambda root: [], auto_announcements=lambda root: [])
        self.addCleanup(reopened.store.close)
        self.output.clear()
        reopened.banner()
        self.assertIn("appliqué ✓ · commité ✗", "\n".join(self.output))

    def test_english_request_gets_an_english_overview(self):
        create = self.store.create_program_run

        def english(spec, *args, **kwargs):
            return create({**spec, "request": "add the parser and fix the test for this "
                                              "module"}, *args, **kwargs)

        with mock.patch.object(self.store, "create_program_run", english):
            run = self.helper.make_run({"app/extra.py": b"VALUE = 3\n"})
        text = self.text(run)
        self.assertIn("OVERVIEW", text)
        self.assertIn("Next action : the verified change exists only in a clone", text)
        self.assertNotIn("Prochaine", text)
        self.assertEqual(reopening_line(self.overview(run), "en").split(" :")[0], "Delivery")

if __name__ == "__main__":
    unittest.main()


class ReadAnswerTests(unittest.TestCase):
    """La réponse d'une lecture est montrée telle que gelée (essai réel 48e513f9)."""

    SYNTHESIS = {"main_label": "Explication", "conclusion": "price multiplie puis remise",
                 "points": [{"label": "Piège", "text": "seuil inclusif"}],
                 "open_questions": ["devise"], "readable": True, "verifier_verdict": "passed"}

    def lines(self, overview):
        with mock.patch("session_synthesis.read", return_value=dict(self.SYNTHESIS)):
            return potato._answer_lines(Path("/nonexistent"), overview)

    def test_an_approved_reading_shows_the_frozen_answer_as_verified(self):
        shown = self.lines({"kind": "read", "id": "r1", "result": "approved"})
        self.assertTrue(shown[1].startswith("RÉPONSE VÉRIFIÉE"))
        self.assertIn("Explication : price multiplie puis remise", shown)
        self.assertIn("- Piège : seuil inclusif", shown)
        self.assertIn("- Inconnu : devise", shown)

    def test_a_refused_reading_is_never_presented_as_verified(self):
        self.SYNTHESIS = {**self.SYNTHESIS, "verifier_verdict": "failed",
                          "reviews": [{"verdict": "failed", "blocking": ["flottants"]}]}
        shown = self.lines({"kind": "read", "id": "r1", "result": "not_approved"})
        self.assertTrue(shown[1].startswith("RÉPONSE NON APPROUVÉE"))
        self.assertIn("Motif du refus (vérification indépendante) : flottants", shown)
        self.assertFalse(any("VÉRIFIÉE (" in line for line in shown))

    def test_a_writing_run_has_no_answer_block(self):
        self.assertEqual(self.lines({"kind": "write", "id": "r1", "result": "approved"}), [])

    def test_control_characters_and_size_are_bounded(self):
        self.SYNTHESIS = {**self.SYNTHESIS,
                          "conclusion": "a\x1b[2Jb\u202ec" + "x" * 5000}
        shown = self.lines({"kind": "read", "id": "r1", "result": "approved"})
        line = next(item for item in shown if item.startswith("Explication"))
        self.assertNotIn("\x1b", line)
        self.assertNotIn("\u202e", line)
        self.assertLessEqual(len(line), 1300)



class DiagnosticAnswerTests(unittest.TestCase):
    """Trace, runtime, prototype : pas de synthétiseur ; le travail relu fait la réponse
    (essai réel du 28 oct., trace-forensics a28dff10 : réponse vérifiée invisible)."""

    def artifacts(self, directory, payloads):
        from models import ArtifactKind

        records = []
        for index, payload in enumerate(payloads):
            path = Path(directory) / f"{index}.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            records.append(SimpleNamespace(kind=ArtifactKind.REPORT, location=str(path)))
        return records

    def read(self, payloads):
        import session_synthesis

        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "runtime.db").touch()
            store = mock.MagicMock()
            store.__enter__.return_value.list_artifacts.return_value = self.artifacts(
                directory, payloads)
            with mock.patch("store.SQLiteStore", return_value=store):
                return session_synthesis.read(directory, "r1")

    VERIFIER = {"role": "final_verifier", "result": {"verdict": "passed", "findings": []}}

    def test_the_last_reviewed_step_output_is_the_answer(self):
        step = {"outputs": {"codex-default": json.dumps({
            "finding": {"cause": "N+1 SQL", "duration_ms": 2140},
            "source_attribution": {"exact_query": "shop/checkout.py:12"},
            "limitations": ["pas de capture corrigée"]})}, "role": None}
        found = self.read([{"outputs": {"p": "{\"x\": 1}"}}, step, self.VERIFIER])
        self.assertEqual(found["verifier_verdict"], "passed")
        self.assertIn("cause: N+1 SQL", found["conclusion"])
        self.assertIn({"label": "limitations", "text": "pas de capture corrigée"}, found["points"])
        self.assertTrue(any("shop/checkout.py:12" in item["text"] for item in found["points"]))

    def test_an_investigator_result_and_its_repair_are_read(self):
        decide = {"role": "investigator", "result": {"recommendation": "dict.fromkeys"}}
        repair = {"role": "repair_producer", "result": {"recommendation": "set + liste"}}
        self.assertEqual(self.read([decide, self.VERIFIER])["conclusion"], "dict.fromkeys")
        self.assertEqual(self.read([decide, self.VERIFIER, repair, self.VERIFIER])["conclusion"],
                         "set + liste")

    def test_without_a_final_verifier_there_is_no_answer(self):
        self.assertIsNone(self.read([{"role": "investigator", "result": {"finding": "x"}}]))

    def test_a_known_synthesizer_keeps_its_own_schema(self):
        how = {"role": "how_synthesizer", "result": {"summary": "explication"}}
        step = {"role": "investigator", "result": {"finding": "autre"}}
        self.assertEqual(self.read([step, how, self.VERIFIER])["conclusion"], "explication")

    def test_an_approved_reading_says_nothing_is_to_deliver(self):
        from run_overview import spec_writes

        outcome = {"execution": "finished", "candidates": {"planned": 0}, "verification": "passed",
                   "roles": [], "result": "approved", "delivery": None}
        self.assertIn("delivery: none — read-only, nothing to deliver",
                      potato._outcome_lines(outcome, read_only=True))
        self.assertTrue(any("NOT APPLIED" in line for line in potato._outcome_lines(outcome)))
        self.assertFalse(spec_writes({"tasks": [{"kind": "agent_readonly"}]}))
        self.assertTrue(spec_writes({"tasks": [{"kind": "writer"}]}))
        self.assertTrue(spec_writes({"autonomous": {}}))


class MissionReportTests(unittest.TestCase):
    """`potato report <mission>` : réel 28 oct. (a3f375a8), « Run introuvable »."""

    def test_a_mission_report_shows_each_launched_stage(self):
        view = {"progress": {"stages": [
            {"label": "Understanding", "state": "succeeded", "run_id": "r1"},
            {"label": "Change", "state": "awaiting approval", "run_id": "r2"},
            {"label": "Targeted repair", "state": "pending", "run_id": None}]}}
        store = mock.MagicMock()
        store.__enter__.return_value.get_mission.return_value = {"id": "m1"}
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch("store.SQLiteStore", return_value=store), \
                mock.patch("views.build_mission_view", return_value=view), \
                mock.patch("render.render_mission", return_value="MISSION o"), \
                mock.patch.object(potato, "run_runtime_command") as report, \
                contextlib.redirect_stdout(io.StringIO()) as shown:
            (Path(directory) / "runtime.db").touch()
            self.assertTrue(potato._print_mission_report(
                Path(directory), "m1", ["m1", "--technical"]))
        self.assertEqual([call.args for call in report.call_args_list],
                         [("report", ["r1", "--technical"]), ("report", ["r2", "--technical"])])
        self.assertIn("ÉTAPE Change (awaiting approval)", shown.getvalue())

    def test_an_unknown_mission_falls_back_to_runs(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertFalse(potato._print_mission_report(Path(directory), "m1", ["m1"]))
