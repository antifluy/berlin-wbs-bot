"""Kleinanzeigen: cache expiry/version/trim, detail errors and deadlines."""
import asyncio
import unittest
from unittest import mock

import httpx

import portals
import support  # noqa: F401  (sets BOT_TOKEN and sys.path)
import wbsbot.sources.ka as ka
from support import mkad
from wbsbot.sources.ka import _ka_fetch_detail, kleinanzeigen
from wbsbot.sources.ka_rules import KA_CACHE_VERSION

NOW = 1800000000
DETAIL_URL = "https://www.kleinanzeigen.de/s-anzeige/wohnung/111-203-1"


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


class KleinanzeigenCacheTests(unittest.TestCase):
    def test_expired_cache_entry_is_removed_and_refetched(self):
        search = _search_page([_card("111")], {"111": "PRIVATE"})
        st = {"ka_detail_cache": {
            "ka:111": {"v": KA_CACHE_VERSION, "ts": NOW - 7 * 86400 - 1,
                       "ok": False, "reason": "short_term"},
            "ka:old": {"v": KA_CACHE_VERSION, "ts": NOW - 8 * 86400,
                       "ok": True},
        }}
        detail = _detail_page("Unmöblierte Wohnung, langfristig.")
        ads, calls, st = _run(search, {"111": (200, detail)}, st=st)
        detail_calls = [u for u in calls if "/s-anzeige/" in u]
        self.assertEqual(len(detail_calls), 1)
        self.assertEqual([a.key for a in ads], ["ka:111"])
        stats = st["ka_filter_stats"]
        self.assertEqual(stats["detail_cached"], 0)
        self.assertEqual(stats["detail_checked"], 1)
        self.assertEqual(stats["short_term"], 0)
        self.assertEqual(stats["kept"], 1)
        self.assertNotIn("ka:old", st["ka_detail_cache"])
        entry = st["ka_detail_cache"]["ka:111"]
        self.assertEqual(entry["v"], KA_CACHE_VERSION)
        self.assertEqual(entry["ts"], NOW)
        self.assertTrue(entry["ok"])

    def test_foreign_cache_version_is_ignored(self):
        search = _search_page([_card("111")], {"111": "PRIVATE"})
        detail = _detail_page("Schöne unmöblierte Wohnung, langfristig, "
                              "WBS 140 erforderlich. Warmmiete 700 €.")
        cases = [
            ("old version", {"v": KA_CACHE_VERSION - 1, "ts": NOW,
                             "ok": True, "label": "WBS 100",
                             "special": False, "wbs": "none", "price": 10}),
            ("no version", {"ts": NOW, "ok": True, "label": "WBS 100",
                            "special": False, "wbs": "none", "price": 10}),
        ]
        for label, entry in cases:
            with self.subTest(case=label):
                st = {"ka_detail_cache": {"ka:111": dict(entry)}}
                ads, calls, st = _run(search, {"111": (200, detail)},
                                      st=st)
                self.assertEqual(len(
                    [u for u in calls if "/s-anzeige/" in u]), 1)
                self.assertEqual([a.key for a in ads], ["ka:111"])
                ad = ads[0]
                self.assertEqual(ad.price, 700)
                self.assertEqual(ad.wbs, "required")
                self.assertEqual(ad.wbs_label, "WBS 140")
                stats = st["ka_filter_stats"]
                self.assertEqual(stats["detail_cached"], 0)
                self.assertEqual(stats["detail_checked"], 1)
                saved = st["ka_detail_cache"]["ka:111"]
                self.assertEqual(saved["v"], KA_CACHE_VERSION)
                self.assertEqual(saved["price"], 700)

    def test_detail_error_keeps_card_without_cache(self):
        cases = [
            ("http 500", (500, "server error")),
            ("http 404", (404, "not found")),
            ("network error", httpx.ConnectError("boom")),
            ("empty page", (200, "<html><body></body></html>")),
        ]
        for label, resp in cases:
            with self.subTest(case=label):
                search = _search_page([_card("111")], {"111": "PRIVATE"})
                ads, calls, st = _run(search, {"111": resp})
                self.assertEqual([a.key for a in ads], ["ka:111"])
                self.assertEqual(ads[0].seller_type, "private")
                self.assertEqual(ads[0].seller_name, "")
                self.assertNotIn("ka:111", st["ka_detail_cache"])
                stats = st["ka_filter_stats"]
                self.assertEqual(stats["detail_checked"], 0)
                self.assertEqual(stats["detail_rejected"], 0)
                self.assertEqual(stats["kept"], 1)
                self.assertEqual(stats["rejected"], 0)
                self.assertEqual(len(
                    [u for u in calls if "/s-anzeige/" in u]), 1)

    def test_detail_error_without_seller_type_passes_unchecked(self):
        # Current fallback: no detail and no seller type from the search
        # means no detail/seller check, the card is kept without a cache hit.
        search = _search_page([_card("111")], {})
        ads, calls, st = _run(search, {"111": (500, "server error")})
        self.assertEqual([a.key for a in ads], ["ka:111"])
        self.assertEqual(ads[0].seller_type, "")
        self.assertEqual(st["ka_filter_stats"]["kept"], 1)
        self.assertEqual(st["ka_filter_stats"]["detail_rejected"], 0)
        self.assertNotIn("ka:111", st["ka_detail_cache"])

    def test_detail_deadline_skips_request(self):
        class Dl:
            def __init__(self, expired=False, left=30):
                self._expired = expired
                self._left = left

            def expired(self):
                return self._expired

            def left(self):
                return self._left

            def timeout(self, cap):
                return 1.0

        ad = mkad("ka:1", "kleinanzeigen", DETAIL_URL)
        calls = []
        detail = _detail_page("Unmöblierte Wohnung, langfristig.")

        def handler(request):
            calls.append(str(request.url))
            return httpx.Response(200, text=detail)

        async def fetch(dl):
            transport = httpx.MockTransport(handler)
            async with httpx.AsyncClient(transport=transport) as http:
                return await _ka_fetch_detail(http, ad, dl)

        cases = [("expired", Dl(expired=True), False),
                 ("less than 10s", Dl(left=9.9), False),
                 ("exactly 10s", Dl(left=10.0), True)]
        for label, dl, ok in cases:
            with self.subTest(case=label):
                calls.clear()
                with mock.patch.object(ka, "asyncio", FakeAsync), \
                        mock.patch.object(ka.random, "random",
                                          lambda: 0.0):
                    res = asyncio.run(fetch(dl))
                if ok:
                    self.assertIsNotNone(res)
                    self.assertEqual(calls, [DETAIL_URL])
                else:
                    self.assertIsNone(res)
                    self.assertEqual(calls, [])

    def test_cache_trim_keeps_newest_1500(self):
        cache = {f"ka:{i}": {"v": KA_CACHE_VERSION, "ts": NOW - i - 1,
                             "ok": True} for i in range(1505)}
        st = {"ka_detail_cache": cache}
        ads, calls, st = _run(_search_page([]), {}, st=st, pages=0)
        self.assertEqual(ads, [])
        self.assertEqual(calls, [])
        cache = st["ka_detail_cache"]
        self.assertEqual(len(cache), 1500)
        self.assertIn("ka:0", cache)
        self.assertIn("ka:1499", cache)
        for i in range(1500, 1505):
            self.assertNotIn(f"ka:{i}", cache)


if __name__ == "__main__":
    unittest.main()
