import os
import plistlib
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import app_server


def _write_plist(bundle_path: Path, version: str) -> None:
    contents = bundle_path / "Contents"
    contents.mkdir(parents=True, exist_ok=True)
    with open(contents / "Info.plist", "wb") as f:
        plistlib.dump({"CFBundleShortVersionString": version}, f)


def _create_clone(clone_root: Path, suffix: str, version: str, age_seconds: float) -> Path:
    clone_dir = clone_root / f"code_sign_clone.{suffix}"
    _write_plist(clone_dir / "Google Chrome.app.bundle", version)
    mtime = time.time() - age_seconds
    os.utime(clone_dir, (mtime, mtime))
    return clone_dir


class TestChromeCloneCleanup(unittest.TestCase):
    def test_removes_old_versions_and_duplicate_current_when_chrome_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chrome_app = root / "Google Chrome.app"
            _write_plist(chrome_app, "158.0.8127.108")

            clone_root = root / "com.google.Chrome.code_sign_clone"
            clone_root.mkdir()

            old_v1 = _create_clone(clone_root, "old1", "157.0.8103.52", age_seconds=10)
            old_v2 = _create_clone(clone_root, "old2", "158.0.8127.37", age_seconds=5000)
            cur_dup = _create_clone(clone_root, "curdup", "158.0.8127.108", age_seconds=600)
            cur_recent = _create_clone(clone_root, "currec", "158.0.8127.108", age_seconds=30)
            cur_latest = _create_clone(clone_root, "curtop", "158.0.8127.108", age_seconds=10)

            with patch.object(app_server, "_is_google_chrome_running", return_value=True):
                removed = app_server.cleanup_chrome_code_sign_clones(
                    clone_root=clone_root,
                    chrome_app_path=chrome_app,
                    min_age_seconds=120,
                )

            self.assertEqual(removed, 3)
            self.assertFalse(old_v1.exists())
            self.assertFalse(old_v2.exists())
            self.assertFalse(cur_dup.exists())
            self.assertTrue(cur_recent.exists())
            self.assertTrue(cur_latest.exists())

    def test_removes_all_stale_clones_when_chrome_not_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chrome_app = root / "Google Chrome.app"
            _write_plist(chrome_app, "158.0.8127.108")

            clone_root = root / "com.google.Chrome.code_sign_clone"
            clone_root.mkdir()

            old_v = _create_clone(clone_root, "oldv", "158.0.8127.37", age_seconds=5)
            cur_stale = _create_clone(clone_root, "curstale", "158.0.8127.108", age_seconds=300)
            cur_fresh = _create_clone(clone_root, "curfresh", "158.0.8127.108", age_seconds=15)

            with patch.object(app_server, "_is_google_chrome_running", return_value=False):
                removed = app_server.cleanup_chrome_code_sign_clones(
                    clone_root=clone_root,
                    chrome_app_path=chrome_app,
                    min_age_seconds=120,
                )

            self.assertEqual(removed, 2)
            self.assertFalse(old_v.exists())
            self.assertFalse(cur_stale.exists())
            self.assertTrue(cur_fresh.exists())

    def test_release_all_system_resources_invokes_chrome_clone_cleanup(self):
        with patch.object(app_server, "cleanup_chrome_code_sign_clones", return_value=2) as mock_clean, \
             patch.object(app_server.os.path, "exists", return_value=False):
            app_server.release_all_system_resources()
            mock_clean.assert_called_once()


if __name__ == "__main__":
    unittest.main()
