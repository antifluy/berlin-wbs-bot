"""Silence watchdog: alive checks, cooldown, stale state alert."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

import watchdog


class FakeTime:
    NOW = 1_000_000.0

    @classmethod
    def time(cls):
        return cls.NOW

    @staticmethod
    def sleep(_seconds):
        return None


class WatchdogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.state_path = self.dir / "state.json"
        self.alert_path = self.dir / "watchdog.json"
        for attr, value in (("STATE_PATH", self.state_path),
                            ("ALERT_PATH", self.alert_path),
                            ("STATE_DIR", self.dir)):
            ctx = mock.patch.object(watchdog, attr, value)
            ctx.start()
            self.addCleanup(ctx.stop)

    def write_state(self, data):
        self.state_path.write_text(json.dumps(data), encoding="utf-8")

    def test_all_paused(self):
        self.assertTrue(watchdog.all_paused({}))
        self.assertTrue(watchdog.all_paused({"subs": []}))
        self.assertFalse(watchdog.all_paused({"subs": [111], "paused": False}))
        self.assertTrue(watchdog.all_paused({"subs": [111], "paused": True}))
        st = {"subs": [111, 222], "users": {"111": {"paused": True}}}
        self.assertFalse(watchdog.all_paused(st))
        st["users"]["222"] = {"paused": True}
        self.assertTrue(watchdog.all_paused(st))
        st = {"subs": [111], "users": {"111": {"paused": True}},
              "paused": False}
        self.assertTrue(watchdog.all_paused(st))

    def test_bot_alive_by_fresh_last_run_without_http(self):
        class NoHttp:
            def get(self, *a, **k):
                raise AssertionError("HTTP must not be used")

        now = 10_000.0
        st = {"last_run": int(now) - 60}
        self.assertTrue(watchdog.bot_alive(now, st, NoHttp()))
        st = {"last_run": int(now) - watchdog.SILENCE_SEC - 10}
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(watchdog.bot_alive(now, st, NoHttp()))

    def _alive(self, payload, status=200, env=None, now=1_800_000_000.0):
        seen = {}

        def handler(request):
            seen["auth"] = request.headers.get("Authorization")
            return httpx.Response(status, json=payload)

        with mock.patch.dict(os.environ, env or {}, clear=False):
            if not env:
                os.environ.pop("GITHUB_TOKEN", None)
            with httpx.Client(transport=httpx.MockTransport(handler)) as http:
                with contextlib.redirect_stderr(io.StringIO()):
                    result = watchdog.bot_alive(now, {"last_run": 0}, http)
        return result, seen

    def test_bot_alive_by_github_runs_api(self):
        result, seen = self._alive({"workflow_runs": [{"status": "in_progress"}]})
        self.assertTrue(result)
        self.assertIsNone(seen["auth"])
        result, seen = self._alive({"workflow_runs": []}, env={"GITHUB_TOKEN": "tok"})
        self.assertFalse(result)
        self.assertEqual(seen["auth"], "Bearer tok")
        # Old completed run: not alive.
        result, _ = self._alive({"workflow_runs": [
            {"status": "completed", "run_started_at": "2020-01-01T00:00:00Z"}]})
        self.assertFalse(result)
        # API error status: treat as not alive, so the watchdog alerts.
        result, _ = self._alive({}, status=403)
        self.assertFalse(result)

    def test_bot_alive_recent_run_start(self):
        import datetime as dt
        now = 1_800_000_000.0
        iso = dt.datetime.fromtimestamp(now - 600, tz=dt.timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
        result, _ = self._alive(
            {"workflow_runs": [{"status": "completed", "run_started_at": iso}]},
            now=now)
        self.assertTrue(result)
        old_iso = dt.datetime.fromtimestamp(
            now - watchdog.SILENCE_SEC - 60, tz=dt.timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
        result, _ = self._alive(
            {"workflow_runs": [{"status": "completed", "run_started_at": old_iso}]},
            now=now)
        self.assertFalse(result)

    def test_state_commit_age(self):
        import subprocess
        repo = self.dir / "repo"
        repo.mkdir()
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@e")
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        (repo / "state.json").write_text('{"subs": []}', encoding="utf-8")
        subprocess.run(["git", "add", "state.json"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "s"], cwd=repo, check=True,
                       env=env)
        import time
        with mock.patch.object(watchdog, "STATE_DIR", repo):
            age = watchdog.state_commit_age(time.time())
        self.assertIsNotNone(age)
        self.assertLess(age, 60)
        # Broken directory: no commit info, no exception.
        empty = self.dir / "empty"
        empty.mkdir()
        with mock.patch.object(watchdog, "STATE_DIR", empty), \
                mock.patch.object(watchdog, "ROOT", empty):
            self.assertIsNone(watchdog.state_commit_age(1_000_000.0))

    # ---------- main() ----------

    class FakeClient:
        def __init__(self, posts):
            self.posts = posts
            self.gets = 0

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get(self, *args, **kwargs):
            self.gets += 1
            return httpx.Response(200, json={"workflow_runs": []})

        def post(self, url, json=None, timeout=None, **kwargs):
            self.posts.append((url, json))
            return httpx.Response(200, json={"ok": True})

    def run_main(self, state, posts=None, env_token="1:test", alive=False,
                 age=600, alert=None):
        self.write_state(state)
        if alert is not None:
            self.alert_path.write_text(json.dumps(alert), encoding="utf-8")
        posts = posts if posts is not None else self.FakeClient([])

        class FakeHttpx:
            @staticmethod
            def Client(*args, **kwargs):
                return posts

        env = dict(os.environ)
        env.pop("BOT_TOKEN", None)
        env.pop("GITHUB_TOKEN", None)
        if env_token is not None:
            env["BOT_TOKEN"] = env_token
        out = io.StringIO()
        err = io.StringIO()
        with mock.patch.object(watchdog, "time", FakeTime), \
                mock.patch.object(watchdog, "httpx", FakeHttpx), \
                mock.patch.object(watchdog, "bot_alive", lambda now, st, http: alive), \
                mock.patch.object(watchdog, "state_commit_age", lambda now: age), \
                mock.patch.dict(os.environ, env, clear=True):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = watchdog.main()
        return rc, out.getvalue(), err.getvalue(), posts

    def test_main_cooldown_active(self):
        class Boom:
            def __init__(self, *a, **k):
                raise AssertionError("client must not be created")
        alert = {"last_alert": int(FakeTime.NOW) - 60}
        self.write_state({"subs": [111], "last_run": 0})
        self.alert_path.write_text(json.dumps(alert), encoding="utf-8")
        out = io.StringIO()
        with mock.patch.object(watchdog, "time", FakeTime), \
                mock.patch.object(watchdog, "httpx", mock.Mock(Client=Boom)), \
                contextlib.redirect_stdout(out):
            rc = watchdog.main()
        self.assertEqual(rc, 0)
        self.assertIn("cooldown active", out.getvalue())

    def test_main_all_paused_is_quiet(self):
        rc, out, _, posts = self.run_main({"subs": [], "paused": True})
        self.assertEqual(rc, 0)
        self.assertIn("all subscribers paused", out)
        self.assertEqual(posts.posts, [])

    def test_main_bot_alive_is_quiet(self):
        rc, out, _, posts = self.run_main({"subs": [111], "last_run": 5},
                                          alive=True)
        self.assertEqual(rc, 0)
        self.assertIn("bot alive", out)
        self.assertEqual(posts.posts, [])

    def test_main_no_token_is_quiet(self):
        rc, out, _, posts = self.run_main({"subs": [111], "last_run": 0},
                                          env_token=None)
        self.assertEqual(rc, 0)
        self.assertIn("no token or no subscribers", out)
        self.assertEqual(posts.posts, [])

    def test_main_stale_state_alert(self):
        rc, out, _, posts = self.run_main(
            {"subs": [111, 222], "last_run": 0}, age=3600)
        self.assertEqual(rc, 0)
        self.assertEqual(len(posts.posts), 2)
        url, payload = posts.posts[0]
        self.assertIn("/sendMessage", url)
        self.assertEqual(payload["chat_id"], 111)
        self.assertIn("state.json не обновлялся 60 мин.", payload["text"])
        self.assertEqual(payload["parse_mode"], "HTML")
        alert = json.loads(self.alert_path.read_text(encoding="utf-8"))
        self.assertEqual(alert["last_alert"], int(FakeTime.NOW))
        self.assertIn("alert sent to 2 chat(s)", out)

    def test_main_silence_alert_when_state_fresh(self):
        rc, _, _, posts = self.run_main({"subs": [111], "last_run": 0}, age=600)
        self.assertEqual(rc, 0)
        _, payload = posts.posts[0]
        self.assertIn("Бот молчит больше 2 часов", payload["text"])

    def test_main_send_failure_returns_1_without_alert_file(self):
        class FailingClient(self.FakeClient):
            def post(self, url, json=None, timeout=None, **kwargs):
                return httpx.Response(500, json={"ok": False})

        client = FailingClient([])
        rc, out, err, _ = self.run_main({"subs": [111], "last_run": 0},
                                        posts=client)
        self.assertEqual(rc, 1)
        self.assertFalse(self.alert_path.exists())
        self.assertIn("send failed", err)

    def test_main_send_exception_keeps_going(self):
        class FlakyClient(self.FakeClient):
            def post(self, url, json=None, timeout=None, **kwargs):
                self.posts.append((url, json))
                if json["chat_id"] == 111:
                    raise RuntimeError("net down")
                return httpx.Response(200, json={"ok": True})

        client = FlakyClient([])
        rc, out, err, _ = self.run_main({"subs": [111, 222], "last_run": 0},
                                        posts=client)
        self.assertEqual(rc, 0)
        self.assertEqual(len(client.posts), 2)
        self.assertIn("send error", err)
        self.assertTrue(self.alert_path.exists())


if __name__ == "__main__":
    unittest.main()
