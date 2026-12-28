"""Silence watchdog: alive checks, hung runs, cooldown, owner alerts."""
import contextlib
import datetime as dt
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

import watchdog


def _iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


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

    def test_owner_chats(self):
        self.assertEqual(watchdog.owner_chats({"subs": [111, 222]}), [111])
        self.assertEqual(
            watchdog.owner_chats({"subs": [111, 222], "owner_id": 222}), [222])
        self.assertEqual(
            watchdog.owner_chats({"subs": ["x", "333"], "owner_id": "333"}),
            [333])
        self.assertEqual(watchdog.owner_chats({"subs": []}), [])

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

    def _state(self, payload, status=200, now=1_800_000_000.0, last_run=0):
        def handler(request):
            return httpx.Response(status, json=payload)

        env = dict(os.environ)
        env.pop("GITHUB_TOKEN", None)
        with mock.patch.dict(os.environ, env, clear=True):
            with httpx.Client(transport=httpx.MockTransport(handler)) as http:
                with contextlib.redirect_stderr(io.StringIO()):
                    return watchdog.bot_state(now, {"last_run": last_run}, http)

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
        now = 1_800_000_000.0
        iso = _iso(now - 600)
        result, _ = self._alive(
            {"workflow_runs": [{"status": "completed", "run_started_at": iso}]},
            now=now)
        self.assertTrue(result)
        old_iso = _iso(now - watchdog.SILENCE_SEC - 60)
        result, _ = self._alive(
            {"workflow_runs": [{"status": "completed", "run_started_at": old_iso}]},
            now=now)
        self.assertFalse(result)

    def test_bot_state_hung_active_run(self):
        now = 1_800_000_000.0
        info = self._state({"workflow_runs": [
            {"id": 77, "status": "in_progress",
             "run_started_at": _iso(now - 2 * 3600 - 60)}]}, now=now)
        self.assertEqual(info["reason"], "hung")
        self.assertFalse(info["alive"])
        self.assertEqual(info["run_id"], 77)
        self.assertGreaterEqual(info["cycle_age"], watchdog.STALE_CYCLE_SEC)

    def test_bot_state_hung_uses_newest_of_last_run_and_run_start(self):
        now = 1_800_000_000.0
        old_run = _iso(now - 3 * 3600)
        # A run that just started gets time to do its first cycle.
        info = self._state({"workflow_runs": [
            {"id": 78, "status": "in_progress",
             "run_started_at": _iso(now - 600)}]},
            now=now, last_run=int(now - 3 * 3600))
        self.assertTrue(info["alive"])
        self.assertEqual(info["reason"], "active")
        # Old run, but cycles happened recently: alive.
        info = self._state({"workflow_runs": [
            {"id": 79, "status": "in_progress", "run_started_at": old_run}]},
            now=now, last_run=int(now - 300))
        self.assertTrue(info["alive"])
        # Active run and no cycles for more than an hour: hung.
        info = self._state({"workflow_runs": [
            {"id": 80, "status": "in_progress", "run_started_at": old_run}]},
            now=now, last_run=int(now - 2 * 3600 - 60))
        self.assertEqual(info["reason"], "hung")
        self.assertEqual(info["cycle_age"], 2 * 3600 + 60)

    def test_state_commit_age(self):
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

    # ---------- restart ----------

    def test_restart_hung_calls_api(self):
        seen = []

        def handler(request):
            seen.append((request.method, str(request.url),
                         request.headers.get("Authorization")))
            if request.url.path.endswith("/cancel"):
                return httpx.Response(202, json={})
            return httpx.Response(204)

        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "tok"}, clear=False):
            with httpx.Client(transport=httpx.MockTransport(handler)) as http:
                ok = watchdog.restart_hung(http, 321)
        self.assertTrue(ok)
        self.assertEqual(seen[0][1],
                         watchdog.REPO_API + "/actions/runs/321/cancel")
        self.assertEqual(
            seen[1][1],
            watchdog.REPO_API + "/actions/workflows/flatbot.yml/dispatches")
        self.assertTrue(all(item[2] == "Bearer tok" for item in seen))

    def test_restart_hung_errors_return_false(self):
        def handler(request):
            return httpx.Response(500, json={})

        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "tok"}, clear=False):
            with httpx.Client(transport=httpx.MockTransport(handler)) as http:
                self.assertFalse(watchdog.restart_hung(http, 321))
        env = dict(os.environ)
        env.pop("GITHUB_TOKEN", None)
        with mock.patch.dict(os.environ, env, clear=True):
            with httpx.Client(transport=httpx.MockTransport(handler)) as http:
                self.assertFalse(watchdog.restart_hung(http, 321))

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
            if "/actions/" in url:
                code = 202 if url.endswith("/cancel") else 204
                return httpx.Response(code, json={})
            return httpx.Response(200, json={"ok": True})

    def run_main(self, state, posts=None, env_token="1:test", alive=False,
                 age=600, alert=None, info=None, gh_token=None):
        self.write_state(state)
        if alert is not None:
            self.alert_path.write_text(json.dumps(alert), encoding="utf-8")
        posts = posts if posts is not None else self.FakeClient([])
        if info is None:
            info = ({"alive": True, "reason": "fresh", "run_id": None,
                     "cycle_age": None} if alive else
                    {"alive": False, "reason": "offline", "run_id": None,
                     "cycle_age": None})

        class FakeHttpx:
            @staticmethod
            def Client(*args, **kwargs):
                return posts

        env = dict(os.environ)
        env.pop("BOT_TOKEN", None)
        env.pop("GITHUB_TOKEN", None)
        if env_token is not None:
            env["BOT_TOKEN"] = env_token
        if gh_token is not None:
            env["GITHUB_TOKEN"] = gh_token
        out = io.StringIO()
        err = io.StringIO()
        with mock.patch.object(watchdog, "time", FakeTime), \
                mock.patch.object(watchdog, "httpx", FakeHttpx), \
                mock.patch.object(watchdog, "bot_state",
                                  lambda now, st, http: info), \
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

    def test_main_hung_with_stale_state_alerts_owner_only(self):
        info = {"alive": False, "reason": "hung", "run_id": 555,
                "cycle_age": 7200}
        rc, out, _, posts = self.run_main(
            {"subs": [111, 222], "owner_id": 111, "last_run": 0},
            info=info, age=3600)
        self.assertEqual(rc, 0)
        self.assertEqual(len(posts.posts), 1)
        url, payload = posts.posts[0]
        self.assertIn("/sendMessage", url)
        self.assertEqual(payload["chat_id"], 111)
        self.assertIn("state.json не сохраняется 60 мин.", payload["text"])
        self.assertIn("alert sent to 1 chat(s)", out)

    def test_main_hung_restarts_and_alerts_owner(self):
        info = {"alive": False, "reason": "hung", "run_id": 555,
                "cycle_age": 7200}
        rc, out, _, posts = self.run_main(
            {"subs": [111, 222], "owner_id": 111, "last_run": 0},
            info=info, age=120, gh_token="tok")
        self.assertEqual(rc, 0)
        urls = [u for u, _ in posts.posts]
        self.assertEqual(len(urls), 3)
        self.assertIn("/actions/runs/555/cancel", urls[0])
        self.assertIn("/actions/workflows/flatbot.yml/dispatches", urls[1])
        self.assertIn("/sendMessage", urls[2])
        payload = posts.posts[2][1]
        self.assertEqual(payload["chat_id"], 111)
        self.assertIn("Бот завис", payload["text"])
        self.assertIn("перезапущен", payload["text"])
        alert = json.loads(self.alert_path.read_text(encoding="utf-8"))
        self.assertEqual(alert["last_alert"], int(FakeTime.NOW))
        self.assertEqual(alert["last_restart"], int(FakeTime.NOW))

    def test_main_hung_restart_respects_cooldown(self):
        info = {"alive": False, "reason": "hung", "run_id": 555,
                "cycle_age": 7200}
        alert = {"last_restart": int(FakeTime.NOW) - 60}
        rc, out, _, posts = self.run_main(
            {"subs": [111], "owner_id": 111, "last_run": 0},
            info=info, age=120, alert=alert)
        self.assertEqual(rc, 0)
        self.assertEqual(len(posts.posts), 1)
        url, payload = posts.posts[0]
        self.assertIn("/sendMessage", url)
        self.assertIn("перезапусти workflow", payload["text"])

    def test_main_silence_alert_goes_to_all_subscribers(self):
        rc, _, _, posts = self.run_main({"subs": [111, 222], "last_run": 0},
                                        age=600)
        self.assertEqual(rc, 0)
        self.assertEqual([p[1]["chat_id"] for p in posts.posts], [111, 222])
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
