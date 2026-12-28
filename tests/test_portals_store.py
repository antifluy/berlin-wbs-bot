"""portals.json: broken files never crash load; config_problems checks it."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import portals
import portals.store as store_mod
from support import ROOT


class PortalsStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "portals.json"
        for attr, value in (("PORTALS_PATH", self.path),
                            ("PORTALS_LOCK", Path(self.tmp.name) / "lock")):
            ctx = mock.patch.object(store_mod, attr, value)
            ctx.start()
            self.addCleanup(ctx.stop)

    def write(self, text):
        if isinstance(text, (dict, list)):
            text = json.dumps(text)
        self.path.write_text(text, encoding="utf-8")

    def test_load_handles_broken_and_non_object_files(self):
        self.assertEqual(portals.load(), {})
        for text in ("{broken", "[]", "null", '"text"', '{"portals": []}',
                     '{"portals": "x"}', '{"portals": 5}'):
            self.write(text)
            with self.assertLogs("portals", level="WARNING"):
                self.assertEqual(portals.load(), {}, text)
            self.assertEqual(portals.names(), [], text)
            self.assertEqual(portals.enabled_names(), [], text)

    def test_load_skips_non_object_portal_entries(self):
        self.write({"portals": {
            "good": {"enabled": True, "url": "https://x/"},
            "bad_list": ["x"],
            "bad_str": "x",
        }})
        with self.assertLogs("portals", level="WARNING"):
            data = portals.load()
        self.assertEqual(set(data), {"good"})
        self.assertEqual(portals.enabled_names(), ["good"])
        self.assertEqual(portals.names(), ["good"])
        self.assertIn("enabled", portals.get("good"))

    def test_get_and_toggle_with_broken_entries_do_not_crash(self):
        self.write({"portals": {"good": {"enabled": True, "url": "https://x/"},
                                "bad": ["x"]}})
        self.assertEqual(portals.get("good")["url"], "https://x/")
        self.assertFalse(portals.toggle_intent("bad", True))
        self.assertTrue(portals.toggle_intent("good", True))

    def test_apply_toggles_keeps_intents_in_state(self):
        self.write({"portals": {"demo": {"enabled": True, "kind": "html",
                                        "url": "https://x/", "card": "article"}}})
        st = {"portal_toggles": {"demo": False}}
        changed = portals.apply_toggles(st)
        self.assertEqual(changed, ["demo"])
        self.assertFalse(portals.load()["demo"]["enabled"])
        # The intent stays in state so portals.json always comes from the repo
        # and the switch survives a fresh checkout.
        self.assertIn("demo", st["portal_toggles"])
        self.assertFalse(st["portal_toggles"]["demo"])
        self.assertEqual(portals.apply_toggles(st), [])
        self.assertIn("demo", st["portal_toggles"])

    def test_config_problems_reports_broken_fields(self):
        problems = portals.config_problems({"demo": {
            "enabled": "yes", "kind": "weird", "pages": 0,
            "url": 5, "url_candidates": "x", "href_re": "[",
            "ignore_href_re": 5, "map": [], "headers": "x",
            "body_extra": "x", "skip_flags": [5],
        }})
        text = "\n".join(problems)
        for needle in ("enabled must be true or false",
                       "kind must be one of",
                       "pages must be an integer 1..20",
                       "url must be a string",
                       "url_candidates must be a list of strings",
                       "href_re is not a valid regex",
                       "ignore_href_re must be a string",
                       "map must be an object",
                       "headers must be an object",
                       "body_extra must be a list of strings",
                       "skip_flags must be a list of strings"):
            self.assertIn(needle, text)
        self.assertEqual(portals.config_problems("x"),
                         ["portals.json: 'portals' must be an object"])

    def test_config_problems_enabled_portal_needs_source_and_selector(self):
        problems = portals.config_problems({
            "html_bad": {"enabled": True, "kind": "html"},
            "json_bad": {"enabled": True, "kind": "json", "home": "https://x/"},
            "html_ok": {"enabled": True, "kind": "html", "home": "https://x/",
                        "card": "article"},
            "json_ok": {"enabled": True, "kind": "json", "url": "https://x/",
                        "map": {"id": "id"}},
            "off": {"enabled": False, "kind": "html"},
        })
        text = "\n".join(problems)
        self.assertIn("html_bad: enabled portal needs url", text)
        self.assertIn("html_bad: kind html needs a card selector", text)
        self.assertIn("json_bad: kind json needs a map object", text)
        self.assertNotIn("html_ok", text)
        self.assertNotIn("json_ok", text)
        self.assertNotIn("off:", text)

    def test_config_problems_reads_file_and_repo_portals(self):
        self.write("[1, 2]")
        self.assertEqual(portals.config_problems(),
                         ["portals.json: 'portals' must be an object"])
        self.write("{broken")
        self.assertTrue(
            portals.config_problems()[0].startswith("portals.json unreadable"))
        self.path.unlink()
        self.assertEqual(portals.config_problems(), ["portals.json is missing"])
        # The real repository file must be clean.
        with mock.patch.object(store_mod, "PORTALS_PATH", ROOT / "portals.json"):
            self.assertEqual(portals.config_problems(), [])


if __name__ == "__main__":
    unittest.main()
