"""Catalog trimming, dedup and ingest of dead ads."""
from pathlib import Path
import asyncio
import os
import sys

os.environ.setdefault("BOT_TOKEN", "1:test")
ROOT = Path(__file__).resolve().parents[1]
for _p in (str(ROOT), str(Path(__file__).resolve().parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import portals  # noqa: E402

from support import BotCase, make_http, mkad, mkcfg, mkst, patched, row_of  # noqa: E402
from wbsbot.dedup import _canon_url  # noqa: E402
from wbsbot.ingest import _ingest  # noqa: E402
from wbsbot.state_store import _row_seen_keys, _trim_catalog  # noqa: E402


class CatalogTrimTests(BotCase):
    def _row(self, key, url, ts, street, size, price, **extra):
        ad = mkad(key, "howoge", url, street=street, price=price,
                  size=size, rooms=2.0)
        return row_of(ad, ts=ts, **extra)

    def _fill(self, st, rows):
        st["listings"] = {r["key"]: r for r in rows}
        now = 5000
        for r in rows:
            for k in _row_seen_keys(r):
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
        with patched("MAX_LISTINGS", 3):
            _trim_catalog(st)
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
        with patched("MAX_LISTINGS", 3):
            _trim_catalog(st)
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
        keep_keys = _row_seen_keys(keep)
        shared_fp = _row_seen_keys(shared) - {"portal:howoge:shared"}
        self.assertIn("u:" + _canon_url(keep["url"]), shared_fp)
        self.assertTrue(any(k.startswith("fp:") for k in shared_fp))
        with patched("MAX_LISTINGS", 3):
            _trim_catalog(st)
        self.assertEqual(set(st["listings"]),
                         {"portal:howoge:keep", "portal:howoge:mid",
                          "portal:howoge:old"})
        seen = st["seen"]
        for key in _row_seen_keys(keep) | _row_seen_keys(mid):
            self.assertIn(key, seen)
        for row in (shared, rem):
            own = _row_seen_keys(row) - _row_seen_keys(keep)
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
        with patched("MAX_LISTINGS", 3):
            _trim_catalog(st)
            self.assertNotIn(back.key, st["listings"])
            for key in _row_seen_keys(rows[3]):
                self.assertNotIn(key, st["seen"])

            async def run():
                async with make_http({}) as http:
                    await _ingest(http, cfg, st, [back], False, 0,
                                          dl=portals.NULL_DL)
            asyncio.run(run())
        self.assertIn(back.key, st["listings"])
        self.assertFalse(st["listings"][back.key].get("removed"))
        self.assertEqual([(c[0], c[1], c[2]) for c in self.orq],
                         [(111, "new", back.key), (222, "new", back.key)])


if __name__ == "__main__":
    unittest.main()
