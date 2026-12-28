"""Telegram send status, tg_call retries and the durable outbox."""
import asyncio
import contextlib
import json
import time
import unittest
from unittest import mock

import httpx

import wbsbot.telegram as tg
from support import mkcfg, mkst, patched


class FakeAsync:
    @staticmethod
    async def sleep(_seconds):
        return None


class DL:
    def __init__(self, expired=False):
        self._expired = expired

    def expired(self):
        return self._expired


def make_http(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


class SendStatusTests(unittest.TestCase):
    def setUp(self):
        self.cfg = mkcfg()
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.object(tg, "asyncio", FakeAsync))

    def test_ok(self):
        seen = []

        def handler(request):
            seen.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True, "result": {}})

        async def run():
            async with make_http(handler) as http:
                return await tg.send_status(http, self.cfg, 111, "hello",
                                            {"inline_keyboard": []})
        res = asyncio.run(run())
        self.assertEqual(res, "ok")
        self.assertEqual(seen[0]["chat_id"], 111)
        self.assertEqual(seen[0]["text"], "hello")
        self.assertEqual(seen[0]["parse_mode"], "HTML")
        self.assertIn("reply_markup", seen[0])

    def test_429_then_ok(self):
        calls = []

        def handler(request):
            calls.append(1)
            if len(calls) == 1:
                return httpx.Response(429, json={"ok": False,
                                                 "parameters": {"retry_after": 1}})
            return httpx.Response(200, json={"ok": True, "result": {}})

        async def run():
            async with make_http(handler) as http:
                return await tg.send_status(http, self.cfg, 111, "x")
        self.assertEqual(asyncio.run(run()), "ok")
        self.assertEqual(len(calls), 2)

    def test_5xx_exhausted_returns_retry(self):
        calls = []

        def handler(request):
            calls.append(1)
            return httpx.Response(502, text="bad gateway")

        async def run():
            async with make_http(handler) as http:
                return await tg.send_status(http, self.cfg, 111, "x")
        self.assertEqual(asyncio.run(run()), "retry")
        self.assertEqual(len(calls), 4)

    def test_429_exhausted_returns_retry(self):
        def handler(request):
            return httpx.Response(429, json={"ok": False,
                                             "parameters": {"retry_after": 0}})

        async def run():
            async with make_http(handler) as http:
                return await tg.send_status(http, self.cfg, 111, "x")
        self.assertEqual(asyncio.run(run()), "retry")

    def test_400_returns_drop(self):
        calls = []

        def handler(request):
            calls.append(1)
            return httpx.Response(400, json={"ok": False, "description": "chat not found"})

        async def run():
            async with make_http(handler) as http:
                return await tg.send_status(http, self.cfg, 111, "x")
        with self.assertLogs("flatbot", level="WARNING"):
            self.assertEqual(asyncio.run(run()), "drop")
        self.assertEqual(len(calls), 1)

    def test_bad_json_returns_retry(self):
        def handler(request):
            return httpx.Response(200, text="not json")

        async def run():
            async with make_http(handler) as http:
                return await tg.send_status(http, self.cfg, 111, "x")
        self.assertEqual(asyncio.run(run()), "retry")

    def test_network_error_retries_then_retry(self):
        calls = []

        def handler(request):
            calls.append(1)
            raise httpx.ConnectError("down")

        async def run():
            async with make_http(handler) as http:
                return await tg.send_status(http, self.cfg, 111, "x")
        self.assertEqual(asyncio.run(run()), "retry")
        self.assertEqual(len(calls), 4)

    def test_send_true_only_on_ok(self):
        def handler(request):
            return httpx.Response(200, json={"ok": True, "result": {}})

        async def run():
            async with make_http(handler) as http:
                return await tg.send(http, self.cfg, 111, "x")
        self.assertTrue(asyncio.run(run()))


class TgCallTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.object(tg, "asyncio", FakeAsync))

    def test_returns_result(self):
        seen = []

        def handler(request):
            seen.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True, "result": [{"update_id": 1}]})

        async def run():
            async with make_http(handler) as http:
                return await tg.tg_call(http, "1:t", "getUpdates", offset=5)
        self.assertEqual(asyncio.run(run()), [{"update_id": 1}])
        self.assertEqual(seen[0]["offset"], 5)

    def test_retries_429_and_5xx(self):
        calls = []

        def handler(request):
            calls.append(1)
            if len(calls) == 1:
                return httpx.Response(429, json={"ok": False,
                                                 "parameters": {"retry_after": 1}})
            if len(calls) == 2:
                return httpx.Response(500, text="err")
            return httpx.Response(200, json={"ok": True, "result": True})

        async def run():
            async with make_http(handler) as http:
                return await tg.tg_call(http, "1:t", "getMe")
        self.assertTrue(asyncio.run(run()))
        self.assertEqual(len(calls), 3)

    def test_exhausted_and_api_error_raise(self):
        def handler500(request):
            return httpx.Response(500, text="err")

        def handler403(request):
            return httpx.Response(403, json={"ok": False, "description": "Forbidden"})

        async def run500():
            async with make_http(handler500) as http:
                return await tg.tg_call(http, "1:t", "getMe")

        async def run403():
            async with make_http(handler403) as http:
                return await tg.tg_call(http, "1:t", "getMe")
        with self.assertRaisesRegex(RuntimeError, "retries exhausted"):
            asyncio.run(run500())
        with self.assertRaisesRegex(RuntimeError, "getMe: Forbidden"):
            asyncio.run(run403())


class OutboxTests(unittest.TestCase):
    def setUp(self):
        self.cfg = mkcfg()
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.object(tg, "asyncio", FakeAsync))
        stack.enter_context(patched("_page_keyboard",
                                    lambda *a, **k: {"kb": True}))

    def test_queue_dedup(self):
        st = mkst()
        self.assertTrue(tg._queue_message(st, 111, "hi", None, "new"))
        self.assertTrue(tg._queue_message(st, 111, "hi", None, "new"))
        self.assertEqual(len(st["outbox"]), 1)
        tg._queue_message(st, 111, "hi", None, "near")
        self.assertEqual(len(st["outbox"]), 2)
        item = st["outbox"][0]
        self.assertEqual(item["cid"], 111)
        self.assertEqual(item["kind"], "new")
        self.assertEqual(item["tries"], 0)

    def test_queue_drops_expired_and_oldest_over_limit(self):
        st = mkst()
        old = int(time.time()) - 10 * 86400
        st["outbox"] = [{"cid": 111, "text": "old", "ts": old, "tries": 0}]
        with patched("OUTBOX_MAX", 1), patched("OUTBOX_TTL", 86400):
            tg._queue_message(st, 111, "first", None, "new")
            self.assertEqual([i["text"] for i in st["outbox"]], ["first"])
            tg._queue_message(st, 222, "second", None, "new")
            self.assertEqual([i["text"] for i in st["outbox"]], ["second"])

    def test_send_or_queue_ok_retry_drop_and_deadline(self):
        st = mkst()
        results = []
        calls = []

        async def fake_send(http, cfg, cid, text, markup=None):
            calls.append((cid, text, markup))
            return results.pop(0)

        with mock.patch.object(tg, "send_status", fake_send):
            results.append("ok")
            self.assertTrue(asyncio.run(tg.send_or_queue(
                None, self.cfg, st, 111, "a", key="portal:degewo:1", kind="new")))
            self.assertEqual(st["outbox"], [])
            self.assertEqual(calls[0][2], {"kb": True})

            results.append("retry")
            self.assertFalse(asyncio.run(tg.send_or_queue(
                None, self.cfg, st, 111, "b", kind="new")))
            self.assertEqual(len(st["outbox"]), 1)
            self.assertEqual(st["outbox"][0]["text"], "b")
            self.assertEqual(st["outbox"][0]["kind"], "new")

            results.append("drop")
            self.assertFalse(asyncio.run(tg.send_or_queue(
                None, self.cfg, st, 222, "c", kind="near")))
            self.assertEqual(len(st["outbox"]), 1)

            before = len(calls)
            self.assertFalse(asyncio.run(tg.send_or_queue(
                None, self.cfg, st, 222, "d", kind="new", dl=DL(True))))
            self.assertEqual(len(calls), before)
            self.assertEqual([i["text"] for i in st["outbox"]], ["b", "d"])

    def test_drain_outbox_delivers_and_cleans(self):
        st = mkst()
        st["outbox"] = [
            {"cid": 111, "text": "a", "key": "", "kind": "new", "ts": int(time.time()), "tries": 0},
            {"cid": 222, "text": "b", "key": "", "kind": "new", "ts": int(time.time()), "tries": 0},
        ]
        sent = []

        async def fake_send(http, cfg, cid, text, markup=None):
            sent.append((cid, text))
            return "ok"

        with mock.patch.object(tg, "send_status", fake_send):
            n = asyncio.run(tg.drain_outbox(None, self.cfg, st, DL(False)))
        self.assertEqual(n, 2)
        self.assertEqual(sent, [(111, "a"), (222, "b")])
        self.assertEqual(st["outbox"], [])

    def test_drain_outbox_retry_keeps_item_and_stops(self):
        st = mkst()
        st["outbox"] = [
            {"cid": 111, "text": "a", "key": "", "kind": "new", "ts": int(time.time()), "tries": 1},
            {"cid": 222, "text": "b", "key": "", "kind": "new", "ts": int(time.time()), "tries": 0},
        ]
        calls = []

        async def fake_send(http, cfg, cid, text, markup=None):
            calls.append(cid)
            return "retry"

        with mock.patch.object(tg, "send_status", fake_send):
            n = asyncio.run(tg.drain_outbox(None, self.cfg, st, DL(False)))
            self.assertEqual(n, 0)
            self.assertEqual(calls, [111])
            self.assertEqual([(i["text"], i["tries"]) for i in st["outbox"]],
                             [("a", 2), ("b", 0)])
            # Exhausted tries are dropped on the next pass.
            st["outbox"][0]["tries"] = 99
            tg._outbox_list(st)
            n2 = asyncio.run(tg.drain_outbox(None, self.cfg, st, DL(False)))
            self.assertEqual(n2, 0)
            self.assertEqual([i["text"] for i in st["outbox"]], ["b"])

    def test_drain_outbox_drops_rejected_and_expired(self):
        st = mkst()
        old = int(time.time()) - 10 * 86400
        st["outbox"] = [
            {"cid": 111, "text": "drop", "key": "", "kind": "new", "ts": int(time.time()), "tries": 0},
            {"cid": 111, "text": "old", "key": "", "kind": "new", "ts": old, "tries": 0},
            {"cid": 0, "text": "nocid", "key": "", "kind": "new", "ts": int(time.time()), "tries": 0},
            "junk",
        ]
        calls = []

        async def fake_send(http, cfg, cid, text, markup=None):
            calls.append(text)
            return "drop"

        with mock.patch.object(tg, "send_status", fake_send), \
                patched("OUTBOX_TTL", 86400):
            n = asyncio.run(tg.drain_outbox(None, self.cfg, st, DL(False)))
        self.assertEqual(n, 0)
        self.assertEqual(calls, ["drop"])
        self.assertEqual(st["outbox"], [])

    def test_drain_outbox_skips_marked_and_respects_limit_and_deadline(self):
        st = mkst()
        now = int(time.time())
        st["hidden_by_user"] = {"111": {"k1": 5}}
        st["outbox"] = [
            {"cid": 111, "text": "hidden", "key": "k1", "kind": "new", "ts": now, "tries": 0},
            {"cid": 111, "text": "one", "key": "", "kind": "new", "ts": now, "tries": 0},
            {"cid": 111, "text": "two", "key": "", "kind": "new", "ts": now, "tries": 0},
        ]
        calls = []

        async def fake_send(http, cfg, cid, text, markup=None):
            calls.append(text)
            return "ok"

        with mock.patch.object(tg, "send_status", fake_send), \
                patched("OUTBOX_DRAIN_MAX", 1):
            n = asyncio.run(tg.drain_outbox(None, self.cfg, st, DL(False)))
            self.assertEqual(n, 1)
            self.assertEqual(calls, ["one"])
            self.assertEqual([i["text"] for i in st["outbox"]], ["two"])
            n2 = asyncio.run(tg.drain_outbox(None, self.cfg, st, DL(True)))
            self.assertEqual(n2, 0)
            self.assertEqual([i["text"] for i in st["outbox"]], ["two"])
            n3 = asyncio.run(tg.drain_outbox(None, self.cfg, st, DL(False)))
            self.assertEqual(n3, 1)
            self.assertEqual(st["outbox"], [])


if __name__ == "__main__":
    unittest.main()
