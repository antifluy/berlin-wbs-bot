"""The bot and watchdog restart themselves: GitHub cron is not reliable here."""
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class SelfChainTests(unittest.TestCase):
    def read(self, name):
        return (ROOT / ".github" / "workflows" / name).read_text(
            encoding="utf-8")

    def script(self, name):
        return (ROOT / ".github" / "scripts" / name).read_text(
            encoding="utf-8")

    def test_dispatch_script_calls_actions_api(self):
        sh = self.script("dispatch.sh")
        self.assertIn("/actions/workflows/${workflow}/dispatches", sh)
        self.assertIn("Authorization: Bearer $GH_TOKEN", sh)
        self.assertIn('if [ "$code" = "204" ]', sh)
        self.assertIn("exit 1", sh)

    def test_flatbot_dispatches_next_run(self):
        yml = self.read("flatbot.yml")
        self.assertIn("actions: write", yml)
        self.assertNotIn("contents: write", yml)
        self.assertEqual(
            yml.count("bash .github/scripts/dispatch.sh flatbot.yml"), 2)
        # backoff + schedule next run + next run
        self.assertEqual(yml.count("GH_TOKEN: ${{ github.token }}"), 3)
        self.assertIn("inputs.chain != 'false'", yml)
        early = yml.index("      - name: schedule next run\n")
        run = yml.index("      - name: run\n")
        persist = yml.index("      - name: persist state\n")
        nxt = yml.index("      - name: next run\n")
        alert = yml.index("      - name: alert on failure\n")
        self.assertLess(early, run)
        self.assertLess(persist, nxt)
        self.assertLess(nxt, alert)
        self.assertIn("if: always()", yml[nxt:alert])
        self.assertIn("continue-on-error: true", yml[early:run])
        self.assertIn("bash .github/scripts/dispatch.sh flatbot.yml 1 0",
                      yml[early:run])
        self.assertIn("bash .github/scripts/dispatch.sh flatbot.yml 3 5",
                      yml[nxt:alert])

    def test_no_cron_schedules(self):
        # GitHub cron is unreliable and creates extra queued runs: the bot and
        # the watchdog only restart themselves (self-chain + watchdog).
        for name in ("flatbot.yml", "watchdog.yml"):
            yml = self.read(name)
            self.assertNotIn("schedule:", yml, name)
            self.assertNotIn("cron:", yml, name)

    def test_watchdog_chains_itself(self):
        yml = self.read("watchdog.yml")
        self.assertIn("actions: write", yml)
        self.assertNotIn("contents: write", yml)
        self.assertEqual(
            yml.count("bash .github/scripts/dispatch.sh watchdog.yml"), 1)
        self.assertIn("GH_TOKEN: ${{ github.token }}", yml)
        self.assertIn("sleep 1650", yml)
        self.assertIn("inputs.chain != 'false'", yml)
        persist = yml.index("      - name: persist watchdog\n")
        nxt = yml.index("      - name: next watchdog\n")
        self.assertLess(persist, nxt)
        self.assertLess(yml.index("sleep 1650"),
                        yml.index("dispatch.sh watchdog.yml"))


if __name__ == "__main__":
    unittest.main()
