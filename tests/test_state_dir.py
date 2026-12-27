"""State and watchdog files follow STATE_DIR."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from support import ROOT


class StateDirTests(unittest.TestCase):
    def test_state_dir_env_moves_state_files(self):
        with tempfile.TemporaryDirectory() as d:
            env = dict(os.environ, BOT_TOKEN="1:test", STATE_DIR=d)
            out = subprocess.run(
                [sys.executable, "-c",
                 "from wbsbot import settings; print(settings.STATE_PATH); "
                 "print(settings.STATE_BACKUP_PATH)"],
                cwd=str(ROOT), env=env, capture_output=True, text=True,
                check=True).stdout
        self.assertIn(str(Path(d) / "state.json"), out)
        self.assertIn(str(Path(d) / "state.backup.json"), out)

    def test_watchdog_alert_path_uses_state_dir(self):
        with tempfile.TemporaryDirectory() as d:
            env = dict(os.environ, BOT_TOKEN="1:test", STATE_DIR=d)
            out = subprocess.run(
                [sys.executable, "-c",
                 "import watchdog; print(watchdog.ALERT_PATH)"],
                cwd=str(ROOT), env=env, capture_output=True, text=True,
                check=True).stdout
        self.assertIn(str(Path(d) / "watchdog.json"), out)


if __name__ == "__main__":
    unittest.main()
