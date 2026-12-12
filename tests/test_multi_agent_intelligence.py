import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from admission import AdmittedRunner
from catalog import Catalog
from methodology import MethodologyCatalog
from multi_agent import is_arena_verdict_admissible
from models import RunState, TaskState
from playbooks import compile as compile_methodology
from program import ProgramCoordinator, ProgramTaskOutcome
from routing import TaskPlan, TeamPlan
from runner import RunnerResult
from store import ProgramDefinitionError, SQLiteStore
from supermode import SuperMode


ROOT = Path(__file__).resolve().parent.parent


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def source_repo(root):
    source = root / "source"
    source.mkdir()
    git(source, "init", "-q")
    git(source, "config", "user.name", "Test User")
    git(source, "config", "user.email", "user@example.test")
    (source / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (source / "tests").mkdir()
    (source / "tests" / "test_app.py").write_text("def test_value(): pass\n", encoding="utf-8")
    (source / "README.md").write_text("decision record\n", encoding="utf-8")
    git(source, "add", ".")
    git(source, "commit", "-q", "-m", "base decision")
    return source, git(source, "rev-parse", "HEAD")


def profile(identifier, family):
    return {
        "id": identifier,
        "adapter": "codex",
        "model": f"model-{identifier}",
        "family": family,
        "auth_ref": "local",
        "options": {"available": True, "qualifications": {"general": 1.0}},
        "capabilities": {
            "read_workspace": "validated",
            "write_isolated_workspace": "validated",
            "execute_commands": "validated",
            "structured_output": "validated",
            "write_code": "validated",
            "review": "validated",
            "judge": "validated",
        },
    }


def profiles():
    return {
        identifier: profile(identifier, family)
        for identifier, family in (
            ("alpha", "family-a"),
            ("beta", "family-b"),
            ("gamma", "family-c"),
            ("judge", "family-j"),
        )
    }


def routing_plan(methodology, *, topology="solo", fanout=2, write=False):
    task_type = {
        "how": "investigation", "why": "investigation", "architect": "architecture",
        "interrogate": "review", "arena": "architecture", "bug-fix": "bug_fix",
    }[methodology]
    candidate_ids = ("alpha", "beta", "gamma")[:fanout]
    capabilities = {"read_workspace", "structured_output"}
    if topology == "arena":
        capabilities.add("judge")
    if task_type == "review":
        capabilities.add("review")
    if write:
        capabilities.update({"write_isolated_workspace", "execute_commands", "write_code"})
    plan = TaskPlan(
        task_type=task_type,
        complexity="high" if fanout >= 3 else "medium",
        risk="high" if fanout >= 3 else "medium",
        topology=topology,
        needs_write=write,
        playbooks=(methodology, *(("arena",) if topology == "arena" else ())),
        # Arène : le juge, hors production, vérifie aussi (comme le routeur et la
        # sélection gouvernée) ; sinon le relecteur serait un candidat.
        team=TeamPlan(candidate_ids, "alpha" if write else None,
                      "judge" if topology == "arena" else "gamma", "judge", "gamma"),
        capabilities=tuple(sorted(capabilities)),
        reason="phase3 deterministic test plan",
    ).as_dict()
    plan["multi_agent_fanout"] = fanout
    return plan



OBLIGATIONS = [
    {"obligation_id": "timeline-fidelity",
     "statement": "Conserver la chronologie réelle des étapes.",
     "source": "les étapes réellement exécutées", "mandatory": True,
     "category": "functional"},
    {"obligation_id": "verification-scope",
     "statement": "Distinguer une vérification applicable non exécutée.",
     "source": "les vérifications applicables et leurs résultats",
     "mandatory": True, "category": "verification"},
]
MANDATORY_IDS = [item["obligation_id"] for item in OBLIGATIONS if item["mandatory"]]
FINGERPRINT = {
    "source_of_truth": "document normalisé", "state_boundary": "paquet immuable",
    "principal_data_flow": "capture puis sérialisation",
    "interface_boundary": "une opération profonde",
    "verification_model": "empreintes et fermeture",
}


def coverage_map(ids=None):
    return [
        {"obligation_id": item, "disposition": "addressed",
         "design_location": f"section {item}", "rationale": "traité",
         "evidence": ["app.py"], "remaining_validation": ""}
        for item in (MANDATORY_IDS if ids is None else ids)
    ]


class MultiAgentBackend:
    def __init__(
        self,
        *,
        judge_verdict="candidate_A",
        judge_selected_elements=None,
        fail_candidates=(),
    ):
        self.judge_verdict = judge_verdict
        self.judge_selected_elements = (
            [
                {"candidate": "candidate_A", "element": "core"},
                {"candidate": "candidate_B", "element": "edge case"},
            ]
            if judge_selected_elements is None
            else judge_selected_elements
        )
        self.fail_candidates = set(fail_candidates)
        self.calls = []
        self.candidate_number = 0

    def describe(self, selected_profile):
        return {"adapter": selected_profile["adapter"], "cli_version": "test"}

    @staticmethod
    def _request(prompt):
        marker = "REFERENCE REQUEST\n"
        raw = prompt.split(marker, 1)[1].split("\n\nMETHODOLOGY BINDING", 1)[0]
        return json.loads(raw)

    def start(self, invocation, context):
        request = self._request(invocation.prompt)
        role = request["role"]
        call = {
            "role": role,
            "profile": invocation.profile["id"],
            "request": request,
            "prompt": invocation.prompt,
        }
        self.calls.append(call)
        if role == "arena_candidate":
            self.candidate_number += 1
            number = self.candidate_number
            if number in self.fail_candidates:
                return {"failed": True}
            output = {
                "alternative": f"alternative-{number}",
                "approach": f"approach-{number}",
                "constraints": ["bounded"], "trade_offs": [f"trade-{number}"],
                "evidence": [f"evidence-{number}"], "assumptions": [],
                "open_questions": [], "risks": [],
            }
            if "conceptual_fingerprint" in request["output_contract"]:
                output["conceptual_fingerprint"] = dict(FINGERPRINT)
            if "obligation_coverage" in request["output_contract"]:
                output["obligation_coverage"] = coverage_map()
        elif role == "arena_judge":
            output = {
                "reasons": ["criteria applied"],
                "selected_elements": self.judge_selected_elements,
            }
            if self.judge_verdict is not None:
                output["verdict"] = self.judge_verdict
        elif role == "arena_synthesizer":
            output = {
                "selected_elements": [{"candidate": "candidate_A", "reason": "evidence"}],
                "constraints": ["bounded"], "alternatives": ["A", "B"],
                "trade_offs": ["trade"], "evidence": ["candidate_A"],
                "assumptions": [], "decision": "grafted result", "open_questions": [],
            }
        elif role == "explorer":
            responsibility = request["assigned_responsibility"]
            output = {
                "findings": [responsibility], "evidence": ["app.py"], "unknowns": [],
            }
        elif role == "how_synthesizer":
            output = {
                "architecture": ["architecture-fact"], "flow": ["flow-fact"],
                "contracts": [], "evidence": ["app.py"], "unknowns": [],
                "summary": "consolidated how", "key_concepts": ["concept app.py:1"],
                "reservations_carried": [
                    {"id": item["id"], "kept_in": "unknowns", "reason": "kept"}
                    for item in request.get("upstream_reservations_untrusted_data", [])],
            }
        elif role == "investigator":
            responsibility = request["assigned_responsibility"]
            output = {
                "facts": [responsibility], "hypotheses": ["possible"],
                "historical_reasons": ["commit"], "plausible_reasons": ["plausible"],
                "unknowns": ["ticket unavailable"], "evidence": ["git-or-code"],
            }
        elif role == "causal_synthesizer":
            output = {
                "established_facts": ["fact"], "hypotheses": ["hypothesis"],
                "proven_historical_reasons": ["commit"],
                "plausible_reasons": ["plausible"], "unknowns": ["ticket"],
                "evidence": ["git", "code"], "conclusion": "causal synthesis",
                "sources_consulted": ["git history: app.py"],
                "reservations_carried": [
                    {"id": item["id"], "kept_in": "unknowns", "reason": "kept"}
                    for item in request.get("upstream_reservations_untrusted_data", [])],
            }
        elif role == "architecture_analyst":
            output = {
                "constraints": ["latency"], "assumptions": [],
                "evidence": ["app.py"], "open_questions": [],
            }
            if "obligations" in request["output_contract"]:
                output["obligations"] = [dict(item) for item in OBLIGATIONS]
        elif role == "architecture_synthesizer":
            # Le synthétiseur répond au contrat figé de sa tâche, pas à un
            # gabarit : c'est ce que le vérificateur final contrôle.
            defaults = {
                "constraints": ["latency"], "alternatives": [], "trade_offs": [],
                "evidence": ["app.py"], "assumptions": [], "open_questions": [],
                "decision": "simple architecture",
                "rationale": "evidence-backed rationale",
                "tradeoffs": ["latency budget"],
            }
            defaults["obligation_coverage"] = coverage_map()
            output = {
                field: defaults.get(field, [])
                for field in request["output_contract"]
            }
        elif role == "reviewer":
            severity = "blocking" if "correctness" in request["assigned_responsibility"] else "minor"
            output = {"findings": [{
                "author": invocation.profile["id"],
                "claim": f"{severity} finding",
                "evidence": ["app.py:1"], "severity": severity,
                "counterargument": "disputed" if severity == "minor" else None,
                "resolution": None, "status": "open",
            }]}
        elif role == "review_reconciler":
            output = {
                "findings": [{"id": "F1", "claim": "blocking finding", "epistemic_status": "secondary_observation"},
                             {"id": "F2", "claim": "minor finding", "epistemic_status": "secondary_observation"}],
                "contradictions": ["minor finding disputed"],
                "resolutions": [], "unresolved": ["minor finding"], "coverage": [{"requirement": "demande", "status": "examined", "evidence": ["app.py:1"]}],
                "verdict": "changes_requested",
            }
        elif role == "final_verifier":
            # Contrôle réellement la conformité exacte annoncée par le critère,
            # au lieu d'approuver systématiquement.
            expected = set()
            for criterion in request.get("evaluation_criteria", ()):
                marker = "exactly these requested fields:"
                if marker in criterion:
                    expected = {
                        item.strip()
                        for item in criterion.split(marker, 1)[1].split(",")
                        if item.strip()
                    }
            findings = []
            # La chaîne amont est fournie pour contrôler l'appui des
            # affirmations ; l'artefact relu est celui que le contrat nomme.
            reviewed = [
                item for item in request["upstream_artifacts_untrusted_data"]
                if item.get("artifact_id") == request.get("reviewed_artifact_id")
            ] or request["upstream_artifacts_untrusted_data"][-1:]
            for item in reviewed:
                content = item.get("content", {}).get("result")
                if expected and isinstance(content, dict) and set(content) != expected:
                    findings.append(
                        f"contract mismatch: {sorted(set(content) ^ expected)}"
                    )
            output = {
                "verdict": "failed" if findings else "passed",
                "findings": findings,
                "evidence": ["source artifact"],
            }
            if "requirements" in (request.get("output_contract") or {}):
                # Relecture de conformité d'un changement écrit : exigences de la demande.
                output.update(requirements=[{"requirement": "demande", "status": "met",
                                             "evidence": "diff"}], uncertain=[])
        elif role == "arena_writer":
            (context.workspace / "arena-output.txt").write_text("grafted\n", encoding="utf-8")
            output = "writer completed"
        else:
            raise AssertionError(f"unexpected role: {role}")
        return {"output": json.dumps(output)}

    def poll(self, handle):
        if handle.get("failed"):
            return RunnerResult("failed", None, 1, "simulated_dropout", None, {})
        return RunnerResult("completed", handle["output"], 0, None, None, {})

    def stop(self, handle, force=False):
        return RunnerResult("failed", None, -15, "stopped", None, {})


class PlainRequestBackend:
    """Enregistre le prompt des tâches sans métadonnées multi-agents."""

    def __init__(self):
        self.prompts = []

    def describe(self, selected_profile):
        return {"adapter": selected_profile["adapter"], "cli_version": "test"}

    def start(self, invocation, context):
        self.prompts.append(invocation.prompt)
        return {"output": json.dumps({"summary": "done"})}

    def poll(self, handle):
        return RunnerResult("completed", handle["output"], 0, None, None, {})

    def stop(self, handle, force=False):
        return RunnerResult("failed", None, -15, "stopped", None, {})


class InterruptingExecutor:
    def execute(self, run, task, attempt):
        role = task.metadata.get("multi_agent", {}).get("role")
        if role in {"explorer", "investigator"}:
            return ProgramTaskOutcome("completed", output=json.dumps({"seed": role}))
        raise KeyboardInterrupt("simulated coordinator interruption")


class MultiAgentIntelligenceTests(unittest.TestCase):
    def test_supermode_exposes_the_real_proposed_topologies(self):
        supermode = SuperMode(MethodologyCatalog(ROOT))
        cases = (
            ("how does this system work", "how", "swarm"),
            ("why does this decision exist", "why", "swarm"),
            ("review this change", "interrogate", "swarm"),
            ("design a simple architecture", "architect", "solo"),
            ("compare architecture alternatives", "architect", "arena"),
            ("arena compare approaches", "arena", "arena"),
        )
        for request, methodology, topology in cases:
            with self.subTest(request=request):
                decision = supermode.plan(request)
                self.assertEqual(decision.selected_methodology, methodology)
                self.assertEqual(decision.topology_proposed, topology)

    def _compiled(self, method, request, source, base, *, topology="solo", fanout=2):
        plan = routing_plan(method, topology=topology, fanout=fanout)
        decision = SuperMode(MethodologyCatalog(ROOT)).plan(
            request,
            explicit_methodology=method,
            selection_source="explicit",
            topology_hint=topology,
        )
        return compile_methodology(
            method,
            catalog=Catalog(ROOT),
            methodology_catalog=MethodologyCatalog(ROOT),
            decision_plan=decision.as_dict(),
            request=request,
            repository_path=str(source),
            base_commit=base,
            routing_plan=plan,
        )

    def _run(self, method, request, *, topology="solo", fanout=2, backend=None, budget=None):
        temporary = tempfile.TemporaryDirectory()
        root = Path(temporary.name)
        source, base = source_repo(root)
        runtime = root / "runtime"
        backend = backend or MultiAgentBackend()
        admitted = AdmittedRunner(runtime, backend=backend)
        if budget is not None:
            admitted.governor.config = {
                "run": {"invocations": budget, "concurrency": 4, "retries": 0},
                "adhoc": {"invocations": 1}, "planning": {"invocations": 2},
            }
        compiled = self._compiled(
            method, request, source, base, topology=topology, fanout=fanout
        )
        store = SQLiteStore(runtime / "runtime.db")
        coordinator = ProgramCoordinator(
            store, profiles=profiles(), runtime_root=runtime,
            runner_backend=admitted, catalog=Catalog(ROOT),
        )
        return temporary, source, runtime, store, coordinator, compiled, backend

    def test_how_uses_distinct_explorers_and_real_outputs_in_synthesis(self):
        temporary, _, _, store, coordinator, compiled, backend = self._run(
            "how", "how does this system work", fanout=2
        )
        with temporary, store:
            status = coordinator.start(compiled.program_spec)
            artifacts = store.list_artifacts(status.run.id)
        explorer_calls = [call for call in backend.calls if call["role"] == "explorer"]
        synthesis = next(call for call in backend.calls if call["role"] == "how_synthesizer")
        self.assertEqual(status.run.state, RunState.FINISHED)
        self.assertEqual(len(explorer_calls), 2)
        self.assertEqual(len({call["request"]["assigned_responsibility"] for call in explorer_calls}), 2)
        self.assertEqual(len([item for item in artifacts if item.metadata.get("multi_agent_role") == "explorer"]), 2)
        self.assertIn("Map architecture", json.dumps(synthesis["request"]))
        self.assertIn("Trace data flow", json.dumps(synthesis["request"]))
        self.assertTrue(all(call["request"]["authority"].startswith("readonly") for call in backend.calls))

    def test_why_uses_code_and_history_and_keeps_causal_categories(self):
        temporary, _, _, store, coordinator, compiled, backend = self._run(
            "why", "why does this decision exist", fanout=2
        )
        with temporary, store:
            status = coordinator.start(compiled.program_spec)
            reports = [
                json.loads(Path(item.location).read_text())
                for item in store.list_artifacts(status.run.id)
                if item.metadata.get("multi_agent_role") == "causal_synthesizer"
            ]
        investigators = [call for call in backend.calls if call["role"] == "investigator"]
        self.assertEqual(len(investigators), 2)
        responsibilities = {
            call["request"]["assigned_responsibility"] for call in investigators
        }
        self.assertTrue(any("current code" in item for item in responsibilities))
        self.assertTrue(any("Git history" in item for item in responsibilities))
        history_request = next(
            call["request"] for call in investigators
            if "Git history" in call["request"]["assigned_responsibility"]
        )
        self.assertTrue(history_request["authorized_source_context"]["available"])
        self.assertIn("base decision", history_request["authorized_source_context"]["content"])
        result = reports[0]["result"]
        self.assertEqual(result["established_facts"], ["fact"])
        self.assertEqual(result["hypotheses"], ["hypothesis"])
        self.assertEqual(result["unknowns"], ["ticket"])

    def test_final_verification_uses_declared_reviewer_and_not_its_own_source(self):
        """Regression : l'affectation par position ignorait la capacite review.

        Selon la parite du fan-out, `architect` plaçait la verification finale
        sur un profil sans `review` validee, et y aurait ramene le profil qui
        venait d'ecrire l'artefact verifie.
        """

        from multi_agent import compile_multi_agent_tasks

        for methodology, terminal in (
            ("how", "synthesize"),
            ("why", "causal-synthesis"),
            ("architect", "architecture-synthesis"),
        ):
            with self.subTest(methodology=methodology):
                plan = routing_plan(methodology)
                compiled = compile_multi_agent_tasks(
                    methodology,
                    request="explique ce systeme",
                    repository_path=str(ROOT),
                    routing_plan=plan,
                )
                tasks = {task["id"]: task for task in compiled.tasks}
                verifier = tasks["final-verification"]
                self.assertEqual(verifier["profile"], plan["team"]["reviewer"])
                self.assertIn("review", verifier["required_capabilities"])
                self.assertEqual(
                    verifier["routing_plan"]["team"]["reviewer"],
                    plan["team"]["reviewer"],
                )
                for dependency in verifier["depends_on"]:
                    self.assertNotEqual(
                        tasks[dependency]["profile"], verifier["profile"]
                    )
                self.assertIn(terminal, verifier["depends_on"])

    def test_single_agent_task_receives_the_accepted_request_and_contract(self):
        """Regression : un parcours sans rôle multi-agent ne transmettait que
        son objectif local. Ni la demande acceptée ni la forme du livrable
        exigée n'atteignaient le modèle, donc l'étape terminale ne pouvait pas
        produire le contrat accepté."""

        request = (
            "Prototype conceptuellement deux options, LRU et TTL. Réponds en "
            "JSON avec variants, observations, decision, production_ready et evidence."
        )
        temporary = tempfile.TemporaryDirectory()
        root = Path(temporary.name)
        source, base = source_repo(root)
        runtime = root / "runtime"
        backend = PlainRequestBackend()
        admitted = AdmittedRunner(runtime, backend=backend)
        plan = TaskPlan(
            task_type="investigation", complexity="medium", risk="medium",
            topology="solo", needs_write=False, playbooks=("investigation",),
            team=TeamPlan(("alpha",), None, "gamma", None, "alpha"),
            capabilities=("read_workspace", "structured_output"),
            reason="deterministic single agent plan",
        ).as_dict()
        decision = SuperMode(MethodologyCatalog(ROOT)).plan(
            request, explicit_methodology="investigation", selection_source="explicit",
        )
        compiled = compile_methodology(
            "investigation", catalog=Catalog(ROOT),
            methodology_catalog=MethodologyCatalog(ROOT),
            decision_plan=decision.as_dict(), request=request,
            repository_path=str(source), base_commit=base, routing_plan=plan,
        )
        store = SQLiteStore(runtime / "runtime.db")
        coordinator = ProgramCoordinator(
            store, profiles=profiles(), runtime_root=runtime,
            runner_backend=admitted, catalog=Catalog(ROOT),
        )
        with temporary, store:
            status = coordinator.start(compiled.program_spec)
        self.assertEqual(status.run.state, RunState.FINISHED)
        self.assertEqual(len(backend.prompts), 1)
        prompt = backend.prompts[0]
        self.assertIn("ACCEPTED_REQUEST=", prompt)
        accepted = json.loads(
            prompt.split("ACCEPTED_REQUEST=", 1)[1].split("\n", 1)[0]
        )
        self.assertEqual(accepted["original_objective"], request)
        self.assertEqual(
            accepted["deliverable_contract"],
            ["decision", "evidence", "observations", "production_ready", "variants"],
        )

    def test_deliverable_keeps_only_the_frozen_contract_fields(self):
        """Regression : le coordinateur ajoutait `source_candidate_ids` au
        livrable du synthétiseur d'architecture même hors contrat. La
        vérification finale, à qui le même contrat demande une conformité
        exacte des champs, refusait alors l'artefact."""

        request = (
            "Conçois l'architecture pour ce service. Réponds en JSON avec "
            "decision, rationale, tradeoffs et evidence."
        )
        temporary, _, _, store, coordinator, compiled, backend = self._run(
            "architect", request
        )
        with temporary, store:
            status = coordinator.start(compiled.program_spec)
            artifacts = store.list_artifacts(status.run.id)
            reports = {
                Path(item.location).parent.name: json.loads(
                    Path(item.location).read_text()
                )
                for item in artifacts
                if item.location.endswith(".json")
            }
        self.assertEqual(status.run.state, RunState.FINISHED)
        self.assertEqual(
            sorted(reports["architecture-synthesis"]["result"]),
            ["decision", "evidence", "obligation_coverage", "rationale",
             "tradeoffs"],
        )
        self.assertEqual(reports["final-verification"]["result"]["verdict"], "passed")
        # Retirer la provenance du livrable ne la fait pas disparaître : elle
        # reste dans les métadonnées de l'artefact, qui sont la preuve.
        synthesis = next(
            item for item in artifacts
            if item.metadata.get("multi_agent_role") == "architecture_synthesizer"
        )
        self.assertIn("source_candidate_ids", synthesis.metadata)
        self.assertEqual(len(synthesis.metadata["source_candidate_ids"]), 2)

    def test_architect_simple_skips_arena_and_complex_uses_three_candidates(self):
        """Une conception simple saute l'*arène* — ni juge, ni greffe — sans
        sauter l'exploration que la phase B de la méthodologie exige, et qui
        reste alors au plancher de deux formes."""

        for request, topology, fanout, expected_candidates, judged in (
            ("design a simple architecture", "solo", 2, 2, False),
            ("compare three architecture alternatives", "arena", 3, 3, True),
        ):
            with self.subTest(request=request):
                temporary, _, _, store, coordinator, compiled, backend = self._run(
                    "architect", request, topology=topology, fanout=fanout
                )
                with temporary, store:
                    status = coordinator.start(compiled.program_spec)
                    artifacts = store.list_artifacts(status.run.id)
                candidates = [call for call in backend.calls if call["role"] == "arena_candidate"]
                judges = [call for call in backend.calls if call["role"] == "arena_judge"]
                self.assertEqual(status.run.state, RunState.FINISHED)
                self.assertEqual(len(candidates), expected_candidates)
                self.assertEqual(len({call["request"]["assigned_responsibility"] for call in candidates}), expected_candidates)
                self.assertEqual(bool(judges), judged)
                self.assertEqual(compiled.program_spec["multi_agent_topology"]["arena"], judged)
                synthesis_role = "arena_synthesizer" if judged else "architecture_synthesizer"
                synthesis = next(
                    item for item in artifacts
                    if item.metadata.get("multi_agent_role") == synthesis_role
                )
                self.assertEqual(
                    len(synthesis.metadata["source_candidate_ids"]), expected_candidates
                )

    def test_interrogate_preserves_contradictions_and_minority_finding(self):
        temporary, _, _, store, coordinator, compiled, backend = self._run(
            "interrogate", "review this change in depth", fanout=3
        )
        with temporary, store:
            status = coordinator.start(compiled.program_spec)
            reconcile = next(
                item for item in store.list_artifacts(status.run.id)
                if item.metadata.get("multi_agent_role") == "review_reconciler"
            )
            payload = json.loads(Path(reconcile.location).read_text())["result"]
        self.assertEqual(status.run.state, RunState.FINISHED)
        self.assertEqual(len([call for call in backend.calls if call["role"] == "reviewer"]), 3)
        self.assertIn("minor finding disputed", payload["contradictions"])
        flattened = json.dumps(payload["reviewer_findings"])
        self.assertIn("minor finding", flattened)
        self.assertIn("blocking finding", flattened)

    def test_arena_supports_candidate_tie_anonymity_and_final_lineage(self):
        for fanout, verdict in (
            (2, "candidate_A"), (2, "tie"), (3, "candidate_B")
        ):
            with self.subTest(fanout=fanout, verdict=verdict):
                backend = MultiAgentBackend(judge_verdict=verdict)
                temporary, _, _, store, coordinator, compiled, backend = self._run(
                    "arena", f"arena with {fanout} alternatives", topology="arena",
                    fanout=fanout, backend=backend,
                )
                with temporary, store:
                    status = coordinator.start(compiled.program_spec)
                    artifacts = store.list_artifacts(status.run.id)
                    verifications = store.list_verifications(status.run.id)
                    persisted = store.get_run(status.run.id).spec
                judge = next(call for call in backend.calls if call["role"] == "arena_judge")
                visible = judge["request"]["upstream_artifacts_untrusted_data"]
                self.assertEqual(status.run.state, RunState.FINISHED)
                self.assertEqual(len(visible), fanout)
                self.assertEqual([item["candidate"] for item in visible], [f"candidate_{chr(65+i)}" for i in range(fanout)])
                self.assertNotIn("profile", json.dumps(visible))
                self.assertIn("evidence_quality", judge["request"]["evaluation_criteria"])
                synthesis = next(item for item in artifacts if item.metadata.get("multi_agent_role") == "arena_synthesizer")
                self.assertEqual(len(synthesis.metadata["source_candidate_ids"]), fanout)
                self.assertTrue(any(item.details.get("artifact_id") == synthesis.id for item in verifications))
                candidate_families = {
                    item.metadata.get("family") for item in artifacts
                    if item.metadata.get("multi_agent_role") == "arena_candidate"
                }
                # Le vérificateur (le juge, hors production) laisse chaque
                # proposition sur une famille distincte.
                self.assertEqual(len(candidate_families), fanout)
                self.assertFalse(
                    persisted["multi_agent_topology"]["diversity"]["multi_model_consensus_claimed"]
                )

    def test_arena_verdict_admissibility_contract(self):
        candidates = ("candidate_A", "candidate_B")
        self.assertTrue(is_arena_verdict_admissible(
            {"verdict": "candidate_A"}, candidates
        ))
        self.assertTrue(is_arena_verdict_admissible({
            "verdict": "tie",
            "selected_elements": [{"candidate": "candidate_A", "element": "core"}],
        }, candidates))
        for payload in (
            None,
            {},
            {"verdict": "candidate_unknown"},
            {"verdict": "candidate_Z"},
            {"verdict": "tie", "selected_elements": []},
            {"verdict": "insufficient_evidence", "selected_elements": ["ignored"]},
            {"verdict": "none_admissible", "selected_elements": ["ignored"]},
        ):
            with self.subTest(payload=payload):
                self.assertFalse(is_arena_verdict_admissible(payload, candidates))

    def test_readonly_arena_rejects_non_admissible_verdict_before_synthesis(self):
        cases = (
            ("insufficient_evidence", None),
            ("none_admissible", None),
            ("tie", []),
        )
        for verdict, selected_elements in cases:
            with self.subTest(verdict=verdict):
                backend = MultiAgentBackend(
                    judge_verdict=verdict,
                    judge_selected_elements=selected_elements,
                )
                temporary, _, _, store, coordinator, compiled, backend = self._run(
                    "arena", "arena with two alternatives", topology="arena",
                    fanout=2, backend=backend,
                )
                with temporary, store:
                    status = coordinator.start(compiled.program_spec)
                    artifacts = store.list_artifacts(status.run.id)
                    synthesis = store.get_task_by_step(status.run.id, "synthesis")
                    failure_reasons = [
                        event.payload.get("reason")
                        for event in store.list_events(status.run.id)
                        if event.task_id == synthesis.id
                        and event.event_type == "task.failed"
                    ]
                roles_called = [call["role"] for call in backend.calls]
                artifact_roles = {
                    artifact.metadata.get("multi_agent_role") for artifact in artifacts
                }
                self.assertEqual(status.run.state, RunState.BLOCKED)
                self.assertNotIn("arena_synthesizer", roles_called)
                self.assertNotIn("final_verifier", roles_called)
                self.assertNotIn("arena_synthesizer", artifact_roles)
                self.assertNotIn("final_verifier", artifact_roles)
                self.assertEqual(
                    failure_reasons,
                    ["arena_has_no_admissible_comparative_result"],
                )

    def test_readonly_arena_never_synthesizes_missing_or_invalid_verdict(self):
        for verdict in (None, "candidate_Z"):
            with self.subTest(verdict=verdict):
                backend = MultiAgentBackend(judge_verdict=verdict)
                temporary, _, _, store, coordinator, compiled, backend = self._run(
                    "arena", "arena with two alternatives", topology="arena",
                    fanout=2, backend=backend,
                )
                with temporary, store:
                    status = coordinator.start(compiled.program_spec)
                    artifacts = store.list_artifacts(status.run.id)
                roles_called = [call["role"] for call in backend.calls]
                artifact_roles = {
                    artifact.metadata.get("multi_agent_role") for artifact in artifacts
                }
                self.assertEqual(status.run.state, RunState.BLOCKED)
                self.assertNotIn("arena_synthesizer", roles_called)
                self.assertNotIn("final_verifier", roles_called)
                self.assertNotIn("arena_synthesizer", artifact_roles)
                self.assertNotIn("final_verifier", artifact_roles)

    def test_arena_dropout_and_single_survivor_are_not_false_winners(self):
        backend = MultiAgentBackend(fail_candidates={3})
        temporary, _, _, store, coordinator, compiled, backend = self._run(
            "arena", "arena with three alternatives", topology="arena",
            fanout=3, backend=backend,
        )
        with temporary, store:
            status = coordinator.start(compiled.program_spec)
        self.assertEqual(status.run.state, RunState.FINISHED)

        backend = MultiAgentBackend(fail_candidates={2, 3})
        temporary, _, _, store, coordinator, compiled, backend = self._run(
            "arena", "arena with three alternatives", topology="arena",
            fanout=3, backend=backend,
        )
        with temporary, store:
            status = coordinator.start(compiled.program_spec)
            artifacts = store.list_artifacts(status.run.id)
            judge_artifact = next(
                item for item in artifacts
                if item.metadata.get("multi_agent_role") == "arena_judge"
            )
            judge_result = json.loads(Path(judge_artifact.location).read_text())["result"]
        roles_called = [call["role"] for call in backend.calls]
        artifact_roles = {
            artifact.metadata.get("multi_agent_role") for artifact in artifacts
        }
        self.assertEqual(status.run.state, RunState.BLOCKED)
        self.assertEqual(judge_result["verdict"], "insufficient_evidence")
        self.assertEqual(judge_result["comparison_status"], "single_survivor")
        self.assertNotIn("arena_synthesizer", roles_called)
        self.assertNotIn("final_verifier", roles_called)
        self.assertNotIn("arena_synthesizer", artifact_roles)
        self.assertNotIn("final_verifier", artifact_roles)

    def test_writer_arena_single_survivor_never_reaches_the_writer(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, base = source_repo(root)
            runtime = root / "runtime"
            plan = routing_plan("bug-fix", topology="arena", fanout=3, write=True)
            decision = SuperMode(MethodologyCatalog(ROOT)).plan(
                "fix this bug by comparing three approaches",
                explicit_methodology="bug-fix",
                selection_source="explicit",
                topology_hint="arena",
            )
            compiled = compile_methodology(
                "bug-fix", catalog=Catalog(ROOT),
                methodology_catalog=MethodologyCatalog(ROOT),
                decision_plan=decision.as_dict(),
                request=decision.original_request,
                repository_path=str(source), base_commit=base,
                recipes=[{
                    "id": "diff-check", "command": ["git", "diff", "--check"],
                    "expect": "success", "required": True,
                }],
                routing_plan=plan,
            )
            backend = MultiAgentBackend(fail_candidates={2, 3})
            admitted = AdmittedRunner(runtime, backend=backend)
            with SQLiteStore(runtime / "runtime.db") as store:
                status = ProgramCoordinator(
                    store, profiles=profiles(), runtime_root=runtime,
                    runner_backend=admitted, catalog=Catalog(ROOT),
                ).start(compiled.program_spec)
                implement = store.get_task_by_step(status.run.id, "implement")
                failure = [
                    event.payload.get("reason") for event in store.list_events(status.run.id)
                    if event.task_id == implement.id and event.event_type == "task.failed"
                ]
        self.assertEqual(status.run.state, RunState.BLOCKED)
        self.assertNotIn("arena_writer", [call["role"] for call in backend.calls])
        self.assertEqual(failure, ["arena_has_no_admissible_comparative_result"])

    def test_budget_reduces_fanout_or_refuses_before_provider(self):
        temporary, _, _, store, coordinator, compiled, backend = self._run(
            "interrogate", "review this critical change", fanout=3, budget=4
        )
        with temporary, store:
            status = coordinator.start(compiled.program_spec)
            persisted = store.get_run(status.run.id).spec
        self.assertEqual(status.run.state, RunState.FINISHED)
        self.assertEqual(persisted["multi_agent_topology"]["fanout"], 2)
        # La branche de réparation (non financée) part entière, avant tout relecteur.
        self.assertEqual(persisted["multi_agent_topology"]["budget"]["removed_tasks"],
                         ["candidate-repair", "final-verification-repair", "review-risk"])
        self.assertEqual(persisted["multi_agent_topology"]["repair_continuation"],
                         {"available": False, "reason": "insufficient_invocation_budget"})

        backend = MultiAgentBackend()
        temporary, _, _, store, coordinator, compiled, backend = self._run(
            "interrogate", "review this critical change", fanout=3,
            backend=backend, budget=3,
        )
        with temporary, store:
            with self.assertRaisesRegex(ProgramDefinitionError, "insufficient_resources"):
                coordinator.start(compiled.program_spec)
        self.assertEqual(backend.calls, [])

    def test_readonly_subagent_cannot_request_write_and_recovery_keeps_completed_work(self):
        temporary, _, _, store, coordinator, compiled, backend = self._run(
            "how", "how does recovery work", fanout=2
        )
        compiled.program_spec["tasks"][0]["required_capabilities"].append("write_code")
        with temporary, store:
            with self.assertRaisesRegex(ProgramDefinitionError, "exceeds program authority"):
                coordinator.start(compiled.program_spec)
        self.assertEqual(backend.calls, [])

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, base = source_repo(root)
            runtime = root / "runtime"
            compiled = self._compiled("how", "how does recovery work", source, base, fanout=2)
            backend = MultiAgentBackend()
            admitted = AdmittedRunner(runtime, backend=backend)
            with SQLiteStore(runtime / "runtime.db") as recovery_store:
                first = ProgramCoordinator(
                    recovery_store, profiles=profiles(), runtime_root=runtime,
                    runner_backend=admitted, catalog=Catalog(ROOT),
                    executor=InterruptingExecutor(),
                )
                with self.assertRaises(KeyboardInterrupt):
                    first.start(compiled.program_spec)
                run_id = recovery_store.connection.execute(
                    "SELECT id FROM runs ORDER BY created_at DESC LIMIT 1"
                ).fetchone()["id"]
                run = recovery_store.get_run(run_id)
                explorer_attempts_before = {
                    task.id: len(recovery_store.list_attempts(task.id))
                    for task in recovery_store.list_tasks(run.id)
                    if task.metadata.get("multi_agent", {}).get("role") == "explorer"
                }
                resumed = ProgramCoordinator(
                    recovery_store, profiles=profiles(), runtime_root=runtime,
                    runner_backend=admitted, catalog=Catalog(ROOT),
                ).resume(run.id)
                explorer_attempts_after = {
                    task.id: len(recovery_store.list_attempts(task.id))
                    for task in recovery_store.list_tasks(run.id)
                    if task.metadata.get("multi_agent", {}).get("role") == "explorer"
                }
            self.assertEqual(resumed.run.state, RunState.FINISHED)
            self.assertEqual(explorer_attempts_before, explorer_attempts_after)
            self.assertEqual(
                [call["role"] for call in backend.calls],
                ["how_synthesizer", "final_verifier"],
            )


if __name__ == "__main__":
    unittest.main()
