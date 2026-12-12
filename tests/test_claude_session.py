"""Relais de session vérifié avec des identifiants factices, sans appel IA."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from claude_session import isolated_session, SessionUnavailable


class ClaudeSessionTests(unittest.TestCase):
    def setUp(self):
        self.session = {"accessToken": "test-access-token", "refreshToken": "test-refresh-secret",
                        "expiresAt": 4102444800000}
        platform = patch("claude_session.sys.platform", "darwin")
        platform.start()
        self.addCleanup(platform.stop)

    def lookup(self):
        return patch("claude_session.subprocess.run", return_value=subprocess.CompletedProcess(
            [], 0, json.dumps({"claudeAiOauth": self.session}).encode(), b""))

    def test_only_access_token_is_delivered_through_inherited_pipe(self):
        env = {"USER": "local-test-account"}
        real_run = subprocess.run
        with self.lookup() as lookup:
            with isolated_session({"adapter": "claude"}, env, isolated=True) as (child_env, fds):
                self.assertEqual(env, {"USER": "local-test-account"})
                self.assertNotIn("test-access-token", repr(child_env))
                self.assertNotIn("test-refresh-secret", repr(child_env))
                # Ce processus Python lit le canal ; aucun fournisseur n'est lancé.
                result = real_run([sys.executable, "-c",
                    "import os; data=os.read(int(os.environ['CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR']),8192); "
                    "assert data == b'test-access-token'"],
                    env=child_env, pass_fds=fds, capture_output=True)
                self.assertEqual(result.returncode, 0)
                descriptor = fds[0]
            lookup.assert_called_once()
        with self.assertRaises(OSError):
            os.fstat(descriptor)

    def test_expired_or_invalid_session_is_refused_without_secret_in_error(self):
        for expiry in (0, "NaN", None):
            self.session["expiresAt"] = expiry
            with self.subTest(expiry=expiry), self.lookup():
                with self.assertRaises(SessionUnavailable) as caught:
                    with isolated_session({"adapter": "claude"}, {"USER": "test"}, isolated=True):
                        self.fail("Une session invalide ne doit pas être transmise")
                self.assertNotIn("test-access-token", str(caught.exception))

    def test_runner_delivers_session_without_recording_it(self):
        import runner
        from admission import AdmittedRunner
        with tempfile.TemporaryDirectory() as directory, self.lookup():
            root = Path(directory)
            profile = {"id": "local-test", "adapter": "claude", "model": "local-test", "family": "test",
                       "auth_ref": "test", "options": {}, "capabilities": {"read_workspace": "validated"}}
            # Exécutable local factice : vérifie le canal du vrai runner, sans modèle.
            command = [sys.executable, "-c",
                "import os; assert os.read(int(os.environ['CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR']),8192) "
                "== b'test-access-token'; print('local check passed')"]
            context = runner.ExecutionContext(root, frozenset({"read_workspace"}), root / "logs", isolated_sources=True)
            admitted = AdmittedRunner(root)
            with patch.object(runner, "_build_command", return_value=(command, {"USER": "test"}, False)), \
                 patch.object(runner, "_cli_version", return_value="local-test"), \
                 patch("source_confinement.confine_readonly", side_effect=lambda command, *args: command):
                handle = admitted.start(runner.RunnerInvocation(profile, "unused"), context)
                handle.process.wait(timeout=5)
                result = admitted.poll(handle)
            self.assertEqual(result.technical_status, "completed")
            self.assertEqual(result.final_output, "local check passed")
            for path in root.rglob("*"):
                if path.is_file():
                    self.assertNotIn(b"test-access-token", path.read_bytes())
                    self.assertNotIn(b"test-refresh-secret", path.read_bytes())

    def test_keychain_error_is_sanitized(self):
        with patch("claude_session.subprocess.run", side_effect=OSError("private-secret")):
            with self.assertRaises(SessionUnavailable) as caught:
                with isolated_session({"adapter": "claude"}, {"USER": "test"}, isolated=True):
                    self.fail("Le lancement doit être refusé")
        self.assertNotIn("private-secret", str(caught.exception))

    def test_descriptor_closes_if_launch_fails(self):
        with self.lookup():
            with self.assertRaises(RuntimeError):
                with isolated_session({"adapter": "claude"}, {"USER": "test"}, isolated=True) as (_, fds):
                    descriptor = fds[0]
                    raise RuntimeError("Erreur du lancement")
        with self.assertRaises(OSError):
            os.fstat(descriptor)

    def test_a_confined_cursor_reader_gets_its_session_and_a_short_disposable_home(self):
        # 27 oct. : sous le confinement, le client ne lisait pas le trousseau et ne
        # pouvait écrire ni ~/.cursor ni le repli /tmp/.cursor (chemin > 83 caractères).
        found = subprocess.CompletedProcess([], 0, stdout="cursor-witness\n", stderr="")
        with tempfile.TemporaryDirectory() as temporary, \
                patch("claude_session.subprocess.run", return_value=found) as lookup, \
                patch("claude_session.sys.platform", "darwin"):
            tmpdir = os.path.join(temporary, "x" * 90)
            with isolated_session({"adapter": "cursor"}, {"TMPDIR": tmpdir, "HOME": "/real"},
                                  isolated=True) as (env, fds):
                self.assertEqual(env["CURSOR_AUTH_TOKEN"], "cursor-witness")
                self.assertEqual(len(fds), 1)  # verrou de vie du lecteur, transmis au client
                self.assertLess(len(os.path.join(env["HOME"], ".cursor", "projects")), 83)
                self.assertEqual(os.path.realpath(env["HOME"]),
                                 os.path.realpath(os.path.join(tmpdir, "cursor-home")))
                os.unlink(env["HOME"])
            self.assertEqual(lookup.call_args.args[0][-3:], ["-s", "cursor-access-token", "-w"])

    def test_the_cursor_reader_session_reaches_its_tool_process_without_the_keychain(self):
        # Réel (2 nov.) : le CLI retire CURSOR_AUTH_TOKEN de ses processus enfants ; celui
        # des outils cherchait la session dans le trousseau refusé (NOT_LOGGED_IN, « Tool
        # failed »). Magasin fichier dans le HOME jetable, retiré à la fin du processus.
        from claude_session import finish_cursor_reader

        found = subprocess.CompletedProcess([], 0, stdout="cursor-witness\n", stderr="")
        with tempfile.TemporaryDirectory() as tmpdir, \
                patch("claude_session.subprocess.run", return_value=found), \
                patch("claude_session.sys.platform", "darwin"):
            tmpdir = os.path.join(tmpdir, "log", "environment", "tmp")
            os.makedirs(tmpdir)
            with isolated_session({"adapter": "cursor"}, {"TMPDIR": tmpdir, "HOME": "/real"},
                                  isolated=True) as (env, _):
                self.assertEqual(env["AGENT_CLI_CREDENTIAL_STORE"], "file")
                link = env["HOME"]
                # Réel (2 nov.) : sans ces règles, Grok lisait un témoin posé à côté de la
                # session ; avec elles, lecture, recherche et liste n'y trouvent rien.
                config = json.loads(Path(tmpdir, "cursor-home", ".cursor",
                                         "cli-config.json").read_text())
                deny = config["permissions"]["deny"]
                log_dir = os.path.realpath(os.path.dirname(os.path.dirname(tmpdir)))
                self.assertIn(f"Read({log_dir}/**)", deny)
                self.assertIn(f"Read({link}/**)", deny)
                self.assertEqual(config["permissions"]["allow"], [])
            # Le client y enregistre sa session pendant le run (simulé ici).
            stored = Path(tmpdir, "cursor-home", ".cursor", "auth.json")
            stored.parent.mkdir(parents=True, exist_ok=True)
            stored.write_text('{"accessToken": "cursor-witness"}')
            self.assertEqual(oct(os.stat(Path(tmpdir, "cursor-home")).st_mode & 0o777), "0o700")
            finish_cursor_reader(tmpdir)
            self.assertFalse(stored.exists())
            self.assertFalse(os.path.lexists(link))
            finish_cursor_reader(tmpdir)  # deux fois : sans effet, sans erreur

    def test_a_forgotten_session_is_swept_once_its_reader_is_dead_never_while_alive(self):
        # Revue de sécurité (2 nov.) : un arrêt non confirmé ou Potato tué laissaient
        # auth.json dans les journaux. Le verrou tenu par le lecteur dit s'il vit encore.
        import fcntl
        import uuid
        from claude_session import CURSOR_READER_LOCK, sweep_cursor_readers

        def reader(directory, *, alive, locked=True):
            home = Path(directory, uuid.uuid4().hex, "cursor-home")
            home.mkdir(parents=True, mode=0o700)
            (home / ".cursor").mkdir()
            (home / ".cursor" / "auth.json").write_text("{}")
            link = f"/private/tmp/potato-cursor-test{uuid.uuid4().hex[:12]}"
            os.symlink(home, link)
            self.addCleanup(lambda: os.path.lexists(link) and os.unlink(link))
            held = None
            if locked:
                held = os.open(home / CURSOR_READER_LOCK, os.O_RDONLY | os.O_CREAT, 0o600)
                if alive:
                    fcntl.flock(held, fcntl.LOCK_EX)
                    self.addCleanup(os.close, held)
                else:
                    os.close(held)
            return home / ".cursor" / "auth.json", link

        with tempfile.TemporaryDirectory() as directory:
            dead, dead_link = reader(directory, alive=False)
            live, live_link = reader(directory, alive=True)
            legacy, legacy_link = reader(directory, alive=False, locked=False)
            sweep_cursor_readers()
            self.assertFalse(dead.exists())
            self.assertFalse(os.path.lexists(dead_link))
            self.assertTrue(live.exists())          # lecteur vivant : intact
            self.assertTrue(os.path.lexists(live_link))
            self.assertTrue(legacy.exists())        # sans verrou : jamais touché
            self.assertTrue(os.path.lexists(legacy_link))

    def test_the_sweep_never_follows_a_planted_link_to_delete_another_file(self):
        # Revue de sécurité (2 nov.) : /private/tmp est partagé ; un `.cursor` planté en
        # lien vers un autre dossier ne doit jamais y faire supprimer une session.
        import uuid
        from claude_session import CURSOR_READER_LOCK, sweep_cursor_readers

        with tempfile.TemporaryDirectory() as directory:
            victim = Path(directory, "victim")
            victim.mkdir()
            (victim / "auth.json").write_text("{}")
            home = Path(directory, "planted", "cursor-home")
            home.mkdir(parents=True, mode=0o700)
            os.symlink(victim, home / ".cursor")
            os.close(os.open(home / CURSOR_READER_LOCK, os.O_RDONLY | os.O_CREAT, 0o600))
            link = f"/private/tmp/potato-cursor-test{uuid.uuid4().hex[:12]}"
            os.symlink(home, link)
            self.addCleanup(lambda: os.path.lexists(link) and os.unlink(link))
            sweep_cursor_readers()
            self.assertTrue((victim / "auth.json").exists())
            # Un HOME qui n'est pas privé (0755) est aussi ignoré.
            os.unlink(home / ".cursor")
            (home / ".cursor").mkdir()
            (home / ".cursor" / "auth.json").write_text("{}")
            os.chmod(home, 0o755)
            sweep_cursor_readers()
            self.assertTrue((home / ".cursor" / "auth.json").exists())

    def test_the_reader_confinement_still_refuses_the_keychain(self):
        from source_confinement import readonly_profile

        profile = readonly_profile("/tmp/w", "/tmp/s", keychain_tool=True)
        self.assertIn('(global-name "com.apple.securityd")', profile)
        self.assertIn('(global-name "com.apple.SecurityServer")', profile)
        self.assertIn("(deny file-read*)", profile)
        self.assertNotIn("Keychains", profile)

    def test_other_clients_and_unconfined_runs_do_not_read_keychain(self):
        with patch("claude_session.subprocess.run") as lookup:
            for adapter, isolated in (("codex", True), ("cursor", False), ("claude", False)):
                with isolated_session({"adapter": adapter}, {}, isolated=isolated) as (env, fds):
                    self.assertEqual((env, fds), ({}, ()))
            lookup.assert_not_called()


if __name__ == "__main__":
    unittest.main()
