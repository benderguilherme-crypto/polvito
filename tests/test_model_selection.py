"""Choix explicite des modèles, vérification réelle et répartition des rôles.

Ces tests n'appellent aucun modèle : les appels « réels » sont remplacés par
un exécuteur simulé qui reçoit exactement la commande et l'environnement
que Potato construirait pour le run.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

import runner
from tests.probe_fixtures import fake_isolation
from model_selection import (
    SelectionError, configured_profiles, interactive_selection, parse_selection, plan_roles,
    probe_profile, resolve_selection,
)
from multi_agent import compile_multi_agent_tasks
from routing import task_plan_from_dict
import tests.test_multi_agent_intelligence as multi_agent_tests
from tests.test_multi_agent_intelligence import MultiAgentBackend

ROOT = Path(__file__).resolve().parent.parent
CODEX_401 = (
    "model: gpt-5.6-sol\nERROR: Your access token could not be refreshed because "
    "your refresh token was already used. Please log out and sign in again.\n"
)


def _profile(adapter, model, family, *, review="untested", judge_cap="validated", **quality):
    return {
        "adapter": adapter, "model": model, "family": family,
        "options": {"available": True, "qualifications": {
            "architecture": 0.8, "judge": 0.8, "synthesis": 0.8, "review": 0.8, **quality,
        }},
        "capabilities": {
            "read_workspace": "validated", "structured_output": "validated",
            "judge": judge_cap, "review": review,
        },
    }


def shipped():
    """Les trois profils livrés, tels que router.json les déclare."""
    return {key: dict(value) for key, value in runner.CONFIG["profiles"].items()}


def without_review(*profile_ids):
    """Profils livrés, mais sans « review » validée pour les profils donnés."""
    profiles = json.loads(json.dumps(shipped()))
    for profile_id in profile_ids or ("codex-default", "grok-default"):
        profiles[profile_id]["capabilities"]["review"] = "untested"
    return profiles


def four():
    return {
        "a": _profile("claude", "m-a", "fa", review="validated", judge=0.9),
        "b": _profile("codex", "m-b", "fb", architecture=0.9),
        "c": _profile("cursor", "m-c", "fc", architecture=0.85),
        "d": _profile("claude", "m-d", "fd", review="validated", synthesis=0.95),
    }


class SelectionTests(unittest.TestCase):
    def test_the_runtime_can_set_a_profile_unavailable_with_its_reason(self):
        import json as json_module
        import tempfile
        from pathlib import Path

        import potato

        with tempfile.TemporaryDirectory() as root:
            # Aucun fichier, ou un fichier illisible : rien ne change.
            self.assertTrue(potato._runtime_unavailable(four(), root=root)["d"]
                            .get("options", {}).get("available", True))
            Path(root, "profile_availability.json").write_text("{")
            self.assertTrue(potato._runtime_unavailable(four(), root=root)["d"]
                            .get("options", {}).get("available", True))
            Path(root, "profile_availability.json").write_text(
                json_module.dumps({"d": "refusé sous confinement", "zz": "inconnu"}))
            profiles = potato._runtime_unavailable(four(), root=root)
        self.assertEqual(profiles["d"]["options"]["available"], False)
        self.assertEqual(profiles["d"]["options"]["unavailable_reason"], "refusé sous confinement")
        self.assertNotIn("zz", profiles)
        self.assertNotIn("d", {item["id"] for item in configured_profiles(profiles)})

    def test_an_unavailable_profile_is_refused_with_its_reason(self):
        # Fable sous confinement : déclaré, retiré de la liste, jamais « inconnu ».
        profiles = four()
        profiles["d"]["options"] = {**profiles["d"].get("options", {}), "available": False,
                                    "unavailable_reason": "garde-fous sous --restricted"}
        self.assertNotIn("d", {item["id"] for item in configured_profiles(profiles)})
        with self.assertRaises(SelectionError) as refused:
            parse_selection("a,d", profiles)
        self.assertIn("indisponible", str(refused.exception))
        self.assertIn("garde-fous sous --restricted", str(refused.exception))

    def test_an_allowed_pool_has_at_least_one_distinct_configured_profile(self):
        profiles = four()
        self.assertEqual(parse_selection("a,b", profiles), ["a", "b"])
        self.assertEqual(parse_selection(" a , b , c , d ", profiles), ["a", "b", "c", "d"])
        self.assertEqual(parse_selection("a", profiles), ["a"])
        for raw in ("a,a", "a,z", ""):
            with self.assertRaises(SelectionError):
                parse_selection(raw, profiles)
        # Plus de plafond structurel : un cinquième profil configuré s'autorise.
        profiles["e"] = _profile("codex", "m-e", "fe")
        self.assertEqual(parse_selection("a,b,c,d,e", profiles), ["a", "b", "c", "d", "e"])
        # Une limite de sécurité, si elle est déclarée, s'applique hors du moteur.
        with self.assertRaises(SelectionError) as refused:
            parse_selection("a,b,c,d,e", profiles, maximum=4)
        self.assertIn("au plus 4", str(refused.exception))

    def test_the_menu_lists_profiles_and_returns_the_choice(self):
        listed = configured_profiles(shipped())
        qualified = [item["id"] for item in listed if item["qualified"]]
        last = len(qualified)
        shown, answers = [], iter([str(len(listed) + 5), f"1,{last}"])
        chosen = interactive_selection(
            shipped(), read=lambda prompt: next(answers), write=shown.append,
        )
        self.assertEqual(chosen, [qualified[0], qualified[-1]])
        self.assertIn(qualified[0], "\n".join(shown))
        self.assertTrue(any("refusée" in line for line in shown))

    def test_an_unqualified_profile_is_listed_marked_and_filtered_by_role(self):
        profiles = four()
        profiles["new"] = _profile("claude", "m-new", "fa")
        profiles["new"]["capabilities"].update(read_workspace="untested",
                                               structured_output="untested")
        listed = configured_profiles(profiles)
        self.assertEqual([item["id"] for item in listed], ["a", "b", "c", "d", "new"])
        self.assertFalse(listed[-1]["qualified"])
        shown = []
        chosen = interactive_selection(profiles, read=lambda _: "1,2,5", write=shown.append)
        self.assertEqual(chosen, ["a", "b", "new"])
        self.assertIn("non qualifié : read_workspace (untested), structured_output (untested)",
                      "\n".join(shown))
        plan = plan_roles(chosen, profiles, task_type="investigation", methodology="how")
        self.assertNotIn("new", plan.used)
        self.assertIn("new", plan.allowed)
        with self.assertRaises(SelectionError) as refused:
            plan_roles(["a", "new"], profiles, task_type="architecture")
        self.assertIn("après exclusion de new", str(refused.exception))
        self.assertIn("read_workspace (untested)", str(refused.exception))
        self.assertEqual(plan_roles(["a", "b", "c"], profiles, task_type="architecture"),
                         plan_roles(["a", "b", "c"], four(), task_type="architecture"))

    def test_end_of_input_is_a_clear_refusal(self):
        def closed(prompt):
            raise EOFError
        with self.assertRaises(SelectionError):
            interactive_selection(shipped(), read=closed, write=lambda line: None)

    def test_non_interactive_never_waits_for_input(self):
        def forbidden(prompt):
            raise AssertionError("no input must be requested")
        with self.assertRaises(SelectionError) as raised:
            resolve_selection(None, shipped(), interactive=False, read=forbidden)
        self.assertIn("--models", str(raised.exception))
        self.assertEqual(
            resolve_selection("codex-default,claude-default", shipped(), interactive=False,
                              read=forbidden),
            ["codex-default", "claude-default"],
        )

    def test_the_cli_without_terminal_stops_at_once(self):
        # Vrai lancement : entrée fermée, aucun modèle ne doit être appelé.
        # Dossier runtime temporaire : la découverte hors ligne y écrit.
        with tempfile.TemporaryDirectory() as runtime:
            completed = subprocess.run(
                [sys.executable, str(ROOT / "potato.py"), "arena", "trois directions"],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60,
                cwd=ROOT, env={**os.environ, "POTATO_RUNTIME_ROOT": runtime},
            )
        self.assertEqual(completed.returncode, 2)
        self.assertIn("--models", completed.stderr)

    def test_profiles_lists_the_configured_profiles_without_calling_them(self):
        # Runtime vide et maîtrisé : les profils admis du vrai runtime n'y sont pas.
        with tempfile.TemporaryDirectory(prefix="potato-profiles-") as runtime:
            completed = subprocess.run(
                [sys.executable, str(ROOT / "potato.py"), "profiles", "--json"],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60,
                cwd=ROOT, env=dict(os.environ, POTATO_RUNTIME_ROOT=runtime),
            )
        listed = json.loads(completed.stdout)
        self.assertEqual({item["id"] for item in listed}, set(shipped()))
        for item in listed:
            self.assertEqual(item["qualified"], not item["unvalidated_capabilities"])


class ProbeTests(unittest.TestCase):
    """L'appel de vérification est celui du run ; un échec n'est jamais masqué."""

    def _probe(self, profile_id, stdout="", stderr="", code=0):
        seen = {}

        def execute(command, **options):
            seen.update(command=command, **options)
            return subprocess.CompletedProcess(command, code, stdout, stderr)

        profile = {**shipped()[profile_id], "id": profile_id}
        with fake_isolation():  # lancement isolé réel, trousseau factice
            # Dossier Codex jetable de la doublure, relevé pendant le contrôle.
            seen["codex_home"] = str(runner.potato_codex_home())
            seen["codex_login"] = runner.codex_login_command()
            return probe_profile(profile, execute=execute), seen, profile

    def test_codex_uses_the_run_command_and_the_isolated_home(self):
        # 9 déc. 2026 : le lecteur Codex part sous les permissions précises du run
        # isolé (`potato_sources`), plus sous `-s read-only` qui permettait toute lecture.
        configured = shipped()["codex-default"]["model"]  # gpt-6.1-sol depuis le 7 nov.
        result, seen, profile = self._probe("codex-default", "OK", f"model: {configured}\n")
        self.assertTrue(result.ok, result.detail)
        self.assertEqual(seen["env"]["CODEX_HOME"], seen["codex_home"])
        self.assertEqual(seen["command"][seen["command"].index("-m") + 1], configured)
        self.assertNotIn("read-only", seen["command"])
        self.assertIn('default_permissions="potato_sources"', seen["command"])
        self.assertEqual(seen["input"], "Reply with exactly: OK")
        self.assertEqual(result.observed_models, (configured,))

    def test_claude_is_called_with_its_pinned_model_and_never_waits_on_stdin(self):
        stdout = json.dumps({"type": "result", "is_error": False, "result": "OK",
                             "modelUsage": {"claude-opus-5-5": {}}})
        result, seen, _ = self._probe("claude-default", stdout)
        self.assertTrue(result.ok, result.detail)
        self.assertEqual(seen["command"][seen["command"].index("--model") + 1], "claude-opus-5-5")
        self.assertIs(seen["stdin"], subprocess.DEVNULL)

    def test_grok_display_name_matches_the_requested_identifier(self):
        stdout = json.dumps({"type": "system", "model": "Grok 4.6 High"}) + "\n" + json.dumps(
            {"type": "result", "result": "OK"})
        result, _, _ = self._probe("grok-default", stdout)
        self.assertTrue(result.ok, result.detail)
        self.assertEqual(result.observed_models, ("Grok 4.6 High",))

    def test_a_401_fails_with_the_reconnect_command_of_that_profile(self):
        result, seen, _ = self._probe("codex-default", "", CODEX_401, code=1)
        self.assertFalse(result.ok)
        self.assertIn("authentication", result.detail)
        self.assertEqual(result.reconnect, seen["codex_login"])
        self.assertNotIn("eyJ", result.detail)

    def test_a_missing_codex_home_asks_for_a_login(self):
        stderr = 'Error finding codex home: CODEX_HOME points to "/x/.codex-potato", but that path does not exist\n'
        result, seen, _ = self._probe("codex-default", "", stderr, code=1)
        self.assertFalse(result.ok)
        self.assertEqual(result.reconnect, seen["codex_login"])
        self.assertTrue(result.reconnect.startswith("mkdir -p"))

    def test_another_served_model_is_a_failure_not_a_substitution(self):
        stdout = json.dumps({"type": "result", "is_error": False, "result": "OK",
                             "modelUsage": {"claude-other-1": {}}})
        result, _, _ = self._probe("claude-default", stdout)
        self.assertFalse(result.ok)
        self.assertIn("différent", result.detail)

    def test_a_timeout_is_reported(self):
        def execute(command, **options):
            raise subprocess.TimeoutExpired(command, 1)
        profile = {**shipped()["grok-default"], "id": "grok-default"}
        with fake_isolation():
            result = probe_profile(profile, execute=execute, timeout=1)
        self.assertFalse(result.ok)
        self.assertEqual(result.reconnect, "cursor-agent login")

    def test_inside_the_codex_sandbox_nothing_is_called_and_no_login_is_proposed(self):
        def execute(command, **options):
            raise AssertionError("aucun CLI ne doit être lancé dans le bac à sable de Codex")
        profile = {**shipped()["claude-default"], "id": "claude-default"}
        with unittest.mock.patch.dict(os.environ, {"CODEX_SANDBOX": "seatbelt"}):
            result = probe_profile(profile, execute=execute)
        self.assertFalse(result.ok)
        self.assertIsNone(result.reconnect)
        self.assertIn("hors bac à sable", result.detail)

    def test_one_failed_profile_stops_before_the_arena(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("potato_cli", ROOT / "potato.py")
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        from model_selection import ProbeResult

        def probe(profile):
            ok = profile["id"] != "codex-default"
            return ProbeResult(
                profile["id"], profile["adapter"], profile["model"],
                (profile["model"],) if ok else (), ok,
                "réponse reçue" if ok else "échec authentication",
                None if ok else runner.codex_login_command(),
            )

        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            with self.assertRaises(SystemExit) as raised, tempfile.TemporaryDirectory() as runtime:
                cli._prepare_models(
                    "compare trois directions", "arena",
                    "claude-default,codex-default,grok-default", str(ROOT), runtime,
                    interactive=False, probe=probe,
                )
        self.assertEqual(raised.exception.code, 3)
        self.assertIn(runner.codex_login_command(), output.getvalue())
        self.assertIn("ARRÊT avant le parcours", errors.getvalue())
        self.assertIn("codex-default", errors.getvalue())


class RolePlanTests(unittest.TestCase):
    def _assert_sound(self, plan, selected):
        used = {*plan.candidates, plan.judge, plan.synthesizer, plan.verifier}
        self.assertEqual(used, set(selected))
        self.assertNotEqual(plan.verifier, plan.synthesizer)

    def test_three_shipped_profiles_get_an_independent_judge(self):
        selected = ["claude-default", "codex-default", "grok-default"]
        plan = plan_roles(selected, shipped(), task_type="architecture")
        self._assert_sound(plan, selected)
        self.assertEqual(len(plan.candidates), 2)
        self.assertTrue(plan.independent)
        self.assertNotIn(plan.judge, plan.candidates)
        verifier = shipped()[plan.verifier]
        self.assertEqual(verifier["capabilities"]["review"], "validated")

    def test_two_profiles_cannot_cross_certify_an_arena(self):
        selected = ["claude-default", "grok-default"]
        with self.assertRaisesRegex(SelectionError, "indépendante"):
            plan_roles(selected, shipped(), task_type="architecture")

    def test_four_profiles_give_three_candidates_and_an_outside_judge(self):
        plan = plan_roles(["a", "b", "c", "d"], four(), task_type="architecture")
        self._assert_sound(plan, ["a", "b", "c", "d"])
        self.assertEqual(len(plan.candidates), 3)
        self.assertTrue(plan.independent)

    def test_no_profile_is_a_judge_by_name(self):
        profiles = four()
        first = plan_roles(["a", "b", "c"], profiles, task_type="architecture")
        profiles["b"]["options"]["qualifications"].update(judge=1.0, architecture=0.1)
        profiles["b"]["capabilities"]["review"] = "validated"
        profiles["a"]["options"]["qualifications"].update(judge=0.1, architecture=1.0)
        second = plan_roles(["a", "b", "c"], profiles, task_type="architecture")
        self.assertNotEqual(first.judge, second.judge)
        self.assertEqual(second.judge, "b")

    def test_the_task_type_drives_who_proposes(self):
        profiles = four()
        profiles["c"]["options"]["qualifications"]["security"] = 1.0
        profiles["b"]["options"]["qualifications"]["security"] = 0.0
        plan = plan_roles(["a", "b", "c", "d"], profiles, task_type="security")
        self.assertIn("c", plan.candidates)

    def test_without_a_review_capable_profile_the_launch_is_refused(self):
        profiles = without_review()
        with self.assertRaises(SelectionError) as raised:
            plan_roles(["codex-default", "grok-default"], profiles, task_type="architecture")
        self.assertIn("la vérification exige", str(raised.exception))
        self.assertIn("review", str(raised.exception))
        self.assertIn("claude-default", str(raised.exception))

    def test_the_compiled_arena_follows_the_explicit_assignment(self):
        plan = multi_agent_tests.routing_plan("arena", topology="arena", fanout=3)
        plan["role_assignment"] = {
            "candidates": ["beta", "gamma"], "judge": "alpha",
            "synthesizer": "gamma", "verifier": "judge",
        }
        compiled = compile_multi_agent_tasks(
            "arena", request="compare trois directions", repository_path=str(ROOT),
            routing_plan=plan,
        )
        profiles = {task["id"]: task["profile"] for task in compiled.tasks}
        self.assertEqual(profiles["candidate-1"], "beta")
        self.assertEqual(profiles["candidate-2"], "gamma")
        self.assertNotIn("candidate-3", profiles)
        self.assertEqual(profiles["judge"], "alpha")
        self.assertEqual(profiles["synthesis"], "gamma")
        self.assertEqual(profiles["final-verification"], "judge")

    def test_the_assignment_survives_the_frozen_plan(self):
        raw = multi_agent_tests.routing_plan("arena", topology="arena", fanout=2)
        raw["role_assignment"] = {"candidates": ["alpha", "beta"], "judge": "alpha",
                                  "synthesizer": "beta", "verifier": "judge"}
        self.assertEqual(task_plan_from_dict(raw).as_dict()["role_assignment"],
                         raw["role_assignment"])


class OutcomeTests(unittest.TestCase):
    def test_a_missing_candidate_above_the_comparison_minimum_is_named_not_blocking(self):
        # Reprise : deux candidats comparés sur trois suffisent (minimum compilé : 2).
        helper = multi_agent_tests.MultiAgentIntelligenceTests()
        temporary, _, _, store, coordinator, compiled, _ = helper._run(
            "arena", "arena with three alternatives", topology="arena",
            fanout=3, backend=MultiAgentBackend(fail_candidates={3}),
        )
        with temporary, store:
            status = coordinator.start(compiled.program_spec)
        outcome = status.outcome
        self.assertEqual(outcome["execution"], "finished")
        self.assertEqual(outcome["verification"], "passed")
        self.assertEqual(outcome["result"], "approved")
        self.assertNotIn("candidates_missing", outcome["reasons"])
        self.assertEqual(outcome["candidates"]["completed"], 2)
        self.assertEqual([item["task"] for item in outcome["candidates"]["missing"]],
                         outcome["candidates"]["tolerated"])

    def test_a_missing_candidate_below_the_comparison_minimum_blocks_approval(self):
        helper = multi_agent_tests.MultiAgentIntelligenceTests()
        temporary, _, _, store, coordinator, compiled, _ = helper._run(
            "arena", "arena with two alternatives", topology="arena",
            fanout=2, backend=MultiAgentBackend(fail_candidates={2}),
        )
        with temporary, store:
            status = coordinator.start(compiled.program_spec)
        outcome = status.outcome
        self.assertEqual(outcome["result"], "not_approved")
        self.assertIn("candidates_missing", outcome["reasons"])
        self.assertEqual(outcome["candidates"]["tolerated"], [])

    def test_the_roles_of_a_completed_arena_are_reported(self):
        helper = multi_agent_tests.MultiAgentIntelligenceTests()
        temporary, _, _, store, coordinator, compiled, _ = helper._run(
            "arena", "arena with three alternatives", topology="arena",
            fanout=3, backend=MultiAgentBackend(fail_candidates={3}),
        )
        with temporary, store:
            status = coordinator.start(compiled.program_spec)
        outcome = status.outcome
        roles = {item["task"]: item for item in outcome["roles"]}
        self.assertEqual(roles["judge"]["role"], "arena_judge")
        self.assertIn("requested_model", roles["synthesis"])
        self.assertIn("observed_models", roles["final-verification"])


def setUpModule():
    # Le vrai cache Codex de Potato n'est jamais lu : la découverte hors ligne
    # voit ici un cache absent (chemin impossible à créer), sous-processus compris.
    from unittest import mock
    global _CODEX_CACHE_ISOLATION
    _CODEX_CACHE_ISOLATION = mock.patch.dict(
        "os.environ", {"POTATO_CODEX_MODELS_CACHE": "/dev/null.potato-tests-absent"})
    _CODEX_CACHE_ISOLATION.start()


def tearDownModule():
    _CODEX_CACHE_ISOLATION.stop()


if __name__ == "__main__":
    unittest.main()
