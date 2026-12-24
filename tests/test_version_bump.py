#!/usr/bin/env python3
"""Тесты автоинкремента версии (scripts/bump_version.py) и отдачи версии из app_server.py."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from scripts import bump_version
import app_server


class TestAutoVersioning(unittest.TestCase):
    def test_patch_vs_minor_bump_rules(self):
        self.assertEqual(bump_version.compute_next_version("1.0.0", files_changed=0, lines_changed=0), "1.0.0")
        self.assertEqual(bump_version.compute_next_version("1.0.0", files_changed=2, lines_changed=45), "1.0.1")
        self.assertEqual(bump_version.compute_next_version("1.0.9", files_changed=5, lines_changed=249), "1.0.10")
        # >= 250 строк -> minor
        self.assertEqual(bump_version.compute_next_version("1.0.4", files_changed=2, lines_changed=250), "1.1.0")
        # >= 6 файлов -> minor
        self.assertEqual(bump_version.compute_next_version("1.2.3", files_changed=6, lines_changed=30), "1.3.0")

    def test_write_and_read_version_files_sync(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "frontend").mkdir()
            (root / "frontend" / "package.json").write_text(
                json.dumps({"name": "test-ui", "version": "1.0.0"}, indent=2),
                encoding="utf-8",
            )
            bump_version.write_version_files("1.2.0", project_dir=root)
            self.assertEqual(bump_version.read_current_version(root), "1.2.0")
            self.assertEqual(app_server._read_agent_version(root), "1.2.0")
            pkg = json.loads((root / "frontend" / "package.json").read_text(encoding="utf-8"))
            self.assertEqual(pkg["version"], "1.2.0")

    def test_bridge_health_includes_version_and_commit(self):
        res = app_server.bridge_health()
        payload = res if isinstance(res, dict) else json.loads(res.body.decode("utf-8"))
        self.assertIn("version", payload)
        self.assertRegex(str(payload["version"]), r"^\d+\.\d+\.\d+$")
        self.assertIn("commit", payload)


if __name__ == "__main__":
    unittest.main(verbosity=2)
