"""Listing card text, street hints and broadcast."""
import asyncio
import unittest
from unittest import mock

from support import mkad, mkcfg, mkst, patched

import wbsbot.render as render_mod
from wbsbot.render import (
    _district_hint, broadcast, developer_of, google_maps_url, render,
)


class FakeAsync:
    @staticmethod
    async def sleep(_seconds):
        return None


class RenderTests(unittest.TestCase):
    def test_google_maps_url(self):
        url = google_maps_url("Amanlisweg 10", "10315 Berlin")
        self.assertIn("Amanlisweg+10%2C+10315+Berlin", url)
        self.assertTrue(url.startswith("https://www.google.com/maps/search/"))
        url = google_maps_url("Amanlisweg 10", "", "Lichtenberg")
        self.assertIn("Amanlisweg+10%2C+Lichtenberg%2C+Berlin", url)
        url = google_maps_url("Amanlisweg 10")
        self.assertTrue(url.endswith("Amanlisweg+10%2C+Berlin"))

    def test_district_hint(self):
        ad = mkad("a:1", "howoge", "https://x/1", district="Lichtenberg")
        self.assertEqual(_district_hint(ad), "Lichtenberg")
        # Source without a district: the body field after "|" is used.
        ad = mkad("a:2", "portal:demo:1", "https://x/2", district="Berlin",
                  body="Wohnung | Pankow 40 m²")
        self.assertEqual(_district_hint(ad), "Pankow")
        ad = mkad("a:3", "portal:demo:2", "https://x/3", district="10315",
                  body="Wohnung | Berlin Warmmiete 500")
        self.assertEqual(_district_hint(ad), "")
        ad = mkad("a:4", "kleinanzeigen", "https://x/4", district="Berlin")
        self.assertEqual(_district_hint(ad), "")

    def test_developer_of(self):
        ad = mkad("a:1", "howoge", "https://x/1")
        self.assertEqual(developer_of(ad), "howoge")
        ad = mkad("a:2", "kleinanzeigen", "https://x/2")
        self.assertEqual(developer_of(ad), "Kleinanzeigen")
        ad = mkad("a:3", "howoge", "https://x/3")
        ad.developer = "HOWOGE"
        self.assertEqual(developer_of(ad), "HOWOGE")

    def test_render_new_card(self):
        cfg = mkcfg()
        ad = mkad("portal:howoge:1", "howoge", "https://www.howoge.de/x/1?a=1&b=2",
                  street="Teststraße 1", price=500, size=40.0, rooms=2.0,
                  district="Lichtenberg", title="<b>Helle</b> Wohnung")
        ad.metro_min = 7
        ad.metro_station = 'U <Südstern>'
        text = render(ad, index=1, cfg=cfg, new=True, posted=1700000000,
                      posted_exact=True)
        self.assertIn("<b>1. 🆕 &lt;b&gt;Helle&lt;/b&gt; Wohnung</b>", text)
        self.assertIn("🕒 Выложена:", text)
        self.assertIn("🏢 Застройщик: howoge", text)
        self.assertIn("📍 Улица: Teststraße 1 — <a href=", text)
        self.assertIn("Teststra%C3%9Fe+1%2C+Lichtenberg%2C+Berlin", text)
        self.assertIn("📐 Площадь: 40 м²", text)
        self.assertIn("💶 Цена (тёплая): 500 €", text)
        self.assertIn("🚪 Комнат: 2", text)
        self.assertIn("🗺 Район: Lichtenberg", text)
        self.assertIn("🚇 До метро: ~7 мин (U &lt;Südstern&gt;)", text)
        self.assertIn("📄 WBS: не нужен", text)
        self.assertIn("🏛 Jobcenter: шанс высокий", text)
        self.assertIn('href="https://www.howoge.de/x/1?a=1&amp;b=2"', text)

    def test_render_priority_and_plain_card(self):
        cfg = mkcfg({"priority_districts": ["Lichtenberg"]})
        ad = mkad("portal:howoge:2", "howoge", "https://www.howoge.de/x/2",
                  street="", title="Helle Wohnung Müllerstraße", price=500,
                  size=None, rooms=None, district="Lichtenberg")
        ad.wbs = "required"
        text = render(ad, cfg=cfg)
        self.assertIn("<b>⭐ Helle Wohnung Müllerstraße</b>", text)
        self.assertNotIn("🆕", text)
        self.assertNotIn("🕒 Выложена", text)
        self.assertIn("📍 Улица: Müllerstraße (без номера дома)", text)
        self.assertIn("📐 Площадь: не указана", text)
        self.assertNotIn("🚪 Комнат", text)
        self.assertIn("📄 WBS: нужен (уровень не указан)", text)

    def test_render_without_street_or_district(self):
        ad = mkad("portal:howoge:3", "howoge", "https://www.howoge.de/x/3",
                  street="", title="Helle Wohnung", price=None, size=35.0,
                  rooms=1.0, district="Berlin")
        text = render(ad, cfg=mkcfg())
        self.assertIn("📍 Улица: не указана", text)
        self.assertIn("💶 Цена (тёплая): не указана", text)
        self.assertNotIn("🗺 Район", text)
        self.assertIn("🏛 Jobcenter: шанс неизвестно", text)

    def test_broadcast_sends_to_all_subscribers(self):
        sent = []

        async def fake_send(http, cfg, cid, text, reply_markup=None):
            sent.append((cid, text, reply_markup))
            return "ok"

        cfg = mkcfg()
        st = mkst(users=(111, 222))
        kb = {"inline_keyboard": []}
        with patched("send", fake_send), \
                mock.patch.object(render_mod, "asyncio", FakeAsync):
            asyncio.run(broadcast(None, cfg, st, "hello", kb))
        self.assertEqual(sent, [(111, "hello", kb), (222, "hello", kb)])


if __name__ == "__main__":
    unittest.main()
