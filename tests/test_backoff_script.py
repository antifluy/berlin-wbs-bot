"""Failure backoff helper used by the flatbot workflow."""
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

from support import ROOT

SCRIPTS = ROOT / ".github" / "scripts"


def run_bash(script, *args, env=None, cwd=None, timeout=60):
    return subprocess.run(["bash", str(script), *args], env=env, cwd=cwd,
                          capture_output=True, text=True, timeout=timeout)


class BackoffScriptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.bin = base / "bin"
        self.bin.mkdir()
        fake = self.bin / "curl"
        fake.write_text("#!/usr/bin/env bash\nprintf '%s' \"${CURL_BODY:-}\"\n",
                        encoding="utf-8")
        fake.chmod(0o755)
        self.env = dict(os.environ)
        self.env["PATH"] = f"{self.bin}:{self.env.get('PATH', '')}"
        self.env["GH_TOKEN"] = "tok"
        self.env["GITHUB_REPOSITORY"] = "owner/repo"
        self.env.pop("GITHUB_TOKEN", None)
        self.script = SCRIPTS / "backoff.sh"

    def body(self, failures: int) -> str:
        return '{"workflow_runs": [' + ",".join(
            '{"conclusion": "failure", "updated_at": "2099-01-01T00:00:00Z"}'
            for _ in range(failures)) + "]}"

    def test_script_is_readable_and_valid(self):
        self.assertTrue(self.script.stat().st_mode & stat.S_IRUSR)
        res = subprocess.run(["bash", "-n", str(self.script)],
                             capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_no_backoff_below_limit(self):
        self.env["CURL_BODY"] = self.body(2)
        res = run_bash(self.script, "3", "20", "0", "flatbot.yml",
                       env=self.env)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("2 failed run(s) in 20m, ok", res.stdout)
        self.assertNotIn("sleeping", res.stdout)

    def test_backoff_sleeps_at_limit_never_fails(self):
        self.env["CURL_BODY"] = self.body(5)
        res = run_bash(self.script, "3", "20", "0", "flatbot.yml",
                       env=self.env)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("5 failed runs in 20m, sleeping 0s", res.stdout)

    def test_other_conclusions_are_ignored(self):
        self.env["CURL_BODY"] = (
            '{"workflow_runs": ['
            '{"conclusion": "success", "updated_at": "2099-01-01T00:00:00Z"},'
            '{"conclusion": "cancelled", "updated_at": "2099-01-01T00:00:00Z"},'
            '{"conclusion": "skipped", "updated_at": "2099-01-01T00:00:00Z"}]}')
        res = run_bash(self.script, "3", "20", "0", "flatbot.yml",
                       env=self.env)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("0 failed run(s)", res.stdout)

    def test_broken_json_and_no_token_skip_quietly(self):
        self.env["CURL_BODY"] = "not json"
        res = run_bash(self.script, "3", "20", "0", "flatbot.yml",
                       env=self.env)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("0 failed run(s)", res.stdout)
        env = dict(self.env)
        env.pop("GH_TOKEN", None)
        res = run_bash(self.script, "3", "20", "0", "flatbot.yml", env=env)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("skip", res.stdout)


if __name__ == "__main__":
    unittest.main()
