"""Confirmation du modèle servi sur le chemin dédié : lecture, provenance, secrets.

Les lignes reproduisent le format relevé sur Codex 0.160 avec un faux
fournisseur en loopback (`codex exec --json`, RUST_LOG restreint au client
HTTP). Aucun client ni fournisseur réel n'est appelé ici.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import functools
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import runner
import served_confirmation as sc
from bounded_output import read_bounded_stream
from model_probe import served_matches
from qualification_fixtures import HEADER_SECRET, diagnostic_line, json_events

URL = "https://api.openai.com/v1/responses"
MODEL = "gpt-7-sol"


def line(model=None, **options):
    headers = [("content-type", "text/event-stream"), ("set-cookie", f"s={HEADER_SECRET}")]
    return diagnostic_line(headers + ([("openai-model", model)] if model else []), **options)


class ReadConfirmationTests(unittest.TestCase):
    def read(self, stderr, **options):
        return sc.read_confirmation(stderr, **options)

    def test_every_inference_response_declares_the_same_model(self):
        got = self.read(line(MODEL) + line(MODEL))
        self.assertEqual((got.status, got.models, got.responses), ("complete", (MODEL,), 2))
        self.assertEqual(got.confirmed_models(), [MODEL])

    def test_contradictory_values_are_all_kept_for_refusal(self):
        got = self.read(line(MODEL) + line("gpt-7-sol-mini"))
        self.assertEqual(got.confirmed_models(), [MODEL, "gpt-7-sol-mini"])

    def test_absent_header_or_no_inference_response(self):
        self.assertEqual(self.read(line(MODEL) + line()).status, "absent")
        self.assertEqual(self.read("").status, "absent")
        other = line(MODEL, url="https://chatgpt.com/backend-api/plugins/list")
        self.assertEqual(self.read(other).status, "absent")
        failed = line(MODEL, status="500 Internal Server Error")
        self.assertEqual(self.read(failed).status, "absent")

    def test_only_the_expected_provider_counts(self):
        foreign = line(MODEL, url="http://127.0.0.1:9/v1/responses")
        self.assertEqual(self.read(foreign).status, "absent")
        self.assertEqual(self.read(foreign, inference_urls={"http://127.0.0.1:9/v1/responses"})
                         .status, "complete")

    def test_unreadable_values_or_truncated_output(self):
        escaped = line(MODEL).replace(f'"openai-model": "{MODEL}"',
                                      '"openai-model": "a\\"b"')
        for stderr in (escaped, line("evil\x1b]0;x"), line("x" * 200),
                       line(MODEL).replace(" version=HTTP/1.1", "")):
            with self.subTest(stderr=stderr[-60:]):
                self.assertEqual(self.read(stderr).status, "unreadable")
                self.assertEqual(self.read(stderr).confirmed_models(), [])
        self.assertEqual(self.read(line(MODEL), truncated=True).status, "unreadable")

    def test_any_foreign_stderr_line_makes_provenance_unproven(self):
        for noise in ("exec\n", "warning: something\n", " continuation\n",
                      "2026-10-08T14:00:00.123456Z  WARN codex_core::session: x\n",
                      "2026-10-08T14:00:00Z DEBUG codex_http_client::client: Request "
                      "completed method=POST\n"):
            with self.subTest(noise=noise):
                got = self.read(line(MODEL) + noise)
                self.assertEqual(got.status, "unproven")
                self.assertEqual(got.confirmed_models(), [])

    def test_reliable_declarations_are_kept_even_when_incomplete(self):
        """Régression D3 : un modèle incompatible reste visible pour être refusé."""
        got = self.read(line("gpt-7-sol-mini") + line())
        self.assertEqual((got.status, got.declared), ("absent", ("gpt-7-sol-mini",)))
        self.assertEqual(got.confirmed_models(), [])
        # Provenance indémontrable ou sortie tronquée : jamais une déclaration.
        self.assertEqual(self.read(line("gpt-7-sol-mini") + "exec\n").declared, ())
        self.assertEqual(self.read(line("gpt-7-sol-mini"), truncated=True).declared, ())

    def test_dated_variant_is_a_distinct_declared_value(self):
        """Régression D2 : deux valeurs distinctes restent deux valeurs ; la
        comparaison tolérante des profils existants est inchangée."""
        got = self.read(line(MODEL) + line(f"{MODEL}-2026-10-01"))
        self.assertEqual(got.declared, (MODEL, f"{MODEL}-2026-10-01"))
        self.assertTrue(served_matches(MODEL, f"{MODEL}-2026-10-01"))

    def test_evidence_keeps_only_source_status_and_count(self):
        self.assertEqual(self.read(line(MODEL)).as_evidence(), {
            "source": sc.SOURCE, "status": "complete", "responses": 1})


class SplitStreamsTests(unittest.TestCase):
    def test_forged_lines_on_stdout_never_count_and_nothing_raw_is_returned(self):
        forged = line(MODEL)
        stdout = json_events(f"OK\n{forged}", tool_output=forged)
        streams = sc.split_streams(stdout, line())
        self.assertEqual(streams.confirmation.status, "absent")
        self.assertEqual(streams.final_text, f"OK\n{forged}")
        self.assertEqual(streams.error_text, "")

    def test_errors_come_from_events_and_foreign_lines_never_from_logs(self):
        stdout = (json.dumps({"type": "error", "message": "401 Unauthorized"}) + "\n"
                  + json.dumps({"type": "turn.failed", "error": {"message": "login"}}) + "\n")
        streams = sc.split_streams(stdout, line(MODEL) + "ERROR: boom\n")
        self.assertEqual(streams.error_text, "401 Unauthorized\nlogin\nERROR: boom")
        self.assertNotIn(HEADER_SECRET, streams.error_text + streams.final_text)
        self.assertEqual(streams.confirmation.status, "unproven")


    def test_truncated_stderr_returns_no_fragment_only_stdout_errors(self):
        stdout = json.dumps({"type": "error", "message": "boom"}) + "\n"
        fragment = f'{HEADER_SECRET}", "openai-model": "{MODEL}"}} version=HTTP/1.1'
        streams = sc.split_streams(stdout, f"[OUTPUT TRUNCATED]\n{fragment}\nERROR: x\n",
                                   stderr_truncated=True)
        self.assertEqual(streams.error_text, "boom")
        self.assertEqual(streams.confirmation.status, "unreadable")


class RunnerPathTests(unittest.TestCase):
    """Commande, environnement et preuves du runner : chemin dédié seul concerné."""

    QUAL = {"id": "auto", "adapter": "codex", "auth_ref": runner.QUAL_AUTH_REF,
            "model": MODEL, "family": "openai"}

    def test_normalize_output_confirms_without_echo_and_redacts(self):
        result = runner.normalize_output(
            adapter="codex", auth_ref=runner.QUAL_AUTH_REF, exit_code=0,
            stdout=json_events("OK"), stderr=line(MODEL))
        self.assertEqual(result.final_output, "OK")
        self.assertEqual(result.metadata["provider_confirmed_models"], [MODEL])
        self.assertEqual(result.metadata["observed_models"], [MODEL])
        self.assertEqual(result.metadata["client_header_models"], [])
        self.assertEqual(result.metadata["served_confirmation"]["status"], "complete")
        self.assertNotIn(HEADER_SECRET, json.dumps(result.metadata))

    def test_capacity_error_is_not_mistaken_for_a_permission_refusal(self):
        # Sortie réelle (essai d'orchestration, 12 oct 2026) : la consigne recopiée sur
        # stderr contient des empreintes hexadécimales (« …4031… »), puis l'erreur.
        stderr = ("principle.exhaust-the-design-space@1 (8583310d7297b7823d75494faa57b0035"
                  "64d436807febecdecbd8321abe5cf6e a4031b) Never push outside the permission "
                  "supplied by Potato core.\nERROR: Selected model is at capacity. Please try "
                  "a different model.\n")
        result = runner.normalize_output(adapter="codex", auth_ref="codex-potato-home",
                                         exit_code=1, stdout="", stderr=stderr)
        self.assertEqual(result.error_code, "provider_unavailable")
        hashes_only = runner.normalize_output(adapter="codex", auth_ref="codex-potato-home",
                                              exit_code=1, stdout="", stderr="sha a4031b\n")
        self.assertEqual(hashes_only.error_code, "process_exit_1")
        refused = runner.normalize_output(adapter="codex", auth_ref="codex-potato-home",
                                          exit_code=1, stdout="", stderr="HTTP 403 refused\n")
        self.assertEqual(refused.error_code, "permission_denied")

    def test_contradiction_designates_no_served_model(self):
        result = runner.normalize_output(
            adapter="codex", auth_ref=runner.QUAL_AUTH_REF, exit_code=0,
            stdout=json_events("OK"), stderr=line(MODEL) + line("other"))
        self.assertEqual(result.metadata["observed_models"], [])
        self.assertEqual(result.metadata["provider_confirmed_models"], [MODEL, "other"])

    def test_existing_profiles_are_unchanged(self):
        text = "OpenAI Codex v0.160.0\n--------\nmodel: gpt-5.6-sol\n" + line("gpt-5.6-sol")
        result = runner.normalize_output(adapter="codex", auth_ref="codex-potato-home",
                                         exit_code=0, stdout="answer", stderr=text)
        self.assertEqual(result.final_output, "answer")
        self.assertEqual(result.metadata["provider_confirmed_models"], [])
        self.assertEqual(result.metadata["client_header_models"], ["gpt-5.6-sol"])
        self.assertNotIn("served_confirmation", result.metadata)

    def test_truncation_cutting_a_header_secret_keeps_no_fragment(self):
        """Régression D1 : stderr tronqué au milieu d'un en-tête, à chaque coupure
        possible ; rien de stderr n'est écrit, la confirmation reste indisponible."""
        raw = line(MODEL) * 3
        cut_inside_secret = 0
        for limit in range(len(raw) // 3 + 2, len(raw)):
            tail = raw[len(raw) - (limit - limit // 2):]
            first = tail.split("\n", 1)[0]
            cut_inside_secret += HEADER_SECRET not in first and any(
                HEADER_SECRET[i:] and first.startswith(HEADER_SECRET[i:])
                for i in range(1, len(HEADER_SECRET)))
            with self.subTest(limit=limit), tempfile.TemporaryDirectory() as directory:
                logs = Path(directory)
                out, err = tempfile.TemporaryFile(), tempfile.TemporaryFile()
                out.write(json_events("OK").encode())
                err.write(raw.encode())
                process = mock.Mock()
                process.poll.return_value = 0
                handle = runner.RunnerHandle(self.QUAL, process, logs / "stdout.log",
                                             logs / "stderr.log", out, err)
                bounded = functools.partial(read_bounded_stream, limit=limit)
                with mock.patch.object(runner, "read_bounded_stream", bounded), \
                        mock.patch.object(runner, "_cli_version", return_value="0.160.0"):
                    result = runner.poll(handle)
                self.assertEqual((logs / "stderr.log").read_text(), "")
                self.assertNotIn(HEADER_SECRET[-12:], json.dumps(result.metadata))
                self.assertEqual(result.metadata["served_confirmation"]["status"], "unreadable")
                self.assertEqual(result.metadata["provider_confirmed_models"], [])
                self.assertEqual(result.metadata["provider_declared_models"], [])
        self.assertGreater(cut_inside_secret, 0)  # la coupure tombe bien dans le secret

    def test_poll_keeps_no_raw_diagnostic_on_disk(self):
        with tempfile.TemporaryDirectory() as directory:
            logs = Path(directory)
            out, err = tempfile.TemporaryFile(), tempfile.TemporaryFile()
            out.write(json_events("OK").encode())
            err.write(line(MODEL).encode())
            process = mock.Mock()
            process.poll.return_value = 0
            handle = runner.RunnerHandle(self.QUAL, process, logs / "stdout.log",
                                         logs / "stderr.log", out, err)
            with mock.patch.object(runner, "_cli_version", return_value="0.160.0"):
                result = runner.poll(handle)
            stored = (logs / "stdout.log").read_text() + (logs / "stderr.log").read_text()
        self.assertEqual(result.final_output, "OK")
        self.assertEqual(result.metadata["provider_confirmed_models"], [MODEL])
        self.assertEqual(stored, "OK")
        self.assertNotIn(HEADER_SECRET, stored + json.dumps(result.metadata))


if __name__ == "__main__":
    unittest.main()


class QualRunProbeTests(unittest.TestCase):
    """Vérification de connexion avant un run, profil du chemin dédié : la
    déclaration du fournisseur est facultative, une contradiction refuse."""

    PROFILE = {"id": "auto-codex-qual-x", "adapter": "codex", "model": MODEL,
               "family": "openai", "auth_ref": runner.QUAL_AUTH_REF}

    def probe(self, stderr):
        import subprocess
        import model_probe

        done = subprocess.CompletedProcess([], 0, json_events("OK"), stderr)
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(runner, "potato_codex_qual_home",
                                  return_value=Path(directory)):
            return model_probe.probe_profile(self.PROFILE, execute=lambda *a, **k: done)

    def test_absent_declaration_passes_without_claiming_confirmation(self):
        result = self.probe(line())
        self.assertTrue(result.ok, result.detail)
        self.assertIn(f"modèle demandé : {MODEL} ; identité fournisseur non confirmée",
                      result.detail)
        self.assertEqual(result.observed_models, ())

    def test_confirmed_declaration_is_reported_as_such(self):
        result = self.probe(line(MODEL))
        self.assertTrue(result.ok)
        self.assertIn("identité fournisseur confirmée", result.detail)

    def test_contradiction_incompatibility_or_invalid_reading_refuses(self):
        for stderr, words in ((line(MODEL) + line("gpt-7-sol-2026-10-01"), "plusieurs"),
                              (line("gpt-7-sol-mini") + line(), "autre modèle"),
                              (line(MODEL) + "exec\n", "invalide")):
            with self.subTest(words=words):
                result = self.probe(stderr)
                self.assertFalse(result.ok)
                self.assertIn(words, result.detail)
