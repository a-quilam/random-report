"""Operator assets (photos outside Git) survive the deploy slot — regression.

The deploy script must: (1) never delete the operator assets listed in
``deploy/operator-assets.sha256`` (rsync excludes them like ``.venv``), (2)
reinstall a missing asset from the closed copy directory, (3) fail a release —
with automatic rollback — when a mandatory asset is missing or altered and no
clean copy exists, (4) verify presence and sha256 of the assets in ``verify``.

The whole contour is isolated: a throwaway git source, throwaway target, asset
directory, lock, state and backup dirs, ``RANREPORT_DEPLOY_PRIV=skip`` (no
privileges), no systemd units, no smoke endpoints.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DEPLOY = REPO / "deploy" / "randreport-deploy.sh"

FAKE_EVENTS = b"approved-public-photo: events basement (fixture bytes)"
FAKE_BASEMENT = b"approved-public-photo: home basement (fixture bytes)"
ASSET_LIST = (
    "# регрессионные фикстуры, не реальные фото\n"
    f"{__import__('hashlib').sha256(FAKE_EVENTS).hexdigest()}  randreport/web/static/events-basement.jpg\n"
    f"{__import__('hashlib').sha256(FAKE_BASEMENT).hexdigest()}  randreport/web/static/basement-photo.jpg\n"
)


def sh(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, env=env)


class DeployAssetsContour:
    """One isolated contour: source repo, target, assets, backups, state."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.source = root / "source"
        self.target = root / "target"
        self.assets = root / "assets"
        self.release = root / "release"
        self.target.mkdir(parents=True)
        self.assets.mkdir(parents=True)

    def make_source(self) -> None:
        archive = subprocess.run(
            ["git", "-C", str(REPO), "archive", "--format=tar", "HEAD"],
            capture_output=True, check=True,
        )
        self.source.mkdir()
        subprocess.run(["tar", "xf", "-"], input=archive.stdout, check=True, cwd=self.source)
        sh("git", "init", "-q", "-b", "main", str(self.source))
        self.set_asset_list(ASSET_LIST)

    def set_asset_list(self, text: str) -> None:
        (self.source / "deploy" / "operator-assets.sha256").write_text(text, encoding="utf-8")
        sh("git", "-C", str(self.source), "add", "-A")
        commit = sh(
            "git", "-C", str(self.source), "-c", "user.email=t@t", "-c", "user.name=t",
            "commit", "-qm", "fixture: operator asset list",
        )
        if commit.returncode not in (0, 1):  # 1 = nothing to commit
            raise AssertionError(commit.stderr)

    def install_assets(self) -> None:
        (self.assets / "events-basement.jpg").write_bytes(FAKE_EVENTS)
        (self.assets / "basement-photo.jpg").write_bytes(FAKE_BASEMENT)
        static = self.target / "randreport" / "web" / "static"
        static.mkdir(parents=True, exist_ok=True)
        (static / "events-basement.jpg").write_bytes(FAKE_EVENTS)
        (static / "basement-photo.jpg").write_bytes(FAKE_BASEMENT)

    def env(self) -> dict[str, str]:
        import getpass
        import grp
        env = dict(os.environ)
        owner = f"{getpass.getuser()}:{grp.getgrgid(os.getgid()).gr_name}"
        env.update(
            RANREPORT_DEPLOY_SOURCE=str(self.source),
            RANREPORT_DEPLOY_REF="main",
            RANREPORT_DEPLOY_TARGET=str(self.target),
            RANREPORT_DEPLOY_LOCK=str(self.root / "lock"),
            RANREPORT_DEPLOY_SLOT_WAIT="0",
            RANREPORT_DEPLOY_BACKUP_DIR=str(self.root / "backups"),
            RANREPORT_DEPLOY_STATE=str(self.root / "state"),
            RANREPORT_DEPLOY_ASSETS=str(self.assets),
            RANREPORT_DEPLOY_RELEASE_DIR=str(self.release),
            RANREPORT_DEPLOY_OWNER=owner,
            RANREPORT_DEPLOY_UNITS="",
            RANREPORT_DEPLOY_IDLE_UNITS="",
            RANREPORT_DEPLOY_SMOKE_PATHS="",
            RANREPORT_DEPLOY_PRIV="skip",
            RANREPORT_DEPLOY_PYTHON=sys.executable,
            RANREPORT_DEPLOY_REPORT=str(self.root / "report.txt"),
        )
        return env

    def run(self, *args: str) -> subprocess.CompletedProcess:
        env = self.env()
        env["RANREPORT_REPORT_FILE"] = env["RANREPORT_DEPLOY_REPORT"]
        return sh("bash", str(DEPLOY), *args, env=env)

    def report(self) -> str:
        return (self.root / "report.txt").read_text(encoding="utf-8")

    def asset_bytes(self, name: str) -> bytes:
        return (self.target / "randreport" / "web" / "static" / name).read_bytes()


class TestOperatorAssetsSurviveDeploy(unittest.TestCase):
    contour: DeployAssetsContour
    root: tempfile.TemporaryDirectory

    @classmethod
    def setUpClass(cls) -> None:
        cls.root = tempfile.TemporaryDirectory()
        root = Path(cls.root.name)
        cls.contour = DeployAssetsContour(root)
        cls.contour.make_source()
        # a real release store, so `web check` sees a valid public surface
        sys.path.insert(0, str(REPO))
        from tests import dev_release
        dev_release.build(str(cls.contour.release), period="2025-07")
        cls.contour.install_assets()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.root.cleanup()

    def test_01_deploy_keeps_assets_and_verifies_them(self) -> None:
        r = self.contour.run("deploy")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.contour.asset_bytes("events-basement.jpg"), FAKE_EVENTS)
        self.assertEqual(self.contour.asset_bytes("basement-photo.jpg"), FAKE_BASEMENT)
        report = self.contour.report()
        self.assertIn("ассеты: 2/2 OK", report)
        self.assertIn("операторские ассеты", report)  # rsync line names the exclusion

    def test_02_missing_asset_is_reinstalled_from_closed_copy(self) -> None:
        (self.contour.target / "randreport" / "web" / "static" / "events-basement.jpg").unlink()
        r = self.contour.run("deploy")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.contour.asset_bytes("events-basement.jpg"), FAKE_EVENTS)
        self.assertIn("восстановлен", self.contour.report())

    def test_03_rollback_restores_assets_from_backup(self) -> None:
        victim = self.contour.target / "randreport" / "web" / "static" / "basement-photo.jpg"
        victim.unlink()
        # remove the closed copy too: only the pre-deploy backup still has the bytes
        (self.contour.assets / "basement-photo.jpg").unlink()
        r = self.contour.run("rollback")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.contour.asset_bytes("basement-photo.jpg"), FAKE_BASEMENT)

    def test_04_tampered_asset_fails_the_release_and_rolls_back(self) -> None:
        static = self.contour.target / "randreport" / "web" / "static"
        (static / "events-basement.jpg").write_bytes(b"tampered")
        # no clean copy anywhere: the closed copy is gone, the asset is altered
        (self.contour.assets / "events-basement.jpg").unlink()
        r = self.contour.run("deploy")
        self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
        self.assertIn("ассеты: НЕ СОВПАЛИ", self.contour.report())
        # rolled back to the pre-deploy tree; without a clean copy the operator
        # must restore it by hand — the failure stays loud either way
        self.assertEqual(self.contour.asset_bytes("events-basement.jpg"), b"tampered")

    def test_05_verify_checks_assets(self) -> None:
        # the operator restores the closed copy and the asset itself, verify goes green
        (self.contour.assets / "events-basement.jpg").write_bytes(FAKE_EVENTS)
        (self.contour.target / "randreport" / "web" / "static" / "events-basement.jpg").write_bytes(FAKE_EVENTS)
        r = self.contour.run("verify")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("ассеты: 2/2 OK", self.contour.report())


if __name__ == "__main__":
    unittest.main()
