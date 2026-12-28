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
    _ka_detail_price, _ka_eligible, _ka_reject_reason, _ka_search_url,
    kleinanzeigen,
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

NEW_SEARCH_HTML = """
<script>
  const SELLER_TYPE_MAP = { PRIVATE: 'Private', TRADE: 'Trade' };
  let items = [];
  items.push({ item_id: '501', item_name: 'Helle Wohnung', price: '540.00', ad_seller_type: SELLER_TYPE_MAP['PRIVATE'.trim().toUpperCase()] });
  items.push({ item_id: '502', item_name: 'Makler', price: '500.00', ad_seller_type: SELLER_TYPE_MAP['COMMERCIAL'.trim().toUpperCase()] });
  items.push({ item_id: '503', item_name: 'Vonovia', price: '450.00', ad_seller_type: SELLER_TYPE_MAP['COMMERCIAL'.trim().toUpperCase()] });
</script>
<ul>
  <li class="j-adlistitem adlist--item" data-adid="501" data-href="/s-anzeige/helle-wohnung/501-203-1">
    <strong class="adlist--item--boldtitle"><a href="/s-anzeige/helle-wohnung/501-203-1">Helle 1-Zimmer-Wohnung in Berlin-Britz</a></strong>
    <div class="adlist--item--info">
      <div class="adlist--item--info--location">12347 Berlin Britz</div>
      <div class="adlist--item--info--date">Heute, 10:00</div>
    </div>
    <div class="adlist--item--price">540 €</div>
    <span class="simpletag">39 m²</span><span class="simpletag">1 Zi.</span>
  </li>
  <li class="j-adlistitem adlist--item" data-adid="502" data-href="/s-anzeige/makler-wohnung/502-203-1">
    <strong class="adlist--item--boldtitle"><a href="/s-anzeige/makler-wohnung/502-203-1">Schöne 2-Zimmer-Wohnung in Berlin-Mitte</a></strong>
    <div class="adlist--item--info"><div class="adlist--item--info--location">10115 Berlin Mitte</div></div>
    <div class="adlist--item--price">500 €</div>
    <span class="simpletag">45 m²</span><span class="simpletag">2 Zi.</span>
  </li>
  <li class="j-adlistitem adlist--item" data-adid="503" data-href="/s-anzeige/neubau-wohnung/503-203-1">
    <strong class="adlist--item--boldtitle"><a href="/s-anzeige/neubau-wohnung/503-203-1">Neubau 2-Zimmer-Wohnung in Berlin-Spandau</a></strong>
    <div class="adlist--item--info"><div class="adlist--item--info--location">13585 Berlin Spandau</div></div>
    <div class="adlist--item--price">450 €</div>
    <span class="simpletag">42 m²</span><span class="simpletag">2 Zi.</span>
  </li>
</ul>
"""

NEW_DETAIL_501 = """
<div id="viewad-description-text">
  Ab sofort vermiete ich eine 39 m² Wohnung. Nettokaltmiete 540 €,
  Nebenkosten 160 €, Warmmiete 700 €. Anmeldung möglich.
</div>
<div id="vip-userprofile" class="userprofile-teaser is-active">
  <h2>Chris</h2>
  <span class="userprofile-teaser--postertype">Privater Nutzer</span>
</div>
"""

NEW_DETAIL_502 = """
<div id="viewad-description-text">
  Schöne unmöblierte Wohnung, langfristig, WBS nicht erforderlich.
</div>
<div id="vip-userprofile" class="userprofile-teaser is-active">
  <h2>Engel &amp; Völkers Berlin</h2>
  <span class="userprofile-teaser--postertype">Gewerblicher Nutzer</span>
</div>
"""

NEW_DETAIL_503 = """
<div id="viewad-description-text">
  Unmöblierte Neubauwohnung, langfristig, WBS nicht erforderlich.
</div>
<div id="vip-userprofile" class="userprofile-teaser is-active">
  <h2>Vonovia SE - Kundenservice</h2>
  <span class="userprofile-teaser--postertype">Gewerblicher Nutzer</span>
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
        # Furniture: furnished, fittings, inventory, takeover fees.
        self.assertEqual(reason(title="Vollständig eingerichtet in Berlin"),
                         "furnished")
        self.assertEqual(reason(title="Möbeliert in Berlin"), "furnished")
        self.assertEqual(reason(title="Wohnung mit Möbelübernahme"), "furnished")
        self.assertEqual(reason(title="Inventarübernahme, 2 Zimmer"), "furnished")
        self.assertEqual(reason(title="Long term contract incl. furniture"),
                         "furnished")
        self.assertEqual(reason(title="Nachmieter gesucht|2 Zimmer, 39 qm|gegen Abschlag|Steglitz Berlin"),
                         "furnished")
        self.assertEqual(reason(title="Nachmieter gesucht 2 Zimmer Wohnung mit Abstand"),
                         "furnished")
        self.assertEqual(reason(title="Wohnung mit Abstand zur S-Bahn"), "")
        self.assertEqual(reason(title="Wohnung ohne Möbel in Berlin"), "")
        self.assertEqual(reason(title="Wohnung ohne Einrichtung in Berlin"), "")
        self.assertEqual(reason(title="Inneneinrichtung in Weiß- und Holztönen"),
                         "furnished")
        # Short-term: sublet, limited duration, English markers.
        self.assertEqual(reason(title="Vermietung ist auf zwei Jahre angelegt"),
                         "short_term")
        self.assertEqual(reason(title="Wohnung für 6 Monate in Berlin"),
                         "short_term")
        self.assertEqual(reason(title="Loft Apartment | Sublet"), "short_term")
        self.assertEqual(reason(title="Cosy flat, short-term rental"),
                         "short_term")
        self.assertEqual(reason(title="2–6 Month Stays in Berlin"), "short_term")
        self.assertEqual(reason(title="Unbefristete Wohnung in Berlin"), "")
        self.assertEqual(reason(title="Nicht befristet, 2 Zimmer"), "")
        # Jobcenter: registration, only employed, no benefits.
        self.assertEqual(reason(title="1 Zimmer Wohnung (KEINE ANMELDUNG!)"),
                         "jobcenter")
        self.assertEqual(reason(title="Anmeldung gibts nicht, 2 Zimmer"),
                         "jobcenter")
        self.assertEqual(reason(title="Wohnung, nur Berufstätige"), "jobcenter")
        self.assertEqual(reason(title="Wir suchen absofort eine berufstätige Person"),
                         "jobcenter")
        self.assertEqual(reason(title="Festanstellung erforderlich"), "jobcenter")
        self.assertEqual(reason(title="Keine Sozialleistungen erwünscht"),
                         "jobcenter")
        self.assertEqual(reason(title="Nur Selbstzahler, 2 Zimmer"), "jobcenter")
        self.assertEqual(reason(title="Bitte keine Anfragen ob Jobcenter möglich ist. Nein"),
                         "jobcenter")
        self.assertEqual(reason(title="Anmeldung möglich, helle Wohnung"), "")
        # Rooms, WBS special needs, advertisers.
        self.assertEqual(reason(title="Großes Zimmer Berlin mit Balkon"), "wg")
        self.assertEqual(reason(title="2 Zimmer Wohnung in Berlin"), "")
        self.assertEqual(reason(title="Wohnung in Berlin", wbs_special=True), "wbs")
        self.assertEqual(reason(title="Wohnung in Berlin", seller_type="commercial",
                                seller_name="Engel & Völkers Berlin"),
                         "advertiser")
        self.assertEqual(reason(title="Wohnung in Berlin", seller_type="commercial",
                                seller_name="Vonovia SE"), "")
        self.assertEqual(reason(title="Wohnung in Berlin", seller_type="commercial",
                                seller_name="Wohnungsgenossenschaft Mitte eG"), "")
        self.assertEqual(reason(title="Wohnung in Berlin", seller_type="private",
                                seller_name="Chris"), "")
        ad = mkad("ka:9", "kleinanzeigen", "https://x/9", title="Wohnung in Berlin",
                  seller_type="commercial")
        self.assertEqual(_ka_reject_reason(ad), "")
        self.assertEqual(_ka_reject_reason(ad, checked=True), "advertiser")

    def test_detail_price_and_seller_helpers(self):
        self.assertEqual(_ka_detail_price(
            "Nettokaltmiete 540 €, Nebenkosten 160 €, Warmmiete 700 € monatlich"),
            700)
        self.assertEqual(_ka_detail_price("620 € warm, Kaution 1200 €"), 620)
        self.assertEqual(_ka_detail_price("Miete: 719 €"), 719)
        self.assertIsNone(_ka_detail_price("Keine Preisangabe"))
        self.assertEqual(ka._ka_seller_types(NEW_SEARCH_HTML),
                         {"501": "private", "502": "commercial",
                          "503": "commercial"})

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

    def test_kleinanzeigen_strict_seller_price_and_new_layout(self):
        def handler(request):
            url = str(request.url)
            if "/s-anzeige/" in url:
                if "/501" in url:
                    return httpx.Response(200, text=NEW_DETAIL_501)
                if "/502" in url:
                    return httpx.Response(200, text=NEW_DETAIL_502)
                if "/503" in url:
                    return httpx.Response(200, text=NEW_DETAIL_503)
                return httpx.Response(404, text="not found")
            return httpx.Response(200, text=NEW_SEARCH_HTML)

        cfg = {"pages": {"kleinanzeigen": 1}}
        st = {"ka_detail_cache": {}, "wbs_cache": {}}

        async def run():
            transport = httpx.MockTransport(handler)
            async with httpx.AsyncClient(transport=transport) as http:
                return await kleinanzeigen(http, cfg, portals.NULL_DL, st=st)

        with mock.patch.object(ka, "asyncio", FakeAsync), \
                mock.patch.object(ka.random, "random", lambda: 0.0):
            ads = asyncio.run(run())

        self.assertEqual([a.key for a in ads], ["ka:501", "ka:503"])
        a501, a503 = ads
        self.assertEqual(a501.title, "Helle 1-Zimmer-Wohnung in Berlin-Britz")
        self.assertEqual(a501.district, "12347 Berlin Britz")
        self.assertEqual(a501.price, 700)
        self.assertEqual(a501.seller_type, "private")
        self.assertEqual(a501.seller_name, "Chris")
        self.assertIsNotNone(a501.posted)
        self.assertTrue(a501.posted_exact)
        self.assertEqual(a503.seller_type, "commercial")
        self.assertEqual(a503.seller_name, "Vonovia SE - Kundenservice")
        self.assertEqual(a503.wbs, "none")
        stats = st["ka_filter_stats"]
        self.assertEqual(stats["cards"], 3)
        self.assertEqual(stats["kept"], 2)
        self.assertEqual(stats["rejected"], 1)
        self.assertEqual(stats["advertiser"], 1)
        self.assertEqual(stats["detail_checked"], 3)
        self.assertFalse(st["ka_detail_cache"]["ka:502"]["ok"])
        self.assertEqual(st["ka_detail_cache"]["ka:502"]["reason"],
                         "advertiser")
        self.assertEqual(st["ka_detail_cache"]["ka:501"]["price"], 700)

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
