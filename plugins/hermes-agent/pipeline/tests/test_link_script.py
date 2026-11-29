"""link.sh：拒绝覆盖已有路径（软链/目录/文件），空位建链、幂等，
缺 HERMES_HOME 直接失败。全部写入发生在临时 HERMES_HOME。"""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from harness import LINK_SH, PLUGIN_DIR


class LinkScriptTest(unittest.TestCase):

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.hermes_home = Path(temporary.name) / "hermes-home"
        self.target = self.hermes_home / "plugins" / "pipeline"
        self.env = dict(os.environ, HERMES_HOME=str(self.hermes_home))

    def run_link(self, env=None):
        return subprocess.run(["sh", str(LINK_SH)], env=self.env if env is None else env,
                              text=True, capture_output=True, check=False)

    def test_refuses_existing_symlink_pointing_elsewhere(self):
        elsewhere = self.hermes_home / "elsewhere"
        elsewhere.mkdir(parents=True)
        self.target.parent.mkdir(parents=True)
        os.symlink(elsewhere, self.target)
        result = self.run_link()
        self.assertEqual(result.returncode, 1, result)
        self.assertIn("refusing to replace existing symlink", result.stderr)
        self.assertEqual(Path(os.readlink(self.target)).resolve(), elsewhere.resolve())

    def test_refuses_existing_directory(self):
        self.target.mkdir(parents=True)
        result = self.run_link()
        self.assertEqual(result.returncode, 1, result)
        self.assertIn("refusing to replace existing file or directory", result.stderr)
        self.assertTrue(self.target.is_dir())
        self.assertFalse(self.target.is_symlink())

    def test_refuses_existing_file(self):
        self.target.parent.mkdir(parents=True)
        self.target.write_text("keep me", encoding="utf-8")
        result = self.run_link()
        self.assertEqual(result.returncode, 1, result)
        self.assertIn("refusing to replace existing file or directory", result.stderr)
        self.assertEqual(self.target.read_text(encoding="utf-8"), "keep me")

    def test_links_empty_location_and_is_idempotent(self):
        result = self.run_link()
        self.assertEqual(result.returncode, 0, result)
        self.assertTrue(self.target.is_symlink())
        self.assertEqual(self.target.resolve(), PLUGIN_DIR.resolve())
        again = self.run_link()
        self.assertEqual(again.returncode, 0, again)
        self.assertIn("already points", again.stdout)
        self.assertEqual(Path(os.readlink(self.target)).resolve(), PLUGIN_DIR.resolve())

    def test_requires_hermes_home(self):
        env = {key: value for key, value in os.environ.items() if key != "HERMES_HOME"}
        result = self.run_link(env=env)
        self.assertNotEqual(result.returncode, 0, result)  # dash 对 :? 报错退出 2
        self.assertIn("set HERMES_HOME", result.stderr)


if __name__ == "__main__":
    unittest.main()
