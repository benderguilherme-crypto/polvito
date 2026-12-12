"""Resynchronisation de vendor/pstack : révision exacte, exclusions, adaptations."""

from __future__ import annotations

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import hashlib
import importlib.util
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("sync_vendor_pstack",
                                              ROOT / "scripts" / "sync_vendor_pstack.py")
sync = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sync)


def _git(path: Path, *arguments: str) -> str:
    return subprocess.run(["git", "-C", str(path), *arguments], check=True,
                          capture_output=True, text=True).stdout.strip()


class SyncVendorPstackTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp(prefix="sync-pstack-"))
        self.source = self.directory / "source"
        self.source.mkdir()
        _git(self.source, "init", "-q")
        (self.source / "skills" / "a").mkdir(parents=True)
        (self.source / "skills" / "a" / "SKILL.md").write_text("v1\n")
        (self.source / "MIRROR.md").write_text("maintenance\n")
        (self.source / "run.sh").write_text("#!/bin/sh\n")
        (self.source / "run.sh").chmod(0o755)
        _git(self.source, "add", "-A")
        _git(self.source, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "one")
        self.sha = _git(self.source, "rev-parse", "HEAD")
        self.vendor = self.directory / "vendor" / "pstack"
        self.vendor.mkdir(parents=True)
        (self.vendor / "local.md").write_text("adaptation\n")
        self.patches = [mock.patch.object(sync, "VENDOR", self.vendor),
                        mock.patch.object(sync, "MANIFEST", self.directory / "vendor" / "m.json")]
        for patch in self.patches:
            patch.start()

    def tearDown(self):
        for patch in self.patches:
            patch.stop()

    def test_exact_revision_without_excluded_files(self):
        files = sync.pinned_tree(self.source, self.sha)
        self.assertEqual(set(files), {"skills/a/SKILL.md", "run.sh"})
        with self.assertRaises(sync.SyncError):
            sync.pinned_tree(self.source, self.sha[:12])

    def test_declared_adaptation_kept_and_tampered_one_refused(self):
        digest = hashlib.sha256(b"adaptation\n").hexdigest()
        files = sync.plan(sync.pinned_tree(self.source, self.sha), {"local.md": digest})
        self.assertEqual(files["local.md"], b"adaptation\n")
        sync.write(files)
        self.assertEqual((self.vendor / "local.md").read_text(), "adaptation\n")
        self.assertTrue((self.vendor / "run.sh").stat().st_mode & 0o111)
        (self.vendor / "local.md").write_text("changé\n")
        with self.assertRaises(sync.SyncError):
            sync.plan(sync.pinned_tree(self.source, self.sha), {"local.md": digest})

    def test_undeclared_local_file_is_replaced(self):
        sync.write(sync.plan(sync.pinned_tree(self.source, self.sha), {}))
        self.assertFalse((self.vendor / "local.md").exists())

    def test_repository_vendor_matches_its_manifest(self):
        manifest = json.loads((ROOT / "vendor" / "pstack-sync.json").read_text())
        self.assertEqual(manifest["revision"], sync.PINNED_SHA)
        vendor = ROOT / "vendor" / "pstack"
        actual = {str(path.relative_to(vendor)): hashlib.sha256(path.read_bytes()).hexdigest()
                  for path in vendor.rglob("*") if path.is_file()}
        self.assertEqual(actual, manifest["files"])


if __name__ == "__main__":
    unittest.main()
