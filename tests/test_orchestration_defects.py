"""Cinq défauts réels de la campagne du 29 oct. (Claude 3/4, Codex 3/4, Potato 1/4),
rejoués hors ligne sur les artefacts conservés (tests/fixtures/campaign_29oct).

1. Format exigé perdu à l'affichage (fencing, run bf1ca147) : l'objet JSON certifié
   n'était pas rendu, seulement l'explication en prose.
2. « sans supprimer le cache » lu comme « interdiction de modifier cache.py » (run
   de3831ad) : la correction demandée était devenue impossible.
3. Relecture de conformité sans les commandes exécutées (run 6bfec264) : la recette
   verte était notée « prédiction », jamais « exécutée ».
4. Constat du core incomplet (`contested` vide quand la réponse n'a pas de
   `conclusion`, run fd3fb1aa) : il rendait la review irrecevable et fermait la
   réparation.
5. Reprise sans travail restant (run 0ee4aa2d) : deux contrôles de connexion facturés.

Les tests cachés du banc ne sont jamais utilisés ; aucun modèle réel n'est appelé.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import explanation_checks
import output_contract
import potato
import session_synthesis
from mission_constraints import PROOF_REVIEW, protected_by_mission, review_obligations
from models import RunState, TaskState
from multi_agent import BLOCKING_FINDING_FIELDS, BLOCKING_SEVERITY
from program import (
    complete_blocking_findings, finding_contract_violations, resumable_work,
)
from store import SQLiteStore

try:
    import tests.test_multi_agent_intelligence as intelligence
    import tests.test_contract_conformity as conformity_tests
except ImportError:
    import test_multi_agent_intelligence as intelligence
    import test_contract_conformity as conformity_tests

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "campaign_29oct"
CONTRACT = {"blocking_fields": BLOCKING_FINDING_FIELDS, "blocking_severity": BLOCKING_SEVERITY}


def fixture(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


PG_REQUEST = fixture("architecture-v2-pg-isolation.brief.txt")
FENCING_REQUEST = fixture("architecture-v2-fencing.brief.txt")
CACHE_REQUEST = fixture("bug-tenant-cache.brief.txt")
PG_SYNTHESIS = json.loads(fixture("pg_isolation_synthesis.json"))["result"]
PG_VERIFIER = json.loads(fixture("pg_isolation_verifier.json"))
FENCING_SYNTHESIS = json.loads(fixture("fencing_synthesis.json"))["result"]
PG_ANSWER = PG_SYNTHESIS["contracts"][0]["value"]  # l'objet exigé, rangé hors `conclusion`


def read_runtime(request, synthesis, verdict="passed"):
    """Runtime minimal : la demande du run, la synthèse gelée et le verdict du vérificateur."""

    temporary = tempfile.TemporaryDirectory()
    root = Path(temporary.name)
    with SQLiteStore(root / "runtime.db") as store:
        run = store.create_run({"workflow": "program.v2c", "request": request}, {})
        for name, payload in (("synthesis", {"role": "how_synthesizer", "result": synthesis}),
                              ("verifier", {"role": "final_verifier",
                                            "result": {"verdict": verdict, "findings": []}})):
            location = root / f"{name}.json"
            location.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            store.record_artifact(run.id, "report", str(location))
    return temporary, root, run.id


class RequiredFormatDisplay(unittest.TestCase):
    """Défaut 1 : l'hôte affiche exactement l'objet certifié, sans le réécrire."""

    def answer(self, request, synthesis, result="approved"):
        temporary, root, run_id = read_runtime(request, synthesis)
        with temporary:
            return session_synthesis.answer_lines(
                root, {"kind": "read", "id": run_id, "result": result})

    def test_the_fencing_certified_object_is_shown_verbatim_before_the_prose(self):
        lines = self.answer(FENCING_REQUEST, FENCING_SYNTHESIS)
        index = lines.index(session_synthesis.REQUIRED_ANSWER_TITLE)
        self.assertEqual(json.loads(lines[index + 1]), FENCING_SYNTHESIS["conclusion"])
        self.assertEqual(lines[index + 1],
                         json.dumps(FENCING_SYNTHESIS["conclusion"], ensure_ascii=False))
        explanation = next(i for i, line in enumerate(lines) if line.startswith("Explication"))
        self.assertLess(index, explanation)  # la réponse d'abord, le contexte ensuite

    def test_a_long_certified_object_is_never_truncated(self):
        long = dict(FENCING_SYNTHESIS, conclusion={
            "preserving": ["D2", "D4"], "violating": ["D1", "D3", "D5", "D6"],
            "notes": "x" * 3000})
        lines = self.answer(FENCING_REQUEST.replace(
            '"violating": [', '"notes": "…", "violating": ['), long)
        shown = lines[lines.index(session_synthesis.REQUIRED_ANSWER_TITLE) + 1]
        self.assertEqual(json.loads(shown), long["conclusion"])

    def test_an_answer_outside_the_format_is_never_presented_as_the_certified_object(self):
        self.assertNotIn(session_synthesis.REQUIRED_ANSWER_TITLE,
                         self.answer(PG_REQUEST, PG_SYNTHESIS))  # objet hors `conclusion`
        prose = dict(FENCING_SYNTHESIS, conclusion="Seules D2 et D4 préservent la propriété.")
        self.assertNotIn(session_synthesis.REQUIRED_ANSWER_TITLE,
                         self.answer(FENCING_REQUEST, prose))

    def test_an_unapproved_answer_is_never_shown_as_certified(self):
        lines = self.answer(FENCING_REQUEST, FENCING_SYNTHESIS, result="not_approved")
        self.assertNotIn(session_synthesis.REQUIRED_ANSWER_TITLE, lines)

    def test_a_request_without_format_keeps_its_natural_answer(self):
        request = "Explique comment le verrou avec jeton de clôture protège le stockage."
        lines = self.answer(request, FENCING_SYNTHESIS)
        self.assertNotIn(session_synthesis.REQUIRED_ANSWER_TITLE, lines)
        self.assertTrue(any(line.startswith("Explication : ") for line in lines))

    def test_the_format_instruction_names_a_top_level_field(self):
        text = output_contract.describe(output_contract.required_json(PG_REQUEST))
        self.assertIn("TOP-LEVEL field `conclusion`", text)
        self.assertIn("never inside `contracts`", text)


class CoreFindingsStayReceivable(unittest.TestCase):
    """Défaut 4 (cause) : le constat de format du core est toujours complet."""

    def test_the_real_refusal_is_a_receivable_review_once_core_findings_merge(self):
        core = explanation_checks.output_format_findings(PG_SYNTHESIS, PG_REQUEST)
        self.assertEqual([item["id"] for item in core], ["CORE-OUTPUT-FORMAT"])
        self.assertEqual(core[0]["contested"], explanation_checks.ABSENT)  # était ""
        review = json.loads(json.dumps(PG_VERIFIER))
        explanation_checks.merge_into_review(review, core)
        self.assertEqual(finding_contract_violations(review, CONTRACT), [])
        self.assertEqual(review["verdict"], "failed")

    def test_only_complete_blocking_findings_can_open_a_repair(self):
        complete = {"severity": "blocking", "statement": "s",
                    **{name: "x" for name in BLOCKING_FINDING_FIELDS}}
        partial = {**complete, "contested": "  "}
        payload = {"findings": [complete, partial, {"severity": "observation"}]}
        self.assertEqual(complete_blocking_findings(payload, CONTRACT), (complete,))
        self.assertEqual(complete_blocking_findings({"findings": [partial]}, CONTRACT), ())


class PgReplayBackend(intelligence.MultiAgentBackend):
    """Vrai coordinateur ; la synthèse et le vérificateur rendent les sorties réelles."""

    def __init__(self, verifier, repair=None, synthesis=PG_SYNTHESIS):
        super().__init__()
        self.verifier = list(verifier)
        self.repair = repair
        self.synthesis = synthesis

    def start(self, invocation, context):
        role = self._request(invocation.prompt)["role"]
        if role not in {"how_synthesizer", "final_verifier", "repair_producer"}:
            return super().start(invocation, context)
        self.calls.append({"role": role, "profile": invocation.profile["id"],
                           "request": self._request(invocation.prompt),
                           "prompt": invocation.prompt})
        output = {"how_synthesizer": self.synthesis, "repair_producer": self.repair}.get(role)
        if role == "final_verifier":
            output = self.verifier.pop(0)
        return {"pid": None, "output": output if isinstance(output, str)
                else json.dumps(output, ensure_ascii=False)}


REPAIRED = {"architecture": ["architecture-fact"], "flow": ["flow-fact"], "contracts": [],
            "evidence": ["app.py"], "unknowns": [], "gotchas": [],
            "summary": "Calcul théorique, non exécuté.", "key_concepts": ["concept app.py:1"],
            "reservations_carried": [], "conclusion": PG_ANSWER}
PASSED = {"verdict": "passed", "findings": [], "evidence": ["conclusion holds the object"]}


class VerifierFailuresRepairSafely(unittest.TestCase):
    """Défaut 4 : une sortie invalide ou un refus exploitable n'abandonnent plus le run."""

    def replay(self, backend):
        helper = intelligence.MultiAgentIntelligenceTests()
        temporary, _, runtime, store, coordinator, compiled, backend = helper._run(
            "how", PG_REQUEST, fanout=2, backend=backend)
        self.addCleanup(temporary.cleanup)
        self.addCleanup(store.close)
        status = coordinator.start(compiled.program_spec)
        return status, store, backend, runtime

    def roles(self, backend):
        return [call["role"] for call in backend.calls
                if call["role"] in {"final_verifier", "repair_producer"}]

    def test_the_real_pg_refusal_opens_the_repair_then_a_new_verification(self):
        status, store, backend, runtime = self.replay(
            PgReplayBackend([PG_VERIFIER, PASSED], repair=REPAIRED))
        self.assertEqual(self.roles(backend),
                         ["final_verifier", "repair_producer", "final_verifier"])
        self.assertEqual(status.outcome["result"], "approved")
        lines = session_synthesis.answer_lines(
            runtime, {"kind": "read", "id": status.run.id, "result": "approved"})
        shown = lines[lines.index(session_synthesis.REQUIRED_ANSWER_TITLE) + 1]
        self.assertEqual(json.loads(shown), PG_ANSWER)

    def test_a_repair_still_outside_the_format_is_never_approved(self):
        status, _store, backend, _runtime = self.replay(
            PgReplayBackend([PG_VERIFIER, PASSED], repair=dict(REPAIRED, conclusion="O2, O3")))
        self.assertEqual(self.roles(backend),
                         ["final_verifier", "repair_producer", "final_verifier"])
        self.assertNotEqual(status.outcome["result"], "approved")  # le core relit le format

    def test_a_refusal_with_one_incomplete_finding_still_opens_the_repair(self):
        incomplete = json.loads(json.dumps(PG_VERIFIER))
        incomplete["findings"].append({"severity": "blocking", "statement": "partial"})
        status, store, backend, _runtime = self.replay(
            PgReplayBackend([incomplete, PASSED], repair=REPAIRED))
        self.assertEqual(status.outcome["result"], "approved")
        events = [event.payload for event in store.list_events(status.run.id)
                  if event.event_type == "verification.incomplete_findings_set_aside"]
        self.assertEqual(len(events), 1)
        self.assertIn("incomplete:", events[0]["violations"][0])

    def test_an_unreadable_verifier_output_gets_one_retry_on_the_same_profile(self):
        status, store, backend, _runtime = self.replay(
            PgReplayBackend(["je n'ai pas fini", PG_VERIFIER, PASSED], repair=REPAIRED))
        verifiers = [call for call in backend.calls if call["role"] == "final_verifier"]
        self.assertEqual(len({call["profile"] for call in verifiers}), 1)  # aucun remplaçant
        self.assertEqual(self.roles(backend), ["final_verifier", "final_verifier",
                                               "repair_producer", "final_verifier"])
        self.assertEqual(status.outcome["result"], "approved")
        self.assertTrue(any(event.event_type == "arena.protocol_retry_started"
                            for event in store.list_events(status.run.id)))

    def test_two_unreadable_outputs_stop_with_the_evidence_kept(self):
        status, store, backend, _runtime = self.replay(
            PgReplayBackend(["{tronqué", "toujours pas du JSON"], repair=REPAIRED))
        self.assertEqual(self.roles(backend), ["final_verifier", "final_verifier"])
        self.assertNotEqual(status.outcome["result"], "approved")
        failures = [event.payload["reason"] for event in store.list_events(status.run.id)
                    if event.event_type == "task.failed"]
        self.assertEqual(len(failures), 2)

    def test_an_unreadable_output_holding_a_refusal_is_never_replayed(self):
        one = json.dumps({"verdict": "failed", "findings": [], "evidence": ["a"]})
        status, _store, backend, _runtime = self.replay(PgReplayBackend(
            [f"First: {one}\nSecond: {one}", PASSED], repair=REPAIRED, synthesis=REPAIRED))
        self.assertEqual(self.roles(backend), ["final_verifier"])
        self.assertNotEqual(status.outcome["result"], "approved")

    def test_a_readable_refusal_is_never_replayed_to_be_lifted(self):
        # Synthèse au format : aucun constat du core ; le refus lisible mais sans constat
        # complet reste terminal, sans nouvelle tentative ni réparation.
        unusable = {"verdict": "failed", "findings": [
            {"severity": "blocking", "statement": "no reference"}], "evidence": []}
        status, _store, backend, _runtime = self.replay(
            PgReplayBackend([unusable, PASSED], repair=REPAIRED, synthesis=REPAIRED))
        self.assertEqual(self.roles(backend), ["final_verifier"])
        self.assertNotEqual(status.outcome["result"], "approved")


def base_repository(files):
    root = Path(tempfile.mkdtemp())
    for name in files:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("x = 1\n", encoding="utf-8")
    for command in (["init", "-q"], ["add", "."],
                    ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base"]):
        subprocess.run(["git", *command], cwd=root, check=True)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, check=True,
                          capture_output=True, text=True).stdout.strip()
    return root, head


class ConstraintReading(unittest.TestCase):
    """Défaut 2 : supprimer une fonctionnalité, supprimer un fichier, modifier un fichier."""

    @classmethod
    def setUpClass(cls):
        cls.root, cls.head = base_repository(
            ["cache.py", "test_cache.py", "retry.py", "pagination.py", "session.py",
             "utils/io.py", "parser.py"])

    def read(self, text):
        return protected_by_mission(text, self.root, self.head)

    def test_the_real_cache_request_locks_no_file_and_keeps_the_feature(self):
        found = self.read(CACHE_REQUEST)
        self.assertEqual(found.paths, ())
        self.assertEqual(found.unresolved, ())
        self.assertEqual(found.behavioural, ("sans supprimer le cache",))
        self.assertEqual(review_obligations({"mission_prohibitions": found.as_source()}),
                         ["sans supprimer le cache"])

    def test_removing_a_feature_never_locks_its_namesake_file(self):
        for text in ("Ne supprime pas la pagination.", "Fix it without removing the retry logic.",
                     "Sans supprimer la fonction parse_records.",
                     "Optimise sans effacer la journalisation de session."):
            found = self.read(text)
            self.assertEqual((found.paths, found.unresolved), ((), ()), text)
            self.assertEqual([item["proof"] for item in found.obligations], [PROOF_REVIEW], text)

    def test_a_file_named_as_such_stays_protected(self):
        for text, expected in (("Corrige sans supprimer cache.py.", {"cache.py"}),
                               ("Corrige sans supprimer le fichier cache.", {"cache.py"}),
                               ("Sans supprimer le module session.", {"session.py"}),
                               ("Do not delete utils/.", {"utils/io.py", "utils/**"})):
            self.assertEqual(set(self.read(text).paths), expected, text)

    def test_modification_prohibitions_are_unchanged(self):
        self.assertEqual(self.read("Corrige sans modifier le cache.").paths, ("cache.py",))
        self.assertEqual(self.read("Sans supprimer ni modifier le cache.").paths, ("cache.py",))
        self.assertIn("test_cache.py", self.read("Corrige sans supprimer les tests.").paths)
        mixed = self.read("Ne modifie pas parser.py et ne supprime pas le cache.")
        self.assertEqual(mixed.paths, ("parser.py",))
        self.assertEqual(mixed.behavioural, ("ne supprime pas le cache",))

    def test_a_kept_feature_is_never_approved_without_a_conformity_review(self):
        source = {"mission_prohibitions": self.read(CACHE_REQUEST).as_source()}
        self.assertEqual(review_obligations(source), ["sans supprimer le cache"])
        self.assertEqual(review_obligations({}), [])

    def test_the_namesake_file_stays_editable_but_never_deletable(self):
        from mission_constraints import undeletable_paths
        from workspace import protected_matches

        source = {"mission_prohibitions": self.read(CACHE_REQUEST).as_source()}
        self.assertEqual(undeletable_paths(source), ["cache.py"])
        self.assertEqual(protected_matches(["cache.py"], undeletable_paths(source)),
                         ("cache.py",))  # appliqué aux seules suppressions du manifeste
        self.assertEqual(undeletable_paths(
            {"mission_prohibitions": self.read("Ne supprime pas la pagination.").as_source()}),
            ["pagination.py"])

    def test_the_review_must_name_the_kept_feature_as_met(self):
        from program import _requirement_met

        clause = "sans supprimer le cache"
        self.assertTrue(_requirement_met(
            {"met": ["Sans supprimer le cache : get/set gardés (cache.py:12)"],
             "unmet": [], "uncertain": []}, clause))
        for conformity in (None, {"met": ["Isolation stricte par tenant"]},
                           {"met": [clause], "uncertain": [f"{clause} (non testé)"]},
                           {"met": [], "unmet": [clause]}):
            self.assertFalse(_requirement_met(conformity, clause), conformity)


class ConformityGetsExecutedEvidence(unittest.TestCase):
    """Défaut 3 : la relecture reçoit les commandes réellement exécutées sur sa version."""

    setUp = conformity_tests.ConformityReviewTests.setUp
    tearDown = conformity_tests.ConformityReviewTests.tearDown
    budget = conformity_tests.ConformityReviewTests.budget
    compile = conformity_tests.ConformityReviewTests.compile
    run_program = conformity_tests.ConformityReviewTests.run_program

    def test_the_review_reads_the_recorded_command_exit_code_and_output(self):
        status, _store, agents = self.run_program([conformity_tests.GOOD])
        self.assertEqual(status.outcome["result"], "approved")
        prompt = agents.phases("conformity")[0]["prompt"]
        self.assertIn("executed_check", prompt)
        self.assertIn('"exit_code": 0', prompt)
        self.assertIn("output_tail_untrusted_data", prompt)  # sortie du code : une donnée
        self.assertIn('"verdict": "passed"', prompt)
        self.assertIn("never predictions", prompt)

    def test_a_replaced_version_brings_no_stale_execution(self):
        status, store, agents = self.run_program(
            ["VALUE = 2\nNAME = 'ok'\n", conformity_tests.GOOD])
        prompt = agents.phases("conformity")[0]["prompt"]
        self.assertNotIn('"verdict": "failed"', prompt)  # la vérification rouge est périmée
        self.assertIn('"verdict": "passed"', prompt)


class NothingToResume(unittest.TestCase):
    """Défaut 5 : rien à reprendre, aucun appel ni contrôle de connexion."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def program_run(self):
        with SQLiteStore(self.root / "runtime.db") as store:
            return store.create_program_run(
                {"workflow": "program.v2c", "model_selection": ["alpha", "beta"],
                 "repository_path": str(self.root),
                 "tasks": [{"id": "analyse", "kind": "agent_readonly", "objective": "o",
                            "depends_on": [], "required": True},
                           {"id": "synthese", "kind": "agent_readonly", "objective": "o",
                            "depends_on": ["analyse"], "required": True}],
                 "call_budget": {"authorized": 6, "connection_checks": 2}}, {})

    def fail_first_task(self, run_id):
        from models import AttemptState

        with SQLiteStore(self.root / "runtime.db") as store:
            task = store.get_task_by_step(run_id, "analyse")
            attempt = store.create_attempt(task.id)
            store.set_task_state(task.id, TaskState.RUNNING)
            store.set_attempt_state(attempt.id, AttemptState.RUNNING)
            store.set_attempt_state(attempt.id, AttemptState.FAILED)
            store.set_task_state(task.id, TaskState.BLOCKED)
            store.set_run_state(run_id, RunState.BLOCKED)

    def resume(self, run_id):
        import contextlib

        with mock.patch.object(potato, "_select_verify_and_plan") as checks, \
                mock.patch.object(potato, "_selected_profiles",
                                  lambda _selection: contextlib.nullcontext()), \
                mock.patch("program.ProgramCoordinator.resume",
                           side_effect=RuntimeError("reprise lancée")) as resumed:
            try:
                potato.run_runtime_command("resume", [run_id, "--runtime-root",
                                                      str(self.root)])
            except (SystemExit, RuntimeError):
                pass  # run non livré (sortie non nulle), ou reprise réellement lancée
        return checks, resumed

    def test_a_run_with_work_left_still_checks_its_models_before_resuming(self):
        run = self.program_run()
        with SQLiteStore(self.root / "runtime.db") as store:
            self.assertEqual(resumable_work(store, run.id), ("analyse",))
        checks, resumed = self.resume(run.id)
        self.assertEqual(checks.call_count, 1)
        self.assertEqual(resumed.call_count, 1)

    def test_a_blocked_run_with_nothing_left_makes_no_call_and_no_check(self):
        run = self.program_run()
        self.fail_first_task(run.id)
        with SQLiteStore(self.root / "runtime.db") as store:
            self.assertEqual(resumable_work(store, run.id), ())
            before = [(event.event_type, event.payload) for event in store.list_events(run.id)]
        checks, resumed = self.resume(run.id)
        self.assertEqual(checks.call_count, 0)
        self.assertEqual(resumed.call_count, 0)
        with SQLiteStore(self.root / "runtime.db") as store:
            after = [(event.event_type, event.payload) for event in store.list_events(run.id)]
        self.assertEqual(after, before)  # aucun résultat historique réécrit ni ajouté

    def test_a_finished_run_has_nothing_to_resume(self):
        run = self.program_run()
        with SQLiteStore(self.root / "runtime.db") as store:
            store.set_run_state(run.id, RunState.RUNNING)
            store.set_run_state(run.id, RunState.FINISHED)
            self.assertEqual(resumable_work(store, run.id), ())


if __name__ == "__main__":
    unittest.main()
