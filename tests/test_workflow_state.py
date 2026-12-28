"""Workflows keep runtime data in the private state repo; scripts are shared."""
import unittest

from support import ROOT


def read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


class WorkflowPrivateStateTests(unittest.TestCase):
    """Public main must not change while the bot or watchdog runs: everything
    written at runtime goes to the private state repo only."""

    def read(self, name):
        return read(f".github/workflows/{name}")

    def script(self, name):
        return read(f".github/scripts/{name}")

    def test_flatbot_workflow_never_pushes_to_public_repo(self):
        yml = self.read("flatbot.yml")
        self.assertNotIn("snapshot_public", yml)
        self.assertNotIn("git push -q;", yml)
        self.assertNotIn("contents: write", yml)
        # snapshot() in run + persist state + alert on failure
        self.assertEqual(yml.count("state_snapshot.sh"), 3)

    def test_workflows_share_state_clone_script(self):
        clone = self.script("state_clone.sh")
        self.assertIn("STATE_DEPLOY_KEY", clone)
        self.assertIn("STATE_DIR=$state_dir", clone)
        self.assertIn("GIT_SSH_COMMAND", clone)
        self.assertIn('git clone -q "$STATE_CLONE_URL" "$state_dir"', clone)
        for name in ("flatbot.yml", "watchdog.yml"):
            yml = self.read(name)
            self.assertIn("STATE_DEPLOY_KEY: ${{ secrets.STATE_DEPLOY_KEY }}", yml)
            self.assertNotIn("git clone", yml)
            self.assertIn("bash .github/scripts/state_clone.sh", yml)

    def test_flatbot_applies_state_config_after_public_reset(self):
        yml = self.read("flatbot.yml")
        run_part = yml[yml.index("      - name: run\n"):
                       yml.index("      - name: alert on failure\n")]
        reset_pos = run_part.index(
            'git reset --hard -q "origin/${GITHUB_REF_NAME}"')
        copy_pos = run_part.index(
            'if [ -f "$STATE_DIR/config.json" ]; then cp "$STATE_DIR/config.json" config.json; fi')
        smoke_pos = run_part.index("python -m wbsbot.smoke")
        loop_pos = run_part.index("python flatbot.py --loop &")
        self.assertLess(reset_pos, copy_pos)
        self.assertLess(copy_pos, smoke_pos)
        self.assertLess(smoke_pos, loop_pos)
        self.assertNotIn('cp "$RUNNER_TEMP/state/$f" "$f"', yml)
        self.assertNotIn("for f in config.json portals.json", run_part)
        self.assertNotIn("$STATE_DIR/portals.json", run_part)

    def test_flatbot_smoke_check_compiles_and_loads_config(self):
        yml = self.read("flatbot.yml")
        run_part = yml[yml.index("      - name: run\n"):
                       yml.index("      - name: alert on failure\n")]
        self.assertIn(
            "python -m compileall -q wbsbot portals flatbot.py watchdog.py",
            run_part)
        self.assertIn("python -m wbsbot.smoke", run_part)
        smoke = read("wbsbot/smoke.py")
        self.assertIn("load_config()", smoke)
        self.assertIn("portals.config_problems()", smoke)
        self.assertIn("load_state()", smoke)

    def test_tests_workflow_watches_code_config_and_workflows(self):
        yml = self.read("tests.yml")
        for path in ("'wbsbot/**'", "'portals/**'", "'tests/**'",
                     "'scripts/**'", "'.github/scripts/**'",
                     "'.github/workflows/flatbot.yml'",
                     "'.github/workflows/watchdog.yml'",
                     "'.github/workflows/tests.yml'",
                     "'.github/workflows/probe.yml'",
                     "'flatbot.py'", "'watchdog.py'", "'config.json'",
                     "'portals.json'", "'requirements.txt'"):
            self.assertIn(path, yml)
        self.assertEqual(yml.count("'watchdog.py'"), 2)  # push + pull_request
        self.assertEqual(yml.count("'.github/workflows/probe.yml'"), 2)
        self.assertIn("pyyaml", yml)
        self.assertNotIn("keepalive", yml)

    def test_watchdog_workflow_keeps_watchdog_json_in_state_repo(self):
        yml = self.read("watchdog.yml")
        self.assertNotIn("git pull --rebase --autostash", yml)
        self.assertNotIn("if git push -q; then", yml)
        self.assertNotIn("contents: write", yml)
        self.assertIn("bash .github/scripts/watchdog_save.sh", yml)
        script = self.script("watchdog_save.sh")
        self.assertIn("add -A -- watchdog.json", script)
        self.assertIn("--force-with-lease", script)
        self.assertNotIn('cp "$backup/state.json"', script)


if __name__ == "__main__":
    unittest.main()
