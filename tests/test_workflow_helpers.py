"""Shell helpers used by workflows: state clone/save, dispatch, check script."""
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from support import ROOT

SCRIPTS = ROOT / ".github" / "scripts"


def git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                          text=True, check=True).stdout


def run_bash(script, *args, env=None, cwd=None, timeout=60):
    return subprocess.run(["bash", str(script), *args], env=env, cwd=cwd,
                          capture_output=True, text=True, timeout=timeout)


class ScriptSyntaxTests(unittest.TestCase):
    def test_all_shell_scripts_have_valid_syntax(self):
        scripts = sorted(SCRIPTS.glob("*.sh")) + [ROOT / "scripts" / "check.sh"]
        names = {p.name for p in scripts}
        self.assertTrue({"state_snapshot.sh", "state_clone.sh", "dispatch.sh",
                         "watchdog_save.sh", "check.sh"} <= names)
        for path in scripts:
            with self.subTest(script=path.name):
                self.assertTrue(path.stat().st_mode & stat.S_IRUSR)
                res = subprocess.run(["bash", "-n", str(path)],
                                     capture_output=True, text=True)
                self.assertEqual(res.returncode, 0, res.stderr)

    def test_check_script_runs_unittest(self):
        text = (ROOT / "scripts" / "check.sh").read_text(encoding="utf-8")
        self.assertIn("compileall", text)
        self.assertIn("python -m unittest discover -s tests", text)


class DispatchScriptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.bin = self.base / "bin"
        self.bin.mkdir()
        self.log = self.base / "curl.log"
        self.count = self.base / "count"
        fake = self.bin / "curl"
        fake.write_text(
            "#!/usr/bin/env bash\n"
            "echo \"$@\" >> \"$CURL_LOG\"\n"
            "n=0\n"
            "[ -f \"$CURL_COUNT\" ] && n=$(cat \"$CURL_COUNT\")\n"
            "n=$((n + 1))\n"
            "echo \"$n\" > \"$CURL_COUNT\"\n"
            "if [ -n \"${CURL_FAIL_FIRST:-}\" ] && [ \"$n\" -le \"$CURL_FAIL_FIRST\" ]; then\n"
            "  printf '000'\n"
            "else\n"
            "  printf '%s' \"${CURL_CODE:-204}\"\n"
            "fi\n", encoding="utf-8")
        fake.chmod(0o755)
        self.env = dict(os.environ)
        self.env["PATH"] = f"{self.bin}:{self.env.get('PATH', '')}"
        self.env["CURL_LOG"] = str(self.log)
        self.env["CURL_COUNT"] = str(self.count)
        self.env["GH_TOKEN"] = "tok123"
        self.env["GITHUB_REPOSITORY"] = "owner/repo"
        self.env.pop("CURL_FAIL_FIRST", None)
        self.env.pop("CURL_CODE", None)
        self.script = SCRIPTS / "dispatch.sh"

    def calls(self):
        if not self.log.exists():
            return []
        return self.log.read_text(encoding="utf-8").splitlines()

    def test_dispatch_success(self):
        res = run_bash(self.script, "flatbot.yml", "1", "0", env=self.env)
        self.assertEqual(res.returncode, 0, res.stderr)
        lines = self.calls()
        self.assertEqual(len(lines), 1)
        self.assertIn("Authorization: Bearer tok123", lines[0])
        self.assertIn(
            "https://api.github.com/repos/owner/repo/actions/workflows/flatbot.yml/dispatches",
            lines[0])
        self.assertIn('{"ref":"main"}', lines[0])
        self.assertIn("dispatch flatbot.yml: HTTP 204", res.stdout)

    def test_dispatch_retries_then_succeeds(self):
        self.env["CURL_FAIL_FIRST"] = "2"
        res = run_bash(self.script, "watchdog.yml", "3", "0", env=self.env)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(len(self.calls()), 3)

    def test_dispatch_fails_after_attempts(self):
        self.env["CURL_FAIL_FIRST"] = "5"
        res = run_bash(self.script, "flatbot.yml", "2", "0", env=self.env)
        self.assertEqual(res.returncode, 1)
        self.assertEqual(len(self.calls()), 2)
        self.assertIn("dispatch flatbot.yml failed", res.stderr)

    def test_dispatch_requires_env(self):
        env = dict(self.env)
        env.pop("GH_TOKEN")
        res = run_bash(self.script, "flatbot.yml", env=env)
        self.assertEqual(res.returncode, 2)
        self.assertIn("GH_TOKEN", res.stderr)
        res = run_bash(self.script, env=self.env)
        self.assertEqual(res.returncode, 2)


class StateCloneScriptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.bare = self.base / "state.git"
        git("init", "-q", "--bare", "-b", "main", str(self.bare))
        seed = self.base / "seed"
        git("clone", "-q", str(self.bare), str(seed))
        git("config", "user.name", "tester", cwd=seed)
        git("config", "user.email", "tester@example.com", cwd=seed)
        (seed / "state.json").write_text('{"subs": [111], "listings": {}}',
                                         encoding="utf-8")
        git("add", "-A", cwd=seed)
        git("commit", "-q", "-m", "init", cwd=seed)
        git("push", "-q", "origin", "HEAD:main", cwd=seed)
        self.home = self.base / "home"
        self.home.mkdir()
        self.runner = self.base / "runner"
        self.runner.mkdir()
        self.github_env = self.base / "github_env"
        self.github_env.write_text("", encoding="utf-8")
        self.bin = self.base / "bin"
        self.bin.mkdir()
        py = self.bin / "python"
        py.write_text(f"#!/usr/bin/env bash\nexec {sys.executable} \"$@\"\n",
                      encoding="utf-8")
        py.chmod(0o755)
        self.env = dict(os.environ)
        self.env.update({
            "HOME": str(self.home),
            "RUNNER_TEMP": str(self.runner),
            "GITHUB_ENV": str(self.github_env),
            "STATE_REPO": "owner/state",
            "STATE_CLONE_URL": str(self.bare),
            "STATE_DEPLOY_KEY": "fake-key",
            "PATH": f"{self.bin}:{self.env.get('PATH', '')}",
        })
        self.env.pop("STATE_DIR", None)
        self.env.pop("GITHUB_ENV", None) if False else None
        self.script = SCRIPTS / "state_clone.sh"

    def test_clone_and_export_state_dir(self):
        res = run_bash(self.script, env=self.env)
        self.assertEqual(res.returncode, 0, res.stderr)
        state_dir = self.runner / "state"
        self.assertTrue((state_dir / ".git").exists())
        self.assertEqual(
            (state_dir / "state.json").read_text(encoding="utf-8"),
            '{"subs": [111], "listings": {}}')
        self.assertEqual(git("config", "user.name", cwd=state_dir).strip(),
                         "flatbot")
        env_text = self.github_env.read_text(encoding="utf-8")
        self.assertIn(f"STATE_DIR={state_dir}", env_text)
        self.assertIn("GIT_SSH_COMMAND=ssh -i", env_text)
        self.assertEqual(
            (self.home / ".ssh" / "state_key").read_text(encoding="utf-8"),
            "fake-key\n")
        self.assertTrue((self.home / ".ssh" / "known_hosts").exists())
        self.assertIn("state loaded: subs=1 listings=0", res.stdout)

    def test_clone_works_without_state_json(self):
        seed = self.base / "seed2"
        git("clone", "-q", str(self.bare), str(seed))
        git("config", "user.name", "tester", cwd=seed)
        git("config", "user.email", "tester@example.com", cwd=seed)
        git("rm", "-q", "state.json", cwd=seed)
        git("commit", "-q", "-m", "no state", cwd=seed)
        git("push", "-q", "origin", "HEAD:main", cwd=seed)
        res = run_bash(self.script, env=self.env)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertNotIn("state loaded", res.stdout)


class WatchdogSaveScriptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.bare = self.base / "state.git"
        git("init", "-q", "--bare", "-b", "main", str(self.bare))
        seed = self.base / "seed"
        git("clone", "-q", str(self.bare), str(seed))
        git("config", "user.name", "tester", cwd=seed)
        git("config", "user.email", "tester@example.com", cwd=seed)
        (seed / "state.json").write_text('{"subs": [111]}', encoding="utf-8")
        (seed / "README.md").write_text("state repo\n", encoding="utf-8")
        git("add", "-A", cwd=seed)
        git("commit", "-q", "-m", "init", cwd=seed)
        git("push", "-q", "origin", "HEAD:main", cwd=seed)
        self.state_dir = self.base / "clone"
        git("clone", "-q", str(self.bare), str(self.state_dir))
        self.env = dict(os.environ)
        self.env.pop("STATE_DIR", None)
        self.env["HOME"] = str(self.base)
        self.script = SCRIPTS / "watchdog_save.sh"

    def run_script(self, state_dir=None):
        env = dict(self.env)
        if state_dir is not None:
            env["STATE_DIR"] = str(state_dir)
        return run_bash(self.script, env=env)

    def test_missing_watchdog_json_is_ok(self):
        res = self.run_script(self.state_dir)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("no watchdog.json to save", res.stdout)
        log = git("log", "--format=%s", "main", cwd=self.bare).strip().splitlines()
        self.assertEqual(log, ["init"])

    def test_missing_state_dir_fails(self):
        res = self.run_script(None)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("STATE_DIR", res.stderr)

    def test_saves_only_watchdog_json_as_single_amend_commit(self):
        # A local state.json change must not leak: state.json stays from origin.
        (self.state_dir / "state.json").write_text('{"local": true}',
                                                   encoding="utf-8")
        (self.state_dir / "watchdog.json").write_text('{"last_alert": 5}',
                                                      encoding="utf-8")
        res = self.run_script(self.state_dir)
        self.assertEqual(res.returncode, 0, res.stderr)
        log = git("log", "--format=%s", "main", cwd=self.bare).strip().splitlines()
        self.assertEqual(len(log), 1)
        self.assertTrue(log[0].startswith("watchdog "))
        files = git("ls-tree", "--name-only", "main", cwd=self.bare).splitlines()
        self.assertEqual(sorted(files), ["README.md", "state.json", "watchdog.json"])
        self.assertEqual(git("show", "main:state.json", cwd=self.bare).strip(),
                         '{"subs": [111]}')
        self.assertEqual(git("show", "main:watchdog.json", cwd=self.bare).strip(),
                         '{"last_alert": 5}')
        # Second save updates the same single commit.
        (self.state_dir / "watchdog.json").write_text(
            '{"last_alert": 9, "last_restart": 3}', encoding="utf-8")
        res = self.run_script(self.state_dir)
        self.assertEqual(res.returncode, 0, res.stderr)
        log = git("log", "--format=%s", "main", cwd=self.bare).strip().splitlines()
        self.assertEqual(len(log), 1)
        self.assertEqual(
            git("show", "main:watchdog.json", cwd=self.bare).strip(),
            '{"last_alert": 9, "last_restart": 3}')

    def test_unchanged_watchdog_json_is_not_a_failure(self):
        res = self.run_script(self.state_dir)
        self.assertEqual(res.returncode, 0, res.stderr)
        (self.state_dir / "watchdog.json").write_text('{"last_alert": 5}',
                                                      encoding="utf-8")
        self.assertEqual(self.run_script(self.state_dir).returncode, 0)
        res = self.run_script(self.state_dir)
        self.assertEqual(res.returncode, 0, res.stderr)
        log = git("log", "--format=%s", "main", cwd=self.bare).strip().splitlines()
        self.assertEqual(len(log), 1)


if __name__ == "__main__":
    unittest.main()
