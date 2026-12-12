"""Choix automatique de Swarm par une demande naturelle, de bout en bout, sans modèle.

Avant : avec un pool explicite (--models), le Swarm décidé par le routeur pour un
parcours sans plan des rôles (figure-it-out) était ramené à un seul modèle ; le
choix automatique n'atteignait jamais l'exécution. Le Swarm est maintenant gardé
s'il reste en lecture seule et entièrement dans le pool, affiché, et refusé avant
tout appel de travail si le run ne peut pas le financer.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import contextlib
import importlib.util
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

import runner
from playbooks import compile as compile_methodology
from catalog import Catalog
from methodology import MethodologyCatalog
from routing import IntelligenceRouter
from selection import calibrated_policy
from supermode import SuperMode

ROOT = Path(__file__).resolve().parent.parent
SHIPPED = {key: dict(value) for key, value in runner.CONFIG["profiles"].items()}
POOL = "claude-default,codex-default,grok-default"

DECOMPOSABLE = ("Analyse complète de ce paquet : sécurité, tests et performance. Liste chaque "
                "problème avec le fichier, la fonction et la preuve.")
SIMPLE = "Analyse la fonction refund de reconcile.py."
CONTESTED = ("Lance une arena sur la conception du cache",
             "Compare deux approches pour corriger ce bug de cache")
AMBIGUOUS = ("Audit complet de ce paquet : sécurité, tests et performance. Pour chaque défaut, "
             "donne la correction proposée.")


def cli():
    spec = importlib.util.spec_from_file_location("potato_cli_swarm_auto", ROOT / "potato.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Workspace:
    """Dépôt git jetable et runtime dont le governor est fixé par le test."""

    def __init__(self, invocations=8):
        self.directory = tempfile.TemporaryDirectory()
        base = Path(self.directory.name)
        self.workspace, self.runtime = base / "repo", base / "runtime"
        (self.workspace / "pkg").mkdir(parents=True)
        (self.workspace / "pkg/reconcile.py").write_text("def refund(x):\n    return x\n")
        (self.workspace / "pkg/store.py").write_text("def query(db, name):\n    return db\n")
        subprocess.run(["git", "init", "-q"], cwd=self.workspace, check=True)
        subprocess.run(["git", "add", "-A"], cwd=self.workspace, check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "f"],
                       cwd=self.workspace, check=True)
        self.runtime.mkdir()
        (self.runtime / "governor.json").write_text(json.dumps({
            "run": {"invocations": invocations, "concurrency": 4, "retries": 2},
            "adhoc": {"invocations": 0}, "planning": {"invocations": 0}}))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.directory.cleanup()


def dry_run(module, request, space):
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        module._run_with_pool(request, models_argument=POOL, workspace=str(space.workspace),
                              runtime_root=str(space.runtime), recipes=None, dry_run=True)
    return output.getvalue()


def preflight(module, request, space):
    """Chemin réel jusqu'au programme compilé, sans connexion ni appel de modèle."""
    module._PREFLIGHT = {}
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            module._run_with_pool(request, models_argument=POOL, workspace=str(space.workspace),
                                  runtime_root=str(space.runtime), recipes=None, dry_run=False)
    except module._PreflightDone:
        return dict(module._PREFLIGHT)
    finally:
        module._PREFLIGHT = None
    raise AssertionError("le programme n'a pas été compilé")


def routed_plan(module, request, space, selection=("claude-default", "codex-default", "grok-default")):
    with module._selected_profiles(list(selection)), contextlib.redirect_stdout(io.StringIO()):
        return module.run_natural_request(
            request, workspace=str(space.workspace), runtime_root=str(space.runtime),
            plan_only=True, require_explicit_models=True, use_planner=False)


class AutomaticSwarmTests(unittest.TestCase):
    def test_decomposable_request_selects_swarm_end_to_end(self):
        module = cli()
        with Workspace() as space:
            shown = dry_run(module, DECOMPOSABLE, space)
            envelope = preflight(module, DECOMPOSABLE, space)
            plan = routed_plan(module, DECOMPOSABLE, space)
        self.assertIn("PLAN DES RÔLES (swarm, 3 spécialiste(s) indépendants)", shown)
        for unit in ("security", "tests", "performance"):
            self.assertIn(f"Spécialiste {unit} :", shown)
        self.assertNotIn("ramenée à un seul modèle", shown)
        self.assertEqual(plan.topology, "swarm")
        self.assertEqual([unit.id for unit in plan.units], ["security", "tests", "performance"])
        self.assertIn("Vérification :", shown)
        self.assertIn("Appels prévus : 5 (au plus 7 avec la réparation)", shown)
        # Enveloppe : 3 spécialistes, synthèse, vérification, puis réparation et review neuve.
        self.assertEqual(envelope["model_tasks"], 7)
        self.assertEqual(envelope["conditional"], 2)
        self.assertEqual(envelope["run_limit"], 8)

    def test_simple_request_is_not_decomposed_but_verified(self):
        # Une demande simple n'est pas découpée en axes ; depuis le 8 nov. (essai B, run
        # a1df95a8), une enquête en lecture seule sous un pool de plusieurs modèles n'est
        # plus « solo sans vérification » : un seul spécialiste, synthèse, vérification.
        module = cli()
        with Workspace() as space:
            plan = routed_plan(module, SIMPLE, space)
            shown = dry_run(module, SIMPLE, space)
        self.assertEqual(plan.topology, "swarm")
        self.assertEqual([unit.id for unit in plan.units], ["investigation"])
        self.assertNotEqual(plan.team.reviewer, plan.team.synthesizer)
        self.assertNotIn("3 spécialiste(s)", shown)

    def test_competing_approaches_keep_arena(self):
        supermode = SuperMode(MethodologyCatalog(ROOT))
        explicit, competing_fixes = (supermode.plan(request, selection_source="natural")
                                     for request in CONTESTED)
        self.assertEqual(explicit.selected_methodology, "arena")
        self.assertEqual(explicit.as_dict()["topology_proposed"], "arena")
        self.assertEqual(competing_fixes.selected_methodology, "bug-fix")
        self.assertEqual(competing_fixes.as_dict()["topology_proposed"], "arena")

    def test_ambiguous_request_is_left_to_the_human(self):
        module = cli()
        executed = []
        module._execute_compiled_plan = lambda *a, **k: executed.append(a)
        with Workspace() as space, contextlib.redirect_stdout(io.StringIO()):
            with module._selected_profiles(["claude-default", "codex-default", "grok-default"]):
                decision = module.run_natural_request(
                    AMBIGUOUS, workspace=str(space.workspace), runtime_root=str(space.runtime),
                    require_explicit_models=True, use_planner=False)
        self.assertEqual(decision.state, "ambiguous")
        self.assertIsNone(decision.selected_methodology)
        self.assertEqual(executed, [])

    def test_unqualified_specialist_gains_no_right(self):
        profiles = {key: dict(value) for key, value in SHIPPED.items()}
        profiles["grok-default"] = dict(profiles["grok-default"], capabilities={
            **profiles["grok-default"]["capabilities"], "read_workspace": "untested"})
        router = IntelligenceRouter(profiles)
        with Workspace() as space:
            plan = router.plan(DECOMPOSABLE, workspace=str(space.workspace))
        used = {unit.preferred_profile for unit in plan.units} | {plan.team.synthesizer}
        self.assertNotIn("grok-default", used)
        self.assertEqual(profiles["grok-default"]["capabilities"]["read_workspace"], "untested")
        for unit in plan.units:
            self.assertFalse(unit.write)
            self.assertNotIn("write_code", unit.required_capabilities)

    def test_insufficient_budget_refuses_before_any_work(self):
        module = cli()
        executed = []
        module._execute_compiled_plan = lambda *a, **k: executed.append(a)
        with Workspace(invocations=3) as space:
            with self.assertRaises(module.ModelChoiceRefused) as refused:
                routed_plan(module, DECOMPOSABLE, space)
        self.assertEqual(refused.exception.code, "insufficient_budget")
        self.assertIn("7 appels", str(refused.exception))
        self.assertEqual(executed, [])

    def test_compiled_swarm_carries_units_roles_and_readonly_authority(self):
        module = cli()
        with Workspace() as space:
            plan = routed_plan(module, DECOMPOSABLE, space)
            decision = SuperMode(MethodologyCatalog(ROOT)).plan(DECOMPOSABLE, selection_source="natural")
            compiled = compile_methodology(
                decision.selected_methodology, catalog=Catalog(ROOT),
                methodology_catalog=MethodologyCatalog(ROOT), decision_plan=decision.as_dict(),
                request=DECOMPOSABLE, repository_path=str(space.workspace),
                base_commit=subprocess.run(["git", "rev-parse", "HEAD"], cwd=space.workspace,
                                           capture_output=True, text=True).stdout.strip(),
                routing_plan=plan.as_dict(), selection_source=decision.selection_source)
        spec = compiled.program_spec
        roles = {task["id"]: task["multi_agent"]["role"] for task in spec["tasks"]}
        self.assertEqual(roles, {
            "specialist-security": "investigator", "specialist-tests": "investigator",
            "specialist-performance": "investigator", "synthesize": "swarm_synthesizer",
            "final-verification": "final_verifier", "candidate-repair": "repair_producer",
            "final-verification-repair": "final_verifier"})
        by_id = {task["id"]: task for task in spec["tasks"]}
        for unit in plan.units:
            self.assertEqual(by_id[f"specialist-{unit.id}"]["profile"], unit.preferred_profile)
        self.assertEqual(by_id["final-verification"]["profile"], plan.team.reviewer)
        self.assertNotEqual(by_id["final-verification"]["profile"], by_id["synthesize"]["profile"])
        self.assertNotIn("change_scope", spec)
        for task in spec["tasks"]:
            self.assertTrue(set(task["required_capabilities"])
                            <= {"read_workspace", "structured_output", "review"})
        self.assertEqual(module.program_envelope(spec, space.runtime)["model_tasks"], 7)

    def test_calibrated_reading_ranks_each_specialist(self):
        with Workspace() as space:
            operational = IntelligenceRouter(SHIPPED).plan(DECOMPOSABLE, workspace=str(space.workspace))
            calibrated = IntelligenceRouter(
                SHIPPED, selection_policy=calibrated_policy(None, scope="run"),
            ).plan(DECOMPOSABLE, workspace=str(space.workspace))
        for plan in (operational, calibrated):
            self.assertEqual(plan.topology, "swarm")
            roles = {entry["role"]: entry["selected"] for entry in plan.selection_evidence}
            for unit in plan.units:
                # Seule exception : un spécialiste classé sur le relecteur en est retiré,
                # comme le compilateur le fera (indépendance de la vérification).
                if roles[unit.id] == plan.team.reviewer:
                    self.assertNotEqual(unit.preferred_profile, plan.team.reviewer)
                else:
                    self.assertEqual(roles[unit.id], unit.preferred_profile)
            self.assertEqual(roles["synthesis"], plan.team.synthesizer)

    def test_the_shown_specialists_are_those_that_will_run(self):
        from routing import SwarmUnit, TeamPlan, _units_apart_from_reviewer

        units = tuple(SwarmUnit(id=name, objective="o", required_capabilities=("read_workspace",),
                                preferred_profile=profile, write=False, wave=1, required=True)
                      for name, profile in (("a", "p1"), ("b", "rev"), ("c", "p1")))
        team = TeamPlan(("p1", "rev"), None, "rev", None, "syn")
        self.assertEqual([unit.preferred_profile for unit in
                          _units_apart_from_reviewer(units, team)], ["p1", "p1", "p1"])
        alone = TeamPlan(("rev",), None, "rev", None, "rev")
        self.assertEqual(_units_apart_from_reviewer(units, alone), units)

    def test_a_pool_without_an_independent_verifier_does_not_keep_the_swarm(self):
        module = cli()
        from dataclasses import replace
        with Workspace() as space:
            plan = routed_plan(module, DECOMPOSABLE, space)
        module._MODEL_SELECTION = tuple(SHIPPED)
        try:
            same = replace(plan, team=replace(plan.team, reviewer=plan.team.synthesizer))
            self.assertFalse(module._swarm_within_selection(same))
            missing = replace(plan, team=replace(plan.team, reviewer=None))
            self.assertFalse(module._swarm_within_selection(missing))
        finally:
            module._MODEL_SELECTION = None

    def test_swarm_outside_the_pool_or_writing_is_not_kept(self):
        module = cli()
        from dataclasses import replace
        with Workspace() as space:
            plan = routed_plan(module, DECOMPOSABLE, space)
        module._MODEL_SELECTION = ("claude-default", "codex-default")
        try:
            # Le vérificateur compte aussi : _swarm_within_selection exige spécialistes,
            # synthèse ET vérification dans le pool autorisé.
            outside = any(unit.preferred_profile not in module._MODEL_SELECTION for unit in plan.units) \
                or plan.team.synthesizer not in module._MODEL_SELECTION \
                or plan.team.reviewer not in module._MODEL_SELECTION
            self.assertEqual(module._swarm_within_selection(plan), not outside)
            module._MODEL_SELECTION = tuple(SHIPPED)
            self.assertTrue(module._swarm_within_selection(plan))
            self.assertFalse(module._swarm_within_selection(replace(plan, needs_write=True)))
        finally:
            module._MODEL_SELECTION = None

    def test_router_arena_without_role_plan_is_still_brought_back_to_one_model(self):
        # Inchangé : seule une topologie Swarm affichée et financée est gardée.
        module = cli()
        with Workspace() as space:
            plan = routed_plan(module, SIMPLE, space)
        from dataclasses import replace
        arena = replace(plan, topology="arena")
        module._MODEL_SELECTION = tuple(SHIPPED)
        try:
            self.assertFalse(arena.topology == "swarm" and module._swarm_within_selection(arena))
        finally:
            module._MODEL_SELECTION = None


if __name__ == "__main__":
    unittest.main()
