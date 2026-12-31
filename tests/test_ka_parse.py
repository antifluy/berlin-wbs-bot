"""Kleinanzeigen: WBS/price from description, unnamed commercial ads."""
import asyncio
import unittest
from unittest import mock

import httpx

import portals
import support  # noqa: F401  (sets BOT_TOKEN and sys.path)
import wbsbot.sources.ka as ka
from support import mkad
from wbsbot.sources.ka import (_ka_detail_price, _ka_reject_reason,
                               kleinanzeigen)

NOW = 1800000000


class FakeAsync:
    @staticmethod
    async def sleep(_seconds):
        return None


class FakeTime:
    @staticmethod
    def time():
        return NOW


def _card(adid, title="Wohnung in Berlin", price="500 €"):
    return f"""
  <li class="j-adlistitem adlist--item" data-adid="{adid}"
      data-href="/s-anzeige/wohnung/{adid}-203-1">
    <strong class="adlist--item--boldtitle">
      <a href="/s-anzeige/wohnung/{adid}-203-1">{title}</a>
    </strong>
    <div class="adlist--item--info">
      <div class="adlist--item--info--location">10315 Berlin Lichtenberg</div>
      <div class="adlist--item--info--date">Heute, 10:00</div>
    </div>
    <div class="adlist--item--price">{price}</div>
    <span class="simpletag">40 m²</span><span class="simpletag">2 Zi.</span>
  </li>"""


def _search_page(cards, sellers=None):
    pushes = []
    for adid, stype in (sellers or {}).items():
        pushes.append(
            "items.push({ item_id: '%s', item_name: 'x', "
            "price: '500.00', ad_seller_type: "
            "SELLER_TYPE_MAP['%s'.trim().toUpperCase()] || 'unknown' });"
            % (adid, stype))
    script = ("const SELLER_TYPE_MAP = { PRIVATE: 'Private', "
              "TRADE: 'Trade' };\nlet items = [];\n" + "\n".join(pushes))
    return (f"<html><body><script>{script}</script>"
            f"<ul>{''.join(cards)}</ul></body></html>")


def _detail_page(desc, postertype="Privater Nutzer", name="Chris"):
    h2 = f"<h2>{name}</h2>" if name is not None else ""
    return (f"<html><body><p id=\"viewad-description-text\">{desc}</p>"
            f"<div id=\"vip-userprofile\" "
            f"class=\"userprofile-teaser is-active\">{h2}"
            f"<span class=\"userprofile-teaser--postertype\">"
            f"{postertype}</span></div></body></html>")


def _run(search_html, routes, st=None, pages=1):
    """Run kleinanzeigen() with a mock HTTP transport.

    routes: adid -> (status, text) or an exception to raise.
    """
    calls = []
    cfg = {"pages": {"kleinanzeigen": pages}}
    st = st if st is not None else {}
    st.setdefault("ka_detail_cache", {})
    st.setdefault("wbs_cache", {})

    def handler(request):
        url = str(request.url)
        calls.append(url)
        if "/s-anzeige/" in url:
            for adid, resp in routes.items():
                if f"/{adid}-" in url:
                    if isinstance(resp, Exception):
                        raise resp
                    status, text = resp
                    return httpx.Response(status, text=text)
            return httpx.Response(404, text="not found")
        return httpx.Response(200, text=search_html)

    async def go():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as http:
            return await kleinanzeigen(http, cfg, portals.NULL_DL, st=st)

    with mock.patch.object(ka, "asyncio", FakeAsync), \
            mock.patch.object(ka.random, "random", lambda: 0.0), \
            mock.patch.object(ka, "time", FakeTime), \
            mock.patch.object(ka, "KA_EXTRA_QUERIES", ()):
        ads = asyncio.run(go())
    return ads, calls, st


class KleinanzeigenParseBranchTests(unittest.TestCase):
    def test_wbs_none_and_required_from_description(self):
        cards = [_card("201", title="Wohnung A in Berlin"),
                 _card("202", title="Wohnung B in Berlin"),
                 _card("203", title="Wohnung C in Berlin")]
        search = _search_page(cards, {"201": "PRIVATE", "202": "PRIVATE",
                                      "203": "PRIVATE"})
        details = {
            "201": (200, _detail_page(
                "Unmöblierte Wohnung, langfristig. WBS nicht erforderlich.")),
            "202": (200, _detail_page(
                "Unmöblierte Wohnung, langfristig. WBS erforderlich.")),
            "203": (200, _detail_page(
                "Unmöblierte Wohnung, langfristig. WBS 140 erforderlich.")),
        }
        ads, calls, st = _run(search, details)
        self.assertEqual([a.key for a in ads],
                         ["ka:201", "ka:202", "ka:203"])
        by_key = {a.key: a for a in ads}
        self.assertEqual(by_key["ka:201"].wbs, "none")
        self.assertEqual(by_key["ka:201"].wbs_label, "")
        self.assertEqual(by_key["ka:202"].wbs, "required")
        self.assertEqual(by_key["ka:202"].wbs_label, "")
        self.assertEqual(by_key["ka:203"].wbs, "required")
        self.assertEqual(by_key["ka:203"].wbs_label, "WBS 140")
        self.assertEqual(st["ka_detail_cache"]["ka:201"]["wbs"], "none")
        # Second run: all three come from the cache and keep their WBS state.
        ads2, calls2, st = _run(search, details, st=st)
        self.assertEqual([u for u in calls2 if "/s-anzeige/" in u], [])
        self.assertEqual([a.wbs for a in ads2],
                         ["none", "required", "required"])
        self.assertEqual([a.wbs_label for a in ads2],
                         ["", "", "WBS 140"])
        self.assertEqual(st["ka_filter_stats"]["detail_cached"], 3)

    def test_detail_price_only_moves_up(self):
        cards = [_card("301", price="500 €"), _card("302", price="800 €"),
                 _card("303", price="Preis auf Anfrage")]
        search = _search_page(cards, {"301": "PRIVATE", "302": "PRIVATE",
                                      "303": "PRIVATE"})
        details = {
            "301": (200, _detail_page(
                "Unmöblierte Wohnung, langfristig. "
                "Warmmiete 700 €. Kaution 1200 €.")),
            "302": (200, _detail_page(
                "Unmöblierte Wohnung, langfristig. "
                "Nettokaltmiete 540 €, Warmmiete 700 €.")),
            "303": (200, _detail_page(
                "Unmöblierte Wohnung, langfristig. Miete: 650 €.")),
        }
        ads, calls, st = _run(search, details)
        prices = {a.key: a.price for a in ads}
        self.assertEqual(prices, {"ka:301": 700, "ka:302": 800,
                                  "ka:303": 650})
        cache = st["ka_detail_cache"]
        self.assertEqual(cache["ka:301"]["price"], 700)
        self.assertEqual(cache["ka:302"]["price"], 800)
        self.assertEqual(cache["ka:303"]["price"], 650)

    def test_detail_price_ignores_deposit(self):
        self.assertIsNone(_ka_detail_price("Kaution 1200 €"))
        self.assertEqual(
            _ka_detail_price("Nettokaltmiete 620 €, Kaution 1200 €"), 620)
        self.assertEqual(_ka_detail_price("620 € warm, Kaution 1200 €"),
                         620)
        self.assertEqual(
            _ka_detail_price("Warmmiete 700 €. Kaution: 1.400 €"), 700)

    def test_commercial_without_name_rejected(self):
        ad = mkad("ka:1", "kleinanzeigen", "https://x/1",
                  title="Wohnung in Berlin", seller_type="commercial",
                  seller_name="")
        self.assertEqual(_ka_reject_reason(ad), "")
        self.assertEqual(_ka_reject_reason(ad, checked=True), "advertiser")

        search = _search_page([_card("401")], {"401": "COMMERCIAL"})
        detail = _detail_page("Unmöblierte Wohnung, langfristig.",
                              "Gewerblicher Nutzer", None)
        ads, calls, st = _run(search, {"401": (200, detail)})
        self.assertEqual(ads, [])
        stats = st["ka_filter_stats"]
        self.assertEqual(stats["cards"], 1)
        self.assertEqual(stats["kept"], 0)
        self.assertEqual(stats["rejected"], 1)
        self.assertEqual(stats["detail_checked"], 1)
        self.assertEqual(stats["detail_rejected"], 1)
        self.assertEqual(stats["advertiser"], 1)
        entry = st["ka_detail_cache"]["ka:401"]
        self.assertFalse(entry["ok"])
        self.assertEqual(entry["reason"], "advertiser")
        self.assertEqual(st["wbs_cache"], {})

    def test_missing_detail_rejects_unnamed_commercial(self):
        search = _search_page([_card("402")], {"402": "COMMERCIAL"})
        ads, calls, st = _run(search, {"402": (500, "server error")})
        self.assertEqual(ads, [])
        stats = st["ka_filter_stats"]
        self.assertEqual(stats["kept"], 0)
        self.assertEqual(stats["rejected"], 1)
        self.assertEqual(stats["detail_rejected"], 1)
        self.assertEqual(stats["advertiser"], 1)
        self.assertNotIn("ka:402", st["ka_detail_cache"])


if __name__ == "__main__":
    unittest.main()
