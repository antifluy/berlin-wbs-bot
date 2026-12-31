"""Kleinanzeigen: parsing of real captured pages in tests/fixtures/ka."""
import asyncio
import unittest
from pathlib import Path
from unittest import mock

import httpx
from bs4 import BeautifulSoup

import portals
import support  # noqa: F401  (sets BOT_TOKEN and sys.path)
import wbsbot.sources.ka as ka
from support import mkad
from wbsbot.sources.ka import _ka_fetch_detail, kleinanzeigen
from wbsbot.sources.ka_rules import (_ka_detail_price, _ka_reject_reason,
                                     _ka_seller_types)

FIX = Path(__file__).resolve().parent / "fixtures" / "ka"


def fixture(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


def fixture_title(html: str) -> str:
    el = BeautifulSoup(html, "html.parser").select_one("#vip-ad-title")
    return el.get_text(" ", strip=True)


class FakeAsync:
    @staticmethod
    async def sleep(_seconds):
        return None


class FakeTime:
    @staticmethod
    def time():
        return 1800000000


class KleinanzeigenFixtureTests(unittest.TestCase):
    def test_search_new_layout_real_page(self):
        # Real search page excerpt: three cards in the new adlist layout and
        # the analytics script with the seller types.
        html = fixture("search_new_layout.html")
        self.assertEqual(_ka_seller_types(html), {
            "3587664387": "commercial",
            "3596694040": "private",
            "3607552260": "private",
        })
        gewobag_detail = fixture("detail_gewobag.html")
        cfg = {"pages": {"kleinanzeigen": 1}}
        st = {"ka_detail_cache": {}, "wbs_cache": {}}
        calls = []

        def handler(request):
            url = str(request.url)
            calls.append(url)
            if "/s-anzeige/" in url:
                if "/3587664387" in url:
                    return httpx.Response(200, text=gewobag_detail)
                return httpx.Response(500, text="server error")
            return httpx.Response(200, text=html)

        async def run():
            transport = httpx.MockTransport(handler)
            async with httpx.AsyncClient(transport=transport) as http:
                first = await kleinanzeigen(http, cfg, portals.NULL_DL,
                                            st=st)
                calls_first = list(calls)
                stats_first = dict(st["ka_filter_stats"])
                second = await kleinanzeigen(http, cfg, portals.NULL_DL,
                                             st=st)
                return first, second, calls_first, stats_first

        with mock.patch.object(ka, "asyncio", FakeAsync), \
                mock.patch.object(ka.random, "random", lambda: 0.0), \
                mock.patch.object(ka, "time", FakeTime):
            first, second, calls_first, stats = asyncio.run(run())

        self.assertEqual([a.key for a in first],
                         ["ka:3587664387", "ka:3596694040"])
        gewobag, private = first
        self.assertEqual(
            gewobag.title,
            "Im neuen Gartenfeld wohnen - WBS bis 220 erforderlich")
        self.assertEqual(
            gewobag.url,
            "https://www.kleinanzeigen.de/s-anzeige/"
            "im-neuen-gartenfeld-wohnen-wbs-bis-220-erforderlich/"
            "3587664387-203-3432")
        self.assertEqual(gewobag.price, 623)
        self.assertEqual(gewobag.size, 54.1)
        self.assertEqual(gewobag.rooms, 2.0)
        self.assertEqual(gewobag.district, "Berlin")
        self.assertEqual(gewobag.seller_type, "commercial")
        self.assertEqual(
            gewobag.seller_name,
            "gewobag - Gewobag MB Mieterberat.ges. mbH "
            "(Vermietungs-Service)")
        self.assertEqual(gewobag.wbs, "required")
        self.assertIn("Neues Gartenfeld", gewobag.body)
        self.assertEqual(stats["cards"], 3)
        self.assertEqual(stats["kept"], 2)
        self.assertEqual(stats["rejected"], 1)
        self.assertEqual(stats["furnished"], 1)
        self.assertEqual(stats["detail_checked"], 1)
        self.assertEqual(stats["detail_rejected"], 0)
        self.assertEqual(stats["detail_cached"], 0)
        # The "mit Abstand" card is rejected before the detail request.
        self.assertFalse(any("3607552260" in u for u in calls_first))
        self.assertNotIn("ka:3607552260", st["ka_detail_cache"])
        # The private card is kept when its detail request fails (HTTP 500).
        self.assertEqual(private.key, "ka:3596694040")
        self.assertEqual(private.seller_type, "private")
        self.assertEqual(private.price, 1195)
        self.assertNotIn("ka:3596694040", st["ka_detail_cache"])
        detail_calls_first = [u for u in calls_first if "/s-anzeige/" in u]
        self.assertEqual(len(detail_calls_first), 2)
        cached = st["ka_detail_cache"]["ka:3587664387"]
        self.assertTrue(cached["ok"])
        self.assertEqual(cached["wbs"], "required")
        self.assertEqual(cached["price"], 623)
        # Second run: Gewobag comes from the cache, the private card retries
        # its failed detail request.
        detail_calls_second = [u for u in calls[len(calls_first):]
                               if "/s-anzeige/" in u]
        self.assertEqual(len(detail_calls_second), 1)
        self.assertIn("3596694040", detail_calls_second[0])
        self.assertEqual([a.key for a in second],
                         ["ka:3587664387", "ka:3596694040"])
        self.assertEqual(second[0].wbs, "required")
        self.assertEqual(second[0].price, 623)
        self.assertEqual(st["ka_filter_stats"]["detail_cached"], 1)
        self.assertEqual(st["ka_filter_stats"]["detail_checked"], 0)

    def _fetch_detail(self, name: str):
        html = fixture(name)

        async def run():
            transport = httpx.MockTransport(
                lambda request: httpx.Response(200, text=html))
            async with httpx.AsyncClient(transport=transport) as http:
                return await _ka_fetch_detail(
                    http, mkad("ka:1", "kleinanzeigen",
                               "https://www.kleinanzeigen.de/s-anzeige/x/1"),
                    portals.NULL_DL)

        with mock.patch.object(ka, "asyncio", FakeAsync), \
                mock.patch.object(ka.random, "random", lambda: 0.0):
            res = asyncio.run(run())
        return html, res

    def test_real_detail_sellers(self):
        # Gewobag: commercial housing company is allowed by its name.
        html, res = self._fetch_detail("detail_gewobag.html")
        txt, stype, sname = res
        self.assertEqual(stype, "commercial")
        self.assertEqual(
            sname,
            "gewobag - Gewobag MB Mieterberat.ges. mbH "
            "(Vermietungs-Service)")
        self.assertTrue(txt.startswith("Willkommen im naturnahen Quartier"))
        ad = mkad("ka:1", "kleinanzeigen", "https://x/1",
                  title=fixture_title(html), body=txt, district="Berlin",
                  seller_type=stype, seller_name=sname)
        self.assertEqual(_ka_reject_reason(ad, checked=True), "")
        # Vonovia: commercial developer is allowed by its name.
        html, res = self._fetch_detail("detail_vonovia.html")
        txt, stype, sname = res
        self.assertEqual(stype, "commercial")
        self.assertEqual(sname, "Vonovia SE")
        self.assertTrue(txt.startswith("Ihr neues Investment"))
        ad = mkad("ka:1", "kleinanzeigen", "https://x/1",
                  title=fixture_title(html), body=txt, district="Berlin",
                  seller_type=stype, seller_name=sname)
        self.assertEqual(_ka_reject_reason(ad, checked=True), "")
        # Engel & Voelkers: commercial advertiser is rejected once the name
        # is known; without a name it passes the pre-detail check.
        html, res = self._fetch_detail("detail_engel_voelkers.html")
        txt, stype, sname = res
        self.assertEqual(stype, "commercial")
        self.assertEqual(sname, "Engel & Völkers Berlin Brandenburg")
        ad = mkad("ka:1", "kleinanzeigen", "https://x/1",
                  title=fixture_title(html), body=txt, district="Berlin",
                  seller_type="commercial", seller_name="")
        self.assertEqual(_ka_reject_reason(ad), "")
        ad.seller_name = sname
        self.assertEqual(_ka_reject_reason(ad, checked=True), "advertiser")
        # "Mit Abstand": private page, title fee rejects, price from text.
        html, res = self._fetch_detail("detail_mit_abstand.html")
        txt, stype, sname = res
        self.assertEqual(stype, "private")
        self.assertEqual(sname, "Mehmet")
        self.assertEqual(_ka_detail_price(txt), 719)
        ad = mkad("ka:1", "kleinanzeigen", "https://x/1",
                  title=fixture_title(html), body="", district="Berlin",
                  seller_type=stype, seller_name=sname)
        self.assertEqual(_ka_reject_reason(ad), "furnished")


if __name__ == "__main__":
    unittest.main()
