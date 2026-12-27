"""Kleinanzeigen source: search URL, reject rules, card/detail parsing."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

import httpx

import portals
from support import make_http, mkad
import wbsbot.sources.ka as ka
from wbsbot.sources.ka import (
    _ka_eligible, _ka_reject_reason, _ka_search_url, kleinanzeigen,
)


class FakeAsync:
    @staticmethod
    async def sleep(_seconds):
        return None


SEARCH_HTML = """
<ul>
  <li data-adid="111" data-href="/s-anzeige/schoene-wohnung/111">
    <h2><a href="/s-anzeige/schoene-wohnung/111">Helle 2-Zimmer-Wohnung in Lichtenberg</a></h2>
    <div class="aditem-main--top--left">10315 Berlin Lichtenberg</div>
    <div class="aditem-main--middle--price-shipping--price">500 €</div>
    <span>40 m² 2 Zimmer</span>
    <span>Heute, 10:00</span>
  </li>
  <li data-adid="222" data-href="/s-anzeige/tausch/222">
    <h2><a href="/s-anzeige/tausch/222">Tauschwohnung 2 Zimmer Berlin</a></h2>
    <div class="aditem-main--top--left">10405 Berlin Pankow</div>
    <div class="aditem-main--middle--price-shipping--price">450 €</div>
    <span>55 m² 2 Zimmer</span>
  </li>
  <li data-adid="333" data-href="/s-anzeige/ohne-jc/333">
    <h2><a href="/s-anzeige/ohne-jc/333">Schöne Wohnung ohne Jobcenter</a></h2>
    <div class="aditem-main--top--left">12043 Berlin Neukölln</div>
    <div class="aditem-main--middle--price-shipping--price">480 €</div>
    <span>42 m² 2 Zimmer</span>
  </li>
</ul>
"""

DETAIL_OK = """
<div id="viewad-description-text">
  Schöne unmöblierte Wohnung, langfristig, WBS 100 erforderlich.
</div>
"""

DETAIL_REJECT = """
<div id="viewad-description-text">
  Leider kein Jobcenter, keine Haustiere.
</div>
"""


class KleinanzeigenTests(unittest.TestCase):
    def test_search_url(self):
        self.assertEqual(_ka_search_url(1),
                         f"{ka.KA_BASE}/s-wohnung-mieten/berlin/c203l3331")
        self.assertEqual(_ka_search_url(2),
                         f"{ka.KA_BASE}/s-wohnung-mieten/berlin/seite:2/c203l3331")
        self.assertEqual(_ka_search_url(1, "unmobliert"),
                         f"{ka.KA_BASE}/s-wohnung-mieten/berlin/unmobliert/k0c203l3331")

    def test_reject_reasons(self):
        def reason(title="", body="", district="10315 Berlin Lichtenberg", **kw):
            ad = mkad("ka:1", "kleinanzeigen", "https://x/1", title=title,
                      body=body, district=district, **kw)
            return _ka_reject_reason(ad)

        self.assertEqual(reason(title="Tauschwohnung 2 Zimmer"), "swap")
        self.assertEqual(reason(title="Wohnungstausch in Berlin"), "swap")
        self.assertEqual(reason(title="Kein Tausch, normale Wohnung in Berlin"), "")
        self.assertEqual(reason(title="Zwischenmiete in Berlin"), "short_term")
        self.assertEqual(reason(title="Untermiete befristet"), "short_term")
        self.assertEqual(reason(title="Wohnung ab 01.03. bis 31.05."), "short_term")
        self.assertEqual(reason(title="Kein Jobcenter erwünscht"), "jobcenter")
        self.assertEqual(reason(title="Kein Bürgergeld erwünscht"), "jobcenter")
        self.assertEqual(reason(title="WG-Zimmer in Berlin"), "wg")
        self.assertEqual(reason(title="Wohngemeinschaft sucht Mitbewohner"), "wg")
        self.assertEqual(reason(title="Möblierte Wohnung in Berlin"), "furnished")
        self.assertEqual(reason(title="Teilmöbliert in Berlin"), "furnished")
        self.assertEqual(reason(title="Unmöblierte Wohnung in Berlin"), "")
        self.assertEqual(reason(title="Wohnung mit Balkon", district="Potsdam"),
                         "not_berlin")
        self.assertEqual(reason(title="Wohnung mit Balkon"), "")

    def test_eligible_is_negated_reason(self):
        ok = mkad("ka:1", "kleinanzeigen", "https://x/1", title="Wohnung in Berlin")
        bad = mkad("ka:2", "kleinanzeigen", "https://x/2", title="Tauschwohnung")
        self.assertTrue(_ka_eligible(ok))
        self.assertFalse(_ka_eligible(bad))

    def _routes(self, calls):
        def handler(request):
            url = str(request.url)
            calls.append(url)
            if "/s-anzeige/" in url:
                if "/111" in url:
                    return httpx.Response(200, text=DETAIL_OK)
                if "/333" in url:
                    return httpx.Response(200, text=DETAIL_REJECT)
                return httpx.Response(404, text="not found")
            return httpx.Response(200, text=SEARCH_HTML)
        return handler

    def test_kleinanzeigen_parses_cards_detail_and_cache(self):
        calls = []
        cfg = {"pages": {"kleinanzeigen": 1}}
        st = {"ka_detail_cache": {}, "wbs_cache": {}}

        async def run():
            transport = httpx.MockTransport(self._routes(calls))
            async with httpx.AsyncClient(transport=transport) as http:
                first = await kleinanzeigen(http, cfg, portals.NULL_DL, st=st)
                calls_after_first = list(calls)
                stats_first = dict(st["ka_filter_stats"])
                second = await kleinanzeigen(http, cfg, portals.NULL_DL, st=st)
                return first, second, calls_after_first, stats_first

        with mock.patch.object(ka, "asyncio", FakeAsync), \
                mock.patch.object(ka.random, "random", lambda: 0.0):
            first, second, calls_after_first, stats = asyncio.run(run())

        self.assertEqual([a.key for a in first], ["ka:111"])
        ad = first[0]
        self.assertEqual(ad.source, "kleinanzeigen")
        self.assertEqual(ad.price, 500)
        self.assertEqual(ad.size, 40.0)
        self.assertEqual(ad.rooms, 2.0)
        self.assertEqual(ad.district, "10315 Berlin Lichtenberg")
        self.assertEqual(ad.wbs, "required")
        self.assertEqual(ad.wbs_label, "WBS 100")
        self.assertFalse(ad.wbs_special)
        self.assertEqual(ad.developer, "Kleinanzeigen")
        self.assertIsNotNone(ad.posted)
        self.assertTrue(ad.posted_exact)
        self.assertEqual(stats["cards"], 3)
        self.assertEqual(stats["rejected"], 2)
        self.assertEqual(stats["swap"], 1)
        self.assertEqual(stats["jobcenter"], 1)
        self.assertEqual(stats["detail_checked"], 2)
        self.assertEqual(stats["kept"], 1)
        self.assertTrue(st["ka_detail_cache"]["ka:111"]["ok"])
        self.assertFalse(st["ka_detail_cache"]["ka:333"]["ok"])
        self.assertEqual(st["ka_detail_cache"]["ka:333"]["reason"], "jobcenter")
        self.assertIn(ad.url, st["wbs_cache"])
        # Second run: both decisions come from the 7-day cache, no detail GETs.
        detail_calls_first = [u for u in calls_after_first if "/s-anzeige/" in u]
        detail_calls_second = [u for u in calls[len(calls_after_first):]
                               if "/s-anzeige/" in u]
        self.assertEqual(len(detail_calls_first), 2)
        self.assertEqual(detail_calls_second, [])
        self.assertEqual([a.key for a in second], ["ka:111"])
        self.assertEqual(st["ka_filter_stats"]["detail_cached"], 2)

    def test_kleinanzeigen_http_error_raises_source_error(self):
        cfg = {"pages": {"kleinanzeigen": 1}}

        async def run():
            async with make_http({}) as http:
                await kleinanzeigen(http, cfg, portals.NULL_DL, st={})

        with mock.patch.object(ka, "asyncio", FakeAsync):
            with self.assertRaises(ka.SourceError):
                asyncio.run(run())

    def test_kleinanzeigen_stops_on_deadline(self):
        class Expired:
            def expired(self):
                return True
            def left(self):
                return 0.1
            def timeout(self, cap):
                return 1.0

        async def run():
            async with make_http({}) as http:
                return await kleinanzeigen(http, {"pages": {"kleinanzeigen": 2}},
                                           Expired(), st={})
        self.assertEqual(asyncio.run(run()), [])


if __name__ == "__main__":
    unittest.main()
