"""config.json: a broken file or bad values never stop the bot."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from support import patched
from wbsbot import settings


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "config.json"

    def load(self, text=None, token="1:test"):
        if text is not None:
            self.path.write_text(text, encoding="utf-8")
        env = dict(os.environ)
        env.pop("BOT_TOKEN", None)
        if token is not None:
            env["BOT_TOKEN"] = token
        with patched("CONFIG_PATH", self.path), mock.patch.dict(os.environ, env, clear=True):
            return settings.load_config()

    def test_missing_file_gives_defaults(self):
        cfg = self.load()
        self.assertEqual(cfg["filters"]["max_rent_warm"], 650)
        self.assertEqual(cfg["bot_token"], "1:test")
        self.assertEqual(cfg["wbs_level"], 100)

    def test_broken_json_falls_back_to_defaults_with_warning(self):
        with self.assertLogs("flatbot", level="WARNING") as cm:
            cfg = self.load("{broken json")
        self.assertEqual(cfg["filters"]["max_rent_warm"], 650)
        self.assertIn("config.json unreadable", "\n".join(cm.output))

    def test_non_object_json_falls_back_to_defaults(self):
        with self.assertLogs("flatbot", level="WARNING") as cm:
            cfg = self.load("[1, 2, 3]")
        self.assertEqual(cfg["filters"]["max_rent_warm"], 650)
        self.assertIn("must be a JSON object", "\n".join(cm.output))

    def test_bad_values_are_reset_to_defaults(self):
        raw = {
            "poll_interval_sec": 1,
            "apply_remind_hours": -5,
            "wbs_level": 999,
            "silent_first_run": 1,
            "household_size": "много",
            "daily_summary_hour": 99,
            "radius_km": True,
            "pages": {"kleinanzeigen": 0, "wggesucht": "2"},
            "sources": {"kleinanzeigen": "on"},
            "filters": {
                "max_rent_warm": "abc",
                "min_rent_warm": -10,
                "min_jobcenter_chance": "ultra",
                "require_price": "yes",
                "districts": "Mitte",
                "exclude_keywords": {"a": 1},
                "min_rooms": 0.5,
                "max_rooms": 3.0,
            },
        }
        with self.assertLogs("flatbot", level="WARNING") as cm:
            cfg = self.load(json.dumps(raw))
        defaults = settings.DEFAULTS
        self.assertEqual(cfg["poll_interval_sec"], defaults["poll_interval_sec"])
        self.assertEqual(cfg["apply_remind_hours"], defaults["apply_remind_hours"])
        self.assertEqual(cfg["wbs_level"], 100)
        self.assertIs(cfg["silent_first_run"], True)
        self.assertEqual(cfg["household_size"], 1)
        self.assertEqual(cfg["daily_summary_hour"], 20)
        self.assertEqual(cfg["radius_km"], 10)
        self.assertEqual(cfg["pages"]["kleinanzeigen"], 3)
        self.assertEqual(cfg["pages"]["wggesucht"], 1)
        self.assertIs(cfg["sources"]["kleinanzeigen"], True)
        f = cfg["filters"]
        self.assertEqual(f["max_rent_warm"], 650)
        self.assertEqual(f["min_rent_warm"], 0)
        self.assertEqual(f["min_jobcenter_chance"], "medium")
        self.assertIs(f["require_price"], True)
        self.assertEqual(f["districts"], [])
        self.assertEqual(f["exclude_keywords"], defaults["filters"]["exclude_keywords"])
        # Valid values next to broken ones stay untouched.
        self.assertEqual(f["min_rooms"], 0.5)
        self.assertEqual(f["max_rooms"], 3.0)
        log = "\n".join(cm.output)
        for name in ("poll_interval_sec", "wbs_level", "filters.max_rent_warm",
                     "filters.min_jobcenter_chance"):
            self.assertIn(name, log)
        # DEFAULTS itself must not be changed by sanitizing.
        self.assertEqual(defaults["filters"]["max_rent_warm"], 650)
        self.assertEqual(defaults["wbs_level"], 100)

    def test_inverted_range_resets_pair(self):
        raw = {"filters": {"min_rent_warm": 900, "max_rent_warm": 650,
                           "min_size_m2": 70, "max_size_m2": 50}}
        with self.assertLogs("flatbot", level="WARNING"):
            cfg = self.load(json.dumps(raw))
        self.assertEqual(cfg["filters"]["min_rent_warm"], 0)
        self.assertEqual(cfg["filters"]["max_rent_warm"], 650)
        self.assertEqual(cfg["filters"]["min_size_m2"], 20)
        self.assertEqual(cfg["filters"]["max_size_m2"], 50)

    def test_valid_custom_values_are_kept(self):
        raw = {
            "poll_interval_sec": 90,
            "pages": {"kleinanzeigen": 5},
            "filters": {
                "max_rent_warm": 720,
                "min_jobcenter_chance": " HIGH ",
                "districts": ["Mitte"],
                "require_keywords": ["Balkon"],
            },
        }
        cfg = self.load(json.dumps(raw))
        self.assertEqual(cfg["poll_interval_sec"], 90)
        self.assertEqual(cfg["pages"]["kleinanzeigen"], 5)
        self.assertEqual(cfg["filters"]["max_rent_warm"], 720)
        self.assertEqual(cfg["filters"]["min_jobcenter_chance"], "high")
        self.assertEqual(cfg["filters"]["districts"], ["Mitte"])
        self.assertEqual(cfg["filters"]["require_keywords"], ["Balkon"])
        # Unspecified defaults are still there.
        self.assertEqual(cfg["filters"]["max_size_m2"], 50)

    def test_list_items_are_coerced_to_strings(self):
        raw = {"filters": {"exclude_keywords": [123, "WG-Zimmer"]}}
        with self.assertNoLogs("flatbot", level="WARNING"):
            cfg = self.load(json.dumps(raw))
        self.assertEqual(cfg["filters"]["exclude_keywords"], ["123", "WG-Zimmer"])

    def test_token_from_file_when_env_missing(self):
        cfg = self.load(json.dumps({"bot_token": "2:file"}), token=None)
        self.assertEqual(cfg["bot_token"], "2:file")

    def test_missing_token_exits(self):
        with self.assertRaises(SystemExit):
            self.load(json.dumps({}), token=None)

    def test_token_bad_type_in_file_does_not_crash(self):
        cfg = self.load(json.dumps({"bot_token": 12345}), token="3:env")
        self.assertEqual(cfg["bot_token"], "3:env")

    def test_extra_unknown_keys_are_kept(self):
        raw = {"owner_id": 111, "filters": {"max_rent_warm": 600, "custom": "x"}}
        cfg = self.load(json.dumps(raw))
        self.assertEqual(cfg["owner_id"], 111)
        self.assertEqual(cfg["filters"]["custom"], "x")
        self.assertEqual(cfg["filters"]["max_rent_warm"], 600)

    def test_sanitize_config_direct(self):
        cfg, bad = settings.sanitize_config({"filters": [], "pages": "x",
                                             "sources": []})
        self.assertTrue(all(isinstance(cfg[k], dict) for k in ("filters", "pages", "sources")))
        self.assertIn("filters.max_rent_warm", bad)
        self.assertIn("pages", bad)
        self.assertIn("sources", bad)


if __name__ == "__main__":
    unittest.main()
