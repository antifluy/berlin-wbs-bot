"""The bot and watchdog restart themselves: GitHub cron is not reliable here."""
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class SelfChainTests(unittest.TestCase):
    def read(self, name):
        return (ROOT / ".github" / "workflows" / name).read_text(
            encoding="utf-8")

    def test_flatbot_dispatches_next_run(self):
        yml = self.read("flatbot.yml")
        self.assertIn("actions: write", yml)
        self.assertNotIn("contents: write", yml)
        self.assertEqual(
            yml.count("actions/workflows/flatbot.yml/dispatches"), 2)
        self.assertEqual(yml.count("GH_TOKEN: ${{ github.token }}"), 2)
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

    def test_watchdog_chains_itself(self):
        yml = self.read("watchdog.yml")
        self.assertIn("actions: write", yml)
        self.assertNotIn("contents: write", yml)
        self.assertEqual(
            yml.count("actions/workflows/watchdog.yml/dispatches"), 1)
        self.assertIn("GH_TOKEN: ${{ github.token }}", yml)
        self.assertIn("sleep 1650", yml)
        self.assertIn("inputs.chain != 'false'", yml)
        persist = yml.index("      - name: persist watchdog\n")
        nxt = yml.index("      - name: next watchdog\n")
        self.assertLess(persist, nxt)


if __name__ == "__main__":
    unittest.main()
