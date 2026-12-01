"""The daily backup service is idempotent: a rerun on the same day must keep
and verify the existing database copy, still create the missing asset archive
(the partially-completed-run scenario), and succeed as a whole — never destroy
an existing backup."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

SCRIPT = REPO / "deploy" / "randreport-backup.sh"
PASSPHRASE = "test-passphrase-not-a-secret"
EVENTS_BYTES = b"approved public photo: events basement (rerun fixture)"


class BackupRerunTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.backup_dir = self.root / "backups"
        self.backup_dir.mkdir()
        self.db = self.root / "randreport.sqlite"
        from randreport.store.migrations import apply_migrations
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        apply_migrations(conn)
        conn.commit()
        conn.close()
        self.assets = self.root / "operator-assets"
        self.assets.mkdir()
        (self.assets / "events-basement.jpg").write_bytes(EVENTS_BYTES)
        self.listing = self.root / "operator-assets.sha256"
        self.listing.write_text(
            f"{hashlib.sha256(EVENTS_BYTES).hexdigest()}  randreport/web/static/events-basement.jpg\n",
            encoding="utf-8",
        )
        env = dict(os.environ)
        env["RANREPORT_BACKUP_PASSPHRASE"] = PASSPHRASE
        env["RANREPORT_PYTHON"] = sys.executable
        env["RANREPORT_DB"] = str(self.db)
        env["RANREPORT_BACKUP_DIR"] = str(self.backup_dir)
        env["RANREPORT_OPERATOR_ASSETS"] = str(self.assets)
        env["RANREPORT_ASSET_LIST"] = str(self.listing)
        self.env = env

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_service(self) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["sh", str(SCRIPT)], capture_output=True, text=True, cwd=REPO, env=self.env,
        )

    def daily_files(self) -> tuple[Path, Path]:
        stamp = subprocess.run(["date", "-u", "+%Y-%m-%d"], capture_output=True, text=True).stdout.strip()
        return (
            self.backup_dir / f"randreport-{stamp}.sqlite.enc",
            self.backup_dir / f"operator-assets-{stamp}.tar.gz.enc",
        )

    def test_full_fresh_run_creates_both_archives(self) -> None:
        proc = self.run_service()
        self.assertEqual(0, proc.returncode, proc.stderr)
        db_enc, asset_enc = self.daily_files()
        self.assertTrue(db_enc.is_file(), "the daily database copy is missing")
        self.assertTrue(asset_enc.is_file(), "the daily asset archive is missing")

    def test_rerun_keeps_both_archives_and_still_succeeds(self) -> None:
        self.run_service()
        db_enc, asset_enc = self.daily_files()
        before = (db_enc.read_bytes(), asset_enc.read_bytes())
        proc = self.run_service()
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn("уже существует", proc.stdout)
        self.assertEqual(before, (db_enc.read_bytes(), asset_enc.read_bytes()),
                         "a rerun must not destroy or replace the existing backups")

    def test_partially_completed_run_creates_the_missing_asset_archive(self) -> None:
        self.run_service()
        db_enc, asset_enc = self.daily_files()
        asset_enc.unlink()  # previous run died before the asset step
        proc = self.run_service()
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertTrue(asset_enc.is_file(), "the rerun must create the missing asset archive")
        report = subprocess.run(
            [sys.executable, "-m", "randreport.ops.cli", "restore-assets",
             "--backup", str(asset_enc), "--into", str(self.root / "restored")],
            capture_output=True, text=True, cwd=REPO, env=self.env,
        )
        self.assertEqual(0, report.returncode, report.stderr)
        restored = (self.root / "restored" / "events-basement.jpg").read_bytes()
        self.assertEqual(EVENTS_BYTES, restored)
        self.assertEqual(hashlib.sha256(EVENTS_BYTES).hexdigest(), hashlib.sha256(restored).hexdigest())
        self.assertTrue(db_enc.is_file(), "the rerun must keep the existing database copy")

    def test_direct_cli_refuses_to_overwrite_an_asset_archive(self) -> None:
        _, asset_enc = self.daily_files()
        self.run_service()
        proc = subprocess.run(
            [sys.executable, "-m", "randreport.ops.cli", "backup-assets",
             "--dir", str(self.assets), "--list", str(self.listing), "--out", str(asset_enc)],
            capture_output=True, text=True, cwd=REPO, env=self.env,
        )
        self.assertEqual(2, proc.returncode)
        self.assertIn("refusing to overwrite", proc.stderr)


if __name__ == "__main__":
    unittest.main()
