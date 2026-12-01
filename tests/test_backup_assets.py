"""Operator asset backups: the approved photos are restorable, encrypted, and
checksum-verified against deploy/operator-assets.sha256 — in an isolated contour."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from randreport.ops import backup as backup_module  # noqa: E402

PASSPHRASE = "test-passphrase-not-a-secret"
EVENTS_BYTES = b"approved public photo: events basement (fixture)"
BASEMENT_BYTES = b"approved public photo: home basement (fixture)"


def make_contour(root: Path) -> tuple[Path, Path, Path]:
    asset_dir = root / "operator-assets"
    asset_dir.mkdir()
    (asset_dir / "events-basement.jpg").write_bytes(EVENTS_BYTES)
    (asset_dir / "basement-photo.jpg").write_bytes(BASEMENT_BYTES)
    import hashlib
    listing = root / "operator-assets.sha256"
    listing.write_text(
        f"{hashlib.sha256(EVENTS_BYTES).hexdigest()}  randreport/web/static/events-basement.jpg\n"
        f"{hashlib.sha256(BASEMENT_BYTES).hexdigest()}  randreport/web/static/basement-photo.jpg\n",
        encoding="utf-8",
    )
    out_dir = root / "out"
    out_dir.mkdir()
    return asset_dir, listing, out_dir


class AssetBackupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.asset_dir, self.listing, self.out_dir = make_contour(self.root)
        self.out = self.out_dir / "operator-assets.tar.gz.enc"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def cli(self, *args: str) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env[backup_module.PASSPHRASE_ENV] = PASSPHRASE
        return subprocess.run(
            [sys.executable, "-m", "randreport.ops.cli", *args],
            capture_output=True, text=True, cwd=REPO, env=env,
        )

    def run_backup(self) -> dict:
        proc = self.cli(
            "backup-assets", "--dir", str(self.asset_dir),
            "--list", str(self.listing), "--out", str(self.out),
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        report = json.loads(proc.stdout)
        import hashlib
        self.assertEqual(
            {"basement-photo.jpg": hashlib.sha256(BASEMENT_BYTES).hexdigest(),
             "events-basement.jpg": hashlib.sha256(EVENTS_BYTES).hexdigest()},
            report["files"],
        )
        return report

    def test_backup_is_encrypted_and_round_trips_with_checksums(self) -> None:
        self.run_backup()
        raw = self.out.read_bytes()
        self.assertNotIn(EVENTS_BYTES, raw, "backup must not store plaintext asset bytes")
        into = self.root / "restored"
        proc = self.cli("restore-assets", "--backup", str(self.out), "--into", str(into))
        self.assertEqual(0, proc.returncode, proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(
            {"basement-photo.jpg": __import__("hashlib").sha256(BASEMENT_BYTES).hexdigest(),
             "events-basement.jpg": __import__("hashlib").sha256(EVENTS_BYTES).hexdigest()},
            report["files"],
        )
        self.assertEqual(EVENTS_BYTES, (into / "events-basement.jpg").read_bytes())
        self.assertEqual(BASEMENT_BYTES, (into / "basement-photo.jpg").read_bytes())

    def test_directory_that_disagrees_with_the_release_checksums_is_refused(self) -> None:
        (self.asset_dir / "events-basement.jpg").write_bytes(b"tampered")
        proc = self.cli(
            "backup-assets", "--dir", str(self.asset_dir),
            "--list", str(self.listing), "--out", str(self.out),
        )
        self.assertEqual(2, proc.returncode)
        self.assertIn("mismatched", proc.stderr)
        self.assertFalse(self.out.exists())

    def test_wrong_passphrase_cannot_restore(self) -> None:
        self.run_backup()
        env = dict(os.environ)
        env[backup_module.PASSPHRASE_ENV] = "wrong-passphrase"
        proc = subprocess.run(
            [sys.executable, "-m", "randreport.ops.cli", "restore-assets",
             "--backup", str(self.out), "--into", str(self.root / "no")],
            capture_output=True, text=True, cwd=REPO, env=env,
        )
        self.assertNotEqual(0, proc.returncode)
        self.assertFalse((self.root / "no").exists())


if __name__ == "__main__":
    unittest.main()
