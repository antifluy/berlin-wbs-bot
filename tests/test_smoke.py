"""Smoke check: config, portals.json problems and state loading."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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

    def run_main(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = smoke.main()
        return rc, out.getvalue(), err.getvalue()

    def write_portals(self, data):
        self.portals_file.write_text(json.dumps(data), encoding="utf-8")

    def test_repo_portals_json_has_no_problems(self):
        self.assertEqual(portals.config_problems(), [])
        self.assertGreater(len(portals.enabled_names()), 5)

    def test_smoke_ok_with_valid_files(self):
        self.patches()
        self.config.write_text(
            json.dumps({"filters": {"max_rent_warm": 650}}), encoding="utf-8")
        self.write_portals({"portals": {
            "demo": {"enabled": True, "kind": "html", "url": "https://x/",
                     "card": "article"}}})
        self.state.write_text(
            json.dumps({"subs": [111], "seen": {"a": 5}}), encoding="utf-8")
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


if __name__ == "__main__":
    unittest.main()
