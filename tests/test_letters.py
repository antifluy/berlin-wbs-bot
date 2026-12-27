"""Apply letter: buttons, personal owner text from state."""
from pathlib import Path
import asyncio
import os
import sys

os.environ.setdefault("BOT_TOKEN", "1:test")
ROOT = Path(__file__).resolve().parents[1]
for _p in (str(ROOT), str(Path(__file__).resolve().parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


from support import BotCase, mkad, mkst, row_of  # noqa: E402
from wbsbot.callbacks import _handle_callback  # noqa: E402
from wbsbot.ui import _page_keyboard  # noqa: E402


class LetterTests(BotCase):
    def test_keyboard_has_letter_button(self):
        st = mkst()
        kb = _page_keyboard(["portal:howoge:1"], chat_id=111, st=st)
        row = kb["inline_keyboard"][0]
        self.assertEqual([b["callback_data"] for b in row],
                         ["hide|portal:howoge:1", "app|portal:howoge:1",
                          "letter|portal:howoge:1"])
        self.assertEqual(row[2]["text"], "✉️ Письмо")

    def test_letter_callback_sends_letter_for_that_flat(self):
        st = mkst()
        ad = mkad("portal:howoge:77", "howoge",
                  "https://www.howoge.de/x/77",
                  title="Helle 2-Zimmer-Wohnung", price=540, size=44.0,
                  rooms=2.0)
        st["listings"][ad.key] = row_of(ad)
        asyncio.run(_handle_callback(None, self.cfg, st,
                                             self.cb("letter|" + ad.key)))
        self.assertEqual(self.last_answer().get("text"), "✉️ Письмо готово")
        self.assertEqual(len(self.sent), 2)
        head, checks = self.sent[0][1], self.sent[1][1]
        self.assertIn("Helle 2-Zimmer-Wohnung", head)
        self.assertIn("540 € warm", head)
        self.assertIn("https://www.howoge.de/x/77", head)
        self.assertIn("Betreff:", head + checks)
        self.assertIn("WBS 100", checks)

    def test_owner_letter_uses_personal_text_from_state(self):
        st = mkst(owner_id=111, owner_letter={
            "extra": "Ich suche eine Arbeit.",
            "traits": "Ich bin ruhig und zuverlässig."})
        ad = mkad("portal:howoge:78", "howoge", "https://www.howoge.de/x/78")
        st["listings"][ad.key] = row_of(ad)
        asyncio.run(_handle_callback(
            None, self.cfg, st, self.cb("letter|" + ad.key, cid=111)))
        letter = self.sent[0][1]
        self.assertIn("Ich suche eine Arbeit.", letter)
        self.assertIn("ruhig und zuverlässig. Alle Unterlagen", letter)
        self.assertNotIn("Nichtraucher/in", letter)

    def test_owner_letter_without_state_text_uses_standard(self):
        st = mkst(owner_id=111)
        ad = mkad("portal:howoge:82", "howoge", "https://www.howoge.de/x/82")
        st["listings"][ad.key] = row_of(ad)
        asyncio.run(_handle_callback(
            None, self.cfg, st, self.cb("letter|" + ad.key, cid=111)))
        letter = self.sent[0][1]
        self.assertIn("Nichtraucher/in", letter)

    def test_non_owner_letter_ignores_owner_text(self):
        st = mkst(owner_id=111, owner_letter={
            "extra": " Nur für den Besitzer.",
            "traits": "Nur Besitzer-Traits."})
        ad = mkad("portal:howoge:79", "howoge", "https://www.howoge.de/x/79")
        st["listings"][ad.key] = row_of(ad)
        asyncio.run(_handle_callback(
            None, self.cfg, st, self.cb("letter|" + ad.key, cid=222)))
        letter = self.sent[0][1]
        self.assertNotIn("Nur für den Besitzer", letter)
        self.assertNotIn("Nur Besitzer-Traits", letter)
        self.assertIn("Nichtraucher/in", letter)

    def test_letter_callback_unknown_flat(self):
        st = mkst()
        asyncio.run(_handle_callback(
            None, self.cfg, st, self.cb("letter|portal:none:1")))
        self.assertEqual(self.last_answer().get("text"),
                         "Квартиры уже нет в списке")
        self.assertEqual(self.sent, [])


if __name__ == "__main__":
    unittest.main()
