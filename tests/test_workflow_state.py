"""Workflows keep runtime data in the private state repo; code is smoke-tested."""
import unittest
from pathlib import Path

from support import ROOT


def read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


class WorkflowPrivateStateTests(unittest.TestCase):
    """Public main must not change while the bot or watchdog runs: everything
    written at runtime goes to the private state repo only."""

    def read(self, name):
        return read(f".github/workflows/{name}")

    def test_flatbot_workflow_never_pushes_to_public_repo(self):
        yml = self.read("flatbot.yml")
        self.assertNotIn("snapshot_public", yml)
        self.assertNotIn("git push -q;", yml)
        self.assertNotIn("contents: write", yml)
        self.assertEqual(yml.count("state_snapshot.sh"), 2)
        script = read(".github/scripts/state_snapshot.sh")
        self.assertIn("--force-with-lease", script)
        self.assertIn("config.json portals.json", script)
        self.assertIn("for i in 1 2 3; do", script)
        self.assertIn("state.json state.backup.json", script)

    def test_flatbot_applies_state_config_after_public_reset(self):
        yml = self.read("flatbot.yml")
        run_part = yml[yml.index("      - name: run\n"):
                       yml.index("      - name: alert on failure\n")]
        reset_pos = run_part.index(
            'git reset --hard -q "origin/${GITHUB_REF_NAME}"')
        copy_pos = run_part.index(
            'if [ -f "$STATE_DIR/$f" ]; then cp "$STATE_DIR/$f" "$f"; fi')
        smoke_pos = run_part.index("smoke ok")
        loop_pos = run_part.index("python flatbot.py --loop &")
        self.assertLess(reset_pos, copy_pos)
        self.assertLess(copy_pos, smoke_pos)
        self.assertLess(smoke_pos, loop_pos)
        self.assertNotIn('cp "$RUNNER_TEMP/state/$f" "$f"', yml)

    def test_flatbot_smoke_check_compiles_and_loads_config(self):
        yml = self.read("flatbot.yml")
        run_part = yml[yml.index("      - name: run\n"):
                       yml.index("      - name: alert on failure\n")]
        self.assertIn("python -m compileall -q wbsbot portals flatbot.py watchdog.py",
                      run_part)
        self.assertIn("from wbsbot.settings import load_config; load_config()",
                      run_part)

    def test_tests_workflow_watches_scripts_and_workflows(self):
        yml = self.read("tests.yml")
        for path in ("'wbsbot/**'", "'portals/**'", "'tests/**'",
                     "'.github/scripts/**'", "'.github/workflows/flatbot.yml'",
                     "'.github/workflows/tests.yml'"):
            self.assertIn(path, yml)
        self.assertNotIn("keepalive", yml)

    def test_watchdog_workflow_keeps_watchdog_json_in_state_repo(self):
        yml = self.read("watchdog.yml")
        self.assertNotIn("git pull --rebase --autostash", yml)
        self.assertNotIn("if git push -q; then", yml)
        self.assertNotIn("contents: write", yml)
        self.assertIn('git -C "$STATE_DIR" add -A watchdog.json', yml)
        self.assertIn("--force-with-lease", yml)


if __name__ == "__main__":
    unittest.main()
