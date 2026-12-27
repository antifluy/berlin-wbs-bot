"""Callback dispatcher: menu buttons, listing buttons, failing Telegram."""
import asyncio
import unittest

from support import BotCase, mkad, mkst, patched, row_of

from wbsbot.callbacks import _handle_callback
from wbsbot.keywords import DEFAULT_EXCLUDE_KEYWORDS
from wbsbot.users import user_cfg


class CallbackTests(BotCase):
    def setUp(self):
        super().setUp()
        self.st = mkst()

    def press(self, data, cid=111):
        asyncio.run(_handle_callback(None, self.cfg, self.st,
                                     self.cb(data, cid=cid)))

    def edits(self):
        return [p for m, p in self.tg_calls if m == "editMessageText"]

    def answers(self):
        return [p for m, p in self.tg_calls if m == "answerCallbackQuery"]

    def test_filter_home_filters_and_pause(self):
        self.press("f|home")
        self.assertEqual(len(self.answers()), 1)
        self.assertIn("Мой поиск", self.last_edit().get("text", ""))
        self.press("f|filters")
        self.assertIn("Критерии поиска", self.last_edit().get("text", ""))
        self.press("f|pause")
        self.assertTrue(self.st["users"]["111"]["paused"])
        self.assertIn("Возобновить поиск",
                      self.last_edit()["reply_markup"]["inline_keyboard"][0][0]["text"])
        self.press("f|pause")
        self.assertFalse(self.st["users"]["111"]["paused"])

    def test_filter_set_value_and_bad_value(self):
        self.press("f|s|rent|600")
        self.assertEqual(user_cfg(self.st, self.cfg, 111)["filters"]["max_rent_warm"], 600)
        self.assertIn("600", self.last_edit().get("text", ""))
        with self.assertLogs("flatbot", level="WARNING") as cm:
            self.press("f|s|rent|abc")
        self.assertEqual(user_cfg(self.st, self.cfg, 111)["filters"]["max_rent_warm"], 600)
        self.assertIn("menu set", "\n".join(cm.output))

    def test_filter_rooms_and_profile_values(self):
        self.press("f|rooms|2|3")
        f = user_cfg(self.st, self.cfg, 111)["filters"]
        self.assertEqual((f["min_rooms"], f["max_rooms"]), (2.0, 3.0))
        for data, key, value in (
                ("f|s|metro|10", "max_walk_min_to_metro", 10),
                ("f|s|chance|high", "min_jobcenter_chance", "high"),
                ("f|s|near|15", "near_limit_pct", 15)):
            self.press(data)
            f = user_cfg(self.st, self.cfg, 111)["filters"]
            self.assertEqual(f[key], value, data)
        self.press("f|s|remind|24")
        self.assertEqual(user_cfg(self.st, self.cfg, 111)["apply_remind_hours"], 24)
        self.press("f|s|hh|3")
        self.assertEqual(user_cfg(self.st, self.cfg, 111)["household_size"], 3)
        self.press("f|s|wbs|140")
        self.assertEqual(user_cfg(self.st, self.cfg, 111)["wbs_level"], 140)
        self.assertIn("WBS 140", self.last_edit().get("text", ""))

    def filters(self):
        return user_cfg(self.st, self.cfg, 111)["filters"]

    def test_districts_and_priority_toggle(self):
        self.press("f|d|Mitte")
        self.assertEqual(self.filters()["districts"], ["Mitte"])
        self.press("f|d|Mitte")
        self.assertEqual(self.filters()["districts"], [])
        self.press("f|d|Pankow")
        self.assertEqual(self.filters()["districts"], ["Pankow"])
        self.press("f|distclear")
        self.assertEqual(self.filters()["districts"], [])
        self.press("f|p|Pankow")
        self.assertEqual(self.filters()["priority_districts"], ["Pankow"])
        self.press("f|p|Pankow")
        self.assertEqual(self.filters()["priority_districts"], [])
        self.press("f|p|Mitte")
        self.assertEqual(self.filters()["priority_districts"], ["Mitte"])
        self.press("f|pclear")
        self.assertEqual(self.filters()["priority_districts"], [])

    def test_keyword_add_cancel_delete_reset(self):
        self.press("f|kwadd|exc")
        u = self.st["users"]["111"]
        self.assertEqual(u["await_kw"]["kind"], "exclude")
        self.assertIn("Добавить стоп-слова", self.last_edit().get("text", ""))
        self.press("f|kwcancel")
        self.assertNotIn("await_kw", u)
        self.press("f|kwadd|req")
        self.assertEqual(u["await_kw"]["kind"], "require")
        u["filters"]["require_keywords"] = ["Balkon", "Aufzug"]
        u["filters"]["exclude_keywords"] = list(DEFAULT_EXCLUDE_KEYWORDS) + ["Haustiere"]
        self.press("f|kwdel|req|0")
        self.assertEqual(u["filters"]["require_keywords"], ["Aufzug"])
        idx = u["filters"]["exclude_keywords"].index("Haustiere")
        self.press(f"f|kwdel|exc|{idx}")
        self.assertNotIn("Haustiere", u["filters"]["exclude_keywords"])
        # A bad index is logged, not fatal, and does not change the list.
        with self.assertLogs("flatbot", level="DEBUG") as cm:
            self.press("f|kwdel|exc|zzz")
        self.assertIn("kwdel", "\n".join(cm.output))
        self.press("f|kwreset")
        self.assertEqual(u["filters"]["exclude_keywords"],
                         list(DEFAULT_EXCLUDE_KEYWORDS))
        self.press("f|kwclear")
        self.assertEqual(u["filters"]["require_keywords"], [])

    def test_unknown_filter_action_only_answers(self):
        self.press("f|nosuch")
        self.assertEqual(len(self.answers()), 1)
        self.assertEqual(len(self.edits()), 0)

    def test_callback_without_chat_answers_only(self):
        asyncio.run(_handle_callback(None, self.cfg, self.st,
                                     {"id": "cb-1", "data": "f|home"}))
        self.assertEqual(self.answers(), [{"callback_query_id": "cb-1"}])
        self.assertEqual(self.edits(), [])
        self.assertEqual(self.sent, [])

    def test_admin_button_only_works_for_owner(self):
        st = mkst(owner_id=111)
        st["users"]["222"]["tg"] = {"username": "friend", "first_name": "F"}
        asyncio.run(_handle_callback(None, self.cfg, st,
                                     self.cb("adm", cid=222)))
        self.assertEqual(len(self.answers()), 1)
        self.assertEqual(self.edits(), [])
        asyncio.run(_handle_callback(None, self.cfg, st,
                                     self.cb("adm", cid=111)))
        self.assertEqual(len(self.answers()), 2)
        self.assertIn("Админ-панель", self.last_edit().get("text", ""))
        self.assertIn("Подписчиков: 2", self.last_edit().get("text", ""))

    def test_listing_buttons_with_unknown_key(self):
        self.press("hide|missing")
        self.assertEqual(self.last_answer().get("text"),
                         "Квартиры уже нет в списке")
        self.assertIn("editMessageReplyMarkup", [m for m, _ in self.tg_calls])
        self.press("app|missing")
        self.assertEqual(self.last_answer().get("text"),
                         "Квартиры уже нет в списке")

    def test_more_button_calls_catalog_page(self):
        pages = []

        async def fake_page(http, cfg, st, cid, off, per):
            pages.append((cid, off, per))

        with patched("_send_catalog_page", fake_page):
            self.press("more|5")
            self.press("more|abc")
            self.press("more|-3")
        self.assertEqual(pages, [(111, 5, 5), (111, 0, 5), (111, 0, 5)])
        self.assertEqual(len(self.answers()), 3)

    def test_telegram_errors_are_logged_not_raised(self):
        async def broken_tg(http, token, method, _timeout=45, **params):
            raise RuntimeError("telegram is down")

        with patched("tg_call", broken_tg):
            with self.assertLogs("flatbot", level="DEBUG") as cm:
                self.press("hide|missing")
        log = "\n".join(cm.output)
        self.assertIn("answerCallbackQuery failed", log)
        self.assertIn("editMessageReplyMarkup failed", log)

    def test_letter_send_error_is_logged_not_raised(self):
        ad = mkad("portal:howoge:5", "howoge", "https://www.howoge.de/x/5")
        self.st["listings"][ad.key] = row_of(ad)

        async def broken_letter(*args, **kwargs):
            raise RuntimeError("no letter")

        with patched("_send_apply_letter", broken_letter):
            with self.assertLogs("flatbot", level="ERROR") as cm:
                self.press("letter|" + ad.key)
        self.assertIn("letter send failed", "\n".join(cm.output))
        self.assertEqual(self.last_answer().get("text"), "✉️ Письмо готово")


if __name__ == "__main__":
    unittest.main()
