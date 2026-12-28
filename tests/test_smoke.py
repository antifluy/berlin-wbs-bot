"""Smoke check: config, portals.json, state and Telegram access."""
import asyncio
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx
import portals
import portals.store as store_mod
from support import patched
from wbsbot import smoke


class SmokeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.config = self.dir / "config.json"
        self.portals_file = self.dir / "portals.json"
        self.state = self.dir / "state.json"
        self.backup = self.dir / "state.backup.json"
        self.env = mock.patch.dict(os.environ, {"BOT_TOKEN": "1:test"})
        self.env.start()
        self.addCleanup(self.env.stop)

    def patches(self):
        stack = [patched("CONFIG_PATH", self.config),
                 mock.patch.object(store_mod, "PORTALS_PATH", self.portals_file),
                 mock.patch.object(store_mod, "PORTALS_LOCK",
                                   self.dir / "portals.lock"),
                 patched("STATE_PATH", self.state),
                 patched("STATE_BACKUP_PATH", self.backup)]
        for ctx in stack:
            ctx.__enter__()
            self.addCleanup(ctx.__exit__, None, None, None)

    def run_main(self, tg_problems=()):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(smoke, "check_telegram",
                               lambda cfg: list(tg_problems)):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = smoke.main()
        return rc, out.getvalue(), err.getvalue()

    def write_portals(self, data):
        self.portals_file.write_text(json.dumps(data), encoding="utf-8")

    def write_valid_files(self):
        self.config.write_text(
            json.dumps({"filters": {"max_rent_warm": 650}}), encoding="utf-8")
        self.write_portals({"portals": {
            "demo": {"enabled": True, "kind": "html", "url": "https://x/",
                     "card": "article"}}})
        self.state.write_text(
            json.dumps({"subs": [111], "seen": {"a": 5}}), encoding="utf-8")

    def test_repo_portals_json_has_no_problems(self):
        self.assertEqual(portals.config_problems(), [])
        self.assertGreater(len(portals.enabled_names()), 5)

    def test_smoke_ok_with_valid_files(self):
        self.patches()
        self.write_valid_files()
        rc, out, err = self.run_main()
        self.assertEqual(rc, 0, err)
        self.assertIn("smoke ok", out)

    def test_smoke_fails_on_broken_portals_json(self):
        self.patches()
        self.config.write_text("{}", encoding="utf-8")
        self.write_portals({"portals": {
            "demo": {"enabled": True, "kind": "html", "url": 5,
                     "href_re": "[", "card": ""}}})
        rc, out, err = self.run_main()
        self.assertEqual(rc, 1)
        self.assertIn("demo: url must be a string", err)
        self.assertIn("demo: href_re is not a valid regex", err)
        self.assertIn("demo: kind html needs a card selector", err)
        self.assertNotIn("smoke ok", out)

    def test_smoke_does_not_crash_on_non_object_portals_json(self):
        self.patches()
        self.config.write_text("{}", encoding="utf-8")
        self.portals_file.write_text("[1, 2]", encoding="utf-8")
        self.state.write_text("{broken", encoding="utf-8")
        with self.assertLogs("flatbot", level="WARNING"):
            rc, _, err = self.run_main()
        self.assertEqual(rc, 1)
        self.assertIn("'portals' must be an object", err)

    def test_smoke_fails_on_unreadable_state_without_backup(self):
        self.patches()
        self.write_valid_files()
        self.state.write_text("{broken", encoding="utf-8")
        with self.assertLogs("flatbot", level="WARNING"):
            rc, out, err = self.run_main()
        self.assertEqual(rc, 1)
        self.assertIn("state.json unreadable", err)
        self.assertNotIn("smoke ok", out)

    def test_smoke_accepts_backup_when_state_is_broken(self):
        self.patches()
        self.write_valid_files()
        self.state.write_text("{broken", encoding="utf-8")
        self.backup.write_text(json.dumps({"subs": [111]}), encoding="utf-8")
        with self.assertLogs("flatbot", level="WARNING"):
            rc, out, err = self.run_main()
        self.assertEqual(rc, 0, err)
        self.assertIn("smoke ok", out)

    def test_smoke_fails_on_telegram_problem(self):
        self.patches()
        self.write_valid_files()
        rc, out, err = self.run_main(
            tg_problems=["Telegram token is invalid (getMe HTTP 401)"])
        self.assertEqual(rc, 1)
        self.assertIn("Telegram token is invalid", err)
        self.assertNotIn("smoke ok", out)

    def test_run_smoke_loads_config_and_state(self):
        self.patches()
        self.config.write_text(
            json.dumps({"filters": {"max_rent_warm": "bad"}}), encoding="utf-8")
        self.write_portals({"portals": {}})
        self.state.write_text(
            json.dumps({"subs": ["111"], "seen": []}), encoding="utf-8")
        with self.assertLogs("flatbot", level="WARNING"):
            problems = smoke.run_smoke()
        self.assertEqual(problems, [])

    # ---------- Telegram checks ----------

    def tg(self, handler):
        async def run():
            async with httpx.AsyncClient(
                    transport=httpx.MockTransport(handler)) as http:
                return await smoke.telegram_problems(
                    http, {"bot_token": "1:test"})
        return asyncio.run(run())

    def test_telegram_ok(self):
        def handler(request):
            if request.url.path.endswith("/getMe"):
                return httpx.Response(200, json={"ok": True,
                                                 "result": {"id": 1}})
            return httpx.Response(200, json={"ok": True,
                                             "result": {"url": ""}})
        self.assertEqual(self.tg(handler), [])

    def test_telegram_invalid_token(self):
        def handler(request):
            return httpx.Response(401, json={"ok": False,
                                             "description": "Unauthorized"})
        problems = self.tg(handler)
        self.assertEqual(len(problems), 1)
        self.assertIn("invalid", problems[0])
        self.assertIn("401", problems[0])

    def test_telegram_webhook_set(self):
        def handler(request):
            if request.url.path.endswith("/getMe"):
                return httpx.Response(200, json={"ok": True, "result": {}})
            return httpx.Response(200, json={
                "ok": True, "result": {"url": "https://example.org/hook"}})
        problems = self.tg(handler)
        self.assertEqual(len(problems), 1)
        self.assertIn("webhook", problems[0])

    def test_telegram_network_error_is_not_fatal(self):
        def handler(request):
            raise httpx.ConnectError("no network", request=request)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(self.tg(handler), [])
        self.assertIn("skipped", err.getvalue())

    def test_telegram_server_error_is_not_fatal(self):
        def handler(request):
            return httpx.Response(502, text="bad gateway")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(self.tg(handler), [])


if __name__ == "__main__":
    unittest.main()
