"""Watchdog core: state reader, owner chats, bot state, restarts."""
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
        env = dict(os.environ)
        env.pop("OWNER_ID", None)
        env.pop("OWNER_IDS", None)
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(watchdog.owner_chats({"subs": [111, 222]}), [111])
            self.assertEqual(
                watchdog.owner_chats({"subs": [111, 222], "owner_id": 222}),
                [222])
            self.assertEqual(
                watchdog.owner_chats({"subs": ["x", "333"],
                                      "owner_id": "333"}), [333])
            self.assertEqual(watchdog.owner_chats({"subs": []}), [])
        with mock.patch.dict(os.environ, {"OWNER_ID": "5",
                                          "OWNER_IDS": "6, 7"},
                             clear=True):
            self.assertEqual(
                watchdog.owner_chats({"subs": [111], "owner_id": 111}),
                [5, 6, 7])

    def test_read_state(self):
        self.assertEqual(watchdog.read_state(), ({}, "state.json не найден"))
        self.state_path.write_text("{broken", encoding="utf-8")
        st, problem = watchdog.read_state()
        self.assertEqual(st, {})
        self.assertIn("не JSON", problem)
        self.write_state([1, 2])
        self.assertIn("не объект", watchdog.read_state()[1])
        self.write_state({})
        self.assertIn("пустой", watchdog.read_state()[1])
        self.write_state({"subs": [111]})
        self.assertEqual(watchdog.read_state(), ({"subs": [111]}, ""))
        self.write_state({"owner_id": 111})
        self.assertEqual(watchdog.read_state()[1], "")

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

    def test_bot_state_hung_prefers_in_progress_run(self):
        now = 1_800_000_000.0
        old_run = _iso(now - 3 * 3600)
        info = self._state({"workflow_runs": [
            {"id": 90, "status": "pending", "run_started_at": old_run},
            {"id": 91, "status": "in_progress", "run_started_at": old_run}]},
            now=now)
        self.assertEqual(info["reason"], "hung")
        self.assertEqual(info["run_id"], 91)

    def test_bot_state_failing_series(self):
        now = 1_800_000_000.0
        runs = [{"status": "completed", "conclusion": "failure",
                 "updated_at": _iso(now - 60 * (i + 1))} for i in range(3)]
        info = self._state({"workflow_runs": runs}, now=now)
        self.assertEqual(info["reason"], "failing")
        self.assertFalse(info["alive"])
        self.assertEqual(info["failures"], 3)
        # Only 2 failures in the window: not "failing".
        info = self._state({"workflow_runs": runs[:2]}, now=now)
        self.assertEqual(info["reason"], "offline")
        self.assertEqual(info["failures"], 2)
        # Old failures outside 30 minutes do not count.
        old = _iso(now - 3 * 3600)
        runs = [{"status": "completed", "conclusion": "timed_out",
                 "updated_at": old} for _ in range(5)]
        info = self._state({"workflow_runs": runs}, now=now)
        self.assertEqual(info["reason"], "offline")
        self.assertEqual(info["failures"], 0)
        # A fresh last_run still means alive even after failures.
        info = self._state({"workflow_runs": runs}, now=now,
                           last_run=int(now - 60))
        self.assertEqual(info["reason"], "fresh")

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

    def test_restart_calls_api(self):
        seen = []

        def handler(request):
            seen.append((request.method, str(request.url),
                         request.headers.get("Authorization")))
            if request.url.path.endswith("/cancel"):
                return httpx.Response(202, json={})
            return httpx.Response(204)

        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "tok"}, clear=False):
            with httpx.Client(transport=httpx.MockTransport(handler)) as http:
                ok = watchdog.restart_bot(http, 321)
        self.assertTrue(ok)
        self.assertEqual(seen[0][1],
                         watchdog.REPO_API + "/actions/runs/321/cancel")
        self.assertEqual(
            seen[1][1],
            watchdog.REPO_API + "/actions/workflows/flatbot.yml/dispatches")
        self.assertTrue(all(item[2] == "Bearer tok" for item in seen))
        # Without run_id only the dispatch is sent.
        seen.clear()
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "tok"}, clear=False):
            with httpx.Client(transport=httpx.MockTransport(handler)) as http:
                self.assertTrue(watchdog.restart_bot(http))
        self.assertEqual(len(seen), 1)
        self.assertIn("/dispatches", seen[0][1])

    def test_restart_errors_return_false(self):
        def handler(request):
            return httpx.Response(500, json={})

        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "tok"}, clear=False):
            with httpx.Client(transport=httpx.MockTransport(handler)) as http:
                self.assertFalse(watchdog.restart_bot(http, 321))
        env = dict(os.environ)
        env.pop("GITHUB_TOKEN", None)
        with mock.patch.dict(os.environ, env, clear=True):
            with httpx.Client(transport=httpx.MockTransport(handler)) as http:
                self.assertFalse(watchdog.restart_bot(http, 321))


if __name__ == "__main__":
    unittest.main()
