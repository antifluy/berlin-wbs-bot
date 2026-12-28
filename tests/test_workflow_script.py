"""The state snapshot shell script amends one commit and survives retries."""
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

from support import ROOT

SCRIPT = ROOT / ".github" / "scripts" / "state_snapshot.sh"


def git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                          text=True, check=True).stdout


class StateSnapshotScriptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.bare = base / "state.git"
        git("init", "-q", "--bare", "-b", "main", str(self.bare))
        seed = base / "seed"
        git("clone", "-q", str(self.bare), str(seed))
        git("config", "user.name", "tester", cwd=seed)
        git("config", "user.email", "tester@example.com", cwd=seed)
        (seed / "state.json").write_text('{"subs": []}', encoding="utf-8")
        (seed / "README.md").write_text("state repo\n", encoding="utf-8")
        git("add", "-A", cwd=seed)
        git("commit", "-q", "-m", "init", cwd=seed)
        git("push", "-q", "origin", "HEAD:main", cwd=seed)
        self.state_dir = base / "clone"
        git("clone", "-q", str(self.bare), str(self.state_dir))
        self.work = base / "work"
        self.work.mkdir()
        self.env = dict(os.environ)
        self.env.pop("STATE_DIR", None)
        self.env["HOME"] = str(base)

    def run_script(self, message="state snapshot test", state_dir=None):
        env = dict(self.env)
        if state_dir is not None:
            env["STATE_DIR"] = str(state_dir)
        return subprocess.run(
            ["bash", str(SCRIPT), message], cwd=self.work, env=env,
            capture_output=True, text=True)

    def test_script_exists_and_has_valid_syntax(self):
        self.assertTrue(SCRIPT.exists())
        mode = SCRIPT.stat().st_mode
        self.assertTrue(mode & stat.S_IXUSR or mode & stat.S_IRUSR)
        res = subprocess.run(["bash", "-n", str(SCRIPT)],
                             capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_snapshot_keeps_single_amend_commit(self):
        (self.state_dir / "state.json").write_text('{"subs": [111]}',
                                                   encoding="utf-8")
        (self.work / "config.json").write_text('{"poll_interval_sec": 120}',
                                               encoding="utf-8")
        (self.work / "portals.json").write_text('{"portals": {}}',
                                                encoding="utf-8")
        res = self.run_script("state snapshot one", self.state_dir)
        self.assertEqual(res.returncode, 0, res.stderr)
        log = git("log", "--format=%s", "main", cwd=self.bare).strip().splitlines()
        self.assertEqual(log, ["state snapshot one"])
        files = git("ls-tree", "--name-only", "main", cwd=self.bare).splitlines()
        self.assertIn("state.json", files)
        self.assertIn("config.json", files)
        # portals.json always comes from the repo, never from the state repo.
        self.assertNotIn("portals.json", files)
        self.assertEqual(
            git("show", "main:state.json", cwd=self.bare).strip(),
            '{"subs": [111]}')
        # A second snapshot replaces the same commit (no history growth).
        (self.state_dir / "state.json").write_text('{"subs": [111, 222]}',
                                                   encoding="utf-8")
        res = self.run_script("state snapshot two", self.state_dir)
        self.assertEqual(res.returncode, 0, res.stderr)
        log = git("log", "--format=%s", "main", cwd=self.bare).strip().splitlines()
        self.assertEqual(log, ["state snapshot two"])
        self.assertEqual(
            git("show", "main:state.json", cwd=self.bare).strip(),
            '{"subs": [111, 222]}')

    def test_unchanged_state_is_not_a_failure(self):
        res = self.run_script("no changes", self.state_dir)
        self.assertEqual(res.returncode, 0, res.stderr)
        log = git("log", "--format=%s", "main", cwd=self.bare).strip()
        self.assertEqual(log, "init")

    def test_missing_state_dir_fails_with_message(self):
        res = self.run_script("x", state_dir=None)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("STATE_DIR", res.stderr)


if __name__ == "__main__":
    unittest.main()
