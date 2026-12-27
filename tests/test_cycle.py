"""One scan cycle: one broken source or portal must not stop the bot."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

from support import mkad, mkcfg, mkst, patched

import portals
import wbsbot.cycle as cycle_mod
from wbsbot.cycle import run_cycle
from wbsbot.settings import RUN_BUDGET_SEC


class FakeAsync:
    @staticmethod
    async def sleep(_seconds):
        return None


class FakeDL:
    def __init__(self, expired=False):
        self._expired = expired

    def expired(self):
        return self._expired

    def left(self):
        return 0.0 if self._expired else float(RUN_BUDGET_SEC)

    def timeout(self, cap):
        return cap


class CycleTests(unittest.TestCase):
    def setUp(self):
        self.cfg = mkcfg()
        self.cfg["sources"] = dict(self.cfg["sources"])
        self.cfg["sources"]["src_ok"] = True
        self.cfg["sources"]["src_bad"] = True
        self.st = mkst()
        self.events = []
        self.alerts = []
        self.ingested = []

    def install(self, fetchers=None, dl=None, ingest_capped=False):
        events = self.events
        alerts = self.alerts
        ingested = self.ingested

        async def fake_drain(http, cfg, st, dl):
            events.append("drain")
            return 0

        async def fake_ingest(http, cfg, st, ads, silent, pushed, dl, geo_budget):
            events.append(("ingest", [a.key for a in ads]))
            ingested.extend(a.key for a in ads)
            return pushed + len(ads), ingest_capped

        async def fake_mark_removed(http, cfg, st, name, ads, pushed, dl):
            events.append(("removed", name))
            return pushed

        async def fake_mark_missing(http, cfg, st, name, ads, pushed, dl, covered=True):
            events.append(("missing", name))
            return pushed

        async def fake_noop(*args, **kwargs):
            return None

        async def fake_priority(http, cfg, st, pushed, dl):
            events.append("priority")
            return pushed

        async def fake_digest(http, cfg, st):
            events.append("digest")
            return 0

        async def fake_alert(http, cfg, st, text, **kwargs):
            alerts.append((text, kwargs))
            return 1

        async def fake_src_ok(http, cfg, dl):
            events.append("src_ok")
            return [mkad("src_ok:1", "immowelt", "https://immowelt.example/1",
                         street="Weg 1")]

        async def fake_src_bad(http, cfg, dl):
            events.append("src_bad")
            raise RuntimeError("site is down")

        patches = {
            "prune_portal_state": lambda st: None,
            "prune_disabled_sources": lambda st, cfg: None,
            "drain_outbox": fake_drain,
            "_ingest": fake_ingest,
            "_mark_removed": fake_mark_removed,
            "_mark_source_missing": fake_mark_missing,
            "check_portal_quality": fake_noop,
            "_check_priority_alive": fake_priority,
            "send_digest": fake_digest,
            "send_alert": fake_alert,
            "_to_ads": lambda rows: list(rows),
            "_sort_priority": lambda st, cfg, ads: list(ads),
            "FETCHERS": fetchers if fetchers is not None else {
                "src_ok": fake_src_ok, "src_bad": fake_src_bad},
        }
        for name, value in patches.items():
            ctx = patched(name, value)
            ctx.__enter__()
            self.addCleanup(ctx.__exit__, None, None, None)
        sleep_ctx = mock.patch.object(cycle_mod, "asyncio", FakeAsync)
        sleep_ctx.start()
        self.addCleanup(sleep_ctx.stop)
        if dl is None:
            dl = FakeDL()
        return dl

    def portal_fakes(self, enabled, fetch_map):
        fetch_calls = []

        async def fake_fetch(http, name, cached_url=None, dl=None, cache=None):
            fetch_calls.append(name)
            result = fetch_map[name]
            if isinstance(result, Exception):
                raise result
            return result

        for target, attr, value in (
                (portals, "enabled_names", lambda: list(enabled)),
                (portals, "get", lambda name: {}),
                (portals, "fetch", fake_fetch)):
            ctx = mock.patch.object(target, attr, value)
            ctx.start()
            self.addCleanup(ctx.stop)
        return fetch_calls

    def test_broken_portal_and_source_do_not_stop_cycle(self):
        ad = mkad("portal:p_ok:1", "p_ok", "https://p.example/1",
                  street="Weg 1", wbs="required")
        fetch_calls = self.portal_fakes(
            ["p_ok", "p_empty", "p_bad"],
            {"p_ok": ([ad], "https://p.example/list"),
             "p_empty": portals.PortalEmpty("p_empty: zero listings"),
             "p_bad": RuntimeError("boom")})
        dl = self.install()
        pushed = asyncio.run(run_cycle(None, self.cfg, self.st, dl))
        self.assertEqual(fetch_calls, ["p_ok", "p_empty", "p_bad"])
        stats = self.st["portal_stats"]
        self.assertEqual(stats["p_ok"]["status"], "ok")
        self.assertEqual(stats["p_ok"]["count"], 1)
        self.assertEqual(stats["p_ok"]["url"], "https://p.example/list")
        self.assertEqual(stats["p_empty"]["status"], "empty")
        self.assertIn("zero listings", stats["p_empty"]["error"])
        self.assertEqual(stats["p_bad"]["status"], "error")
        self.assertIn("boom", stats["p_bad"]["error"])
        self.assertEqual(self.st["portal_urls"]["p_ok"], "https://p.example/list")
        self.assertEqual(stats["p_ok"]["quality"]["n"], 1)
        self.assertEqual(self.st["source_stats"]["src_ok"]["status"], "ok")
        self.assertEqual(self.st["source_stats"]["src_bad"]["status"], "error")
        self.assertIn("site is down", self.st["source_stats"]["src_bad"]["error"])
        self.assertEqual(pushed, 2)  # one portal ad + one source ad
        self.assertEqual(self.ingested, ["portal:p_ok:1", "src_ok:1"])
        self.assertEqual(self.alerts, [])
        self.assertIn(("removed", "p_ok"), self.events)
        self.assertIn(("missing", "src_ok"), self.events)
        self.assertNotIn(("missing", "src_bad"), self.events)
        self.assertEqual(self.st["last_catalog_count"], 0)

    def test_all_portals_failed_sends_alert(self):
        self.portal_fakes(["p_bad"], {"p_bad": portals.PortalError("all failed")})
        dl = self.install(fetchers={})
        asyncio.run(run_cycle(None, self.cfg, self.st, dl))
        self.assertEqual(len(self.alerts), 1)
        text, kwargs = self.alerts[0]
        self.assertEqual(kwargs.get("key"), "portals")
        self.assertIn("Все площадки застройщиков не ответили", text)
        self.assertIn("p_bad: error", text)

    def test_catalog_drop_sends_alert(self):
        self.st["last_catalog_count"] = 20
        self.portal_fakes([], {})
        dl = self.install(fetchers={})
        asyncio.run(run_cycle(None, self.cfg, self.st, dl))
        self.assertEqual(len(self.alerts), 1)
        text, kwargs = self.alerts[0]
        self.assertEqual(kwargs.get("key"), "catalog_drop")
        self.assertIn("резко уменьшился", text)
        self.assertEqual(self.st["last_catalog_count"], 0)

    def test_deadline_stops_everything_quietly(self):
        fetch_calls = self.portal_fakes(["p_ok"], {"p_ok": ([], "x")})
        dl = self.install(fetchers={"src_ok": None}, dl=FakeDL(expired=True))
        pushed = asyncio.run(run_cycle(None, self.cfg, self.st, dl))
        self.assertEqual(pushed, 0)
        self.assertEqual(fetch_calls, [])
        self.assertEqual(self.alerts, [])
        self.assertNotIn("src_ok", self.st["source_stats"])

    def test_outbox_drain_failure_does_not_crash_cycle(self):
        self.portal_fakes([], {})

        async def broken_drain(http, cfg, st, dl):
            raise RuntimeError("telegram is down")

        dl = self.install(fetchers={})
        ctx = patched("drain_outbox", broken_drain)
        ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)
        with self.assertLogs("flatbot", level="ERROR") as cm:
            pushed = asyncio.run(run_cycle(None, self.cfg, self.st, dl))
        self.assertEqual(pushed, 0)
        self.assertIn("outbox drain failed", "\n".join(cm.output))

    def test_capped_ingest_stops_cycle_before_sources(self):
        ad = mkad("portal:p_ok:1", "p_ok", "https://p.example/1", street="Weg 1")
        self.portal_fakes(["p_ok"], {"p_ok": ([ad], "https://p.example/list")})
        dl = self.install(ingest_capped=True)
        pushed = asyncio.run(run_cycle(None, self.cfg, self.st, dl))
        self.assertEqual(pushed, 1)
        self.assertEqual(self.st["source_stats"], {})
        self.assertNotIn(("ingest", ["src_ok:1"]), self.events)
        self.assertNotIn("priority", self.events)


if __name__ == "__main__":
    unittest.main()
