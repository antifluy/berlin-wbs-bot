"""Unit tests for flatbot (no network, no real Telegram).

Run locally:  BOT_TOKEN=1:test python -m unittest discover -s tests -v
CI runs the same command in .github/workflows/tests.yml.
"""
import asyncio
import copy
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("BOT_TOKEN", "1:test")
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402

import flatbot  # noqa: E402
import watchdog  # noqa: E402


def permissive(filters=None):
    f = copy.deepcopy(flatbot.DEFAULTS["filters"])
    f.update({"max_rent_warm": 700, "min_rent_warm": 0, "min_rooms": 1.0,
              "max_rooms": 4.0, "min_size_m2": 15.0, "max_size_m2": 80.0,
              "require_price": True, "districts": [], "priority_districts": [],
              "max_walk_min_to_metro": 0, "exclude_wg": True,
              "wbs_ok_only": False, "min_jobcenter_chance": "any",
              "exclude_keywords": [], "require_keywords": [],
              "near_limit_pct": 0})
    if filters:
        f.update(filters)
    return f


def mkcfg(filters=None):
    cfg = copy.deepcopy(flatbot.DEFAULTS)
    cfg["bot_token"] = "1:test"
    cfg["filters"] = permissive(filters)
    return cfg


def mkst(users=(111, 222), filters=None, **extra):
    st = {"subs": list(users),
          "users": {str(u): {"filters": permissive(filters)} for u in users},
          "listings": {}, "hidden_by_user": {}, "applied_by_user": {},
          "reminded_by_user": {}, "hidden": {}, "seen": {}, "paused": False,
          "outbox": [], "source_stats": {}}
    st.update(extra)
    return st


def mkad(key, source, url, street="Teststraße 1", price=500, size=40.0,
         rooms=2.0, district="Lichtenberg", title="Wohnung Test", **kw):
    body = kw.pop("body", "")
    return flatbot.Ad(key=key, source=source, title=title, url=url, price=price,
                      size=size, rooms=rooms, district=district, body=body,
                      street=street, developer=None, wbs="none", **kw)


def row_of(ad, ts=1000, **extra):
    d = {"key": ad.key, "source": ad.source, "title": ad.title, "url": ad.url,
         "price": ad.price, "size": ad.size, "rooms": ad.rooms,
         "district": ad.district, "body": ad.body, "street": ad.street,
         "developer": ad.developer, "wbs": ad.wbs, "ts": ts, "added": ts}
    d.update(extra)
    return d


def make_http(routes):
    """AsyncClient whose GET returns routes[url] = (status, text)."""
    def handler(request):
        status, text = routes.get(str(request.url), (404, "not found"))
        return httpx.Response(status, text=text)
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


class BotCase(unittest.TestCase):
    def setUp(self):
        self.tg_calls = []
        self.sent = []
        self.orq = []
        self._orig = {}

        async def fake_tg_call(http, token, method, _timeout=45, **params):
            self.tg_calls.append((method, params))
            return {}

        async def fake_send(http, cfg, cid, text, reply_markup=None):
            self.sent.append((cid, text, reply_markup))
            return "ok"

        async def fake_send_or_queue(http, cfg, st, cid, text, key=None,
                                     kind="", prio=False, dl=None):
            self.orq.append((cid, kind, key, text))
            return True

        async def noop(*a, **k):
            return None

        for name, fn in (("tg_call", fake_tg_call), ("send", fake_send),
                         ("send_or_queue", fake_send_or_queue),
                         ("_enrich_wbs", noop), ("_enrich_geo", noop)):
            self._orig[name] = getattr(flatbot, name)
            setattr(flatbot, name, fn)
        self.cfg = mkcfg()

    def tearDown(self):
        for name, fn in self._orig.items():
            setattr(flatbot, name, fn)

    def cb(self, data, cid=111, mid=7):
        return {"id": "cb-" + data[:12], "from": {"id": cid, "username": "u"},
                "message": {"chat": {"id": cid}, "message_id": mid}, "data": data}

    def last_answer(self):
        answers = [p for m, p in self.tg_calls if m == "answerCallbackQuery"]
        return answers[-1] if answers else {}

    def last_edit(self):
        edits = [p for m, p in self.tg_calls if m == "editMessageText"]
        return edits[-1] if edits else {}


class MarkTests(BotCase):
    def test_hide_marks_flat_and_other_source_copies(self):
        st = mkst()
        degewo = mkad("portal:degewo:1", "degewo", "https://www.degewo.de/x/1",
                      "Amanlisweg 10", 374, 30.26, 1.0, "Lichtenberg", "1 Raum")
        copy2 = mkad("portal:immowelt:2", "immowelt",
                     "https://www.immowelt.de/expose/2", "Amanlisweg 10", 375,
                     30.26, 1.0, "Lichtenberg", "1 Raum")
        st["listings"][degewo.key] = row_of(degewo)
        st["listings"][copy2.key] = row_of(copy2)
        asyncio.run(flatbot._handle_callback(None, self.cfg, st,
                                             self.cb("hide|" + degewo.key)))
        self.assertIn(degewo.key, st["hidden_by_user"]["111"])
        self.assertTrue(flatbot._ad_marked(st, 111, copy2))
        uc1 = flatbot.user_cfg(st, self.cfg, 111)
        self.assertEqual(flatbot._user_catalog(st, uc1, 111), [])
        uc2 = flatbot.user_cfg(st, self.cfg, 222)
        self.assertEqual({r["key"] for r in flatbot._user_catalog(st, uc2, 222)},
                         {degewo.key, copy2.key})
        self.assertEqual(self.last_answer().get("text"), "🙈 Скрыто для тебя")

    def test_applied_toggle_and_keyboard_state(self):
        st = mkst()
        ad = mkad("portal:howoge:9", "howoge", "https://www.howoge.de/x/9")
        st["listings"][ad.key] = row_of(ad)
        asyncio.run(flatbot._handle_callback(None, self.cfg, st,
                                             self.cb("app|" + ad.key)))
        self.assertTrue(flatbot._key_flat_marked(st, 111, ad.key,
                                                 "applied_by_user"))
        self.assertEqual(self.last_answer().get("text"), "✅ Откликнулся")
        kb = flatbot._page_keyboard([ad.key], chat_id=111, st=st)
        texts = [b["text"] for row in kb["inline_keyboard"] for b in row]
        self.assertIn("✅ Отправлено", texts)
        self.assertIn("✉️ Письмо", texts)
        asyncio.run(flatbot._handle_callback(None, self.cfg, st,
                                             self.cb("app|" + ad.key)))
        self.assertFalse(flatbot._key_flat_marked(st, 111, ad.key,
                                                  "applied_by_user"))
        self.assertEqual(self.last_answer().get("text"), "↩️ Отметка снята")

    def test_recipients_skip_marked_user_only(self):
        st = mkst()
        ad = mkad("portal:howoge:900", "howoge", "https://www.howoge.de/x/900")
        st["listings"][ad.key] = row_of(ad)
        st["applied_by_user"]["111"] = {ad.key: 5}
        self.assertEqual(flatbot._recipients(st, self.cfg, ad), [222])
        self.assertEqual(flatbot._recipients(st, self.cfg, ad, pre=True), [222])

    def test_removed_alert_skips_applied_user(self):
        st = mkst()
        ad = mkad("portal:degewo:rem", "degewo",
                  "https://www.degewo.de/x/rem")
        st["listings"][ad.key] = row_of(ad, added=10)
        st["seen"][ad.key] = 10
        st["applied_by_user"]["111"] = {ad.key: 20}
        asyncio.run(flatbot._mark_removed(None, self.cfg, st, "degewo", [], 0,
                                          flatbot.portals.NULL_DL))
        self.assertTrue(st["listings"][ad.key].get("removed"))
        self.assertEqual([(c[0], c[1]) for c in self.orq],
                         [(222, "removed")])


class LetterTests(BotCase):
    def test_keyboard_has_letter_button(self):
        st = mkst()
        kb = flatbot._page_keyboard(["portal:howoge:1"], chat_id=111, st=st)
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
        asyncio.run(flatbot._handle_callback(None, self.cfg, st,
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
        asyncio.run(flatbot._handle_callback(
            None, self.cfg, st, self.cb("letter|" + ad.key, cid=111)))
        letter = self.sent[0][1]
        self.assertIn("Ich suche eine Arbeit.", letter)
        self.assertIn("ruhig und zuverlässig. Alle Unterlagen", letter)
        self.assertNotIn("Nichtraucher/in", letter)

    def test_owner_letter_without_state_text_uses_standard(self):
        st = mkst(owner_id=111)
        ad = mkad("portal:howoge:82", "howoge", "https://www.howoge.de/x/82")
        st["listings"][ad.key] = row_of(ad)
        asyncio.run(flatbot._handle_callback(
            None, self.cfg, st, self.cb("letter|" + ad.key, cid=111)))
        letter = self.sent[0][1]
        self.assertIn("Nichtraucher/in", letter)

    def test_non_owner_letter_ignores_owner_text(self):
        st = mkst(owner_id=111, owner_letter={
            "extra": " Nur für den Besitzer.",
            "traits": "Nur Besitzer-Traits."})
        ad = mkad("portal:howoge:79", "howoge", "https://www.howoge.de/x/79")
        st["listings"][ad.key] = row_of(ad)
        asyncio.run(flatbot._handle_callback(
            None, self.cfg, st, self.cb("letter|" + ad.key, cid=222)))
        letter = self.sent[0][1]
        self.assertNotIn("Nur für den Besitzer", letter)
        self.assertNotIn("Nur Besitzer-Traits", letter)
        self.assertIn("Nichtraucher/in", letter)

    def test_letter_callback_unknown_flat(self):
        st = mkst()
        asyncio.run(flatbot._handle_callback(
            None, self.cfg, st, self.cb("letter|portal:none:1")))
        self.assertEqual(self.last_answer().get("text"),
                         "Квартиры уже нет в списке")
        self.assertEqual(self.sent, [])


class KeywordTests(BotCase):
    def test_matches_require_and_exclude_keywords(self):
        f = permissive({"require_keywords": ["Balkon", "Aufzug"],
                        "exclude_keywords": ["Haustiere"]})
        missing = mkad("a:1", "howoge", "https://x/1",
                       body="Schöne Wohnung mit Garten")
        self.assertEqual(
            flatbot._match_reject_reason(missing, f, self.cfg, pre=True),
            "keyword")
        stopped = mkad("a:2", "howoge", "https://x/2",
                       body="Wohnung mit Balkon, keine Haustiere")
        self.assertEqual(
            flatbot._match_reject_reason(stopped, f, self.cfg, pre=True),
            "keyword")
        ok = mkad("a:3", "howoge", "https://x/3", body="Wohnung mit Aufzug")
        self.assertEqual(
            flatbot._match_reject_reason(ok, f, self.cfg, pre=True), "")
        # De umlaut/case folding: "aufzug" matches "Aufzug"
        ok2 = mkad("a:4", "howoge", "https://x/4", body="MIT AUFZUG")
        self.assertEqual(
            flatbot._match_reject_reason(ok2, f, self.cfg, pre=True), "")

    def test_add_remove_keywords_via_menu_and_message(self):
        cfg = copy.deepcopy(flatbot.DEFAULTS)
        cfg["bot_token"] = "1:test"
        st = mkst()
        st["users"]["111"].pop("filters", None)
        asyncio.run(flatbot._handle_filter_cb(None, cfg, st, 111,
                                              "f|words", self.cb("f|words")))
        self.assertIn("Слова в объявлении", self.last_edit().get("text", ""))
        # add required words by sending a message
        asyncio.run(flatbot._handle_filter_cb(
            None, cfg, st, 111, "f|kwadd|req", self.cb("f|kwadd|req")))
        self.assertEqual(st["users"]["111"]["await_kw"]["kind"], "require")
        upd = {"update_id": 1, "message": {"chat": {"id": 111},
                                           "from": {"id": 111},
                                           "text": "Balkon, Aufzug, balkon"}}
        asyncio.run(flatbot.handle_update(None, cfg, st, upd))
        self.assertEqual(st["users"]["111"]["filters"]["require_keywords"],
                         ["Balkon", "Aufzug"])
        self.assertNotIn("await_kw", st["users"]["111"])
        # add stop words: standard stop words stay in the list
        asyncio.run(flatbot._handle_filter_cb(
            None, cfg, st, 111, "f|kwadd|exc", self.cb("f|kwadd|exc")))
        upd2 = {"update_id": 2, "message": {"chat": {"id": 111},
                                            "from": {"id": 111},
                                            "text": "Haustiere\nRaucher"}}
        asyncio.run(flatbot.handle_update(None, cfg, st, upd2))
        exc = st["users"]["111"]["filters"]["exclude_keywords"]
        self.assertIn("Haustiere", exc)
        self.assertIn("Raucher", exc)
        self.assertIn("WG-Zimmer", exc)
        uc = flatbot.user_cfg(st, cfg, 111)
        self.assertEqual(
            flatbot._custom_stop_words(flatbot._keyword_lists(uc)[1]),
            ["Haustiere", "Raucher"])
        # remove first required word and one custom stop word
        asyncio.run(flatbot._handle_filter_cb(
            None, cfg, st, 111, "f|kwdel|req|0", self.cb("f|kwdel")))
        self.assertEqual(st["users"]["111"]["filters"]["require_keywords"],
                         ["Aufzug"])
        idx = exc.index("Haustiere")
        asyncio.run(flatbot._handle_filter_cb(
            None, cfg, st, 111, f"f|kwdel|exc|{idx}", self.cb("f|kwdel")))
        self.assertNotIn("Haustiere",
                         st["users"]["111"]["filters"]["exclude_keywords"])
        asyncio.run(flatbot._handle_filter_cb(
            None, cfg, st, 111, "f|kwreset", self.cb("f|kwreset")))
        exc2 = st["users"]["111"]["filters"]["exclude_keywords"]
        self.assertNotIn("Raucher", exc2)
        self.assertIn("WG-Zimmer", exc2)
        # the filter summary shows the words
        uc = flatbot.user_cfg(st, cfg, 111)
        self.assertIn("обязательно: Aufzug", "\n".join(flatbot._filter_lines(uc)))


class AliveTests(BotCase):
    URL = "https://www.kleinanzeigen.de/s-anzeige/x/123"

    def _alive(self, target, routes=None):
        async def run():
            async with make_http(routes or {}) as http:
                return await flatbot._url_alive(http, target)
        return asyncio.run(run())

    def test_url_alive_states(self):
        u = self.URL
        self.assertIs(self._alive(u, {u: (200, "<html>2 Zimmer Wohnung</html>")}), True)
        self.assertIs(self._alive(u, {u: (404, "not found")}), False)
        self.assertIs(self._alive(u, {u: (410, "gone")}), False)
        self.assertIs(self._alive(
            u, {u: (200, "Die Anzeige ist nicht mehr verfügbar.")}), False)
        self.assertIs(self._alive(
            u, {u: (200, "Leider ist das Inserat nicht mehr verfügbar")}), False)
        self.assertIs(self._alive(u, {u: (403, "blocked")}), None)
        self.assertIs(self._alive(u, {u: (503, "err")}), None)
        self.assertIs(self._alive("not-a-url"), None)

    def test_ingest_skips_dead_private_ad(self):
        st = mkst()
        dead = mkad("ka:1", "kleinanzeigen",
                    "https://www.kleinanzeigen.de/s-anzeige/tot/1",
                    street="Tote Straße 1", body="Wohnung in Berlin")
        alive = mkad("ka:2", "kleinanzeigen",
                     "https://www.kleinanzeigen.de/s-anzeige/ok/2",
                     street="Lebendigstraße 2", body="Wohnung in Berlin")
        routes = {dead.url: (404, "not found"), alive.url: (200, "ok")}

        async def run():
            async with make_http(routes) as http:
                return await flatbot._ingest(http, self.cfg, st, [dead, alive],
                                             False, 0,
                                             dl=flatbot.portals.NULL_DL)
        asyncio.run(run())
        self.assertIn(dead.key, st["listings"])
        self.assertTrue(st["listings"][dead.key].get("removed"))
        self.assertFalse(st["listings"][alive.key].get("removed"))
        self.assertEqual([(c[0], c[1], c[2]) for c in self.orq],
                         [(111, "new", alive.key), (222, "new", alive.key)])

    def test_applied_button_checks_link(self):
        st = mkst()
        dead = mkad("portal:degewo:dead", "degewo",
                    "https://www.degewo.de/x/dead")
        st["listings"][dead.key] = row_of(dead)
        routes = {dead.url: (404, "not found")}

        async def run():
            async with make_http(routes) as http:
                await flatbot._handle_callback(http, self.cfg, st,
                                               self.cb("app|" + dead.key))
        asyncio.run(run())
        self.assertTrue(st["listings"][dead.key].get("removed"))
        self.assertFalse(flatbot._key_flat_marked(st, 111, dead.key,
                                                  "applied_by_user"))
        self.assertEqual(self.last_answer().get("text"),
                         "🔴 Объявление уже снято с сайта")

    def test_priority_alive_check_marks_gone_and_notifies(self):
        cfg = mkcfg({"priority_districts": ["Lichtenberg"]})
        st = mkst(filters={"priority_districts": ["Lichtenberg"]})
        gone = mkad("portal:howoge:p1", "howoge",
                    "https://www.howoge.de/x/p1", street="Weg 1")
        alive = mkad("portal:howoge:p2", "howoge",
                     "https://www.howoge.de/x/p2", street="Weg 2")
        far = mkad("portal:howoge:p3", "howoge",
                   "https://www.howoge.de/x/p3", street="Weg 3",
                   district="Spandau")
        old = int(time.time()) - 3600
        for ad in (gone, alive, far):
            st["listings"][ad.key] = row_of(ad, ts=old, added=old)
        st["applied_by_user"]["111"] = {gone.key: 5}
        routes = {gone.url: (404, "not found"), alive.url: (200, "ok"),
                  far.url: (404, "not found")}

        async def run():
            async with make_http(routes) as http:
                return await flatbot._check_priority_alive(
                    http, cfg, st, 0, flatbot.portals.NULL_DL)
        pushed = asyncio.run(run())
        self.assertTrue(st["listings"][gone.key].get("removed"))
        self.assertFalse(st["listings"][alive.key].get("removed"))
        self.assertFalse(st["listings"][far.key].get("removed"))
        self.assertGreater(st["listings"][alive.key]["alive_ts"], old)
        self.assertEqual([(c, k) for c, k, _, _ in self.orq],
                         [(222, "removed")])
        self.assertEqual(pushed, 1)

    def test_priority_alive_check_skips_fresh_rows(self):
        cfg = mkcfg({"priority_districts": ["Lichtenberg"]})
        st = mkst(filters={"priority_districts": ["Lichtenberg"]})
        fresh = mkad("portal:howoge:f1", "howoge",
                     "https://www.howoge.de/x/f1", street="Neuweg 1")
        now = int(time.time())
        st["listings"][fresh.key] = row_of(fresh, ts=now, added=now,
                                           alive_ts=now)
        routes = {fresh.url: (404, "not found")}

        async def run():
            async with make_http(routes) as http:
                return await flatbot._check_priority_alive(
                    http, cfg, st, 0, flatbot.portals.NULL_DL)
        asyncio.run(run())
        self.assertFalse(st["listings"][fresh.key].get("removed"))
        self.assertEqual(self.orq, [])


class CatalogTrimTests(BotCase):
    def _row(self, key, url, ts, street, size, price, **extra):
        ad = mkad(key, "howoge", url, street=street, price=price,
                  size=size, rooms=2.0)
        return row_of(ad, ts=ts, **extra)

    def _fill(self, st, rows):
        st["listings"] = {r["key"]: r for r in rows}
        now = 5000
        for r in rows:
            for k in flatbot._row_seen_keys(r):
                st["seen"][k] = now

    def test_trim_drops_removed_rows_before_old_active(self):
        st = mkst()
        rows = [
            self._row("portal:howoge:old", "https://www.howoge.de/x/old",
                      10, "Altweg 1", 30.0, 400),
            self._row("portal:howoge:mid", "https://www.howoge.de/x/mid",
                      20, "Mittelweg 2", 31.0, 410),
            self._row("portal:howoge:new", "https://www.howoge.de/x/new",
                      30, "Neuweg 3", 32.0, 420),
            self._row("portal:howoge:rem", "https://www.howoge.de/x/rem",
                      40, "Weg 4", 33.0, 430, removed=35),
        ]
        self._fill(st, rows)
        with mock.patch.object(flatbot, "MAX_LISTINGS", 3):
            flatbot._trim_catalog(st)
        self.assertEqual(set(st["listings"]),
                         {"portal:howoge:old", "portal:howoge:mid",
                          "portal:howoge:new"})
        # Overflow of active rows: only the oldest ones are dropped.
        rows = [
            self._row(f"portal:howoge:a{i}", f"https://www.howoge.de/x/a{i}",
                      ts, f"Weg {i}", 30.0 + i, 400 + i)
            for i, ts in enumerate((10, 20, 30, 40))
        ]
        st = mkst()
        self._fill(st, rows)
        with mock.patch.object(flatbot, "MAX_LISTINGS", 3):
            flatbot._trim_catalog(st)
        self.assertEqual(set(st["listings"]),
                         {"portal:howoge:a1", "portal:howoge:a2",
                          "portal:howoge:a3"})

    def test_trim_forgets_seen_keys_of_dropped_rows_only(self):
        keep = self._row("portal:howoge:keep",
                         "https://www.howoge.de/x/keep", 50,
                         "Keepstraße 1", 40.0, 500)
        mid = self._row("portal:howoge:mid",
                        "https://www.howoge.de/x/mid", 30,
                        "Mittelweg 2", 41.0, 510)
        old = self._row("portal:howoge:old",
                        "https://www.howoge.de/x/old", 20,
                        "Altweg 3", 42.0, 520)
        shared = self._row("portal:howoge:shared", keep["url"], 10,
                           keep["street"], keep["size"], keep["price"])
        rem = self._row("portal:howoge:rem",
                        "https://www.howoge.de/x/rem", 60,
                        "Weg 4", 43.0, 530, removed=60)
        st = mkst()
        self._fill(st, [keep, mid, old, shared, rem])
        keep_keys = flatbot._row_seen_keys(keep)
        shared_fp = flatbot._row_seen_keys(shared) - {"portal:howoge:shared"}
        self.assertIn("u:" + flatbot._canon_url(keep["url"]), shared_fp)
        self.assertTrue(any(k.startswith("fp:") for k in shared_fp))
        with mock.patch.object(flatbot, "MAX_LISTINGS", 3):
            flatbot._trim_catalog(st)
        self.assertEqual(set(st["listings"]),
                         {"portal:howoge:keep", "portal:howoge:mid",
                          "portal:howoge:old"})
        seen = st["seen"]
        for key in flatbot._row_seen_keys(keep) | flatbot._row_seen_keys(mid):
            self.assertIn(key, seen)
        for row in (shared, rem):
            own = flatbot._row_seen_keys(row) - flatbot._row_seen_keys(keep)
            for key in own:
                self.assertNotIn(key, seen)
        for key in shared_fp:
            self.assertIn(key, seen)

    def test_trimmed_flat_returns_to_catalog_on_next_ingest(self):
        cfg = mkcfg()
        st = mkst()
        rows = [
            self._row("portal:howoge:k1", "https://www.howoge.de/x/k1",
                      400, "Keepweg 1", 30.0, 400),
            self._row("portal:howoge:k2", "https://www.howoge.de/x/k2",
                      300, "Keepweg 2", 31.0, 410),
            self._row("portal:howoge:k3", "https://www.howoge.de/x/k3",
                      200, "Keepweg 3", 32.0, 420),
            self._row("portal:howoge:back", "https://www.howoge.de/x/back",
                      10, "Rückweg 4", 33.0, 430),
        ]
        self._fill(st, rows)
        back = mkad("portal:howoge:back", "howoge",
                    "https://www.howoge.de/x/back", street="Rückweg 4",
                    price=430, size=33.0, rooms=2.0)
        with mock.patch.object(flatbot, "MAX_LISTINGS", 3):
            flatbot._trim_catalog(st)
            self.assertNotIn(back.key, st["listings"])
            for key in flatbot._row_seen_keys(rows[3]):
                self.assertNotIn(key, st["seen"])

            async def run():
                async with make_http({}) as http:
                    await flatbot._ingest(http, cfg, st, [back], False, 0,
                                          dl=flatbot.portals.NULL_DL)
            asyncio.run(run())
        self.assertIn(back.key, st["listings"])
        self.assertFalse(st["listings"][back.key].get("removed"))
        self.assertEqual([(c[0], c[1], c[2]) for c in self.orq],
                         [(111, "new", back.key), (222, "new", back.key)])


class LoggingPrivacyTests(BotCase):
    def test_setup_logging_silences_httpx_urls(self):
        import logging
        flatbot.setup_logging()
        self.assertGreaterEqual(logging.getLogger("httpx").level, logging.WARNING)
        self.assertGreaterEqual(logging.getLogger("httpcore").level, logging.WARNING)

    def test_send_failure_log_has_no_chat_id(self):
        class Resp:
            status_code = 400
            text = '{"ok": false}'

            def json(self):
                return {"ok": False,
                        "description": "Bad Request: chat not found"}

        class Http:
            async def post(self, *args, **kwargs):
                return Resp()

        with self.assertLogs("flatbot", level="WARNING") as cm:
            res = asyncio.run(flatbot.send_status(
                Http(), self.cfg, 987654321, "hi"))
        self.assertEqual(res, "drop")
        self.assertNotIn("987654321", "\n".join(cm.output))

    def test_mask_sensitive_hides_token_and_long_ids(self):
        token = "123456789:AAH" + "x" * 30
        text = ("POST https://api.telegram.org/bot" + token +
                "/sendMessage chat_id=987654321 subs=12345678 price=650")
        for fn in (flatbot.mask_sensitive, watchdog.mask_sensitive):
            masked = fn(text)
            self.assertNotIn(token, masked)
            self.assertNotIn("987654321", masked)
            self.assertNotIn("12345678", masked)
            self.assertIn("<token>/sendMessage", masked)
            self.assertIn("chat_id=<id>", masked)
            self.assertIn("price=650", masked)

    def test_log_formatter_masks_message_and_traceback(self):
        import io
        import logging
        token = "123456:AA" + "z" * 30
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(flatbot.MaskingFormatter("%(message)s"))
        logger = logging.getLogger("mask-test")
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
        try:
            logger.warning("chat_id=%s url=https://api.telegram.org/bot%s/getUpdates",
                           987654321, token)
            try:
                raise RuntimeError("send to 987654321 failed: bot" + token)
            except RuntimeError:
                logger.exception("failed")
        finally:
            logger.removeHandler(handler)
        out = stream.getvalue()
        self.assertNotIn("987654321", out)
        self.assertNotIn(token, out)
        self.assertIn("<token>/getUpdates", out)
        self.assertIn("chat_id=<id>", out)
        self.assertIn("send to <id> failed", out)


class StateDirTests(unittest.TestCase):
    def test_state_dir_env_moves_state_files(self):
        import subprocess
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            env = dict(os.environ, BOT_TOKEN="1:test", STATE_DIR=d)
            out = subprocess.run(
                [sys.executable, "-c",
                 "import flatbot; print(flatbot.STATE_PATH); "
                 "print(flatbot.STATE_BACKUP_PATH)"],
                cwd=str(ROOT), env=env, capture_output=True, text=True,
                check=True).stdout
        self.assertIn(str(Path(d) / "state.json"), out)
        self.assertIn(str(Path(d) / "state.backup.json"), out)

    def test_watchdog_alert_path_uses_state_dir(self):
        import subprocess
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            env = dict(os.environ, BOT_TOKEN="1:test", STATE_DIR=d)
            out = subprocess.run(
                [sys.executable, "-c",
                 "import watchdog; print(watchdog.ALERT_PATH)"],
                cwd=str(ROOT), env=env, capture_output=True, text=True,
                check=True).stdout
        self.assertIn(str(Path(d) / "watchdog.json"), out)


class WorkflowPrivateStateTests(unittest.TestCase):
    """Public main must not change while the bot or watchdog runs: everything
    written at runtime goes to the private state repo only."""

    def read(self, name):
        return (ROOT / ".github" / "workflows" / name).read_text(
            encoding="utf-8")

    def test_flatbot_workflow_never_pushes_to_public_repo(self):
        yml = self.read("flatbot.yml")
        self.assertNotIn("snapshot_public", yml)
        self.assertNotIn("git push -q;", yml)
        self.assertNotIn("contents: write", yml)
        self.assertEqual(yml.count("--force-with-lease"), 2)
        self.assertIn("config.json portals.json", yml)

    def test_flatbot_applies_state_config_after_public_reset(self):
        yml = self.read("flatbot.yml")
        run_part = yml[yml.index("      - name: run\n"):
                       yml.index("      - name: alert on failure\n")]
        reset_pos = run_part.index(
            'git reset --hard -q "origin/${GITHUB_REF_NAME}"')
        copy_pos = run_part.index(
            'if [ -f "$STATE_DIR/$f" ]; then cp "$STATE_DIR/$f" "$f"; fi')
        self.assertLess(reset_pos, copy_pos)
        self.assertNotIn('cp "$RUNNER_TEMP/state/$f" "$f"', yml)

    def test_watchdog_workflow_keeps_watchdog_json_in_state_repo(self):
        yml = self.read("watchdog.yml")
        self.assertNotIn("git pull --rebase --autostash", yml)
        self.assertNotIn("if git push -q; then", yml)
        self.assertNotIn("contents: write", yml)
        self.assertIn('git -C "$STATE_DIR" add -A watchdog.json', yml)
        self.assertIn("--force-with-lease", yml)


if __name__ == "__main__":
    unittest.main()
