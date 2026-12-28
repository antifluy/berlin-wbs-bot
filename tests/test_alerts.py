"""Owner-only technical alerts, cooldowns and the state size warning."""
import asyncio
import contextlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import wbsbot.health as health_mod
from support import BotCase, mkcfg, mkst, patched
from wbsbot.health import (check_state_size, prune_disabled_sources,
                           send_alert, send_owner)


class FakeAsync:
    @staticmethod
    async def sleep(_seconds):
        return None


class FakeClock:
    NOW = 1_000_000.0

    @classmethod
    def time(cls):
        return cls.NOW


class AlertTests(BotCase):
    def setUp(self):
        super().setUp()
        self.cfg = mkcfg()
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patched("asyncio", FakeAsync))
        stack.enter_context(mock.patch.object(health_mod, "time", FakeClock))
        env = dict(os.environ)
        env.pop("OWNER_ID", None)
        env.pop("OWNER_IDS", None)
        stack.enter_context(mock.patch.dict(os.environ, env, clear=True))

    def test_send_alert_goes_to_owner_only(self):
        st = mkst(users=(111, 222), owner_id=111)
        n = asyncio.run(send_alert(None, self.cfg, st, "text", key="k",
                                   cooldown=60))
        self.assertEqual(n, 1)
        self.assertEqual([c for c, _, _ in self.sent], [111])
        self.assertEqual(st["alerts"]["k"], int(FakeClock.NOW))

    def test_send_alert_falls_back_to_all_without_owner(self):
        st = mkst(users=(111, 222))
        n = asyncio.run(send_alert(None, self.cfg, st, "text", key="k",
                                   cooldown=60))
        self.assertEqual(n, 2)
        self.assertEqual([c for c, _, _ in self.sent], [111, 222])

    def test_send_alert_cooldown_and_force(self):
        st = mkst(users=(111, 222), owner_id=111)
        self.assertEqual(asyncio.run(send_alert(None, self.cfg, st, "a",
                                                key="k", cooldown=3600)), 1)
        self.assertEqual(asyncio.run(send_alert(None, self.cfg, st, "b",
                                                key="k", cooldown=3600)), 0)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(asyncio.run(send_alert(None, self.cfg, st, "c",
                                                key="k", cooldown=3600,
                                                force=True)), 1)
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(asyncio.run(send_alert(None, self.cfg, st, "d",
                                                key="other", cooldown=3600)), 1)
        self.assertEqual(len(self.sent), 3)

    def test_cooldown_starts_only_after_successful_send(self):
        async def failing_send(http, cfg, cid, text, reply_markup=None):
            return False

        st = mkst(users=(111,), owner_id=111)
        with mock.patch.object(health_mod, "send", failing_send):
            n = asyncio.run(send_alert(None, self.cfg, st, "a", key="k",
                                       cooldown=3600))
        self.assertEqual(n, 0)
        self.assertNotIn("k", st.get("alerts") or {})
        # The failed send did not start the cooldown: next attempt goes out.
        n = asyncio.run(send_alert(None, self.cfg, st, "a", key="k",
                                   cooldown=3600))
        self.assertEqual(n, 1)
        self.assertEqual(st["alerts"]["k"], int(FakeClock.NOW))

    def test_send_owner_env_fallback(self):
        st = mkst(users=(111, 222), owner_id=111)
        with mock.patch.dict(os.environ, {"OWNER_ID": "999"}):
            n = asyncio.run(send_owner(None, self.cfg, st, "hi"))
        self.assertEqual(n, 2)
        self.assertEqual([c for c, _, _ in self.sent], [111, 999])

    def test_send_alert_env_owner_fallback(self):
        st = mkst(users=(111, 222), owner_id=111)
        with mock.patch.dict(os.environ, {"OWNER_ID": "999"}):
            n = asyncio.run(send_alert(None, self.cfg, st, "text", key="k",
                                       cooldown=60))
        self.assertEqual(n, 2)
        self.assertEqual([c for c, _, _ in self.sent], [111, 999])
        # No owner in state: env OWNER_IDS alone gets the alert.
        self.sent.clear()
        st = mkst(users=(111, 222))
        with mock.patch.dict(os.environ, {"OWNER_IDS": "888,999"}):
            n = asyncio.run(send_alert(None, self.cfg, st, "text", key="k",
                                       cooldown=60))
        self.assertEqual(n, 2)
        self.assertEqual([c for c, _, _ in self.sent], [888, 999])

    def test_send_owner_only(self):
        st = mkst(users=(111, 222), owner_id=111)
        n = asyncio.run(send_owner(None, self.cfg, st, "hi"))
        self.assertEqual(n, 1)
        self.assertEqual([c for c, _, _ in self.sent], [111])
        st = mkst(users=(111, 222))
        self.assertEqual(asyncio.run(send_owner(None, self.cfg, st, "hi")), 0)
        self.assertEqual(len(self.sent), 1)

    def test_check_state_size_warns_owner_once(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "state.json"
        path.write_bytes(b"x" * 100)
        st = mkst(users=(111, 222), owner_id=111)
        with patched("STATE_PATH", path), patched("STATE_SIZE_WARN_BYTES", 10):
            n = asyncio.run(check_state_size(None, self.cfg, st))
            self.assertEqual(n, 1)
            self.assertEqual([c for c, _, _ in self.sent], [111])
            self.assertIn("state.json большой", self.sent[0][1])
            n2 = asyncio.run(check_state_size(None, self.cfg, st))
            self.assertEqual(n2, 0)
            self.assertEqual(len(self.sent), 1)

    def test_check_state_size_quiet_for_small_or_missing_file(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "state.json"
        path.write_bytes(b"x" * 5)
        st = mkst(owner_id=111)
        with patched("STATE_PATH", path), patched("STATE_SIZE_WARN_BYTES", 100):
            self.assertEqual(asyncio.run(check_state_size(None, self.cfg, st)), 0)
        missing = Path(tmp.name) / "missing.json"
        with patched("STATE_PATH", missing), patched("STATE_SIZE_WARN_BYTES", 1):
            self.assertEqual(asyncio.run(check_state_size(None, self.cfg, st)), 0)
        self.assertEqual(self.sent, [])

    def test_prune_disabled_sources(self):
        self.cfg["sources"] = {name: False for name in self.cfg["sources"]}
        st = mkst(owner_id=111)
        st["seen"] = {"wgg:1": 1, "ka:2": 2, "portal:degewo:3": 3}
        st["listings"] = {"wgg:1": {"source": "wggesucht"},
                          "portal:degewo:3": {"source": "degewo"}}
        prune_disabled_sources(st, self.cfg)
        self.assertEqual(set(st["seen"]), {"portal:degewo:3"})
        self.assertEqual(set(st["listings"]), {"portal:degewo:3"})


if __name__ == "__main__":
    unittest.main()
