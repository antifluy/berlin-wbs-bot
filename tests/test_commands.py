"""Text commands and command handlers: /set, /list, /status, /portal, /admin."""
import asyncio
import contextlib
import time
import unittest
from unittest import mock

import wbsbot.catalog as catalog_mod
import wbsbot.commands as commands_mod
from support import BotCase, mkad, mkst, row_of
from wbsbot.handlers import handle_update


class FakeAsync:
    @staticmethod
    async def sleep(_seconds):
        return None


class CommandTests(BotCase):
    def setUp(self):
        super().setUp()
        self.saved = []
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.st = mkst(users=(111, 222), owner_id=111)
        for uid in ("111", "222"):
            self.st["users"][uid]["kb_v"] = 2
            self.st["users"][uid]["tg"] = {"username": "u" + uid,
                                           "first_name": "User" + uid}
        self.stack.enter_context(
            mock.patch.object(catalog_mod, "asyncio", FakeAsync))
        self.stack.enter_context(
            mock.patch.object(commands_mod, "save_config",
                              lambda cfg: self.saved.append(cfg)))

    def last_text(self):
        return self.sent[-1][1]

    def msg(self, text, cid):
        return {"message": {"chat": {"id": cid},
                            "from": {"id": cid, "username": "u", "first_name": "U"},
                            "text": text}}

    # ---------- cmd_set ----------

    def test_set_usage_and_unknown_key(self):
        asyncio.run(commands_mod.cmd_set(None, self.cfg, 111, "", self.st))
        self.assertIn("Формат", self.last_text())
        asyncio.run(commands_mod.cmd_set(None, self.cfg, 111, "nope.key 1", self.st))
        self.assertIn("Можно:", self.last_text())
        self.assertIn("filters.max_rent_warm", self.last_text())

    def test_set_bad_value(self):
        asyncio.run(commands_mod.cmd_set(None, self.cfg, 111,
                                         "filters.max_rent_warm abc", self.st))
        self.assertIn("Не понял значение", self.last_text())
        self.assertEqual(self.cfg["filters"]["max_rent_warm"], 700)

    def test_set_personal_filter(self):
        asyncio.run(handle_update(None, self.cfg, self.st,
                                  self.msg("/set filters.max_rent_warm 650", 111)))
        self.assertIn("только для тебя", self.last_text())
        self.assertEqual(self.st["users"]["111"]["filters"]["max_rent_warm"], 650)
        self.assertEqual(self.cfg["filters"]["max_rent_warm"], 700)
        self.assertEqual(self.st["users"]["222"]["filters"]["max_rent_warm"], 700)

    def test_set_global_setting_owner_only(self):
        asyncio.run(commands_mod.cmd_set(None, self.cfg, 222,
                                         "poll_interval_sec 300", self.st))
        self.assertIn("только владелец", self.last_text())
        self.assertEqual(self.cfg["poll_interval_sec"], 120)
        asyncio.run(commands_mod.cmd_set(None, self.cfg, 111,
                                         "poll_interval_sec 300", self.st))
        self.assertEqual(self.cfg["poll_interval_sec"], 300)
        self.assertEqual(len(self.saved), 1)

    def test_personal_set_does_not_leak_into_shared_cfg(self):
        self.st["users"]["111"]["filters"]["max_rent_warm"] = 500
        self.st["users"]["222"]["filters"]["max_rent_warm"] = 550
        self.st["users"]["111"]["wbs_level"] = 140
        self.cfg["wbs_level"] = 100
        self.cfg["filters"]["max_rent_warm"] = 700
        before_hh = self.cfg.get("household_size")
        # /set is always called with the global cfg.
        asyncio.run(commands_mod.cmd_set(None, self.cfg, 111,
                                         "household_size 3", self.st))
        self.assertEqual(self.st["users"]["111"]["household_size"], 3)
        self.assertIn("только для тебя", self.last_text())
        # Other personal fields of the user and the shared cfg stay untouched.
        self.assertEqual(self.cfg["wbs_level"], 100)
        self.assertEqual(self.cfg["filters"]["max_rent_warm"], 700)
        self.assertEqual(self.cfg.get("household_size"), before_hh)
        self.assertEqual(self.st["users"]["222"]["filters"]["max_rent_warm"], 550)

    def test_set_global_setting_without_state_is_rejected(self):
        asyncio.run(commands_mod.cmd_set(None, self.cfg, 222,
                                         "poll_interval_sec 300", None))
        self.assertIn("только владелец", self.last_text())
        self.assertEqual(self.cfg["poll_interval_sec"], 120)

    # ---------- cmd_list ----------

    def test_list_empty(self):
        asyncio.run(commands_mod.cmd_list(None, self.cfg, 111, self.st, ""))
        self.assertIn("Пока пусто", self.last_text())

    def test_list_shows_matching_rows(self):
        ad = mkad("portal:degewo:1", "degewo", "https://www.degewo.de/x/1")
        self.st["listings"][ad.key] = row_of(ad, added=100)
        asyncio.run(commands_mod.cmd_list(None, self.cfg, 111, self.st, ""))
        text = self.last_text()
        self.assertIn("Найдено под твои фильтры", text)
        self.assertIn("Wohnung Test", text)
        self.assertIsNotNone(self.sent[-1][2])

    # ---------- cmd_status ----------

    def test_status_shows_snapshot_and_new_counts_without_removed(self):
        ad = mkad("portal:degewo:1", "degewo", "https://www.degewo.de/x/1")
        self.st["listings"][ad.key] = row_of(ad, added=100)
        self.st["day_stats"] = {"__today__": {"new": 2, "removed": 5}}
        now = int(time.time())
        with mock.patch.object(commands_mod, "_today_berlin",
                               lambda: "__today__"), \
                mock.patch.object(commands_mod, "last_snapshot_ts",
                                  lambda: now - 125), \
                mock.patch.object(commands_mod.time, "time", lambda: now):
            asyncio.run(commands_mod.cmd_status(None, self.cfg, 111, self.st))
        text = self.last_text()
        self.assertIn("Снимок состояния: 2 мин назад", text)
        self.assertIn("Сегодня: новых 2", text)
        self.assertNotIn("снято", text.lower())
        self.assertNotIn("дешевле", text.lower())
        self.assertIn("Площадки застройщиков: вкл", text)

    def test_status_without_snapshot_and_empty_state(self):
        with mock.patch.object(commands_mod, "last_snapshot_ts", lambda: 0):
            asyncio.run(commands_mod.cmd_status(None, self.cfg, 111, mkst()))
        text = self.last_text()
        self.assertIn("Снимок состояния: нет данных", text)
        self.assertIn("Сегодня: новых 0", text)

    # ---------- cmd_wbs / cmd_limit ----------

    def test_wbs_and_limit_commands(self):
        asyncio.run(commands_mod.cmd_wbs(None, self.cfg, 111))
        self.assertIn("WBS 100", self.last_text())
        asyncio.run(commands_mod.cmd_limit(None, self.cfg, 111))
        self.assertIn("Лимит Jobcenter", self.last_text())

    # ---------- handlers ----------

    def test_handler_start_and_stop(self):
        st = mkst(users=(111,), owner_id=111)
        asyncio.run(handle_update(None, self.cfg, st, self.msg("/start", 333)))
        self.assertIn(333, st["subs"])
        self.assertIn("Подписал", self.sent[0][1])
        asyncio.run(handle_update(None, self.cfg, st, self.msg("/stop", 333)))
        self.assertNotIn(333, st["subs"])
        self.assertTrue(st["users"]["333"].get("unsubscribed"))
        self.assertIn("Отписал", self.last_text())

    def test_handler_pause_resume_now(self):
        force = asyncio.run(handle_update(None, self.cfg, self.st,
                                          self.msg("/now", 111)))
        self.assertTrue(force)
        asyncio.run(handle_update(None, self.cfg, self.st, self.msg("/pause", 111)))
        self.assertTrue(self.st["users"]["111"].get("paused"))
        asyncio.run(handle_update(None, self.cfg, self.st, self.msg("/resume", 111)))
        self.assertFalse(self.st["users"]["111"].get("paused"))

    def test_handler_portal_owner_only_and_toggles(self):
        asyncio.run(handle_update(None, self.cfg, self.st,
                                  self.msg("/portal degewo off", 222)))
        self.assertIn("только владелец", self.last_text())
        self.assertNotIn("portal_toggles", self.st)
        asyncio.run(handle_update(None, self.cfg, self.st,
                                  self.msg("/portal degewo off", 111)))
        self.assertIs(self.st["portal_toggles"]["degewo"], False)
        self.assertIn("применится", self.last_text())
        asyncio.run(handle_update(None, self.cfg, self.st,
                                  self.msg("/portal nope on", 111)))
        self.assertIn("нет такого портала", self.last_text())
        asyncio.run(handle_update(None, self.cfg, self.st,
                                  self.msg("/portal degewo", 111)))
        self.assertIn("Формат:", self.last_text())
        self.st["portal_urls"] = {"degewo": "https://x/"}
        self.st["portal_stats"] = {"degewo": {"status": "ok", "count": 1}}
        asyncio.run(handle_update(None, self.cfg, self.st,
                                  self.msg("/portal degewo reset", 111)))
        self.assertNotIn("degewo", self.st["portal_urls"])
        self.assertNotIn("degewo", self.st["portal_stats"])
        self.assertIn("сброшены", self.last_text())

    def test_handler_admin_owner_only(self):
        asyncio.run(handle_update(None, self.cfg, self.st, self.msg("/admin", 222)))
        self.assertIn("только владельцу", self.last_text())
        asyncio.run(handle_update(None, self.cfg, self.st, self.msg("/admin", 111)))
        last = [p for m, p in self.tg_calls if m == "sendMessage"][-1]
        text = last["text"]
        self.assertEqual(last["chat_id"], 111)
        self.assertIn("Админ-панель", text)
        self.assertIn("Подписчиков: 2", text)
        self.assertIn("@u", text)
        self.assertIn("ID: <code>111</code> · владелец", text)
        self.assertIn("ID: <code>222</code> · подписан", text)

    def test_handler_admin_long_text_is_split(self):
        for i in range(90):
            self.st["users"][str(5000 + i)] = {
                "tg": {"username": f"user{i}", "first_name": "ДлинноеИмя"}}
        asyncio.run(handle_update(None, self.cfg, self.st, self.msg("/admin", 111)))
        first = [p for m, p in self.tg_calls if m == "sendMessage"]
        rest = [(text, kb) for cid, text, kb in self.sent if cid == 111]
        texts = [p["text"] for p in first] + [text for text, _ in rest]
        self.assertGreaterEqual(len(texts), 2)
        for text in texts:
            self.assertLessEqual(len(text), 3800)
        self.assertEqual(first[0]["chat_id"], 111)
        self.assertIn("Админ-панель", first[0]["text"])
        self.assertIn("reply_markup", first[0])
        self.assertIsNone(rest[0][1])
        joined = "".join(texts)
        self.assertIn("5000", joined)
        self.assertIn("5089", joined)

    def test_split_message_keeps_short_text_whole(self):
        from wbsbot.admin import split_message
        self.assertEqual(split_message("a\nb", 100), ["a\nb"])
        parts = split_message("\n".join(["x" * 50] * 10), 120)
        self.assertTrue(all(len(p) <= 120 for p in parts))
        self.assertEqual("\n".join(parts).replace("\n", ""), "x" * 500)
        self.assertEqual(split_message("y" * 250, 100), ["y" * 100] * 2 + ["y" * 50])

    def test_handler_portals_sources_stats_and_help(self):
        self.st["portal_stats"] = {"degewo": {"status": "ok", "count": 3,
                                              "url": "https://www.degewo.de/x"}}
        asyncio.run(handle_update(None, self.cfg, self.st, self.msg("/portals", 111)))
        self.assertIn("degewo", self.last_text())
        self.assertIn("3 шт", self.last_text())
        asyncio.run(handle_update(None, self.cfg, self.st, self.msg("/sources", 111)))
        self.assertIn("kleinanzeigen", self.last_text())
        self.st["last_run"] = int(time.time())
        asyncio.run(handle_update(None, self.cfg, self.st, self.msg("/stats", 111)))
        self.assertIn("подписчиков: 2", self.last_text())
        asyncio.run(handle_update(None, self.cfg, self.st, self.msg("/unknowncmd", 111)))
        self.assertIn("Команды:", self.last_text())

    def test_poll_updates_sets_offset_and_survives_handler_error(self):
        from wbsbot.handlers import poll_updates

        async def fake_tg_call(http, token, method, _timeout=45, **params):
            return [{"update_id": 10,
                     "message": {"chat": {"id": 111}, "from": {"id": 111},
                                 "text": "/pause"}},
                    {"update_id": 11, "callback_query": "broken"}]

        with mock.patch("wbsbot.handlers.tg_call", fake_tg_call), \
                self.assertLogs("flatbot", level="ERROR"):
            force = asyncio.run(poll_updates(None, self.cfg, self.st))
        self.assertFalse(force)
        self.assertEqual(self.st["offset"], 12)
        self.assertTrue(self.st["users"]["111"].get("paused"))


if __name__ == "__main__":
    unittest.main()
