"""Shared helpers for the tests: fake config/state, fake Telegram, patching.

Run all tests locally from the repo root:
    BOT_TOKEN=1:test python -m unittest discover -s tests -v
CI runs the same command in .github/workflows/tests.yml.
"""
import asyncio
import contextlib
import copy
import importlib
import os
import pkgutil
import sys
import unittest
from pathlib import Path

os.environ.setdefault("BOT_TOKEN", "1:test")
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402

import wbsbot  # noqa: E402

from wbsbot.ads import Ad
from wbsbot.settings import DEFAULTS  # noqa: E402


def _wbsbot_modules():
    """Every module of the wbsbot package."""
    mods = [wbsbot]
    for info in pkgutil.walk_packages(wbsbot.__path__, wbsbot.__name__ + "."):
        mods.append(importlib.import_module(info.name))
    return mods


def patch_all(name, value):
    """Set a module-level name in every wbsbot module that has it.

    Modules import names with `from .other import name`, so a test that wants
    to replace a function or constant must patch every copy of the name.
    Returns a list of (module, name, old value) for restore_all().
    Raises AssertionError when no module has the name: a typo or a renamed
    function must fail the test instead of silently patching nothing.
    """
    saved = []
    for mod in _wbsbot_modules():
        if hasattr(mod, name):
            saved.append((mod, name, getattr(mod, name)))
            setattr(mod, name, value)
    if not saved:
        raise AssertionError(f"patch_all: {name!r} not found in any wbsbot module")
    return saved


def restore_all(saved):
    for mod, name, old in saved:
        setattr(mod, name, old)


@contextlib.contextmanager
def patched(name, value):
    """Context manager form of patch_all()."""
    saved = patch_all(name, value)
    try:
        yield value
    finally:
        restore_all(saved)


def permissive(filters=None):
    f = copy.deepcopy(DEFAULTS["filters"])
    f.update({"max_rent_warm": 700, "min_rent_warm": 0, "min_rooms": 1.0,
              "max_rooms": 4.0, "min_size_m2": 15.0, "max_size_m2": 80.0,
              "require_price": True, "districts": [], "priority_districts": [],
              "max_walk_min_to_metro": 0, "exclude_wg": True,
              "wbs_ok_only": False, "min_jobcenter_chance": "any",
              "exclude_keywords": [], "require_keywords": [],
              "near_limit_pct": 0})
    if filters:
        f.update(filters)
    return f


def mkcfg(filters=None):
    cfg = copy.deepcopy(DEFAULTS)
    cfg["bot_token"] = "1:test"
    cfg["filters"] = permissive(filters)
    return cfg


def mkst(users=(111, 222), filters=None, **extra):
    st = {"subs": list(users),
          "users": {str(u): {"filters": permissive(filters)} for u in users},
          "listings": {}, "hidden_by_user": {}, "applied_by_user": {},
          "reminded_by_user": {}, "hidden": {}, "seen": {}, "paused": False,
          "outbox": [], "source_stats": {}}
    st.update(extra)
    return st


def mkad(key, source, url, street="Teststraße 1", price=500, size=40.0,
         rooms=2.0, district="Lichtenberg", title="Wohnung Test", **kw):
    body = kw.pop("body", "")
    wbs = kw.pop("wbs", "none")
    return Ad(key=key, source=source, title=title, url=url, price=price,
                      size=size, rooms=rooms, district=district, body=body,
                      street=street, developer=None, wbs=wbs, **kw)


def row_of(ad, ts=1000, **extra):
    d = {"key": ad.key, "source": ad.source, "title": ad.title, "url": ad.url,
         "price": ad.price, "size": ad.size, "rooms": ad.rooms,
         "district": ad.district, "body": ad.body, "street": ad.street,
         "developer": ad.developer, "wbs": ad.wbs, "ts": ts, "added": ts}
    d.update(extra)
    return d


def make_http(routes):
    """AsyncClient whose GET returns routes[url] = (status, text)."""
    def handler(request):
        status, text = routes.get(str(request.url), (404, "not found"))
        return httpx.Response(status, text=text)
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


class BotCase(unittest.TestCase):
    def setUp(self):
        self.tg_calls = []
        self.sent = []
        self.orq = []
        self._undo = []

        async def fake_tg_call(http, token, method, _timeout=45, **params):
            self.tg_calls.append((method, params))
            return {}

        async def fake_send(http, cfg, cid, text, reply_markup=None):
            self.sent.append((cid, text, reply_markup))
            return "ok"

        async def fake_send_or_queue(http, cfg, st, cid, text, key=None,
                                     kind="", prio=False, dl=None):
            self.orq.append((cid, kind, key, text))
            return True

        async def noop(*a, **k):
            return None

        for name, fn in (("tg_call", fake_tg_call), ("send", fake_send),
                         ("send_or_queue", fake_send_or_queue),
                         ("_enrich_wbs", noop), ("_enrich_geo", noop)):
            self._undo += patch_all(name, fn)
        self.cfg = mkcfg()

    def tearDown(self):
        restore_all(self._undo)

    def cb(self, data, cid=111, mid=7):
        return {"id": "cb-" + data[:12], "from": {"id": cid, "username": "u"},
                "message": {"chat": {"id": cid}, "message_id": mid}, "data": data}

    def last_answer(self):
        answers = [p for m, p in self.tg_calls if m == "answerCallbackQuery"]
        return answers[-1] if answers else {}

    def last_edit(self):
        edits = [p for m, p in self.tg_calls if m == "editMessageText"]
        return edits[-1] if edits else {}
