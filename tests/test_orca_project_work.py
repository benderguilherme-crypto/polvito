"""ORCA pilote une session Potato réelle : écriture examinée, appliquée sur un « oui »
distinct, commit à part, et demande suivante dans la même conversation."""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import session_apply
import session_bridge
from chat_project import ProjectWork, WorkError, validate_project
from program import ProgramCoordinator

try:
    from tests.session_commit_fixtures import CommitFixture, git
except ImportError:
    from session_commit_fixtures import CommitFixture, git


class HeldWriteSessionTests(CommitFixture):
    """Vraie session, vrai run vérifié, vraie livraison : rien n'est écrit avant le « oui »."""

    def held_launcher(self):
        def launch(*, request, methodology, models, base_commit=None, **_extra):
            create = self.store.create_program_run

            def with_request(spec, *args, **kwargs):
                return create({**spec, "request": request}, *args, **kwargs)

            with mock.patch.object(self.store, "create_program_run", with_request):
                run_id = self.helper.make_run(None)
            self.runs.append(run_id)  # --hold-delivery : aucune livraison ici
        return launch

    def held_session(self, answers):
        session = self.session(answers)
        session.launcher = self.held_launcher()
        session.hold_delivery = True
        return session

    def in_process_apply(self):
        # `potato apply <run>` exécuté dans ce processus : même coordinateur, même contrôle.
        def child(runtime_root, arguments, _interrupt):
            self.assertEqual(arguments[0], "apply")
            result = ProgramCoordinator(self.store, runtime_root=self.root).deliver(arguments[1])
            if result["status"] not in {"applied", "already_applied"}:
                raise SystemExit(1)
            return 0
        return mock.patch.object(session_apply.bridge, "child", child)

    def files(self):
        # Changements depuis l'état de départ (le dépôt d'essai a ses propres non suivis).
        now = set(git(self.repo, "status", "--porcelain").splitlines())
        return "\n".join(sorted(now - self.baseline))

    def setUp(self):
        super().setUp()
        self.baseline = set(git(self.repo, "status", "--porcelain").splitlines())

    def test_review_then_apply_then_commit_then_followup_in_same_session(self):
        seen = {}

        def before_apply():
            seen["status"] = self.files()
            seen["pending"] = session.store.get(session.session.id).pending
            return "oui"

        session = self.held_session(["ajoute le parseur vérifié", "oui", before_apply, "oui"])
        with self.in_process_apply():
            session.loop()
        output = "\n".join(self.output)
        self.assertIn("rien n'est écrit dans le dépôt avant ton « oui » d'application", output)
        # Examen avant application : fichiers, tests, relecture, diff ; projet intact.
        self.assertIn("RÉSULTAT VÉRIFIÉ À EXAMINER", output)
        self.assertIn("Tests (recettes officielles du projet)", output)
        self.assertIn("Vérification indépendante", output)
        self.assertIn("diff --git", output)
        self.assertEqual(seen["status"], "")
        self.assertEqual(seen["pending"]["kind"], "confirm_apply")
        self.assertEqual(seen["pending"]["run_id"], self.runs[0])
        # « oui » d'application : livré, puis commit proposé et confirmé à part.
        self.assertIn("Appliqué au projet", output)
        self.assertEqual(self.files(), "")
        self.assertIn("ajoute le parseur vérifié", git(self.repo, "log", "-1", "--format=%B"))
        first = session.session.id
        # Demande suivante, même session : le run précédent sert de parent.
        self.output.clear()
        follow = self.held_session(["corrige maintenant le cas vide", "oui"])
        follow.loop()
        self.assertEqual(follow.session.id, first)
        launches = follow.store.runs(first)
        self.assertEqual(len(launches), 2)
        self.assertEqual(launches[-1].parent_run_id, self.runs[0])
        output = "\n".join(self.output)
        self.assertIn("suite du run " + self.runs[0][:8], output)  # historique repris
        self.assertIn(f"RÉSULTAT VÉRIFIÉ À EXAMINER (run {self.runs[1][:8]})", output)
        # Le run d'essai part de l'ancienne base : l'application est refusée, sans question.
        self.assertIn("Application impossible en l'état : human_required", output)
        self.assertIsNone(follow.store.get(first).pending)

    def test_refusal_leaves_the_project_untouched(self):
        session = self.held_session(["ajoute le parseur vérifié", "oui", "non"])
        session.loop()
        self.assertIn("rien n'est appliqué", "\n".join(self.output))
        self.assertEqual(self.files(), "")
        self.assertEqual(session.store.get(session.session.id).pending, None)

    def test_a_changed_result_is_never_applied_on_an_old_yes(self):
        def tamper():
            pending = session.store.get(session.session.id).pending
            session.store.set_pending(session.session.id,
                                      {**pending, "artifact_sha256": "0" * 64})
            return "oui"

        session = self.held_session(["ajoute le parseur vérifié", "oui", tamper])
        with mock.patch.object(session_apply.bridge, "child") as child:
            session.loop()
        child.assert_not_called()
        self.assertIn("a changé depuis ta décision", "\n".join(self.output))
        self.assertEqual(self.files(), "")


class HoldDeliveryEngineTests(unittest.TestCase):
    def test_held_run_is_checked_but_never_written(self):
        import potato

        coordinator = mock.Mock()
        coordinator.deliver.return_value = {"status": "ready"}
        status = mock.Mock(outcome={"result": "approved"}, run=mock.Mock(id="r1"))
        with mock.patch.object(potato, "_HOLD_DELIVERY", True):
            self.assertIs(potato._deliver_after_run(coordinator, status), status)
        coordinator.deliver.assert_called_once_with("r1", check_only=True)
        potato._exit_if_not_delivered(status)  # aucune issue enregistrée : pas d'échec

    def test_only_writer_launches_carry_the_hold(self):
        seen = []
        with mock.patch.object(session_bridge, "child",
                               lambda root, arguments, interrupt: seen.append(arguments)):
            for key in ("feature", "how"):
                session_bridge.launch(Path("/tmp/p"), Path("/tmp/r"), request="x",
                                      methodology=key, models="a,b", hold_delivery=True)
        self.assertIn("--hold-delivery", seen[0])
        self.assertNotIn("--hold-delivery", seen[1])

    def test_the_flag_is_refused_on_a_read_method(self):
        import potato

        with self.assertRaises(SystemExit):
            potato.run_named_methodology_command("how", ["question", "--hold-delivery"])


class FakeSession:
    """Session minimale : questions posées comme `PotatoSession` (`_asked`, pending)."""

    def __init__(self, workspace, runtime_root, *, out, read, pool_resolver):
        self.out, self.read = out, read
        self.database = Path(runtime_root) / "runtime.db"
        self.session = mock.Mock(id="s1")
        self.pending = None
        self._asked = ""
        self.store = mock.Mock()
        self.store.get.side_effect = lambda _id: mock.Mock(pending=self.pending)
        self.heard = []

    def ask(self, kind, question, **extra):
        self.pending, self._asked = {"kind": kind, **extra}, question
        self.out(question)

    def loop(self):
        self.out("Nouvelle session")
        while True:
            try:
                message = self.read(">")
            except EOFError:
                return
            self.heard.append(message)
            pending, self.pending = self.pending, None
            if pending is None:
                self.ask("confirm_action", "Je lance ? (oui/non)")
            elif pending["kind"] == "confirm_action" and message == "oui":
                session_bridge._RELAY("[potato] progression du run")
                self.data_out("diff --git a/x b/x")
                self.ask("confirm_apply", "J'applique ? (oui/non)", run_id="r1")
            else:
                self.out("fait : " + message)


class ProjectWorkTests(unittest.TestCase):
    def setUp(self):
        # Un projet ORCA vit dans le dossier personnel : celui, jetable, des tests
        # (tests/hermetic_runtime.py), jamais un dossier réel de l'utilisateur.
        self.tmp = tempfile.TemporaryDirectory(prefix="potato-work-", dir=Path.home())
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name) / "projet"
        self.project.mkdir()
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        self.sessions = []

        def factory(workspace, runtime_root, **hooks):
            session = FakeSession(workspace, runtime_root, **hooks)
            self.sessions.append(session)
            return session

        self.work = ProjectWork(Path(self.tmp.name) / "runtime", session_factory=factory,
                                reviewer=lambda database, run_id: {"run_id": run_id})
        self.addCleanup(self.work.close)

    def wait(self):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            view = self.work.snapshot()
            if not view["busy"]:
                return view
            time.sleep(0.02)
        self.fail("la session ne rend pas la main")

    def test_project_must_be_a_git_root_in_home(self):
        for value in ("", "relatif/projet", "/", str(Path.home()), str(self.project / "absent")):
            with self.subTest(value=value), self.assertRaises(WorkError):
                validate_project(value)
        (self.project / "sous").mkdir()
        with self.assertRaises(WorkError):
            validate_project(str(self.project / "sous"))
        with self.assertRaises(WorkError):
            validate_project(str(self.project), forbidden=(self.project / "journaux",))
        self.assertEqual(validate_project(str(self.project)), self.project.resolve())

    def test_decisions_are_explicit_bound_and_never_typed(self):
        self.work.open(str(self.project))
        self.wait()
        self.work.message("corrige le calcul")
        view = self.wait()
        pending = view["pending"]
        self.assertEqual(pending["kind"], "confirm_action")
        self.assertTrue(pending["launch"])
        with self.assertRaises(WorkError):
            self.work.message("oui")  # un « oui » tapé n'approuve rien
        with self.assertRaises(WorkError):
            self.work.answer(pending["token"], True)  # accords manquants
        with self.assertRaises(WorkError):
            self.work.answer("périmé", True, True, True)
        self.work.answer(pending["token"], True, True, True)
        view = self.wait()
        self.assertEqual(view["pending"]["kind"], "confirm_apply")
        self.assertEqual(view["pending"]["buttons"][0], "Appliquer au projet")
        self.assertFalse(view["pending"]["launch"])
        self.assertEqual(view["review"], {"run_id": "r1"})
        self.assertIn("[potato] progression du run", view["progress"])
        self.assertIn("diff --git", view["messages"][-1]["data"])
        self.work.answer(view["pending"]["token"], False)
        view = self.wait()
        self.assertEqual(self.sessions[0].heard, ["corrige le calcul", "oui", "non"])
        self.assertIsNone(view["pending"])

    def test_reopening_waits_for_idle_and_reuses_the_session_factory(self):
        self.work.open(str(self.project))
        self.wait()
        self.work.open(str(self.project))
        self.wait()
        self.assertEqual(len(self.sessions), 2)
        self.assertFalse(self.work.snapshot()["closed"])


class ProjectWorkHTTPTests(unittest.TestCase):
    def test_work_routes_are_private_and_listed(self):
        import http.client

        from chat_demo import DemoBackend, create_project
        from chat_engine import Conversation
        from chat_server import ChatServer

        with tempfile.TemporaryDirectory(prefix="potato-work-http-") as tmp:
            root = Path(tmp)
            chat = Conversation(create_project(root), root / "runtime", backend=DemoBackend(0))
            work = ProjectWork(root / "potato-runtime")
            server = ChatServer(chat, work=work)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                def request(path, data=None, cookie=None):
                    connection = http.client.HTTPConnection("127.0.0.1", server.server_port,
                                                            timeout=5)
                    headers = {"Origin": server.origin, "Content-Type": "application/json"}
                    if cookie:
                        headers["Cookie"] = cookie
                    connection.request("POST" if data is not None else "GET", path,
                                       json.dumps(data) if data is not None else None, headers)
                    response = connection.getresponse()
                    result = response.status, dict(response.getheaders()), response.read()
                    connection.close()
                    return result

                self.assertEqual(request("/api/work/open", {"path": tmp})[0], 401)
                _, headers, _ = request("/api/access", {"token": server.access_token})
                cookie = headers["Set-Cookie"].split(";", 1)[0]
                state = json.loads(request("/api/state", cookie=cookie)[2])
                self.assertIn("work", state["modes"])
                self.assertIsNone(state["work"]["workspace"])
                code, _, body = request("/api/work/message", {"text": "corrige"}, cookie)
                self.assertEqual(code, 409)  # aucun projet ouvert
                code, _, _ = request("/api/work/open", {"path": "/etc"}, cookie)
                self.assertEqual(code, 409)
                with mock.patch.object(work, "open", lambda path: work.snapshot()):
                    code, _, body = request("/api/work/open", {"path": tmp}, cookie)
                full = json.loads(body)
                self.assertEqual(code, 200)
                self.assertIn("models", full)  # état complet, pas la seule vue du travail
                self.assertIn("work", full)
            finally:
                server.shutdown()
                thread.join(3)
                server.server_close()


if __name__ == "__main__":
    unittest.main()
