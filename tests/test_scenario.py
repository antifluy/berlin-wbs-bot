"""End-to-end scenario: scan, new flat, price drop, hide, removal, /list,
comeback. Telegram answers come from a fake transport."""
import asyncio
import json
import unittest
from unittest import mock

import httpx

import portals
import wbsbot.geo as geo_mod
import wbsbot.health as health_mod
import wbsbot.ingest as ingest_mod
import wbsbot.telegram as tg_mod
from support import mkcfg, mkst
from wbsbot.catalog import _user_catalog
from wbsbot.commands import cmd_list
from wbsbot.cycle import run_cycle
from wbsbot.handlers import poll_updates
from wbsbot.users import user_cfg


class FakeAsync:
    @staticmethod
    async def sleep(_seconds):
        return None


class FakeTelegram:
    def __init__(self):
        self.messages = []
        self.updates = []
        self.answers = []
        self.edits = []

    def handle(self, request):
        path = request.url.path
        body = json.loads(request.content or b"{}")
        if path.endswith("/sendMessage"):
            self.messages.append(body)
            return httpx.Response(200, json={
                "ok": True, "result": {"message_id": len(self.messages)}})
        if path.endswith("/getUpdates"):
            ups = self.updates
            self.updates = []
            return httpx.Response(200, json={"ok": True, "result": ups})
        if path.endswith("/answerCallbackQuery"):
            self.answers.append(body)
            return httpx.Response(200, json={"ok": True, "result": True})
        if path.endswith("/editMessageText"):
            self.edits.append(body)
            return httpx.Response(200, json={"ok": True, "result": {}})
        return httpx.Response(200, json={"ok": True, "result": {}})


def ad_row(price=500):
    return {"key": "portal:degewo:1", "source": "degewo",
            "title": "Helle Wohnung",
            "url": "https://www.degewo.de/immosuche/details/abc123",
            "price": price, "size": 40.0, "rooms": 2.0,
            "district": "Lichtenberg", "body": "Wohnung in Berlin",
            "street": "Weg 1", "wbs": "none"}


class ScenarioTests(unittest.TestCase):
    def setUp(self):
        self.cfg = mkcfg()
        self.cfg["sources"] = {name: False for name in self.cfg["sources"]}
        self.cfg["silent_first_run"] = False
        self.cfg["poll_interval_sec"] = 120
        self.st = mkst(owner_id=111)
        for uid in ("111", "222"):
            self.st["users"][uid]["kb_v"] = 2
        self.tg = FakeTelegram()
        self.raw_ads = [ad_row()]
        self._patches = []
        self.patch(portals, "enabled_names", lambda: ["degewo"])
        self.patch(portals, "get", lambda name: (
            {"enabled": True, "detail_wbs": False, "developer": "degewo"}
            if name == "degewo" else {}))
        self.patch(portals, "fetch", self.fake_fetch)
        self.patch(geo_mod, "asyncio", FakeAsync)
        self.patch(tg_mod, "asyncio", FakeAsync)
        self.patch(health_mod, "asyncio", FakeAsync)
        self.patch(ingest_mod, "asyncio", FakeAsync)

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()

    def patch(self, obj, name, value):
        p = mock.patch.object(obj, name, value)
        p.start()
        self._patches.append(p)

    async def fake_fetch(self, http, name, cached_url=None, dl=None, cache=None):
        return [dict(a) for a in self.raw_ads], "https://www.degewo.de/immosuche"

    async def scenario(self):
        def handler(request):
            if request.url.host == "api.telegram.org":
                return self.tg.handle(request)
            return httpx.Response(200, json=[])

        async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler)) as http:
            # 1. First scan: new flat pushed to both subscribers.
            await run_cycle(http, self.cfg, self.st, portals.NULL_DL)
            key = "portal:degewo:1"
            self.assertIn(key, self.st["listings"])
            self.assertNotIn("removed", self.st["listings"][key])
            self.assertEqual(self.st["listings"][key]["price"], 500)
            self.assertEqual(len(self.tg.messages), 2)
            self.assertEqual(sorted(m["chat_id"] for m in self.tg.messages),
                             [111, 222])
            for m in self.tg.messages:
                self.assertIn("Helle Wohnung", m["text"])
                self.assertIn("🆕", m["text"])
                cbs = [b["callback_data"]
                       for row in m["reply_markup"]["inline_keyboard"]
                       for b in row]
                self.assertIn("hide|" + key, cbs)
                self.assertIn("app|" + key, cbs)
            self.assertEqual(self.st["portal_stats"]["degewo"]["status"], "ok")
            self.assertEqual(self.st["portal_stats"]["degewo"]["count"], 1)
            day = list(self.st["day_stats"])[0]
            self.assertEqual(self.st["day_stats"][day]["new"], 1)

            # 2. Price drop: catalog row updated silently, no new message.
            self.raw_ads = [ad_row(price=450)]
            await run_cycle(http, self.cfg, self.st, portals.NULL_DL)
            self.assertEqual(len(self.tg.messages), 2)
            self.assertEqual(self.st["listings"][key]["price"], 450)
            self.assertNotIn("removed", self.st["listings"][key])

            # 3. User 111 hides the flat with the inline button.
            self.tg.updates = [{"update_id": 100, "callback_query": {
                "id": "cb1", "from": {"id": 111, "username": "u"},
                "message": {"chat": {"id": 111}, "message_id": 1},
                "data": "hide|" + key}}]
            await poll_updates(http, self.cfg, self.st)
            self.assertIn(key, self.st["hidden_by_user"]["111"])
            self.assertTrue(self.tg.answers)
            self.assertIn("Скрыто", self.tg.answers[-1].get("text", ""))
            self.assertEqual(self.st["offset"], 101)
            self.assertEqual(
                _user_catalog(self.st, user_cfg(self.st, self.cfg, 111), 111), [])
            self.assertEqual(
                len(_user_catalog(self.st, user_cfg(self.st, self.cfg, 222), 222)), 1)

            # 4. Flat disappears from the portal: after PORTAL_MISS_LIMIT
            # scans in a row it is marked removed, no message.
            self.raw_ads = []
            await run_cycle(http, self.cfg, self.st, portals.NULL_DL)
            self.assertNotIn("removed", self.st["listings"][key])
            self.assertEqual(self.st["listings"][key].get("miss"), 1)
            await run_cycle(http, self.cfg, self.st, portals.NULL_DL)
            self.assertTrue(self.st["listings"][key].get("removed"))
            self.assertEqual(len(self.tg.messages), 2)
            self.assertEqual(
                _user_catalog(self.st, user_cfg(self.st, self.cfg, 222), 222), [])

            # 5. /list for 222 is empty; offset advances.
            self.tg.updates = [{"update_id": 101, "message": {
                "chat": {"id": 222}, "from": {"id": 222, "username": "u"},
                "text": "/list"}}]
            await poll_updates(http, self.cfg, self.st)
            self.assertEqual(self.tg.messages[-1]["chat_id"], 222)
            self.assertIn("Пока пусто", self.tg.messages[-1]["text"])
            self.assertEqual(self.st["offset"], 102)

            # 6. Flat comes back: restored silently, only user 222 sees it.
            self.raw_ads = [ad_row(price=450)]
            await run_cycle(http, self.cfg, self.st, portals.NULL_DL)
            self.assertNotIn("removed", self.st["listings"][key])
            self.assertEqual(len(self.tg.messages), 3)
            self.assertEqual(
                len(_user_catalog(self.st, user_cfg(self.st, self.cfg, 222), 222)), 1)
            self.assertEqual(
                _user_catalog(self.st, user_cfg(self.st, self.cfg, 111), 111), [])

            # 7. /list for 222 now shows the flat; user 111 still does not see it.
            await cmd_list(http, self.cfg, 222, self.st, "")
            self.assertEqual(self.tg.messages[-1]["chat_id"], 222)
            self.assertIn("Helle Wohnung", self.tg.messages[-1]["text"])
            await cmd_list(http, self.cfg, 111, self.st, "")
            self.assertIn("Пока пусто", self.tg.messages[-1]["text"])

    def test_full_scenario(self):
        with self.assertNoLogs("flatbot", level="ERROR"):
            asyncio.run(self.scenario())


if __name__ == "__main__":
    unittest.main()
