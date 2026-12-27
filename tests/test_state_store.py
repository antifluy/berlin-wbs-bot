"""state.json: recovery from backup and pruning of old entries."""
import json
import tempfile
import time
import unittest
from pathlib import Path

from support import mkst, patched
from wbsbot import state_store


class StateStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "state.json"
        self.backup = Path(self.tmp.name) / "state.backup.json"

    def load(self):
        with patched("STATE_PATH", self.state), \
                patched("STATE_BACKUP_PATH", self.backup):
            return state_store.load_state()

    def save(self, st, **consts):
        with patched("STATE_PATH", self.state), \
                patched("STATE_BACKUP_PATH", self.backup):
            for name, value in consts.items():
                saved = patched(name, value)
                saved.__enter__()
                self.addCleanup(saved.__exit__, None, None, None)
            state_store.save_state(st)

    def test_missing_files_give_defaults(self):
        st = self.load()
        self.assertEqual(st["subs"], [])
        self.assertEqual(st["listings"], {})
        self.assertEqual(st["outbox"], [])
        self.assertEqual(st["users"], {})
        self.assertIsNone(st["owner_id"])

    def test_broken_state_restored_from_backup(self):
        self.state.write_text("{broken", encoding="utf-8")
        self.backup.write_text(json.dumps({"subs": [555], "seen": {"a": 1},
                                          "owner_id": 555}), encoding="utf-8")
        with self.assertLogs("flatbot", level="WARNING") as cm:
            st = self.load()
        self.assertEqual(st["subs"], [555])
        self.assertEqual(st["seen"], {"a": 1})
        self.assertEqual(st["owner_id"], 555)
        self.assertEqual(st["outbox"], [])
        self.assertIn("restored from backup", "\n".join(cm.output))

    def test_non_object_state_restored_from_backup(self):
        self.state.write_text("[1, 2]", encoding="utf-8")
        self.backup.write_text(json.dumps({"subs": [556]}), encoding="utf-8")
        with self.assertLogs("flatbot", level="WARNING"):
            st = self.load()
        self.assertEqual(st["subs"], [556])

    def test_both_broken_gives_defaults(self):
        self.state.write_text("{broken", encoding="utf-8")
        self.backup.write_text("not json", encoding="utf-8")
        with self.assertLogs("flatbot", level="WARNING"):
            st = self.load()
        self.assertEqual(st["subs"], [])
        self.assertEqual(st["seen"], {})

    def test_wrong_types_are_fixed(self):
        self.state.write_text(json.dumps({
            "seen": [], "listings": "x", "outbox": {}, "users": [],
            "geo_cache": [], "subs": ["abc", "777"], "alerts": "x",
            "day_stats": [], "hidden_by_user": [],
        }), encoding="utf-8")
        st = self.load()
        for key in ("seen", "listings", "geo_cache", "alerts", "day_stats",
                    "hidden_by_user"):
            self.assertEqual(st[key], {}, key)
        self.assertEqual(st["outbox"], [])
        self.assertEqual(st["users"], {})
        self.assertIsNone(st["owner_id"])  # first subscriber is not a number

    def test_save_state_makes_backup_and_prunes_old(self):
        now = int(time.time())
        old = now - 50 * 86400
        geo_old = now - 200 * 86400
        fresh = now - 3600
        self.state.write_text('{"old": true}', encoding="utf-8")
        st = mkst(seen={"old": old, "new": fresh},
                  geo_cache={"old": {"ts": geo_old}, "new": {"ts": fresh}})
        self.save(st, STATE_KEEP_DAYS=45, GEO_KEEP_DAYS=180)
        self.assertEqual(self.backup.read_text(encoding="utf-8"), '{"old": true}')
        saved = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(saved["seen"], {"new": fresh})
        self.assertEqual(saved["geo_cache"], {"new": {"ts": fresh}})
        self.assertNotIn("old", st["seen"])
        self.assertNotIn("old", st["geo_cache"])

    def test_save_state_limits_seen_size(self):
        now = int(time.time())
        st = mkst(seen={f"k{i}": now - i for i in range(5)})
        self.save(st, MAX_SEEN=2)
        saved = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(set(saved["seen"]), {"k0", "k1"})

    def test_save_state_does_not_backup_broken_file(self):
        self.state.write_text("{broken", encoding="utf-8")
        st = mkst(seen={})
        self.save(st)
        self.assertFalse(self.backup.exists())
        saved = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertIn("seen", saved)


if __name__ == "__main__":
    unittest.main()
