"""Daily digest, reminders and the first-scan digest."""
import asyncio
import time
import unittest
from datetime import datetime
from unittest import mock

from support import BotCase, mkad, mkst, row_of

import wbsbot.digest as digest_mod
from wbsbot.digest import maybe_send_daily, maybe_send_reminders, send_digest
from wbsbot.settings import BERLIN_TZ


class FakeAsync:
    @staticmethod
    async def sleep(_seconds):
        return None


class DigestTests(BotCase):
    def setUp(self):
        super().setUp()
        self.sleep_patch = mock.patch.object(digest_mod, "asyncio", FakeAsync)
        self.sleep_patch.start()
        self.addCleanup(self.sleep_patch.stop)

    def _row(self, key="portal:howoge:1", added=None, **extra):
        ad = mkad(key, "howoge", f"https://www.howoge.de/x/{key.rsplit(':', 1)[-1]}",
                  street=f"Weg {key.rsplit(':', 1)[-1]}", price=500, size=40.0,
                  rooms=2.0, district="Lichtenberg")
        ts = int(time.time()) if added is None else added
        return row_of(ad, ts=ts, added=ts, **extra)

    def test_send_digest_once(self):
        st = mkst()
        row = self._row()
        st["listings"][row["key"]] = row
        n = asyncio.run(send_digest(None, self.cfg, st))
        self.assertTrue(st["ibw_digest_sent"])
        self.assertGreaterEqual(n, 2)
        cids = {c[0] for c in self.sent}
        self.assertEqual(cids, {111, 222})
        text = self.sent[0][1]
        self.assertIn("Первый полный скан завершён", text)
        self.assertIn("1.", text)  # one matching flat

    def test_send_digest_skips_empty_catalog(self):
        st = mkst()
        n = asyncio.run(send_digest(None, self.cfg, st))
        self.assertEqual(n, 0)
        self.assertEqual(self.sent, [])
        self.assertTrue(st["ibw_digest_sent"])

    def test_reminders_sent_once_and_skip_applied(self):
        st = mkst()
        old = int(time.time()) - 13 * 3600
        row = self._row(added=old)
        st["listings"][row["key"]] = row
        st["applied_by_user"]["111"] = {row["key"]: old}
        n = asyncio.run(maybe_send_reminders(None, self.cfg, st))
        self.assertEqual(n, 1)
        self.assertEqual([c[0] for c in self.sent], [222])
        self.assertIn("Напоминание", self.sent[0][1])
        self.assertIn("Напоминание", self.sent[0][1])
        n = asyncio.run(maybe_send_reminders(None, self.cfg, st))
        self.assertEqual(n, 0)
        self.assertEqual(len(self.sent), 1)

    def test_reminders_skip_fresh_and_paused(self):
        st = mkst()
        fresh = self._row(added=int(time.time()))
        st["listings"][fresh["key"]] = fresh
        self.assertEqual(asyncio.run(maybe_send_reminders(None, self.cfg, st)), 0)
        old = int(time.time()) - 13 * 3600
        stale = self._row(key="portal:howoge:2", added=old)
        st["listings"][stale["key"]] = stale
        st["users"]["111"]["paused"] = True
        st["users"]["222"]["paused"] = True
        self.assertEqual(asyncio.run(maybe_send_reminders(None, self.cfg, st)), 0)

    def test_reminders_disabled_with_zero_hours(self):
        st = mkst()
        old = int(time.time()) - 13 * 3600
        row = self._row(added=old)
        st["listings"][row["key"]] = row
        for uid in ("111", "222"):
            st["users"][uid]["apply_remind_hours"] = 0
        self.assertEqual(asyncio.run(maybe_send_reminders(None, self.cfg, st)), 0)

    def test_daily_summary_uses_berlin_hour_and_sends_once(self):
        now = datetime.now(BERLIN_TZ)
        day = now.strftime("%Y-%m-%d")
        st = mkst(day_stats={day: {"new": 3}})
        row = self._row(added=int(time.time()))
        st["listings"][row["key"]] = row
        for uid in ("111", "222"):
            st["users"][uid]["daily_summary_hour"] = 0
        n = asyncio.run(maybe_send_daily(None, self.cfg, st))
        self.assertEqual(n, 2)
        cids = {c[0] for c in self.sent}
        self.assertEqual(cids, {111, 222})
        text = self.sent[0][1]
        self.assertIn("Итог дня", text)
        self.assertIn("Новых квартир: 3", text)
        self.assertNotIn("Снято с сайта", text)
        self.assertIn("Wohnung Test", text)
        self.assertEqual(st["users"]["111"]["summary_day"], day)
        n = asyncio.run(maybe_send_daily(None, self.cfg, st))
        self.assertEqual(n, 0)

    def test_daily_summary_skips_before_hour_and_disabled(self):
        st = mkst()
        row = self._row()
        st["listings"][row["key"]] = row
        st["users"]["111"]["daily_summary_hour"] = 24  # always in the future
        st["users"]["222"]["daily_summary_hour"] = -1  # disabled
        self.assertEqual(asyncio.run(maybe_send_daily(None, self.cfg, st)), 0)

    def test_daily_summary_no_subscribers(self):
        st = mkst(users=())
        self.assertEqual(asyncio.run(maybe_send_daily(None, self.cfg, st)), 0)

    def test_daily_summary_marks_day_only_after_successful_send(self):
        now = datetime.now(BERLIN_TZ)
        day = now.strftime("%Y-%m-%d")
        st = mkst(day_stats={day: {"new": 1}})
        row = self._row(added=int(time.time()))
        st["listings"][row["key"]] = row
        for uid in ("222",):
            st["users"][uid]["daily_summary_hour"] = 0
        st["users"]["111"]["daily_summary_hour"] = -1

        async def failing_send(http, cfg, cid, text, reply_markup=None):
            return False

        with mock.patch.object(digest_mod, "send", failing_send):
            n = asyncio.run(maybe_send_daily(None, self.cfg, st))
        self.assertEqual(n, 0)
        self.assertIsNone(st["users"]["222"].get("summary_day"))
        # Next attempt after a successful send marks the day.
        n = asyncio.run(maybe_send_daily(None, self.cfg, st))
        self.assertEqual(n, 1)
        self.assertEqual(st["users"]["222"].get("summary_day"), day)

    def test_reminders_mark_only_after_successful_send(self):
        st = mkst()
        old = int(time.time()) - 13 * 3600
        row = self._row(added=old)
        st["listings"][row["key"]] = row

        async def failing_send(http, cfg, cid, text, reply_markup=None):
            return False

        with mock.patch.object(digest_mod, "send", failing_send):
            n = asyncio.run(maybe_send_reminders(None, self.cfg, st))
        self.assertEqual(n, 0)
        self.assertFalse(any((st.get("reminded_by_user") or {}).values()))
        n = asyncio.run(maybe_send_reminders(None, self.cfg, st))
        self.assertEqual(n, 2)
        self.assertEqual(set(st["reminded_by_user"]), {"111", "222"})


if __name__ == "__main__":
    unittest.main()
