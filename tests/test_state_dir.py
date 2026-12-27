"""State and watchdog files follow STATE_DIR."""
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest

os.environ.setdefault("BOT_TOKEN", "1:test")
ROOT = Path(__file__).resolve().parents[1]
for _p in (str(ROOT), str(Path(__file__).resolve().parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


class StateDirTests(unittest.TestCase):
    def test_state_dir_env_moves_state_files(self):
        import subprocess
        import tempfile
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
        import subprocess
        import tempfile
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
