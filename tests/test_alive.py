"""Listing liveness checks, removed alerts, priority checks."""
from pathlib import Path
import asyncio
import os
import sys
import time

os.environ.setdefault("BOT_TOKEN", "1:test")
ROOT = Path(__file__).resolve().parents[1]
for _p in (str(ROOT), str(Path(__file__).resolve().parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import portals  # noqa: E402

from support import BotCase, make_http, mkad, mkcfg, mkst, row_of  # noqa: E402
from wbsbot.callbacks import _handle_callback  # noqa: E402
from wbsbot.health import _check_priority_alive, _url_alive  # noqa: E402
from wbsbot.ingest import _ingest  # noqa: E402
from wbsbot.marks import _key_flat_marked  # noqa: E402


class AliveTests(BotCase):
    URL = "https://www.kleinanzeigen.de/s-anzeige/x/123"

    def _alive(self, target, routes=None):
        async def run():
            async with make_http(routes or {}) as http:
                return await _url_alive(http, target)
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
                return await _ingest(http, self.cfg, st, [dead, alive],
                                             False, 0,
                                             dl=portals.NULL_DL)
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
                await _handle_callback(http, self.cfg, st,
                                               self.cb("app|" + dead.key))
        asyncio.run(run())
        self.assertTrue(st["listings"][dead.key].get("removed"))
        self.assertFalse(_key_flat_marked(st, 111, dead.key,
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
                return await _check_priority_alive(
                    http, cfg, st, 0, portals.NULL_DL)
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
                return await _check_priority_alive(
                    http, cfg, st, 0, portals.NULL_DL)
        asyncio.run(run())
        self.assertFalse(st["listings"][fresh.key].get("removed"))
        self.assertEqual(self.orq, [])


if __name__ == "__main__":
    unittest.main()
