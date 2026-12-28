"""state.json values: garbage inside every field never crashes load/save."""
import json
import tempfile
import time
import unittest
from pathlib import Path

from support import patched
from wbsbot import state_store
from wbsbot.state_sanitize import sanitize_state, to_int


class SanitizeStateTests(unittest.TestCase):
    def test_non_dict_state_becomes_empty(self):
        st = sanitize_state(["x"])
        self.assertEqual(st["seen"], {})
        self.assertEqual(st["subs"], [])
        self.assertEqual(st["outbox"], [])
        self.assertEqual(st["listings"], {})

    def test_bad_values_inside_fields_are_fixed(self):
        st = sanitize_state({
            "seen": {"a": "abc", "b": "123", "c": None, "d": True},
            "subs": ["111", "bad", True, 222],
            "owner_id": "not-a-number",
            "paused": "yes",
            "offset": "42",
            "listings": {
                "ok": {"key": "portal:degewo:1", "url": "https://x/1",
                       "price": "550", "size": "40,5", "rooms": "two",
                       "ts": "bad", "removed": "bad", "wbs": None},
                "bad_url": {"key": "k", "url": "ftp://x", "ts": 1},
                "bad_row": "x",
                "no_key": {"url": "https://x/2"},
            },
            "geo_cache": {"a": {"min": "7", "station": 1, "ts": "5"},
                          "b": "x"},
            "wbs_cache": {"u": {"label": "x", "ts": "bad"}, "v": 5},
            "warm_cache": {"degewo": {"u": [500, 600, ""]}, "bad": "x"},
            "outbox": [{"cid": "111", "text": "hi", "ts": "5", "tries": "x"},
                       {"cid": 0, "text": "no"}, "junk",
                       {"cid": 222, "text": ""}],
            "alerts": {"portals": "bad", "job": 100},
            "users": {"111": {"filters": "x", "paused": False},
                      "222": "not-a-dict",
                      "333": {"filters": {"max_rent_warm": 700},
                              "tg": {"username": 5}}},
            "hidden_by_user": {"111": {"k": "bad", "v": 5}, "222": []},
            "portal_stats": {"degewo": {"status": "ok", "count": "3",
                                        "quality": "bad"}},
            "source_stats": {"ka": {"status": "ok", "count": "x"}},
            "day_stats": {"2026-12-27": {"new": "2", "removed": "x"}},
            "filter_stats": {"ts": "x", "counts": {"price": "3"}},
            "ka_filter_stats": {"cards": "5"},
            "portal_toggles": {"degewo": "yes", "howoge": True},
            "portal_urls": {"degewo": "https://x", "bad": 5},
            "reminded_by_user": {"111": ["x"]},
            "subs_healed": "true",
        })
        self.assertEqual(st["seen"], {"b": 123})
        self.assertEqual(st["subs"], [111, 222])
        self.assertIsNone(st["owner_id"])
        self.assertIs(st["paused"], False)
        self.assertEqual(st["offset"], 42)
        self.assertEqual(set(st["listings"]), {"ok"})
        row = st["listings"]["ok"]
        self.assertEqual(row["price"], 550)
        self.assertEqual(row["size"], 40.5)
        self.assertIsNone(row["rooms"])
        self.assertEqual(row["ts"], 0)
        self.assertEqual(row["wbs"], "")
        self.assertNotIn("removed", row)
        self.assertEqual(st["geo_cache"],
                         {"a": {"min": 7, "station": "1", "district": "", "ts": 5}})
        self.assertEqual(st["wbs_cache"], {"u": {"label": "x", "ts": 0}})
        self.assertEqual(st["warm_cache"], {"degewo": {"u": [500, 600, ""]}})
        self.assertEqual(st["outbox"], [{"cid": 111, "text": "hi", "key": "",
                                         "kind": "", "prio": False, "ts": 5,
                                         "tries": 0}])
        self.assertEqual(st["alerts"], {"job": 100})
        self.assertNotIn("filters", st["users"]["111"])
        self.assertEqual(st["users"]["333"]["filters"], {"max_rent_warm": 700})
        self.assertEqual(st["users"]["333"]["tg"], {"username": "5"})
        self.assertEqual(st["hidden_by_user"], {"111": {"v": 5}})
        self.assertEqual(st["portal_stats"]["degewo"]["quality"], {})
        self.assertEqual(st["portal_stats"]["degewo"]["count"], 3)
        self.assertEqual(st["source_stats"]["ka"]["count"], 0)
        self.assertEqual(st["day_stats"],
                         {"2026-12-27": {"new": 2, "removed": 0}})
        self.assertEqual(st["filter_stats"], {"ts": 0, "counts": {"price": 3}})
        self.assertEqual(st["ka_filter_stats"], {"cards": 5})
        self.assertEqual(st["portal_toggles"], {"howoge": True})
        self.assertEqual(st["portal_urls"], {"degewo": "https://x"})
        self.assertEqual(st["reminded_by_user"], {})
        self.assertIs(st["subs_healed"], False)

    def test_removed_timestamp_kept_when_numeric(self):
        st = sanitize_state({"listings": {
            "k": {"key": "k", "url": "https://x/1", "removed": "1700000000"}}})
        self.assertEqual(st["listings"]["k"]["removed"], 1700000000)

    def test_load_save_cycle_with_garbage_state_does_not_crash(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        state = base / "state.json"
        backup = base / "state.backup.json"
        garbage = {
            "seen": {"k": "bad", "old": 1, "new": int(time.time())},
            "listings": {"portal:degewo:1": {"key": "portal:degewo:1",
                                             "url": "https://x/1",
                                             "source": "degewo", "price": "x",
                                             "size": None, "rooms": "2",
                                             "ts": "bad", "removed": []},
                         "broken": 5},
            "geo_cache": {"a": {"ts": "bad", "min": "x"}, "b": []},
            "wbs_cache": {"u": {"ts": "bad"}, "v": 1},
            "outbox": [{"cid": "111", "text": "t", "ts": "x"}, 5],
            "subs": ["111", "bad"], "owner_id": "x", "users": [],
            "hidden": [], "hidden_by_user": {"111": []},
            "portal_stats": {"degewo": "x"}, "source_stats": [],
            "day_stats": {"d": {"new": "x"}}, "filter_stats": "x",
            "alerts": {"a": "x"}, "portal_toggles": [], "portal_urls": [],
            "warm_cache": [], "reminded_by_user": [], "applied_by_user": [],
            "paused": "no", "offset": "x", "last_run": "x",
        }
        state.write_text(json.dumps(garbage), encoding="utf-8")
        with patched("STATE_PATH", state), patched("STATE_BACKUP_PATH", backup):
            st = state_store.load_state()
            self.assertEqual(st["subs"], [111])
            self.assertEqual(st["owner_id"], 111)
            state_store.save_state(st)
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(saved["subs"], [111])
        self.assertEqual(set(saved["listings"]), {"portal:degewo:1"})
        self.assertEqual(saved["outbox"][0]["cid"], 111)
        # A second load/save round trip is stable.
        with patched("STATE_PATH", state), patched("STATE_BACKUP_PATH", backup):
            st2 = state_store.load_state()
            state_store.save_state(st2)
        self.assertEqual(
            json.loads(state.read_text(encoding="utf-8"))["subs"], [111])

    def test_to_int(self):
        self.assertEqual(to_int("12"), 12)
        self.assertEqual(to_int("x", 7), 7)
        self.assertEqual(to_int(True, 3), 3)
        self.assertEqual(to_int(None, 0), 0)


if __name__ == "__main__":
    unittest.main()
