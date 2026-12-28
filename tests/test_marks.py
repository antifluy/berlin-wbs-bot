"""Hide/apply marks across duplicate listings and callbacks."""
import asyncio
import unittest

import portals

from support import BotCase, mkad, mkst, row_of
from wbsbot.callbacks import _handle_callback
from wbsbot.catalog import _user_catalog
from wbsbot.health import _mark_removed
from wbsbot.marks import _ad_marked, _key_flat_marked
from wbsbot.ui import _page_keyboard
from wbsbot.users import _recipients, user_cfg


class MarkTests(BotCase):
    def test_hide_marks_flat_and_other_source_copies(self):
        st = mkst()
        degewo = mkad("portal:degewo:1", "degewo", "https://www.degewo.de/x/1",
                      "Amanlisweg 10", 374, 30.26, 1.0, "Lichtenberg", "1 Raum")
        copy2 = mkad("portal:immowelt:2", "immowelt",
                     "https://www.immowelt.de/expose/2", "Amanlisweg 10", 375,
                     30.26, 1.0, "Lichtenberg", "1 Raum")
        st["listings"][degewo.key] = row_of(degewo)
        st["listings"][copy2.key] = row_of(copy2)
        asyncio.run(_handle_callback(None, self.cfg, st,
                                             self.cb("hide|" + degewo.key)))
        self.assertIn(degewo.key, st["hidden_by_user"]["111"])
        self.assertTrue(_ad_marked(st, 111, copy2))
        uc1 = user_cfg(st, self.cfg, 111)
        self.assertEqual(_user_catalog(st, uc1, 111), [])
        uc2 = user_cfg(st, self.cfg, 222)
        self.assertEqual({r["key"] for r in _user_catalog(st, uc2, 222)},
                         {degewo.key, copy2.key})
        self.assertEqual(self.last_answer().get("text"), "🙈 Скрыто для тебя")

    def test_applied_toggle_and_keyboard_state(self):
        st = mkst()
        ad = mkad("portal:howoge:9", "howoge", "https://www.howoge.de/x/9")
        st["listings"][ad.key] = row_of(ad)
        asyncio.run(_handle_callback(None, self.cfg, st,
                                             self.cb("app|" + ad.key)))
        self.assertTrue(_key_flat_marked(st, 111, ad.key,
                                                 "applied_by_user"))
        self.assertEqual(self.last_answer().get("text"), "✅ Откликнулся")
        kb = _page_keyboard([ad.key], chat_id=111, st=st)
        texts = [b["text"] for row in kb["inline_keyboard"] for b in row]
        self.assertIn("✅ Отправлено", texts)
        self.assertIn("✉️ Письмо", texts)
        asyncio.run(_handle_callback(None, self.cfg, st,
                                             self.cb("app|" + ad.key)))
        self.assertFalse(_key_flat_marked(st, 111, ad.key,
                                                  "applied_by_user"))
        self.assertEqual(self.last_answer().get("text"), "↩️ Отметка снята")

    def test_recipients_skip_marked_user_only(self):
        st = mkst()
        ad = mkad("portal:howoge:900", "howoge", "https://www.howoge.de/x/900")
        st["listings"][ad.key] = row_of(ad)
        st["applied_by_user"]["111"] = {ad.key: 5}
        self.assertEqual(_recipients(st, self.cfg, ad), [222])
        self.assertEqual(_recipients(st, self.cfg, ad, pre=True), [222])

    def test_removed_marks_row_without_notification(self):
        st = mkst()
        ad = mkad("portal:degewo:rem", "degewo",
                  "https://www.degewo.de/x/rem")
        st["listings"][ad.key] = row_of(ad, added=10)
        st["seen"][ad.key] = 10
        # One missing scan is not enough: a partial page read must not hide it.
        pushed = asyncio.run(_mark_removed(None, self.cfg, st, "degewo", [],
                                           3, portals.NULL_DL))
        self.assertNotIn("removed", st["listings"][ad.key])
        self.assertEqual(st["listings"][ad.key].get("miss"), 1)
        uc = user_cfg(st, self.cfg, 222)
        self.assertEqual(len(_user_catalog(st, uc, 222)), 1)
        # PORTAL_MISS_LIMIT scans in a row without the ad: removed.
        pushed = asyncio.run(_mark_removed(None, self.cfg, st, "degewo", [],
                                           pushed, portals.NULL_DL))
        self.assertTrue(st["listings"][ad.key].get("removed"))
        self.assertEqual(self.orq, [])
        self.assertEqual(self.sent, [])
        self.assertEqual(pushed, 3)
        self.assertEqual(_user_catalog(st, uc, 222), [])

    def test_removed_miss_counter_resets_when_ad_returns(self):
        st = mkst()
        ad = mkad("portal:degewo:back", "degewo",
                  "https://www.degewo.de/x/back")
        st["listings"][ad.key] = row_of(ad, added=10)
        asyncio.run(_mark_removed(None, self.cfg, st, "degewo", [], 0,
                                  portals.NULL_DL))
        self.assertEqual(st["listings"][ad.key].get("miss"), 1)
        asyncio.run(_mark_removed(None, self.cfg, st, "degewo", [ad], 0,
                                  portals.NULL_DL))
        self.assertEqual(st["listings"][ad.key].get("miss"), 0)
        self.assertNotIn("removed", st["listings"][ad.key])


if __name__ == "__main__":
    unittest.main()
