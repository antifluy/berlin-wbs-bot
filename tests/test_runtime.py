"""one_pass and the long loop: errors never stop the bot, state is saved."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

import portals
import wbsbot.runtime as runtime
from support import mkcfg, mkst
from wbsbot.runtime import loop_mode, one_pass


class FakeAsyncClient:
    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeTime:
    def __init__(self):
        self.now = 1_000_000.0

    def time(self):
        return self.now


class RuntimeBase(unittest.TestCase):
    def setUp(self):
        self.cfg = mkcfg()
        self.cfg["poll_interval_sec"] = 120
        self.st = mkst()
        self.saved = []
        self.cycle_calls = []
        self.reminder_calls = []
        self.daily_calls = []
        self.size_calls = []
        self.clock = FakeTime()
        self.poll_impl = None
        self.cycle_impl = None
        self.reminders_impl = None
        self.size_impl = None
        self._patches = []
        self.patch(runtime, "httpx", SimpleNamespace(
            AsyncClient=FakeAsyncClient, Timeout=lambda *a, **k: None))
        self.patch(runtime, "time", self.clock)
        self.patch(runtime, "setup_logging", lambda: None)
        self.patch(runtime, "load_config", lambda: self.cfg)
        self.patch(runtime, "load_state", lambda: self.st)
        self.patch(runtime, "save_state", lambda st: self.saved.append(st))
        self.patch(runtime, "register_commands", self.fake_register)
        self.patch(runtime, "poll_updates", self.fake_poll)
        self.patch(runtime, "run_cycle", self.fake_cycle)
        self.patch(runtime, "maybe_send_reminders", self.fake_reminders)
        self.patch(runtime, "maybe_send_daily", self.fake_daily)
        self.patch(runtime, "check_state_size", self.fake_size)
        self.patch(portals, "apply_toggles", lambda st: [])

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()

    def patch(self, obj, name, value):
        p = mock.patch.object(obj, name, value)
        p.start()
        self._patches.append(p)

    async def fake_register(self, http, cfg):
        return None

    async def fake_poll(self, http, cfg, st, wait=0):
        if self.poll_impl:
            return await self.poll_impl(http, cfg, st, wait)
        return False

    async def fake_cycle(self, http, cfg, st, dl):
        self.cycle_calls.append(self.clock.now)
        if self.cycle_impl:
            return await self.cycle_impl(http, cfg, st, dl)
        return 0

    async def fake_reminders(self, http, cfg, st):
        self.reminder_calls.append(st)
        if self.reminders_impl:
            return await self.reminders_impl(http, cfg, st)
        return 0

    async def fake_daily(self, http, cfg, st):
        self.daily_calls.append(st)
        return 0

    async def fake_size(self, http, cfg, st):
        self.size_calls.append(st)
        if self.size_impl:
            return await self.size_impl(http, cfg, st)
        return 0


class OnePassTests(RuntimeBase):
    def test_one_pass_runs_cycle_for_active_users(self):
        asyncio.run(one_pass())
        self.assertEqual(len(self.cycle_calls), 1)
        self.assertEqual(len(self.reminder_calls), 1)
        self.assertTrue(self.saved)
        self.assertEqual(self.st["last_run"], 1_000_000)
        self.assertEqual(len(self.size_calls), 1)

    def test_one_pass_skips_cycle_when_all_paused(self):
        for uid in ("111", "222"):
            self.st["users"][uid]["paused"] = True
        asyncio.run(one_pass())
        self.assertEqual(self.cycle_calls, [])
        self.assertEqual(self.saved[-1]["last_run"], 1_000_000)
        self.assertEqual(len(self.size_calls), 1)

    def test_one_pass_forced_cycle_when_all_paused(self):
        for uid in ("111", "222"):
            self.st["users"][uid]["paused"] = True

        async def poll(http, cfg, st, wait=0):
            return True

        self.poll_impl = poll
        asyncio.run(one_pass())
        self.assertEqual(len(self.cycle_calls), 1)
        self.assertEqual(len(self.reminder_calls), 1)

    def test_one_pass_survives_reminder_and_size_errors(self):
        async def bad_reminders(http, cfg, st):
            raise RuntimeError("reminders down")

        async def bad_size(http, cfg, st):
            raise RuntimeError("stat down")

        self.reminders_impl = bad_reminders
        self.size_impl = bad_size
        with self.assertLogs("flatbot", level="ERROR") as logs:
            asyncio.run(one_pass())
        text = "\n".join(logs.output)
        self.assertIn("reminders failed", text)
        self.assertIn("state size check failed", text)
        self.assertIn("reminders down", text)
        self.assertIn("stat down", text)
        self.assertEqual(len(self.cycle_calls), 1)
        self.assertTrue(self.saved)


class LoopTests(RuntimeBase):
    def setUp(self):
        super().setUp()
        self.patch(runtime, "LOOP_MAX_SEC", 100)
        self.patch(runtime, "LOOP_POLL_WAIT", 1)

    def test_loop_ends_by_max_and_saves(self):
        async def poll(http, cfg, st, wait=0):
            await asyncio.sleep(0)
            self.clock.now += 60
            st["offset"] = int(self.clock.now)
            return False

        self.poll_impl = poll
        with self.assertLogs("flatbot", level="INFO") as logs:
            asyncio.run(loop_mode())
        text = "\n".join(logs.output)
        self.assertIn("loop start", text)
        self.assertIn("loop end", text)
        self.assertIn("cycle done: pushed 0", text)
        self.assertGreaterEqual(len(self.cycle_calls), 1)
        self.assertTrue(self.saved)
        self.assertGreater(self.st["offset"], 0)
        self.assertEqual(len(self.size_calls), len(self.saved))

    def test_loop_survives_poll_and_cycle_errors(self):
        poll_calls = []

        async def poll(http, cfg, st, wait=0):
            poll_calls.append(1)
            if len(poll_calls) == 1:
                raise RuntimeError("telegram down")
            await asyncio.sleep(0)
            self.clock.now += 40
            return False

        async def cycle(http, cfg, st, dl):
            self.cycle_calls.append(self.clock.now)
            raise RuntimeError("cycle boom")

        self.poll_impl = poll
        self.cycle_impl = cycle
        with self.assertLogs("flatbot", level="ERROR") as logs:
            asyncio.run(loop_mode())
        text = "\n".join(logs.output)
        self.assertIn("poll failed", text)
        self.assertIn("cycle failed", text)
        self.assertIn("cycle boom", text)
        self.assertTrue(self.saved)
        self.assertEqual(len(self.size_calls), len(self.saved))

    def test_loop_priority_users_get_cycle_within_a_minute(self):
        for uid in ("111", "222"):
            self.st["users"][uid]["filters"]["priority_districts"] = ["Mitte"]

        async def poll(http, cfg, st, wait=0):
            await asyncio.sleep(0)
            self.clock.now += 10
            return False

        self.poll_impl = poll
        asyncio.run(loop_mode())
        self.assertGreaterEqual(len(self.cycle_calls), 2)
        self.assertLessEqual(self.cycle_calls[1] - self.cycle_calls[0], 70)

    def test_loop_without_priority_waits_poll_interval(self):
        async def poll(http, cfg, st, wait=0):
            await asyncio.sleep(0)
            self.clock.now += 10
            return False

        self.poll_impl = poll
        asyncio.run(loop_mode())
        self.assertEqual(len(self.cycle_calls), 1)

    def test_loop_forced_now_runs_cycle_when_paused(self):
        for uid in ("111", "222"):
            self.st["users"][uid]["paused"] = True
        calls = []

        async def poll(http, cfg, st, wait=0):
            calls.append(1)
            await asyncio.sleep(0)
            self.clock.now += 40
            return len(calls) == 1

        self.poll_impl = poll
        asyncio.run(loop_mode())
        self.assertEqual(len(self.cycle_calls), 1)

    def test_loop_waits_for_running_cycle_at_end(self):
        async def poll(http, cfg, st, wait=0):
            await asyncio.sleep(0)
            self.clock.now += 35
            return False

        async def slow_cycle(http, cfg, st, dl):
            await asyncio.sleep(0.02)
            return 7

        self.poll_impl = poll
        self.cycle_impl = slow_cycle
        asyncio.run(loop_mode())
        self.assertEqual(len(self.cycle_calls), 1)
        self.assertTrue(self.saved)
        self.assertEqual(self.st["last_run"], 1_000_035)


if __name__ == "__main__":
    unittest.main()
