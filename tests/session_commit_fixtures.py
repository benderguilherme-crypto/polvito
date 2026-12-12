"""Fixtures du commit de livraison : vrais dépôt, runtime, runs et boucle de session.

Aucun modèle n'est appelé. Le lanceur de la session fabrique un vrai run
d'écriture vérifié (artefact figé, preuve de commande) puis l'applique avec le
vrai coordinateur : création, modification, suppression et fichier exécutable.
La configuration Git globale et système de l'opérateur n'est jamais lue.
"""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from program import ProgramCoordinator
from session import PotatoSession

try:
    import tests.test_verified_delivery as delivered
except ImportError:
    import test_verified_delivery as delivered

VERIFICATION = {"version": "potato-verification-1", "recipes": [
    {"id": "unittest", "command": ["python3", "-m", "unittest"], "expect": "success",
     "required": True}]}
DELIVERED = {"app/tw/one.py": ("A", "100644"), "app/existing.py": ("M", "100644"),
             "app/obsolete.py": ("D", None), "bin/run.sh": ("A", "100755")}


def git(repo, *args, check=True, env=None):
    return subprocess.run(["git", "-C", str(repo), *args], check=check, capture_output=True,
                          text=True, env=env).stdout.strip()


class CommitFixture(unittest.TestCase):
    def setUp(self):
        self.isolated = tempfile.TemporaryDirectory(prefix="potato-commit-env-")
        self.addCleanup(self.isolated.cleanup)
        empty = Path(self.isolated.name) / "gitconfig"
        empty.write_text("")
        environment = mock.patch.dict(os.environ, {
            "GIT_CONFIG_GLOBAL": str(empty), "GIT_CONFIG_NOSYSTEM": "1",
            "HOME": self.isolated.name})
        environment.start()
        self.addCleanup(environment.stop)
        self.helper = delivered.VerifiedDeliveryTests(
            "test_check_only_writes_nothing_and_records_nothing")
        self.helper.setUp()
        self.addCleanup(self.helper.tearDown)
        self.repo, self.root, self.store = self.helper.repo, self.helper.root, self.helper.store
        (self.repo / ".potato").mkdir()
        (self.repo / ".potato" / "verification.json").write_text(json.dumps(VERIFICATION))
        git(self.repo, "add", ".potato/verification.json")
        git(self.repo, "commit", "-qm", "declare verification")
        self.helper.base = git(self.repo, "rev-parse", "HEAD")
        self.output, self.answers, self.runs = [], [], []

    # --- session réelle --------------------------------------------------------

    def launcher(self, edits=None):
        def launch(*, request, methodology, models, base_commit=None):
            create = self.store.create_program_run

            def with_request(spec, *args, **kwargs):
                # Le run porte la demande composée par la session, comme un vrai lancement.
                return create({**spec, "request": request}, *args, **kwargs)

            with mock.patch.object(self.store, "create_program_run", with_request):
                run_id = self.helper.make_run(edits)
            ProgramCoordinator(self.store, runtime_root=self.root).deliver(run_id)
            self.runs.append(run_id)
        return launch

    def session(self, answers=(), edits=None):
        """Boucle réelle : chaque réponse est soit un texte, soit (action, texte)."""

        queue = list(answers)

        def read(_prompt):
            if not queue:
                raise EOFError
            item = queue.pop(0)
            if callable(item):
                return item()
            return item

        session = PotatoSession(
            self.repo, self.root, out=self.output.append, read=read,
            launcher=self.launcher(edits), control=lambda command, run_id: None,
            narrator_factory=lambda pool: None,
            pool_resolver=lambda: (["claude-default", "codex-default"], "test"),
            model_notices=lambda root: [], auto_qualification=lambda root: [],
            auto_announcements=lambda root: [])
        self.addCleanup(session.store.close)
        return session

    def talk(self, *answers, edits=None):
        session = self.session(answers, edits)
        session.loop()
        return session, "\n".join(self.output)

    def delivered_session(self, *after):
        """Run livré dans la session ; la proposition automatique attend sa réponse."""

        return self.talk("ajoute le parseur vérifié", "oui", *after)

    # --- lecture de l'état Git ---------------------------------------------------

    def head(self):
        return git(self.repo, "rev-parse", "HEAD")

    def index(self):
        return git(self.repo, "ls-files", "-s")

    def changes(self, commit="HEAD"):
        raw = git(self.repo, "diff-tree", "-r", "--no-renames", f"{commit}^", commit)
        found = {}
        for line in raw.splitlines():
            meta, path = line.split("\t", 1)
            _, mode, _, _, status = meta.split()
            found[path] = (status, None if status == "D" else mode)
        return found

    def commit_count(self):
        return int(git(self.repo, "rev-list", "--count", "HEAD"))

    def hook(self, name, body, directory=None):
        target = Path(directory or (self.repo / ".git" / "hooks")) / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("#!/bin/sh\n" + body)
        target.chmod(0o755)
        return target
