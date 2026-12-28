"""Command line entry point: every flag calls the right function."""
import unittest
from unittest import mock

from support import mkcfg, mkst, patched

import portals
from wbsbot import cli


class _FakeResp:
    status_code = 200
    text = "ok"

    def json(self):
        return {"ok": True}


class _FakeAsyncClient:
    def __init__(self, **kwargs):
        self.kwargs = kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, *args, **kwargs):
        return _FakeResp()


class CliTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.cfg = mkcfg()
        self.st = mkst()

    def recorder(self, name, result=None):
        async def fn(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            return result
        return fn

    def run_main(self, argv, **patches):
        with mock.patch("sys.argv", ["flatbot.py"] + argv), \
                patched("setup_logging", lambda: None):
            for name, value in patches.items():
                ctx = patched(name, value)
                ctx.__enter__()
                self.addCleanup(ctx.__exit__, None, None, None)
            cli.main()

    def test_no_args_runs_loop_mode(self):
        self.run_main([], loop_mode=self.recorder("loop_mode"))
        self.assertEqual([c[0] for c in self.calls], ["loop_mode"])

    def test_loop_flag_runs_loop_mode(self):
        self.run_main(["--loop"], loop_mode=self.recorder("loop_mode"))
        self.assertEqual([c[0] for c in self.calls], ["loop_mode"])

    def test_unknown_args_run_loop_mode(self):
        self.run_main(["--whatever"], loop_mode=self.recorder("loop_mode"))
        self.assertEqual([c[0] for c in self.calls], ["loop_mode"])

    def test_probe_flags(self):
        with mock.patch.object(portals, "probe", new=self.recorder("probe")), \
                mock.patch.object(portals, "probe_all", new=self.recorder("probe_all")), \
                mock.patch.object(portals, "discover", new=self.recorder("discover")), \
                mock.patch.object(portals, "discover_all", new=self.recorder("discover_all")):
            self.run_main(["--probe", "degewo"])
            self.run_main(["--probe-all"])
            self.run_main(["--discover", "howoge"])
            self.run_main(["--discover-all"])
        self.assertEqual(self.calls, [
            ("probe", ("degewo",), {}),
            ("probe_all", (), {}),
            ("discover", ("howoge",), {}),
            ("discover_all", (), {}),
        ])

    def test_probe_without_name_uses_empty_string(self):
        with mock.patch.object(portals, "probe", new=self.recorder("probe")), \
                mock.patch.object(portals, "discover", new=self.recorder("discover")):
            self.run_main(["--probe"])
            self.run_main(["--discover"])
        self.assertEqual(self.calls, [
            ("probe", ("",), {}),
            ("discover", ("",), {}),
        ])

    def test_alert_flag_escapes_text_and_saves_state(self):
        alerts = []
        saved = []

        async def fake_alert(http, cfg, st, text, **kwargs):
            alerts.append((http, cfg, st, text, kwargs))
            return 2

        def fake_save(st):
            saved.append(st)

        fake_httpx = mock.Mock()
        fake_httpx.Timeout = lambda *a, **k: None
        fake_httpx.AsyncClient = _FakeAsyncClient
        with mock.patch.object(cli, "httpx", fake_httpx), \
                patched("load_config", lambda: self.cfg), \
                patched("load_state", lambda: self.st), \
                patched("save_state", fake_save), \
                patched("send_alert", fake_alert):
            self.run_main(["--alert", "сбой <b> & всё"])
        self.assertEqual(len(alerts), 1)
        http, cfg, st, text, kwargs = alerts[0]
        self.assertIsInstance(http, _FakeAsyncClient)
        self.assertIs(cfg, self.cfg)
        self.assertIs(st, self.st)
        self.assertEqual(text, "сбой &lt;b&gt; &amp; всё")
        self.assertEqual(kwargs, {"key": "job",
                                  "cooldown": cli.JOB_ALERT_COOLDOWN})
        self.assertEqual(saved, [self.st])

    def test_alert_without_text_uses_default(self):
        alerts = []

        async def fake_alert(http, cfg, st, text, **kwargs):
            alerts.append(text)
            return 0

        fake_httpx = mock.Mock()
        fake_httpx.Timeout = lambda *a, **k: None
        fake_httpx.AsyncClient = _FakeAsyncClient
        with mock.patch.object(cli, "httpx", fake_httpx), \
                patched("load_config", lambda: self.cfg), \
                patched("load_state", lambda: self.st), \
                patched("save_state", lambda st: None), \
                patched("send_alert", fake_alert):
            self.run_main(["--alert"])
        self.assertEqual(len(alerts), 1)
        self.assertIn("flatbot", alerts[0])

    def test_keyboard_interrupt_is_silent(self):
        async def boom():
            raise KeyboardInterrupt()
        self.run_main([], loop_mode=boom)
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
