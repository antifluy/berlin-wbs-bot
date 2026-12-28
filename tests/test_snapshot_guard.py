"""state_snapshot.sh guard: never overwrite a good state with a broken one,
and drop the legacy portals.json copy from the state repo."""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from support import ROOT

SCRIPT = ROOT / ".github" / "scripts" / "state_snapshot.sh"


def git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                          text=True, check=True).stdout


class SnapshotGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.bare = base / "state.git"
        git("init", "-q", "--bare", "-b", "main", str(self.bare))
        self.seed = base / "seed"
        git("clone", "-q", str(self.bare), str(self.seed))
        git("config", "user.name", "tester", cwd=self.seed)
        git("config", "user.email", "tester@example.com", cwd=self.seed)
        self.push_origin({"README.md": "state repo\n",
                          "state.json": '{"subs": [111]}'})
        self.state_dir = base / "clone"
        git("clone", "-q", str(self.bare), str(self.state_dir))
        self.work = base / "work"
        self.work.mkdir()
        self.env = dict(os.environ)
        self.env.pop("STATE_DIR", None)
        self.env["HOME"] = str(base)

    def push_origin(self, files: dict):
        for path in list(self.seed.iterdir()):
            if path.name == ".git":
                continue
            if path.is_dir():
                subprocess.run(["rm", "-rf", str(path)], check=True)
            else:
                path.unlink()
        for name, text in files.items():
            (self.seed / name).write_text(text, encoding="utf-8")
        git("add", "-A", cwd=self.seed)
        git("commit", "-q", "-m", "change", cwd=self.seed)
        git("push", "-q", "--force", "origin", "HEAD:main", cwd=self.seed)

    def origin_state(self):
        return git("show", "main:state.json", cwd=self.bare).strip()

    def run_script(self, message="state snapshot test"):
        env = dict(self.env, STATE_DIR=str(self.state_dir))
        return subprocess.run(
            ["bash", str(SCRIPT), message], cwd=self.work, env=env,
            capture_output=True, text=True)

    def test_script_checks_state_and_keeps_only_runtime_files(self):
        script = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("--force-with-lease", script)
        self.assertIn("for i in 1 2 3; do", script)
        self.assertIn("state.json state.backup.json", script)
        # portals.json is never stored in the state repo (only portal toggles
        # live in state.json; portal definitions always come from the repo).
        self.assertNotIn("config.json portals.json", script)
        self.assertIn("for f in state.json state.backup.json", script)
        self.assertIn("check_state", script)
        self.assertIn("new state.json lost", script)

    def test_old_portals_json_is_removed_from_state_repo(self):
        self.push_origin({"README.md": "state repo\n",
                          "state.json": '{"subs": [111]}',
                          "portals.json": '{"portals": {}}'})
        (self.state_dir / "state.json").write_text('{"subs": [111]}',
                                                   encoding="utf-8")
        res = self.run_script("drop portals")
        self.assertEqual(res.returncode, 0, res.stderr)
        files = git("ls-tree", "--name-only", "main", cwd=self.bare).splitlines()
        self.assertNotIn("portals.json", files)
        self.assertFalse((self.state_dir / "portals.json").exists())

    def test_refuses_broken_state_json(self):
        (self.state_dir / "state.json").write_text("{broken", encoding="utf-8")
        res = self.run_script("bad state")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("not valid JSON", res.stderr)
        self.assertEqual(self.origin_state(), '{"subs": [111]}')

    def test_refuses_empty_state(self):
        (self.state_dir / "state.json").write_text("{}", encoding="utf-8")
        res = self.run_script("empty state")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("empty", res.stderr)
        self.assertEqual(self.origin_state(), '{"subs": [111]}')

    def test_refuses_losing_subscribers_or_owner(self):
        origin = json.dumps({"subs": [111, 222],
                             "users": {"111": {"filters": {}}},
                             "owner_id": 111})
        self.push_origin({"README.md": "state repo\n", "state.json": origin})
        cases = [
            ({"subs": [], "users": {"111": {}}}, "lost subs"),
            ({"subs": [111], "users": {}, "owner_id": 111}, "lost users"),
            ({"subs": [111], "users": {"111": {}}}, "lost owner_id"),
        ]
        for data, needle in cases:
            with self.subTest(needle=needle):
                (self.state_dir / "state.json").write_text(
                    json.dumps(data), encoding="utf-8")
                res = self.run_script("lost data")
                self.assertNotEqual(res.returncode, 0)
                self.assertIn(needle, res.stderr)
                self.assertEqual(
                    json.loads(self.origin_state()), json.loads(origin))


if __name__ == "__main__":
    unittest.main()
