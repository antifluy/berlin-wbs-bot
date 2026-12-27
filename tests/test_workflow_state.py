"""Workflows keep runtime data in the private state repo."""
from pathlib import Path
import os
import sys
import unittest

os.environ.setdefault("BOT_TOKEN", "1:test")
ROOT = Path(__file__).resolve().parents[1]
for _p in (str(ROOT), str(Path(__file__).resolve().parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import watchdog  # noqa: E402


class WorkflowPrivateStateTests(unittest.TestCase):
    """Public main must not change while the bot or watchdog runs: everything
    written at runtime goes to the private state repo only."""

    def read(self, name):
        return (ROOT / ".github" / "workflows" / name).read_text(
            encoding="utf-8")

    def test_flatbot_workflow_never_pushes_to_public_repo(self):
        yml = self.read("flatbot.yml")
        self.assertNotIn("snapshot_public", yml)
        self.assertNotIn("git push -q;", yml)
        self.assertNotIn("contents: write", yml)
        self.assertEqual(yml.count("--force-with-lease"), 2)
        self.assertIn("config.json portals.json", yml)

    def test_flatbot_applies_state_config_after_public_reset(self):
        yml = self.read("flatbot.yml")
        run_part = yml[yml.index("      - name: run\n"):
                       yml.index("      - name: alert on failure\n")]
        reset_pos = run_part.index(
            'git reset --hard -q "origin/${GITHUB_REF_NAME}"')
        copy_pos = run_part.index(
            'if [ -f "$STATE_DIR/$f" ]; then cp "$STATE_DIR/$f" "$f"; fi')
        self.assertLess(reset_pos, copy_pos)
        self.assertNotIn('cp "$RUNNER_TEMP/state/$f" "$f"', yml)

    def test_watchdog_workflow_keeps_watchdog_json_in_state_repo(self):
        yml = self.read("watchdog.yml")
        self.assertNotIn("git pull --rebase --autostash", yml)
        self.assertNotIn("if git push -q; then", yml)
        self.assertNotIn("contents: write", yml)
        self.assertIn('git -C "$STATE_DIR" add -A watchdog.json', yml)
        self.assertIn("--force-with-lease", yml)


if __name__ == "__main__":
    unittest.main()
