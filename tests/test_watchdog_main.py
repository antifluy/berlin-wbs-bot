"""Watchdog main(): alerts, restarts and per-kind cooldowns."""
import contextlib
import datetime as dt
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


class WatchdogMainTests(unittest.TestCase):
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

def run_main(self, state=None, posts=None, env_token="1:test", alive=False,
             age=600, alert=None, info=None, gh_token=None, raw=None,
             env_extra=None):
    if raw is not None:
        self.state_path.write_text(raw, encoding="utf-8")
    elif state is not None:
        self.write_state(state)
    if alert is not None:
        self.alert_path.write_text(json.dumps(alert), encoding="utf-8")
    posts = posts if posts is not None else self.FakeClient([])
    if info is None:
        info = ({"alive": True, "reason": "fresh", "run_id": None,
                 "cycle_age": None, "failures": 0} if alive else
                {"alive": False, "reason": "offline", "run_id": None,
                 "cycle_age": None, "failures": 0})

    class FakeHttpx:
        @staticmethod
        def Client(*args, **kwargs):
            return posts

    env = dict(os.environ)
    for name in ("BOT_TOKEN", "GITHUB_TOKEN", "OWNER_ID", "OWNER_IDS"):
        env.pop(name, None)
    if env_token is not None:
        env["BOT_TOKEN"] = env_token
    if gh_token is not None:
        env["GITHUB_TOKEN"] = gh_token
    if env_extra:
        env.update(env_extra)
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

def test_main_alive_is_quiet(self):
    rc, out, _, posts = self.run_main({"subs": [111], "last_run": 5},
                                      alive=True)
    self.assertEqual(rc, 0)
    self.assertIn("bot alive", out)
    self.assertEqual(posts.posts, [])

def test_main_alive_but_stale_state_alerts_owner(self):
    rc, out, _, posts = self.run_main(
        {"subs": [111, 222], "owner_id": 111, "last_run": 5},
        alive=True, age=3600)
    self.assertEqual(rc, 0)
    self.assertEqual(len(posts.posts), 1)
    url, payload = posts.posts[0]
    self.assertIn("/sendMessage", url)
    self.assertEqual(payload["chat_id"], 111)
    self.assertIn("Бот работает, но state.json не сохраняется 60 мин.",
                  payload["text"])
    alert = json.loads(self.alert_path.read_text(encoding="utf-8"))
    self.assertEqual(alert["kinds"]["state"], int(FakeTime.NOW))

def test_main_broken_state_alerts_owner_from_env(self):
    rc, out, _, posts = self.run_main(
        raw="{broken", env_extra={"OWNER_ID": "999"})
    self.assertEqual(rc, 0)
    self.assertEqual(len(posts.posts), 1)
    url, payload = posts.posts[0]
    self.assertIn("/sendMessage", url)
    self.assertEqual(payload["chat_id"], 999)
    self.assertIn("state.json повреждён", payload["text"])
    alert = json.loads(self.alert_path.read_text(encoding="utf-8"))
    self.assertEqual(alert["kinds"]["state"], int(FakeTime.NOW))

def test_main_empty_state_is_reported_as_problem(self):
    rc, out, _, posts = self.run_main({"subs": [], "paused": True})
    self.assertEqual(rc, 0)
    self.assertIn("state problem", out)
    self.assertEqual(posts.posts, [])

def test_main_all_paused_is_quiet(self):
    rc, out, _, posts = self.run_main({"subs": [111], "paused": True})
    self.assertEqual(rc, 0)
    self.assertIn("all subscribers paused", out)
    self.assertEqual(posts.posts, [])

def test_main_no_token_is_quiet(self):
    rc, out, _, posts = self.run_main(
        {"subs": [111], "owner_id": 111, "last_run": 0},
        env_token=None)
    self.assertEqual(rc, 0)
    self.assertIn("no BOT_TOKEN", out)
    self.assertEqual(posts.posts, [])

def test_main_cooldown_is_per_kind(self):
    alert = {"kinds": {"offline": int(FakeTime.NOW) - 60}}
    rc, out, _, posts = self.run_main(
        {"subs": [111], "owner_id": 111, "last_run": 0}, alert=alert)
    self.assertEqual(rc, 0)
    self.assertIn("alert 'offline' in cooldown", out)
    self.assertEqual(posts.posts, [])
    # Another kind is still allowed: cooldown does not block all alerts.
    alert = {"kinds": {"hung": int(FakeTime.NOW) - 60}}
    rc, out, _, posts = self.run_main(
        {"subs": [111], "owner_id": 111, "last_run": 0},
        alive=True, age=3600, alert=alert)
    self.assertEqual(rc, 0)
    self.assertEqual(len(posts.posts), 1)
    self.assertIn("state.json не сохраняется", posts.posts[0][1]["text"])

def test_main_legacy_last_alert_blocks_alerts(self):
    alert = {"last_alert": int(FakeTime.NOW) - 60}
    rc, out, _, posts = self.run_main(
        {"subs": [111], "owner_id": 111, "last_run": 0}, alert=alert)
    self.assertEqual(rc, 0)
    self.assertIn("in cooldown", out)
    self.assertEqual(posts.posts, [])

def test_main_hung_with_stale_state_alerts_owner_only(self):
    info = {"alive": False, "reason": "hung", "run_id": 555,
            "cycle_age": 7200, "failures": 0}
    rc, out, _, posts = self.run_main(
        {"subs": [111, 222], "owner_id": 111, "last_run": 0},
        info=info, age=3600)
    self.assertEqual(rc, 0)
    self.assertEqual(len(posts.posts), 1)
    url, payload = posts.posts[0]
    self.assertIn("/sendMessage", url)
    self.assertEqual(payload["chat_id"], 111)
    self.assertIn("state.json не сохраняется 60 мин.", payload["text"])
    self.assertIn("Перезапуск не делаю", payload["text"])
    self.assertIn("alert 'hung' sent to 1 chat(s)", out)

def test_main_hung_restarts_and_alerts_owner(self):
    info = {"alive": False, "reason": "hung", "run_id": 555,
            "cycle_age": 7200, "failures": 0}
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
    self.assertEqual(alert["kinds"]["hung"], int(FakeTime.NOW))
    self.assertEqual(alert["last_restart"], int(FakeTime.NOW))

def test_main_hung_restart_respects_cooldown(self):
    info = {"alive": False, "reason": "hung", "run_id": 555,
            "cycle_age": 7200, "failures": 0}
    alert = {"last_restart": int(FakeTime.NOW) - 60}
    rc, out, _, posts = self.run_main(
        {"subs": [111], "owner_id": 111, "last_run": 0},
        info=info, age=120, alert=alert)
    self.assertEqual(rc, 0)
    self.assertEqual(len(posts.posts), 1)
    url, payload = posts.posts[0]
    self.assertIn("/sendMessage", url)
    self.assertIn("Перезапустить не удалось", payload["text"])
    saved = json.loads(self.alert_path.read_text(encoding="utf-8"))
    self.assertEqual(saved["last_restart"], alert["last_restart"])

def test_main_restart_still_saved_when_alert_in_cooldown(self):
    info = {"alive": False, "reason": "hung", "run_id": 555,
            "cycle_age": 7200, "failures": 0}
    alert = {"kinds": {"hung": int(FakeTime.NOW) - 60}}
    rc, out, _, posts = self.run_main(
        {"subs": [111], "owner_id": 111, "last_run": 0},
        info=info, age=120, alert=alert, gh_token="tok")
    self.assertEqual(rc, 0)
    urls = [u for u, _ in posts.posts]
    self.assertEqual(len(urls), 2)
    self.assertIn("/cancel", urls[0])
    self.assertIn("/dispatches", urls[1])
    saved = json.loads(self.alert_path.read_text(encoding="utf-8"))
    self.assertEqual(saved["last_restart"], int(FakeTime.NOW))

def test_main_failing_alerts_owner(self):
    info = {"alive": False, "reason": "failing", "run_id": None,
            "cycle_age": None, "failures": 4}
    rc, out, _, posts = self.run_main(
        {"subs": [111, 222], "owner_id": 222, "last_run": 0}, info=info)
    self.assertEqual(rc, 0)
    self.assertEqual(len(posts.posts), 1)
    payload = posts.posts[0][1]
    self.assertEqual(payload["chat_id"], 222)
    self.assertIn("падают подряд: 4 за 30 мин", payload["text"])

def test_main_offline_restart_success_alerts_owner(self):
    rc, out, _, posts = self.run_main(
        {"subs": [111, 222], "owner_id": 111, "last_run": 0},
        gh_token="tok")
    self.assertEqual(rc, 0)
    urls = [u for u, _ in posts.posts]
    self.assertEqual(len(urls), 2)
    self.assertIn("/dispatches", urls[0])
    self.assertIn("/sendMessage", urls[1])
    payload = posts.posts[1][1]
    self.assertEqual(payload["chat_id"], 111)
    self.assertIn("запущен заново", payload["text"])
    alert = json.loads(self.alert_path.read_text(encoding="utf-8"))
    self.assertEqual(alert["last_restart"], int(FakeTime.NOW))
    self.assertEqual(alert["kinds"]["offline"], int(FakeTime.NOW))

def test_main_silence_alert_goes_to_all_subscribers(self):
    rc, _, _, posts = self.run_main({"subs": [111, 222], "last_run": 0},
                                    age=600)
    self.assertEqual(rc, 0)
    self.assertEqual([p[1]["chat_id"] for p in posts.posts], [111, 222])
    _, payload = posts.posts[0]
    self.assertIn("Бот молчит больше 2 часов", payload["text"])
    self.assertIn("квартиры снова начнут приходить", payload["text"])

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
    alert = json.loads(self.alert_path.read_text(encoding="utf-8"))
    self.assertEqual(alert["kinds"]["offline"], int(FakeTime.NOW))


if __name__ == "__main__":
    unittest.main()
