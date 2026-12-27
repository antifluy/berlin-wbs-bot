"""Menu keyboards: every builder returns text and valid buttons."""
import unittest

from support import mkcfg, mkst

from wbsbot.keywords import DEFAULT_EXCLUDE_KEYWORDS
from wbsbot.menus import _home_kb, _prio_menu, _words_menu
from wbsbot.menus_filters import MENU_AFTER_SET, MENU_BUILDERS
from wbsbot.ui import UI_KEYS


def buttons(kb):
    return [b for row in kb["inline_keyboard"] for b in row]


class MenuTests(unittest.TestCase):
    def config(self):
        return mkcfg({
            "priority_districts": ["Mitte"],
            "districts": ["Mitte", "Pankow"],
            "require_keywords": ["Balkon"],
            "exclude_keywords": list(DEFAULT_EXCLUDE_KEYWORDS) + ["Haustiere"],
            "near_limit_pct": 10,
            "max_walk_min_to_metro": 10,
        })

    def test_every_builder_returns_text_and_buttons(self):
        cfg = self.config()
        for name, builder in MENU_BUILDERS.items():
            with self.subTest(menu=name):
                text, kb = builder(cfg)
                self.assertIsInstance(text, str)
                self.assertTrue(text.strip())
                self.assertIn("inline_keyboard", kb)
                btns = buttons(kb)
                self.assertTrue(btns)
                for b in btns:
                    self.assertTrue(b.get("text"))
                    self.assertTrue(b.get("callback_data"))
                    self.assertLessEqual(len(b["callback_data"].encode()), 64)

    def test_menu_after_set_matches_ui_keys(self):
        for alias in MENU_AFTER_SET:
            self.assertIn(alias, UI_KEYS, alias)
        for alias in UI_KEYS:
            if alias in ("rent", "smin", "smax", "metro", "chance", "near",
                         "remind", "hh", "wbs"):
                self.assertIn(alias, MENU_AFTER_SET)

    def test_home_keyboard_pause_and_owner_button(self):
        st = mkst(owner_id=111)
        cfg = mkcfg()
        kb = _home_kb(st, 111, cfg)
        data = [b["callback_data"] for b in buttons(kb)]
        self.assertIn("f|pause", data)
        self.assertIn("adm", data)
        self.assertIn("⏸ Поставить на паузу",
                      [b["text"] for b in buttons(kb)])
        st["users"]["111"]["paused"] = True
        kb = _home_kb(st, 111, cfg)
        self.assertIn("▶️ Возобновить поиск",
                      [b["text"] for b in buttons(kb)])
        # A regular subscriber never sees the admin button.
        kb = _home_kb(st, 222, cfg)
        self.assertNotIn("adm", [b["callback_data"] for b in buttons(kb)])

    def test_priority_menu_marks_selected(self):
        text, kb = _prio_menu(self.config())
        data = {b["callback_data"]: b["text"] for b in buttons(kb)}
        self.assertTrue(data["f|p|Mitte"].startswith("✅"))
        self.assertTrue(data["f|p|Pankow"].startswith("▫️"))
        self.assertIn("f|pclear", data)
        self.assertIn("Митте" if "Митте" in text else "Mitte", text)

    def test_words_menu_shows_custom_and_required_words(self):
        text, kb = _words_menu(self.config())
        data = [b["callback_data"] for b in buttons(kb)]
        texts = [b["text"] for b in buttons(kb)]
        self.assertIn("f|kwadd|req", data)
        self.assertIn("f|kwadd|exc", data)
        self.assertIn("f|kwreset", data)
        self.assertIn("f|kwclear", data)
        self.assertTrue(any("Balkon" in t for t in texts))
        self.assertTrue(any("Haustiere" in t for t in texts))
        # Default stop words are shown only in the summary text, not as buttons.
        self.assertFalse(any("WG-Zimmer" in t for t in texts))
        self.assertIn("Balkon", text)
        self.assertIn("Haustiere", text)

    def test_words_menu_without_custom_words(self):
        cfg = mkcfg({"exclude_keywords": list(DEFAULT_EXCLUDE_KEYWORDS),
                     "require_keywords": []})
        text, kb = _words_menu(cfg)
        data = [b["callback_data"] for b in buttons(kb)]
        self.assertNotIn("f|kwreset", data)
        self.assertNotIn("f|kwclear", data)
        self.assertIn("не заданы", text)


if __name__ == "__main__":
    unittest.main()
