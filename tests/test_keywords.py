"""Include/exclude keyword filters."""
import copy
from pathlib import Path
import asyncio
import os
import sys

os.environ.setdefault("BOT_TOKEN", "1:test")
ROOT = Path(__file__).resolve().parents[1]
for _p in (str(ROOT), str(Path(__file__).resolve().parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


from support import BotCase, mkad, mkst, permissive  # noqa: E402
from wbsbot.callbacks import _handle_filter_cb  # noqa: E402
from wbsbot.filters import _match_reject_reason  # noqa: E402
from wbsbot.handlers import handle_update  # noqa: E402
from wbsbot.keywords import _custom_stop_words, _filter_lines, _keyword_lists  # noqa: E402
from wbsbot.settings import DEFAULTS  # noqa: E402
from wbsbot.users import user_cfg  # noqa: E402


class KeywordTests(BotCase):
    def test_matches_require_and_exclude_keywords(self):
        f = permissive({"require_keywords": ["Balkon", "Aufzug"],
                        "exclude_keywords": ["Haustiere"]})
        missing = mkad("a:1", "howoge", "https://x/1",
                       body="Schöne Wohnung mit Garten")
        self.assertEqual(
            _match_reject_reason(missing, f, self.cfg, pre=True),
            "keyword")
        stopped = mkad("a:2", "howoge", "https://x/2",
                       body="Wohnung mit Balkon, keine Haustiere")
        self.assertEqual(
            _match_reject_reason(stopped, f, self.cfg, pre=True),
            "keyword")
        ok = mkad("a:3", "howoge", "https://x/3", body="Wohnung mit Aufzug")
        self.assertEqual(
            _match_reject_reason(ok, f, self.cfg, pre=True), "")
        # De umlaut/case folding: "aufzug" matches "Aufzug"
        ok2 = mkad("a:4", "howoge", "https://x/4", body="MIT AUFZUG")
        self.assertEqual(
            _match_reject_reason(ok2, f, self.cfg, pre=True), "")

    def test_add_remove_keywords_via_menu_and_message(self):
        cfg = copy.deepcopy(DEFAULTS)
        cfg["bot_token"] = "1:test"
        st = mkst()
        st["users"]["111"].pop("filters", None)
        asyncio.run(_handle_filter_cb(None, cfg, st, 111,
                                              "f|words", self.cb("f|words")))
        self.assertIn("Слова в объявлении", self.last_edit().get("text", ""))
        # add required words by sending a message
        asyncio.run(_handle_filter_cb(
            None, cfg, st, 111, "f|kwadd|req", self.cb("f|kwadd|req")))
        self.assertEqual(st["users"]["111"]["await_kw"]["kind"], "require")
        upd = {"update_id": 1, "message": {"chat": {"id": 111},
                                           "from": {"id": 111},
                                           "text": "Balkon, Aufzug, balkon"}}
        asyncio.run(handle_update(None, cfg, st, upd))
        self.assertEqual(st["users"]["111"]["filters"]["require_keywords"],
                         ["Balkon", "Aufzug"])
        self.assertNotIn("await_kw", st["users"]["111"])
        # add stop words: standard stop words stay in the list
        asyncio.run(_handle_filter_cb(
            None, cfg, st, 111, "f|kwadd|exc", self.cb("f|kwadd|exc")))
        upd2 = {"update_id": 2, "message": {"chat": {"id": 111},
                                            "from": {"id": 111},
                                            "text": "Haustiere\nRaucher"}}
        asyncio.run(handle_update(None, cfg, st, upd2))
        exc = st["users"]["111"]["filters"]["exclude_keywords"]
        self.assertIn("Haustiere", exc)
        self.assertIn("Raucher", exc)
        self.assertIn("WG-Zimmer", exc)
        uc = user_cfg(st, cfg, 111)
        self.assertEqual(
            _custom_stop_words(_keyword_lists(uc)[1]),
            ["Haustiere", "Raucher"])
        # remove first required word and one custom stop word
        asyncio.run(_handle_filter_cb(
            None, cfg, st, 111, "f|kwdel|req|0", self.cb("f|kwdel")))
        self.assertEqual(st["users"]["111"]["filters"]["require_keywords"],
                         ["Aufzug"])
        idx = exc.index("Haustiere")
        asyncio.run(_handle_filter_cb(
            None, cfg, st, 111, f"f|kwdel|exc|{idx}", self.cb("f|kwdel")))
        self.assertNotIn("Haustiere",
                         st["users"]["111"]["filters"]["exclude_keywords"])
        asyncio.run(_handle_filter_cb(
            None, cfg, st, 111, "f|kwreset", self.cb("f|kwreset")))
        exc2 = st["users"]["111"]["filters"]["exclude_keywords"]
        self.assertNotIn("Raucher", exc2)
        self.assertIn("WG-Zimmer", exc2)
        # the filter summary shows the words
        uc = user_cfg(st, cfg, 111)
        self.assertIn("обязательно: Aufzug", "\n".join(_filter_lines(uc)))


if __name__ == "__main__":
    unittest.main()
