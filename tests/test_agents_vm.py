"""VM isolée potato-agents : préparation testée hors ligne.

Aucune VM réelle n'est créée, démarrée ni modifiée : un faux `limactl` simule les
instances (dont les VM existantes `other-vm` et `potato-verify`) et enregistre
chaque appel. `limactl validate` réel tourne seulement avec un LIMA_HOME jetable.
Les scripts de la VM (provision.sh, validate.sh) sont vérifiés statiquement ici ;
leur effet réel est prouvé par `agents_vm.py validate` dans la VM créée.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import base64
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import agents_vm as avm
import agents_vm_gate as gate

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "config" / "agents-vm"
OTHERS = {"other-vm": "Stopped", "potato-verify": "Stopped"}


class FakeLima:
    """Faux limactl : état des instances + journal de chaque argv."""

    def __init__(self, root: Path, *, validate_lines=None, fail_on=None, others=None):
        self.root, self.calls = root, []
        self.instances = {name: {"name": name, "status": status, "dir": str(root / name)}
                          for name, status in (others or OTHERS).items()}
        self.validate_lines = validate_lines or ["PASS no-host-mount", "PASS agent-sudo"]
        self.fail_on = fail_on

    def __call__(self, argv, input=None, **_):
        self.calls.append(list(argv))
        args = [a for a in argv[1:] if a != "--tty=false"]
        verb = args[0]
        out, rc = "", 0
        if self.fail_on and self.fail_on(args, input):
            return SimpleNamespace(returncode=1, stdout="", stderr="échec simulé")
        if verb == "--version":
            out = "limactl version 2.2.0"
        elif verb == "list":
            out = "\n".join(json.dumps(row) for row in self.instances.values())
        elif verb == "create":
            d = self.root / avm.NAME
            d.mkdir(parents=True, exist_ok=True)
            (d / "lima.yaml").write_text((CONFIG / "potato-agents.yaml").read_text())
            self.instances[avm.NAME] = {"name": avm.NAME, "status": "Stopped", "dir": str(d)}
        elif verb == "start":
            self.instances[args[1]]["status"] = "Running"
        elif verb == "stop":
            self.instances[args[1]]["status"] = "Stopped"
        elif verb == "delete":
            self.instances.pop(args[1])
        elif verb == "shell":
            script = input or ""
            if "ssh_host_ed25519_key.pub" in script:
                out = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeHostKey root@potato-agents\n"
            elif "Validation des protections" in script:
                out = "\n".join(self.validate_lines)
                rc = 1 if any(l.startswith("FAIL") for l in self.validate_lines) else 0
            else:
                out = "ok"
        return SimpleNamespace(returncode=rc, stdout=out, stderr="")

    def instance_names_used(self):
        names = set()
        for argv in self.calls:
            args = [a for a in argv[1:] if a != "--tty=false"]
            if args and args[0] in {"start", "stop", "shell", "delete"}:
                names.update(a for a in args[1:] if not a.startswith("-"))
                names &= {avm.NAME} | set(self.instances) | set(OTHERS)
        return names


def verb(argv):
    args = [a for a in argv[1:] if a != "--tty=false"]
    return args[0] if args else ""


def ssh_ok(argv, **_):
    # Le vrai sshd refuse -R et l'utilisateur admin ; le reste réussit.
    refused = "-R" in argv or "-l" in argv
    return SimpleNamespace(returncode=255 if refused else 0, stdout="", stderr="")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.out, self.approvals = [], []
        self.disk = mock.patch("agents_vm.shutil.disk_usage",
                               return_value=SimpleNamespace(free=40 * avm.GIB))
        self.disk.start()
        self.addCleanup(self.disk.stop)
        self.port = mock.patch("agents_vm.port_free", return_value=True)
        self.port.start()
        self.addCleanup(self.port.stop)
        self.env = mock.patch.dict(os.environ, {k: "" for k in gate.AGENT_ENV_MARKERS})
        self.env.start()
        self.addCleanup(self.env.stop)

    def ctx(self, fake, approve=True):
        def approver(text):
            self.approvals.append(text)
            return approve
        return avm.Context(lima=avm.Limactl(runner=fake), state=self.tmp / "state",
                           approver=approver, approver_label="test", lima_home=self.tmp,
                           cache_dir=self.tmp / "cache", out=self.out.append, ssh_runner=ssh_ok)


class LimactlGuardTest(Base):
    def test_only_potato_agents_can_be_targeted(self):
        lima = avm.Limactl(runner=FakeLima(self.tmp))
        for argv in (["start", "potato-verify"], ["stop", "other-vm"],
                     ["shell", "potato-verify", "true"], ["delete", "other-vm"],
                     ["shell", "--workdir=/", "other-vm", "sudo", "true"]):
            with self.assertRaises(avm.AgentsVMError, msg=argv):
                lima._call(argv)

    def test_dangerous_verbs_and_options_are_refused(self):
        lima = avm.Limactl(runner=FakeLima(self.tmp))
        for argv in (["prune"], ["factory-reset", avm.NAME], ["delete", "--force", avm.NAME],
                     ["delete", avm.NAME, "other-vm"], ["create", "x.yaml"],
                     ["create", "--name=potato-verify", "x.yaml"], ["rename", avm.NAME, "x"],
                     ["edit", avm.NAME], ["cache", "delete"], ["snapshot", "create", avm.NAME]):
            with self.assertRaises(avm.AgentsVMError, msg=argv):
                lima._call(argv)

    def test_allowed_calls_pass(self):
        fake = FakeLima(self.tmp)
        lima = avm.Limactl(runner=fake)
        lima.create(Path("t.yaml"))
        lima.start()
        lima.root("true")
        lima.stop()
        lima.delete()
        self.assertEqual([verb(c) for c in fake.calls], ["create", "start", "shell", "stop", "delete"])


class PreflightTest(Base):
    def test_insufficient_space_blocks_everything(self):
        self.disk.stop()
        with mock.patch("agents_vm.shutil.disk_usage",
                        return_value=SimpleNamespace(free=25 * avm.GIB)):
            fake = FakeLima(self.tmp)
            code = avm.cmd_up(self.ctx(fake))
        self.assertEqual(code, 1)
        verbs = {verb(c) for c in fake.calls}
        self.assertFalse(verbs & {"create", "start", "shell", "stop", "delete"})
        self.assertEqual(self.approvals, [])
        self.assertIn("NON espace disque suffisant", "\n".join(self.out))

    def test_required_space(self):
        report = avm.preflight(avm.Limactl(runner=FakeLima(self.tmp)), disk_path=self.tmp,
                               cache_dir=self.tmp / "nocache", state=self.tmp / "s")
        self.assertEqual(report.required_gib, avm.DISK_MAX_GIB + avm.RESERVE_GIB + avm.IMAGE_GIB)
        self.assertTrue(report.ok, report.render())

    def test_foreign_potato_agents_is_never_reused(self):
        fake = FakeLima(self.tmp, others={**OTHERS, avm.NAME: "Stopped"})
        self.assertEqual(avm.cmd_up(self.ctx(fake)), 1)
        self.assertFalse({verb(c) for c in fake.calls} & {"create", "start", "shell", "delete"})


class UpTest(Base):
    def test_up_creates_hardens_installs_validates_without_touching_others(self):
        fake = FakeLima(self.tmp)
        self.assertEqual(avm.cmd_up(self.ctx(fake)), 0, "\n".join(self.out))
        self.assertEqual(len(self.approvals), 1)  # un seul « oui » pour le plan
        self.assertIn("claude-code 2.1.310", self.approvals[0])
        self.assertIn("codex 0.164.0", self.approvals[0])
        self.assertEqual(fake.instance_names_used(), {avm.NAME})
        for name, status in OTHERS.items():
            self.assertEqual(fake.instances[name]["status"], status)
        scripts = [c for c in fake.calls if verb(c) == "shell"]
        self.assertGreaterEqual(len(scripts), 6)  # provision, clé, 2 zones, 2 capacités, validation
        config = (self.tmp / "state" / "ssh" / "config").read_text()
        for line in ("User agent", "ForwardAgent no", "IdentitiesOnly yes",
                     "IdentityAgent none", "StrictHostKeyChecking yes", "Port 60222"):
            self.assertIn(line, config)
        self.assertTrue(avm.is_ours(self.tmp / "state", fake.instances[avm.NAME]))
        self.assertIn("PRÊT", self.out[-1])

    def test_failure_stops_but_never_deletes(self):
        fake = FakeLima(self.tmp, fail_on=lambda args, stdin: args[0] == "shell"
                        and "curl -fsSL" in (stdin or ""))
        self.assertEqual(avm.cmd_up(self.ctx(fake)), 1)
        verbs = [verb(c) for c in fake.calls]
        self.assertNotIn("delete", verbs)
        self.assertEqual(fake.instances[avm.NAME]["status"], "Stopped")
        self.assertIn("recover", "\n".join(self.out))

    def test_failed_protection_means_not_ready(self):
        fake = FakeLima(self.tmp, validate_lines=["PASS a", "FAIL noexec:/tmp contournement réussi"])
        self.assertEqual(avm.cmd_up(self.ctx(fake)), 1)
        self.assertIn("FAIL noexec:/tmp contournement réussi", self.out)

    def test_refused_approval_creates_nothing(self):
        fake = FakeLima(self.tmp)
        self.assertEqual(avm.main(["up"], ctx=self.ctx(fake, approve=False)), 1)
        self.assertFalse({verb(c) for c in fake.calls} & {"create", "start", "shell"})

    def test_mac_checks_fail_if_remote_forward_allowed(self):
        fake = FakeLima(self.tmp)
        ctx = self.ctx(fake)
        ctx.ssh_runner = lambda argv, **_: SimpleNamespace(returncode=0)
        avm.ensure_ssh_key(ctx.state)
        checks = dict(avm.mac_side_checks(ctx))
        self.assertFalse(checks["ssh-no-remote-forward"])
        self.assertFalse(checks["ssh-agent-key-not-admin"])


class RecoverTest(Base):
    def _created(self):
        fake = FakeLima(self.tmp)
        avm.cmd_up(self.ctx(fake))
        self.out.clear(), self.approvals.clear(), fake.calls.clear()
        return fake

    def test_delete_needs_approval_and_only_targets_ours(self):
        fake = self._created()
        with self.assertRaises(gate.GateError):
            avm.cmd_recover(self.ctx(fake, approve=False), delete=True)
        self.assertNotIn("delete", [verb(c) for c in fake.calls])
        self.assertIn(avm.NAME, fake.instances)
        avm.cmd_recover(self.ctx(fake), delete=True)
        self.assertNotIn(avm.NAME, fake.instances)
        self.assertEqual(set(fake.instances), set(OTHERS))

    def test_marker_mismatch_refuses(self):
        fake = self._created()
        Path(fake.instances[avm.NAME]["dir"], "lima.yaml").write_text("autre VM\n")
        self.assertEqual(avm.cmd_recover(self.ctx(fake), delete=True), 1)
        self.assertNotIn("delete", [verb(c) for c in fake.calls])
        self.assertEqual(avm.main(["validate"], ctx=self.ctx(fake)), 1)


class GateTest(Base):
    def test_real_manifest_is_valid(self):
        manifest = gate.load_manifest()
        self.assertEqual(set(manifest["capabilities"]), {"claude-code", "codex"})

    def test_manifest_tampering_is_refused(self):
        good = json.loads((CONFIG / "capabilities.json").read_text())
        tampers = [
            lambda m: m["capabilities"]["codex"]["archives"][0].update(url="https://evil.example/c.tgz"),
            lambda m: m["capabilities"]["codex"]["archives"][0].update(sha512="00"),
            lambda m: m["capabilities"]["codex"]["archives"][0].update(into="../../etc"),
            lambda m: m["capabilities"]["claude-code"]["entries"]["claude"].update(path="/bin/sh"),
            lambda m: m["capabilities"].update({"x; rm": m["capabilities"]["codex"]}),
            lambda m: m["exec_zones"].update(cursor="/usr/local/bin"),
            lambda m: m["default_plan"]["capabilities"].append("docker"),
        ]
        for tamper in tampers:
            data = json.loads(json.dumps(good))
            tamper(data)
            self.assertTrue(gate.manifest_problems(data), tamper)

    def test_install_script_verifies_before_extracting(self):
        manifest = gate.load_manifest()
        script = gate.install_script("codex", manifest)
        for archive in manifest["capabilities"]["codex"]["archives"]:
            self.assertIn(archive["sha512"], script)
        self.assertLess(script.index("sha512sum -c"), script.index("tar -xzf"))
        self.assertIn("/opt/potato-tools/codex/0.164.0", script)
        self.assertEqual(subprocess.run(["bash", "-n"], input=script, text=True).returncode, 0)
        with self.assertRaises(gate.GateError):
            gate.install_script("docker", manifest)

    def test_exec_zones_are_restricted(self):
        for zone in ("/usr/local/bin", "/home/agent", "/home/agent/../x", "/work/../etc",
                     "/work/A", "/tmp/x", "/work/x y"):
            with self.assertRaises(gate.GateError, msg=zone):
                gate.exec_zone_script(zone)
        script = gate.exec_zone_script("/work/mon-projet")
        self.assertEqual(subprocess.run(["bash", "-n"], input=script, text=True).returncode, 0)

    def test_programs_cannot_approve(self):
        self.assertFalse(gate.TTYCodeApprover(str(self.tmp / "absent"))("x"))
        with self.assertRaises(gate.GateError):
            gate.approve("x", lambda _t: True, env={"CLAUDECODE": "1"})
        with self.assertRaises(gate.GateError):
            gate.approve("x", lambda _t: False, env={})
        gate.approve("x", lambda _t: True, env={})

    def test_default_approver_without_activated_gate_is_tty(self):
        approver, label = gate.default_approver(self.tmp / "no-gate")
        self.assertIsInstance(approver, gate.TTYCodeApprover)
        self.assertIn("non activée", label)


class StaticConfigTest(unittest.TestCase):
    def test_template_shares_nothing_and_leaks_nothing(self):
        text = (CONFIG / "potato-agents.yaml").read_text()
        for line in ("plain: true", "mounts: []", "forwardAgent: false", "forwardX11: false",
                     "loadDotSSHPubKeys: false", "propagateProxyEnv: false", "ignore: true",
                     "guestPortRange: [1, 65535]", "digest: \"sha512:", "localPort: 60222",
                     "disk: 20GiB"):
            self.assertIn(line, text)

    def test_vm_scripts_parse_and_contain_the_protections(self):
        for script in ("provision.sh", "validate.sh"):
            self.assertEqual(subprocess.run(["bash", "-n", str(CONFIG / script)]).returncode, 0)
        prov = (CONFIG / "provision.sh").read_text()
        for needle in ("/home /home none bind,nosuid,nodev,noexec", "/work /work none bind,nosuid,nodev,noexec",
                       "tmpfs /tmp tmpfs nosuid,nodev,noexec", "tmpfs /dev/shm tmpfs nosuid,nodev,noexec",
                       "/var/tmp /var/tmp none bind,nosuid,nodev,noexec", "vm.memfd_noexec = 2",
                       "user.max_user_namespaces = 0", "passwd -l", "AllowTcpForwarding local",
                       "AllowAgentForwarding no", "AuthorizedKeysFile /etc/ssh/potato-authorized/%u",
                       "DISABLE_AUTOUPDATER", "nft -c -f"):
            self.assertIn(needle, prov)
        # Les plages privées (dont le Mac) sont refusées AVANT toute autorisation de l'agent.
        self.assertLess(prov.index("ip daddr @private4 drop"), prov.index('meta skuid "$AGENT" tcp dport'))
        self.assertLess(prov.index("ip daddr $DNS"), prov.index("ip daddr @private4 drop"))
        # Zones d'exécution : jamais montées automatiquement (un lien posé par l'agent
        # serait suivi), jamais données à l'agent par chown, parent verrouillé.
        self.assertIn("bind,nosuid,nodev,noauto 0 0", prov)
        self.assertNotIn('install -d -m 0755 -o "$AGENT" -g "$AGENT" "$zone"', prov)
        self.assertNotIn("mount -a", prov.replace("« mount -a »", ""))
        for needle in ('[ -L "$zone" ]', 'chown root:root "$parent"', "findmnt -rn -o TARGET --mountpoint",
                       "*..*|*//*", "potato-agents-zones.service"):
            self.assertIn(needle, prov)
        zone = gate.exec_zone_script("/work/demo")
        self.assertIn("noauto", zone)
        self.assertIn("/etc/potato-agents/mount-zones.sh", zone)
        self.assertNotIn('"$ZONE"\n', zone.replace('echo "$ZONE"', ""))
        self.assertNotIn("-o agent", zone)
        val = (CONFIG / "validate.sh").read_text()
        for needle in ("refused agent-sudo", "noexec-ldso", "memfd-exec", "userns",
                       "writable-exec-dirs", "capability-ledger", "mac-unreachable",
                       "private-unreachable", "no-host-mount", "dpkg-binaries"):
            self.assertIn(needle, val)


@unittest.skipUnless(shutil.which("limactl"), "limactl absent")
class RealLimactlValidateTest(unittest.TestCase):
    def test_template_validates_without_touching_real_lima_home(self):
        real = Path.home() / ".lima"
        before = sorted(p.name for p in real.iterdir()) if real.exists() else []
        with tempfile.TemporaryDirectory() as home:
            env = {**os.environ, "LIMA_HOME": home}
            filled = subprocess.run(["limactl", "--tty=false", "validate", "--fill",
                                     str(CONFIG / "potato-agents.yaml")], env=env,
                                    capture_output=True, text=True, timeout=60)
        self.assertEqual(filled.returncode, 0, filled.stderr)
        for line in ("plain: true", "forwardAgent: false", "loadDotSSHPubKeys: false",
                     "propagateProxyEnv: false"):
            self.assertIn(line, filled.stdout)
        self.assertNotIn("location: \"~\"", filled.stdout)
        after = sorted(p.name for p in real.iterdir()) if real.exists() else []
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
