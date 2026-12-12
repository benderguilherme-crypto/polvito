"""Paquet de transmission livraison → relecture, et accès sans lien symbolique.

Hors ligne, sans modèle : vrais dépôts Git, événements construits comme ceux du store.
- `verify` refuse un paquet modifié, obsolète, d'un autre objectif, d'un autre commit,
  au patch divergent ou dont le producteur diffère de son enregistrement officiel ;
- `anchor_violation` refuse une relecture qui ne cite pas chaque bloc dans ses lignes ;
- l'instantané ne lit ni n'écrit jamais à travers un lien symbolique (reproduction du
  défaut de 4e9254c : écriture et chmod hors racine via un dossier lien suivi par Git).
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import hashlib
import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import delivery_handoff as handoff
import orchestration as orch
import orchestration_source as source


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True).stdout.strip()


def event(kind, payload):
    return SimpleNamespace(event_type=kind, payload=payload)


class Repos(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()

    def repo(self, name="project"):
        repo = self.root / name
        repo.mkdir()
        git(repo, "init", "-q")
        git(repo, "config", "user.name", "Test User")
        git(repo, "config", "user.email", "user@example.test")
        return repo


class VerifyTests(Repos):
    def setUp(self):
        super().setUp()
        self.clone = self.repo("snapshot")
        body = "".join(f"def f{index}():\n    return {index}\n\n\n" for index in range(40))
        (self.clone / "mod.py").write_text(body)
        git(self.clone, "add", "-A")
        git(self.clone, "commit", "-qm", "base")
        self.base = git(self.clone, "rev-parse", "HEAD")
        (self.clone / "mod.py").write_text(body.replace("return 3\n", "return 33\n"))
        git(self.clone, "commit", "-qam", "snapshot")
        self.commit = git(self.clone, "rev-parse", "HEAD")
        self.sha = hashlib.sha256((self.clone / "mod.py").read_bytes()).hexdigest()
        self.producer = {"objective": "1", "child_run_id": "child-1", "artifact_id": "art-1",
                         "artifact_sha256": "a" * 64, "delivery_status": "applied"}
        self.packet = handoff.build(self.clone, base=self.base, commit=self.commit,
                                    orchestration_run_id="orch-1", consumer_objective="2",
                                    producers=[self.producer], delivered={"mod.py": self.sha})
        self.delivery = {"artifact_id": "art-1", "artifact_sha256": "a" * 64,
                         "base_commit": self.base, "files": {"mod.py": self.sha}}

    def events(self, packet=None, objective="2"):
        packet = packet or self.packet
        return [event(orch.OUTCOME_EVENT, {"objective": "1", "status": "done",
                                           "child_run_id": "child-1",
                                           "files": {"mod.py": self.sha}}),
                event(source.SNAPSHOT_EVENT, {"objective": objective,
                                              "handoff_digest": packet["digest"]})]

    def verify(self, packet=None, *, events=None, expected=None, delivery=None):
        record = delivery or self.delivery
        handoff.verify(packet or self.packet, workspace=self.clone,
                       expected_base=expected or self.commit, orchestration_run_id="orch-1",
                       events=self.events(packet) if events is None else events,
                       child_events=lambda run_id: [event("delivery.applied", record)])

    def refused(self, words, **options):
        with self.assertRaises(handoff.HandoffRefused) as caught:
            self.verify(**options)
        self.assertIn(words, str(caught.exception))

    def resealed(self, **changes):
        packet = {**json.loads(json.dumps(self.packet)), **changes}
        packet["digest"] = handoff._digest(packet)
        return packet

    def test_packet_carries_the_exact_applied_change(self):
        self.verify()
        packet = self.packet
        self.assertIn("-    return 3\n+    return 33", packet["patch"])
        self.assertEqual(packet["files"], [{"path": "mod.py", "status": "M", "sha256": self.sha}])
        (hunk,) = packet["hunks"]
        self.assertEqual((hunk["id"], hunk["path"], hunk["context"]), ("H1", "mod.py",
                                                                        "def f2():"))
        self.assertEqual((packet["base_commit"], packet["snapshot_commit"]),
                         (self.base, self.commit))

    def test_modified_packet_is_refused(self):
        packet = json.loads(json.dumps(self.packet))
        packet["patch"] = packet["patch"].replace("33", "34")
        self.refused("paquet modifié", packet=packet, events=self.events())

    def test_divergent_patch_is_refused_even_when_resealed(self):
        packet = self.resealed(patch=self.packet["patch"].replace("33", "34"))
        self.refused("patch divergent", packet=packet)

    def test_obsolete_packet_is_refused(self):
        stale = self.resealed(producers=[{**self.producer, "artifact_id": "old"}])
        self.refused("provenance persistée", packet=stale, events=self.events(self.packet))

    def test_packet_of_another_objective_is_refused(self):
        self.refused("provenance persistée", events=self.events(objective="3"))

    def test_packet_of_another_orchestration_is_refused(self):
        self.refused("autre orchestration", packet=self.resealed(orchestration_run_id="x"))

    def test_wrong_commit_is_refused(self):
        self.refused("mauvais commit", expected=self.base)
        (self.clone / "mod.py").write_text("changed\n")
        git(self.clone, "commit", "-qam", "content changed")
        self.refused("mauvais commit", expected=git(self.clone, "rev-parse", "HEAD"))

    def test_producer_differing_from_its_official_record_is_refused(self):
        self.refused("enregistrement officiel",
                     delivery={**self.delivery, "artifact_sha256": "b" * 64})
        self.refused("enregistrement officiel", delivery={**self.delivery,
                                                          "files": {"mod.py": "c" * 64}})

    def test_snapshot_that_disagrees_with_the_delivery_cannot_be_packaged(self):
        with self.assertRaises(handoff.HandoffRefused):
            handoff.build(self.clone, base=self.base, commit=self.commit,
                          orchestration_run_id="orch-1", consumer_objective="2",
                          producers=[self.producer], delivered={"mod.py": "d" * 64})


class AnchorTests(unittest.TestCase):
    SPEC = {handoff.FIELD: {"hunks": [
        {"id": "H1", "path": "more_itertools/more.py", "new_start": 3099, "new_lines": 17},
        {"id": "H2", "path": "more_itertools/more.py", "new_start": 3131, "new_lines": 18}]}}

    def check(self, entries, role="reviewer"):
        return handoff.anchor_violation(self.SPEC, role, {"findings": [],
                                                          "patch_review": entries})

    def test_each_hunk_cited_inside_its_new_lines_is_anchored(self):
        self.assertIsNone(self.check([
            {"hunk": "H1", "assessment": "ok", "evidence": ["more_itertools/more.py:3105"]},
            {"hunk": "H2", "assessment": "ok", "evidence": ["b/more_itertools/more.py:3140-3141"]},
        ]))

    def test_analysis_of_unrelated_code_is_not_a_review_of_the_patch(self):
        # B1 réel : split_* (≈1621) et random_ordered_range (≈5610) au lieu de seekable.
        self.assertEqual(self.check([
            {"hunk": "H1", "assessment": "split guards", "evidence": ["more_itertools/more.py:1621"]},
            {"hunk": "H2", "assessment": "lcg", "evidence": ["more_itertools/more.py:5610"]},
        ]), "patch_review_not_anchored:H1,H2")

    def test_missing_hunk_wrong_file_or_shape_is_refused(self):
        self.assertEqual(self.check([{"hunk": "H1", "assessment": "ok",
                                      "evidence": ["more_itertools/more.py:3100"]}]),
                         "patch_review_not_anchored:H2")
        self.assertEqual(self.check([{"hunk": "H1", "assessment": "ok",
                                      "evidence": ["docs/versions.rst:3100"]}]),
                         "patch_review_not_anchored:H1,H2")
        self.assertEqual(self.check([{"hunk": "H9", "assessment": "x", "evidence": []}]),
                         "patch_review_entry_invalid")
        self.assertEqual(handoff.anchor_violation(self.SPEC, "reviewer", {"findings": []}),
                         "patch_review_missing")

    def test_only_reviewers_and_only_with_a_packet(self):
        self.assertIsNone(self.check([], role="review_reconciler"))
        self.assertIsNone(handoff.anchor_violation({}, "reviewer", {"findings": []}))
        self.assertEqual(handoff.output_contract({}, "reviewer", {"findings": "list"}),
                         {"findings": "list"})
        self.assertIn("patch_review", handoff.output_contract(self.SPEC, "reviewer", {}))


class SymlinkTests(Repos):
    """Aucune lecture ni écriture hors racine, aucun effet hors périmètre."""

    def setUp(self):
        super().setUp()
        self.outside = self.root / "outside"
        self.outside.mkdir()
        self.victim = self.outside / "evil.py"
        self.victim.write_text("VICTIM\n")
        os.chmod(self.victim, 0o600)
        os.utime(self.victim, (1_000_000_000, 1_000_000_000))
        self.project = self.repo()
        (self.project / "a.py").write_text("x\n")

    def state(self):
        info = self.victim.lstat()
        return self.victim.read_bytes(), stat.S_IMODE(info.st_mode), info.st_mtime, \
            sorted(path.name for path in self.outside.iterdir())

    def commit(self):
        git(self.project, "add", "-A")
        git(self.project, "commit", "-qm", "base")
        return git(self.project, "rev-parse", "HEAD")

    def attempt(self, path, data=b"VICTIM\n"):
        before = self.state()
        head = self.commit()
        with self.assertRaises(source.SourceRefused) as caught:
            source._create(self.project, head, {path: hashlib.sha256(data).hexdigest()},
                           self.root / "runtime", SimpleNamespace(id="r1"), {"id": "2"})
        self.assertEqual(self.state(), before)  # aucun effet hors racine
        snapshots = self.root / "runtime" / "orchestrations" / "r1" / "snapshots"
        self.assertEqual(list(snapshots.iterdir()), [])  # clone retiré
        return str(caught.exception)

    def test_absolute_link_directory_tracked_by_git_is_refused(self):
        (self.project / "lib").symlink_to(self.outside)
        self.assertIn("lien symbolique", self.attempt("lib/evil.py"))

    def test_relative_link_leaving_the_workspace_is_refused(self):
        (self.project / "lib").symlink_to(Path("..") / "outside")
        self.assertIn("lien symbolique", self.attempt("lib/evil.py"))

    def test_chained_links_are_refused(self):
        (self.project / "hop").symlink_to(self.outside)
        (self.project / "lib").symlink_to("hop")
        self.assertIn("lien symbolique", self.attempt("lib/evil.py"))

    def test_delivered_file_that_is_a_link_is_refused(self):
        (self.project / "evil.py").symlink_to(self.victim)
        self.assertIn("lien symbolique", self.attempt("evil.py"))

    def test_link_in_the_clone_head_is_never_written_through(self):
        # Le projet contient un vrai dossier ; le HEAD cloné porte un lien du même nom.
        (self.project / "lib").symlink_to(self.outside)
        head = self.commit()
        os.unlink(self.project / "lib")
        (self.project / "lib").mkdir()
        (self.project / "lib" / "evil.py").write_text("NEW\n")
        before = self.state()
        with self.assertRaises(source.SourceRefused) as caught:
            source._create(self.project, head,
                           {"lib/evil.py": hashlib.sha256(b"NEW\n").hexdigest()},
                           self.root / "runtime", SimpleNamespace(id="r1"), {"id": "2"})
        self.assertIn("lien symbolique", str(caught.exception))
        self.assertEqual(self.state(), before)

    def test_substitution_between_check_and_use_is_refused(self):
        (self.project / "lib").mkdir()
        (self.project / "lib" / "evil.py").write_text("VICTIM\n")
        head = self.commit()
        real = source._plain_path
        calls = []

        def swap(root, path):
            result = real(root, path)
            if root == self.project and not calls:
                calls.append(1)  # après le contrôle, avant l'ouverture : dossier → lien
                os.rename(self.project / "lib", self.root / "moved")
                (self.project / "lib").symlink_to(self.outside)
            return result

        opened = []
        real_open = os.open

        def watch(target, *arguments, **named):
            descriptor = real_open(target, *arguments, **named)
            if os.path.realpath(f"/dev/fd/{descriptor}").startswith(str(self.outside)):
                opened.append(target)
            return descriptor

        before = self.state()
        with mock.patch.object(source, "_plain_path", swap), \
                mock.patch.object(source.os, "open", watch), \
                self.assertRaises(source.SourceRefused):
            source._create(self.project, head,
                           {"lib/evil.py": hashlib.sha256(b"VICTIM\n").hexdigest()},
                           self.root / "runtime", SimpleNamespace(id="r1"), {"id": "2"})
        self.assertEqual(self.state(), before)
        self.assertEqual(opened, [])  # rien n'a même été ouvert hors racine

    def test_plain_delivery_still_snapshots(self):
        (self.project / "pkg").mkdir()
        (self.project / "pkg" / "mod.py").write_text("A = 1\n")
        head = self.commit()
        (self.project / "pkg" / "mod.py").write_text("A = 2\n")
        snapshot = source._create(self.project, head,
                                  {"pkg/mod.py": hashlib.sha256(b"A = 2\n").hexdigest()},
                                  self.root / "runtime", SimpleNamespace(id="r1"), {"id": "2"})
        self.assertEqual(git(Path(snapshot["workspace"]), "show",
                             f"{snapshot['commit']}:pkg/mod.py"), "A = 2")


if __name__ == "__main__":
    unittest.main()
