"""Portals package: page parsing, autodiscover, fetch retries, discover."""
import asyncio
import contextlib
import importlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

import portals
import portals.api as api_mod
import portals.page as page_mod
import portals.store as store_mod

fetch_mod = importlib.import_module("portals.fetch")

RealAsyncClient = httpx.AsyncClient
NULL_DL = portals.NULL_DL

HOME_HTML = """
<html><body>
  <a href="/kontakt">Kontakt</a>
  <a href="/suche-wohnungen">Wohnungen suchen</a>
  <a href="https://other.example/wohnung">Wohnung woanders</a>
</body></html>
"""

CARDS_HTML = """
<article class="item">
  <a href="/angebot/12345">Details</a>
  <h2>Helle Wohnung</h2>
  <span class="price">550 €</span>
  <span class="size">42 m²</span>
  <span class="rooms">2 Zimmer</span>
  <span class="district">Pankow</span>
  <p>WBS erforderlich, ruhige Lage</p>
</article>
<article class="item">
  <a href="/angebot/67890">Details</a>
  <h2>Zweite Wohnung</h2>
  <span class="price">700 €</span>
  <span class="size">55 m²</span>
  <span class="rooms">3 Zimmer</span>
  <span class="district">Mitte</span>
  <p>Ohne WBS</p>
</article>
<article class="item"><a href="#">kaputt</a></article>
"""

CFG = {
    "kind": "html",
    "card": "article.item",
    "link": "a",
    "title": "h2",
    "price": ".price",
    "size": ".size",
    "rooms": ".rooms",
    "district": ".district",
    "developer": "Demo",
}


async def async_noop(*args, **kwargs):
    return None


class PortalsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "portals.json"
        for attr, value in (("PORTALS_PATH", self.path),
                            ("PORTALS_LOCK", Path(self.tmp.name) / "portals.lock")):
            ctx = mock.patch.object(store_mod, attr, value)
            ctx.start()
            self.addCleanup(ctx.stop)

    def write_portals(self, data):
        self.path.write_text(json.dumps({"portals": data}), encoding="utf-8")

    def client_patch(self, handler):
        def factory(**kwargs):
            return RealAsyncClient(transport=httpx.MockTransport(handler))
        return mock.patch.object(api_mod.httpx, "AsyncClient", factory)

    def test_candidates_order_and_dedup(self):
        p = {"url": "https://x/1", "url_candidates": ["https://x/2", "https://x/1"]}
        self.assertEqual(page_mod._candidates(p, "https://x/0"),
                         ["https://x/1", "https://x/0", "https://x/2"])
        self.assertEqual(page_mod._candidates({}), [])

    def test_walk_dotted_path(self):
        obj = {"a": {"b": [{"c": 1}, {"c": 2}]}, "n": None}
        self.assertEqual(page_mod._walk(obj, "a.b[0].c"), 1)
        self.assertEqual(page_mod._walk(obj, "a.b[1].c"), 2)
        self.assertIsNone(page_mod._walk(obj, "a.b[5].c"))
        self.assertIsNone(page_mod._walk(obj, "a.missing"))
        self.assertIsNone(page_mod._walk(obj, "n.x"))
        self.assertEqual(page_mod._walk(obj, ""), obj)
        self.assertIsNone(page_mod._walk(obj, "weird[path"))

    def test_parse_html_cards(self):
        ads = page_mod._parse_html("demo", CARDS_HTML,
                                   "https://demo.example/list", CFG)
        self.assertEqual(len(ads), 2)
        first, second = ads
        self.assertEqual(first["key"], "portal:demo:12345")
        self.assertEqual(first["source"], "demo")
        self.assertEqual(first["title"], "Helle Wohnung")
        self.assertEqual(first["url"], "https://demo.example/angebot/12345")
        self.assertEqual(first["price"], 550)
        self.assertEqual(first["size"], 42.0)
        self.assertEqual(first["rooms"], 2.0)
        self.assertEqual(first["district"], "Pankow")
        self.assertEqual(first["wbs"], "required")
        self.assertEqual(first["developer"], "Demo")
        self.assertEqual(second["wbs"], "none")
        self.assertEqual(second["district"], "Mitte")
        # A listing that points to the page itself is skipped.
        html = CARDS_HTML.replace("/angebot/12345", "/list")
        ads = page_mod._parse_html("demo", html, "https://demo.example/list", CFG)
        self.assertEqual([a["key"] for a in ads], ["portal:demo:67890"])

    def test_parse_html_key_falls_back_to_hash(self):
        html = '<article class="item"><a href="/weg/ohne-nummer">x</a>' \
               '<h2>Wohnung</h2><span class="price">500 €</span>' \
               '<span class="size">40 m²</span></article>'
        ads = page_mod._parse_html("demo", html, "https://demo.example/list", CFG)
        self.assertEqual(len(ads), 1)
        self.assertTrue(ads[0]["key"].startswith("portal:demo:"))
        self.assertEqual(len(ads[0]["key"]), len("portal:demo:") + 12)

    def test_parse_page_json_with_map_and_skip_flags(self):
        p = {"kind": "json", "items": "data.items", "developer": "Demo",
             "skip_flags": ["inactive"],
             "map": {"id": "id", "url": "url", "title": "title",
                     "price": "rent", "size": "area", "rooms": "rooms",
                     "district": "district"}}
        payload = {"data": {"items": [
            {"id": 1, "url": "/x/1", "title": "Wohnung A", "rent": "650,50 €",
             "area": "45,5", "rooms": 2, "district": "Mitte"},
            {"id": 2, "inactive": True, "url": "/x/2", "title": "Inaktiv"},
            {"id": 3, "url": "/x/3", "title": "Ohne Preis", "district": "13125"},
        ]}}
        ads = page_mod._parse_page("demo", json.dumps(payload),
                                   "https://demo.example/api", p)
        self.assertEqual([a["key"] for a in ads],
                         ["portal:demo:1", "portal:demo:3"])
        a1, a3 = ads
        self.assertEqual(a1["price"], 650)
        self.assertEqual(a1["size"], 45.5)
        self.assertEqual(a1["rooms"], 2.0)
        self.assertEqual(a1["district"], "Mitte")
        self.assertEqual(a1["url"], "https://demo.example/x/1")
        self.assertIsNone(a3["price"])
        self.assertEqual(a3["district"], "13125 Pankow")

    def test_parse_page_next_data_raw_items(self):
        data = {"props": {"pageProps": {"items": [
            {"key": "portal:demo:1", "source": "demo", "title": "X",
             "url": "https://demo.example/1", "price": 500}]}}}
        html = ("<html><body><script id=\"__NEXT_DATA__\" "
                "type=\"application/json\">" + json.dumps(data) +
                "</script></body></html>")
        p = {"kind": "next", "items": "props.pageProps.items"}
        items = page_mod._parse_page("demo", html, "https://demo.example/", p)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["title"], "X")
        with self.assertRaises(portals.PortalError):
            page_mod._parse_page("demo", "<html>no data</html>",
                                 "https://demo.example/", p)

    def test_parse_page_bad_json_raises_portal_error(self):
        p = {"kind": "json", "items": "items"}
        with self.assertRaises(portals.PortalError):
            page_mod._parse_page("demo", "<html>not json</html>",
                                 "https://demo.example/api", p)

    def test_autodiscover_finds_search_page(self):
        seen = []

        def handler(request):
            url = str(request.url)
            seen.append(url)
            if url == "https://demo.example/":
                return httpx.Response(200, text=HOME_HTML)
            if url == "https://demo.example/suche-wohnungen":
                return httpx.Response(200, text=CARDS_HTML)
            return httpx.Response(404, text="not found")

        p = dict(CFG, home="https://demo.example/")
        async def run():
            transport = httpx.MockTransport(handler)
            async with RealAsyncClient(transport=transport) as http:
                return await api_mod.autodiscover(http, "demo", p, NULL_DL)
        found = asyncio.run(run())
        self.assertEqual(found, "https://demo.example/suche-wohnungen")
        self.assertIn("https://demo.example/suche-wohnungen", seen)
        self.assertNotIn("https://other.example/wohnung", seen)
        self.assertNotIn("https://demo.example/kontakt", seen)

    def test_autodiscover_without_home_returns_none(self):
        async def run():
            async with RealAsyncClient(
                    transport=httpx.MockTransport(lambda r: httpx.Response(500))) as http:
                return await api_mod.autodiscover(http, "demo", CFG, NULL_DL)
        self.assertIsNone(asyncio.run(run()))

    def test_fetch_retries_after_server_error(self):
        calls = {"n": 0}

        def handler(request):
            if str(request.url) == "https://demo.example/list":
                calls["n"] += 1
                if calls["n"] == 1:
                    return httpx.Response(500, text="error")
                return httpx.Response(200, text=CARDS_HTML)
            return httpx.Response(404)

        p = dict(CFG, url="https://demo.example/list")
        with mock.patch("asyncio.sleep", new=async_noop):
            async def run():
                async with RealAsyncClient(
                        transport=httpx.MockTransport(handler)) as http:
                    return await portals.fetch(http, "demo", p, dl=NULL_DL)
            ads, used = asyncio.run(run())
        self.assertEqual(used, "https://demo.example/list")
        self.assertEqual([a["key"] for a in ads],
                         ["portal:demo:12345", "portal:demo:67890"])
        self.assertEqual(calls["n"], 2)

    def test_fetch_uses_autodiscover_when_candidates_fail(self):
        def handler(request):
            url = str(request.url)
            if url == "https://demo.example/old":
                return httpx.Response(404, text="gone")
            if url == "https://demo.example/":
                return httpx.Response(200, text=HOME_HTML)
            if url == "https://demo.example/suche-wohnungen":
                return httpx.Response(200, text=CARDS_HTML)
            return httpx.Response(404)

        p = dict(CFG, url="https://demo.example/old",
                 home="https://demo.example/")
        with mock.patch("asyncio.sleep", new=async_noop):
            async def run():
                async with RealAsyncClient(
                        transport=httpx.MockTransport(handler)) as http:
                    return await portals.fetch(http, "demo", p, dl=NULL_DL)
            ads, used = asyncio.run(run())
        self.assertEqual(used, "https://demo.example/suche-wohnungen")
        self.assertEqual(len(ads), 2)

    def test_fetch_empty_page_raises_portal_empty(self):
        def handler(request):
            return httpx.Response(200, text="<html><body>leer</body></html>")

        p = dict(CFG, url="https://demo.example/list")
        with mock.patch("asyncio.sleep", new=async_noop):
            async def run():
                async with RealAsyncClient(
                        transport=httpx.MockTransport(handler)) as http:
                    return await portals.fetch(http, "demo", p, dl=NULL_DL)
            with self.assertRaises(portals.PortalEmpty):
                asyncio.run(run())

    def test_fetch_without_url_or_home_raises(self):
        async def run():
            async with RealAsyncClient(
                    transport=httpx.MockTransport(lambda r: httpx.Response(404))) as http:
                return await api_mod.fetch(http, "demo", dict(CFG), dl=NULL_DL)
        with self.assertRaises(portals.PortalError):
            asyncio.run(run())

    def test_quick_count_statuses(self):
        def handler(request):
            url = str(request.url)
            if url.endswith("/ok"):
                return httpx.Response(200, text=CARDS_HTML)
            if url.endswith("/bad"):
                return httpx.Response(200, text="not json")
            if url.endswith("/forbidden"):
                return httpx.Response(403, text="no")
            raise httpx.ConnectError("down")

        async def run():
            async with RealAsyncClient(
                    transport=httpx.MockTransport(handler)) as http:
                ok = await fetch_mod._quick_count(http, "demo", "https://x/ok",
                                                  CFG, NULL_DL)
                bad = await fetch_mod._quick_count(
                    http, "demo", "https://x/bad", {"kind": "json"}, NULL_DL)
                forbidden = await fetch_mod._quick_count(
                    http, "demo", "https://x/forbidden", CFG, NULL_DL)
                net = await fetch_mod._quick_count(http, "demo", "https://x/net",
                                                   CFG, NULL_DL)
                return ok, bad, forbidden, net
        self.assertEqual(asyncio.run(run()), (2, -3, -2, -1))

    def test_discover_saves_url_and_discover_all_continues(self):
        demo = dict(CFG, enabled=True, home="https://demo.example/")
        bad = {"enabled": True, "kind": "html", "home": "https://bad.example/"}

        def handler(request):
            url = str(request.url)
            if url == "https://demo.example/":
                return httpx.Response(200, text=HOME_HTML)
            if url == "https://demo.example/suche-wohnungen":
                return httpx.Response(200, text=CARDS_HTML)
            return httpx.Response(500, text="down")

        self.write_portals({"demo": demo, "bad": bad})
        with self.client_patch(handler), mock.patch("asyncio.sleep", new=async_noop):
            found = asyncio.run(portals.discover("demo"))
            self.assertEqual(found, "https://demo.example/suche-wohnungen")
            saved = json.loads(self.path.read_text(encoding="utf-8"))
            self.assertEqual(saved["portals"]["demo"]["url"], found)
            self.assertIsNone(asyncio.run(portals.discover("bad")))
            all_found = asyncio.run(portals.discover_all())
        self.assertEqual(all_found, {"bad": None, "demo": found})

    def test_discover_without_platform_does_not_save(self):
        self.write_portals({"demo": dict(CFG, enabled=True,
                                         home="https://demo.example/")})

        def handler(request):
            if str(request.url) == "https://demo.example/":
                return httpx.Response(200, text=HOME_HTML)
            return httpx.Response(404)

        with self.client_patch(handler), mock.patch("asyncio.sleep", new=async_noop):
            self.assertIsNone(asyncio.run(portals.discover("demo")))
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(saved["portals"]["demo"].get("url", ""), "")

    def test_probe_and_doctor_output(self):
        self.write_portals({
            "demo": dict(CFG, enabled=True, url="https://demo.example/list"),
            "nourl": {"enabled": False, "kind": "html"},
        })

        def handler(request):
            if str(request.url) == "https://demo.example/list":
                return httpx.Response(200, text=CARDS_HTML)
            return httpx.Response(404)

        with self.client_patch(handler):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                asyncio.run(portals.probe("demo", show=1))
                asyncio.run(portals.probe("nourl"))
            text = out.getvalue()
            self.assertIn("=== demo", text)
            self.assertIn("карточек: 2", text)
            self.assertIn("нет ни url, ни url_candidates", text)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                asyncio.run(portals.doctor())
            text = out.getvalue()
            self.assertIn("--- demo kind=html", text)
            self.assertIn("https://demo.example/list -> 2", text)
            self.assertIn("--- nourl (выкл)", text)

    def test_probe_falls_back_to_autodiscover(self):
        self.write_portals({"demo": dict(CFG, enabled=True,
                                         url="https://demo.example/old",
                                         home="https://demo.example/")})

        def handler(request):
            url = str(request.url)
            if url == "https://demo.example/old":
                return httpx.Response(404)
            if url == "https://demo.example/":
                return httpx.Response(200, text=HOME_HTML)
            if url == "https://demo.example/suche-wohnungen":
                return httpx.Response(200, text=CARDS_HTML)
            return httpx.Response(404)

        with self.client_patch(handler), mock.patch("asyncio.sleep", new=async_noop):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                asyncio.run(portals.probe("demo"))
        self.assertIn("autodiscover: https://demo.example/suche-wohnungen",
                      out.getvalue())

    def test_probe_all_reports_error_and_continues(self):
        self.write_portals({"a": dict(CFG, enabled=True), "b": dict(CFG, enabled=True)})

        async def fake_probe(name, show=2):
            print(f"=== {name}")
            if name == "a":
                raise RuntimeError("boom")

        with mock.patch.object(api_mod, "probe", fake_probe):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                asyncio.run(portals.probe_all())
        text = out.getvalue()
        self.assertIn("=== a :: ERROR boom", text)
        self.assertIn("=== b", text)


if __name__ == "__main__":
    unittest.main()
