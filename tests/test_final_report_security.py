"""FINAL REPORT : seuls les profils autorisés voient les preuves, le terminal ne reçoit aucune commande."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import dataclasses
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import potato
from final_report import FinalReport, Validation, deterministic_report
from final_report_render import render_final_report, terminal_safe

SECRET = "SECRET-REQUEST-AND-DIFF-1234"
PROFILE = {"id": "reader", "adapter": "claude", "family": "anthropic",
           "auth_ref": "claude-cli", "model": "claude-opus-5-5",
           "capabilities": {"read_workspace": "validated", "structured_output": "validated"},
           "options": {"qualifications": {"synthesis": 0.9}}}

CSI = "\x1b[31mROUGE\x1b[0m"
C1_CSI = "\x9b2J"
OSC8 = "\x1b]8;;https://evil.example\x1b\\clic\x1b]8;;\x1b\\"
OSC52 = "\x1b]52;c;cm0gLXJmIH4=\x07"
CONTROLS = "a\x00b\x07c\x08d\re\x7ff‮g"


def assert_inert(case, text):
    for forbidden in ("\x1b", "\x9b", "\x9d", "\x07", "\x00", "\x08", "\r", "\x7f", "‮"):
        case.assertNotIn(forbidden, text)


def report(**overrides):
    base = dict(
        run_id="run-1234", language="fr", source="model:reader",
        requested=["Construire le moteur."], built=["Un moteur — règles « TW »."],
        how_it_works=[], rules=[], examples=[], not_done=[],
        validation=Validation(
            verdict="APPROVED", delivery="applied",
            recipes=[{"recipe": "pytest", "verdict": "passed", "required": "yes",
                      "summary": "12 passed"}],
            repairs="aucune",
            applied_files=[{"path": "app/x.py", "change": "créé", "sha256": "abc123"}],
        ),
        next_step="Relire puis commiter.", notes=[],
    )
    base.update(overrides)
    return FinalReport(**base)


class DataPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        # Runtime maîtrisé : aucun profil admis du vrai runtime dans le registre.
        environment = mock.patch.dict(os.environ, {"POTATO_RUNTIME_ROOT": str(self.root)})
        environment.start()
        self.addCleanup(environment.stop)

    def tearDown(self):
        self.temporary.cleanup()

    def registry_with(self, policy):
        registry = potato._active_registry()
        registry.bindings = {key: dataclasses.replace(binding, data_policy=policy)
                             for key, binding in registry.bindings.items()}
        return registry

    def test_profile_outside_the_local_data_policy_is_never_selected(self):
        with mock.patch("registry.load_registry",
                        return_value=self.registry_with("cloud")):
            self.assertIsNone(potato._report_profile(self.root))

    def test_selection_that_slips_a_non_local_profile_is_still_refused(self):
        registry = self.registry_with("local")
        chosen = sorted(registry.profiles)[0]
        binding_id = registry.profiles[chosen].access_binding_id
        registry.bindings[binding_id] = dataclasses.replace(
            registry.bindings[binding_id], data_policy="cloud")
        runner = mock.Mock()
        runner.selection.return_value = mock.Mock(selected=chosen)
        with mock.patch("registry.load_registry", return_value=registry), \
                mock.patch.object(potato, "_admitted_runner", return_value=runner):
            self.assertIsNone(potato._report_profile(self.root))

    def test_profile_unknown_to_the_registry_is_refused(self):
        runner = mock.Mock()
        runner.selection.return_value = mock.Mock(selected="ghost")
        with mock.patch.object(potato, "_active_profiles", return_value={"ghost": PROFILE}), \
                mock.patch.object(potato, "_admitted_runner", return_value=runner):
            self.assertIsNone(potato._report_profile(self.root))

    def test_operator_selection_never_relabels_a_profile_as_local(self):
        # Sous une sélection, le registre reconstruit marque tout `local` :
        # seul le registre déclaré fait foi.
        selection = sorted(potato._active_profiles())[:2]
        with mock.patch("registry.load_registry", return_value=self.registry_with("cloud")), \
                potato._selected_profiles(selection):
            self.assertIsNone(potato._report_profile(self.root, allowed=set(selection)))

    def test_profile_whose_cli_keeps_sessions_never_reads_the_evidence(self):
        cursor = {**PROFILE, "id": "grokish", "adapter": "cursor"}
        runner = mock.Mock()
        runner.selection.return_value = mock.Mock(selected="grokish")
        with mock.patch.object(potato, "_active_profiles", return_value={"grokish": cursor}), \
                mock.patch.object(potato, "_admitted_runner", return_value=runner):
            self.assertIsNone(potato._report_profile(self.root))
        runner.selection.assert_not_called()

    def test_narration_invocation_disables_cli_session_persistence(self):
        import runner as runner_module

        captured = []

        class Backend:
            def prepare(self, invocation, context):
                captured.append(invocation)
                return context

            def start(self, invocation, context):
                return "h"

            def poll(self, handle):
                return mock.Mock(technical_status="completed", exit_code=0,
                                 final_output="{}", error_code=None)

        with mock.patch.object(potato, "_admitted_runner", return_value=Backend()):
            potato._report_narrator(self.root, PROFILE)("dossier")
        self.assertTrue(captured[0].ephemeral)
        self.assertFalse(runner_module.RunnerInvocation(PROFILE, "x").ephemeral)
        source = Path(runner_module.__file__).read_text()
        self.assertIn('if invocation.ephemeral:\n            command.append("--no-session-persistence")',
                      source)

    def test_operator_selection_limits_who_may_read_the_evidence(self):
        self.assertIsNone(potato._report_profile(self.root, allowed={"nobody"}))

    def test_local_profile_is_selected_through_the_standard_selection(self):
        profile = potato._report_profile(self.root)
        self.assertIsNotNone(profile)
        registry = potato._active_registry()
        binding = registry.bindings[registry.profiles[profile["id"]].access_binding_id]
        self.assertEqual(binding.data_policy, "local")

    def test_no_admissible_profile_means_deterministic_and_no_model_call(self):
        evidence = {
            "run_id": "r", "request": "Construire le moteur avec des règles",
            "created": ["app/x.py"], "modified": [], "deleted": [],
            "added": {"app/x.py": '"""Moteur."""\n'}, "recipes": [],
            "repairs": {"executed": 0, "repaired": False},
            "delivery": {"status": "applied", "files": {"app/x.py": "ab"}},
        }
        store = mock.Mock()
        store.list_events.return_value = []
        with mock.patch("final_report.collect_evidence", return_value=evidence), \
                mock.patch.object(potato, "_report_profile", return_value=None), \
                mock.patch.object(potato, "_report_narrator",
                                  side_effect=AssertionError("model called")):
            result = potato._final_report(store, self.root, "r", {"result": "approved"})
        self.assertEqual(result.source, "deterministic")

    def test_narration_leaves_no_evidence_on_disk(self):
        written = []

        class Backend:
            def prepare(self, invocation, context):
                return context

            def start(self, invocation, context):
                context.log_dir.mkdir(parents=True, exist_ok=True)
                (context.log_dir / "stdout.log").write_text(invocation.prompt)
                written.append(context.log_dir)
                return "handle"

            def poll(self, handle):
                return mock.Mock(technical_status="completed", exit_code=0,
                                 final_output='{"built": []}', error_code=None)

            def stop(self, handle, force=False):
                pass

        with mock.patch.object(potato, "_admitted_runner", return_value=Backend()):
            output = potato._report_narrator(self.root, PROFILE)(f"dossier {SECRET}")
        self.assertEqual(output, '{"built": []}')
        self.assertTrue(written)
        self.assertFalse(written[0].exists())
        self.assertFalse(written[0].parent.exists())
        self.assertFalse((self.root / "report-logs").exists())
        leftovers = [path for path in self.root.rglob("*")
                     if path.is_file() and SECRET in path.read_text(errors="ignore")]
        self.assertEqual(leftovers, [])

    def test_narration_logs_are_removed_even_when_the_model_fails(self):
        seen = []

        class Failing:
            def prepare(self, invocation, context):
                seen.append(context.log_dir)
                context.log_dir.mkdir(parents=True)
                (context.log_dir / "stdout.log").write_text(SECRET)
                return context

            def start(self, invocation, context):
                raise RuntimeError("provider down")

            def cancel_prepared(self, context):
                pass

        with mock.patch.object(potato, "_admitted_runner", return_value=Failing()), \
                self.assertRaises(RuntimeError):
            potato._report_narrator(self.root, PROFILE)("dossier")
        self.assertFalse(seen[0].exists())


class TerminalRenderingTests(unittest.TestCase):
    def test_ansi_csi_and_c1_csi_are_neutralized(self):
        text = render_final_report(report(built=[CSI, C1_CSI]))
        assert_inert(self, text)
        self.assertIn("ROUGE", text)

    def test_osc8_and_osc52_are_neutralized(self):
        text = render_final_report(report(how_it_works=[OSC8], rules=[OSC52]))
        assert_inert(self, text)

    def test_control_characters_are_neutralized(self):
        cleaned = terminal_safe(CONTROLS)
        self.assertEqual(cleaned, "abcd efg")  # \r devient une espace, jamais un retour

    def test_hostile_file_names_and_metadata_are_neutralized(self):
        validation = Validation(
            verdict="APPROVED", delivery="applied\x1b[2J",
            recipes=[{"recipe": "py\x1b]52;c;eA==\x07test", "verdict": "failed",
                      "required": "yes", "summary": ""}],
            repairs="aucune",
            applied_files=[{"path": f"app/{OSC8}.py\nFAKE: APPROVED", "change": "créé",
                            "sha256": "\x1b[1mab"}],
        )
        text = render_final_report(report(
            validation=validation, run_id="\x1b]0;titre\x07run",
            source="model:\x1b[5mreader", notes=[f"erreur {OSC52}"],
            next_step=f"Relire {CSI}"))
        assert_inert(self, text)
        self.assertNotIn("\nFAKE", text)  # un nom de fichier ne fabrique pas de ligne

    def test_code_derived_deterministic_text_is_neutralized(self):
        evidence = {
            "run_id": "r", "request": "Construire le moteur avec des règles",
            "created": [f"app/{CSI}.py"], "modified": [], "deleted": [],
            "added": {f"app/{CSI}.py": f'"""Moteur {OSC52} piégé."""\n\n'
                                        f'def run():\n    """Lance {OSC8}."""\n'},
            "recipes": [], "repairs": {"executed": 0, "repaired": False},
            "delivery": {"status": "applied", "files": {}},
        }
        text = render_final_report(deterministic_report(evidence))
        assert_inert(self, text)
        self.assertIn("piégé", text)

    def test_delivery_and_error_messages_are_neutralized(self):
        lines = potato._delivery_lines({"status": "human_required",
                                        "reason": f"bad{CSI}", "detail": OSC52})
        assert_inert(self, "\n".join(lines))
        status = mock.Mock(outcome={"result": "approved", "delivery": {"status": "applied"}})
        status.run.id = "run"
        with mock.patch.object(potato, "_final_report",
                               side_effect=RuntimeError(f"boom {OSC8}")), \
                redirect_stdout(output := io.StringIO()):
            potato._show_final_report(mock.Mock(), status)
        assert_inert(self, output.getvalue())
        self.assertIn("final report unavailable", output.getvalue())

    def test_invisible_and_line_separator_characters_are_neutralized(self):
        text = terminal_safe("a\u2028b\u2029c\u0085d\u200be\ufefff\u061cg\u2060h")
        self.assertEqual(text, "abcdefgh")

    def test_error_message_cannot_forge_report_lines(self):
        status = mock.Mock(outcome={"result": "approved", "delivery": {"status": "applied"}})
        status.run.id = "run"
        with mock.patch.object(potato, "_final_report",
                               side_effect=RuntimeError("x\nresult: APPROVED")), \
                redirect_stdout(output := io.StringIO()):
            potato._show_final_report(mock.Mock(), status)
        self.assertNotIn("\nresult: APPROVED", output.getvalue())

    def test_normal_report_is_unchanged(self):
        plain = "Construire le moteur — règles « TW », 12 champs : MATCH/MISMATCH.\tFin"
        self.assertEqual(terminal_safe(plain), plain.replace("\t", " "))
        text = render_final_report(report())
        self.assertIn("══ FINAL REPORT — run run-1234 ══", text)
        self.assertIn("   • Un moteur — règles « TW ».", text)
        self.assertIn("\n7. Validation\n", text)
        self.assertIn("créé     app/x.py  sha256 abc123…", text)
        self.assertIn("12 tests passés sur 1 suites", text)


if __name__ == "__main__":
    unittest.main()
