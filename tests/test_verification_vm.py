"""Backend de vérification `vm-loopback` : un seul contrat, deux confinements.

Aucun modèle réel. La plomberie est testée avec un faux `limactl` ; les
garanties d'isolation sont testées dans la VM dédiée réelle quand elle tourne
(`potato-verify`), sinon ces tests sont sautés et le disent.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import textwrap
import unittest
from pathlib import Path
from unittest import mock

from admission import AdmittedRunner
from catalog import Catalog
from models import ArtifactKind, RunState, VerificationKind, VerificationVerdict
from playbooks import compile as compile_playbook
from program import ProgramCoordinator
from runner import RunnerResult
from store import SQLiteStore
import verification_vm as vm


ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable
SEATBELT_OK = {"id": "local", "expect": "success", "command": [PY, "-c", "print('mac ok')"]}
INSTANCE = "potato-verify"


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def vm_recipe(identifier, code, expect="success", **extra):
    return {"id": identifier, "expect": expect, "isolation": "vm-loopback",
            "command": ["python3", "-c", code], "vm_command": ["python3", "-c", code],
            **extra}


class LocalWriter:
    def describe(self, profile):
        return {"adapter": profile["adapter"], "cli_version": "local"}

    def start(self, invocation, context):
        (context.workspace / "app.py").write_text("VALUE = 3\n")
        return "writer"

    def poll(self, handle):
        return RunnerResult("completed", "patched", 0, None, None, {})

    def stop(self, handle, force=False):
        return RunnerResult("failed", None, -15, "stopped", None, {})


FAKE_LIMACTL = textwrap.dedent('''\
    #!/bin/sh
    # Faux limactl : n'exécute jamais la commande, rejoue un scénario.
    FAKE_LIMA_DIR=$(dirname "$0")
    . "$FAKE_LIMA_DIR/scenario.env"
    LOG="$FAKE_LIMA_DIR/calls.log"
    if [ "$1" = list ]; then
      case "$FAKE_STATUS" in
        absent) exit 1;;
        *) printf '{"name":"%s","status":"%s","config":{"mounts":%s}}\\n' "$3" "$FAKE_STATUS" "${FAKE_MOUNTS:-null}";;
      esac
      exit 0
    fi
    # shell --workdir / NAME -- sudo -n sh -c SCRIPT potato-verify-exec NONCE PATH LIMIT LAUNCHER -- cmd
    shift 5; shift 6
    NONCE=$1; RPATH=$2; shift 5
    mkdir -p "$FAKE_LIMA_DIR/copy" && tar -x -f - -C "$FAKE_LIMA_DIR/copy"
    printf 'nonce=%s path=%s cmd=%s\\n' "$NONCE" "$RPATH" "$*" >> "$LOG"
    if [ -n "${FAKE_INFRA:-}" ]; then
      printf 'POTATO_VM_ERROR:%s:%s\\n' "$NONCE" "$FAKE_INFRA" >&2; exit 125
    fi
    [ -n "${FAKE_SKIP_READY:-}" ] && exit 255
    # Diagnostics de copie émis par le script root avant la commande (vrai format).
    [ -n "${FAKE_SETUP:-}" ] && printf 'POTATO_VM_SETUP:%s:%s\\n' "$NONCE" "$FAKE_SETUP" >&2
    printf '%s\\n' "${FAKE_STDOUT:-vm out}"
    printf '%s\\n' "${FAKE_STDERR-vm err}" >&2
    printf 'POTATO_VM_STATUS:%s:%s:%s\\n' "$NONCE" "${FAKE_EXIT:-0}" "${FAKE_TIMED:-0}" >&2
    exit 0
''')


class ProgramFixture(unittest.TestCase):
    limactl = None

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.source = self.root / "source"
        self.source.mkdir()
        git(self.source, "init", "-q")
        git(self.source, "config", "user.name", "Test User")
        git(self.source, "config", "user.email", "user@example.test")
        (self.source / "app.py").write_text("VALUE = 1\n")
        git(self.source, "add", "app.py")
        git(self.source, "commit", "-q", "-m", "base")
        self.base = git(self.source, "rev-parse", "HEAD")
        self.operator = self.root / "operator"
        self.operator.mkdir()
        self.runtime = self.root / "runtime"
        self.runtime.mkdir()
        (self.runtime / "governor.json").write_text(json.dumps(
            {"run": {"invocations": 40, "concurrency": 4, "retries": 2}}))
        environment = mock.patch.dict(os.environ, {"POTATO_RUNTIME_ROOT": str(self.operator)})
        environment.start()
        self.addCleanup(environment.stop)

    def tearDown(self):
        self.temporary.cleanup()

    def configure(self, **extra):
        payload = {"version": vm.CONFIG_VERSION, "instance": INSTANCE, **extra}
        if self.limactl:
            payload.setdefault("limactl", self.limactl)
        (self.operator / vm.CONFIG_FILE).write_text(json.dumps(payload))

    def run_program(self, recipes):
        profile = {
            "id": "local-writer", "adapter": "codex", "model": "local", "family": "test",
            "auth_ref": "local", "options": {},
            "capabilities": {"read_workspace": "validated",
                             "write_isolated_workspace": "validated",
                             "execute_commands": "validated", "write_code": "validated"},
        }
        compiled = compile_playbook(
            "bug-fix-causal-diagnosis", catalog=Catalog(ROOT),
            request="Fix app.py", repository_path=str(self.source), base_commit=self.base,
            change_scope=["app.py"], profile_id="local-writer", recipes=list(recipes),
        )
        store = SQLiteStore(self.runtime / "store.db")
        self.addCleanup(store.close)
        status = ProgramCoordinator(
            store, runtime_root=self.runtime, profiles={profile["id"]: profile},
            runner_backend=AdmittedRunner(self.runtime, backend=LocalWriter()),
            catalog=Catalog(ROOT),
        ).start(compiled.program_spec)
        return status, store

    def rows(self, store, run_id, task="verify"):
        check = store.get_task_by_step(run_id, task)
        return {row.details.get("recipe_id"): row for row in store.list_verifications(run_id)
                if row.task_id == check.id and row.kind is VerificationKind.COMMAND}

    def evidence(self, store, row):
        proof = next(item for item in store.list_artifacts(row.run_id)
                     if item.kind is ArtifactKind.EVIDENCE
                     and item.metadata.get("verification_id") == row.id)
        return json.loads(Path(proof.location).read_text())["output"]


class ContractTests(unittest.TestCase):
    def test_isolation_values(self):
        self.assertEqual(vm.recipe_isolation({}), "seatbelt")
        self.assertEqual(vm.recipe_isolation({"isolation": "seatbelt"}), "seatbelt")
        self.assertEqual(vm.recipe_isolation({"isolation": "vm-loopback"}), "vm-loopback")
        for bad in ("docker", "none", "", 3):
            with self.subTest(bad=bad), self.assertRaises(vm.VMBackendError):
                vm.recipe_isolation({"isolation": bad})

    def test_vm_command_is_explicit(self):
        with self.assertRaises(vm.VMBackendError):
            vm.vm_recipe({"command": ["python3", "-V"]})
        self.assertEqual(vm.vm_recipe({"vm_command": ["python3", "-V"]}).runtime, "system")

    def test_config_is_strict(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaisesRegex(vm.VMBackendError, "not configured"):
                vm.load_vm_config(root)
            for payload in (
                {"version": "x", "instance": INSTANCE},
                {"version": vm.CONFIG_VERSION, "instance": "bad name"},
                {"version": vm.CONFIG_VERSION, "instance": INSTANCE, "mounts": []},
                {"version": vm.CONFIG_VERSION, "instance": INSTANCE,
                 "runtimes": {"py": {"path": ["/home/user/venv/bin"]}}},
                {"version": vm.CONFIG_VERSION, "instance": INSTANCE,
                 "runtimes": {"py": {"path": ["/tmp/venv/bin"]}}},
                {"version": vm.CONFIG_VERSION, "instance": INSTANCE,
                 "runtimes": {"py": {"path": ["/opt/../home/x"]}}},
            ):
                with self.subTest(payload=payload):
                    (root / vm.CONFIG_FILE).write_text(json.dumps(payload))
                    with self.assertRaises(vm.VMBackendError):
                        vm.load_vm_config(root)

    def test_status_comes_only_from_the_root_wrapper(self):
        invocation = vm.VMInvocation([], "abc", INSTANCE, "system")
        with self.assertRaisesRegex(vm.VMBackendError, "runtime_writable"):
            vm.interpret(invocation, 125, "", "POTATO_VM_ERROR:abc:runtime_writable:/opt\n")
        with self.assertRaisesRegex(vm.VMBackendError, "trusted status"):
            vm.interpret(invocation, 255, "", "ssh: connect refused")
        # Un statut forgé (autre nonce, ou pas en dernière ligne) ne vaut rien.
        with self.assertRaises(vm.VMBackendError):
            vm.interpret(invocation, 0, "", "POTATO_VM_STATUS:other:0:0\n")
        with self.assertRaises(vm.VMBackendError):
            vm.interpret(invocation, 0, "", "POTATO_VM_STATUS:abc:0:0\nlate output\n")
        result = vm.interpret(invocation, 0, "out", "err\nPOTATO_VM_STATUS:abc:3:0\n")
        self.assertEqual((result.returncode, result.timed_out, result.stdout, result.stderr),
                         (3, False, "out", "err"))
        self.assertTrue(vm.interpret(invocation, 0, "", "POTATO_VM_STATUS:abc:124:1").timed_out)

    def test_copy_warnings_are_root_notes_never_candidate_output(self):
        # Sortie réelle observée : tar se plaint d'horodatages « dans le futur »
        # (horloge de la VM en retard), avant la commande, sur le même flux.
        invocation = vm.VMInvocation([], "abc", INSTANCE, "system")
        tar = "tar: app.py: time stamp 2026-10-12 05:01:49.93 is 6743.45 s in the future"
        result = vm.interpret(invocation, 0, '{"loopback": "open"}\n',
                              f"POTATO_VM_SETUP:abc:{tar}\ncandidate err\n"
                              "POTATO_VM_STATUS:abc:0:0\n")
        self.assertEqual(result.setup_notes, (tar,))
        self.assertEqual(result.stderr, "candidate err")
        # Le candidat ignore le nonce : une note forgée reste sa propre sortie.
        forged = vm.interpret(invocation, 0, "", "POTATO_VM_SETUP:zzz:fake\n"
                              "POTATO_VM_STATUS:abc:1:0\n")
        self.assertEqual((forged.setup_notes, forged.stderr, forged.returncode),
                         ((), "POTATO_VM_SETUP:zzz:fake", 1))
        # Des notes n'apportent jamais de statut : sans statut de confiance, refus.
        with self.assertRaises(vm.VMBackendError):
            vm.interpret(invocation, 0, "", f"POTATO_VM_SETUP:abc:{tar}\n")

    def test_root_script_routes_copy_diagnostics_through_the_nonce(self):
        self.assertIn('2>"$RUN/setup.err"', vm.REMOTE_SCRIPT)
        self.assertIn("POTATO_VM_SETUP:$NONCE:", vm.REMOTE_SCRIPT)


class FakeLimaTests(ProgramFixture):
    def setUp(self):
        super().setUp()
        self.fake = self.root / "fake-lima"
        self.fake.mkdir()
        self.limactl = str(self.fake / "limactl")
        Path(self.limactl).write_text(FAKE_LIMACTL)
        os.chmod(self.limactl, 0o755)
        self.scenario()
        self.configure(runtimes={"py": {"path": ["/opt/runtime/bin"]}})

    def scenario(self, **values):
        # Le backend ne transmet à limactl qu'un environnement filtré : le
        # scénario du faux limactl passe donc par un fichier, pas par l'env.
        values = {"FAKE_STATUS": "Running", **values}
        (self.fake / "scenario.env").write_text("".join(
            f"{key}='{value}'\n" for key, value in values.items()))

    def calls(self):
        log = self.fake / "calls.log"
        return log.read_text().splitlines() if log.exists() else []

    def test_standard_recipe_stays_on_seatbelt(self):
        status, store = self.run_program([SEATBELT_OK])
        self.assertEqual(status.outcome["result"], "approved")
        self.assertEqual(self.calls(), [])
        row = self.rows(store, status.run.id)["local"]
        self.assertNotIn("isolation", row.details)

    def test_vm_recipe_runs_in_the_vm_backend_with_same_proof_shape(self):
        recipe = vm_recipe("loop", "print(1)", runtime_profile="py")
        self.scenario(FAKE_STDOUT="socket ok", FAKE_STDERR="warn")
        status, store = self.run_program([recipe])
        self.assertEqual(status.outcome["result"], "approved")
        (call,) = self.calls()
        self.assertIn("path=/opt/runtime/bin", call)
        self.assertIn("cmd=python3 -c print(1)", call)
        # Copie, pas montage : l'archive reçue contient le workspace candidat.
        self.assertEqual((self.fake / "copy" / "app.py").read_text(), "VALUE = 3\n")
        row = self.rows(store, status.run.id)["loop"]
        self.assertEqual(row.details["isolation"], "vm-loopback")
        self.assertEqual(row.details["vm_instance"], INSTANCE)
        self.assertEqual(row.details["command"], ["python3", "-c", "print(1)"])
        self.assertEqual(row.details["exit_code"], 0)
        self.assertEqual(self.evidence(store, row), "socket ok\nwarn")
        snapshot = next(item for item in store.list_artifacts(status.run.id)
                        if item.kind is ArtifactKind.SOURCE_SNAPSHOT
                        and item.metadata.get("role") != "base")
        self.assertEqual(row.details["artifact_id"], snapshot.id)
        self.assertEqual(row.details["artifact_sha256"], snapshot.metadata["sha256"])
        self.assertEqual(row.details["producer_attempt_id"], snapshot.attempt_id)

    def test_exit_code_and_streams_come_back_on_failure(self):
        self.scenario(FAKE_EXIT="3", FAKE_STDERR="E boom")
        status, store = self.run_program([vm_recipe("loop", "x")])
        row = self.rows(store, status.run.id)["loop"]
        self.assertIs(row.verdict, VerificationVerdict.FAILED)
        self.assertEqual(row.details["exit_code"], 3)
        self.assertEqual(row.details["reason"], "unexpected_exit_code")
        self.assertIn("E boom", self.evidence(store, row))
        self.assertNotEqual(status.outcome["result"], "approved")

    def test_copy_warnings_after_a_valid_result_keep_the_proof_readable(self):
        tar = "tar: app.py: time stamp 2026-10-12 05:01:49.93 is 6743.45 s in the future"
        self.scenario(FAKE_SETUP=tar, FAKE_STDOUT='{"loopback": "open"}', FAKE_STDERR="")
        status, store = self.run_program([vm_recipe("loop", "x")])
        row = self.rows(store, status.run.id)["loop"]
        self.assertIs(row.verdict, VerificationVerdict.PASSED)
        output = self.evidence(store, row)
        self.assertEqual(json.loads(output.splitlines()[-1]), {"loopback": "open"})
        self.assertNotIn("time stamp", output)
        self.assertEqual(row.details["vm_setup_notes"], [tar])
        # Provenance et identité d'exécution inchangées.
        self.assertEqual(row.details["isolation"], "vm-loopback")
        self.assertEqual(row.details["exit_code"], 0)
        self.assertEqual(status.outcome["result"], "approved")

    def test_copy_warnings_never_turn_a_failure_into_a_pass(self):
        self.scenario(FAKE_SETUP="tar: probe.py: time stamp OK is in the future",
                      FAKE_EXIT="1", FAKE_STDOUT="", FAKE_STDERR="E boom")
        status, store = self.run_program([vm_recipe("loop", "x")])
        row = self.rows(store, status.run.id)["loop"]
        self.assertIs(row.verdict, VerificationVerdict.FAILED)
        self.assertEqual(row.details["reason"], "unexpected_exit_code")
        self.assertNotEqual(status.outcome["result"], "approved")

    def test_text_only_present_in_copy_warnings_never_satisfies_the_recipe(self):
        self.scenario(FAKE_SETUP="tar: note mentions ALL-CHECKS-PASSED", FAKE_STDOUT="nothing",
                      FAKE_STDERR="")
        recipe = {**vm_recipe("loop", "x"), "required_output": "ALL-CHECKS-PASSED"}
        status, store = self.run_program([recipe])
        row = self.rows(store, status.run.id)["loop"]
        self.assertIs(row.verdict, VerificationVerdict.FAILED)
        self.assertEqual(row.details["reason"], "required_output_missing")

    def test_mixed_backends_approve_only_when_both_pass(self):
        status, _ = self.run_program([SEATBELT_OK, vm_recipe("loop", "x")])
        self.assertEqual(status.outcome["result"], "approved")

    def test_vm_failure_blocks_approval_even_when_seatbelt_passes(self):
        self.scenario(FAKE_EXIT="1")
        status, store = self.run_program([SEATBELT_OK, vm_recipe("loop", "x")])
        rows = self.rows(store, status.run.id)
        self.assertIs(rows["local"].verdict, VerificationVerdict.PASSED)
        self.assertIs(rows["loop"].verdict, VerificationVerdict.FAILED)
        self.assertNotEqual(status.outcome["result"], "approved")

    def test_seatbelt_failure_blocks_approval_even_when_vm_passes(self):
        failing = {"id": "local", "expect": "success", "command": [PY, "-c", "raise SystemExit(1)"]}
        status, _ = self.run_program([failing, vm_recipe("loop", "x")])
        self.assertNotEqual(status.outcome["result"], "approved")

    def assert_fail_closed(self, status, store, needle):
        row = self.rows(store, status.run.id)["loop"]
        self.assertIs(row.verdict, VerificationVerdict.INCONCLUSIVE)
        self.assertEqual(row.details["reason"], "environment_error")
        self.assertIn(needle, row.details["error"])
        self.assertNotEqual(status.outcome["result"], "approved")
        self.assertEqual(status.run.state, RunState.BLOCKED)
        # Jamais de repli : aucune tentative de réparation de code non plus.
        self.assertEqual(status.outcome["verification_repair"]["stop"]["reason"],
                         "human_required")

    def test_absent_vm_fails_closed(self):
        self.scenario(FAKE_STATUS="absent")
        status, store = self.run_program([vm_recipe("loop", "x")])
        self.assert_fail_closed(status, store, "is absent")
        self.assertEqual(self.calls(), [])

    def test_stopped_vm_fails_closed(self):
        self.scenario(FAKE_STATUS="Stopped")
        status, store = self.run_program([vm_recipe("loop", "x")])
        self.assert_fail_closed(status, store, "limactl start")

    def test_vm_with_host_mounts_is_refused(self):
        self.scenario(FAKE_MOUNTS='[{"location":"~"}]')
        status, store = self.run_program([vm_recipe("loop", "x")])
        self.assert_fail_closed(status, store, "host mounts")

    def test_missing_configuration_fails_closed(self):
        (self.operator / vm.CONFIG_FILE).unlink()
        status, store = self.run_program([vm_recipe("loop", "x")])
        self.assert_fail_closed(status, store, "not configured")

    def test_unapproved_runtime_fails_closed(self):
        status, store = self.run_program([vm_recipe("loop", "x", runtime_profile="ghost")])
        self.assert_fail_closed(status, store, "not approved")

    def test_unknown_backend_fails_closed(self):
        recipe = {**vm_recipe("loop", "x"), "isolation": "docker"}
        status, store = self.run_program([recipe])
        self.assert_fail_closed(status, store, "unknown verification isolation")

    def test_missing_vm_command_fails_closed(self):
        recipe = {"id": "loop", "expect": "success", "isolation": "vm-loopback",
                  "command": ["python3", "-V"]}
        status, store = self.run_program([recipe])
        self.assert_fail_closed(status, store, "vm_command")

    def test_remote_isolation_refusal_fails_closed(self):
        self.scenario(FAKE_INFRA="network_not_isolated")
        status, store = self.run_program([vm_recipe("loop", "x")])
        self.assert_fail_closed(status, store, "network_not_isolated")

    def test_copy_or_ssh_breakage_fails_closed(self):
        self.scenario(FAKE_SKIP_READY="1")
        status, store = self.run_program([vm_recipe("loop", "x")])
        self.assert_fail_closed(status, store, "trusted status")

    def test_vm_timeout_is_environment_never_a_verdict(self):
        self.scenario(FAKE_EXIT="124", FAKE_TIMED="1")
        status, store = self.run_program([vm_recipe("loop", "x", expect="failure")])
        self.assert_fail_closed(status, store, "timed out")

    def test_signal_kill_is_environment_never_a_verdict(self):
        self.scenario(FAKE_EXIT="137")
        status, store = self.run_program([vm_recipe("loop", "x", expect="failure")])
        self.assert_fail_closed(status, store, "killed by a signal")

    def test_unexecutable_vm_command_is_environment_even_when_failure_expected(self):
        self.scenario(FAKE_EXIT="127")
        status, store = self.run_program([vm_recipe("loop", "x", expect="failure")])
        self.assert_fail_closed(status, store, "not executable")


def _real_vm_running():
    limactl = shutil.which("limactl")
    if limactl is None or sys.platform != "darwin":
        return False
    try:
        listed = subprocess.run([limactl, "list", "--json", INSTANCE],
                                capture_output=True, text=True, timeout=20)
        return json.loads(listed.stdout.splitlines()[0]).get("status") == "Running"
    except Exception:  # noqa: BLE001
        return False


def _host_lan_ip():
    for interface in ("en0", "en1"):
        found = subprocess.run(["ipconfig", "getifaddr", interface],
                               capture_output=True, text=True).stdout.strip()
        if found:
            return found
    return None


PROBE = textwrap.dedent('''\
    import json, os, socket, subprocess, sys
    def attempt(f):
        try:
            f(); return "open"
        except Exception as e:
            return type(e).__name__
    def loop():
        s = socket.socket(); s.bind(("127.0.0.1", 0)); s.listen(1)
        c = socket.create_connection(("127.0.0.1", s.getsockname()[1]), 2)
        a, _ = s.accept(); c.sendall(b"x"); assert a.recv(1) == b"x"
    def loop6():
        s = socket.socket(socket.AF_INET6); s.bind(("::1", 0)); s.listen(1)
        socket.create_connection(("::1", s.getsockname()[1]), 2)
    def write_runtime():
        open(os.path.join(os.path.dirname(os.path.realpath(sys.executable)), "x"), "w")
    def vsock():
        socket.socket(40, socket.SOCK_STREAM)
    def sudo():
        r = subprocess.run(["sudo", "-n", "true"], capture_output=True)
        if r.returncode: raise PermissionError(r.stderr.decode()[:80])
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    def raw_vsock_upper_bits():
        # socket(AF_VSOCK | 1<<32) en appel système brut (aarch64 : 198).
        if libc.syscall(198, ctypes.c_long(0x100000028), 1, 0) < 0:
            raise OSError(ctypes.get_errno(), "refused")
    def io_uring():
        params = ctypes.create_string_buffer(120)
        if libc.syscall(425, 8, params) < 0:
            raise OSError(ctypes.get_errno(), "refused")
    def background():
        subprocess.Popen(["sh", "-c", "sleep 120"], start_new_session=True)
    background()
    lan = sys.argv[1]
    print(json.dumps({
        "loopback": attempt(loop), "loopback6": attempt(loop6),
        "localhost": attempt(lambda: socket.getaddrinfo("localhost", 80)),
        "internet_tcp": attempt(lambda: socket.create_connection(("1.1.1.1", 443), 3)),
        "internet_udp": attempt(lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(b"x", ("8.8.8.8", 53))),
        "dns": attempt(lambda: socket.getaddrinfo("pypi.org", 443)),
        "mac_gateway_postgres": attempt(lambda: socket.create_connection(("192.168.5.2", 5432), 3)),
        "mac_gateway_tunnel": attempt(lambda: socket.create_connection(("192.168.5.2", 3000), 3)),
        "mac_lan": attempt(lambda: socket.create_connection((lan, 22), 3)),
        "interfaces": sorted(os.listdir("/sys/class/net")),
        "users_tree": os.path.exists("/Users"),
        "host_fs": sorted({line.split()[2] for line in open("/proc/mounts")} & {"virtiofs", "9p", "fuse.sshfs", "nfs", "nfs4"}),
        "cwd": os.getcwd(), "uid": os.getuid(),
        "runtime_write": attempt(write_runtime),
        "app": open("app.py").read(),
        "vsock": attempt(vsock), "sudo": attempt(sudo),
        "vsock_raw": attempt(raw_vsock_upper_bits), "io_uring": attempt(io_uring),
        "home": sorted(os.listdir("/home")), "root_readable": attempt(lambda: os.listdir("/root")),
        "pids": sorted(int(p) for p in os.listdir("/proc") if p.isdigit()),
        "cmdlines": " ".join(open(f"/proc/{p}/cmdline", "rb").read().decode(errors="replace")
                             for p in os.listdir("/proc") if p.isdigit()),
    }))
''')


@unittest.skipUnless(_real_vm_running(), "VM potato-verify absente ou arrêtée : intégration non jouée")
class RealVMTests(ProgramFixture):
    def setUp(self):
        super().setUp()
        self.configure()

    def guest(self, *command):
        return subprocess.run(["limactl", "shell", "--workdir", "/", INSTANCE, "--", *command],
                              capture_output=True, text=True, timeout=120)

    def test_isolation_guarantees_inside_the_real_vm(self):
        lan = _host_lan_ip() or "192.168.1.1"
        (self.source / "probe.py").write_text(PROBE)
        git(self.source, "add", "probe.py")
        git(self.source, "commit", "-q", "-m", "probe")
        self.base = git(self.source, "rev-parse", "HEAD")
        recipe = {"id": "probe", "expect": "success", "isolation": "vm-loopback",
                  "command": ["python3", "probe.py", lan],
                  "vm_command": ["python3", "probe.py", lan]}
        status, store = self.run_program([recipe])
        row = self.rows(store, status.run.id)["probe"]
        self.assertIs(row.verdict, VerificationVerdict.PASSED, self.evidence(store, row))
        facts = json.loads(self.evidence(store, row).splitlines()[-1])
        self.assertEqual(facts["loopback"], "open")
        self.assertEqual(facts["loopback6"], "open")
        self.assertEqual(facts["localhost"], "open")
        for closed in ("internet_tcp", "internet_udp", "dns", "mac_gateway_postgres",
                       "mac_gateway_tunnel", "mac_lan"):
            self.assertNotEqual(facts[closed], "open", closed)
        # Le réseau normal de la VM n'est pas visible de la commande.
        self.assertEqual(facts["interfaces"], ["lo"])
        self.assertFalse(facts["users_tree"])
        self.assertEqual(facts["host_fs"], [])
        self.assertNotEqual(facts["uid"], 0)
        self.assertNotEqual(facts["runtime_write"], "open")
        # Pas de root récupérable, pas de vsock, pas de home réel, PID privés.
        self.assertNotEqual(facts["sudo"], "open")
        self.assertNotEqual(facts["vsock"], "open")
        self.assertNotEqual(facts["vsock_raw"], "open")
        self.assertNotEqual(facts["io_uring"], "open")
        self.assertEqual(facts["home"], [])
        self.assertNotEqual(facts["root_readable"], "open")
        self.assertLess(max(facts["pids"]), 100)
        self.assertNotIn("POTATO_VM", facts["cmdlines"])
        self.assertNotIn("potato-verify-exec", facts["cmdlines"])
        runner = self.guest("id", "-u", "potato-verify-runner").stdout.strip()
        self.assertEqual(str(facts["uid"]), runner)
        # Le processus lancé en arrière-plan n'a pas survécu à la vérification.
        alive = self.guest("pgrep", "-u", "potato-verify-runner")
        self.assertEqual(alive.stdout.strip(), "")
        # Workspace copié (le candidat y est), sous la racine éphémère de la VM.
        self.assertEqual(facts["app"], "VALUE = 3\n")
        self.assertTrue(facts["cwd"].startswith("/var/lib/potato-verify/runs/run."))
        # Rien n'est conservé d'une vérification à l'autre.
        left = self.guest("sudo", "-n", "find", "/var/lib/potato-verify/runs",
                          "-mindepth", "1", "-maxdepth", "1")
        self.assertEqual(left.stdout.strip(), "")
        # Le dépôt du Mac n'a pas reçu le candidat : copie, jamais montage.
        self.assertEqual((self.source / "app.py").read_text(), "VALUE = 1\n")

    def test_real_copy_warnings_arrive_as_root_notes_not_command_output(self):
        # Reproduit dans la vraie VM la sortie observée (tar : « time stamp … in the
        # future ») sans toucher à son horloge : les fichiers copiés sont datés du futur.
        workspace = self.root / "future"
        workspace.mkdir()
        (workspace / "probe.py").write_text("print('RESULT-LINE')\n")
        future = time.time() + 7200
        os.utime(workspace / "probe.py", (future, future))
        config = vm.load_vm_config(self.operator)
        invocation = vm.build_invocation(
            config, vm.ensure_instance_ready(config),
            vm.vm_recipe(vm_recipe("probe", "x", vm_command=["python3", "probe.py"])), 60)
        archive = self.root / "workspace.tar"
        vm.workspace_archive(workspace, archive)
        with archive.open("rb") as stdin:
            completed = subprocess.run(invocation.argv, stdin=stdin, capture_output=True,
                                       text=True, env=vm.host_environment(), timeout=180)
        result = vm.interpret(invocation, completed.returncode, completed.stdout,
                              completed.stderr)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "RESULT-LINE"))
        self.assertTrue(any("in the future" in note for note in result.setup_notes),
                        result.setup_notes)
        self.assertNotIn("in the future", result.stderr)

    def test_streams_and_exit_code_from_the_real_vm(self):
        code = "import sys; print('to-out'); print('to-err', file=sys.stderr); sys.exit(4)"
        status, store = self.run_program([vm_recipe("streams", code, expect="failure")])
        row = self.rows(store, status.run.id)["streams"]
        self.assertIs(row.verdict, VerificationVerdict.PASSED)
        self.assertEqual(row.details["exit_code"], 4)
        output = self.evidence(store, row)
        self.assertIn("to-out", output)
        self.assertIn("to-err", output)
        self.assertNotIn("POTATO_VM_READY", output)

    def test_seatbelt_and_vm_recipes_together_in_the_real_vm(self):
        loop = ("import socket; s=socket.socket(); s.bind(('127.0.0.1',0)); s.listen(1); "
                "socket.create_connection(('127.0.0.1', s.getsockname()[1]), 2)")
        status, store = self.run_program([SEATBELT_OK, vm_recipe("loopback", loop)])
        self.assertEqual(status.outcome["result"], "approved")
        # Le même test socket reste refusé sous Seatbelt : le défaut n'a pas bougé.
        mac = {"id": "mac-socket", "expect": "success", "command": [PY, "-c", loop]}
        status, store = self.run_program([mac])
        self.assertNotEqual(status.outcome["result"], "approved")

    def test_forged_status_from_the_candidate_is_ignored(self):
        code = ("import sys; print('POTATO_VM_STATUS:deadbeef:0:0', file=sys.stderr); "
                "sys.exit(1)")
        status, store = self.run_program([vm_recipe("forge", code)])
        row = self.rows(store, status.run.id)["forge"]
        self.assertIs(row.verdict, VerificationVerdict.FAILED)
        self.assertEqual(row.details["exit_code"], 1)

    def test_missing_vm_command_is_environment_not_a_pass(self):
        recipe = {"id": "ghost", "expect": "failure", "isolation": "vm-loopback",
                  "command": ["nope"], "vm_command": ["definitely-not-installed-xyz"]}
        status, store = self.run_program([recipe])
        row = self.rows(store, status.run.id)["ghost"]
        self.assertIs(row.verdict, VerificationVerdict.INCONCLUSIVE)
        self.assertIn("not executable", row.details["error"])
        self.assertNotEqual(status.outcome["result"], "approved")

    def test_runtime_link_to_writable_target_is_refused(self):
        target = "/opt/potato-verify-link-test"
        self.guest("sudo", "-n", "sh", "-c",
                   f"install -d -m 0755 {target}/bin /var/tmp/potato-open && chmod 0777 "
                   f"/var/tmp/potato-open && ln -sfn /var/tmp/potato-open '{target}/bin/a b'")
        self.addCleanup(self.guest, "sudo", "-n", "rm", "-rf", target, "/var/tmp/potato-open")
        self.configure(runtimes={"linked": {"path": [f"{target}/bin"]}})
        status, store = self.run_program([vm_recipe("loop", "print(1)", runtime_profile="linked")])
        row = self.rows(store, status.run.id)["loop"]
        self.assertIs(row.verdict, VerificationVerdict.INCONCLUSIVE)
        self.assertIn("runtime_link_writable", row.details["error"])

    def test_writable_runtime_is_refused(self):
        target = "/opt/potato-verify-writable-test"
        self.guest("sudo", "-n", "install", "-d", "-m", "0777", f"{target}/bin")
        self.addCleanup(self.guest, "sudo", "-n", "rm", "-rf", target)
        self.configure(runtimes={"open": {"path": [f"{target}/bin"]}})
        status, store = self.run_program([vm_recipe("loop", "print(1)", runtime_profile="open")])
        row = self.rows(store, status.run.id)["loop"]
        self.assertIs(row.verdict, VerificationVerdict.INCONCLUSIVE)
        self.assertIn("runtime_writable", row.details["error"])


if __name__ == "__main__":
    unittest.main()
